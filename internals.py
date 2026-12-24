"""The observer's Internals tab: read-only views of state she already keeps.

Four sections (docs/ROUTING.md 4.8): her plan and route reasoning, combat
and safety, memory and learning, and loop and worker health. Every value
comes from state the bot already holds for its own use: the running task
tree's attributes, her client's in-memory dictionaries, the decision
ledger (``client.decision_history``, at most 2000 records), the planner
worker (``planner.status``), the event-loop watchdog
(``LoopWatchdog.status``) and the embedding worker (``embeddings.status``,
and its similar past situations, ``watch_situation``, which only queues a
lookup). Nothing here plans a route, opens her memory
database or changes a task: it runs on the event loop for the dashboard's
slow poll, so each list is bounded and each read is a plain attribute or a
pass over the ledger. A section that fails answers with an ``error`` and
never breaks ``/api/state``. Hypotheses are never read here
(``BotMemory.hypotheses`` has its own allow-list).
"""

from __future__ import annotations

import logging
import time
from typing import Any, Callable, Iterable

from . import embeddings, planner, route_shadow, route_variety
from .alerts import LOOP_STALL_ACTION, stall_source
from .client import map_object_visual_name
from .navigation import (FarmCircuitTask, NavigateTask, NavigateThenTask,
                         RecoveryTask, WorldGraph, effective_farm_objective)
from .observations import WHITE, is_player, plain
from .targeting import UNRESPONSIVE_TARGET_SECONDS
from .tasks import (POTION_FIRST_HEALTH, BotTask, FarmTask, TaskStatus,
                    authored_cone_immunities, cone_element, cone_spell,
                    map_object_semantic, recent_hostile_contact)

log = logging.getLogger(__name__)

# Bounds on every list a section returns.
DECISIONS_PER_SECTION = 20
ROUTE_MAPS = 40
BLOCKED_ROWS = 30
THREATS = 12
RECENT_CASTS = 10
REFUSALS = 15
# Stall history: hours of the ledger, and the sources per hour beyond
# which the rest count as "other".
STALL_HOURS = 24
STALL_SOURCES_PER_HOUR = 4
TASK_DEPTH = 10
# The walk's own danger line (NavigateThenTask's tick, navigation.py): a
# hostile whose authored level is this far above hers is avoided.
DANGER_LEVEL_GAP = 4

# Decision ledger actions per section.
PLAN_ACTIONS = frozenset({
    "autoplay-phase", route_variety.ROUTE_VARIETY, "route-declined",
    route_shadow.DIVERGE, route_shadow.DECLINE, "farm-spot-selected",
    "farm-underperforming", "farm-spots-exhausted", "farm-kit-hazard",
    "awaiting-farm-ranking", "farm-home-first", "key-hunt-start",
})
REFUSAL_ACTIONS = frozenset({
    "cure-route-refused", "hostile-route-abort", "planner-timeout",
    "planner-replaced", "navigation-exclusion-wait", "navigation-loop",
    "navigation-learned-blocks-reset", "farm-zone-quarantine",
    "farm-area-quarantine", "farm-route-death-hold", "recovery-home-unsafe-route",
})
COMBAT_ACTIONS = frozenset({
    "farm-pack-cast", "lone-cast", "navigation-pressed",
    "farm-pack-split", "navigation-pack-split",
    "navigation-cornered-cast", "navigation-cornered-fight",
    "navigation-unseen-attacker-cast",
    "cornered-breakout", "cornered-breakout-cast", "pursued-cast",
    "pursued-stand", "pursued-stand-cast", "pursued-stand-declined",
    "pack-cast", "cone-futile", "cast-dropped", "navigation-danger-avoid",
    "navigation-pack-avoid", "emergency-disengage", "emergency-recall",
    "emergency-recall-held",
    "out-healed-disengage", "healing-outpaced", "heal-failed",
    "heal-unconfirmed", "heal-lost-to-swing", "heal-went-to-target",
    "heal-recovering", "heal-refused",
    "caster-out-of-mana", "storm-pull-cast", "storm-pull-abort",
    "storm-pull-done",
})


def _guard(name: str, build: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    try:
        return build()
    except Exception as error:   # never let a section break /api/state
        log.warning("internals %s unavailable: %s", name, error)
        return {"error": f"{name} unavailable"}


def _decisions(client: Any, actions: frozenset[str],
               limit: int = DECISIONS_PER_SECTION) -> list[dict[str, Any]]:
    """The newest ``limit`` ledger records of ``actions``, newest first."""
    found = []
    for record in reversed(getattr(client, "decision_history", None) or ()):
        if isinstance(record, dict) and record.get("action") in actions:
            found.append({key: record.get(key) for key in
                          ("time", "action", "detail", "task", "map", "count")})
            if len(found) >= limit:
                break
    return found


LIVE = (TaskStatus.READY, TaskStatus.RUNNING)


# What a task ticks in place of its own child while one runs (the farm
# circuit's services and the walk back from an expedition; web_server's
# task trace follows the same), then what each task ticks otherwise.
SERVICE_ATTRIBUTES = ("_expedition_return", *FarmCircuitTask.SERVICE_ATTRIBUTES)
# What a task ticks otherwise, by name: the common ones, the ship-key
# task's walks, a shop sweep's settlement trip, a set swap's retrieval, a
# deposit's retrieval after it and a dialogue's leg.
TICKED_ATTRIBUTES = ("child", "navigation", "dialog", "task", "chest_navigation",
                     "return_navigation", "settlement", "retrieve", "then_retrieve",
                     "_leg")
# Held but never ticked as tasks of their own, so never followed by the
# RUNNING fallback: a walk's hidden attack helper, a recovery's standing
# guard, defence walk and services holder, and autoplay's set-aside child.
# Tasks held but never ticked: a walk's attack helper, a recovery's guard and
# holder, a stalled child kept for its watch, and the paused farm a service
# trip keeps only for its recall bookkeeping (recall_first / recall_home).
NOT_TICKED = frozenset({"_attack_helper", "guard", "_defense", "services", "_stall_child",
                        "recall_first", "recall_home"})


def _live(value: Any) -> bool:
    return isinstance(value, BotTask) and value.status in LIVE


def _children(task: BotTask) -> list[BotTask]:
    """The live tasks ``task`` ticks, as DashboardState.task_trace follows
    them: a running service (SERVICE_ATTRIBUTES) alone, since the task
    holds its paused walk meanwhile; else what it ticks by name
    (TICKED_ATTRIBUTES), a NavigateTask's voyage dialogue, and any other
    task it holds that is RUNNING (not NOT_TICKED). A recovery ticks its walk home and its services holder's
    services, never its standing guard or defence (which stay ready) as
    tasks of their own; a walk's hidden attack helper is not a task she
    runs either."""
    if isinstance(task, RecoveryTask):
        found = [task._home_walk] if _live(getattr(task, "_home_walk", None)) else []
        services = getattr(task, "services", None)
        return found + ([value for value in (getattr(services, name, None)
                                             for name in SERVICE_ATTRIBUTES)
                         if _live(value)] if services is not None else [])
    service = next((value for value in (getattr(task, name, None)
                                        for name in SERVICE_ATTRIBUTES)
                    if _live(value)), None)
    if service is not None:
        return [service]
    found = [value for value in (getattr(task, name, None) for name in TICKED_ATTRIBUTES)
             if _live(value)]
    # A NavigateTask's voyage: (edge, voyage, the dialogue task it ticks).
    voyage = getattr(task, "_voyage", None)
    if isinstance(voyage, tuple) and len(voyage) == 3 and _live(voyage[2]):
        found.append(voyage[2])
    # Any other attribute holding a task she has started (RUNNING; a
    # standing task that is never ticked stays READY).
    for name, value in vars(task).items():
        if (name not in NOT_TICKED and name not in TICKED_ATTRIBUTES and
                isinstance(value, BotTask) and value.status is TaskStatus.RUNNING and
                all(value is not other for other in found)):
            found.append(value)
    return found


def task_tree(engine: Any) -> list[BotTask]:
    """Her live (ready or running) tasks, the engine's task first, then
    each live task it ticks (_children), and the idle survival's child.
    A finished task is left out."""
    roots = [getattr(engine, "task", None),
             getattr(getattr(engine, "idle_survival", None), "child", None)]
    found, seen = [], set()
    pending = [(root, 0) for root in reversed(roots)]
    while pending:
        current, depth = pending.pop()
        if (not isinstance(current, BotTask) or id(current) in seen or
                depth > TASK_DEPTH or current.status not in LIVE):
            continue
        seen.add(id(current))
        found.append(current)
        pending.extend((child, depth + 1) for child in reversed(_children(current)))
    return found


def _first(tasks: Iterable[BotTask], kind: type) -> Any:
    return next((task for task in tasks if isinstance(task, kind)), None)


def _remaining(until: float, now: float) -> int:
    return max(0, round(float(until) - now))


# ---------- plan and route reasoning ----------

def _navigation(task: NavigateTask, client: Any, now: float) -> dict[str, Any]:
    route = list(getattr(task, "route", None) or ())
    try:
        trip = task.trip_kind(client)
    except Exception:
        trip = str(getattr(task, "trip", "") or "")
    plan = getattr(task, "learned_plan", None)
    learned = None
    if plan is not None:
        cost = getattr(plan, "cost", None)
        learned = {"outcome": plan.outcome, "trip": plan.trip,
                   "cost": cost.describe() if cost is not None else None,
                   "budget": (round(plan.budget) if plan.budget is not None else None),
                   "care": plan.care, "crossed": list(plan.crossed)[:10],
                   "reason": str(plan.reason or "")[:240],
                   "strict_relaxed": bool(plan.strict_relaxed),
                   "candidate_edges": len(plan.candidate or ())}
    monotonic = time.monotonic()
    exclusions = getattr(task, "_edge_exclusions", None) or {}
    excluded = [{"edge": " > ".join(str(part) for part in key[:2]) +
                 (f" at {key[2]},{key[3]}" if len(key) >= 4 else ""),
                 "remaining_seconds": _remaining(until, monotonic)}
                for key, until in list(exclusions.items())
                if float(until) > monotonic][:10]
    excluded += [{"edge": " > ".join(str(part) for part in key[:2]) +
                  (f" at {key[2]},{key[3]}" if len(key) >= 4 else ""),
                  "remaining_seconds": None}
                 for key in sorted(getattr(task, "_looped_edges", None) or ())][:10]
    plans = getattr(getattr(task, "_route_plans", None), "_plans", None) or {}
    return {
        "destination": str(getattr(task, "destination", "") or ""),
        "destination_xy": list(getattr(task, "destination_xy", None) or ()) or None,
        "trip": trip, "essential": str(getattr(task, "essential", "") or ""),
        "strict": bool(getattr(task, "strict_safety", False)),
        "planning": str(getattr(task, "_planning", "") or ""),
        "background_plans": sorted(str(name) for name in list(plans))[:10],
        "edges": len(route),
        "maps": [str(edge.destination) for edge in route[:ROUTE_MAPS]],
        "learned_plan": learned, "excluded_edges": excluded,
    }


def farm_circuit(engine):
    """The farm circuit she runs, or None."""
    tasks = task_tree(engine)
    # A recovery's service holder is a circuit too, of no farm spot.
    holders = {id(getattr(task, "services", None)) for task in tasks
               if isinstance(task, RecoveryTask)}
    return next((task for task in tasks if isinstance(task, FarmCircuitTask)
                 and id(task) not in holders), None)


def plan(client: Any, engine: Any, now: float | None = None) -> dict[str, Any]:
    """Her current plan: the task chain, the trip she walks (its route,
    kind and learned plan, which holds the cheapest route a declined trip
    did not take), the farm spot and why, the shadow planner's last
    costs, what is blocked or quarantined and why, and the ledger's last
    route and farm reasons. Alternatives other than those are never kept
    after planning, so none are shown (docs/ROUTING.md 4.8)."""
    now = time.time() if now is None else now
    tasks = task_tree(engine)
    root = tasks[0] if tasks else None
    navigation = _first(tasks, NavigateTask)
    circuit = farm_circuit(engine)
    farm = None
    if circuit is not None:
        spot = getattr(circuit, "spot", None) or {}
        farm = {"spot": str(spot.get("name") or spot.get("id") or ""),
                "objective": str(effective_farm_objective(client.state) or ""),
                "analyzer_driven": bool(getattr(circuit, "analyzer_driven", False)),
                "leg": int(getattr(circuit, "leg_index", 0) or 0),
                "leg_count": len(getattr(circuit, "legs", ()) or ()),
                "legs": [str(leg[0]) for leg in list(getattr(circuit, "legs", ()) or ())[:10]]}
    state = client.state
    shadow = getattr(client, "route_shadow", None)
    last_cost = dict(getattr(shadow, "last_cost", None) or {})
    last_farm = getattr(shadow, "last_farm", None) or None
    blocked = []
    for path, until in sorted((getattr(state, "farm_zone_quarantine", None) or {}).items(),
                              key=lambda item: -float(item[1])):
        if float(until) > now and len(blocked) < BLOCKED_ROWS:
            blocked.append({"kind": "farm quarantine", "subject": str(path),
                            "remaining_seconds": _remaining(until, now)})
    for path, record in (getattr(state, "farm_xp_yield", None) or {}).items():
        until = float((record or {}).get("until", 0) or 0) if isinstance(record, dict) else 0
        if until > now and len(blocked) < BLOCKED_ROWS:
            blocked.append({"kind": "XP quarantine", "subject": str(path),
                            "remaining_seconds": _remaining(until, now),
                            "note": f"strike {int(record.get('strikes', 0) or 0)}"})
    monotonic = time.monotonic()
    for kind, until in list((getattr(client, "out_of_league_kinds", None) or {}).items()):
        if float(until) > monotonic and len(blocked) < BLOCKED_ROWS:
            blocked.append({"kind": "out of league", "subject": str(kind),
                            "remaining_seconds": _remaining(until, monotonic)})
    return {
        "phase": str(getattr(root, "phase", "") or ""),
        "chain": [str(getattr(task, "name", type(task).__name__)) for task in tasks[:8]],
        "navigation": _navigation(navigation, client, now) if navigation is not None else None,
        "farm": farm,
        "shadow_cost": {key: round(float(value)) for key, value in last_cost.items()
                        if isinstance(value, (int, float))},
        "shadow_farm": ({"result": last_farm.get("result"),
                         "live": (last_farm.get("live") or {}).get("name"),
                         "shadow": (last_farm.get("shadow") or {}).get("name"),
                         "paused": dict(list((last_farm.get("paused") or {}).items())[:8])}
                        if isinstance(last_farm, dict) else None),
        "blocked": blocked,
        "reasons": _decisions(client, PLAN_ACTIONS),
        "refusals": _decisions(client, REFUSAL_ACTIONS, REFUSALS),
    }


# ---------- combat and safety ----------

def _cone(task: FarmTask | None) -> dict[str, Any] | None:
    if task is None:
        return None
    monotonic = time.monotonic()
    sent = getattr(task, "_cone_cast_sent", None)
    last = float(getattr(task, "_last_cone_cast_at", 0.0) or 0.0)
    effect = getattr(task, "_cone_effect", None)
    futile_ids = getattr(task, "_cone_futile_ids", None) or {}
    return {
        "casts": int(getattr(task, "_cone_cast_count", 0) or 0),
        "waiting_answer": sent is not None,
        "last_cast_ago": round(monotonic - last, 1) if last else None,
        "covered": len(effect[1]) if effect else 0,
        "futile_casts": int(getattr(task, "_cone_futile_casts", 0) or 0),
        "futile_targets": sum(1 for until in list(futile_ids.values())
                              if float(until) > monotonic),
        # Lines still futile (FarmTask._line_futile: FUTILE_LINE_SECONDS;
        # one with no time yet counts from its first read).
        "futile_lines": sum(
            1 for line in list(getattr(task, "_futile_lines", None) or ())
            if monotonic - float((getattr(task, "_futile_line_at", None) or {}).get(
                line, monotonic)) < task.FUTILE_LINE_SECONDS),
        "split_reason": str(getattr(task, "_pack_split_reason", "") or ""),
        "caster_dry": bool(getattr(task, "_caster_dry", False)),
        "storm": getattr(task, "_storm", None) is not None,
    }


def _set_aside(state: Any, target_id: int) -> bool:
    """targeting.target_set_aside without its pruning: an actor set aside
    as unselectable, unless the server has it selected or acknowledged it
    since."""
    ignored = getattr(state.map, "ignored_targets", None) or {}
    expiry = float(ignored.get(target_id, 0.0) or 0.0)
    if expiry <= time.monotonic():
        return False
    acked, acked_at = getattr(state, "target_ack", (0, 0.0))
    return not (getattr(state, "target_id", 0) == target_id or
                (acked == target_id and acked_at >= expiry - UNRESPONSIVE_TARGET_SECONDS))


def _hostile_player(obj: Any, own: str, content: Any) -> bool:
    """Another player among the hostiles, as NavigateThenTask's player test
    has it: without her authored names, only a white name is a player
    (the server names weaker creatures green too)."""
    if content is None and str(obj.name_color).casefold() != WHITE:
        return False
    return is_player(obj, own, content)


def _hostiles(client: Any, graph: Any, walk: Any) -> tuple[list, int]:
    """The hostiles her walk would weigh (NavigateThenTask's tick, which
    builds its threats the same way) as (distance, view x, view y,
    object), and how many hostile players are in view. Read-only copies of
    its tests: set-aside actors, a farm's targets it found unreachable
    (unless she is being hit), a farm map's off-map squares, objects
    across a seam off this map (unless she is being hit), peaceful kinds
    (this map's and the world's: on a farm walk only off the farm map, or
    unrequested there), and the farm map's peaceful kinds seen across a
    seam. Other players are never rated as monsters: counted, unnamed."""
    state = client.state
    m = state.map
    cx, cy = m.width // 2, m.height // 2
    nodes = getattr(graph, "nodes", {}) or {}
    node = nodes.get(m.path)
    navigation = getattr(walk, "navigation", None)
    destination = str(getattr(navigation, "destination", "") or "")
    destination_node = nodes.get(destination)
    global_peaceful = getattr(graph, "peaceful_monster_identities", set()) or set()
    task = getattr(walk, "task", None)
    farming = isinstance(task, FarmTask)
    contact = recent_hostile_contact(client)
    own = plain(state.player_name)
    content = getattr(client, "authored_content", None)
    monotonic = time.monotonic()
    unreachable = (getattr(task, "_unreachable_targets", None) or {}) if farming else {}
    threats, players = [], 0
    for x, y, obj in m.targets(friendly=False):
        if _hostile_player(obj, own, content):
            players += 1
            continue
        if _set_aside(state, obj.target_id):
            continue
        if (farming and float(unreachable.get(obj.target_id, 0.0) or 0.0) > monotonic
                and not contact):
            continue
        if farming and m.path == destination and not task.within_farm_map(client, x, y):
            continue
        visual = map_object_visual_name(client, obj)
        identities = [identity for identity in (WorldGraph._semantic_name(obj.name),
                                                WorldGraph._semantic_name(visual))
                      if identity]
        world_x, world_y = m.world_x + x - cx, m.world_y + y - cy
        if (node is not None and not (0 <= world_x < node.width and
                                      0 <= world_y < node.height) and not contact):
            continue
        peaceful = ((node is not None and any(identity in node.peaceful_identities
                                              for identity in identities)) or
                    any(identity in global_peaceful for identity in identities))
        destination_peaceful = (destination_node is not None and any(
            identity in destination_node.peaceful_identities for identity in identities))
        if peaceful and farming and (m.path != destination or
                                     task.ignore_unrequested_peaceful(client, obj, node)):
            continue
        if (destination_peaceful and farming and m.path != destination and not contact):
            continue
        if peaceful and not farming:
            continue
        threats.append((max(abs(x - cx), abs(y - cy)), x, y, obj))
    threats.sort(key=lambda threat: threat[0])
    return threats, players


def _futile(client: Any, task: Any) -> Callable[[Any], bool] | None:
    """FarmTask.spell_cannot_hurt without its writes, for a farm walk (as
    NavigateThenTask._outclassed_ids passes it): she fights with a cone she
    can cast (a fielded Wizardry caster in training, not out of mana) and
    the content makes the creature immune to its element, her casts at it
    did nothing, or casts along its line did nothing within
    FUTILE_LINE_SECONDS. Her spell_only_training also sets her
    out-of-mana latch and checks a melee fallback; the latch is read here,
    the fallback is not."""
    if not isinstance(task, FarmTask) or not task.fielded_caster:
        return None
    if (getattr(task, "_caster_dry", False) or "wizardry" not in task.combat_skill
            or not task.training_active(client) or not cone_spell(task.combat_spell_item(client))):
        return None
    element = cone_element(task.combat_spell)
    m = client.state.map
    origin = (m.width // 2, m.height // 2)

    def futile(obj: Any) -> bool:
        now = time.monotonic()
        if float((task._cone_futile_ids or {}).get(obj.target_id, 0.0) or 0.0) > now:
            return True
        # Never the first archetype load on a dashboard poll: until her own
        # fights loaded them, no authored immunity is read.
        loaded = authored_cone_immunities.cache_info().currsize
        immunities = authored_cone_immunities() if element and loaded else {}
        if element and any(element in immunities.get(label.casefold().strip(), ())
                           for label in (obj.name, map_object_visual_name(client, obj),
                                         map_object_semantic(client, obj)) if label):
            return True
        line = task._line_key(client, obj.target_id, origin)
        return (line in task._futile_lines and
                now - float(task._futile_line_at.get(line, now)) < task.FUTILE_LINE_SECONDS)
    return futile


def _threats(client: Any, graph: Any, farm: FarmTask | None,
             walk: Any = None) -> tuple[list[dict[str, Any]], int]:
    """The hostiles her walk weighs (_hostiles), nearest THREATS first,
    rated as she rates them: dangerous (an authored level
    DANGER_LEVEL_GAP or more above hers, the walk's avoid line), out of
    league (a kind that out-healed her), outclassed
    (NavigateThenTask.outclassed_in over all of them, with a farm walk's
    futile test), else in reach; and how many hostile players are in view."""
    state = client.state
    m = state.map
    every, players = _hostiles(client, graph, walk)
    seen = every[:THREATS]
    level = int(state.stats.get("level", 0) or 0)
    resolver = getattr(graph, "highest_level", None)
    outclassed = (NavigateThenTask.outclassed_in(
        client, every, graph=graph, futile=_futile(client, getattr(walk, "task", None)))
                  if graph is not None else set())
    league = {FarmTask._kind_key(kind) for kind, until in
              list((getattr(client, "out_of_league_kinds", None) or {}).items())
              if float(until) > time.monotonic()}
    engaged = getattr(farm, "_engaged_target", None) if farm is not None else None
    rows = []
    for distance, _, _, obj in seen:
        visual = map_object_visual_name(client, obj)
        authored = resolver(obj.name, visual, map_path=m.path) if resolver else 0
        name = obj.name or visual
        kinds = {FarmTask._kind_key(obj.name), FarmTask._kind_key(visual)}
        rating = ("dangerous" if authored and authored >= level + DANGER_LEVEL_GAP
                  else "out of league" if kinds & league
                  else "outclassed" if obj.target_id in outclassed else "in reach")
        rows.append({"name": name, "distance": distance, "level": authored or None,
                     "rating": rating,
                     "target": obj.target_id in (state.target_id,
                                                 engaged[0] if engaged else None)})
    return rows, players


# Learned burst kinds the danger readout lists, worst first.
DANGER_KINDS = 8


def _danger(client: Any, farm: FarmTask | None) -> dict[str, Any]:
    """Her graded danger (FarmTask.danger_outlook; owner request,
    2026-12-21: make it visible): her outlook now, her last graded fight
    line and how she last fought a pack as a non-caster build
    (attack_now), the cone she clears packs with, and her learned
    bursts (GameState.combat_kinds), worst first."""
    stats = client.state.stats
    maxhp = max(1, int(stats.get("maxhp", 1) or 1))
    view = None
    if farm is not None and int(stats.get("maxhp", 0) or 0) > 0:
        outlook = farm.danger_outlook(client, int(stats.get("hp", 0) or 0) / maxhp)
        view = {"survives": bool(outlook.survives),
                "burst_headroom": bool(outlook.burst_headroom),
                "burst": int(outlook.burst), "projected": round(outlook.projected),
                "floor_hp": round(outlook.floor_hp), "detail": outlook.detail()}
    graded = getattr(farm, "_graded", None) if farm is not None else None
    mode = getattr(farm, "_pack_mode", None) if farm is not None else None
    spell = farm.pack_cone_spell(client) if farm is not None else None
    kinds = getattr(client.state, "combat_kinds", None) or {}
    worst = sorted(((str(name), int((entry or {}).get("burst", 0) or 0))
                    for name, entry in list(kinds.items()) if isinstance(entry, dict)),
                   key=lambda row: -row[1])[:DANGER_KINDS]
    return {
        "outlook": view,
        "graded": ({"at": float(graded[0]), "line": float(graded[1]),
                    "detail": str(graded[2])} if graded else None),
        "pack": ({"at": float(mode[0]), "mode": str(mode[1]), "size": int(mode[2])}
                 if mode else None),
        "pack_cone": spell.name if spell is not None else None,
        "kinds": [{"name": name, "burst": burst} for name, burst in worst],
    }


def _part(build: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """One readout of the combat section: its error, never the section's."""
    try:
        return build()
    except Exception as error:
        return {"error": f"{type(error).__name__}: {error}"[:200]}


def _lessons(client: Any) -> dict[str, Any]:
    """Her lessons between fights (danger.LessonReader.status), or
    {"active": False} when they are off."""
    lessons = getattr(client, "combat_lessons", None)
    status = getattr(lessons, "status", None)
    if lessons is None or not getattr(lessons, "active", False) or status is None:
        return {"active": False}
    return status()


def combat(client: Any, engine: Any, graph: Any) -> dict[str, Any]:
    """Her heal and flee lines, the SP she keeps for heals and her local
    spell budget, her cone state (a farm's, or a walk's hidden cone
    helper), the hostiles in view and how she rates them, her last
    offensive casts and the ledger's last casts, splits and flights."""
    tasks = task_tree(engine)
    walk = _first(tasks, NavigateThenTask)
    helper = getattr(walk, "_attack_helper", None) if walk is not None else None
    # Her farm, not the walk's hidden attack helper (a FarmTask too).
    farm = next((task for task in tasks
                 if isinstance(task, FarmTask) and task is not helper), None)
    safety = (getattr(farm, "safety", None) or getattr(walk, "safety", None) or
              getattr(engine, "idle_safety", None))
    stats = client.state.stats
    budget_task = farm or helper
    reserve = budget_task.healing_mana_reserve(client) if budget_task is not None else 0
    spell_budget = getattr(budget_task, "_spell_budget_sp", None) if budget_task else None
    casts = list(getattr(client, "offensive_casts", None) or ())[-RECENT_CASTS:]
    # ((), "") until a split is noted (NavigateThenTask): no split then.
    split = getattr(walk, "_cone_split_noted", None) if walk is not None else None
    threats, players = _threats(client, graph, farm, walk)
    return {
        "lines": ({"heal_below": round(float(safety.heal_below), 3),
                   "flee_below": round(float(safety.flee_below), 3),
                   "potion_first": round(min(float(safety.flee_below), POTION_FIRST_HEALTH), 3),
                   "source": ("farm" if safety is getattr(farm, "safety", None) else
                              "walk" if safety is getattr(walk, "safety", None) else "idle")}
                  if safety is not None else None),
        "hp": int(stats.get("hp", 0) or 0), "maxhp": int(stats.get("maxhp", 0) or 0),
        "sp": int(stats.get("sp", 0) or 0), "maxsp": int(stats.get("maxsp", 0) or 0),
        "heal_reserve_sp": int(reserve),
        "spell_budget_sp": (int(spell_budget) if spell_budget is not None else None),
        "farm_cone": _cone(farm),
        "walk_cone": ({"holding": bool(getattr(walk, "_cone_holding", False)),
                       "split": ({"targets": len(split[0]), "reason": str(split[1])}
                                 if split and split[0] else None),
                       "helper": _cone(helper)} if walk is not None else None),
        "threats": threats, "players_in_view": players,
        "casts": [{"time": float(at), "spell": str(spell)} for at, spell in reversed(casts)],
        "decisions": _decisions(client, COMBAT_ACTIONS),
        "danger": _part(lambda: _danger(client, farm)),
        "lessons": _part(lambda: _lessons(client)),
    }


# ---------- memory and learning ----------

def learning(client: Any, now: float | None = None, engine: Any = None) -> dict[str, Any]:
    """What she keeps learning apart from her route costs (the route_learned
    key) and the interpreter (the interpreter key): her voyage refusals
    still within their 24 hours (a changed unlock state lifts them too,
    which is not checked here), her farm spots' XP strikes, and with
    embeddings on, her past situations most like the one now (read only:
    nothing decides a fight from them). The cure route refusals are the
    plan section's (its ledger refusals)."""
    now = time.time() if now is None else now
    refusals = getattr(client, "_dialogue_refusals", None)
    voyages = [{"subject": str(subject), "reason": str(row.get("reason", ""))[:200],
                "remaining_seconds": _remaining(row.get("until", 0), now)}
               for subject, row in list((refusals if isinstance(refusals, dict) else {}).items())
               if isinstance(row, dict) and float(row.get("until", 0) or 0) > now][:REFUSALS]
    strikes = []
    for path, record in list((getattr(client.state, "farm_xp_yield", None) or {}).items()):
        if isinstance(record, dict) and int(record.get("strikes", 0) or 0):
            strikes.append({"spot": str(path), "strikes": int(record.get("strikes", 0) or 0),
                            "ratio": record.get("ratio")})
    strikes.sort(key=lambda row: -row["strikes"])
    service = embeddings.service(client)
    situations = (service.watch_situation(embeddings.current_situation(client, engine))
                  if service.active else {})
    return {"voyage_refusals": voyages, "xp_strikes": strikes[:REFUSALS],
            "similar_situations": situations}


# ---------- loop and worker health ----------

def stall_history(decisions: Iterable[dict], now: float,
                  hours: int = STALL_HOURS) -> list[dict[str, Any]]:
    """Event-loop stalls per hour in the ledger's last ``hours``, newest
    hour first, by alerts.stall_source: at most STALL_SOURCES_PER_HOUR
    sources an hour, the rest as "other"; hours with none are left out.
    The ledger holds at most 2000 records, so a busy day may reach back
    less far."""
    start = (int(now) // 3600 - hours + 1) * 3600
    buckets: dict[int, dict[str, int]] = {}
    for record in decisions:
        if not isinstance(record, dict) or record.get("action") != LOOP_STALL_ACTION:
            continue
        at = float(record.get("time", 0.0) or 0.0)
        if at < start or at > now:
            continue
        hour = int(at) // 3600 * 3600
        label = stall_source(record.get("detail", ""))
        counts = buckets.setdefault(hour, {})
        counts[label] = counts.get(label, 0) + max(1, int(record.get("count", 1) or 1))
    rows = []
    for hour in sorted(buckets, reverse=True):
        ranked = sorted(buckets[hour].items(), key=lambda item: (-item[1], item[0]))
        shown = ranked[:STALL_SOURCES_PER_HOUR]
        rest = sum(count for _, count in ranked[STALL_SOURCES_PER_HOUR:])
        sources = dict(shown)
        if rest:
            sources["other"] = sources.get("other", 0) + rest
        rows.append({"hour": hour, "total": sum(buckets[hour].values()), "sources": sources})
    return rows


# Where her tasks keep their BackgroundPlans (navigation.py): a trip's
# route plans, a circuit's rankings, a walk's recall-first and checkout
# plans, and the temple-food planner's (autoplay's and a circuit's).
PLAN_HOLDERS = ("_route_plans", "_plans", "_recall_first_plans", "_checkout_plans",
                "_open_plans", "_key_plans")
FOOD_PLANNERS = ("food_planner", "_food_planner")


def _plan_holders(task: BotTask) -> list[Any]:
    holders = [getattr(task, name, None) for name in PLAN_HOLDERS]
    holders += [getattr(getattr(task, name, None), "plans", None) for name in FOOD_PLANNERS]
    return [holder for holder in holders if holder is not None]



def health(client: Any, engine: Any, now: float | None = None) -> dict[str, Any]:
    """The event loop's lag (LoopWatchdog), the planner worker's jobs and
    queue, the background plans of her running trips, the shadow planner's
    jobs, and stalls per hour by source."""
    now = time.time() if now is None else now
    watchdog = getattr(client, "loop_watchdog", None)
    tasks = task_tree(engine)
    plans, seen = [], set()
    for task in tasks:
        for holder in _plan_holders(task):
            # A planner two tasks share (autoplay's temple-food planner,
            # lent to its circuit) is listed once.
            if id(holder) in seen:
                continue
            seen.add(id(holder))
            for name, entry in list((getattr(holder, "_plans", None) or {}).items()):
                future = getattr(entry, "future", None)
                since = getattr(entry, "running_since", None)
                done = bool(future is not None and future.done())
                plans.append({"task": str(getattr(task, "name", "")), "plan": str(name),
                              "done": done,
                              "running_seconds": (round(time.monotonic() - since, 1)
                                                  if since is not None and not done
                                                  else None)})
    shadow = getattr(client, "route_shadow", None)
    return {
        "loop": watchdog.status() if watchdog is not None else None,
        "planner": planner.status(),
        "background_plans": plans[:10],
        "shadow_jobs": sorted(str(name) for name in list(getattr(shadow, "jobs", None) or {})),
        "stalls": stall_history(getattr(client, "decision_history", None) or (), now),
    }


def summary(client: Any, engine: Any, graph: WorldGraph | None) -> dict[str, Any]:
    """The four sections of the Internals tab (the ``internals`` key)."""
    now = time.time()
    return {"plan": _guard("plan", lambda: plan(client, engine, now)),
            "combat": _guard("combat", lambda: combat(client, engine, graph)),
            "learning": _guard("learning", lambda: learning(client, now, engine)),
            "health": _guard("health", lambda: health(client, engine, now))}
