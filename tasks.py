"""Composable autonomous tasks and safety/economy policies."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import heapq
import logging
import math
import random
import re
import time
from collections import Counter, deque
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from enum import Enum
from functools import lru_cache
from typing import Any

try:
    from tools.world_content_audit import load_archetypes
except ModuleNotFoundError:
    from world_content_audit import load_archetypes

from . import ailments
from . import constants as c
from . import damage_sources, danger, protection_need, self_improvement
from .targeting import select_target, target_set_aside
from .client import (COIN_VALUES, FIRE_NOT_HERS_MESSAGE,
                     FIRE_RECOVERING_MESSAGE, MAGIC_CAST_TYPES, AtrinikClient,
                     format_money, map_object_visual_name,
                     update_bank_balance)
from .equipment import (MAGIC_HIDDEN_TYPES, WEIGHT_NONE, WEIGHT_UNOWNED, BaseStats,
                        GearScorer, base_to_json, defence_worth,
                        examine_answers, gear_examine_pending, gear_examiner,
                        gear_style, live_plus_n_effect, parse_description)
from . import route_shadow, terrain
from . import owner_watch
from . import guidance
from . import storage
from .builds import AREA_SPELLS
from .observations import WHITE as PLAYER_NAME, is_player, plain
from .model import STARTER_APARTMENT, Item, MapObject, body_gap, body_squares
from .hunger import food_obsolete
from .pathfinding import grid_search

log = logging.getLogger(__name__)


def retreat_mobility(node, point: tuple[int, int], *, blocked=(),
                     allow_locked=False, depth: int = 4) -> tuple[int, int]:
    """Measure forward escape depth/area without stepping back through danger."""
    if node is None or not getattr(node, "terrain", None):
        return depth, 8
    excluded = set(blocked) | set(getattr(node, "occupied", ()))
    excluded.discard(point)
    queue = deque(((point, 0),))
    seen = {point}
    furthest = 0
    while queue:
        current, distance = queue.popleft()
        furthest = max(furthest, distance)
        if distance >= depth:
            continue
        for dx, dy in c.DIRECTION_DELTAS.values():
            nxt = current[0] + dx, current[1] + dy
            if (nxt in seen or nxt in excluded or
                    not node.walkable(*nxt, allow_locked=allow_locked)):
                continue
            seen.add(nxt)
            queue.append((nxt, distance + 1))
    return furthest, len(seen) - 1


# A monster keeps chasing her until she is this many tiles away (server
# MAX_AGGRO_RANGE, include/global.h) for more than MAX_AGGRO_TIME (12) of
# its own moves (types/monster.c can_detect_enemy).
MAX_AGGRO_RANGE = 9
# The safe-square route (safe_square_route) settles at most this many
# squares, within this many tiles of her: on a 24x24 world map that is the
# whole map, and it bounds the work on the event loop elsewhere.
SAFE_ROUTE_NODES = 1200
SAFE_ROUTE_RADIUS = 24
# What a route square beside an attacker costs on top of the step: she
# takes its hits while she passes.
SAFE_ROUTE_BESIDE_COST = 4


def safe_square_route(node, start: tuple[int, int], goals, *,
                      threats=(), hazards=(), blocked=(),
                      allow_locked=False,
                      max_nodes: int = SAFE_ROUTE_NODES,
                      radius: int = SAFE_ROUTE_RADIUS,
                      best: Callable[[tuple[int, int]], Any] | None = None,
                      soft=(), stop_at: Any = None,
                      ) -> list[tuple[int, int]] | None:
    """The cheapest walk from ``start`` to the nearest of ``goals`` on
    ``node`` (world squares), or None. With ``best`` instead, the walk to
    the square it scores highest of all the search settles (``goals``
    then only limits which squares may end it; empty for any), the
    cheaper of equal ones; the search ends at the first square scoring
    ``stop_at`` or more, when given. ``soft`` (world x, y, radius, cost) adds
    ``cost`` to each square within the radius instead of walling it.

    Steps are 8-way over authored walkable squares, static occupants,
    ``blocked`` squares and the threats' own squares excluded. A square
    within a hazard's radius (``hazards``: world x, y, radius) is never
    entered (unless she stands in it already), and one beside a threat
    costs SAFE_ROUTE_BESIDE_COST more.
    A goal within 2 tiles of a threat is not safe now and is no goal. The
    search settles at most ``max_nodes`` squares within ``radius`` tiles
    of ``start``; the path starts with ``start``.
    """
    if node is None or not getattr(node, "terrain", None):
        return None
    start = tuple(start)
    threats = [tuple(point) for point in threats]
    requested = [tuple(goal) for goal in goals]
    goal_set = {
        goal for goal in requested
        if goal != start and not any(
            max(abs(goal[0] - x), abs(goal[1] - y)) <= 2
            for x, y in threats)}
    if not goal_set and (requested or best is None):
        return None
    excluded = set(blocked) | set(getattr(node, "occupied", ())) | set(threats)
    excluded.discard(start)
    # The squares within a hazard's radius, and those beside a threat,
    # within reach of the search; a hazard she already stands in is hers
    # to leave, not a wall.
    hazardous = set()
    for x, y, r in hazards:
        if (max(abs(start[0] - x), abs(start[1] - y)) <= r or
                max(abs(start[0] - x), abs(start[1] - y)) > radius + r):
            continue
        hazardous.update((hx, hy) for hx in range(x - r, x + r + 1)
                         for hy in range(y - r, y + r + 1))
    beside = {(x + dx, y + dy) for x, y in threats
              for dx in (-1, 0, 1) for dy in (-1, 0, 1)}
    extra: dict[tuple[int, int], int] = {}
    for x, y, r, weight in soft:
        if max(abs(start[0] - x), abs(start[1] - y)) > radius + r:
            continue
        for hx in range(x - r, x + r + 1):
            for hy in range(y - r, y + r + 1):
                extra[(hx, hy)] = max(extra.get((hx, hy), 0), int(weight))

    def walk(end):
        path = [end]
        while path[-1] != start:
            path.append(parents[path[-1]])
        return path[::-1]

    costs = {start: 0}
    parents: dict[tuple[int, int], tuple[int, int]] = {}
    frontier = [(0, start)]
    settled = 0
    chosen = None
    while frontier and settled < max_nodes:
        cost, current = heapq.heappop(frontier)
        if cost > costs[current]:
            continue
        settled += 1
        if best is not None:
            if current != start and (not goal_set or current in goal_set):
                score = best(current)
                if chosen is None or score > chosen[0]:
                    chosen = (score, current)
                if stop_at is not None and score >= stop_at:
                    return walk(current)
        elif current in goal_set:
            return walk(current)
        for dx, dy in c.DIRECTION_DELTAS.values():
            if not dx and not dy:
                continue
            nxt = current[0] + dx, current[1] + dy
            if (max(abs(nxt[0] - start[0]), abs(nxt[1] - start[1])) > radius
                    or nxt in excluded or nxt in hazardous or
                    not node.walkable(*nxt, allow_locked=allow_locked)):
                continue
            step = (cost + 1 + extra.get(nxt, 0) +
                    (SAFE_ROUTE_BESIDE_COST if nxt in beside else 0))
            if step < costs.get(nxt, step + 1):
                costs[nxt] = step
                parents[nxt] = current
                heapq.heappush(frontier, (step, nxt))
    return walk(chosen[1]) if chosen is not None else None


@dataclass(slots=True, frozen=True)
class EquipmentPrototype:
    item_type: int
    item_skill: int
    skill_name: str
    item_level: int
    base_score: int


@lru_cache(maxsize=1)
def equipment_face_catalog() -> dict[str, tuple[EquipmentPrototype, ...]]:
    """Index server equipment metadata by the face visible on ground items."""
    equipment_types = {
        c.TYPE_WEAPON, c.TYPE_BOW, c.TYPE_ARMOUR, c.TYPE_SHIELD,
        c.TYPE_HELMET, c.TYPE_PANTS, c.TYPE_AMULET, c.TYPE_RING,
        c.TYPE_LIGHT_APPLY, c.TYPE_CLOAK, c.TYPE_BOOTS,
        c.TYPE_GLOVES, c.TYPE_BRACERS, c.TYPE_GIRDLE,
    }
    skill_names = {
        13: "bow archery", 14: "crossbow archery",
        15: "sling archery", 16: "slash weapons",
        17: "cleave weapons", 18: "pierce weapons",
        19: "impact weapons", 20: "two-hand mastery",
        21: "polearm mastery",
    }
    catalog: dict[str, list[EquipmentPrototype]] = {}
    for record in load_archetypes().values():
        attrs = record.get("attrs", {})
        try:
            item_type = int(attrs.get("type", 0) or 0)
        except (TypeError, ValueError):
            continue
        face = str(attrs.get("face", "") or "").casefold()
        if item_type not in equipment_types or not face:
            continue

        def number(name: str) -> int:
            try:
                return int(attrs.get(name, 0) or 0)
            except (TypeError, ValueError):
                return 0

        item_skill = number("item_skill")
        protections = sum(number(name) for name in attrs
                          if name.startswith("protect_"))
        # Compare weapons by damage throughput, not damage per hit alone.
        # last_grace is the server attack delay in eighths of a second; 16 is
        # the starter shortsword's 2.0-second baseline. This preserves the old
        # score at that speed while correctly preferring faster weapons.
        damage_score = number("dam") * 20
        if item_type == c.TYPE_WEAPON and number("last_grace") > 0:
            damage_score = (
                number("dam") * 320 // number("last_grace"))
        base_score = (
            damage_score + number("wc") * 10 +
            number("ac") * 20 + number("block") * 2 +
            number("absorb") * 2 + protections
        )
        if item_type == c.TYPE_LIGHT_APPLY:
            base_score += number("last_sp") * 30 + number("food") // 10
        prototype = EquipmentPrototype(
            item_type, item_skill, skill_names.get(item_skill, ""),
            number("item_level"), base_score)
        values = catalog.setdefault(face, [])
        if prototype not in values:
            values.append(prototype)
    return {face: tuple(values) for face, values in catalog.items()}


def map_object_semantic(client: AtrinikClient, obj) -> str:
    """Return protocol and human-readable aliases for a visible object."""
    visual = map_object_visual_name(client, obj)

    def aliases(value: str) -> str:
        human = value.replace("_", " ")
        return f"{value} {human} {chr(32).join(reversed(human.split()))}"

    return f"{aliases(obj.name)} {aliases(visual)}"


def corpse_tile_standable(node, path: str, x: int, y: int) -> bool:
    """Whether authored content rules out standing on a corpse's tile.

    Only an explicit terrain record without the walking bit (water, lava) or
    a static blocker rules it out. A cell with no terrain record at all stays
    standable: the server treats such sparse margins as passable.
    """
    if node is None or node.path != path:
        return True
    point = (x, y)
    if point in node.blocked:
        return False
    return point not in node.terrain or bool(node.terrain[point] & 1)


# The server names an internal hit after its hitter (attack.c). No creature
# deals internal damage: her own forces do (a disease's symptom, a parasite:
# "<disease> hit you for N (M) internal damage."), and so do authored map
# hazards (damager squares such as lava), which are no creature either.
_AILMENT_HIT = re.compile(r"^(?P<who>.+?) hit you for \d+\b(?P<rest>.*)$",
                          re.I | re.S)


def ailment_hit(client: AtrinikClient, text: str,
                names: list | None = None) -> bool:
    """Whether a "<who> hit you" line is no creature's attack: internal
    damage (her own forces, map hazards), or a hitter named as one of her
    forces or an authored disease (own_force_names). Live on 2026-12-21 a
    parasite's tick every two minutes, at full health, read as hostile
    contact and sent her retreating from a creature eight squares away she
    was not fighting. ``names``: a one-slot list a caller passes to compute
    the force names once over its whole message scan."""
    match = _AILMENT_HIT.match(text.strip())
    if match is None:
        return False
    if re.search(r"\binternal damage\b", match.group("rest"), re.I):
        return True
    if names is None:
        names = []
    if not names:
        state = client.state
        names.append(disease_names()
                     if getattr(state, "inventory", None) is None
                     else own_force_names(state))
    return plain(match.group("who")) in names[0]


def other_player(client: AtrinikClient, obj) -> bool:
    """Whether this creature is another player, party members included.
    Without her authored names only a white name is surely one: green and
    red are the server's colours for weaker and stronger creatures too."""
    content = getattr(client, "authored_content", None)
    if content is None and str(obj.name_color).casefold() != PLAYER_NAME:
        return False
    return is_player(obj, plain(getattr(client.state, "player_name", "") or ""),
                     content)


def recent_hostile_contact(client: AtrinikClient, seconds: float = 5.0) -> bool:
    """Whether combat messages prove an enemy is still acting on the player.
    Her own ailments' ticks (ailment_hit) are no enemy."""
    cutoff = time.time() - seconds
    names: list = []
    for timestamp, _, _, raw in reversed(
            getattr(client.state, "messages", ())):
        if timestamp < cutoff:
            break
        text = raw.casefold()
        if ailment_hit(client, text, names):
            continue
        if (" hit you" in text or " misses you" in text or
                text.startswith(("you block ", "you dodge ", "you parry "))):
            return True
    return False


def unresolved_hostile_contact(client: AtrinikClient,
                               seconds: float = 5.0) -> bool:
    """Whether the newest encounter evidence is hostile contact, not a kill
    (nor her own ailments' ticks, ailment_hit)."""
    cutoff = time.time() - seconds
    names: list = []
    for timestamp, _, _, raw in reversed(
            getattr(client.state, "messages", ())):
        if timestamp < cutoff:
            break
        text = raw.casefold()
        if ailment_hit(client, text, names):
            continue
        if (" hit you" in text or " misses you" in text or
                text.startswith(("you block ", "you dodge ", "you parry "))):
            return True
        if text.startswith("you killed "):
            # A newer hit would already have returned above. The terminal
            # message therefore resolves the older contact which belonged to
            # the just-killed target; do not flee from it while pursuing loot.
            return False
    return False


def _same_semantic_identity(first: str, second: str) -> bool:
    """Match wire/archetype aliases even when adjective order is reversed."""
    def normalize(value: str) -> str:
        value = value.casefold().replace("_", " ").replace("-", " ")
        return re.sub(r"\s+", " ", re.sub(r"\.\d+$", "", value)).strip()

    left, right = normalize(first), normalize(second)
    if not left or not right:
        return False
    return left in right or right in left or sorted(left.split()) == sorted(
        right.split())


def recent_hostile_attackers(client: AtrinikClient,
                             seconds: float = 10.0) -> set[str]:
    """Names of creatures whose combat text proves they attacked recently
    (her own ailments are none: ailment_hit)."""
    cutoff = time.time() - seconds
    names: list = []
    attackers = set()
    for timestamp, _, _, raw in reversed(
            getattr(client.state, "messages", ())):
        if timestamp < cutoff:
            break
        text = raw.casefold()
        if ailment_hit(client, text, names):
            continue
        match = re.match(r"(.+?) (?:hit|misses) you\b", text)
        if match:
            attackers.add(match.group(1).strip())
    return attackers


@lru_cache(maxsize=1)
def authored_monster_speeds() -> dict[str, float]:
    """The fastest authored speed (moves a server tick) of each monster, by folded name; empty without content."""
    try:
        records = load_archetypes()
    except Exception as error:
        log.warning("monster speeds unavailable: %s", error)
        return {}
    speeds: dict[str, float] = {}
    for arch, record in records.items():
        attrs = record.get("attrs", {})
        if str(attrs.get("monster", "0")).strip() != "1":
            continue
        try:
            speed = abs(float(attrs.get("speed", 0) or 0))
        except (TypeError, ValueError):
            continue
        name = plain(str(attrs.get("name") or arch))
        speeds[name] = max(speeds.get(name, 0.0), speed)
    return speeds


# A monster with an enemy moves at four times its authored speed (server
# living.c, set_mobile_speed: its base speed, once more unless slowed, and
# twice more while it has an enemy).
CHASE_SPEED_FACTOR = 4.0
# She outruns one this many times slower than her: a step lost to a door or
# a corner does not let it catch up.
OUTRUN_MARGIN = 1.25


def outruns(client: AtrinikClient, obj, authored: float = 0.0) -> bool:
    """Whether she is fast enough to pass this creature and leave it behind:
    her live speed against its chase speed. ``authored``: a faster speed its
    spawn gives it. One whose speed the content does not name is not
    outrun."""
    speeds = authored_monster_speeds()
    speed = max(authored, *(
        speeds.get(plain(name), 0.0) for name in
        (obj.name, map_object_visual_name(client, obj)) if name), 0.0)
    hers = float(client.state.stats.get("speed", 0) or 0)
    return bool(speed and
                hers >= speed * CHASE_SPEED_FACTOR * OUTRUN_MARGIN)


# Passers-by (COMBAT.md, "Passers-by on the way", owner decisions
# 2026-12-11): an outclassed creature she is not there for is left alone
# on her way unless it blocks her way, or its hits alone have held her
# where she stands for PASSER_PEST_SECONDS (PasserPest).
PASSER_PEST_SECONDS = 60.0


def passer_contact(client: AtrinikClient, threats, passers: set[int],
                   seconds: float) -> bool:
    """Whether her hostile contact of the last ``seconds`` comes from
    passers-by alone (``threats``: (distance, view x, view y, object);
    ``passers``: their ids): hit text names only their kinds, by name or
    visual name (FarmTask._kind_key), or, naming none (a block, dodge or
    parry line), only passers-by stand beside her. Their hits start no
    fight; heal and flee still count them."""
    if not passers or not recent_hostile_contact(client, seconds):
        return False
    kinds = set()
    for entry in threats:
        if entry[3].target_id in passers:
            kinds.update((FarmTask._kind_key(entry[3].name),
                          FarmTask._kind_key(
                              map_object_visual_name(client, entry[3]))))
    kinds.discard("")
    attackers = recent_hostile_attackers(client, seconds)
    if attackers:
        return all(FarmTask._kind_key(name) in kinds for name in attackers)
    beside = [entry for entry in threats if entry[0] <= 1]
    return bool(beside) and all(
        entry[3].target_id in passers for entry in beside)


class PasserPest:
    """Since when passers-by alone have been hitting her where she stands
    (owner decision, 2026-12-11): after PASSER_PEST_SECONDS with no step
    of hers the one hitting her is fought, so the contact ends and her
    rests and errands go on."""

    def __init__(self) -> None:
        # (map, x, y) where the hits began, and when.
        self.since: tuple[tuple[str, int, int], float] | None = None

    def due(self, client: AtrinikClient, threats,
            passers: set[int]) -> tuple | None:
        """The passer-by to fight now (a ``threats`` entry), or None.

        Contact counts while every hit or miss of the last 10 s comes from
        passers-by (passer_contact); a step of hers, or a gap with none,
        starts the count again. The one fought is the nearest passer-by of
        a kind the hit text names (any, when it names none)."""
        m = client.state.map
        here = (m.path, m.world_x, m.world_y)
        if not passers or not passer_contact(client, threats, passers, 10.0):
            self.since = None
            return None
        now = time.monotonic()
        if self.since is None or self.since[0] != here:
            self.since = (here, now)
            return None
        if now - self.since[1] < PASSER_PEST_SECONDS:
            return None
        named = {FarmTask._kind_key(name)
                 for name in recent_hostile_attackers(client, 10.0)}
        hitting = [
            entry for entry in threats
            if entry[3].target_id in passers and (
                not named or named & {
                    FarmTask._kind_key(entry[3].name),
                    FarmTask._kind_key(
                        map_object_visual_name(client, entry[3]))})]
        return min(hitting, key=lambda entry: entry[0], default=None)


def recent_player_kill(client: AtrinikClient, seconds: float = 2.5) -> bool:
    """Whether combat text confirms that the selected target actually died."""
    cutoff = time.time() - seconds
    for timestamp, _, _, raw in reversed(
            getattr(client.state, "messages", ())):
        if timestamp < cutoff:
            break
        if raw.casefold().startswith("you killed "):
            return True
    return False


def last_kill_by_arrow(client: AtrinikClient) -> bool:
    """Whether her newest kill was an arrow's: the server names what killed
    ("You killed X with arrow.") unless it was her own blow (attack_kill)."""
    text = next((raw for _, _, _, raw in reversed(getattr(client.state, "messages", ()))
                 if raw.casefold().startswith("you killed ")), "")
    return "arrow" in text.casefold().rpartition(" with ")[2] if " with " in text else False


# Directional spells the server aims at the selected target when they are
# launched: fire_bolt and fire_arch_from_position (server/spell_util.c) pass
# it to projectile3d_launch, which turns the heading straight at it. They
# therefore fly at it from any angle, not only along the eight FIRE lines.
# Cones are aimed at the selected target too (cast_cone, cone_spell; the
# fielded cone caster's rules); swarms keep the FIRE direction.
AIMED_PROJECTILE_SPELL = re.compile(
    r"\b(?:magic bullet|magic missile|cause light wounds|frostbolt|firebolt|"
    r"lightning|negative energy bolt|meteor|asteroid)\b", re.I)
UNAIMED_SPELL = re.compile(r"swarm|storm|nova", re.I)
# Bounded digits, as in self_improvement: an oversized amount never matches.
HEALED_MESSAGE = re.compile(r"^The spell heals you for (\d{1,9}) hp", re.I)
# Any heal of hers that healed someone: her ("you", HEALED_MESSAGE) or the
# friendly target she had selected, which a heal goes to instead ("The
# spell heals <name> for N hp!", cast_heal in server/spell_effect.c). It
# settles the heal (heal_landed); her own health counts read
# HEALED_MESSAGE alone.
HEAL_ANSWER_MESSAGE = re.compile(r"^The spell heals .{1,128}? for \d{1,9} hp", re.I)
WAND_CHARGES_MESSAGE = re.compile(r"^It has (\d{1,9}) charges? left", re.I)
WAND_EMPTY_MESSAGE = re.compile(r"^The (.+) says poof\.", re.I)


def _lore_attempted(client: Any) -> Callable[[Item], bool]:
    """Whether a book was tried at her Literacy level now: every book's
    answer read in one pass (AtrinikClient.lore_books_attempted), else the
    client's check book by book, else never."""
    single = getattr(client, "lore_book_attempted", None)
    books = getattr(client, "lore_books_attempted", None)
    if books is None:
        return single if single is not None else (lambda item: False)
    attempted = books()
    return lambda item: (attempted[id(item)] if id(item) in attempted else
                         single is not None and single(item))


def aimed_projectile_spell(spell: Item | None) -> bool:
    """Whether a spell flies straight at the selected target when cast."""
    return bool(
        spell is not None and
        int(spell.extra.get("flags", 0) or 0) & c.SPELL_DESC_DIRECTION and
        AIMED_PROJECTILE_SPELL.search(spell.name) and
        not UNAIMED_SPELL.search(spell.name))


RAY_FRACTION = 65536  # projectile3d's fixed-point unit (one tile)


def _ray_advance(heading: int, numerator: int, denominator: int) -> int:
    """Scale a signed heading with C's integer truncation toward zero."""
    magnitude = abs(heading) * numerator // denominator
    return -magnitude if heading < 0 else magnitude


@lru_cache(maxsize=4096)
def ray_cells(dx: int, dy: int, reach: int) -> tuple[tuple[int, int], ...]:
    """Cells a straight projectile aimed at (dx, dy) crosses, out to reach.

    Offsets from the caster, in flight order, the caster's own cell left
    out. A port of the server's planar projectile advance
    (types/common/projectile3d.c): the heading is scaled so its larger axis
    moves one tile per step, and each boundary crossing touches every cell
    incident to it, so a ray through a corner touches all three cells
    there, any of which can stop it (boundary_event).
    """
    q = RAY_FRACTION
    vx, vy = dx * q, dy * q
    largest = max(abs(vx), abs(vy))
    if not largest:
        return ()
    hx = (abs(vx) * q + largest // 2) // largest * (1 if vx >= 0 else -1)
    hy = (abs(vy) * q + largest // 2) // largest * (1 if vy >= 0 else -1)
    sx, sy = (1 if hx > 0 else -1), (1 if hy > 0 else -1)
    fx = fy = q // 2
    x = y = 0
    cells: list[tuple[int, int]] = []
    for _ in range(reach):
        budget = q
        for _ in range(7):
            if budget <= 0:
                break
            options = []
            if hx:
                options.append(((q - fx) if hx > 0 else fx, abs(hx), 1))
            if hy:
                options.append(((q - fy) if hy > 0 else fy, abs(hy), 2))
            num, den, axes = options[0]
            for option_num, option_den, option_axes in options[1:]:
                if option_num * den < num * option_den:
                    num, den, axes = option_num, option_den, option_axes
                elif option_num * den == num * option_den:
                    axes |= option_axes
            if num * q > budget * den:
                fx += _ray_advance(hx, budget, q)
                fy += _ray_advance(hy, budget, q)
                break
            fx += _ray_advance(hx, num, den)
            fy += _ray_advance(hy, num, den)
            budget -= (num * q + den - 1) // den
            for subset in (1, 2, 3):
                if subset & axes == subset:
                    cell = (x + (sx if subset & 1 else 0),
                            y + (sy if subset & 2 else 0))
                    if cell not in cells:
                        cells.append(cell)
            if axes & 1:
                fx = 0 if hx > 0 else q
                x += sx
            if axes & 2:
                fy = 0 if hy > 0 else q
                y += sy
    return tuple(cells)


def ray_split(dx: int, dy: int, reach: int
              ) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
    """A ray at offset (dx, dy)'s cells (ray_cells, out to reach) before the
    target cell, and those after it. Off the exact line, the cells no
    farther than the target (Chebyshev) come before it."""
    cells = list(ray_cells(dx, dy, reach))
    if (dx, dy) in cells:
        index = cells.index((dx, dy))
        return cells[:index], cells[index + 1:]
    span = max(abs(dx), abs(dy))
    return ([cell for cell in cells
             if max(abs(cell[0]), abs(cell[1])) <= span],
            [cell for cell in cells
             if max(abs(cell[0]), abs(cell[1])) > span])


# Cone spells. cast_cone (server/spell_util.c) aims the cone at the
# caster's selected visible target, whatever direction byte is sent: the
# axis is the exact vector to it. Only without a target does the direction
# byte (an eight-way axis) count. Holy word is a cone too, with other
# numbers; the farm never fields it.
CONE_SPELL = re.compile(r"\b(?:firestorm|icestorm)\b", re.I)
# Hits a stationary monster takes per cast by its ring (the propagation
# step count from her square, 1 to 5). The cone's fire tiles (types/cone.c)
# hit their square each tick, losing 2 hp a tick from the ring's starting
# hp of 5, 4, 3, 2, 1 (spellist.h bdur 5; propagation.c gives each ring
# its parent's hp after the decrement plus one), and ring 5 dies before
# it can spread. Walking onto a burning tile adds a hit (move_on), which
# this leaves out.
CONE_RING_HITS = (3, 3, 2, 2, 1)
CONE_REACH = len(CONE_RING_HITS)
# The attack type each cone deals (server/attack.c attack_name): what its
# hit lines name ("You hit X for N (P) with fire.") and what protects from it.
CONE_ELEMENTS = (("firestorm", "fire"), ("icestorm", "cold"))
# The action timer a cone cast answers with: Wizardry's skill time (1 tick)
# plus the spell's time (8, spellist.h), at 8 ticks a second
# (socket_command_fire). A cast whose cone found no clear first step fails
# without its SP and answers with the skill tick alone.
CONE_TIMER_TICKS = 9
# The spells she casts whose own timer is longer (include/spellist.h time,
# and one).
SPELL_TIMER_TICKS = {"bullet swarm": 87}
CONE_FAILED_TIMER_TICKS = 1
# The live server's tick at its default speed (MAX_TIME, 125 ms): any
# answer within half a tick of the cone's is the cone's. A server running
# at another speed is not supported by that check.
SERVER_TICK_SECONDS = 0.125
CONE_HIT_MESSAGE = re.compile(
    r"^You hit (.+?) for (\d{1,9}) \(-?\d{1,9}\) with (.+?)\.$", re.I)


def cone_spell(spell: Item | None) -> bool:
    """Whether a directional spell is a cone the server aims at its target."""
    return bool(
        spell is not None and
        int(spell.extra.get("flags", 0) or 0) & c.SPELL_DESC_DIRECTION and
        CONE_SPELL.search(spell.name))


def cone_step_in_wedge(axis: tuple[int, int], step: tuple[int, int]) -> bool:
    """in_cone (server/propagation.c): a step within 45 degrees of the
    axis, 2 dot^2 >= |axis|^2 |step|^2 with a positive dot product."""
    ax, ay = axis
    dx, dy = step
    norm = ax * ax + ay * ay
    dot = ax * dx + ay * dy
    return norm == 0 or (
        dot > 0 and 2 * dot * dot >= norm * (dx * dx + dy * dy))


def cone_aligned(dx: int, dy: int) -> bool:
    """Whether an axis lies on one of the eight exact lines: then three step
    directions pass in_cone (a 90-degree wedge, rings of 2k+1 tiles, 35 in
    all); any other angle passes two (a 45-degree wedge of k+1, 20)."""
    return bool((dx or dy) and (not dx or not dy or abs(dx) == abs(dy)))


@lru_cache(maxsize=1024)
def _cone_steps(axis: tuple[int, int]) -> tuple[tuple[int, int], ...]:
    return tuple((dx, dy) for dy in (-1, 0, 1) for dx in (-1, 0, 1)
                 if (dx or dy) and cone_step_in_wedge(axis, (dx, dy)))


def cone_rings(axis: tuple[int, int],
               blocked: Callable[[int, int], bool],
               reach: int = CONE_REACH) -> dict[tuple[int, int], int]:
    """The cells a cone aimed along ``axis`` burns, with their ring.

    Offsets from the caster -> ring (1 to ``reach``). A port of
    propagation_cone and expand (server/propagation.c): a breadth-first
    flood from her own square (which burns nothing), one ring per step,
    each step one of the in-wedge directions (cone_step_in_wedge, the
    same for every cell) and each cell admitted once. A step must pass
    spatial_ray_clear's combat policy: ``blocked`` (a wall or closed door
    at that offset) stops it, and a diagonal step also needs both cells
    beside it clear (no corner cutting). Creatures never stop it. No
    clear first step means the cast fails: the result is then empty.
    """
    if not axis[0] and not axis[1]:
        return {}
    steps = _cone_steps(axis)
    rings: dict[tuple[int, int], int] = {}
    seen = {(0, 0)}
    frontier = [(0, 0)]
    for ring in range(1, reach + 1):
        spread = []
        for x, y in frontier:
            for dx, dy in steps:
                cell = (x + dx, y + dy)
                if (cell in seen or blocked(*cell) or
                        (dx and dy and (blocked(x + dx, y) or
                                        blocked(x, y + dy)))):
                    continue
                seen.add(cell)
                rings[cell] = ring
                spread.append(cell)
        frontier = spread
    return rings


def cone_hits(ring: int | None) -> int:
    """Hits a stationary monster in ``ring`` takes from one cast."""
    return CONE_RING_HITS[ring - 1] if ring and 0 < ring <= CONE_REACH else 0


def cone_element(spell_name: str) -> str:
    """The attack type a cone spell deals ("fire", "cold"), or ""."""
    folded = spell_name.casefold()
    return next((element for name, element in CONE_ELEMENTS
                 if name in folded), "")


@lru_cache(maxsize=1)
def authored_cone_immunities() -> dict[str, frozenset[str]]:
    """Folded monster names -> the cone elements (fire, cold) the locked
    content makes them immune to (protect_fire or protect_cold 100 or more
    on the monster archetype: the seraph, fire demons and dragons, the lava
    golem, fire elementals, ...). The server resets a monster's protections
    to its archetype's on every update (living_update_monster), so the
    archetype is authoritative; a monster renamed on its map is matched
    only by its archetype's name. Loaded once; without content, none."""
    try:
        records = load_archetypes()
    except Exception as error:
        log.warning("authored immunities unavailable: %s", error)
        return {}
    immune: dict[str, frozenset[str]] = {}
    for arch, record in records.items():
        attrs = record.get("attrs", {}) or {}
        if str(attrs.get("type", "")).strip() != str(c.TYPE_MONSTER):
            continue
        elements = set()
        for element in ("fire", "cold"):
            try:
                if int(attrs.get(f"protect_{element}", 0) or 0) >= 100:
                    elements.add(element)
            except (TypeError, ValueError):
                continue
        if not elements:
            continue
        for name in (str(attrs.get("name") or ""), arch.replace("_", " ")):
            folded = name.casefold().strip()
            if folded:
                immune[folded] = frozenset(elements)
    return immune


def cone_damage_since(client: AtrinikClient, since: float,
                      element: str) -> dict[str, bool]:
    """Her hit lines with ``element`` since ``since`` (wall clock), by the
    folded name they hit -> whether any of them did damage: an immune
    creature still gets a line, "for 0" (send_attack_msg)."""
    hits: dict[str, bool] = {}
    for entry in reversed(getattr(client.state, "messages", ())):
        if len(entry) <= 3 or float(entry[0]) < since:
            break
        match = CONE_HIT_MESSAGE.match(str(entry[3]))
        if match and match.group(3).casefold() == element:
            name = match.group(1).casefold().strip()
            hits[name] = hits.get(name, False) or int(match.group(2)) > 0
    return hits


def own_hits_since(client: AtrinikClient, since: float) -> tuple[bool, bool]:
    """Whether she did damage, and whether she killed, since ``since``
    (wall clock), by her own hit and kill lines, any attack's."""
    hurt = killed = False
    for entry in reversed(getattr(client.state, "messages", ())):
        if float(entry[0]) < since:
            break
        text = str(entry[-1])
        match = CONE_HIT_MESSAGE.match(text)
        hurt = hurt or bool(match and int(match.group(2)))
        killed = killed or text.startswith("You killed ")
    return hurt or killed, killed


def melee_intended(client: AtrinikClient, seconds: float = 2.0) -> bool:
    """Whether something turned combat on on purpose this recently (her
    last combat order was on: a sword breakout, a stand, navigation's
    travel defence or another survival fight; AtrinikClient.set_combat
    notes it). The caster combat guard then stands aside."""
    at = float(getattr(client, "combat_on_requested_at", 0.0) or 0.0)
    return bool(at) and time.monotonic() - at < seconds


@dataclass(frozen=True)
class ConeShot:
    """One cone cast aimed at a target (FarmTask.cone_shot).

    ``x``, ``y`` are the target's view square and ``ring`` its ring (its
    hits are cone_hits(ring)); ``covered`` holds the fighters inside the
    cone, the target first, and ``hits`` their hits summed; ``bystanders``
    counts the other hostiles inside, which the cast would wake, and
    ``dangerous`` those of them that are authored casters or out-of-league
    kinds. A fighter the cone cannot hurt (immune, or casts at it did
    nothing) is covered for no hits.
    """
    target_id: int
    x: int
    y: int
    direction: int
    distance: int
    ring: int
    aligned: bool
    covered: tuple[int, ...]
    hits: int
    bystanders: int
    # Bystanders inside that are authored casters, out-of-league kinds or
    # creatures no cone may burn (FarmTask.spared).
    dangerous: int = 0
    # The deepest ring a covered fighter stands in (when its hit lands).
    deepest: int = 0


# Storm pulls (COMBAT.md, "Storm pull planner"): a fielded cone caster
# gathers a small group of chasers into one wedge and casts at it.
#
# A monster drops her as its enemy after this many of its own moves with
# her MAX_AGGRO_RANGE tiles or more away (types/monster.c, global.h):
# about 6 s for goblins and 8 s for orcs.
MAX_AGGRO_TIME = 12
# Firestorm's and Icestorm's base damage (spellist.h bdam).
CONE_BASE_DAMAGE = 3


def monster_max_hp(base_maxhp: int, level: int) -> int:
    """A monster's maximum health from its authored maxhp and its level
    (living_update_monster, server/living.c)."""
    base = max(0, int(base_maxhp))
    level = max(0, int(level))
    return (base * (level + 3) + (level // 2) * base) // 10


def cone_hit_damage(skill_level: int, protection: int = 0) -> float:
    """The mean damage of one cone hit at this Wizardry level on a monster
    with this protection against the cone's element.

    SP_level_dam_adjust (server/spell_util.c): bdam times LEVEL_DAMAGE
    (0.75 + level / 4), rolled once a cast between 80% (rounded) and all of
    it; then the target's protection takes its share (attack.c: dam x
    (100 - protection) / 100; a negative one adds). Pow from 16 and fire
    attunement add to it; leaving them out errs low.
    """
    damage = CONE_BASE_DAMAGE * (0.75 + 0.25 * max(0, int(skill_level)))
    mean = (int(damage * 0.8 + 0.5) + int(damage)) / 2
    return mean * (100 - min(100, int(protection))) / 100


@lru_cache(maxsize=1)
def authored_cone_protections() -> dict[str, dict[str, int]]:
    """Folded monster names -> their archetype's protection against each
    cone element (fire, cold) where it is not 0: the server resets a
    monster's protections to its archetype's (living_update_monster).
    Loaded once; without content, none."""
    try:
        records = load_archetypes()
    except Exception as error:
        log.warning("authored protections unavailable: %s", error)
        return {}
    table: dict[str, dict[str, int]] = {}
    for arch, record in records.items():
        attrs = record.get("attrs", {}) or {}
        if str(attrs.get("type", "")).strip() != str(c.TYPE_MONSTER):
            continue
        values = {}
        for element in ("fire", "cold"):
            try:
                value = int(attrs.get(f"protect_{element}", 0) or 0)
            except (TypeError, ValueError):
                continue
            if value:
                values[element] = value
        if not values:
            continue
        for name in (str(attrs.get("name") or ""), arch.replace("_", " ")):
            folded = name.casefold().strip()
            if folded:
                table[folded] = values
    return table


def storm_casts_needed(healths: Sequence[int], hit: float) -> int:
    """Cone casts to kill a gathered group with these healths at ``hit``
    damage a hit.

    At worst the chasers line up behind each other in her wedge (a
    corridor): one a ring, so the nearest two take 3 hits a cast and the
    next two take 2 (CONE_RING_HITS), the weakest in front. Each death
    moves the rest up. An open room bunches them closer, so this errs
    high.
    """
    if hit <= 0:
        return 10 ** 6
    left = sorted(max(1, math.ceil(hp / hit)) for hp in healths if hp > 0)
    casts = 0
    while left:
        casts += 1
        left = [need - (CONE_RING_HITS[index] if index < CONE_REACH else 0)
                for index, need in enumerate(left)]
        left = [need for need in left if need > 0]
    return casts


def storm_group_cap(health: int, casts: int, hit: float, spare: int,
                    largest: int) -> int:
    """The most monsters of this health, from 2 to ``largest``, whose
    gathered kill (storm_casts_needed, plus ``spare`` casts) ``casts``
    pay; 0 when two are too many."""
    return max((size for size in range(2, largest + 1)
                if storm_casts_needed((health,) * size, hit) + spare <= casts),
               default=0)


def senses(node, monster: tuple[int, int], her: tuple[int, int],
           radius: int) -> bool:
    """Whether a monster on world square ``monster`` senses her on ``her``
    (find_nearest_enemy, server/monster.c): within its range measured as
    isqrt(dx^2 + dy^2), and in sight. Sight is the authored map's: no wall
    or door on the ray between them (terrain.covered over cover_cells; the
    server's ray stops at tiles that block view, perception.c). Without a
    map node, range alone."""
    dx, dy = her[0] - monster[0], her[1] - monster[1]
    if math.isqrt(dx * dx + dy * dy) > radius:
        return False
    return not terrain.covered(node, monster, her, cover_cells)


def one_wedge(offsets: Sequence[tuple[int, int]]) -> bool:
    """Whether one cone aimed at one of these offsets from her takes in
    all of them on open ground, however far (cone_rings out to the
    farthest): the server aims the cone at her selected target, so the
    axis is one of theirs. Two chasers at right angles beside her (north
    and west) fit no such cone."""
    if not offsets:
        return False
    reach = max(max(abs(dx), abs(dy)) for dx, dy in offsets)
    return any(
        all(offset in rings for offset in offsets)
        for rings in (cone_rings(axis, lambda x, y: False, reach)
                      for axis in offsets if axis != (0, 0)))


@dataclass
class StormPull:
    """A storm pull in progress (FarmTask.storm_pull_tick).

    When it began; the chasers it planned for; the casts her SP and
    crystal paid then and the casts the planned group needed; the storm
    group's square she pulled from (None for a pack met elsewhere); the
    most chasers seen; the gather steps taken; when she turned to cast (0
    while gathering); and her cone cast count at the start.
    """
    started: float
    planned: int
    budget: int
    need: int
    goal: tuple[int, int] | None = None
    most: int = 0
    steps: int = 0
    turned_at: float = 0.0
    casts_at_start: int = 0


def cover_cells(dx: int, dy: int) -> list[tuple[int, int]]:
    """The cells an aimed bullet at offset (dx, dy) crosses before it,
    exactly as FarmTask.bullet_ray_clear tests them (its BULLET_RANGE, or
    farther for a farther target): what gives cover (terrain.covered)."""
    return ray_split(dx, dy, max(FarmTask.BULLET_RANGE, abs(dx), abs(dy)))[0]


def seam_escape(node, point: tuple[int, int], side: tuple[int, int],
                blocked=(), depth: int = 4) -> tuple[int, int]:
    """How far from the seam edge, and over how many squares, she can get
    within ``depth`` steps from ``point`` on ``node``, a map tiled on
    ``side`` of hers (low_health_retreat's seam step). Running along the
    seam is no escape, so the depth is the distance from that edge."""
    def away(square: tuple[int, int]) -> int:
        reach = []
        if side[0]:
            reach.append(node.width - 1 - square[0] if side[0] < 0
                         else square[0])
        if side[1]:
            reach.append(node.height - 1 - square[1] if side[1] < 0
                         else square[1])
        return min(reach)

    excluded = set(blocked) | set(getattr(node, "occupied", ()))
    excluded.discard(point)
    queue = deque(((point, 0),))
    seen = {point}
    while queue:
        current, distance = queue.popleft()
        if distance >= depth:
            continue
        for dx, dy in c.DIRECTION_DELTAS.values():
            nxt = current[0] + dx, current[1] + dy
            if nxt in seen or nxt in excluded or not node.walkable(*nxt):
                continue
            seen.add(nxt)
            queue.append((nxt, distance + 1))
    return max(away(square) for square in seen), len(seen) - 1


def tiled_neighbours(graph, node) -> dict[tuple[int, int], Any]:
    """The maps seamlessly tiled to node's sides and corners, by direction
    (terrain.tile_directions), as world-graph nodes."""
    nodes = getattr(graph, "nodes", None) or {}
    if node is None:
        return {}
    return {direction: nodes[path]
            for direction, path in terrain.tile_directions(node).items()
            if path in nodes}


def seam_square(node, neighbours: dict, x: int, y: int):
    """(map node, x, y) for square (x, y) in node's coordinates: node itself
    inside it, else the map tiled on that side or corner, in its own
    coordinates; None where no map continues."""
    side_x = -1 if x < 0 else 1 if x >= node.width else 0
    side_y = -1 if y < 0 else 1 if y >= node.height else 0
    if not side_x and not side_y:
        return node, x, y
    other = neighbours.get((side_x, side_y))
    if other is None:
        return None
    return (other,
            x + other.width if side_x < 0 else
            x - node.width if side_x > 0 else x,
            y + other.height if side_y < 0 else
            y - node.height if side_y > 0 else y)


def area_caster_identities(node, neighbours: dict) -> frozenset[str]:
    """Authored caster kinds of node and of the maps tiled to it: a caster
    spawned across a seam (the Underground City's orc sorcerers on 1_2,
    beside the 1_3 farm) shoots into her map as freely as one on it."""
    identities = set(getattr(node, "caster_identities", ()) or ())
    for other in neighbours.values():
        identities.update(getattr(other, "caster_identities", ()) or ())
    return frozenset(identities)


def wall_covers(node, neighbours: dict, caster: tuple[int, int],
                square: tuple[int, int]) -> bool:
    """Whether an authored wall stops an aimed projectile from caster to
    square (both in node's coordinates, across seams). The cells are the
    server's projectile flight before the target (cover_cells, from the
    caster); a monster also needs sight of her to cast at all
    (monster_cast_spell, types/monster.c), which a wall on that line takes
    away too. Doors do not count: monsters open them."""
    dx, dy = square[0] - caster[0], square[1] - caster[1]
    if not dx and not dy:
        return False
    for cell_x, cell_y in cover_cells(dx, dy):
        found = seam_square(node, neighbours, caster[0] + cell_x,
                            caster[1] + cell_y)
        if found is not None and (found[1], found[2]) in found[0].blocked:
            return True
    return False


def latest_aimed_spell_hit(client: AtrinikClient,
                           seconds: float) -> float | None:
    """When an aimed projectile spell (magic bullet and the like) last hit
    her within this window (wall clock), or None. The server names the
    missile, not its caster, in the hit ("magic bullet hit you for 65 (0)
    weapon magic damage.")."""
    cutoff = time.time() - seconds
    for entry in reversed(getattr(client.state, "messages", ())):
        if float(entry[0]) < cutoff:
            break
        if not self_improvement.from_server(entry):
            continue
        match = re.match(r"(.+?) hit you\b", str(entry[-1]).strip(), re.I)
        if match and AIMED_PROJECTILE_SPELL.fullmatch(
                match.group(1).strip()):
            return float(entry[0])
    return None

def healing_outpaced(client: AtrinikClient, seconds: float = 8.0) -> bool:
    """Whether she lost health across at least two recent heals.

    Live, one charred treant (27-33 impact a hit) out-damaged chained
    minor healing (9-21 a cast) until she died. Only what happened from
    the first heal in the window on counts: the hits that pushed her under
    the heal threshold came before it. Healing has stopped keeping up when
    the hits taken since that heal are at least what the later heals
    restored, so her health at the latest heal is no higher than at the
    first.
    """
    now = time.time()
    messages = [entry for entry in getattr(client.state, "messages", ())
                if float(entry[0]) >= now - seconds and
                self_improvement.from_server(entry)]
    heals = [(float(entry[0]), int(match.group(1))) for entry in messages
             if (match := HEALED_MESSAGE.match(str(entry[-1]).strip()))]
    if len(heals) < 2:
        return False
    first = heals[0][0]
    damage = sum(self_improvement.hits_between(
        [entry for entry in messages if float(entry[0]) > first],
        first, now + 1.0).values())
    return damage >= sum(amount for _, amount in heals[1:])


def recent_damage_taken(client: AtrinikClient, seconds: float) -> int:
    """The damage creatures' hits did to her in the last ``seconds`` (wall
    clock): the "<who> hit you for N" lines, newest first."""
    cutoff = time.time() - seconds
    damage = 0
    for entry in reversed(getattr(client.state, "messages", ())):
        if float(entry[0]) < cutoff:
            break
        if not self_improvement.from_server(entry):
            continue
        hit = self_improvement.parse_hit(str(entry[-1]))
        if hit:
            damage += hit[1]
    return damage


def heals_losing(client: AtrinikClient, ceiling: float,
                 seconds: float = 12.0, losing_heals: int = 3,
                 stalled_heals: int = 4) -> bool:
    """Whether her heals are losing a fight she is still in.

    Live, on 2026-11-23, charred treants held her between 19% and 39%
    for half a minute while she cast minor healing every 2 s, until one
    burst killed her. Two signs, from the first heal in the window on:

    - losing: at least ``losing_heals`` heals, and the hits taken since
      the first are at least what the later heals restored
      (healing_outpaced over a longer window and more heals);
    - stalled: at least ``stalled_heals`` heals, and her health never
      rose above ``ceiling`` in between (her vitals samples, and her
      health now; no samples, no stall). Heals that only hold her that
      low are a stalemate a burst ends.
    """
    now = time.time()
    messages = [entry for entry in getattr(client.state, "messages", ())
                if float(entry[0]) >= now - seconds and
                self_improvement.from_server(entry)]
    heals = [(float(entry[0]), int(match.group(1))) for entry in messages
             if (match := HEALED_MESSAGE.match(str(entry[-1]).strip()))]
    if len(heals) < min(losing_heals, stalled_heals):
        return False
    first = heals[0][0]
    if len(heals) >= losing_heals:
        damage = sum(self_improvement.hits_between(
            [entry for entry in messages if float(entry[0]) > first],
            first, now + 1.0).values())
        if damage >= sum(amount for _, amount in heals[1:]):
            return True
    if len(heals) < stalled_heals:
        return False
    stats = client.state.stats
    ratios = [int(stats.get("hp", 0) or 0) /
              max(1, int(stats.get("maxhp", 1) or 1))]
    ratios.extend(
        float(row[1]) / max(1.0, float(row[2]))
        for row in getattr(client, "vitals", ())
        if len(row) >= 3 and float(row[0]) >= first)
    # Without samples since the first heal, her health now proves nothing.
    return len(ratios) > 1 and max(ratios) <= ceiling


def _replaced_protections(client: AtrinikClient, item: Item) -> list[tuple[str, float]]:
    """The protections shown on what she wears in this item's slot (itself,
    when worn). For a ring she does not wear, none: which of two it would
    replace is not known here, and that only favours the ones she wears."""
    worn = ([item] if item.flags & c.ITEM_APPLIED else
            [] if item.item_type == c.TYPE_RING else
            [other for other in client.state.inventory
             if other.item_type == item.item_type and other.flags & c.ITEM_APPLIED])
    return [pair for shown in (parse_description(other.name) for other in worn)
            if shown is not None for pair in shown.protections]


def shown_defence(client: AtrinikClient, item: Item) -> int:
    """What the protections and specials in an item's name are worth to her."""
    shown = parse_description(item.name)
    return 0 if shown is None else round(defence_worth(
        protection_need.points(client), shown.protections, shown.specials,
        off=_replaced_protections(client, item)))


def carried_gear_score(client: AtrinikClient, policy: "InventoryPolicy"
                       ) -> Callable[[Item], int]:
    """The name-based score: gear_score plus its archetype's base score.
    GearScorer falls back to it for gear with no examine data."""
    def score(item: Item) -> int:
        prototype = BuyShopUpgradeTask._prototype(client, item)
        return (policy.gear_score(item) + shown_defence(client, item) +
                (prototype.base_score if prototype is not None else 0))
    return score


# How long a change in whether her recall works must hold before gear
# scoring follows it, so a wand's charge read or a retry window does not
# flip her speed weight back and forth.
GEAR_RECALL_HOLD_SECONDS = 120.0


def working_recall(client: AtrinikClient,
                   clock: Callable[[], float] = time.monotonic) -> bool:
    """Whether a recall source of hers works, as gear scoring sees it:
    navigation's has_working_recall, changed only once the new answer has
    held for GEAR_RECALL_HOLD_SECONDS (kept on the client as
    ``gear_recall``); True when it cannot be read."""
    try:
        from .navigation import has_working_recall
        now_working = bool(has_working_recall(client))
    except Exception:            # a scoring input must never stop her
        now_working = True
    now = clock()
    held = getattr(client, "gear_recall", None)
    if not isinstance(held, dict):
        held = {"value": now_working, "pending": None, "since": now}
        with contextlib.suppress(AttributeError):
            client.gear_recall = held
        return now_working
    if now_working == held["value"]:
        held["pending"] = None
    elif held["pending"] != now_working:
        held["pending"], held["since"] = now_working, now
    elif now - held["since"] >= GEAR_RECALL_HOLD_SECONDS:
        held["value"], held["pending"] = now_working, None
    return held["value"]


def gear_scorer(client: AtrinikClient, policy: "InventoryPolicy",
                fallback: Callable[[Item], int] | None = None, *,
                weight_for: str = WEIGHT_NONE) -> GearScorer:
    """The one gear decider (equipment.GearScorer) for the equip loop, shop
    upgrades and the surplus sale, styled by ``policy.gear_style``.
    ``weight_for`` says which items' weight the decision changes."""
    return GearScorer(client, policy,
                      fallback or carried_gear_score(client, policy),
                      recall=working_recall(client), weight_for=weight_for)


def wand_charges(client: AtrinikClient) -> dict[int, int]:
    """Known charges per wand tag, learned from examine text and use."""
    charges = getattr(client, "wand_charges", None)
    if charges is None:
        charges = client.wand_charges = {}
    return charges


# An empty wand is tried once more after this long, in case one of the same
# name took its place.
EMPTY_WAND_RECHECK_SECONDS = 24 * 3600.0


def note_empty_wands(client: AtrinikClient, name: str, count: int) -> None:
    """Keep in her memory that ``count`` wands of this name are empty (0
    forgets it): by casefolded name, as a reconnect changes tags, and
    across restarts, where each empty one used to cost one more try."""
    names = dict(getattr(client.state, "empty_wands", {}))
    if count > 0:
        names[name.casefold()] = count, time.time()
    elif names.pop(name.casefold(), None) is None:
        return
    client.state.empty_wands = names
    save = getattr(client, "save_empty_wands", None)
    if save is not None:
        save()


def empty_wands(client: AtrinikClient) -> set[int]:
    """The tags of her wands known to be empty: those that said poof on
    this connection, and all of one name while she carries no more of it
    than were empty before (``note_empty_wands``). Once she carries more, the
    name says nothing: selling the empty one would leave the full one."""
    wands = [item for item in client.state.inventory
             if item.item_type == c.TYPE_WAND]
    carried = Counter(item.name.casefold() for item in wands)
    names = getattr(client.state, "empty_wands", {})
    if client.state.inventory:
        # Sold or given away, or a new one came: it starts unknown.
        for name in [name for name, (count, _) in names.items()
                     if not 0 < carried[name] <= count]:
            note_empty_wands(client, name, 0)
        names = getattr(client.state, "empty_wands", {})
    now = time.time()
    known = {name for name, (count, at) in names.items()
             if 0 < carried[name] <= count and
             now - at < EMPTY_WAND_RECHECK_SECONDS}
    return {item.tag for item in wands if wand_known_empty(client, item) or
            item.name.casefold() in known and not wand_charges(client).get(item.tag)}


def wand_poof_names(client: AtrinikClient, tag: int, match: re.Match) -> bool:
    """Whether a WAND_EMPTY_MESSAGE match can be the wand ``tag``'s: the
    server names the wand's own name (types/wand.c), which her item's
    name contains; an unknown item is not ruled out."""
    item = (getattr(client.state, "items", None) or {}).get(tag)
    return item is None or match.group(1).casefold() in item.name.casefold()


def observe_wand_feedback(client: AtrinikClient, tag: int,
                          since: float) -> bool:
    """Learn a wand's charges from server text after it was examined or used.

    Only an identified wand's examine text says "It has N charges left."
    (types/player.c), and firing an empty one says "The <name> says poof."
    (types/wand.c). The caller names the one wand it just examined or
    fired, so the text is attributed to that wand alone. Returns whether
    it said poof.
    """
    empty = False
    for entry in getattr(client.state, "messages", ()):
        if float(entry[0]) < since or not self_improvement.from_server(entry):
            continue
        text = str(entry[-1]).strip()
        match = WAND_CHARGES_MESSAGE.match(text)
        if match:
            wand_charges(client)[tag] = int(match.group(1))
        elif ((poof := WAND_EMPTY_MESSAGE.match(text)) and
              wand_poof_names(client, tag, poof)):
            wand_charges(client)[tag] = 0
            empty = True
    return empty


def wand_known_empty(client: AtrinikClient, item: Item) -> bool:
    """Whether a wand is known to have no charges left."""
    return (item.item_type == c.TYPE_WAND and
            wand_charges(client).get(item.tag) == 0)


# Attempts without an answer after which a scroll of recharge is given up
# (FarmTask.recharge_recall_wand).
RECHARGE_SCROLL_ATTEMPTS = 3
_BAD_ITEM_FLAGS = c.ITEM_UNPAID | c.ITEM_CURSED | c.ITEM_DAMNED


def recharge_failures(client: AtrinikClient) -> dict[int, int]:
    """Attempts without an answer per scroll-of-recharge tag."""
    failures = getattr(client, "recharge_failures", None)
    if failures is None:
        failures = client.recharge_failures = {}
    return failures


def usable_recharge_scroll(client: AtrinikClient) -> Item | None:
    """A scroll of recharge she can read on a wand: identified, paid,
    neither cursed nor damned, and not given up after
    RECHARGE_SCROLL_ATTEMPTS. The one test behind reading one
    (FarmTask.recharge_recall_wand) and recall shopping's
    (FarmCircuitTask._empty_recall_wand)."""
    policy = InventoryPolicy()
    failures = recharge_failures(client)
    return next((
        item for item in client.state.inventory
        if item.item_type == c.TYPE_SCROLL and
        re.search(r"\brecharge\b", item.name, re.I) and
        policy.identified(item) and not item.flags & _BAD_ITEM_FLAGS and
        failures.get(item.tag, 0) < RECHARGE_SCROLL_ATTEMPTS), None)


def recall_wands(client: AtrinikClient) -> list[Item]:
    """Her identified, paid, uncursed recall wands, the one she keeps
    first: one not known empty, the most charges, the highest level. The
    rest are spares the circuit stores or sells
    (FarmCircuitTask._storable_items, _sell_tags)."""
    policy = InventoryPolicy()
    charges = wand_charges(client)

    def level(item: Item) -> int:
        match = re.search(r"\(lvl (\d+)\)", item.name)
        return int(match.group(1)) if match else 0
    wands = [item for item in client.state.inventory
             if item.item_type == c.TYPE_WAND and
             re.search(r"\bword of recall\b", item.name, re.I) and
             policy.identified(item) and not item.flags & _BAD_ITEM_FLAGS]
    return sorted(wands, key=lambda item: (
        wand_known_empty(client, item), -int(charges.get(item.tag, 0) or 0),
        -level(item), item.tag))


def empty_recall_wand(client: AtrinikClient) -> Item | None:
    """The recall wand she keeps (recall_wands), when it is known to be
    empty: the one a scroll of recharge goes to. None while it works, so
    no recharge is read or bought for a spare."""
    wands = recall_wands(client)
    return wands[0] if wands and wand_known_empty(client, wands[0]) else None


def recall_waiting(client: AtrinikClient) -> bool:
    """Whether a recall is waiting for her action timer to run out.

    This is recall mode (FarmTask.recall_pending_step): every swing or cast
    restarts the timer the recall waits for (the server's action_attack),
    so nothing that attacks or casts runs meanwhile: no combat mode, no
    fight branch, no healing spell. Steps, potions and scrolls, which
    leave the timer alone, still run.
    """
    return float(getattr(client, "recall_waiting_until", 0.0) or 0.0) > time.monotonic()


def heal_waiting(client: AtrinikClient) -> bool:
    """Whether a healing cast waits, combat off, for her action timer
    (SafetyPolicy._heal). Like recall mode, nothing that swings or casts
    runs meanwhile, since it would restart that timer (low_health_retreat
    makes no stand, breakout or cast); steps and potions still run."""
    return float(getattr(client, "heal_waiting_until", 0.0) or 0.0) > time.monotonic()


def caster_combat_hold(client: AtrinikClient) -> bool:
    """Whether a fielded cone caster's farm keeps combat mode off
    (FarmTask.hold_caster_combat_off, renewed each tick): no heal turns it
    back on, since an automatic swing would switch her skill and hold her
    next cast for her weapon's delay."""
    return float(getattr(client, "caster_combat_hold_until", 0.0) or 0.0) > time.monotonic()


def offensive_cast_pending(client: AtrinikClient) -> bool:
    """Whether a fielded cone caster's cast still awaits the server's
    answer (FarmTask.send_cone_cast, cast_timer_ready). A healing cast sent
    meanwhile would be dropped if the cone was taken, or answer for it if
    the cone was dropped, so it waits (SafetyPolicy._heal)."""
    return float(getattr(client, "offensive_cast_pending_until", 0.0) or 0.0) > time.monotonic()


def install_caster_combat_guard(client: AtrinikClient) -> None:
    """Answer the server's retarget at once while a fielded cone caster
    keeps combat off (caster_combat_hold), or a healing cast (heal_waiting)
    or a recall (recall_waiting) waits for her action timer.

    A damaging hit while her combat mode is off selects the attacker and
    turns it on (attack_player_retarget: no target is active with combat
    off), and her next player tick runs her queued commands and then the
    automatic swing (socket_server_handle_client, then the auto-melee
    check). Her farm tick may come too late for the swing at the end of her
    action timer; this handler sends combat off as the target packet
    arrives. Installed once per client; it acts only during the hold or a
    heal's wait. A heal's wait lost its cast the same way: live, on
    2026-12-07, 18 minor-healing casts in an hour of pack fights went
    unanswered, the swing at the end of her timer having restarted it. Its
    combat-off keeps the heal's pending restore (heal_combat_force), so
    combat comes back on after the cast as before. It narrows the race but
    does not close it (COMBAT.md, "Heals in melee"); a cast still lost is
    retried (_settle_heal).
    """
    if getattr(client, "_caster_combat_guard", False):
        return
    add_handler = getattr(client, "add_handler", None)
    if add_handler is None:
        return

    async def guard(event) -> None:
        if (getattr(event, "kind", "") != "target" or
                not getattr(client.state, "combat", False)):
            return
        if recall_waiting(client):
            # Live, 2026-12-26: a hit turned combat on 0.12 s before her
            # timer ran out, the swing took it, and the recall fired 3 s
            # later, 2.5 s before she died.
            await client.set_combat(False)
        elif heal_waiting(client):
            restore = getattr(client, "heal_combat_force", None)
            await client.set_combat(False)
            if restore is not None:
                _set_client(client, "heal_combat_force", restore)
        elif caster_combat_hold(client) and not melee_intended(client):
            await client.set_combat(False)

    add_handler(guard)
    _set_client(client, "_caster_combat_guard", True)


def _set_client(client: AtrinikClient, name: str, value) -> None:
    try:
        setattr(client, name, value)
    except AttributeError:
        pass


def out_of_heals_and_recall(client: AtrinikClient,
                            safety: "SafetyPolicy") -> bool:
    """Neither a usable heal (SafetyPolicy._usable_heal: an item, or a
    healing spell she has the SP for) nor a ready recall
    (FarmTask.emergency_recall_candidates). Without a recall to rely on
    (owner decision, 2026-11-22), this is when she must not engage or
    start an optional trip below UNPREPARED_HEALTH (unprepared_for_trips)."""
    return (safety._usable_heal(client) is None and
            not FarmTask.emergency_recall_candidates(client))


# Without a usable heal or a ready recall she starts no new pull, and no
# optional trip, below this share of her health (owner decision,
# 2026-11-22: a recall is not relied on; unprepared_for_trips).
UNPREPARED_HEALTH = 0.90
# An unprepared hold (the farm's rest and the circuit's optional trips)
# lasts at most this long without a gap; then she goes on as before
# (damage over time can outpace regeneration) and records
# unprepared-rest-timeout once (UnpreparedHold).
UNPREPARED_REST_LIMIT_SECONDS = 600.0
# A hold not checked for this long starts afresh when checked again: the
# gap is not waiting. Within a farm circuit that is an essential trip (the
# circuit keeps checking through fights); for a standalone FarmTask a fight
# is one too, since it checks only between fights, and restarting the cap
# after a long fight is accepted.
UNPREPARED_GAP_SECONDS = 10.0
# A hold checked within this long is under way (UnpreparedHold.holding).
UNPREPARED_FRESH_SECONDS = 3.0


def unprepared_for_trips(client: AtrinikClient,
                         safety: "SafetyPolicy | None" = None) -> bool:
    """Whether to rest before a new pull or optional trip: from
    RECALL_REQUIRED_LEVEL, below UNPREPARED_HEALTH, and
    out_of_heals_and_recall. Health regenerates passively, so the rest
    ends by itself once she is back to UNPREPARED_HEALTH."""
    stats = client.state.stats
    maxhp = int(stats.get("maxhp", 0) or 0)
    if (maxhp <= 0 or
            int(stats.get("level", 0) or 0) < RECALL_REQUIRED_LEVEL or
            int(stats.get("hp", 0) or 0) / maxhp >= UNPREPARED_HEALTH):
        return False
    return out_of_heals_and_recall(client, safety or SafetyPolicy())


class UnpreparedHold:
    """unprepared_for_trips, capped at UNPREPARED_REST_LIMIT_SECONDS of
    holding without a gap. A farm circuit owns one, shared with each farm
    it creates, so a leg change or a rebuilt farm does not reset it."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self.clock = clock
        self.since: float | None = None
        self.last_poll: float | None = None
        self.timed_out = False

    def active(self, client: AtrinikClient,
               safety: "SafetyPolicy | None" = None) -> bool:
        """Whether to hold now; False once the cap ran out, until she is
        prepared again or a gap of UNPREPARED_GAP_SECONDS passes (then the
        next hold starts afresh)."""
        now = self.clock()
        gap = (self.last_poll is not None and
               now - self.last_poll > UNPREPARED_GAP_SECONDS)
        self.last_poll = now
        if not unprepared_for_trips(client, safety):
            self.since, self.timed_out = None, False
            return False
        if self.since is None or gap:
            self.since, self.timed_out = now, False
        if now - self.since < UNPREPARED_REST_LIMIT_SECONDS:
            return True
        if not self.timed_out:
            self.timed_out = True
            recorder = getattr(client, "record_action", None)
            if recorder is not None:
                recorder("unprepared-rest-timeout",
                         f"held {now - self.since:.0f} s without a usable "
                         "heal or a ready recall; going on")
        return False

    def holding(self) -> bool:
        """Whether a hold is under way: checked just now, and neither timed
        out nor past its cap."""
        if self.since is None or self.last_poll is None or self.timed_out:
            return False
        now = self.clock()
        return (now - self.last_poll <= UNPREPARED_FRESH_SECONDS and
                now - self.since < UNPREPARED_REST_LIMIT_SECONDS)


def combat_allowed(client: AtrinikClient) -> bool:
    """The one guard every combat entry point checks: not in recall mode."""
    return not recall_waiting(client)


def effective_action_time(client: AtrinikClient,
                          now: float | None = None) -> float:
    """Return the server timer after locally applying its elapsed countdown."""
    value = max(0.0, float(
        client.state.stats.get("action_time", 0) or 0))
    observed_at = getattr(
        client.state, "stat_observed_at", {}).get("action_time", 0.0)
    if observed_at:
        now = time.monotonic() if now is None else now
        value = max(0.0, value - (now - observed_at))
    return value


def movement_ack_timeout(client: AtrinikClient) -> float:
    """Wait for an authoritative position update before retrying one step."""
    stats = client.state.stats
    action_time = effective_action_time(client)
    speed = float(stats.get("speed", 0) or 0)
    # Her speed is steps a server tick, not a second.
    speed_interval = SERVER_TICK_SECONDS / speed if speed > 0 else 0.0
    return max(1.5, action_time + 0.75, speed_interval + 0.50)


# A spell cast on a no-magic square: cast_spell() (server/spell_util.c)
# refuses every spell there, so another cast on that square only spams it.
# Live: idle on her no-magic savebed square, a starving Sera sent about
# 11,641 minor-healing casts, all answered with this.
# Word of Recall checks the same square once more (cast_wor,
# server/spell_effect.c) and answers "Something blocks your spell." instead.
SPELL_BLOCKED_MESSAGE = re.compile(
    r"^Something blocks (?:your spellcasting|your spell|"
    r"the magic of your .+)\.", re.I)
# What the server refuses on such a square: spells, and the scrolls, rods and
# wands that cast them (a read scroll turns to dust even so, types/scroll.c).
# Potions and plain items still work.
MAGIC_BLOCKED_TYPES = MAGIC_CAST_TYPES
# A blocked square is remembered this long, so walking off and back does
# not start the spam again; a message older than this is not attributed.
SPELL_BLOCK_MEMORY_SECONDS = 60 * 60.0
SPELL_BLOCK_ATTRIBUTION_SECONDS = 10.0
# A spell cast on a map flagged no-magic: cast_spell() (server/spell_util.c,
# MAP_NOMAGIC) refuses every spell anywhere on it, so the whole map is
# remembered as blocked, not just the square.
MAP_NOMAGIC_MESSAGE = re.compile(
    r"^Powerful countermagic cancels all spellcasting here!", re.I)
# A harmful spell cast where harm is forbidden (cast_spell, MAP_NOHARM or
# the square's no-harm flag; the message does not say which). It blocks only
# harmful spells: her heals still work there, her cones do not
# (harmful_magic_refused).
NO_HARM_MESSAGE = re.compile(
    r"^Powerful countermagic cancels all harmful magic here!", re.I)
# A Word of Recall that really started: cast_wor (server/spell_effect.c)
# answers with this as it inserts the delayed recall force. Without it no
# recall is coming. The server drops a fire (an older one without a
# word: FIRE_RECOVERING_MESSAGE) while the
# previous action is still recovering (socket_command_fire's action_attack
# check), and refuses one with a message on a blocked square or map,
# without mana, or from a device that cannot fire now.
RECALL_BUILDING_MESSAGE = re.compile(
    r"^You feel a force starting to build up inside you\.", re.I)
RECALL_REFUSED_MESSAGE = re.compile(
    r"^(?:Something blocks (?:your spellcasting|your spell|"
    r"the magic of your .+)|Powerful countermagic cancels .+|"
    r"You don't have enough mana|You can't cast that spell on .+|"
    r"The .+ (?:whines for a while, but nothing happens|"
    r"is impossible to handle for you))[.!]?$",
    re.I)
# What a device answers when it cannot fire now (types/rod.c): a rod out of
# charge recharges over time, and one above her skill may be usable later.
# Such a device gives way to the next recall source for this long.
RECALL_DEVICE_REFUSED_MESSAGE = re.compile(
    r"^The .+ (?:whines for a while, but nothing happens|"
    r"is impossible to handle for you)\.", re.I)
RECALL_DEVICE_RETRY_SECONDS = 20.0


def recall_apply_open(client: AtrinikClient, source: Item) -> bool:
    """Whether an apply of this recall device was sent and never seen to
    ready it. A second apply of a readied rod puts it away, so none is sent
    then: the device is fired by its tag, which works if it is readied and
    is refused (FIRE_NOT_HERS_MESSAGE) if it is not
    (FarmTask._fire_recall, _drop_recall)."""
    if source.flags & c.ITEM_APPLIED:
        if getattr(client, "recall_apply_tag", 0) == source.tag:
            _set_client(client, "recall_apply_tag", 0)
        return False
    return getattr(client, "recall_apply_tag", 0) == source.tag


async def ready_recall_device(client: AtrinikClient, source: Item) -> None:
    """Apply a recall device that is not readied, and note the apply as
    unanswered until the device shows as readied (recall_apply_open)."""
    _set_client(client, "recall_apply_tag", source.tag)
    _set_client(client, "recall_apply_at", time.monotonic())
    await client.apply(source.tag)


# An unanswered apply of a recall device holds the bow for this long.
RECALL_APPLY_SETTLE_SECONDS = 10.0


def recall_open(client: AtrinikClient) -> bool:
    """Whether a recall, any task's, is being readied, waits for her action
    timer or awaits the server's answer. An apply of her bow sent behind it
    would put the recall device away again."""
    now = time.monotonic()
    return bool(
        recall_waiting(client) or
        float(getattr(client, "recall_unanswered_until", 0.0) or 0.0) > now or
        getattr(client, "recall_apply_tag", 0) and
        now - float(getattr(client, "recall_apply_at", 0.0) or 0.0) <=
        RECALL_APPLY_SETTLE_SECONDS)


# A trip home by recall (FarmTask.start_recall_home) is given up for the
# walk when it has not landed her at her savebed this long after it began:
# readying the rod, her action timer, the answer and the force's flight
# (about 9 s for a level-17 device) fit well within it.
RECALL_HOME_TIMEOUT_SECONDS = 45.0
# What a trip home records: landed by recall, a recall given up for the
# walk, and a walk home that arrived (metrics count recall trips against
# walked ones).
RECALL_HOME = "recall-home"
RECALL_HOME_DROPPED = "recall-home-dropped"
HOME_WALK = "home-walk"
# A recall home that took a farm circuit's town trip home first, because
# the trip from her savebed is the shorter (NavigateThenTask's recall
# first, navigation.recall_first_walk).
RECALL_ERRAND = "errand-recall"
RECALL_ERRAND_DROPPED = "errand-recall-dropped"
# What each trip home's recall records once it lands, and once it is given
# up for the walk.
RECALL_RECORDS = {RECALL_HOME: RECALL_HOME_DROPPED,
                  RECALL_ERRAND: RECALL_ERRAND_DROPPED}
# From this level recall shopping buys a recall source when she can afford
# one (navigation.FarmCircuitTask._needs_recall_shopping), and a farm with
# neither a usable heal nor a ready recall rests before pulling
# (unprepared_for_trips).
RECALL_REQUIRED_LEVEL = 18


def _message_position(client: AtrinikClient) -> int:
    """The position after her newest message (GameState.message_count)."""
    state = client.state
    return (int(getattr(state, "message_offset", 0) or 0) +
            len(getattr(state, "messages", ()) or ()))


def _square(client: AtrinikClient) -> tuple[str, int, int]:
    m = getattr(client.state, "map", None)
    return (str(getattr(m, "path", "") or ""),
            int(getattr(m, "world_x", 0) or 0),
            int(getattr(m, "world_y", 0) or 0))


def spell_blocked_here(client: AtrinikClient) -> bool:
    """Whether the server has refused her spells on the square she stands on.

    The server checks the caster's own square. A refusal is attributed to
    the square of the last recent cast before it (``client.spell_cast``, recorded
    when the cast is sent), so a step taken before the answer arrives does
    not mark the wrong square; without a recorded cast, to where she stands.
    The memory lives on the client, so every safety policy shares it.

    Each refusal is also offered to ``client.note_tile_refusal``, which
    keeps it as a persistent tile fact when it certainly belongs to her
    cast (facts.py). Remembered facts never decide here: they only reorder
    healing (``SafetyPolicy._known_heal``).
    """
    blocked = getattr(client, "spell_blocked_squares", None)
    if blocked is None:
        blocked = {}
        try:
            client.spell_blocked_squares = blocked
        except AttributeError:
            pass
    state = client.state
    square = _square(client)
    now = time.monotonic()
    messages = getattr(state, "messages", None)
    if messages is not None:
        offset = int(getattr(state, "message_offset", 0) or 0)
        count = offset + len(messages)
        mark = getattr(client, "spell_block_mark", None)
        mark = offset if mark is None else int(mark)
        cast = getattr(client, "spell_cast", None)
        fresh = time.time() - SPELL_BLOCK_ATTRIBUTION_SECONDS
        note_tile_refusal = getattr(client, "note_tile_refusal", None)
        for position in range(max(mark, offset), count):
            entry = messages[position - offset]
            text = str(entry[-1]).strip()
            whole_map = bool(MAP_NOMAGIC_MESSAGE.match(text))
            no_harm = bool(NO_HARM_MESSAGE.match(text))
            if not (float(entry[0]) >= fresh and
                    self_improvement.from_server(entry) and
                    (whole_map or no_harm or SPELL_BLOCKED_MESSAGE.match(text))):
                continue
            # Only a recent cast explains the answer; otherwise it is
            # some other use, on the square she stands on.
            attributed = (cast is not None and cast[1] <= position and
                          float(entry[0]) - float(cast[2]) <=
                          SPELL_BLOCK_ATTRIBUTION_SECONDS)
            if note_tile_refusal is not None:
                # The same signal, kept as a persistent fact when certain.
                note_tile_refusal(position, "no_harm" if no_harm else "no_magic",
                                  whole_map, text, attributed)
            where = cast[0] if attributed else square
            if not where[0]:
                continue
            if no_harm:
                # It blocks only harmful spells (harmful_magic_refused).
                refused = dict(getattr(client, "harm_blocked_squares", None) or {})
                refused[where] = now
                _set_client(client, "harm_blocked_squares", refused)
                continue
            if whole_map:
                # Countermagic covers the whole map (MAP_NOMAGIC).
                where = (where[0], -1, -1)
            if where not in blocked:
                log.warning("spellcasting blocked at %s (%d,%d); "
                            "no more casts on this %s", *where,
                            "map" if whole_map else "square")
                recorder = getattr(client, "record_action", None)
                if recorder is not None:
                    recorder("spell-blocked",
                             f"{where[0]} (whole map)" if whole_map else
                             f"{where[0]} ({where[1]},{where[2]})")
            blocked[where] = now
        try:
            client.spell_block_mark = count
        except AttributeError:
            pass
    for key, since in list(blocked.items()):
        if now - since >= SPELL_BLOCK_MEMORY_SECONDS:
            del blocked[key]
    return square in blocked or (square[0], -1, -1) in blocked


def harmful_magic_refused(client: AtrinikClient, node=None) -> bool:
    """Whether the server refuses a harmful spell where she stands
    (cast_spell): every spell is (spell_blocked_here), the authored map
    ``node`` forbids magic or harm (its no_magic and no_harm headers), or it
    refused one on this square within SPELL_BLOCK_MEMORY_SECONDS."""
    if (spell_blocked_here(client) or getattr(node, "no_magic", False) or
            getattr(node, "no_harm", False)):
        return True
    since = (getattr(client, "harm_blocked_squares", None) or {}).get(_square(client))
    return (since is not None and
            time.monotonic() - since < SPELL_BLOCK_MEMORY_SECONDS)


class TaskStatus(str, Enum):
    READY = "ready"
    RUNNING = "running"
    COMPLETE = "complete"
    FAILED = "failed"
    PAUSED = "paused"


def safe_food(item: Item) -> bool:
    """Food she may eat: identified, and not cursed, damned or unpaid."""
    return (not item.flags & (c.ITEM_UNPAID | c.ITEM_CURSED | c.ITEM_DAMNED) and
            InventoryPolicy().identified(item))


_quest_catalog_warned = False


# Provision types that are junk where food is obsolete (obsolete_food).
OBSOLETE_PROVISION_TYPES: tuple[int, ...] = (c.TYPE_FOOD, c.TYPE_DRINK)


@lru_cache(maxsize=1)
def ordinary_provision_names() -> frozenset[str] | None:
    """The casefolded names, singular and plural, of the food and drink
    archetypes (content arch/): what a shop or a corpse hands out under a
    capitalised name, such as "Asterian cakes" or "Strake carrots", is no
    named item. None when the archetypes cannot be read."""
    try:
        archetypes = load_archetypes()
    except Exception as exc:  # noqa: BLE001 - any failure keeps them, as the others do
        log.warning("archetypes unreadable (%s); keeping capitalised provisions", exc)
        return None
    names = set()
    for record in archetypes.values():
        attrs = record.get("attrs", {}) or {}
        try:
            item_type = int(attrs.get("type", 0) or 0)
        except (TypeError, ValueError):
            continue
        if item_type not in OBSOLETE_PROVISION_TYPES:
            continue
        for key in ("name", "name_pl"):
            value = str(attrs.get(key, "") or "").strip()
            if value:
                names.add(value.casefold())
    return frozenset(names)


def obsolete_food(client: AtrinikClient,
                  items: Sequence[Item] | None = None) -> list[Item]:
    """Carried food and drink (or ``items``: a corpse's contents, which
    the looter leaves) that are junk because food is obsolete
    (hunger.food_obsolete); none while food still matters.

    Only ordinary provisions: server-typed food and drink (not flesh,
    which quests ask for: a sword spider's heart) that she carries
    unapplied, paid and unlocked. A named item (a capital letter or a
    possessive, such as Gimli's lembas or a Charob beer, an artifact) is
    kept, unless its capitalised name is a food or drink archetype's own
    (ordinary_provision_names: Asterian cakes, Strake carrots, Baserrian
    honeycombs, which she otherwise carried by the stack; live
    2026-12-20, 53 kg of her 140). A name with a reserve word (quest,
    key, unique...) and anything a formal quest asks for (the tutorial's
    wild white mushrooms) is kept. Unreadable quest data keeps it all.
    """
    if not food_obsolete(client):
        return []
    global _quest_catalog_warned
    try:
        from .quests import quest_item_names
    except ImportError as exc:
        if not _quest_catalog_warned:
            _quest_catalog_warned = True
            log.warning("quest catalog unavailable (%s); keeping carried food", exc)
        return []
    wanted = quest_item_names()
    if wanted is None:
        # Unreadable quest data (warned once, and cached): keep it all.
        return []
    reserve = InventoryPolicy().reserve_words + JunkPolicy().keep_patterns
    junk = []
    for item in (client.state.inventory if items is None else items):
        name = item.name.casefold()
        if (item.item_type not in OBSOLETE_PROVISION_TYPES or
                item.flags & (c.ITEM_APPLIED | c.ITEM_UNPAID | c.ITEM_LOCKED) or
                "'" in name or
                any(re.search(word, name) for word in reserve) or
                any(quest_name in name for quest_name in wanted)):
            continue
        if item.name != name:
            ordinary = ordinary_provision_names()
            if ordinary is None or name not in ordinary:
                continue
        junk.append(item)
    return junk


def _quest_wanted_names() -> frozenset[str] | None:
    """The item names a formal quest asks for, or None when the quest
    data is unreadable (warned once): then nothing that could be one is
    sold."""
    global _quest_catalog_warned
    try:
        from .quests import quest_item_names
    except ImportError as exc:
        if not _quest_catalog_warned:
            _quest_catalog_warned = True
            log.warning("quest catalog unavailable (%s); keeping carried loot", exc)
        return None
    return quest_item_names()


# A gem's or pearl's quality title (content arch/artifacts.art) that holds
# a reserve word ("exceptional"): no reason to keep the stone.
GEM_QUALITY_TITLE_RESERVE = "of exceptional beauty"


def _plain_sale_candidates(client: AtrinikClient, items: Sequence[Item] | None = None,
                           *, protector_locks: bool = True) -> list[Item]:
    """Carried items (or ``items``, a chest's) an ordinary-loot sale may
    consider (sellable_valuables, dead_weight_consumables): identified,
    unapplied, paid, neither cursed nor damned and, carried, directly (not
    in a bag). A locked item only with ``protector_locks``, and only where
    her own protector would lock it (InventoryPolicy.should_lock, which
    since 2026-12-07 locks no jewel, pearl or nugget); the sale unlocks it
    (SellJunkTask). The protector already removes every lock should_lock
    would not place, so such a lock is not taken as the owner's; any
    other lock is. A named item (a capital letter or a possessive, such
    as the Clearhaven emerald or Silmedsen's potion bottle, both
    gem-typed quest items), a name with a reserve word (a gem's quality
    title "of exceptional beauty" is none: GEM_QUALITY_TITLE_RESERVE) and
    anything a formal quest asks for is kept, as obsolete_food keeps
    them. Unreadable quest data keeps them all."""
    wanted = _quest_wanted_names()
    if wanted is None:
        return []
    policy = InventoryPolicy()
    reserve = policy.reserve_words + JunkPolicy().keep_patterns
    found = []
    for item in (client.state.inventory if items is None else items):
        name = item.name.casefold()
        checked = (name.replace(GEM_QUALITY_TITLE_RESERVE, "")
                   if item.item_type in storage.GEM_TYPES else name)
        if (not policy.identified(item) or
                item.flags & (c.ITEM_APPLIED | c.ITEM_UNPAID |
                              c.ITEM_CURSED | c.ITEM_DAMNED) or
                (item.flags & c.ITEM_LOCKED and
                 not (protector_locks and policy.should_lock(item))) or
                item.name != name or "'" in name or
                any(re.search(word, checked) for word in reserve) or
                any(quest_name in name for quest_name in wanted)):
            continue
        found.append(item)
    return found


def sellable_valuables(client: AtrinikClient,
                       items: Sequence[Item] | None = None) -> list[Item]:
    """Carried gems, jewels, pearls and nuggets (or ``items``', a chest's)
    she may sell while her
    wallet is below her cash buffer (FarmCircuitTask._valuable_sale_tags:
    her depletion cure, her errands' reserves and her spell goal). Nothing
    else ever sells them: preserve() keeps every gem and any item of
    quality 90 or more, and no junk pattern names them, so without this
    the cure-funding farm started with dozens carried ("nothing left to
    sell"). Every shop floor buys them, at a fifth of their value.

    Only ordinary loot (_plain_sale_candidates), never a magical one.
    """
    return [item for item in _plain_sale_candidates(client, items)
            if item.item_type in storage.GEM_TYPES and
            not item.flags & c.ITEM_MAGICAL]


def unused_stock(client: AtrinikClient, items: Sequence[Item] | None = None) -> list[Item]:
    """Carried throwing weapons and empty ordinary bags (or ``items``', a
    chest's): sold whatever her cash (owner request, 2026-12-27), as they
    filled her chest. Only ordinary loot (_plain_sale_candidates)."""
    return [item for item in _plain_sale_candidates(client, items)
            if storage.throwing_weapon(item) or storage.empty_plain_bag(item)]


# What an unknown gem, jewel, pearl or nugget pays once identified, by the
# treasure difficulty it dropped at, as (difficulty from, copper) steps:
# the expected shop price over how the server makes one. A random_gem roll
# (content arch/treasures.trs) tries an artifact 90% of the time, or 1 in
# 20 otherwise (artifact_chance 90, CHANCE_FOR_ARTIFACT: server
# treasure.c), so 90.5%. artifact_generate (server artifact.c) draws twice
# by chance from every artifact of the item's type, keeps the first one
# allowed at the difficulty, and else takes the first allowed one of the
# type's list (the file's last: the loader prepends). An artifact adds its
# value to the base value (gem 3, jewel 5, pearl 40, nugget 5), and a shop
# pays a fifth of it, at least 1 (server shop.c). Treasure affinity is
# taken as none. Unknown, any of them sells for 1 copper (shop.c values it
# at 3): UNIDENTIFIED_VALUABLE_PAYOUT. Derived from the pinned content
# (test_identify_payouts_follow_the_server_model checks every step).
VALUABLE_PAYOUTS: dict[int, tuple[tuple[int, int], ...]] = {
    c.TYPE_GEM: ((0, 1), (1, 26), (3, 92)),
    c.TYPE_JEWEL: ((0, 1), (2, 89), (9, 367), (20, 3_770), (30, 6_976),
                   (50, 8_424)),
    c.TYPE_PEARL: ((0, 8), (1, 10), (5, 18), (10, 19), (15, 22), (20, 37),
                   (25, 60), (30, 68), (35, 81), (40, 95), (45, 109),
                   (50, 150), (60, 176)),
    c.TYPE_NUGGET: ((0, 14), (5, 24), (7, 26), (10, 31), (12, 40), (18, 49),
                    (20, 62), (25, 60), (30, 79), (50, 92), (60, 101),
                    (85, 104), (90, 109), (95, 113)),
}
UNIDENTIFIED_VALUABLE_PAYOUT = 1
VALUABLE_DIFFICULTY_MARGIN = 10


def valuable_payout(item_type: int, difficulty: int) -> int:
    """The expected identified shop price of a gem, jewel, pearl or nugget
    dropped at treasure ``difficulty`` (VALUABLE_PAYOUTS); 0 for anything
    else."""
    steps = VALUABLE_PAYOUTS.get(item_type, ())
    return next((payout for floor, payout in reversed(steps)
                 if difficulty >= floor), 0)


def identify_payoff(level: int, item_type: int, quantity: int = 1) -> int:
    """What identifying a stack of unknown valuables adds to its sale: the
    expected identified payout (valuable_payout) less what it fetches
    unknown; 0 for anything but a gem, jewel, pearl or nugget. A
    monster's loot is made at its own level (server types/spawn_point.c,
    and the fallback loot at attack.c), so the treasure difficulty is the
    level of what she killed, taken as VALUABLE_DIFFICULTY_MARGIN below
    hers: a conservative stand-in, since the spots she farms hold
    monsters near her level (level 36-38 in the Underground City at her
    level 42)."""
    difficulty = max(0, int(level or 0) - VALUABLE_DIFFICULTY_MARGIN)
    payout = valuable_payout(item_type, difficulty)
    if payout <= UNIDENTIFIED_VALUABLE_PAYOUT:
        return 0
    return (payout - UNIDENTIFIED_VALUABLE_PAYOUT) * max(1, int(quantity or 1))


# Consumables no task of hers uses (owner request, 2026-12-06), sold on her
# junk sales (FarmCircuitTask._sell_tags). Potions whose effect is a
# temporary force, gone within about a minute (stat and resistance
# potions: server types/potion.c), or a thrown spell (firestorm, freezing,
# the dusts): no task drinks or throws one.
DEAD_WEIGHT_POTION = re.compile(
    r"\bof minor (?:strength|dexterity|constitution|intelligence|wisdom|"
    r"power|charisma)\b|\bresistance\b|\bof (?:firestorm|icestorm|freezing)\b",
    re.I)
# A device's or scroll's level, as its identified name shows it.
_CONSUMABLE_LEVEL = re.compile(r"\(lvl (\d+)\)", re.I)


def weaker_than_her_cast(client: AtrinikClient, name: str) -> bool:
    """Whether a wand, rod or scroll of this identified name casts a
    damage spell (builds.AREA_SPELLS, SINGLE_SPELLS) at a level below her
    Wizardry level. It casts at its own level (server types/wand.c: the
    device is the caster), so it is weaker than her own spell; and the
    farm casts, it never fires a device or reads a damage scroll."""
    from . import builds
    folded = name.casefold()
    level = _CONSUMABLE_LEVEL.search(folded)
    return bool(
        level is not None and
        int(level.group(1)) < builds.skill_level(client.state, "wizardry spells") and
        any(re.search(rf"\bof {re.escape(spell)}\b", folded)
            for spell in builds.AREA_SPELLS + builds.SINGLE_SPELLS))


def dead_weight_consumables(client: AtrinikClient,
                            items: Sequence[Item] | None = None) -> list[Item]:
    """Carried consumables (or ``items``, a chest's) she never uses, sold
    on her junk sales: the potions DEAD_WEIGHT_POTION names, and wands,
    rods and scrolls weaker than her own cast (weaker_than_her_cast).
    Recall, heal, cure, identify, depletion, recharge and remove curse or
    damnation items never match, nor anything _plain_sale_candidates
    keeps, nor any locked item: only the valuables sale undoes her
    protector's locks, and her protector never locks one of these
    (FarmTask.maintain_inventory)."""
    found = []
    for item in _plain_sale_candidates(client, items, protector_locks=False):
        if item.item_type == c.TYPE_POTION:
            if DEAD_WEIGHT_POTION.search(item.name):
                found.append(item)
        elif (item.item_type in (c.TYPE_WAND, c.TYPE_ROD, c.TYPE_SCROLL) and
                weaker_than_her_cast(client, item.name)):
            found.append(item)
    return found


# What the server answers a heal that it ran but that healed nothing
# (cast_heal, server/spell_effect.c): the cast still landed.
HEAL_FAILED_MESSAGE = re.compile(r"^The healing spell fails!", re.I)
# The server says why it dropped a FIRE (FIRE_RECOVERING_MESSAGE,
# FIRE_NOT_HERS_MESSAGE) once per action timer, and at most once a second
# otherwise: a FIRE dropped again in that time gets no word
# (fire_told_recently). A cast's timer, nine ticks, and one tick; her
# swing's timer when that is longer.
FIRE_TOLD_SECONDS = 1.25
# A heal refused while her timer ran on the server, though hers had run out,
# is sent again after two server ticks, usually the clocks' difference.
HEAL_RECOVERING_RETRY_SECONDS = 0.25
# In the time the server says it no more, a heal with no answer for this
# long is taken as dropped again, and sent again. Longer than a slow round
# trip (200 ms) and the server tick that runs the cast: sooner, a heal still
# being answered would be sent twice, and the second one's refusal would
# start that time anew.
HEAL_TOLD_WAIT_SECONDS = 0.5
# One server tick (max_time, 125 ms): a healing cast waits this long past
# the end of her action timer as the client counts it down.
HEAL_TIMER_MARGIN = 0.125
# Heals fired like a spell, on her action timer (SafetyPolicy._heal);
# potions and scrolls are applied, which no timer gates.
TIMED_HEAL_TYPES = (c.TYPE_SPELL, c.TYPE_ROD, c.TYPE_WAND)
# The timer a healing spell answers with when the server took it but it
# healed no one (cast_spell spent no SP, so the spell's own time is not
# added, server/types/spell.c): her casting skill's one tick, as a cone
# that found no first step (CONE_FAILED_TIMER_TICKS). A rod or wand adds
# its own delay whether or not its spell ran, so a device that fails
# without a refusal answers like one that ran and counts as taken.
HEAL_FAILED_TIMER_TICKS = 1
# The action-timer updates kept (install_action_timer_log): a heal's
# answer comes within heal_confirm_seconds of its send, and a settle that
# runs late still finds it among the updates since.
ACTION_TIMER_LOG_SIZE = 16


def install_action_timer_log(client: AtrinikClient) -> None:
    """Keep the server's last action-timer updates, each with when it came
    (action_timer_since).

    The server sends her action timer only when it sets a new one: a FIRE
    it took, or an automatic swing (socket_command_fire; the auto-melee in
    server/types/player.c). The stat holds only the latest, and her engine
    ticks every 0.25 s while a swing can follow a cast one server tick
    later, so a heal is settled from the first update within its wait for
    an answer (heal_timer_answer), kept here as each arrives. Installed
    once per client.
    """
    if getattr(client, "_action_timer_log", None) is not None:
        return
    add_handler = getattr(client, "add_handler", None)
    if add_handler is None:
        return
    updates: deque[tuple[float, float]] = deque(maxlen=ACTION_TIMER_LOG_SIZE)

    def note(event) -> None:
        data = getattr(event, "data", None)
        if (getattr(event, "kind", "") != "stats" or
                not isinstance(data, dict) or "action_time" not in data):
            return
        observed = getattr(client.state, "stat_observed_at", {}).get(
            "action_time", 0.0)
        updates.append((float(observed or 0.0),
                        float(data["action_time"] or 0.0)))

    # Kept on the client first: one that takes no attribute gets no
    # handler either, rather than one more on each heal.
    _set_client(client, "_action_timer_log", updates)
    if getattr(client, "_action_timer_log", None) is updates:
        add_handler(note)


def action_answer_since(client: AtrinikClient, since: float,
                        until: float) -> tuple[float, float] | None:
    """The first action timer the server sent at or after ``since`` and
    before ``until`` (install_action_timer_log), as when it came and its
    seconds; None while none came. Without that log (a client with no event
    handlers), the latest timer stands in when it came in that window."""
    updates = getattr(client, "_action_timer_log", None)
    if updates is not None:
        return next((update for update in updates if since <= update[0] < until), None)
    observed = float(getattr(client.state, "stat_observed_at", {}).get(
        "action_time", 0.0) or 0.0)
    if observed and since <= observed < until:
        return observed, float(client.state.stats.get("action_time", 0) or 0)
    return None


def action_timer_since(client: AtrinikClient, since: float,
                       until: float) -> float | None:
    """The seconds of that first action timer (action_answer_since)."""
    answer = action_answer_since(client, since, until)
    return None if answer is None else answer[1]


def action_timers_kept_since(client: AtrinikClient, since: float) -> bool:
    """Whether every action timer that came after ``since`` is still known,
    so that none in a window after it means none came."""
    updates = getattr(client, "_action_timer_log", None)
    if updates is not None:
        return len(updates) < ACTION_TIMER_LOG_SIZE or updates[0][0] < since
    observed = float(getattr(client.state, "stat_observed_at", {}).get(
        "action_time", 0.0) or 0.0)
    return observed < since


def swing_timer(client: AtrinikClient) -> float:
    """The action timer her automatic swing sets, in seconds: her weapon
    speed (the weapon_speed stat, in seconds) in whole server ticks, as the
    server truncates it (pl->action_attack is a tick count); 0 when
    unknown."""
    speed = float(client.state.stats.get("weapon_speed", 0) or 0)
    if speed <= 0:
        return 0.0
    return math.floor(speed / SERVER_TICK_SECONDS + 1e-6) * SERVER_TICK_SECONDS


def fire_refusal(client: AtrinikClient, position: int) -> str | None:
    """What the server said of a FIRE it dropped, in a message from
    ``position`` on (FIRE_RECOVERING_MESSAGE, FIRE_NOT_HERS_MESSAGE); None
    while it said nothing."""
    state = client.state
    messages = list(getattr(state, "messages", ()) or ())
    offset = int(getattr(state, "message_offset", 0) or 0)
    for entry in messages[max(0, position - offset):]:
        if not self_improvement.from_server(entry):
            continue
        text = str(entry[-1]).strip()
        if (FIRE_RECOVERING_MESSAGE.match(text) or
                FIRE_NOT_HERS_MESSAGE.match(text)):
            return text
    return None


def fire_told_recently(client: AtrinikClient, sent_at: float,
                       recovering: bool = False) -> bool:
    """Whether a FIRE sent at ``sent_at`` was dropped with a word, or fell
    in the time the server keeps quiet after saying why it dropped another
    (client.note_fire_told, whichever cast that was): it is no silent drop.
    ``recovering``: only if her action timer was why."""
    told = getattr(client, "fire_told", None)
    return bool(told and (told[1] or not recovering) and
                sent_at < told[0] + max(FIRE_TOLD_SECONDS, swing_timer(client)))


def heal_timer_answer(client: AtrinikClient,
                      pending: tuple[float, int, int, int, int],
                      within: float) -> str | None:
    """How the server answered the heal sent as ``pending`` (a spell, rod
    or wand fired on her action timer), read from the first action-timer
    update in the ``within`` seconds from its send (action_timer_since;
    SafetyPolicy.heal_confirm_seconds); None for a potion or scroll, or
    while no update came. A later update is another action's (her next
    FIRE, or a swing after the heal was dropped), never this heal's.

    - "failed": one tick (HEAL_FAILED_TIMER_TICKS): the server took a
      healing spell, but it healed no one, without a refusal she reads (a
      rod or wand never answers so: HEAL_FAILED_TIMER_TICKS).
    - "swing": her automatic swing's timer (swing_timer): the FIRE was
      dropped, and her swing answered instead: the known
      race (COMBAT.md, "Heals in melee"), the swing having taken her timer
      as it ran out, so the FIRE found it running again. A FIRE dropped
      for another reason (no such spell, a failed skill check) is followed
      by her swing too in melee, combat being back on, and reads the same;
      those do not depend on melee, and out of it no swing follows: a true
      drop.
    - "taken": any other timer, the cast's own: the server took it.

    Each is within half a server tick. A heal's message comes before its
    timer (both are sent in the tick that ran it, the message first), so
    the heal message is read first (heal_landed) and a heal that healed is
    never taken for a swing whose timer matches the cast's. Without her
    weapon speed a swing cannot be told from a cast: only "failed" is
    read then, and the rest waits for the server's word as before.
    """
    if pending[3] not in TIMED_HEAL_TYPES:
        return None
    timer = action_timer_since(client, pending[0], pending[0] + within)
    if timer is None:
        return None
    tick = SERVER_TICK_SECONDS
    if abs(timer - HEAL_FAILED_TIMER_TICKS * tick) <= tick / 2:
        return "failed"
    swing = swing_timer(client)
    if not swing:
        return None
    return "swing" if abs(timer - swing) <= tick / 2 else "taken"


def heal_landed(client: AtrinikClient,
                pending: tuple[float, int, int, int, int]) -> bool | str | None:
    """Whether the heal sent as ``pending`` (SafetyPolicy._heal_pending)
    landed: True once the server says it healed her or the friendly target
    it went to (HEAL_ANSWER_MESSAGE, which spells, potions, scrolls, rods
    and wands all answer through cast_heal) or that it healed nothing, or
    once the potion or scroll it applied is used up (its quantity fell, or
    it is gone); the refusal's text when the server refused it with a word
    (no mana, a blocked square, a device that cannot fire now, an empty
    wand's "says poof", or a FIRE it dropped: fire_refusal); None while
    unanswered. An older server drops a FIRE without any answer, and so
    does a newer one just after it said why (fire_told_recently); its
    action timer (heal_timer_answer) tells the rest.
    """
    _, position, tag, item_type, quantity = pending
    state = client.state
    messages = list(getattr(state, "messages", ()) or ())
    offset = int(getattr(state, "message_offset", 0) or 0)
    for entry in messages[max(0, position - offset):]:
        if not self_improvement.from_server(entry):
            continue
        text = str(entry[-1]).strip()
        if HEAL_ANSWER_MESSAGE.match(text) or HEAL_FAILED_MESSAGE.match(text):
            return True
        if RECALL_REFUSED_MESSAGE.match(text):
            return text
        if (item_type == c.TYPE_WAND and
                (poof := WAND_EMPTY_MESSAGE.match(text)) and
                wand_poof_names(client, tag, poof)):
            return text
    if item_type in TIMED_HEAL_TYPES:
        return fire_refusal(client, position)
    item = next((item for item in getattr(state, "inventory", ())
                 if item.tag == tag), None)
    if item is None or int(item.quantity or 1) < quantity:
        return True
    return None


def heal_went_to_target(client: AtrinikClient,
                        pending: tuple[float, int, int, int, int]) -> bool:
    """Whether the heal sent as ``pending`` landed on someone else: the
    server healed the friendly target she had selected
    (HEAL_ANSWER_MESSAGE, find_target_for_spell), not her
    (HEALED_MESSAGE)."""
    state = client.state
    messages = list(getattr(state, "messages", ()) or ())
    offset = int(getattr(state, "message_offset", 0) or 0)
    for entry in messages[max(0, pending[1] - offset):]:
        if not self_improvement.from_server(entry):
            continue
        text = str(entry[-1]).strip()
        if HEALED_MESSAGE.match(text):
            return False
        if HEAL_ANSWER_MESSAGE.match(text):
            return True
    return False


def usable_heal_item(client: AtrinikClient, item: Item,
                     patterns: tuple[str, ...]) -> bool:
    """Whether a carried item is a heal she can use: named like one
    (``patterns``), identified, paid, neither cursed nor damned, no
    spellbook (applying one learns, it does not heal), and a scroll only
    while she reads scrolls (reads_scrolls). The one test behind both her
    safety policy's heals (SafetyPolicy._known_heal, so whether she is
    unprepared) and the heal restock's count (heal_consumables)."""
    folded = item.name.casefold()
    if (not any(pattern in folded for pattern in patterns) or
            item.item_type == c.TYPE_SPELLBOOK or
            item.flags & (c.ITEM_UNPAID | c.ITEM_CURSED | c.ITEM_DAMNED) or
            not InventoryPolicy().identified(item)):
        return False
    return item.item_type != c.TYPE_SCROLL or reads_scrolls(client)


# Below this share of her health (or her flee threshold, if lower) under
# attack, a potion comes before a healing spell (SafetyPolicy.potions_first).
POTION_FIRST_HEALTH = 0.60
# A spell heals before a slow device this long after a hit or miss at her:
# a caster's bursts can be 11 s apart (SafetyPolicy._heal_order).
QUICK_HEAL_SECONDS = 15.0
# Hostiles this close to her count as attackers on her (potions_first).
POTION_FIRST_REACH = 2


@dataclass(slots=True)
class SafetyPolicy:
    heal_below: float = 0.70
    flee_below: float = 0.55
    min_food: int = 100
    healing_patterns: tuple[str, ...] = ("healing", "cure wounds")
    food_patterns: tuple[str, ...] = ("food", "bread", "mushroom", "apple")
    heal_cooldown: float = 1.15
    food_retry_seconds: float = 3.0
    # The decision recorded each time it eats, if any ("idle-hunger").
    eat_action: str = ""
    # Applications in a row without a rise in the food stat after which
    # carried food counts as no food, for this long. Zero (the default)
    # keeps applying it; only the engine's idle policy sets it.
    fruitless_meal_limit: int = 0
    fruitless_retry_seconds: float = 60.0
    # How long a sent heal waits for the server's answer (heal_landed) or,
    # fired on her action timer, a new timer (heal_timer_answer) before it
    # counts as dropped and is sent again.
    heal_confirm_seconds: float = 1.0
    # When the last heal that landed was sent (heal_landed): the cooldown
    # and the out-healed heal gap count from it, never from a dropped cast.
    _last_heal: float = field(default=0.0, init=False, repr=False)
    # Her own (heal_below, flee_below) while an owner override sets them
    # (choices.apply_threshold_overrides, Revision 3); None otherwise.
    owner_base: tuple[float, float] | None = field(default=None, init=False, repr=False)
    # When enforce last spent a tick on a heal: sent one, or readied a heal
    # device. Callers compare it before and after enforce to tell whether
    # the tick was a heal's.
    _heal_action: float = field(default=0.0, init=False, repr=False)
    # The heal awaiting the server's answer: (sent at, message position,
    # item tag, item type, quantity before).
    _heal_pending: tuple[float, int, int, int, int] | None = field(
        default=None, init=False, repr=False)
    # No heal before this: the server refused the last one with a word.
    _heal_retry_at: float = field(default=0.0, init=False, repr=False)
    # Combat stays off until then: the retry of a heal her action timer
    # refused, which her swing would otherwise beat to the timer's end.
    _heal_hold_until: float = field(default=0.0, init=False, repr=False)
    # A heal device being readied: (tag, applied at).
    _heal_readied: tuple[int, float] | None = field(
        default=None, init=False, repr=False)
    _last_food: float = field(default=0.0, init=False, repr=False)
    _food_attempt_level: int = field(default=-1, init=False, repr=False)
    # Food applications in a row that did not raise her food stat.
    _fruitless_meals: int = field(default=0, init=False, repr=False)
    _fruitless_since: float = field(default=0.0, init=False, repr=False)
    _last_warning: float = field(default=0.0, init=False, repr=False)

    def meals_failing(self) -> bool:
        """``fruitless_meal_limit`` applications of carried food in a row left
        her food stat where it was: what she carries does not feed her.

        It lapses after ``fruitless_retry_seconds``, so she tries it again.
        """
        if (not self.fruitless_meal_limit or
                self._fruitless_meals < self.fruitless_meal_limit):
            return False
        if (time.monotonic() - self._fruitless_since >=
                self.fruitless_retry_seconds):
            self._fruitless_meals = 0
            return False
        return True

    @staticmethod
    def _find(items: list[Item], patterns: tuple[str, ...]) -> Item | None:
        for item in items:
            if any(pattern in item.name.casefold() for pattern in patterns):
                return item
        return None

    def _food(self, items: list[Item]) -> Item | None:
        """Prefer familiar staples, then any server-typed paid food.

        Only food known to be safe: identified (a curse shows only once it
        is) and neither cursed, damned nor unpaid. Merchant stock is sold
        identified; found food waits for an identify device.
        """
        safe = [item for item in items if safe_food(item)]
        familiar = self._find(safe, self.food_patterns)
        if familiar is not None:
            return familiar
        return next((item for item in safe
                     if item.item_type == c.TYPE_FOOD), None)

    def _heal_order(self, client: AtrinikClient,
                    items: list[Item]) -> list[Item]:
        """Her heals in the order she uses them. A spell, rod or wand
        comes first, saving potions, balms and scrolls, except when it is
        truly critical (potions_first): then the consumables come first,
        since applying one waits for no action timer, while in melee a
        cast waits for her swing (COMBAT.md, "Heals in melee"). Hit at
        within QUICK_HEAL_SECONDS, a spell she can pay for comes before a
        rod or horn, whose fire holds her action timer about five seconds
        (its last_grace) for one heal.
        Consumables go by the most health one use restores
        (heal_estimate), so greater healing before minor; otherwise
        inventory order."""
        critical = self.potions_first(client)
        sp = int(client.state.stats.get("sp", 0) or 0)
        quick = recent_hostile_contact(client, QUICK_HEAL_SECONDS)

        def slow(item: Item) -> bool:
            return not (item.item_type == c.TYPE_SPELL and
                        int(item.extra.get("cost", 0) or 0) <= sp)

        def rank(item: Item) -> tuple[bool, bool, float]:
            consumable = item.item_type in (c.TYPE_POTION, c.TYPE_SCROLL)
            return (consumable != critical,
                    quick and slow(item),
                    -heal_estimate(item.name) if consumable else 0.0)

        return sorted(items, key=rank)

    def potions_first(self, client: AtrinikClient) -> bool:
        """Whether a fight is critical enough to drink before casting:
        under attack (recent_hostile_contact) at or below
        min(flee_below, POTION_FIRST_HEALTH), or at or below flee_below
        with two or more attackers on her: monsters of a kind hitting her
        within POTION_FIRST_REACH tiles (each counted once, so three
        treants of one name are three), or two or more kinds in the hits
        (recent_hostile_attackers). An adapted flee threshold can reach
        89%; one attacker there is what the spell is for."""
        if not recent_hostile_contact(client):
            return False
        stats = client.state.stats
        maxhp = max(1, int(stats.get("maxhp", 1) or 1))
        ratio = int(stats.get("hp", 0) or 0) / maxhp
        if ratio <= min(self.flee_below, POTION_FIRST_HEALTH):
            return True
        if ratio > self.flee_below:
            return False
        attackers = recent_hostile_attackers(client, seconds=5.0)
        if len(attackers) >= 2:
            return True
        # Each monster of a kind hitting her within reach counts once.
        m = client.state.map
        cx, cy = m.width // 2, m.height // 2
        near = {obj.target_id for x, y, obj in m.targets(friendly=False)
                if max(abs(x - cx), abs(y - cy)) <= POTION_FIRST_REACH and
                any(_same_semantic_identity(name, obj.name)
                    for name in attackers)}
        return len(near) >= 2

    def _heals(self, client: AtrinikClient) -> list[Item]:
        """Healing items and healing spells she may use where she stands,
        in the order she uses them (_heal_order).

        No spell, scroll, rod or wand on a square where the server blocks
        spellcasting, and no spell, rod or wand while a recall waits for
        her action timer (recall_waiting). Only a heal she can use (usable_heal_item); no
        wand known empty, and no device that said it cannot fire now
        within RECALL_DEVICE_RETRY_SECONDS (the recall's back-off, shared),
        nor a spell or skill the server said is not hers.
        """
        retry = getattr(client, "recall_device_retry_at", None) or {}
        now = time.monotonic()
        items = self._heal_order(client, [
            item for item in client.state.inventory
            if usable_heal_item(client, item, self.healing_patterns) and
            not wand_known_empty(client, item) and
            retry.get(item.tag, 0.0) <= now])
        if any(item.item_type in MAGIC_BLOCKED_TYPES for item in items):
            other = [item for item in items
                     if item.item_type not in MAGIC_BLOCKED_TYPES]
            if spell_blocked_here(client):
                items = other
            elif recall_waiting(client):
                # A scroll is applied, not fired: like a potion it leaves
                # her action timer alone.
                items = [item for item in items if item in other or
                         item.item_type == c.TYPE_SCROLL]
            else:
                # A remembered no-magic square (persist_tile_facts) only puts
                # another heal first; without one she casts, which tests it.
                prefer = getattr(client, "tile_fact_prefers_other_heal", None)
                if callable(prefer) and prefer(_square(client)) is True:
                    items = other + [item for item in items
                                     if item not in other]
        return items

    def _known_heal(self, client: AtrinikClient) -> Item | None:
        """The heal she would use first (_heals), if any, SP aside."""
        return next(iter(self._heals(client)), None)

    def _usable_heal(self, client: AtrinikClient) -> Item | None:
        """The first of her heals (_heals) she can use now: an item, or a
        healing spell she can afford. Under attack, or at or below
        min(flee_below, POTION_FIRST_HEALTH), a spell short of SP gives
        way to the next heal, a carried potion among them; otherwise it
        does not, and she regenerates instead (an adapted flee threshold
        can be 89%)."""
        stats = client.state.stats
        sp = int(stats.get("sp", 0) or 0)
        maxhp = max(1, int(stats.get("maxhp", 1) or 1))
        heals = self._heals(client)
        if (not recent_hostile_contact(client) and
                int(stats.get("hp", 0) or 0) / maxhp >
                min(self.flee_below, POTION_FIRST_HEALTH)):
            heals = heals[:1]
        return next((
            heal for heal in heals
            if heal.item_type != c.TYPE_SPELL or
            int(heal.extra.get("cost", 0) or 0) <= sp), None)

    def heal_in_flight(self) -> bool:
        """Whether a sent heal still awaits the server's answer."""
        return self._heal_pending is not None

    def _settle_heal(self, client: AtrinikClient, now: float) -> None:
        """Settle the pending heal: by the server's word (heal_landed),
        else, for a heal fired on her action timer, by the timer that
        answered it (heal_timer_answer).

        Landed, or taken (its own timer): the cooldown counts from it
        (_last_heal); a heal that went to her selected friendly target
        instead of her is recorded as heal-went-to-target. Refused with a
        word, or taken but failed without one (one tick): the next waits
        out the cooldown. Lost to her swing: the known race, recorded as
        heal-lost-to-swing, and the next allowed tick sends another
        without waiting out the cooldown. Told that her action timer still
        ran (FIRE_RECOVERING_MESSAGE): the same race if her swing's timer
        answered too, else recorded as heal-recovering and sent again after
        HEAL_RECOVERING_RETRY_SECONDS, combat off meanwhile; a heal with no answer just after
        (fire_told_recently) is recorded the same after
        HEAL_TOLD_WAIT_SECONDS, and sent again at once. Told that the spell
        or skill is not hers (FIRE_NOT_HERS_MESSAGE): recorded as
        heal-refused, and that heal gives way to her others as a refused
        device does. No answer and no timer for
        heal_confirm_seconds: the server dropped it with no swing of hers
        in the way, a true drop; it is recorded as heal-unconfirmed,
        counted towards the playtester's heal feedback
        (note_heal_unanswered) and sent again the same way.
        """
        pending = self._heal_pending
        if pending is None:
            return
        answer = heal_landed(client, pending)
        recovering = (isinstance(answer, str) and
                      FIRE_RECOVERING_MESSAGE.match(answer) is not None)
        timer = (heal_timer_answer(client, pending, self.heal_confirm_seconds)
                 if answer is None or recovering else None)
        if recovering and timer in ("taken", "failed"):
            # The cast's own timer: the word was for an earlier FIRE.
            answer, recovering = None, False
        # Just after the server said her timer still runs it says nothing if
        # it drops another, so she does not wait the full time for a word.
        again = (answer is None and timer is None and
                 pending[3] in TIMED_HEAL_TYPES and
                 fire_told_recently(client, pending[0], recovering=True))
        if (answer is None and timer is None and now - pending[0] <
                (HEAL_TOLD_WAIT_SECONDS if again
                 else self.heal_confirm_seconds)):
            return
        self._heal_pending = None
        items = getattr(client.state, "items", None) or {}
        item = items.get(pending[2])
        name = item.name if item is not None else str(pending[2])
        recorder = getattr(client, "record_action", None)
        # A spell's name is authored; an item's shown name may not be.
        via = (name if item is not None and pending[3] == c.TYPE_SPELL
               else "a heal item")
        refusal = getattr(client, "note_silent_refusal", None)
        told = fire_told_recently(client, pending[0])
        if told:
            # The server said why, or just had: no silent drop.
            refusal = None
        if timer == "swing":
            log.info("heal via %s lost to her swing (the melee race); "
                     "retrying", name)
            if recorder is not None:
                recorder("heal-lost-to-swing", f"via {name}")
            if callable(refusal):
                # The server dropped the FIRE without a word while her
                # action timer ran (the server-silence draft).
                refusal("timer", via)
            return
        if recovering or again:
            log.info("heal via %s came while her action timer still ran on "
                     "the server; retrying", name)
            if recovering:
                self._heal_retry_at = now + HEAL_RECOVERING_RETRY_SECONDS
                self._heal_hold_until = self._heal_retry_at
            if recorder is not None:
                recorder("heal-recovering", f"via {name}")
            return
        if answer is True or timer == "taken":
            self._last_heal = pending[0]
            if answer is True and heal_went_to_target(client, pending):
                log.warning("heal via %s healed her friendly target, not "
                            "her", name)
                if recorder is not None:
                    recorder("heal-went-to-target", f"via {name}")
            return
        if answer is not None:
            self._heal_retry_at = now + self.heal_cooldown
            if WAND_EMPTY_MESSAGE.match(answer):
                wand_charges(client)[pending[2]] = 0
            elif (RECALL_DEVICE_REFUSED_MESSAGE.match(answer) or
                  FIRE_NOT_HERS_MESSAGE.match(answer)):
                if FIRE_NOT_HERS_MESSAGE.match(answer):
                    log.warning("heal via %s refused: %s", name, answer)
                    if recorder is not None:
                        recorder("heal-refused", f"via {name}: {answer}")
                retry = getattr(client, "recall_device_retry_at", None)
                if retry is None:
                    retry = {}
                    _set_client(client, "recall_device_retry_at", retry)
                retry[pending[2]] = now + RECALL_DEVICE_RETRY_SECONDS
            return
        if timer == "failed":
            log.warning("heal via %s was taken but healed no one, without "
                        "a word", name)
            self._heal_retry_at = now + self.heal_cooldown
            if recorder is not None:
                recorder("heal-failed", f"via {name}")
            return
        log.warning("heal via %s got no answer from the server; retrying",
                    name)
        if recorder is not None:
            recorder("heal-unconfirmed", f"via {name}")
        noter = getattr(client, "note_heal_unanswered", None)
        if callable(noter) and not (told and pending[3] in TIMED_HEAL_TYPES):
            noter(via)
        if callable(refusal) and pending[3] in TIMED_HEAL_TYPES:
            # A FIRE (not a potion or scroll applied) with no timer and no
            # word: one of the server's silent drops.
            refusal("unanswered", via)

    @staticmethod
    async def _heal_combat_off(client: AtrinikClient) -> None:
        """Turn combat off while a heal waits for her action timer, keeping
        what to restore (_restore_heal_combat)."""
        if not getattr(client.state, "combat", False):
            return
        # A hit turns combat mode back on (attack_player_retarget), so this
        # repeats on each tick of the wait. Any other combat-off drops the
        # restore (AtrinikClient.set_combat): it is set after this one.
        force = getattr(client, "heal_combat_force", None)
        if force is None:
            force = bool(getattr(client.state, "combat_force", False))
        await client.set_combat(False)
        _set_client(client, "heal_combat_force", force)

    async def _restore_heal_combat(self, client: AtrinikClient) -> None:
        """Turn combat back on if a heal turned it off for her action timer.

        Never while a recall waits for that timer (combat_allowed) or a
        fielded cone caster keeps it off (caster_combat_hold), and only
        once: between heals she fights back as before. The flag lives on
        the client, so whichever safety policy runs next (a task's, or the
        engine's idle one after the task ends) restores it.
        """
        _set_client(client, "heal_waiting_until", 0.0)
        force = getattr(client, "heal_combat_force", None)
        if force is None:
            return
        _set_client(client, "heal_combat_force", None)
        if combat_allowed(client) and not caster_combat_hold(client):
            # Restoring is no intended melee (melee_intended): it must not
            # keep a fielded cone caster's guard aside.
            intended = getattr(client, "combat_on_requested_at", 0.0)
            await client.set_combat(True, force=force)
            _set_client(client, "combat_on_requested_at", intended)

    async def _heal(self, client: AtrinikClient, heal: Item | None = None,
                    now: float | None = None) -> bool:
        """Use ``heal`` (by default her usable heal); True once it is sent
        (or its device readied): only then is the tick the heal's.

        A spell, rod or wand goes through FIRE, which the server drops
        while her action timer runs (socket_command_fire's
        action_attack check), and each auto-swing restarts that timer for
        her weapon speed. So combat goes off first and the cast waits for
        the timer to run out, as emergency_recall does; once the cast is
        sent, combat comes back on. A potion or scroll is applied, which
        no timer gates: it goes at once and combat stays as it is. A rod or
        wand not yet readied is applied (readied) first.
        """
        heal = heal or self._usable_heal(client)
        if heal is None:
            return False
        now = time.monotonic() if now is None else now
        device = heal.item_type in (c.TYPE_ROD, c.TYPE_WAND)
        if device and not heal.flags & c.ITEM_APPLIED:
            # Applying a device only readies it, and applying it again
            # unreadies it: once per heal_confirm_seconds, then the fire.
            readied = self._heal_readied
            if (readied is None or readied[0] != heal.tag or
                    now - readied[1] >= self.heal_confirm_seconds):
                await client.clear_actions()
                await client.apply(heal.tag)
                self._heal_readied = (heal.tag, now)
                return True
            return False
        if device or heal.item_type == c.TYPE_SPELL:
            # Each retarget during the wait is answered as it arrives
            # (install_caster_combat_guard), not a tick later; the timer
            # that answers the cast is kept as it arrives (_settle_heal).
            install_caster_combat_guard(client)
            install_action_timer_log(client)
            await self._heal_combat_off(client)
            # One server tick of margin on a running timer: the client's
            # countdown can run out just before the server's.
            if (float(client.state.stats.get("action_time", 0) or 0) > 0 and
                    effective_action_time(client, now - HEAL_TIMER_MARGIN)):
                _set_client(client, "heal_waiting_until", now + 1.0)
                return False
            if offensive_cast_pending(client):
                # A cone cast awaits its answer: until it comes the timer
                # it set is unknown (offensive_cast_pending).
                _set_client(client, "heal_waiting_until", float(getattr(
                    client, "offensive_cast_pending_until", now)))
                return False
        # Cancel navigation before firing, so Clear Actions cannot cancel
        # the heal which follows it in the same tick, and a queued
        # click-to-move path cannot carry a low-health character deeper
        # into the same hostile pack.
        await client.clear_actions()
        self._heal_pending = (now, _message_position(client), heal.tag,
                              heal.item_type, int(heal.quantity or 1))
        if heal.item_type == c.TYPE_SPELL or device:
            # The official client's `/cast <spell>` sends FIRE direction 0
            # with the spell object's tag. Applying a spell merely readies or
            # unreadies it and was the reason Sera never recovered health.
            # A readied rod or wand is fired by its tag the same way.
            await client.fire(0, heal.tag)
        else:
            await client.apply(heal.tag)
        # The fire set her action timer before this combat packet arrives,
        # so the next swing waits for the cast's recovery.
        await self._restore_heal_combat(client)
        return True

    async def enforce(self, client: AtrinikClient, *,
                      top_up: bool = True, heal_to: float = 0.0,
                      line: float | None = None,
                      heal_line: float | None = None) -> bool:
        """Heal, eat and hold for her health; True when she is safe to act.

        Without ``top_up`` (a fielded cone caster fighting back,
        FarmTask.cone_fighting, or a fight her outlook holds,
        FarmTask.graded_fight_line) she heals only at the flee threshold;
        heals are still settled and she still eats. ``line`` lowers that
        threshold for this call (the graded fight's flee line: never above
        flee_below), and ``heal_line`` her heal line (the graded line:
        never above heal_below). ``heal_to`` raises her heal line for this call (FarmTask.heal_first,
        at most 0.98).
        """
        flee_below = (self.flee_below if line is None else
                      min(self.flee_below, float(line)))
        heal_below = (self.heal_below if heal_line is None else
                      max(flee_below, min(self.heal_below, float(heal_line))))
        heal_below = heal_below if top_up else min(heal_below, flee_below)
        # A higher line for this tick: room for the next burst
        # (FarmTask.heal_first). It raises only a heal she can use now:
        # waiting for SP keeps the usual line, so she never stands idle
        # mid-fight for a heal she cannot pay.
        wait_below = heal_below
        heal_below = max(heal_below, min(0.98, float(heal_to or 0.0)))
        stats = client.state.stats
        hp, maxhp = stats.get("hp", 0), stats.get("maxhp", 0)
        # Login marks the character playing just before the first stats
        # packet. Zero maximum HP means state is not ready, not that the
        # character is dying; issuing Clear Actions here can cancel the first
        # deliberate task command.
        if maxhp <= 0:
            return True
        ratio = hp / maxhp
        now = time.monotonic()
        self._settle_heal(client, now)
        heal = self._usable_heal(client) if ratio <= heal_below else None
        if heal is not None:
            if (self._heal_pending is None and now >= self._heal_retry_at and
                    now - self._last_heal >= self.heal_cooldown):
                # Sent, or its device readied: this tick is the heal's.
                # Holding, combat off, for her action timer is not: callers
                # step away meanwhile (heal_waiting keeps them from
                # fighting).
                if await self._heal(client, heal, now):
                    self._heal_action = now
            elif now < self._heal_hold_until:
                # Her timer refused the last one: the retry goes in two
                # server ticks, before her swing can take the timer.
                await self._heal_combat_off(client)
                _set_client(client, "heal_waiting_until", self._heal_hold_until)
            else:
                # Between heals she fights back as before: combat off
                # without a real retreat left surrounded characters
                # defenseless between spell cooldowns.
                await self._restore_heal_combat(client)
            if ratio <= flee_below and now - self._last_warning >= 2.0:
                log.warning("safety heal: health %.0f%%", ratio * 100)
                self._last_warning = now
            return False
        # Nothing to heal with or for any more: a heal's combat-off must
        # not outlive it.
        await self._restore_heal_combat(client)
        # No heal she can use. Never clear: that only wipes the move that
        # might save her (live: a starving Sera had every step towards food
        # cleared), and food may still help. She is not safe while critical,
        # or while a known healing spell waits for SP: regeneration, not
        # walking deeper into the next encounter below the recovery margin.
        # A spell blocked on this square is no reason to wait here.
        waiting = ratio <= flee_below or (
            ratio <= wait_below and
            self._known_heal(client) is not None)
        if ratio <= flee_below:
            now = time.monotonic()
            if now - self._last_warning >= 2.0:
                log.warning("critical health %.0f%% and no usable heal", ratio * 100)
                self._last_warning = now
        food_level = int(stats.get("food", 1000) or 0)
        if food_obsolete(client):
            # Food never drains and food 0 does nothing: never eat.
            food_level = max(food_level, self.min_food)
        if food_level >= self.min_food:
            self._food_attempt_level = -1
            self._fruitless_meals = 0
        elif self.fruitless_meal_limit and self._food_attempt_level >= 0:
            if food_level > self._food_attempt_level:
                # Only a rise counts as a meal.
                self._fruitless_meals = 0
                self._food_attempt_level = -1
            elif (time.monotonic() - self._last_food >=
                  self.food_retry_seconds):
                self._fruitless_meals += 1
                self._food_attempt_level = -1
                if self._fruitless_meals >= self.fruitless_meal_limit:
                    self._fruitless_since = time.monotonic()
        if food_level < self.min_food and self.meals_failing():
            # What she carries does not feed her; stop applying it.
            return not waiting
        if food_level < self.min_food:
            now = time.monotonic()
            if (self._food_attempt_level == food_level and
                    now - self._last_food < self.food_retry_seconds):
                # The application is already in flight. Do not make travel
                # treat this acknowledgment window as an emergency and clear
                # the very action whose stat update we are awaiting.
                return not waiting
            food = self._food(client.state.inventory)
            if food:
                await client.apply(food.tag)
                self._last_food = now
                self._food_attempt_level = food_level
                recorder = getattr(client, "record_action", None)
                if self.eat_action and recorder is not None:
                    recorder(self.eat_action,
                             f"food {food_level}; ate {food.name}")
                return False
        return not waiting


class BotTask:
    # Whether the engine keeps this task when the connection drops in the
    # middle of a tick. Only tasks that rebuild their in-flight work from the
    # server's state after a reconnect may set it (autoplay does); any other
    # task would resume with half-finished dialogues or pending transfers.
    survives_disconnect = False

    def __init__(self, name: str):
        self.name = name
        self.status = TaskStatus.READY
        self.error = ""
        self.started_at = 0.0

    async def start(self, client: AtrinikClient) -> None:
        self.status = TaskStatus.RUNNING
        self.started_at = time.time()

    async def tick(self, client: AtrinikClient) -> None:
        raise NotImplementedError

    def complete(self) -> None:
        self.status = TaskStatus.COMPLETE

    def fail(self, reason: str) -> None:
        self.error = reason
        self.status = TaskStatus.FAILED


@dataclass(slots=True)
class LootPolicy:
    take_all: bool = True
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ("corpse",)

    def wants(self, item: Item) -> bool:
        name = item.name.casefold()
        if any(re.search(pattern, name) for pattern in self.exclude):
            return False
        return self.take_all or any(re.search(pattern, name) for pattern in self.include)


# Outside a farm she loots only while a kill of hers is this fresh (or a
# corpse she began is unfinished): the corpses of her own kills on a walk
# or while idle, not every corpse she passes (COMBAT.md, "She loots every
# kill").
FRESH_KILL_LOOT_SECONDS = 120.0
# Outside a farm, nothing new is opened at or above this share of her
# weight limit: an errand or an idle stand has no sell trip to unload it.
LOOT_BURDEN_RATIO = 0.80


class CorpseLooter:
    """Her corpse bookkeeping, and looting the corpse she stands on or one
    beside her: the one implementation every caller shares.

    One per client (``corpse_looter``), so a corpse begun by a farm is
    finished by the walk after it, and one searched on a walk is not
    reopened by the next farm. FarmTask's ``_opened_corpses`` and its other
    corpse attributes are views of it. The probable hidden corpses a farm
    infers from its own engagement (``_suspected_corpse_tiles``) stay the
    farm's: only the farm walks to them.

    ``loot_here_and_adjacent`` takes a host for the caller's rules: its
    ``_last_action`` throttle, ``under_hostile_contact``,
    ``within_farm_map``, ``corpse_tile_standable`` and ``loot`` policy.
    """

    # Tag bookkeeping kept before corpses no longer in view are forgotten.
    TAG_LIMIT = 2048
    TILE_LIMIT = 1024

    def __init__(self) -> None:
        self.opened: set[int] = set()
        self.unsafe: set[int] = set()
        self.take_all: dict[int, tuple[int, float]] = {}
        # Corpses whose /take all has run its course: what it left behind
        # stays listed while the corpse is open, and must not restart it.
        self.take_all_done: set[int] = set()
        self.step_attempt: tuple[str, int, int, int, int, float] | None = None
        self.ignored_tiles: set[tuple[str, int, int]] = set()
        self.move_attempts: dict[int, int] = {}
        # When each corpse with a /take all phase was last under her.
        self.under_seen: dict[int, float] = {}

    def absorb(self, other: "CorpseLooter") -> None:
        """Take over ``other``'s bookkeeping (a task's own looter, before
        it bound to the client's)."""
        self.opened |= other.opened
        self.unsafe |= other.unsafe
        for tag, phase in other.take_all.items():
            self.take_all.setdefault(tag, phase)
        self.take_all_done |= other.take_all_done
        if self.step_attempt is None:
            self.step_attempt = other.step_attempt
        self.ignored_tiles |= other.ignored_tiles
        for tag, count in other.move_attempts.items():
            self.move_attempts[tag] = max(
                count, self.move_attempts.get(tag, 0))

    def busy(self, client: AtrinikClient) -> bool:
        """Whether a corpse operation is under way: a step onto a corpse,
        or a corpse under her whose /take all has not finished. Stale
        operations end first (expire)."""
        self.expire(client)
        if self.step_attempt is not None:
            return True
        ground = getattr(client.state, "ground", ()) or ()
        return any(item.tag in self.take_all for item in ground
                   if "corpse" in item.name.casefold())

    # A corpse operation left this long with the corpse not under her (she
    # was driven off it) is abandoned: it no longer counts as under way.
    STALE_SECONDS = 10.0

    def expire(self, client: AtrinikClient) -> None:
        """Abandon corpse operations she was driven away from.

        A /take all phase whose corpse has not been under her for
        STALE_SECONDS ends, and the corpse counts as unopened again, so it
        is opened afresh if she comes back to it. A step onto a corpse
        that old ends too. Otherwise one interrupted corpse (contact, low
        health) would keep every later farm busy (FarmTask's skill-cap
        completion) until she stood on it again."""
        now = time.monotonic()
        ground = {item.tag for item in
                  getattr(client.state, "ground", ()) or ()
                  if "corpse" in item.name.casefold()}
        for tag, (_, started) in tuple(self.take_all.items()):
            if tag in ground:
                self.under_seen[tag] = now
                continue
            if now - max(started, self.under_seen.get(tag, 0.0)) >= \
                    self.STALE_SECONDS:
                self.take_all.pop(tag, None)
                self.under_seen.pop(tag, None)
                self.opened.discard(tag)
        for tag in tuple(self.under_seen):
            if tag not in self.take_all:
                del self.under_seen[tag]
        if (self.step_attempt is not None and
                now - self.step_attempt[5] >= self.STALE_SECONDS):
            self.step_attempt = None

    def prune(self, client: AtrinikClient) -> None:
        """Forget corpses long out of view, so a run of days stays small.
        A tag the client no longer knows is a corpse she left behind."""
        known = getattr(client.state, "items", {}) or {}
        if (len(self.opened) + len(self.take_all_done) +
                len(self.move_attempts)) > self.TAG_LIMIT:
            self.opened = {tag for tag in self.opened if tag in known}
            self.unsafe = {tag for tag in self.unsafe if tag in known}
            self.take_all = {tag: phase for tag, phase
                             in self.take_all.items() if tag in known}
            self.take_all_done = {tag for tag in self.take_all_done
                                  if tag in known}
            self.move_attempts = {tag: count for tag, count
                                  in self.move_attempts.items()
                                  if tag in known}
        if len(self.ignored_tiles) > self.TILE_LIMIT:
            path = client.state.map.path
            self.ignored_tiles = {key for key in self.ignored_tiles
                                  if key[0] == path}

    def wanted(self, client: AtrinikClient, host, contents: list[Item]) -> list[Item]:
        """What of a corpse's ``contents`` she still takes, one by one."""
        junk_food = {item.tag for item in obsolete_food(client, contents)}
        return [item for item in contents
                if host.loot.wants(item) and item.tag not in junk_food and
                self.move_attempts.get(item.tag, 0) < 3]

    def unfinished(self, client: AtrinikClient, host, tag: int) -> bool:
        """Whether a corpse on her square still has loot for her: she is not
        done with it, or wants something of what is left. What she leaves
        (obsolete food) stays listed for as long as she stands on it."""
        contents = [client.state.items[item]
                    for item in client.state.inventories.get(tag, ())
                    if item in client.state.items]
        return bool(contents) and (tag not in self.take_all_done or
                                   bool(self.wanted(client, host, contents)))

    async def loot_here_and_adjacent(self, client: AtrinikClient,
                                     host: Any, *, open_new: bool = True,
                                     step: bool = True) -> bool | None:
        """Open and empty the corpse under her, or step onto one beside her.

        True: a loot action was sent or one is awaited. False: nothing may
        happen now (the throttle, or something on her). None: nothing to
        loot here; the caller may look further (a farm's hidden-corpse
        probe). Never while something is on her
        (``host.under_hostile_contact``) that could hurt her
        (``loot_contact_harmless``): live at 16:15 two corpse probes
        were queued with three attackers on her. Never below half health:
        server-side trap resolution can still hurt on a failed automatic
        disarm.

        ``open_new`` False: only a corpse already opened is finished, no
        new one opened. ``step`` False: no step onto a corpse beside her.
        """
        now = time.monotonic()
        self.expire(client)
        if time.monotonic() - host._last_action < 0.30:
            return False
        if (host.under_hostile_contact(client) and
                not loot_contact_harmless(host, client)):
            return False
        self.prune(client)
        m = client.state.map
        cx, cy = m.width // 2, m.height // 2
        visible_corpse_tiles = set()
        for (view_x, view_y), tile in m.tiles.items():
            if any("corpse" in
                   map_object_semantic(client, obj).casefold()
                   for obj in tile.objects.values()):
                visible_corpse_tiles.add((
                    m.path, m.world_x + view_x - cx,
                    m.world_y + view_y - cy))
        if any("corpse" in item.name.casefold()
               for item in client.state.ground):
            visible_corpse_tiles.add((m.path, m.world_x, m.world_y))
        # A tile ignore belongs to the visible empty corpse, not to that map
        # coordinate forever. Once an observed tile is corpse-free, expire it
        # so a later respawn on the same boss/filler square can be looted.
        for key in tuple(self.ignored_tiles):
            if key[0] != m.path:
                continue
            view = cx + key[1] - m.world_x, cy + key[2] - m.world_y
            if (view in m.tiles and key not in visible_corpse_tiles):
                self.ignored_tiles.discard(key)
        corpses = [item for item in client.state.ground
                   if "corpse" in item.name.casefold()]
        on_square = getattr(host, "on_corpse_square", None)
        for corpse in corpses:
            if getattr(client.state, "combat", False):
                await client.clear_actions()
                await client.set_combat(False)
                host._last_action = now
                return True
            if on_square is not None:
                on_square(client)
            hp = client.state.stats.get("hp", 0)
            maxhp = max(1, client.state.stats.get("maxhp", 1))
            if hp / maxhp < 0.50:
                # Leave the corpse in place until healing/regeneration
                # makes opening it safe.
                return True
            contents = [client.state.items[tag]
                        for tag in client.state.inventories.get(corpse.tag, [])
                        if tag in client.state.items]
            corpse_tile = (client.state.map.path,
                           client.state.map.world_x,
                           client.state.map.world_y)
            if corpse.tag in self.unsafe:
                continue
            if "searched, empty" in corpse.name.casefold():
                # This server-authored suffix survives bot restarts and is
                # stronger evidence than our per-process tag memory. Avoid a
                # new trap/apply/take cycle for a corpse already exhausted by
                # Sera, but only suppress the tile if every stacked corpse is
                # likewise terminal so fresh loot beneath it remains reachable.
                first_observation = corpse.tag not in self.opened
                self.opened.add(corpse.tag)
                self.take_all.pop(corpse.tag, None)
                if all("searched, empty" in candidate.name.casefold()
                       for candidate in corpses):
                    self.ignored_tiles.add(corpse_tile)
                record = getattr(client, "record_action", None)
                if first_observation and record is not None:
                    record("corpse-empty-skip", f"corpse={corpse.tag}")
                continue
            if (corpse_tile in self.ignored_tiles and
                    corpse.tag not in self.opened):
                # The old corpse decayed and a new tagged corpse now occupies
                # the same spawn tile.
                self.ignored_tiles.discard(corpse_tile)
            if corpse_tile in self.ignored_tiles and not contents:
                self.take_all.pop(corpse.tag, None)
                continue
            if (corpse.tag in self.opened and
                    corpse.tag not in self.take_all and not contents):
                # Terminal completion belongs to the corpse tag, not merely
                # its tile. A newer corpse on this tile may clear the tile
                # ignore; never recreate a zero-age take timer for the older
                # searched corpse on every tick.
                continue
            if (corpse.tag in self.opened and
                    corpse.tag not in self.take_all_done):
                take_phase, take_at = self.take_all.get(
                    corpse.tag, (0, now))
                # Where food is obsolete /take all would only fetch food
                # for the next drop (issue 235): with food in it, the rest
                # is taken item by item (``wanted`` below) and the food
                # left in the corpse. It is never "searched, empty", so
                # after a restart (which forgets ``opened``) she opens it
                # once more, finds only food and is done.
                leave_food = (take_phase == 0 and now - take_at >= 0.55 and
                              bool(obsolete_food(client, contents)))
                if take_phase == 0 and now - take_at >= 0.55 and not leave_food:
                    await client.execute_client_command("/take all")
                    self.take_all[corpse.tag] = (1, now)
                    host._last_action = now
                    log.info("corpse %s: opened; sent /take all", corpse.tag)
                    return True
                if not leave_food and (take_phase == 0 or (
                        take_phase == 1 and now - take_at < 0.80)):
                    return True
                # Done with this corpse, even with an untakeable leftover:
                # once she steps off, the server closes it and its contents
                # are no longer listed, so without the ignore she would walk
                # back onto it until it decays. A newer corpse tag on the
                # tile clears the ignore.
                self.ignored_tiles.add(
                    (client.state.map.path,
                     client.state.map.world_x,
                     client.state.map.world_y))
                # Completed phases must not keep service detours (food,
                # banking, selling) or the skill-cap review marked busy for
                # the rest of a farm, even when /take all left something
                # behind (too heavy, say): the open corpse keeps it listed.
                self.take_all.pop(corpse.tag, None)
                self.take_all_done.add(corpse.tag)
            wanted = self.wanted(client, host, contents)
            if wanted:
                for item in wanted[:5]:
                    await client.move_item(
                        client.state.player_tag, item.tag, item.quantity)
                    self.move_attempts[item.tag] = (
                        self.move_attempts.get(item.tag, 0) + 1)
                host._last_action = time.monotonic()
                return True
            if corpse.tag not in self.opened and open_new:
                # Current servers run traps_auto_disarm() inside container
                # opening before sending the corpse inventory. Explicit find
                # and remove-traps skill fires only delay looting and can be
                # rejected while the preceding melee timer is active.
                await client.apply(corpse.tag)
                self.opened.add(corpse.tag)
                self.take_all[corpse.tag] = (0, now)
                host._last_action = time.monotonic()
                log.info("corpse %s: opening with server trap handling",
                         corpse.tag)
                return True
        # Map packets identify visible objects by face rather than item tag.
        # The corpse tag only appears in the below inventory after standing
        # on it, so first take one direct step onto an adjacent corpse.
        if self.step_attempt is not None:
            path, from_x, from_y, target_x, target_y, sent_at = (
                self.step_attempt)
            if (m.path, m.world_x, m.world_y) == (path, target_x, target_y):
                self.step_attempt = None
            elif ((m.path, m.world_x, m.world_y) !=
                  (path, from_x, from_y) or now - sent_at >= 0.65):
                self.ignored_tiles.add((path, target_x, target_y))
                self.step_attempt = None
            else:
                return True
        visible_corpses = []
        for (view_x, view_y), tile in m.tiles.items():
            if max(abs(view_x - cx), abs(view_y - cy)) != 1:
                continue
            if not any(
                    "corpse" in
                    map_object_semantic(client, obj).casefold()
                    for obj in tile.objects.values()):
                continue
            world_x = m.world_x + view_x - cx
            world_y = m.world_y + view_y - cy
            if (m.path, world_x, world_y) in self.ignored_tiles:
                continue
            # A host may judge the square by the map she is on
            # (FarmTask.loot_step_square: a farm walk's transit map).
            judge = getattr(host, "loot_step_square", None)
            if judge is not None:
                if not judge(client, view_x, view_y, world_x, world_y):
                    continue
            elif (not host.within_farm_map(client, view_x, view_y) or
                  not host.corpse_tile_standable(m.path, world_x, world_y)):
                continue
            visible_corpses.append((view_x, view_y, world_x, world_y))
        if visible_corpses and step:
            hp = client.state.stats.get("hp", 0)
            maxhp = max(1, client.state.stats.get("maxhp", 1))
            if hp / maxhp < 0.50:
                return True
            view_x, view_y, world_x, world_y = visible_corpses[0]
            delta = (view_x - cx, view_y - cy)
            direction = next((
                direction for direction, value in c.DIRECTION_DELTAS.items()
                if value == delta), 0)
            if direction:
                await client.clear_actions()
                await client.move(direction)
                self.step_attempt = (
                    m.path, m.world_x, m.world_y, world_x, world_y, now)
                host._last_action = now
                return True
        return None


def loot_contact_harmless(host: Any, client: AtrinikClient) -> bool:
    """Whether a loot host lets her loot under the contact on her now:
    its ``loot_contact_harmless`` (harmless_contact), False without one."""
    judge = getattr(host, "loot_contact_harmless", None)
    return bool(judge is not None and judge(client))


def corpse_looter(client: AtrinikClient) -> CorpseLooter:
    """The client's one CorpseLooter, created on first use. A client that
    cannot hold one (a test double) gets a fresh one each call."""
    looter = getattr(client, "_corpse_looter", None)
    if isinstance(looter, CorpseLooter):
        return looter
    looter = CorpseLooter()
    with contextlib.suppress(AttributeError, TypeError):
        setattr(client, "_corpse_looter", looter)
    return looter


# Looting beside creatures that cannot hurt her (COMBAT.md, "She loots
# every kill"): hostile contact holds a loot back unless she has at least
# this share of her health, the hits of the last HARMLESS_LOOT_SECONDS did
# at most HARMLESS_LOOT_DAMAGE_SHARE of her maximum, every hostile within
# HARMLESS_LOOT_RADIUS is outclassed (the walk's outclassed_in over every
# hostile in view: the highest level it can have more than
# OUTCLASSED_LEVEL_GAP below hers, never a caster, and never three or more
# within four tiles), at least one is within LOOT_CONTACT_RADIUS, and every
# creature whose hits or misses name it in those seconds is one of them.
HARMLESS_LOOT_HEALTH = 0.75
HARMLESS_LOOT_DAMAGE_SHARE = 0.05
HARMLESS_LOOT_SECONDS = 10.0
LOOT_CONTACT_RADIUS = 2
HARMLESS_LOOT_RADIUS = 4


def harmless_contact(client: AtrinikClient,
                     outclassed: Callable[..., set[int]] | None) -> bool:
    """Whether the hostile contact on her cannot hurt her, so a corpse may
    be looted under it (HARMLESS_LOOT_HEALTH and the rest above).

    ``outclassed`` takes her client and the threats (distance, view x,
    view y, object) and returns the ids of the outclassed ones; without
    it nothing is harmless. Contact with no hostile in view within
    LOOT_CONTACT_RADIUS (a ranged or unseen attacker) is never harmless.
    """
    if outclassed is None:
        return False
    stats = client.state.stats
    maxhp = max(1, int(stats.get("maxhp", 1) or 1))
    if int(stats.get("hp", 0) or 0) < maxhp * HARMLESS_LOOT_HEALTH:
        return False
    if (recent_damage_taken(client, HARMLESS_LOOT_SECONDS) >
            maxhp * HARMLESS_LOOT_DAMAGE_SHARE):
        return False
    m = client.state.map
    cx, cy = m.width // 2, m.height // 2
    threats = [(max(abs(x - cx), abs(y - cy)), x, y, obj)
               for x, y, obj in m.targets(friendly=False)]
    near = [entry for entry in threats if entry[0] <= HARMLESS_LOOT_RADIUS]
    if (not any(entry[0] <= LOOT_CONTACT_RADIUS for entry in near) or
            any(not entry[3].target_id for entry in near)):
        return False
    try:
        # Every hostile in view, so the pack rule sees all within 4 tiles.
        weak = outclassed(client, threats)
    except Exception:            # a loot shortcut must never stop her
        log.debug("outclassed check failed", exc_info=True)
        return False
    if not all(entry[3].target_id in weak for entry in near):
        return False
    # Whatever hit or missed her must be one of those weak creatures: a
    # stronger one farther off, or one she cannot see, is not harmless.
    # Kinds match by whole words ("rat" is a giant rat, "ant" is not).
    kinds = [_words(map_object_semantic(client, entry[3])) for entry in near]
    return all(any(_words(attacker) <= kind for kind in kinds)
               for attacker in _live_attackers(client, HARMLESS_LOOT_SECONDS))


def _words(text: str) -> frozenset[str]:
    return frozenset(re.findall(r"[a-z]+", re.sub(r"\.\d+", " ", text.casefold())))


def _live_attackers(client: AtrinikClient, seconds: float) -> set[str]:
    """Names of creatures whose hits or misses name them in the last
    ``seconds``, without those she killed since ("You killed <name>").
    A kill drops every attacker of that name until one hits again; its
    hits still count in the damage share."""
    cutoff = time.time() - seconds
    attackers: set[str] = set()
    for entry in getattr(client.state, "messages", ()):
        if float(entry[0]) < cutoff or not self_improvement.from_server(entry):
            continue
        text = str(entry[-1]).strip().casefold()
        match = re.match(r"(.+?) (?:hit|misses) you\b", text)
        if match:
            attackers.add(match.group(1).strip())
            continue
        # "You killed <name>." or, by a spell, arrow or pet, "You killed
        # <name> with <what>." (server attack.c).
        killed = re.match(r"you killed (.+?)(?: with .+?)?\.?$", text)
        if killed:
            dead = _words(killed.group(1))
            attackers = {name for name in attackers if _words(name) != dead}
    return attackers


def loot_step_square_ok(node, path: str, x: int, y: int) -> bool:
    """Whether a loot step may go onto square (x, y) of map ``path``: the
    authored ``node`` of that map is known, the square is on it, walkable,
    and no exit, door or automatic exit (a loot step never leaves the map
    or takes an exit)."""
    if node is None or node.path != path:
        return False
    if not (0 <= x < node.width and 0 <= y < node.height):
        return False
    point = (x, y)
    if (point in node.doors or point in node.automatic_exits or
            any((edge.x, edge.y) == point for edge in node.edges)):
        return False
    return node.walkable(x, y)


def immediate_hostile(client: AtrinikClient, radius: int = 2) -> bool:
    """Whether a hostile is in view within ``radius`` squares of her."""
    m = client.state.map
    cx, cy = m.width // 2, m.height // 2
    return any(max(abs(x - cx), abs(y - cy)) <= radius
               for x, y, _ in m.targets(friendly=False))


class CorpseLootHost:
    """The CorpseLooter rules for a caller that is not a farm: a walk with
    any other child (NavigateThenTask) and the idle engine (TaskEngine).

    Something on her is any unresolved hostile contact or a hostile in
    view within two squares. Only the corpse under her and one beside
    her, never a longer detour. A step needs the authored node of the map
    she is on (``map_node``, set by the caller): the square must be on
    that map, walkable, and no exit, door or automatic exit, so a loot
    step never leaves the map or takes an exit. A new corpse is opened,
    or stepped onto, only for a fresh kill of hers and while she is not
    burdened (``may_open``); one under way is finished.
    """

    def __init__(self) -> None:
        self.loot = LootPolicy()
        self.map_node = None
        self._last_action = 0.0
        # Which threats are outclassed (NavigateThenTask.outclassed_in for
        # the caller's graph), set by the caller; None: none is.
        self.outclassed: Callable[..., set[int]] | None = None

    def under_hostile_contact(self, client: AtrinikClient) -> bool:
        return (unresolved_hostile_contact(client, 3.0) or
                immediate_hostile(client, 2))

    def loot_contact_harmless(self, client: AtrinikClient) -> bool:
        """Whether the contact on her cannot hurt her (harmless_contact)."""
        return harmless_contact(client, self.outclassed)

    def _node(self, client: AtrinikClient):
        node = self.map_node
        if node is None or node.path != client.state.map.path:
            return None
        return node

    def within_farm_map(self, client: AtrinikClient, view_x: int,
                        view_y: int) -> bool:
        node = self._node(client)
        if node is None:
            return False
        m = client.state.map
        world_x = m.world_x + view_x - m.width // 2
        world_y = m.world_y + view_y - m.height // 2
        return 0 <= world_x < node.width and 0 <= world_y < node.height

    def corpse_tile_standable(self, path: str, x: int, y: int) -> bool:
        return loot_step_square_ok(self.map_node, path, x, y)

    @staticmethod
    def fresh_kill(client: AtrinikClient) -> bool:
        return recent_player_kill(client, FRESH_KILL_LOOT_SECONDS)

    @staticmethod
    def burdened(client: AtrinikClient) -> bool:
        """At or above LOOT_BURDEN_RATIO of her weight limit. Without a
        known weight limit (no stats yet) she counts as unburdened."""
        return InventoryPolicy().weight_ratio(client) >= LOOT_BURDEN_RATIO

    def may_open(self, client: AtrinikClient) -> bool:
        """Whether a new corpse may be opened or stepped onto."""
        return self.fresh_kill(client) and not self.burdened(client)

    def may_loot(self, client: AtrinikClient) -> bool:
        """Outside a farm: a fresh kill of hers, or a corpse operation
        under way (FRESH_KILL_LOOT_SECONDS)."""
        return self.fresh_kill(client) or corpse_looter(client).busy(client)

    async def loot_nearby(self, client: AtrinikClient) -> bool:
        opening = self.may_open(client)
        return bool(await corpse_looter(client).loot_here_and_adjacent(
            client, self, open_new=opening, step=opening))


# The server's stat bonus tables, indexed by the stat (0-30). Max mana gains
# sp_bonus[Int] plus sp_bonus[Pow] / 2.5 of its base (server/living.c), and
# spell damage is multiplied by 1 + spell_dam_bonus[Pow]
# (server/spell_util.c). Both are flat for stats 11-15.
SP_BONUS = (
    -0.8,
    -0.6, -0.5, -0.4, -0.35, -0.3,
    -0.25, -0.2, -0.15, -0.11, -0.07,
    0.0, 0.0, 0.0, 0.0, 0.0,
    0.1, 0.2, 0.3, 0.4, 0.5,
    0.6, 0.7, 0.8, 0.9, 1.0,
    1.1, 1.4, 1.6, 1.8, 2.0,
)
SPELL_DAMAGE_BONUS = (
    -2.5,
    -2.0, -1.75, -1.5, -1.25, -1.0,
    -0.5, -0.5, -0.5, -0.25, -0.25,
    0.0, 0.0, 0.0, 0.0, 0.0,
    0.15, 0.25, 0.4, 0.5, 0.65,
    0.75, 0.85, 0.95, 1.10, 1.30,
    1.45, 1.55, 1.65, 1.80, 2.0,
)
# The server regenerates mana in proportion to gen_sp * 60 + maxsp + 10,
# where gen_sp starts at 1 and every worn non-weapon adds its stats.sp
# (types/player.c player_do_some_living, get_regen_value). Only untitled
# rings, amulets and trinkets show that stats.sp in their names, as
# "(mana reg.+N)" with N = stats.sp * 0.4 (server/item.c); a titled item
# such as the Blue Crystal Talisman of Incuna hides it.
MANA_REGEN_PER_POINT = 60
MANA_REGEN_FLOOR = 10
MANA_REGEN_NAME_STEP = 0.4
# The client's regen_sp stat is gen_client_sp / 10, where gen_client_sp is
# (gen_sp * 60 + maxsp + 10) / 15 truncated, before Meditation (15 is
# PLAYER_REGEN_SP_RATE / MAX_TICKS / 10 at the default 8 ticks a second).
MANA_REGEN_CLIENT_DIVISOR = 15
# Every player archetype has maxsp 4, multiplied by Wizardry level + 3
# (server/living.c) before the Int/Pow bonus and item mana are added.
PLAYER_BASE_MAXSP = 4
# Gear-score value of one percent of each caster gain while training
# Wizardry. Mana bounds her kill rate, so a percent of regeneration is worth
# a percent of spell damage; capacity only lengthens a fight.
CASTER_GAIN_WEIGHTS = {"damage": 8, "regen": 8, "maxsp": 2}


def stat_bonus(table: tuple[float, ...], stat: int) -> float:
    return table[max(0, min(len(table) - 1, int(stat)))]


def caster_bonuses(text: str) -> dict[str, int]:
    """Int, Pow, max mana and mana-regeneration points an item text shows."""
    bonuses: dict[str, int] = {}
    for match in re.finditer(r"\bmana reg\.\s*([+-]\d+(?:\.\d+)?)", text,
                             re.I):
        bonuses["regen"] = bonuses.get("regen", 0) + round(
            float(match.group(1)) / MANA_REGEN_NAME_STEP)
    for match in re.finditer(r"\b(Int|Pow|mana)([+-]\d+)\b", text, re.I):
        key = match.group(1).casefold()
        bonuses[key] = bonuses.get(key, 0) + int(match.group(2))
    return {key: value for key, value in bonuses.items() if value}


@dataclass(frozen=True, slots=True)
class CasterProfile:
    """Her stats as they bear on a Wizardry caster's gear choices.

    The default is a neutral stand-in for when no stats have arrived yet.
    """

    power: int = 15
    intelligence: int = 15
    maxsp: int = 100
    # The server's gen_sp: 1 plus every worn non-weapon's regeneration.
    regen_points: int = 1
    # Max mana before the Int/Pow bonus and item mana are added.
    base_maxsp: float = 100.0

    @classmethod
    def from_client(cls, client: AtrinikClient) -> "CasterProfile":
        stats, default = client.state.stats, cls()
        power = int(stats.get("pow", 0) or 0) or default.power
        intelligence = (int(stats.get("int", 0) or 0) or
                        default.intelligence)
        maxsp = int(stats.get("maxsp", 0) or 0) or default.maxsp
        # Titled items hide their regeneration, so read gen_sp back from
        # the regen_sp stat; item names are only the fallback.
        shown = round(float(stats.get("regen_sp", 0) or 0) * 10)
        if shown > 0:
            regen = round((shown * MANA_REGEN_CLIENT_DIVISOR +
                           MANA_REGEN_CLIENT_DIVISOR / 2 -
                           MANA_REGEN_FLOOR - maxsp) / MANA_REGEN_PER_POINT)
        else:
            regen = 1
            equipment_types = InventoryPolicy().equipment_types
            for item in client.state.inventory:
                if (item.flags & c.ITEM_APPLIED and
                        item.item_type in equipment_types and
                        item.item_type not in (c.TYPE_WEAPON, c.TYPE_BOW)):
                    regen += caster_bonuses(item.name).get("regen", 0)
        wizardry = max((int(item.extra.get("level", 0) or 0)
                        for item in client.state.inventory
                        if item.item_type == c.TYPE_SKILL and
                        item.name.casefold() == "wizardry spells"),
                       default=0)
        return cls(power=power, intelligence=intelligence, maxsp=maxsp,
                   regen_points=max(1, regen),
                   base_maxsp=float(PLAYER_BASE_MAXSP *
                                    (max(1, wizardry) + 3)))

# Monsters whose names mark them as ranged attackers. They hit from beyond
# their authored detection radius, so pull squares and lone pulls keep at
# least RANGED_RESIDENT_RADIUS tiles from them. Sera kept dying to orc packs
# of two or three that included archers.
RANGED_RESIDENT_MARKERS = ("archer", "bowman", "slinger", "mage")
RANGED_RESIDENT_RADIUS = 6


@dataclass(slots=True)
class InventoryPolicy:
    """Conservative local valuation used before equip/sell/deposit decisions."""

    # Score gear for a Wizardry caster (Int, Pow, mana, mana regeneration)
    # rather than generically, against her stats in caster_profile.
    caster_stats: bool = False
    caster_profile: CasterProfile | None = None
    # GearScorer's profile (equipment.GEAR_STYLES): melee, caster or bow.
    gear_style: str = "melee"
    # Her live server has the new "+N" rule (equipment.live_plus_n_effect).
    plus_n_effect: bool = False

    reserve_words: tuple[str, ...] = (
        "quest", "key", "talisman", "artifact", "unique", "exceptional",
        "ring", "amulet", "spellbook", "formula", "recipe",
    )
    equipment_types: tuple[int, ...] = (
        c.TYPE_WEAPON, c.TYPE_BOW, c.TYPE_ARMOUR, c.TYPE_SHIELD,
        c.TYPE_HELMET, c.TYPE_PANTS, c.TYPE_AMULET, c.TYPE_RING,
        c.TYPE_LIGHT_APPLY, c.TYPE_CLOAK, c.TYPE_BOOTS,
        c.TYPE_GLOVES, c.TYPE_BRACERS, c.TYPE_GIRDLE,
    )
    equipment_slots: dict[int, tuple[int, ...]] = field(default_factory=lambda: {
        c.TYPE_WEAPON: (c.EQUIP_WEAPON,),
        c.TYPE_BOW: (c.EQUIP_WEAPON_RANGED,),
        c.TYPE_ARMOUR: (c.EQUIP_ARMOUR,),
        c.TYPE_SHIELD: (c.EQUIP_SHIELD,),
        c.TYPE_HELMET: (c.EQUIP_HELM,),
        c.TYPE_PANTS: (c.EQUIP_PANTS,),
        c.TYPE_AMULET: (c.EQUIP_AMULET,),
        c.TYPE_RING: (c.EQUIP_RING_RIGHT, c.EQUIP_RING_LEFT),
        c.TYPE_LIGHT_APPLY: (c.EQUIP_LIGHT,),
        c.TYPE_CLOAK: (c.EQUIP_CLOAK,),
        c.TYPE_BOOTS: (c.EQUIP_BOOTS,),
        c.TYPE_GLOVES: (c.EQUIP_GAUNTLETS,),
        c.TYPE_BRACERS: (c.EQUIP_BRACERS,),
        c.TYPE_GIRDLE: (c.EQUIP_BELT,),
    })

    identification_types: tuple[int, ...] = (
        c.TYPE_RING, c.TYPE_WAND, c.TYPE_ROD, c.TYPE_SCROLL, c.TYPE_FOOD,
        c.TYPE_POTION, c.TYPE_BOW, c.TYPE_ARROW, c.TYPE_WEAPON,
        c.TYPE_ARMOUR, c.TYPE_SHIELD, c.TYPE_HELMET, c.TYPE_PANTS,
        c.TYPE_AMULET, c.TYPE_BOOTS, c.TYPE_GLOVES, c.TYPE_BRACERS,
        c.TYPE_GIRDLE, c.TYPE_CONTAINER, c.TYPE_DRINK, c.TYPE_FLESH,
        c.TYPE_INORGANIC, c.TYPE_CLOAK, c.TYPE_GEM, c.TYPE_JEWEL,
        c.TYPE_NUGGET, c.TYPE_PEARL, c.TYPE_POWER_CRYSTAL, c.TYPE_BOOK,
        c.TYPE_LIGHT_APPLY, c.TYPE_LIGHT_REFILL, c.TYPE_SPELLBOOK,
        c.TYPE_TRINKET, c.TYPE_PAINTING,
    )

    stackable_types: tuple[int, ...] = (
        c.TYPE_POTION, c.TYPE_FOOD, c.TYPE_ARROW, c.TYPE_MONEY,
        c.TYPE_GEM, c.TYPE_LIGHT_APPLY, c.TYPE_SCROLL,
    )

    def needs_identification(self, item: Item) -> bool:
        return item.item_type in self.identification_types

    def identified(self, item: Item) -> bool:
        # The inventory protocol sends quality=255 and omits
        # condition/requirements
        # whenever FLAG_IDENTIFIED is absent. The official client uses the
        # same sentinel while parsing an inventory item.
        return not self.needs_identification(item) or item.quality != 255

    # Item types whose + (magic) raises nothing on a server with the old
    # "+N" rule: they have no AC, WC or damage for it to add to. A bare
    # "+N" ends the identified name; any real bonus follows it as a title
    # ("of strength"). From PLUS_N_EFFECT_RELEASE (``plus_n_effect``) a
    # light's + brightens it, and only a cursed one ("-N", dimmed) stays.
    WORTHLESS_PLUS_TYPES: tuple[int, ...] = (c.TYPE_LIGHT_APPLY,)

    def worthless_plus(self, item: Item) -> bool:
        """An identified +N item whose + does nothing, such as a +1 torch
        on a server with the old rule: junk, though shops still pay for it.
        On the new rule only a cursed light, which glows dimmer, is."""
        bonus = r"\s-\d+$" if self.plus_n_effect else r"\s[+-]\d+$"
        return (
            item.item_type in self.WORTHLESS_PLUS_TYPES and
            self.identified(item) and
            re.search(bonus, item.name) is not None
        )

    def sellable_junk(self, item: Item) -> bool:
        """Identified books and worthless-plus items: always worth selling.

        Shops pay only a few copper for unidentified stock, so nothing
        unidentified ever qualifies.
        """
        name = item.name.casefold()
        return (
            self.identified(item) and
            not item.flags & (c.ITEM_APPLIED | c.ITEM_UNPAID) and
            not any(word in name for word in
                    ("quest", "key", "formula", "recipe", "unique")) and
            (item.item_type == c.TYPE_BOOK or self.worthless_plus(item))
        )

    def apartment_unidentified(self, item: Item) -> bool:
        """Return an unknown item worth interrupting a farm to preserve."""
        # Ordinary food/flesh and ammunition commonly omit identification
        # metadata. They are useful supplies, not trophies worth a cross-world
        # apartment trip; carrying pressure can still trigger a later batch.
        # Books are sold once identified, never stored (literacy is no
        # reason to keep them).
        return (
            self.needs_identification(item) and
            not self.identified(item) and
            item.item_type not in (
                c.TYPE_FOOD, c.TYPE_DRINK, c.TYPE_FLESH, c.TYPE_ARROW,
                c.TYPE_BOOK)
        )
    stackable_words: tuple[str, ...] = (
        "coin", "arrow", "bolt", "torch", "potion", "scroll",
        "gem", "diamond", "ruby", "sapphire", "emerald", "ore",
        "reagent", "ingredient",
    )

    def preserve(self, item: Item) -> bool:
        name = item.name.casefold()
        if self.sellable_junk(item):
            return False
        return (
            not self.identified(item) or
            item.item_type in (c.TYPE_SPELL, c.TYPE_SKILL, c.TYPE_SPELLBOOK) or
            item.item_type in (c.TYPE_RING, c.TYPE_AMULET, c.TYPE_GEM) or
            bool(item.flags & c.ITEM_MAGICAL) or
            any(word in name for word in self.reserve_words) or
            item.quality != 255 and item.quality >= 90
        )

    def stackable(self, item: Item) -> bool:
        """Return whether locking this item could split mergeable stacks."""
        name = item.name.casefold()
        return (
            item.quantity > 1 or
            item.item_type in self.stackable_types or
            any(re.search(rf"\b{re.escape(word)}(?:s|es)?\b", name)
                for word in self.stackable_words)
        )

    # Never lost to a sale or a chest, whatever she wears (owner decision,
    # 2026-12-07: only important gear and valuables she uses stay locked).
    LOCK_WORDS: tuple[str, ...] = ("quest", "key", "talisman", "artifact", "unique")
    LOCK_TYPES: tuple[int, ...] = (c.TYPE_SPELLBOOK, c.TYPE_POWER_CRYSTAL, c.TYPE_KEY)
    # A book is locked by its name only as a quest's (should_lock).
    BOOK_LOCK_WORDS: tuple[str, ...] = ("quest",)

    def should_lock(self, item: Item) -> bool:
        """Lock only what she must never lose (owner decision, 2026-12-07):
        quest items, keys, talismans, artifacts, unread spellbooks and her
        mana crystal, and an unknown item until it is identified, so it is
        never sold for a few copper. What she wears needs no lock: no sale
        or deposit takes a worn item. Spare gear and other valuables stay
        unlocked: they go to her apartment for later use or are sold.
        Never a stackable (a lock splits stacks). A book's title is its
        subject, not what it is: "a listing of lost artifacts" is a lore
        book she has read and sells (sellable_junk), so only "quest"
        locks one (live 2026-12-20: 30 such books, 16 kg, kept locked)."""
        if self.stackable(item) or item.item_type in (c.TYPE_SPELL, c.TYPE_SKILL):
            return False
        name = item.name.casefold()
        words = (self.BOOK_LOCK_WORDS if item.item_type == c.TYPE_BOOK
                 else self.LOCK_WORDS)
        return bool(
            not self.identified(item) or
            item.item_type in self.LOCK_TYPES or
            any(word in name for word in words
                if word != "key" or self.key_named(item)))

    @staticmethod
    def key_named(item: Item) -> bool:
        """Whether "key" in an item's name marks a key: not on a key ring,
        a container that only holds keys (storage.key_ring)."""
        from .storage import key_ring
        return "key" in item.name.casefold() and not key_ring(item)

    def apartment_valuable(self, item: Item) -> bool:
        """Return a safely storable identified trophy or rare item."""
        name = item.name.casefold()
        if (not self.identified(item) or self.stackable(item) or
                self.worthless_plus(item) or
                item.flags & (c.ITEM_APPLIED | c.ITEM_UNPAID) or
                item.item_type in (c.TYPE_SPELL, c.TYPE_SKILL, c.TYPE_MONEY) or
                # Power crystals are renewable combat-mana reserves, not
                # inert trophies. Keep them carried even when magical/rare.
                item.item_type == c.TYPE_POWER_CRYSTAL or
                self.key_named(item) or
                any(word in name for word in
                    ("quest", "talisman", "spellbook"))):
            return False
        valuable_types = (*self.equipment_types, c.TYPE_GEM, c.TYPE_JEWEL,
                          c.TYPE_PEARL, c.TYPE_POWER_CRYSTAL,
                          c.TYPE_TRINKET, c.TYPE_PAINTING)
        return bool(
            item.item_type in valuable_types and (
                item.flags & c.ITEM_MAGICAL or item.quality >= 90) or
            re.search(
                r"ring of (?:the )?ghost|"
                r"bow of accuracy", name))

    def gear_score(self, item: Item) -> int:
        if item.item_type not in self.equipment_types:
            return -1
        quality = 50 if item.quality == 255 else item.quality
        condition = 100 if item.condition == 255 else item.condition
        name = item.name
        caster = 0
        if self.caster_stats:
            # Wizardry spends mana and scales with Pow: value these bonuses
            # by what they actually add, never as a generic "+N".
            bonuses = (caster_bonuses(name) or
                       dict(item.extra.get("examined_caster_bonuses") or {}))
            caster = round(self.caster_value(
                bonuses, worn=bool(item.flags & c.ITEM_APPLIED),
                weapon=item.item_type in (c.TYPE_WEAPON, c.TYPE_BOW)))
            name = re.sub(
                r"\bmana reg\.\s*[+-]\d+(?:\.\d+)?|\b(?:Int|Pow|mana)[+-]\d+",
                "", name, flags=re.I)
        # Protections and specials count by what they save her
        # (shown_defence), and an item's power gives her nothing.
        named_bonus = sum(int(value) for value in re.findall(
            r"[+]([0-9]+)", re.sub(r"\(Protections:[^)]*\)|\(item power[^)]*\)", "",
                                   name, flags=re.I)))
        return (quality * 2 + condition + named_bonus * 8 + caster +
                (120 if item.flags & c.ITEM_MAGICAL else 0))

    def caster_value(self, bonuses: dict[str, int], *, worn: bool = False,
                     weapon: bool = False) -> float:
        """Gear-score worth of caster bonuses, from the server's formulas.

        Each bonus counts only for the spell damage, max mana and mana
        regeneration it actually adds at her stats: Pow+1 from 13 to 14
        adds nothing, from 15 to 16 it adds 15% spell damage. A worn item
        is valued from her stats without it. Int adds only max mana, and
        never counts for more than the same Pow change would.
        """
        profile = self.caster_profile or CasterProfile()
        power_change = bonuses.get("pow", 0)
        int_change = bonuses.get("int", 0)
        # The server adds max mana and regeneration only from non-weapons.
        mana = 0 if weapon else bonuses.get("mana", 0)
        regen = 0 if weapon else bonuses.get("regen", 0)
        power = profile.power - (power_change if worn else 0)
        intelligence = profile.intelligence - (int_change if worn else 0)

        def maxsp_gain(power: int, intelligence: int, power_change: int,
                       int_change: int, mana: int) -> float:
            return mana + profile.base_maxsp * (
                stat_bonus(SP_BONUS, intelligence + int_change) -
                stat_bonus(SP_BONUS, intelligence) +
                (stat_bonus(SP_BONUS, power + power_change) -
                 stat_bonus(SP_BONUS, power)) / 2.5)

        own = maxsp_gain(power, intelligence, power_change, int_change, mana)
        maxsp = max(1.0, profile.maxsp - (own if worn else 0))
        regen_points = max(1, profile.regen_points - (regen if worn else 0))
        regen_rate = (regen_points * MANA_REGEN_PER_POINT + maxsp +
                      MANA_REGEN_FLOOR)

        def value(power: int, intelligence: int, power_change: int = 0,
                  int_change: int = 0, mana: int = 0,
                  regen: int = 0) -> float:
            sp = maxsp_gain(power, intelligence, power_change, int_change,
                            mana)
            damage = (stat_bonus(SPELL_DAMAGE_BONUS, power + power_change) -
                      stat_bonus(SPELL_DAMAGE_BONUS, power))
            return (CASTER_GAIN_WEIGHTS["damage"] * damage * 100 +
                    CASTER_GAIN_WEIGHTS["maxsp"] * sp / maxsp * 100 +
                    CASTER_GAIN_WEIGHTS["regen"] *
                    (regen * MANA_REGEN_PER_POINT + sp) / regen_rate * 100)

        int_value = value(power, intelligence, int_change=int_change)
        # The same change to Pow at the same stat value bounds Int's worth.
        as_power = value(intelligence, intelligence, power_change=int_change)
        int_value = (min(int_value, as_power) if int_change > 0 else
                     max(int_value, as_power))
        return (value(power, intelligence, power_change=power_change) +
                int_value + value(power, intelligence, mana=mana) +
                value(power, intelligence, regen=regen))

    def weight_ratio(self, client: AtrinikClient) -> float:
        limit = float(client.state.stats.get("weight_limit", 0) or 0)
        if limit <= 0:
            return 0.0
        carried = sum(item.weight * item.quantity
                      for item in client.state.inventory)
        return carried / limit


class ManaCrystal:
    """Bank and draw mana with a carried power crystal, such as Gandyld's.

    The server's rules (types/power_crystal.c): applying it at full mana
    stores min(space, sp / 2); applying it below full draws
    min(missing, stored); anything else does nothing. Examining it shows
    its capacity and a coarse charge. After that, the mana change each apply
    causes keeps the stored amount up to date. Both live in the crystal's
    item extras until the inventory is replayed, so every farm shares them.
    """

    EXAMINE = re.compile(
        r"It has capacity of (\d+)(?:\.(\d))?(k)?(?: and is ([a-z ]+))?\.",
        re.I)
    # The least each examine charge word can mean, as a fraction of the
    # capacity (types/player.c): "half full" is 30-59%, and so on.
    CHARGE_FLOOR = {
        "empty": 0.0, "almost empty": 0.0, "partially filled": 0.1,
        "half full": 0.3, "well charged": 0.6, "almost full": 0.9,
        "fully charged": 1.0,
    }
    EXAMINE_TIMEOUT = 3.0
    EXAMINE_RETRY = 60.0
    # How long an apply's mana change may take to show. No change at all
    # means nothing moved: the crystal was full (bank) or empty (draw).
    APPLY_SETTLE = 1.5

    @staticmethod
    def carried(client: AtrinikClient) -> Item | None:
        crystals = [item for item in client.state.inventory
                    if item.item_type == c.TYPE_POWER_CRYSTAL and
                    not item.flags & c.ITEM_UNPAID]
        return max(crystals, key=lambda item: int(
            item.extra.get("crystal_capacity", 0) or 0), default=None)

    @staticmethod
    def known(item: Item) -> tuple[int, int] | None:
        """The crystal's (capacity, stored mana), once examined."""
        capacity = item.extra.get("crystal_capacity")
        stored = item.extra.get("crystal_stored")
        if capacity is None or stored is None:
            return None
        return int(capacity), int(stored)

    @classmethod
    def known_charge(cls, client: AtrinikClient) -> int | None:
        """Mana the carried crystal holds; None without one or unexamined.

        Code deciding whether she can still cast (for example by counting
        on a mana restorer) should treat only a positive charge as one.
        """
        item = cls.carried(client)
        known = cls.known(item) if item is not None else None
        return known[1] if known is not None else None

    @classmethod
    def has_charge(cls, client: AtrinikClient) -> bool:
        return (cls.known_charge(client) or 0) > 0

    @classmethod
    def read_examine(cls, item: Item, text: str) -> bool:
        match = cls.EXAMINE.search(text)
        if match is None:
            return False
        capacity = int(match.group(1))
        if match.group(3):
            capacity = capacity * 1000 + int(match.group(2) or 0) * 100
        charge = (match.group(4) or "empty").strip().casefold()
        stored = round(capacity * cls.CHARGE_FLOOR.get(charge, 0.0))
        if charge == "almost empty":
            stored = min(capacity, 1)
        item.extra["crystal_capacity"] = capacity
        item.extra["crystal_stored"] = stored
        return True

    @classmethod
    async def learn(cls, client: AtrinikClient, item: Item) -> bool:
        """Examine the crystal once. True while the answer is awaited."""
        if cls.known(item) is not None:
            return False
        now = time.monotonic()
        pending = item.extra.get("crystal_examine")
        if pending is not None:
            position, sent_at = pending
            if any(cls.read_examine(item, entry[3])
                   for entry in client.state.messages_since(position)
                   if len(entry) > 3):
                item.extra.pop("crystal_examine", None)
                recorder = getattr(client, "record_action", None)
                if recorder is not None:
                    capacity, stored = cls.known(item) or (0, 0)
                    recorder("mana-crystal-examine",
                             f"{item.name}: about {stored}/{capacity} sp")
                return False
            if now - sent_at < cls.EXAMINE_TIMEOUT:
                return True
            item.extra.pop("crystal_examine", None)
            item.extra["crystal_examine_retry_at"] = now + cls.EXAMINE_RETRY
            return False
        if now < float(item.extra.get("crystal_examine_retry_at", 0.0)):
            return False
        if gear_examine_pending(client):
            # One examine in flight at a time: hers answers first.
            return True
        item.extra["crystal_examine"] = (client.state.message_count, now)
        await client.examine(item.tag)
        return True

    @classmethod
    def settle(cls, client: AtrinikClient, item: Item) -> bool:
        """Account a sent apply once its mana change shows. True while the
        change is awaited."""
        pending = item.extra.get("crystal_apply")
        if pending is None:
            return False
        kind, before, sent_at = pending
        observed_at = float(client.state.stat_observed_at.get("sp", 0.0))
        sp = int(client.state.stats.get("sp", 0) or 0)
        moved = max(0, before - sp) if kind == "bank" else max(0, sp - before)
        # An earlier cast acknowledgement or a regeneration tick can arrive
        # before the apply's result. Only a transfer in the expected direction
        # settles early; otherwise wait out the apply window before concluding
        # that the crystal was full or empty. One SP may just be regeneration.
        if ((observed_at <= sent_at or moved < (1 if kind == "bank" else 2)) and
                time.monotonic() - sent_at < cls.APPLY_SETTLE):
            return True
        item.extra.pop("crystal_apply", None)
        known = cls.known(item)
        if known is None:
            return False
        capacity, stored = known
        if kind == "bank":
            stored = capacity if not moved else min(capacity, stored + moved)
        else:
            # A point of regeneration may land at the same time.
            stored = 0 if moved < 2 else max(0, stored - moved)
        item.extra["crystal_stored"] = stored
        return False

    @classmethod
    async def _apply(cls, client: AtrinikClient, item: Item, kind: str,
                     detail: str, sp: int | None = None) -> None:
        if sp is None:
            sp = int(client.state.stats.get("sp", 0) or 0)
        item.extra["crystal_apply"] = (kind, sp, time.monotonic())
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder(f"mana-crystal-{kind}", detail)
        await client.apply(item.tag)

    @classmethod
    async def bank(cls, client: AtrinikClient) -> bool:
        """At full mana, store half of it while the crystal has room.

        True when this tick examined, applied or awaited the crystal.
        """
        item = cls.carried(client)
        if item is None:
            return False
        if cls.settle(client, item) or await cls.learn(client, item):
            return True
        known = cls.known(item)
        sp = int(client.state.stats.get("sp", 0) or 0)
        maxsp = int(client.state.stats.get("maxsp", 0) or 0)
        if known is None or maxsp <= 0 or sp < maxsp or sp < 2:
            return False
        capacity, stored = known
        if stored >= capacity:
            return False
        await cls._apply(
            client, item, "bank",
            f"sp={sp}/{maxsp}; crystal {stored}/{capacity} "
            f"+{min(capacity - stored, sp // 2)}")
        return True

    @classmethod
    async def draw(cls, client: AtrinikClient,
                   sp: int | None = None) -> bool:
        """Below full mana, take back what the crystal holds.

        ``sp`` is her mana net of casts sent but not yet acknowledged, so a
        cast's cost landing after the apply is not read as a failed draw.
        True when this tick applied the crystal.
        """
        item = cls.carried(client)
        if item is None or cls.settle(client, item):
            return False
        known = cls.known(item)
        observed = int(client.state.stats.get("sp", 0) or 0)
        sp = observed if sp is None else min(observed, int(sp))
        maxsp = int(client.state.stats.get("maxsp", 0) or 0)
        if known is None or not 0 <= observed < maxsp:
            return False
        capacity, stored = known
        if stored <= 0:
            return False
        await cls._apply(
            client, item, "draw",
            f"sp={sp}/{maxsp}; crystal {stored}/{capacity} "
            f"-{min(maxsp - sp, stored)}", sp=sp)
        return True


# What cast_identify (server/spell_effect.c) says when it identified nothing.
IDENTIFY_NOTHING_MESSAGE = re.compile(
    r"^You can't reach anything unidentified in your inventory\.", re.I)
IDENTIFY_TOO_STRONG_MESSAGE = re.compile(
    r"^The .+ is too powerful for this identify!", re.I)
# A cast the place refused (cast_spell): no fault of what cast it.
CAST_BLOCKED_MESSAGE = re.compile(
    r"^(?:Something blocks |Powerful countermagic cancels )", re.I)
# A rod out of charge, which regains it in seconds, and a device above her
# skill (types/rod.c).
ROD_EMPTY_MESSAGE = re.compile(
    r"^The .+ whines for a while, but nothing happens", re.I)
DEVICE_REFUSED_MESSAGE = re.compile(
    r"^The .+ is impossible to handle for you", re.I)


class InventoryCapabilityTask(BotTask):
    """Use a known spell or identified consumable/device for maintenance.

    One attempt uses one source. A source that had no effect gives way to
    the others for MISS_SECONDS, and a wand that said poof is left out
    until it is recharged, or for EMPTY_WAND_RECHECK_SECONDS
    (``empty_wands``); ``try_next`` says whether the next one may be used
    at once. What was learned is kept by item name, since every reconnect
    (a progress checkpoint, every few minutes) gives her items new tags:
    the empty wands in her memory, the rest until a restart.
    """

    PURPOSE_IDENTIFY = "identify"
    PURPOSE_DISEASE = "disease"
    PURPOSE_POISON = "poison"
    PURPOSE_CONFUSION = "confusion"
    PURPOSE_DEPLETION = "depletion"
    TIMEOUT_SECONDS = 8.0
    # A source without effect comes after every other one for this long.
    MISS_SECONDS = 2 * 3600.0
    # An item too strong for a source is tried once more after this long, in
    # case one of the same name took its place.
    RECHECK_SECONDS = 24 * 3600.0
    # A source is fired once her action timer ran out, at the latest after
    # this long: the server drops an earlier FIRE of a device without a word.
    TIMER_WAIT_SECONDS = 10.0
    # Above every source's level (_identify_limits).
    NO_LEVEL_HELPS = 1_000_000

    def __init__(self, purpose: str):
        if purpose not in (
                self.PURPOSE_IDENTIFY, self.PURPOSE_DISEASE,
                self.PURPOSE_POISON, self.PURPOSE_CONFUSION,
                self.PURPOSE_DEPLETION):
            raise ValueError(f"unknown inventory capability {purpose!r}")
        super().__init__(f"inventory-capability:{purpose}")
        self.purpose = purpose
        self._source_tag = 0
        self._source_type = 0
        # Kept from before its use, which may use it up.
        self._source_level = 0
        self._source_name = ""
        self._previous_ranged_tag = 0
        self._unknown_tags: set[int] = set()
        self._feedback_start = 0
        self._sent_at = 0.0
        # The same moment on the messages' clock, and their count then.
        self._sent_wall = 0.0
        self._sent_position = 0
        self._device_apply_at = 0.0
        self._timer_wait_at = 0.0
        self._restore_at = 0.0
        self._result: tuple[bool, str] | None = None
        # Its device or spell had no effect, which cost no consumable.
        self._gives_way = False

    @staticmethod
    def _memory(client: AtrinikClient, name: str) -> dict:
        memory = getattr(client, name, None)
        if memory is None:
            memory = {}
            setattr(client, name, memory)
        return memory

    @classmethod
    def _misses(cls, client: AtrinikClient
                ) -> dict[tuple[str, str], tuple[int, float]]:
        """Uses without effect in a row, and until when they count, per
        (purpose, source name)."""
        return cls._memory(client, "capability_misses")

    @classmethod
    def _identify_limits(cls, client: AtrinikClient
                         ) -> dict[tuple, tuple[int, int, float]]:
        """The highest source level that failed to identify an item
        (_look), how many like it she carried, and when."""
        return cls._memory(client, "identify_limits")

    @staticmethod
    def _look(item: Item) -> tuple:
        """What an unknown item keeps through a reconnect."""
        return item.name, item.item_type, item.weight

    @staticmethod
    def _level(item: Item) -> int:
        match = re.search(r"\(lvl (\d+)\)", item.name)
        return int(match.group(1)) if match else 0

    @classmethod
    def _unidentified_tags(cls, client: AtrinikClient) -> set[int]:
        policy = InventoryPolicy()
        return {item.tag for item in client.state.inventory
                if cls._safe_item(item) and not policy.identified(item)}

    @classmethod
    def _miss_rank(cls, client: AtrinikClient, purpose: str, name: str) -> int:
        """0 for a source without a recent miss, else its misses in a row."""
        count, until = cls._misses(client).get((purpose, name), (0, 0.0))
        return count if time.monotonic() < until else 0

    @classmethod
    def _beaten_level(cls, client: AtrinikClient) -> int:
        """The highest level that failed on every unknown item she carries;
        0 when one of them is still untried."""
        limits = cls._identify_limits(client)
        if not limits:
            return 0
        unknown = cls._unidentified_tags(client)
        looks = Counter(cls._look(client.state.items[tag]) for tag in unknown)
        now = time.monotonic()

        def beaten(look: tuple, carried: int) -> int:
            level, count, at = limits.get(look, (0, 0, 0.0))
            return level if (carried <= count and
                             now - at < cls.RECHECK_SECONDS) else 0
        return min((beaten(*pair) for pair in looks.items()), default=0)

    def try_next(self, client: AtrinikClient) -> bool:
        """Whether, after this failure, another source without a recent miss
        may be used at once. Not after a scroll or potion, so sources that
        all fail cost at most one consumable per retry."""
        return self._gives_way and any(
            not self._miss_rank(client, self.purpose, item.name)
            for item in self.candidates(client, self.purpose)[:1])

    @staticmethod
    def _safe_item(item: Item) -> bool:
        return not item.flags & (
            c.ITEM_UNPAID | c.ITEM_CURSED | c.ITEM_DAMNED)

    @classmethod
    def candidates(cls, client: AtrinikClient, purpose: str) -> list[Item]:
        """Return usable sources in renewable/cheap-first order.

        A wand known to be empty is left out, and so is an identify source
        no stronger than one that already failed on every unknown item she
        carries. Sources with a recent miss come last, fewest misses first.
        """
        policy = InventoryPolicy()
        spell_names = {
            cls.PURPOSE_IDENTIFY: ("identify",),
            cls.PURPOSE_DISEASE: ("cure disease", "restoration"),
            cls.PURPOSE_POISON: ("cure poison", "restoration"),
            cls.PURPOSE_CONFUSION: ("cure confusion", "restoration"),
            cls.PURPOSE_DEPLETION: ("remove depletion",),
        }[purpose]
        item_names = {
            cls.PURPOSE_IDENTIFY: ("identify",),
            cls.PURPOSE_DISEASE: ("cure illness", "cure disease"),
            # The content's cure for poison is the potion of cure sickness.
            cls.PURPOSE_POISON: ("cure sickness", "cure poison"),
            cls.PURPOSE_CONFUSION: ("cure confusion",),
            cls.PURPOSE_DEPLETION: ("remove depletion",),
        }[purpose]
        sp = int(client.state.stats.get("sp", 0) or 0)
        spells = [
            item for item in client.state.inventory
            if item.item_type == c.TYPE_SPELL and
            item.name.casefold() in spell_names and
            int(item.extra.get("cost", 0) or 0) <= sp
        ]
        empty = empty_wands(client)
        devices = [
            item for item in client.state.inventory
            if item.item_type in (c.TYPE_ROD, c.TYPE_WAND) and
            policy.identified(item) and cls._safe_item(item) and
            item.tag not in empty and
            any(name in item.name.casefold() for name in item_names)
        ]
        consumables = [
            item for item in client.state.inventory
            if item.item_type in (c.TYPE_SCROLL, c.TYPE_POTION) and
            policy.identified(item) and cls._safe_item(item) and
            any(name in item.name.casefold() for name in item_names)
        ]
        # Spells cost only regenerating SP; rods regenerate charges; wands and
        # finally one-shot consumables follow in that order.
        # The strongest of a kind first: where it fails, a weaker one would.
        devices.sort(key=lambda item: (
            item.item_type != c.TYPE_ROD, -cls._level(item)))
        consumables.sort(key=lambda item: (
            item.item_type != c.TYPE_SCROLL, -cls._level(item)))
        sources = spells + devices + consumables
        if purpose == cls.PURPOSE_IDENTIFY:
            # A spell or an unnamed level is not judged by its level.
            beaten = cls._beaten_level(client)
            sources = [item for item in sources
                       if not 0 < cls._level(item) <= beaten]
        return sorted(sources, key=lambda item: cls._miss_rank(
            client, purpose, item.name))

    def _remaining_unknown(self, client: AtrinikClient) -> set[int]:
        policy = InventoryPolicy()
        return {
            tag for tag in self._unknown_tags
            if tag in client.state.items and
            not policy.identified(client.state.items[tag])
        }

    def _feedback(self, client: AtrinikClient) -> str:
        return "\n".join(
            entry[3].casefold()
            for entry in client.state.messages_since(self._feedback_start)
            if len(entry) > 3)

    def _succeeded(self, client: AtrinikClient) -> bool:
        if self.purpose == self.PURPOSE_IDENTIFY:
            return bool(self._unknown_tags - self._remaining_unknown(client))
        if self.purpose == self.PURPOSE_DEPLETION:
            return not any(
                item.item_type == c.TYPE_FORCE and
                item.name.casefold() == "depletion"
                for item in client.state.inventory)
        if (getattr(client.state, "statuses_known", False) and
                not ailments.active(client.state, self.purpose)):
            return True
        return ailments.cured_text(self.purpose, [self._feedback(client)])

    def _no_effect(self, client: AtrinikClient) -> str | None:
        """Why the source just used had no effect, once the server said so
        or TIMEOUT_SECONDS passed; None while that is open. Notes what it
        says of the source, for the next pick (``candidates``)."""
        source = client.state.items.get(self._source_tag)
        # Only the readied wand is hers to blame: a heal may have readied
        # another meanwhile, and the server just says "The wand says poof."
        if (self._source_type == c.TYPE_WAND and source is not None and
                source.flags & c.ITEM_APPLIED and
                observe_wand_feedback(client, self._source_tag, self._sent_wall)):
            name = source.name.casefold()
            note_empty_wands(client, name, sum(
                item.name.casefold() == name and wand_known_empty(client, item)
                for item in client.state.inventory))
            self._gives_way = True
            return f"{self.purpose} wand is empty"
        texts = [str(entry[3]).strip() for entry in
                 client.state.messages_since(self._sent_position)
                 if len(entry) > 3]

        def said(pattern: re.Pattern) -> bool:
            return any(pattern.match(text) for text in texts)
        if said(CAST_BLOCKED_MESSAGE):
            return f"{self.purpose} capability is blocked here"
        nothing = (self.purpose == self.PURPOSE_IDENTIFY and
                   said(IDENTIFY_NOTHING_MESSAGE))
        device = self._source_type in (c.TYPE_ROD, c.TYPE_WAND)
        uncharged = device and said(ROD_EMPTY_MESSAGE)
        if (not nothing and not uncharged and
                not (device and said(DEVICE_REFUSED_MESSAGE)) and
                time.monotonic() - self._sent_at <= self.TIMEOUT_SECONDS):
            return None
        remaining = self._remaining_unknown(client)
        # With no unknown item to hold it against (only a cursed or unpaid
        # one, say), it is a miss like any other.
        if nothing and remaining and (level := self._source_level):
            # The items were too strong, not the source at fault: its level
            # rules it out for them alone, and it keeps its place.
            if not said(IDENTIFY_TOO_STRONG_MESSAGE):
                # Not even refused: no source of any level reaches them.
                level = self.NO_LEVEL_HELPS
            limits, now = self._identify_limits(client), time.monotonic()
            looks = Counter(self._look(client.state.items[tag])
                            for tag in remaining)
            for look, count in looks.items():
                known, carried, at = limits.get(look, (0, 0, 0.0))
                if carried < count or now - at >= self.RECHECK_SECONDS:
                    known = 0
                limits[look] = max(level, known), count, now
            self._gives_way = device
        else:
            self._note_miss(client, RECALL_DEVICE_RETRY_SECONDS
                            if uncharged else self.MISS_SECONDS)
        return f"{self.purpose} capability produced no verified effect"

    def _note_miss(self, client: AtrinikClient, seconds: float) -> None:
        key = self.purpose, self._source_name
        self._misses(client)[key] = (
            self._miss_rank(client, *key) + 1, time.monotonic() + seconds)
        self._gives_way = self._source_type not in (
            c.TYPE_SCROLL, c.TYPE_POTION)

    def _timer_running(self, client: AtrinikClient) -> bool:
        """Whether to wait for her action timer before a FIRE."""
        now = time.monotonic()
        if not self._timer_wait_at:
            self._timer_wait_at = now
        return (now - self._timer_wait_at < self.TIMER_WAIT_SECONDS and
                bool(effective_action_time(client, now - HEAL_TIMER_MARGIN)))

    def _sent(self, client: AtrinikClient) -> None:
        """Note the moment before the source is used."""
        self._sent_at = time.monotonic()
        self._sent_wall = time.time()
        self._sent_position = client.state.message_count

    async def _finish_after_device_restore(
            self, client: AtrinikClient, success: bool, reason: str) -> None:
        source = client.state.items.get(self._source_tag)
        if source is not None and source.flags & c.ITEM_APPLIED:
            restore = client.state.items.get(self._previous_ranged_tag)
            await client.apply(restore.tag if restore is not None else source.tag)
            self._restore_at = time.monotonic()
            self._result = success, reason
            return
        if success:
            self.complete()
        else:
            self.fail(reason)

    async def tick(self, client: AtrinikClient) -> None:
        if self.status == TaskStatus.READY:
            await self.start(client)
            self._feedback_start = client.state.message_count
            self._unknown_tags = self._unidentified_tags(client)
        if self._result is not None:
            source = client.state.items.get(self._source_tag)
            restore = client.state.items.get(self._previous_ranged_tag)
            restored = (
                restore is not None and restore.flags & c.ITEM_APPLIED
            ) if self._previous_ranged_tag else (
                source is None or not source.flags & c.ITEM_APPLIED)
            if restored or time.monotonic() - self._restore_at > 3.0:
                success, reason = self._result
                if success:
                    self.complete()
                else:
                    self.fail(reason)
            return
        if self._sent_at:
            if self._succeeded(client):
                self._misses(client).pop((self.purpose, self._source_name), None)
                await self._finish_after_device_restore(client, True, "")
            elif (reason := self._no_effect(client)) is not None:
                await self._finish_after_device_restore(client, False, reason)
            return
        if self._device_apply_at:
            await self.start_device_if_ready(client)
            return
        candidates = self.candidates(client, self.purpose)
        if not candidates:
            self.fail(f"no usable {self.purpose} capability")
            return
        source = candidates[0]
        self._source_tag = source.tag
        self._source_type = source.item_type
        self._source_level = self._level(source)
        self._source_name = source.name
        if source.item_type in (c.TYPE_ROD, c.TYPE_WAND):
            if not source.flags & c.ITEM_APPLIED:
                self._previous_ranged_tag = int(
                    client.state.equipment.get(c.EQUIP_WEAPON_RANGED, 0) or 0)
                await client.apply(source.tag)
                self._device_apply_at = time.monotonic()
                return
            if self._timer_running(client):
                return
            self._sent(client)
            # By its tag: tag 0 fires whatever is readied, an arrow included.
            await client.fire(0, source.tag)
        elif source.item_type == c.TYPE_SPELL:
            if self._timer_running(client):
                return
            self._sent(client)
            await client.fire(0, source.tag)
        else:
            self._sent(client)
            await client.apply(source.tag)
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder(
                "inventory-capability",
                f"{self.purpose} via {source.name} type={source.item_type}")

    async def abandon(self, client: AtrinikClient) -> None:
        """Stop here, with her own ranged item back in hand if this swapped
        it for a device: also when the server has yet to answer the swap, as
        it takes them in order. A restore already sent is not sent again:
        applying an item twice puts it away."""
        if not self._device_apply_at or self._result is not None:
            return
        source = client.state.items.get(self._source_tag)
        if client.state.items.get(self._previous_ranged_tag) is not None:
            await client.apply(self._previous_ranged_tag)
        elif source is not None and source.flags & c.ITEM_APPLIED:
            await client.apply(source.tag)

    async def start_device_if_ready(self, client: AtrinikClient) -> bool:
        """Fire a device after its applied-state update (testable helper)."""
        if not self._device_apply_at or self._sent_at:
            return False
        source = client.state.items.get(self._source_tag)
        if source is not None and source.flags & c.ITEM_APPLIED:
            if self._timer_running(client):
                return True
            self._sent(client)
            await client.fire(0, source.tag)
            return True
        if time.monotonic() - self._device_apply_at > 3.0:
            self._note_miss(client, self.MISS_SECONDS)
            self.fail(f"could not ready {self.purpose} device")
        return True


@dataclass
class BowShot:
    """What bow training may shoot now (FarmTask.bow_training_shot)."""

    distance: int
    x: int
    y: int
    obj: Any
    direction: int
    bow: Item
    arrows: Item


@dataclass
class BowFight:
    """One training kill under way (FarmTask.bow_training_step)."""

    target_id: int
    archery: int
    distance: int
    started_at: float
    hp: int                 # hers, as last seen
    lost: int = 0           # her health lost, heals not counted against it
    shots: int = 0
    shot_at: float = float("-inf")
    target_hp: int = 101    # its lowest health seen, in percent, and since when
    progress_at: float = 0.0
    step_at: float = 0.0    # its last step with the bow
    name: str = "a creature"


@dataclass
class ArrowsOut:
    """Arrows shot at one target, until they are back (_track_arrows)."""

    target_id: int
    name: str
    carried: int            # her arrows and archery experience before them
    experience: int
    shot_at: float
    key: tuple[str, int, int] | None = None     # its square, then its corpse's
    died_at: float = 0.0
    done_at: float = 0.0    # when its corpse had nothing more for her
    seen_at: float = 0.0    # when it was last in view


class FarmTask(BotTask):
    """Farm the current zone/patrol for XP, bosses, or an item."""

    MELEE_SWING_HOLD_SECONDS = 0.30
    MELEE_GAP_TIMEOUT = 2.5
    # loot_nearby probes a probable hidden corpse (a vanished engaged
    # target's last tile) only on her map within this many tiles, and gives
    # it up after this many failed tries (corpse_probe_pending).
    CORPSE_PROBE_RANGE = 7
    CORPSE_PROBE_ATTEMPTS = 5
    # After a pull she holds at its anchor this long for the target to come,
    # rather than walking to it and into whatever stands beside it.
    PULL_WAIT_SECONDS = 8.0
    # A pulled target that did not come and is no longer alone is left for
    # this long.
    PULL_SET_ASIDE_SECONDS = 120.0
    # A spawn's clear pull square anchors a target this close to the spawn,
    # provided the square is this close to her.
    PULL_SQUARE_SPAWN_RANGE = 6
    PULL_SQUARE_REACH = 7
    # The farthest next patrol square she may hold beside (patrol_holds).
    PATROL_HOLD_TILES = 1
    # She forgets the squares learned as blocked that cut her patrol's way
    # at most this often (patrol-blocks-reset).
    PATROL_BLOCK_RESET_SECONDS = 60.0
    # A spawn square that stopped her patrol step this often is a wall until
    # she gains experience (patrol_step_direction).
    SPAWN_WALL_BUMPS = 2
    # A patrol with no step to any square for this long (patrol_stall)
    # routes through the squares the pull plan keeps out of, and once no
    # way is left even so, gives up the patrol (patrol_stalled).
    PATROL_STALL_SECONDS = 180.0
    # With every patrol square behind the map's own walls (walled_off), she
    # waits only this long: waiting opens none she can pass.
    PATROL_WALLED_SECONDS = 10.0
    # A patrol square with no way round the kept-out squares is passed over
    # this often before she walks through them (press_on), never where this
    # many spawns would wake at once.
    PATROL_PASS_OVERS = 1
    PATROL_CROWD = 3
    # Her patrol keeps out of the reach of a creature she will not fight
    # (out_of_league) this long after she last saw it (wary_squares).
    WARY_SECONDS = 60.0
    # Patrol ticks farther apart than this (seconds: a fight, a rest, loot,
    # a detour in between) are no one stall.
    PATROL_STALL_GAP_SECONDS = 15.0
    FINISHER_FEEDBACK_GRACE_SECONDS = 2.0
    WIZARD_FINISHER_CAST_LIMIT = 6
    # Spell-only training holds its target this far away between casts:
    # out of melee reach, inside the view and magic bullet's 12-tile flight.
    CASTER_MIN_RANGE = 4
    CASTER_MAX_RANGE = 8
    BULLET_RANGE = 12
    # A fielded cone caster (Firestorm, Icestorm; fielded_cone) holds her
    # target 2 to 4 tiles away instead: at 2 it takes the cone's full three
    # hits without reaching her, and she casts at rings up to 4 (two hits).
    CONE_MIN_RANGE = 2
    CONE_MAX_RANGE = 4
    # A pack cast (cone_pack_cast) needs a shot worth a finisher cast (the
    # hits of ring CONE_MAX_RANGE), SP for this many casts beyond the
    # healing reserve unless the mana crystal holds a charge, and at most
    # this many active threats within 4 tiles; otherwise, or with an
    # authored caster or an out-of-league kind among them, she splits the
    # pack as before.
    PACK_CAST_MIN_CASTS = 2
    PACK_CAST_MAX_PACK = 4
    # A pack she wins (cone_pack_hopeless: outlook holds, a cast for every
    # member) is fought up to this size, its authored casters within reach
    # included (owner request, 2026-12-21: clear packs with Firestorm
    # rather than flee them).
    PACK_CAST_STRONG_MAX = 6
    # A fielded cone caster's flee line with three or more active threats
    # within 4 tiles (pack_flee_line; owner decision, 2026-12-06): above it
    # she casts into the pack, at or below it she heals or splits it. Other
    # builds keep pack_flee's 0.94.
    CONE_PACK_FLEE = 0.85
    # Cone casts that did no damage (_settle_cone_effect), judged this long
    # after each (the cone burns five ticks), before the fighters they
    # covered are futile for cones from her square, or for
    # CONE_FUTILE_SECONDS anywhere when every hit line said 0 (immune).
    CONE_FUTILE_LIMIT = 2
    CONE_FUTILE_SECONDS = 300.0
    # A cone is judged once the hit of its deepest covered ring (that ring's
    # tick, cone.c) plus CONE_EFFECT_TICKS (alignment, a step's move debt)
    # and a round trip (her last acknowledgement's, or CAST_ACK_SECONDS)
    # can have arrived, and not before her next cast is ready.
    CONE_EFFECT_TICKS = 2
    # A futile line (a target and her square) is futile this long.
    FUTILE_LINE_SECONDS = 300.0
    # Storm pulls (storm_pull_tick; COMBAT.md, "Storm pull planner"):
    # - a group's kill needs STORM_SPARE_CASTS beyond storm_casts_needed;
    # - she turns once every chaser is at ring STORM_TURN_RING or nearer in
    #   one cone, and gathers for at most STORM_GATHER_SECONDS;
    # - she keeps every chaser within STORM_LEASH_TILES (two inside the
    #   server's MAX_AGGRO_RANGE), so none gives up mid-gather;
    # - a chaser MAX_AGGRO_RANGE or more away, or out of view, has given
    #   up after the server's MAX_AGGRO_TIME + 1 of its chase moves at its
    #   kind's speed (storm_forget: orcs about 8.5 s, puddings 13), and
    #   never sooner than STORM_CHASER_SECONDS; one gone from view within
    #   STORM_KILL_TILES of her was killed;
    # - after an abort she escapes, never engaging unless cornered, until
    #   she has forgotten them (the leash) or STORM_ABORT_SECONDS;
    # - before a fight she waits for a group to show it chases her, and
    #   walks onto a storm group's square within STORM_TAG_TILES, for at
    #   most STORM_TAG_SECONDS: the square wakes the whole group.
    STORM_SPARE_CASTS = 1
    STORM_TURN_RING = 2
    STORM_GATHER_SECONDS = 6.0
    STORM_LEASH_TILES = MAX_AGGRO_RANGE - 2
    STORM_CHASER_SECONDS = 15.0
    STORM_KILL_TILES = 5
    STORM_ABORT_SECONDS = 30.0
    STORM_TAG_TILES = 3
    STORM_TAG_SECONDS = 4.0
    # Aborts that hand the chasers to the usual rules at once: below the
    # flee line, a pull with no cone to cast for STORM_GATHER_SECONDS, and
    # out of SP (dry). The others keep her escaping (_storm_escape).
    STORM_HANDBACK_REASONS = frozenset({"health", "stalled", "dry"})
    # The kite step bookkeeping's target id for storm pull steps.
    STORM_STEP_ID = -1
    # A cone cast the server has not answered with a new action timer this
    # long was dropped (socket_command_fire drops a fire while the timer
    # runs): it is sent again (cast_timer_ready).
    CAST_ACK_SECONDS = 0.5
    # A cone's own timer, known by its length, still answers it this late.
    CAST_LATE_SECONDS = 1.5
    # The cone fight cadence (cone_cast_due) applies this long after her
    # last cone cast.
    CONE_FIGHT_SECONDS = 3.0
    # How often the caster combat guard may send combat off, and how long
    # it stands aside after a breakout or stand turned to the sword.
    COMBAT_GUARD_SECONDS = 0.25
    MELEE_FALLBACK_SECONDS = 2.0
    # How long each tick's caster combat hold lasts (caster_combat_hold),
    # and how long before her timer runs out the engine wakes her for one
    # guard pass (_cone_wake_at): one server tick.
    CASTER_HOLD_SECONDS = 0.6
    GUARD_LEAD_SECONDS = SERVER_TICK_SECONDS
    # Caster first (caster_first): an authored caster hitting her this
    # close is fought before melee attackers. Across a seam only an
    # adjacent one is, since the farm does not walk onto another map.
    CASTER_FIRST_REACH = 2
    # Breaking sight (break_caster_sight): an aimed spell hit this recent,
    # with no caster within reach, makes her step behind a wall; she then
    # holds there this long rather than walk back out to a target.
    COVER_HIT_SECONDS = 12.0
    COVER_HOLD_SECONDS = 4.0
    # A retreat step across a seam (a pocket's last resort) is not taken
    # again this soon: the circuit's walk brings her straight back.
    SEAM_STEP_COOLDOWN_SECONDS = 20.0
    # Retreat steps with an attacker still adjacent before she casts at it.
    PURSUIT_CAST_STEPS = 1
    # Seconds a "healing outpaced" disengage lasts once detected.
    OUTPACED_DISENGAGE_SECONDS = 4.0
    # Heals losing the fight (heals_losing, judged over this window): from
    # the flee threshold down, heals that never lift her above this share
    # are a stalemate. The disengage then holds this long after her last
    # hit, and the creature kinds that hit her are not pulled again for
    # OUT_OF_LEAGUE_SECONDS.
    OUT_HEALED_CEILING = 0.50
    OUT_HEALED_WINDOW_SECONDS = 12.0
    OUT_HEALED_HOLD_SECONDS = 8.0
    OUT_OF_LEAGUE_SECONDS = 600.0
    # While heals lose, a step unanswered this long, or a ready heal with
    # none sent for this long, lets the heal go first.
    OUT_HEALED_ACK_WAIT_SECONDS = 0.75
    OUT_HEALED_HEAL_GAP_SECONDS = 2.5
    # The disengage keeps every retreat from standing only while she has a
    # usable heal and found a gaining step this recently (out_healed_running).
    OUT_HEALED_GAIN_SECONDS = 2.0
    # Casts from one square that did nothing before that line is futile,
    # and seconds without any shot before a target is set aside.
    FUTILE_CAST_LIMIT = 2
    CASTER_STALL_SECONDS = 10.0
    LURE_STALL_SECONDS = 12.0
    UNREACHABLE_TARGET_COOLDOWN_SECONDS = 5 * 60
    # Rest between pulls (pull_rest_due): after a kill that cost at least
    # PULL_REST_KILL_SHARE of her maximum health, or on a spot whose
    # analyzer danger (spot_danger, the health one kill costs) is that
    # share or more, she pulls nothing new until she is back to
    # PULL_REST_HEALTH and, with a healing spell, has PULL_REST_MANA of
    # her SP (at least healing_mana_reserve). A rest ends after
    # PULL_REST_LIMIT_SECONDS whatever she has regenerated.
    PULL_REST_KILL_SHARE = 0.30
    PULL_REST_HEALTH = 0.95
    PULL_REST_MANA = 0.50
    PULL_REST_LIMIT_SECONDS = 300.0
    # One at a time (isolated_target): a target at least this far from
    # every other monster in view comes before a nearer one that is not.
    PULL_ISOLATION_TILES = 4
    # A scroll of recharge read on an empty recall wand
    # (recharge_recall_wand): how long each step waits for its answer, and
    # the pause after an attempt that came to nothing.
    RECHARGE_ANSWER_SECONDS = 5.0
    RECHARGE_RETRY_SECONDS = 60.0

    def __init__(self, *, zone: str = "", target: str = "", item: str = "",
                 quantity: int = 1, level_until: int = 0,
                 patrol: list[tuple[int, int]] | None = None,
                 loot: LootPolicy | None = None, safety: SafetyPolicy | None = None,
                 combat_skill: str = "", combat_spell: str = "",
                 combat_skill_until_level: int = 0,
                 priority_spawns: list[tuple[int, int, str]] | None = None,
                 neutral_targets: bool = False,
                 aggressive_detection_ranges: dict[str, int] | None = None,
                 pull_avoidance: dict[
                     tuple[int, int], set[tuple[int, int]]] | None = None,
                 pull_squares: dict[
                     tuple[int, int], tuple[int, int]] | None = None,
                 allow_launchers: bool | None = None,
                 resident_spawns: list[tuple[int, int, int]] | None = None,
                 resident_hp: dict[str, int] | None = None,
                 resident_speed: dict[str, float] | None = None,
                 storm_groups: dict[
                     tuple[int, int],
                     Sequence[tuple[int, int, str, int]]] | None = None,
                 turn_squares: dict[
                     tuple[int, int],
                     tuple[int, int] | None] | None = None):
        super().__init__(f"farm:{target or item or zone or 'current-zone'}")
        self.zone = zone
        self.target_pattern = re.compile(target, re.I) if target else None
        self.item_pattern = re.compile(item, re.I) if item else None
        self.quantity = quantity
        self.level_until = level_until
        self.patrol = patrol or []
        self.loot = loot or LootPolicy()
        self.safety = safety or SafetyPolicy()
        self.inventory_policy = InventoryPolicy()
        self.combat_skill = combat_skill.casefold().strip()
        self.combat_spell = combat_spell.casefold().strip()
        # The farm circuit's fielded build (builds.py): a caster build
        # fights with its spell (out of SP with a hostile in contact she
        # disengages), and a build's gear style replaces her training's.
        self.fielded_caster = False
        self.gear_style_override = ""
        # Whether a fielded caster is out of SP for a cast
        # (spell_only_training), and when that was last recorded.
        self._caster_dry = False
        self._caster_dry_at = float("-inf")
        # A dry caster's rest out of a fight (_dry_rest_rising): her SP when
        # it last rose and since when.
        self._dry_rest_sp: int | None = None
        self._dry_rest_since = 0.0
        # The target she was fighting when she ran dry (the latch's fight).
        self._dry_target: int | None = None
        # A fielded cone caster's last cast sent and not yet answered with a
        # new action timer: (sent at, SP cost, target id); when her last cone
        # cast was sent; and when the combat guard last sent combat off
        # (cast_timer_ready, cone_cast_due, hold_caster_combat_off).
        self._cone_cast_sent: tuple[float, int, int] | None = None
        self._cone_cast_ticks = CONE_TIMER_TICKS    # that cast's own timer
        self._last_cone_cast_at = 0.0
        self._combat_guard_at = 0.0
        # When a breakout or stand last turned to the sword (no cone shot);
        # the combat guard leaves it alone for MELEE_FALLBACK_SECONDS.
        self._melee_fallback_at = float("-inf")
        # Why the last pack she met was split rather than cast at, for the
        # farm-pack-split record ("" when the cone rules did not apply).
        self._pack_split_reason = ""
        # The dashboard's danger readout (internals.combat): her last graded
        # fight line (wall clock, line, outlook detail) and how she last
        # fought a pack as another build (attack_now).
        self._graded: tuple[float, float, str] | None = None
        self._pack_mode: tuple[float, str, int] | None = None
        # The last cone cast still to be judged (_settle_cone_effect):
        # (sent, wall clock; covered ids; sent, monotonic; their line keys
        # from her square; the cone's element), the casts in a row that did
        # no damage, and fighters immune to her cones -> until when.
        self._cone_effect: tuple[float, tuple[int, ...], float,
                                 tuple[tuple, ...], str, int,
                                 tuple[str, ...]] | None = None
        # The round trip of her last acknowledged cone.
        self._ack_latency = self.CAST_ACK_SECONDS
        # When each futile line was marked (it expires, _line_futile).
        self._futile_line_at: dict[tuple, float] = {}
        self._cone_futile_casts = 0
        self._cone_futile_ids: dict[int, float] = {}
        self.allow_launchers = (
            not bool(self.combat_spell)
            if allow_launchers is None else bool(allow_launchers))
        self.combat_skill_until_level = max(
            0, int(combat_skill_until_level))
        self.priority_spawns = priority_spawns or []
        self.neutral_targets = neutral_targets
        self.aggressive_detection_ranges = {
            str(identity).casefold(): max(0, int(radius))
            for identity, radius in (
                aggressive_detection_ranges or {}).items()
        }
        self.pull_avoidance = {
            (int(goal[0]), int(goal[1])): set(blocked)
            for goal, blocked in (pull_avoidance or {}).items()
        }
        # Spawn square -> the clear pull square its residents are fought from.
        self.pull_squares = {
            (int(spawn[0]), int(spawn[1])): (int(goal[0]), int(goal[1]))
            for spawn, goal in (pull_squares or {}).items()
        }
        # Pull squares taken in turn (turn_patrol_skip): each inside the
        # reach of one neighbour's spawn square, pulled before it (or None).
        self.turn_squares = {
            (int(goal[0]), int(goal[1])): (
                (int(near[0]), int(near[1])) if near else None)
            for goal, near in (turn_squares or {}).items()}
        # Patrol squares she stood on (or held beside) since something was
        # last up: with all of them, the map is swept (patrol_swept).
        self.patrol_seen: set[tuple[int, int]] = set()
        # Creatures she will not fight, as last seen (wary_squares): target
        # ID -> (map path, world x, world y, reach, when, object).
        self._wary_seen: dict[int, tuple[str, int, int, int, float, Any]] = {}
        # The patrol index then (restart_sweep), and the in-turn square whose
        # turn she found it to be (turn_patrol_skip).
        self._sweep_from = 0
        self._turn_open: tuple[int, int] | None = None
        # Every aggressive resident's spawn (x, y, the radius it acquires her
        # within) on the farm map: the retreat keeps out of unengaged ones
        # (retreat_hazards).
        self.resident_spawns = [
            (int(x), int(y), max(1, int(radius)))
            for x, y, radius in (resident_spawns or ())]
        # A fielded cone caster's storm pulls (COMBAT.md, "Storm pull
        # planner"): the farm map's residents' authored maximum health by
        # kind (the planner applies only with it), and its storm groups: a
        # pull square -> the spawns (x, y, kind, maximum health) it wakes.
        self.resident_hp = {
            str(kind).casefold(): int(hp)
            for kind, hp in (resident_hp or {}).items() if int(hp) > 0}
        # Their slowest arch speed by kind: a chase's length (storm_forget).
        self.resident_speed = {
            str(kind).casefold(): float(speed)
            for kind, speed in (resident_speed or {}).items()
            if float(speed) > 0}
        self.storm_groups = {
            (int(goal[0]), int(goal[1])): tuple(
                (int(x), int(y), str(kind), int(hp))
                for x, y, kind, hp in members)
            for goal, members in (storm_groups or {}).items()}
        # The pull in progress; who chases her (target id -> when last seen
        # chasing), who may (target id -> the square it stood on when seen
        # within its radius), since when each chaser has been
        # MAX_AGGRO_RANGE or more away and how far it was when last seen;
        # when nobody last chased her; an abort (reason, until); the last
        # storm step's direction; the storm group square the patrol heads
        # for, its plan's record, the last patrol record by square and when
        # she began waking its group; whether its last tick held to wake or
        # gather (storm_holding); and her cone casts sent.
        self._storm: StormPull | None = None
        self._storm_chasers: dict[int, float] = {}
        self._storm_seen: dict[int, tuple[tuple[int, int], int, bool]] = {}
        self._storm_far_since: dict[int, float] = {}
        self._storm_reach: dict[int, int] = {}
        self._storm_forget: dict[int, float] = {}
        # Each chaser's health left when last seen (out of view, it is
        # costed at that).
        self._storm_health: dict[int, int] = {}
        self._storm_quiet_at = 0.0
        self._storm_abort: tuple[str, float] | None = None
        self._storm_step_dir = 0
        self._storm_goal: tuple[int, int] | None = None
        self._storm_plan: tuple[tuple[int, int], str] | None = None
        self._storm_notes: dict[tuple[int, int], str] = {}
        self._storm_tag_since = 0.0
        self._storm_tag_goal: tuple[int, int] | None = None
        self._storm_held = False
        self._cone_cast_count = 0
        # Squares she stood on without hostile contact (path, x, y) ->
        # monotonic time: the cleared trail a retreat backs out along.
        self._cleared_trail: dict[tuple[str, int, int], float] = {}
        # This trip's safe squares (path, x, y) -> when last confirmed:
        # squares she held for SAFE_HOLD_SECONDS with no hostile within its
        # detection radius (note_safe_square). The square being held and
        # since when; the first farm-map square she stood on (the way in);
        # and the farm map's edge squares onto maps with no aggressive
        # spawn (safe_seam_squares, cached by map).
        self._safe_squares: dict[tuple[str, int, int], float] = {}
        self._safe_hold: tuple[tuple[str, int, int], float] | None = None
        self.way_in: tuple[str, int, int] | None = None
        self._safe_seam_cache: tuple[str, frozenset] | None = None
        # The last safe-square route a retreat took: (goal kind, goal,
        # steps), for its retreat-choice record.
        self._safe_route_note: tuple[str, tuple[int, int], int] | None = None
        self._priority_target_ids: dict[int, int] = {}
        # Set by the farm circuit while autoplay's switch to its recovery
        # phase waits for this fight: finish the engaged target and fight
        # what attacks her, but pull nothing new.
        self.hold_new_pulls = False
        # Set by its farm circuit while a heal restock waits to depart at
        # full HP and SP (FarmCircuitTask._heal_restock_waiting): no new
        # pull, combat off, as in an unprepared rest.
        self.rest_for_departure = False
        # Whether combat was turned off for the current departure rest
        # (sent once per rest, as for an unprepared rest).
        self._departure_resting = False
        # Peaceful creatures seen occupying a named spawn; attacked with force.
        self._spawn_blocker_ids: set[int] = set()
        self._visible_target_count = 0
        self._patrol_index = 0
        self._last_action = 0.0
        # Her corpse bookkeeping (_opened_corpses and the other corpse
        # attributes are views of it): this task's own until it first
        # meets the client, then the client's shared one (_bind_looter).
        self._looter = CorpseLooter()
        self._protected_items: set[int] = set()
        self._upgrade_attempts: set[int] = set()
        self._unidentified_unapply_attempts: set[int] = set()
        # Farm circuits replace their FarmTask child at every leg.  The
        # circuit shares these sets between children so a readable is used at
        # most once per live item tag instead of reopening the same book on
        # every rotation.
        self._lore_book_attempts: set[int] = set()
        # Obsolete food drops by casefolded name (drop_obsolete_food):
        # (drops sent, no drop before, given up and recorded, tag dropped).
        self._food_drops: dict[str, tuple[int, float, bool, int]] = {}
        self._spellbook_attempts: set[int] = set()
        self._engaged_target: tuple[int, str, int, int, float] | None = None
        self._last_threat_origin: tuple[str, int, int, float] | None = None
        self._suspected_corpse_tiles: dict[
            tuple[str, int, int], tuple[float, int]] = {}
        self._suspected_corpse_probe: tuple[
            tuple[str, int, int], tuple[str, int, int], float] | None = None
        self._finishing_target_id = 0
        self._finisher_casts = 0
        # target id, target HP% when fired, fire time.  Spell action-time
        # becoming ready does not prove that the server has delivered the
        # resulting target-HP update yet.  Holding melee and duplicate casts
        # through that short feedback window prevents both needless mana use
        # and an in-flight Slash swing stealing the intended wizardry kill.
        self._finisher_pending_feedback: tuple[int, int, float] | None = None
        self._normal_weapon_tag = 0
        self._last_finisher_at = 0.0
        self._last_spell_at = 0.0
        # The stats packet can lag several spell commands behind.  Maintain an
        # optimistic local SP balance so two casts cannot both spend the same
        # pre-cast mana and silently consume the emergency-healing reserve.
        self._spell_budget_sp: int | None = None
        self._spell_budget_observed_sp = 0
        self._last_offensive_commit_at = 0.0
        self._last_pull_at = 0.0
        self._pull_launcher_tag = 0
        # The pulled target and the world square she fights it from (target
        # id, path, x, y), and when the post-pull wait began (0 once it came
        # or the wait ended).
        self._pull_anchor: tuple[int, str, int, int] | None = None
        self._pull_wait_since = 0.0
        # Pulled targets that neither came nor stayed alone -> expiry. This
        # hides them from target choice only; they remain threats.
        self._pull_set_aside: dict[int, float] = {}
        self._retreat_attempt: tuple[str, int, int, int, int, float] | None = None
        self._retreat_blocked: set[tuple[str, int, int]] = set()
        self._retreat_blocked_at: dict[tuple[str, int, int], float] = {}
        self._last_retreat_step_at = 0.0
        self._cornered_breakout_target = 0
        # Consecutive retreat steps taken with an attacker still adjacent, the
        # attackers seen adjacent on the last of them, and when it was taken.
        self._pursued_retreats = 0
        self._pursuit_ids: set[int] = set()
        self._pursuit_last_at = 0.0
        # Whether the breakout latch is a pursued stand (bound by the health
        # floor) rather than a cornered breakout.
        self._stand_latch = False
        # Bow training (bow_training_shot): whether her spot is safe with
        # the bow, set by the farm circuit for its own spot only (None: no
        # training); the fight under way; when she last shot or readied the
        # bow; the apply sent for it (tag, when), and when the one that put
        # it away was; until when it is left alone after a refused apply,
        # and each target given up on.
        self.bow_spot_safe: Callable[[AtrinikClient], bool] | None = None
        self._bow_fight: BowFight | None = None
        # The target she last shot at, whose kill is no measure of the spot
        # whatever ends it (bow_training_now), until when at least, and when
        # she last fought it.
        self._bow_worn: tuple[int, float, float] = (0, 0.0, 0.0)
        # The arrows of her last bow target, until they are back.
        self._arrows_out: ArrowsOut | None = None
        self._bow_step_at = float("-inf")
        self._bow_apply: tuple[int, float] = (0, 0.0)
        self._bow_put_away_at = float("-inf")
        self._bow_refused_until = float("-inf")
        self._bow_given_up: dict[int, float] = {}
        self._emergency_recall_source = 0
        self._emergency_recall_apply_at = 0.0
        self._emergency_recall_cast_at = 0.0
        self._emergency_recall_origin = ""
        # What called the emergency recall under way (emergency_recall's
        # trigger: floor, damage, threat or margin), recorded with it.
        self._emergency_recall_trigger = ""
        # When a held recall was last recorded (monotonic).
        self._recall_held_noted_at = 0.0
        # The flee and heal lines before a spot's lessons raised them, set
        # by the farm circuit (None: no lessons apply). A recall that only
        # the raised lines called is a ``margin`` recall, which teaches
        # nothing (FarmCircuitTask._observe_farm_death).
        self.margin_base: tuple[float, float] | None = None
        # A recall fire sent but not yet answered (monotonic), and the
        # message position from which its answer is read.
        self._emergency_recall_sent_at = 0.0
        self._emergency_recall_feedback = 0
        # The recall under way is a trip home (start_recall_home), not an
        # emergency, since this monotonic time (0: none). It shares the
        # emergency recall's apply, fire, answer and in-flight bookkeeping.
        self._home_recall_at = 0.0
        self._home_recall_wall = 0.0
        # What a landed recall home is recorded as (start_recall_home).
        self._home_recall_action = RECALL_HOME
        # A recall wand fired (tag, wall-clock time), to catch "says poof";
        # a recall wand examined for its charges, and those examined once.
        self._recall_wand_fired: tuple[int, float] | None = None
        self._wand_examine: tuple[int, float] | None = None
        self._wand_examined: set[int] = set()
        # Until when healing that cannot keep up makes her disengage.
        self._outpaced_until = 0.0
        # The farm map's seam neighbours (path, by direction), and until
        # when a step behind cover holds her there (monotonic).
        self._seam_cache: tuple[str, dict, frozenset] | None = None
        # The terrain a walk's fight lends her (walk_terrain): map node,
        # tiled neighbours by direction, their caster kinds; None outside
        # one.
        self.walk_terrain_lent: tuple[Any, dict, frozenset] | None = None
        # The peaceful creatures in view that walk leaves alone (spared).
        self.walk_spared: frozenset[int] = frozenset()
        self._cover_hold_until = 0.0
        # The aimed hit her last cover step answered (wall clock), and
        # when she last stepped across a seam (monotonic).
        self._last_cover_hit = 0.0
        self._seam_step_at = 0.0
        # Until when heals losing the fight keep her disengaging, and when a
        # gain-only retreat last found a step that gains (monotonic).
        self._out_healed_until = 0.0
        self._out_healed_gain_at = 0.0
        # The finisher's last cast (line key, wall-clock time), casts that
        # did nothing per line, lines given up on, and since when the
        # current target has had no shot (see _observe_cast_effect and
        # caster_stalled). A line key is (target, map, world x, world y).
        self._finisher_fired_line: tuple[tuple, float] | None = None
        self._futile_counts: dict[tuple, int] = {}
        self._futile_lines: set[tuple] = set()
        self._caster_stall: tuple[int, float] | None = None
        # The target she fights with her weapon because her spell found no
        # shot at it within two tiles (caster_stalled, no_shot_melee).
        self._no_shot_melee_id = 0
        self._safe_position_history: list[tuple[str, int, int, float]] = []
        self._invisible_escape_direction = 0
        # The map an attacker out of view hits her on, since when, and when
        # it last did.
        self._unseen_contact = ("", float("-inf"), float("-inf"))
        # The opponent that strikes her from out of view (map, id), since
        # when, and when last.
        self._unseen_opponent = (None, 0.0, 0.0)
        self._invisible_finish_target = 0
        self._invisible_finish_started_at = 0.0
        self._invisible_finish_cooldown_until = 0.0
        self._lure_target_id = 0
        self._lure_target_world: tuple[int, int] | None = None
        self._lure_progress_at = 0.0
        self._last_lure_step_at = 0.0
        self._unreachable_targets: dict[int, float] = {}
        self._approach_attempt: tuple[
            str, int, int, int, int, float, int] | None = None
        self._approach_blocked: dict[tuple[str, int, int], float] = {}
        # target id -> (last hp %, observation time, weighted damage/hit,
        # sample count). This lets tiny monsters and bosses use very different
        # finisher windows without knowing their absolute maximum HP.
        self._target_damage: dict[int, tuple[int, float, float, int]] = {}
        self._melee_target_id = 0
        # Spell-only training is waiting for a full mana bar before a pull,
        # and when the rest was last confirmed (see training_rest_active).
        self._training_resting = False
        self._training_rest_at = 0.0
        # The analyzer's danger of the spot she farms (the health one kill
        # costs; 0 unknown), set by the farm circuit (pull_rest_due).
        self.spot_danger = 0.0
        # Her health when the current fight began, whether the last kill
        # cost PULL_REST_KILL_SHARE or more, since when she rests between
        # pulls (monotonic, 0 not resting) and when that rest was last
        # confirmed; a rest given up at its limit waits for the next kill.
        self._fight_start_hp: int | None = None
        self._costly_kill = False
        self._pull_rest_since = 0.0
        self._pull_rest_at = 0.0
        self._pull_rest_given_up = False
        # When the first rest since the last kill began (monotonic, 0
        # none yet): the limit counts from it.
        self._pull_rest_first = 0.0
        # A recharge under way: (wand tag, wand name, scroll tag, "mark" or
        # "read", when that step was sent, wall clock), and no new one
        # before this (wall clock).
        self._recharge: tuple[int, str, int, str, float] | None = None
        self._recharge_retry_at = 0.0
        # Resting for want of a usable heal or a ready recall
        # (unprepared_for_trips), recorded once per rest, and its cap: its
        # own standalone, its circuit's within one (FarmCircuitTask).
        self._unprepared_resting = False
        self._unprepared_hold = UnpreparedHold()
        self._melee_cycle_anchor = 0.0
        self._melee_anchor_message_at = 0.0
        self._finish_race_targets: set[int] = set()
        self._melee_dodged_cycle = -1
        self._melee_positioned_cycle = -1
        self._dodge_clockwise = True
        self._melee_facing = 0
        self._kite_step_attempt: tuple[
            str, int, int, int, int, float, int] | None = None
        self._kite_blocked: dict[tuple[str, int, int], float] = {}
        self._kite_gap_target_id = 0
        self._kite_gap_since = 0.0
        self._caster_anchor: tuple[
            int, str, int, int, float] | None = None
        self._caster_clockwise = True
        self._patrol_step_attempt: tuple[
            str, int, int, int, int, float] | None = None
        self._patrol_blocked: set[tuple[str, int, int]] = set()
        # When she last noted a patrol hold with no step (patrol-hold), and
        # last forgot learned blocks (patrol-blocks-reset).
        self._patrol_hold_noted_at = float("-inf")
        self._patrol_blocks_reset_at = float("-inf")
        # Since when her patrol has found no step (None: it steps, or she
        # fights), the patrol squares she routes to through the pull
        # plan's kept-out squares, and whether no way is left at all
        # (patrol_stall; FarmCircuitTask moves on).
        self._patrol_stall_since: float | None = None
        # When the patrol last ran, and her experience: a gap in the patrol
        # or a gain starts the clock over.
        self._patrol_ticked_at = float("-inf")
        self._patrol_stall_exp = 0
        # (map, x, y) of a spawn square -> her patrol steps onto it that
        # failed; at SPAWN_WALL_BUMPS it is a wall (patrol_step_direction).
        # And her experience at the last of them.
        self._spawn_bumps: dict[tuple[str, int, int], int] = {}
        self._spawn_bump_exp = 0
        self._patrol_relaxed: set[tuple[int, int]] = set()
        self.patrol_stalled = False
        # Given up behind the map's own walls (walled_off).
        self.patrol_walled = False
        # When a retreat last noted holding her square (retreat-hold).
        self._retreat_hold_noted_at = float("-inf")
        # Whether the last retreat held her square (retreat-hold), and until
        # when she farms on regardless of that far attacker (far_attackers).
        self._retreat_held = False
        self._farm_on_until = float("-inf")
        # How often each patrol square was passed over for want of a way
        # round the kept-out squares, and those she presses on to (press_on).
        self._patrol_passed_over: dict[tuple[int, int], int] = {}
        self._patrol_pressed: set[tuple[int, int]] = set()
        self.map_bounds: tuple[int, int] | None = None
        # Filled by NavigateThenTask from the authored world graph. Keeping
        # the node here lets combat distinguish ground the player can enter
        # from water/void which flying monsters may occupy.
        self.map_node = None
        # Also filled by NavigateThenTask: (client, threats, futile=...) ->
        # the ids of the threats far below her level
        # (NavigateThenTask.outclassed_in). Without it no creature is a
        # passer-by (passers_by).
        self.outclassed_ids: Callable[..., set[int]] | None = None
        # The passer-by she fights (in her way, or pestering her): her
        # fight while she is engaged with it (passers_by); and whether her
        # last patrol step went on into passers-by, no way going round them.
        self._passer_blocker_id = 0
        self._passer_pest = PasserPest()
        self._patrol_step_through = False

    def _looter_view(name: str):  # noqa: N805 - class-body helper
        def get(self):
            return getattr(self._looter, name)

        def put(self, value):
            setattr(self._looter, name, value)

        return property(get, put)

    _opened_corpses = _looter_view("opened")
    _unsafe_corpses = _looter_view("unsafe")
    _corpse_take_all = _looter_view("take_all")
    _corpse_take_all_done = _looter_view("take_all_done")
    _corpse_step_attempt = _looter_view("step_attempt")
    _ignored_corpse_tiles = _looter_view("ignored_tiles")
    _loot_move_attempts = _looter_view("move_attempts")
    del _looter_view

    def _bind_looter(self, client: AtrinikClient) -> CorpseLooter:
        """Use the client's shared CorpseLooter from now on, taking over
        what this task recorded before (a test's setup, say)."""
        shared = corpse_looter(client)
        if shared is not self._looter:
            shared.absorb(self._looter)
            self._looter = shared
        return shared

    def corpse_probe_pending(self, client: AtrinikClient) -> bool:
        """Whether loot_nearby still has a probable corpse to probe.

        A probe under way counts, and so does a suspected tile on her map
        within CORPSE_PROBE_RANGE with tries left. One on another map or
        farther away is never probed from where she is, so it holds nothing:
        live on 2026-12-09, three left behind by a storm-pull flight across
        a map seam kept the circuit counting her as still looting
        (_busy_finishing_fight_or_loot), which held off its no-XP check
        while she stood idle for 20 minutes.
        """
        if self._suspected_corpse_probe is not None:
            return True
        m = client.state.map
        return any(
            path == m.path and attempts < self.CORPSE_PROBE_ATTEMPTS and
            max(abs(x - m.world_x), abs(y - m.world_y)) <=
            self._corpse_probe_range((path, x, y))
            for (path, x, y), (_, attempts) in
            self._suspected_corpse_tiles.items())

    def _corpse_probe_range(self, key: tuple[str, int, int]) -> int:
        """How far she goes for a probable corpse: farther for her arrows."""
        out = self._arrows_out
        return (self.ARROW_CORPSE_RANGE if out is not None and out.died_at and
                out.key == key else self.CORPSE_PROBE_RANGE)

    def on_corpse_square(self, client: AtrinikClient) -> None:
        """CorpseLooter hook: a corpse under her ends a hidden-corpse
        probe of her square."""
        self._suspected_corpse_tiles.pop(
            (client.state.map.path, client.state.map.world_x,
             client.state.map.world_y), None)

    def within_farm_map(self, client: AtrinikClient, view_x: int,
                        view_y: int) -> bool:
        if self.map_bounds is None:
            return True
        m = client.state.map
        cx, cy = m.width // 2, m.height // 2
        world_x = m.world_x + view_x - cx
        world_y = m.world_y + view_y - cy
        return (0 <= world_x < self.map_bounds[0] and
                0 <= world_y < self.map_bounds[1])

    def seam_retreat_square(self, client: AtrinikClient, x: int, y: int):
        """(map node, x, y) of farm-map square (x, y) off the farm map when
        the map tiled there has a walkable, unoccupied square at it; None
        otherwise (low_health_retreat's last resort from a seam pocket)."""
        node = self._current_map_node(client)
        if node is None:
            return None
        found = seam_square(node, self.seam_neighbours(client), x, y)
        if found is None or found[0] is node:
            return None
        other, local_x, local_y = found
        if (not other.terrain or not other.walkable(local_x, local_y) or
                (local_x, local_y) in other.occupied):
            return None
        return found

    def corpse_tile_standable(self, path: str, x: int, y: int) -> bool:
        """Whether the character can stand on a corpse's tile to loot it.

        A crocodile or frog killed in swamp water leaves its corpse on a tile
        the player cannot enter; probing it only repeats failed steps. Off
        the farm map, a farm walk's map (walk_terrain) judges it.
        """
        return corpse_tile_standable(self._authored_node(path), path, x, y)

    def _transit_node(self, client: AtrinikClient):
        """The map she stands on, when a farm walk lent it (walk_terrain)
        and it is not the farm map; None otherwise."""
        terrain = self.walk_terrain(client)
        node = terrain[0] if terrain is not None else None
        if node is None or (self.map_node is not None and
                            node.path == self.map_node.path):
            return None
        return node

    def _authored_node(self, path: str):
        """The authored map ``path`` (a loot square's, a cast's): the farm
        map, else the map a farm walk lent (walk_terrain_lent) when it is
        that map; None when neither is."""
        if self.map_node is not None and self.map_node.path == path:
            return self.map_node
        lent = self.walk_terrain_lent
        node = lent[0] if lent is not None else None
        return node if node is not None and node.path == path else None

    def loot_step_square(self, client: AtrinikClient, view_x: int,
                         view_y: int, world_x: int, world_y: int) -> bool:
        """CorpseLooter hook: whether a loot step may go onto this square.

        On the farm map (or without a walk's map) as before: within the
        farm map's bounds and standable. On a farm walk's transit map, by
        that map's own node (loot_step_square_ok), as any walk loots: live
        on 20 December, every corpse of her kills on the Underground City
        maps on her way to the farm was left, judged by the farm map's
        bounds and terrain."""
        node = self._transit_node(client)
        path = client.state.map.path
        if node is not None:
            return loot_step_square_ok(node, path, world_x, world_y)
        return (self.within_farm_map(client, view_x, view_y) and
                self.corpse_tile_standable(path, world_x, world_y))

    def retreat_tile_walkable(self, path: str, x: int, y: int) -> bool:
        """Reject authored walls/fixtures before issuing a direct escape step."""
        node = self.map_node
        if node is None or node.path != path or not node.terrain:
            return True
        return node.walkable(x, y) and (x, y) not in node.occupied

    def ignore_unrequested_peaceful(self, client: AtrinikClient, obj,
                                    node=None) -> bool:
        """Avoid provoking authored non-aggressive creatures by proximity,
        and never fight another player."""
        if other_player(client, obj):
            return True
        semantic = map_object_semantic(client, obj)
        if self.target_pattern and self.target_pattern.search(semantic):
            return False
        committed_id = self._engaged_target[0] if self._engaged_target else 0
        if (obj.target_id == committed_id or
                (getattr(client.state, "combat", False) and
                 obj.target_id == getattr(client.state, "target_id", 0))):
            return False
        return self.authored_peaceful(client, obj, node)

    def authored_peaceful(self, client: AtrinikClient, obj, node=None) -> bool:
        """Whether map data marks this visible creature non-aggressive."""
        authored = node or self.map_node
        identities = (
            value.casefold().strip().replace("_", " ")
            for value in (obj.name, map_object_visual_name(client, obj))
            if value
        )
        return bool(authored and any(
            re.sub(r"\.\d+$", "", identity) in
            authored.peaceful_identities for identity in identities))

    def authored_caster(self, client: AtrinikClient, obj, node=None) -> bool:
        """Whether authored map/archetype data marks this monster as a caster.

        Without ``node``, the farm map's casters and those of the maps tiled
        to it count (area_caster_identities), and in a walk's fight those
        of the map she stands on and the maps tiled to it too
        (walk_terrain).
        """
        identities = (node.caster_identities if node is not None else
                      self.seam_neighbours(client, casters=True))
        if node is None:
            identities = identities | self._walk_casters(client)
        if not identities:
            return False
        semantic = map_object_semantic(client, obj).casefold()
        return any(_same_semantic_identity(identity, semantic)
                   for identity in identities)

    def walk_terrain(self, client: AtrinikClient):
        """The terrain a walk's fight lends this task (NavigateThenTask,
        _defend_while_navigating, for the length of that call): the map
        she stands on, the maps tiled to it by direction and their
        authored caster kinds, or None. Only a walk sets it, so the farm's
        own tick, a seam retreat's included, judges by the farm map as
        before."""
        terrain = self.walk_terrain_lent
        if terrain is None or terrain[0].path != client.state.map.path:
            return None
        return terrain

    def _walk_casters(self, client: AtrinikClient) -> frozenset[str]:
        """The authored caster kinds of the map a walk's fight is on and
        of the maps tiled to it (walk_terrain); empty otherwise."""
        terrain = self.walk_terrain(client)
        return terrain[2] if terrain is not None else frozenset()

    def seam_neighbours(self, client: AtrinikClient, *, casters=False):
        """The world-graph maps tiled to the farm map, by direction; with
        ``casters``, the caster kinds of the farm map and those maps."""
        node = self.map_node
        if node is None:
            return frozenset() if casters else {}
        if self._seam_cache is None or self._seam_cache[0] != node.path:
            neighbours = tiled_neighbours(
                getattr(client, "world_graph", None), node)
            self._seam_cache = (node.path, neighbours,
                                area_caster_identities(node, neighbours))
        return self._seam_cache[2] if casters else self._seam_cache[1]

    def caster_first(self, client: AtrinikClient):
        """The authored caster to fight before melee attackers, as
        (distance, x, y, obj), or None. Live, an adjacent orc sorcerer did
        69% of the damage that killed her while she swung at the orcs
        beside it.

        A caster beside her (across a seam too), or one within
        CASTER_FIRST_REACH on the farm map whose name is in a recent hit
        or miss. A missile's hit ("magic bullet hit you") names no caster
        and switches no target. The step toward a caster two squares off
        must not put more other attackers beside her than now.
        """
        m = client.state.map
        cx, cy = m.width // 2, m.height // 2
        attackers = recent_hostile_attackers(client)
        hostiles = [(x, y, obj) for x, y, obj in m.targets(friendly=False)
                    if not self.ignore_unrequested_peaceful(client, obj)]

        def beside(square, caster_id) -> int:
            return sum(max(abs(square[0] - x), abs(square[1] - y)) <= 1
                       for x, y, obj in hostiles
                       if obj.target_id != caster_id)

        candidates = []
        for x, y, obj in hostiles:
            distance = max(abs(x - cx), abs(y - cy))
            if (distance > self.CASTER_FIRST_REACH or
                    (distance > 1 and
                     not self.within_farm_map(client, x, y)) or
                    self.target_temporarily_unreachable(obj.target_id) or
                    target_set_aside(client.state, obj.target_id) or
                    not self.authored_caster(client, obj)):
                continue
            if distance > 1:
                semantic = map_object_semantic(client, obj).casefold()
                step = (cx + (x > cx) - (x < cx), cy + (y > cy) - (y < cy))
                if (not any(_same_semantic_identity(name, semantic)
                            for name in attackers) or
                        beside(step, obj.target_id) >
                        beside((cx, cy), obj.target_id)):
                    continue
            candidates.append((distance, x, y, obj))
        return min(candidates, key=lambda entry: (
            entry[0], int(getattr(entry[3], "target_hp", 0) or 100)),
            default=None)

    def caster_rank(self, client: AtrinikClient, obj) -> int:
        """0 for an authored caster, 1 otherwise: the first key wherever
        she picks one attacker to fight among several."""
        return 0 if self.authored_caster(client, obj) else 1

    def cover_allowed(self, client: AtrinikClient, ratio: float,
                      flee: float, *, top_up: bool = True) -> bool:
        """Whether a cover step may take this tick: above the flee
        threshold, with no heal in flight and none due (a usable heal at
        the heal threshold, its retry time reached; without ``top_up``, a
        fielded cone caster fighting back, at the flee threshold). A cover
        step never pre-empts a heal. A safety that tracks its sent heal
        (heal_in_flight) answers for one in flight; otherwise one sent
        within the heal cooldown counts."""
        safety = self.safety
        now = time.monotonic()
        in_flight = getattr(safety, "heal_in_flight", None)
        if in_flight is not None:
            busy = bool(in_flight())
            ready = now >= float(getattr(safety, "_heal_retry_at", 0.0))
        else:
            busy = now - safety._last_heal < safety.heal_cooldown
            ready = True
        heal_below = (safety.heal_below if top_up else
                      min(safety.heal_below, safety.flee_below))
        return bool(
            ratio > flee and not busy and
            not (ready and ratio <= heal_below and
                 safety._usable_heal(client) is not None))

    async def break_caster_sight(self, client: AtrinikClient) -> bool:
        """Step out of the lines of casters she is not going for.

        Only after an aimed spell hit newer than her last cover step
        (within COVER_HIT_SECONDS), and only when caster_first has no
        caster for her. Casters that are her engaged or selected target
        do not count: if she is going for one, she goes for it. She takes
        one step to a square fewer of the visible casters have a clear
        line to (wall_covers) than her own, never one with more attackers
        beside her than now. Among those, the fewest lines, then the
        square fewer melee attackers can reach (terrain.features: the
        corridor side of a doorway, or the doorway, rather than the room),
        then the one farthest from the nearest other hostile. She then
        holds every target for COVER_HOLD_SECONDS (no approach, no kite).
        The caller gates it (cover_allowed). Returns whether she stepped.
        """
        node = self._current_map_node(client)
        if node is None:
            return False
        latest = latest_aimed_spell_hit(client, self.COVER_HIT_SECONDS)
        if latest is None or latest <= self._last_cover_hit:
            return False
        now = time.monotonic()
        if (self.retreat_ack_pending(client, now) or
                self.caster_first(client) is not None):
            return False
        m = client.state.map
        cx, cy = m.width // 2, m.height // 2
        neighbours = self.seam_neighbours(client)
        here = (m.world_x, m.world_y)
        going_for = {self._engaged_target[0] if self._engaged_target else 0,
                     getattr(client.state, "target_id", 0) or 0} - {0}
        casters, others = [], []
        for x, y, obj in m.targets(friendly=False):
            if self.ignore_unrequested_peaceful(client, obj):
                continue
            world = (m.world_x + x - cx, m.world_y + y - cy)
            if (self.authored_caster(client, obj) and
                    obj.target_id not in going_for):
                casters.append(world)
            else:
                others.append(world)

        def lines(square: tuple[int, int]) -> int:
            return sum(not wall_covers(node, neighbours, caster, square)
                       for caster in casters)

        exposed = lines(here)
        if not exposed:
            return False
        hostiles = casters + others

        def beside(square: tuple[int, int]) -> int:
            return sum(max(abs(square[0] - hx), abs(square[1] - hy)) <= 1
                       for hx, hy in hostiles)

        now_beside = beside(here)
        choices = []
        for direction, (dx, dy) in c.DIRECTION_DELTAS.items():
            if not direction:
                continue
            square = (here[0] + dx, here[1] + dy)
            tile = m.tiles.get((cx + dx, cy + dy))
            if ((m.path, *square) in self._retreat_blocked or
                    not self.within_farm_map(client, cx + dx, cy + dy) or
                    not self.retreat_tile_walkable(m.path, *square) or
                    square in hostiles or
                    (tile is not None and any(
                        obj.target_id for obj in tile.objects.values())) or
                    beside(square) > now_beside):
                continue
            open_lines = lines(square)
            if open_lines >= exposed:
                continue
            feature = terrain.features(node, *square)
            separation = min((max(abs(square[0] - ox), abs(square[1] - oy))
                              for ox, oy in others), default=99)
            choices.append((-open_lines, -(feature.reach or 0), separation,
                            random.random(), direction, square,
                            feature.feature))
        if not choices:
            return False
        open_lines, _, _, _, direction, square, feature = max(choices)
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("caster-cover",
                     f"direction={direction} casters={len(casters)} "
                     f"lines={exposed}->{-open_lines} feature={feature}")
        await client.clear_actions()
        await client.move(direction, run=False)
        self._retreat_attempt = (m.path, here[0], here[1], square[0],
                                 square[1], now)
        self._cover_hold_until = now + self.COVER_HOLD_SECONDS
        self._last_cover_hit = latest
        self._last_action = now
        return True

    def observe_engaged_target(self, client: AtrinikClient,
                               threats: list[tuple], *,
                               preserve_transient: bool = False) -> None:
        """Remember a vanished combat target's last tile as probable loot."""
        if self._engaged_target is None:
            return
        target_id, path, world_x, world_y, last_seen = self._engaged_target
        visible = next((entry for entry in threats
                        if entry[3].target_id == target_id), None)
        now = time.monotonic()
        if visible is not None:
            _, view_x, view_y, _ = visible
            m = client.state.map
            cx, cy = m.width // 2, m.height // 2
            self._engaged_target = (
                target_id, m.path,
                m.world_x + view_x - cx,
                m.world_y + view_y - cy, now)
            return
        # Kill text and the creature-removal packet arrive before the server
        # necessarily clears the selected target. It must override both the
        # transient viewport and still-selected preservation windows.
        kill_confirmed = recent_player_kill(client)
        # A ranged pull or water lure can briefly move the target outside the
        # 17x17 viewport while it remains selected and alive. Preserve that
        # engagement instead of misclassifying it as a corpse and allowing a
        # circuit leg change which drags the monster into the next pack.
        # MAP2 updates can omit a pulled monster for several movement cycles
        # while the viewport recentres.  A healing spell also retargets the
        # player, so neither the protocol target nor recent combat text is a
        # reliable short-term owner of the engagement.  Keep the committed
        # object ID for the same bounded 60-second pursuit window used below;
        # kill text still retires it immediately.
        if (not kill_confirmed and preserve_transient and
                (now - last_seen <= 60.0 or
                 recent_hostile_contact(client, seconds=10.0))):
            return
        if (not kill_confirmed and
                getattr(client.state, "target_id", 0) == target_id and
                now - last_seen <= 60.0):
            return
        self._engaged_target = None
        if kill_confirmed:
            self.note_kill_cost(client)
            out = self._arrows_out
            if out is not None and out.target_id == target_id:
                out.key, out.died_at, out.done_at = (path, world_x, world_y), now, 0.0
            if self._bow_fight is not None and self._bow_fight.target_id == target_id:
                self.end_bow_fight(client, "killed" if last_kill_by_arrow(client)
                                   else "finished without the bow")
        else:
            # Vanished without a kill: the fight is not measured.
            self._fight_start_hp = None
        if (client.state.map.path != path or now - last_seen > 6.0):
            return
        if kill_confirmed:
            # A confirmed kill retires the synthetic off-screen threat too.
            # Keeping its origin made low-health characters flee from a dead
            # monster for the full 20-second invisible-contact grace period.
            self._last_threat_origin = None
            self._retreat_attempt = None
            self._last_retreat_step_at = 0.0
            recorder = getattr(client, "record_action", None)
            if recorder is not None:
                recorder("threat-origin-retired",
                         f"confirmed kill target={target_id}")
        distance = max(abs(world_x - client.state.map.world_x),
                       abs(world_y - client.state.map.world_y))
        if distance > 3 and not kill_confirmed:
            log.info(
                "distant target vanished without kill confirmation; "
                "skipping corpse detour at %s (%s, %s)",
                path, world_x, world_y)
            recorder = getattr(client, "record_action", None)
            if recorder is not None:
                recorder(
                    "corpse-probe-skip",
                    f"unconfirmed distant vanish at {path} "
                    f"({world_x}, {world_y})")
            return
        if not kill_confirmed and self.under_hostile_contact(client):
            # A vanish with no kill while something is on her is a fight
            # moving out of view (a seam, a heal's retarget), not a corpse.
            recorder = getattr(client, "record_action", None)
            if recorder is not None:
                recorder(
                    "corpse-probe-skip",
                    f"under hostile contact at {path} ({world_x}, {world_y})")
            return
        key = (path, world_x, world_y)
        if kill_confirmed:
            # A new corpse, whatever became of an older one on this square:
            # live on 2026-12-27 one with 62 of her arrows was passed by.
            self._ignored_corpse_tiles.discard(key)
            self._suspected_corpse_tiles.pop(key, None)
        if not self.corpse_tile_standable(path, world_x, world_y):
            self._ignored_corpse_tiles.add(key)
            recorder = getattr(client, "record_action", None)
            if recorder is not None:
                recorder("corpse-probe-skip",
                         f"unstandable tile at {path} ({world_x}, {world_y})")
            return
        if key not in self._ignored_corpse_tiles:
            self._suspected_corpse_tiles.setdefault(key, (now, 0))
            log.info("target vanished; probing probable corpse at %s (%s, %s)",
                     path, world_x, world_y)
            recorder = getattr(client, "record_action", None)
            if recorder is not None:
                recorder("corpse-probe-queued",
                         f"{path} ({world_x}, {world_y})")

    def note_kill_cost(self, client: AtrinikClient) -> None:
        """A kill ends the fight: what it cost her, from her health when
        it began (_fight_start_hp). A cost of PULL_REST_KILL_SHARE of her
        maximum or more makes her rest before the next pull
        (pull_rest_due); recorded as ``costly-kill``."""
        start, self._fight_start_hp = self._fight_start_hp, None
        self._pull_rest_given_up = False
        # The rests after this kill get a new limit.
        self._pull_rest_since = 0.0
        self._pull_rest_first = 0.0
        if start is None:
            return
        stats = client.state.stats
        maxhp = max(1, int(stats.get("maxhp", 1) or 1))
        cost = (start - int(stats.get("hp", 0) or 0)) / maxhp
        if cost < self.PULL_REST_KILL_SHARE:
            return
        self._costly_kill = True
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("costly-kill", f"cost={cost:.0%} of her health")

    def pull_rest_due(self, client: AtrinikClient) -> bool:
        """Whether she rests before the next pull: after a costly kill
        (note_kill_cost) or on a dangerous spot (spot_danger), until she
        is back to PULL_REST_HEALTH and, with a healing spell, has
        PULL_REST_MANA of her SP (at least healing_mana_reserve). Resting
        PULL_REST_LIMIT_SECONDS after the first rest since the last kill
        (_pull_rest_first; interruptions do not restart it) gives it up
        until the next kill, so a spot where she cannot regenerate never
        holds her, nor the circuit's dwell."""
        stats = client.state.stats
        maxhp = max(1, int(stats.get("maxhp", 1) or 1))
        dangerous = (self._costly_kill or
                     self.spot_danger / maxhp >= self.PULL_REST_KILL_SHARE)
        if not dangerous or self._pull_rest_given_up:
            return False
        reserve = self.healing_mana_reserve(client)
        maxsp = int(stats.get("maxsp", 0) or 0)
        mana = (min(maxsp, max(reserve, int(maxsp * self.PULL_REST_MANA)))
                if reserve > 0 else 0)
        if (int(stats.get("hp", 0) or 0) / maxhp >= self.PULL_REST_HEALTH and
                int(stats.get("sp", 0) or 0) >= mana):
            self._costly_kill = False
            # Rested: the next rest gets its full limit.
            self._pull_rest_first = 0.0
            return False
        if (self._pull_rest_first and
                time.monotonic() - self._pull_rest_first >=
                self.PULL_REST_LIMIT_SECONDS):
            self._costly_kill = False
            self._pull_rest_given_up = True
            return False
        return True

    def pull_rest_active(self) -> bool:
        """Whether a rest between pulls was confirmed just now."""
        return bool(self._pull_rest_since and
                    time.monotonic() - self._pull_rest_at <= 1.0)

    def isolated_target(self, entry: tuple, threats: list[tuple]) -> bool:
        """Whether a target stands at least PULL_ISOLATION_TILES from every
        other monster in view: pulling it brings one at a time."""
        return all(
            max(abs(other[1] - entry[1]), abs(other[2] - entry[2])) >=
            self.PULL_ISOLATION_TILES
            for other in threats
            if other[3].target_id != entry[3].target_id)

    async def recharge_recall_wand(self, client: AtrinikClient) -> None:
        """Recharge an empty recall wand (empty_recall_wand) with a carried
        scroll of recharge (usable_recharge_scroll) while nothing
        threatens, never on a square that blocks spells. The recharge
        spell works on the marked wand (spell_effect.c recharge; 1 in 6
        the wand explodes), and marking toggles
        (socket_command_item_mark): she marks the wand, and once the
        server says "Marked item", reads the scroll. A recharged wand's
        charges are forgotten, so check_recall_wand examines it again.
        An attempt with no answer about that wand counts against the
        scroll (recharge_failures) and waits RECHARGE_RETRY_SECONDS,
        doubled each time; after RECHARGE_SCROLL_ATTEMPTS the scroll is
        given up, and recall shopping may buy another."""
        now = time.time()
        pending = self._recharge
        if pending is not None:
            # The wand's name as it was marked: an exploded wand is gone
            # before its answer is read.
            wand_tag, wand_name, scroll_tag, stage, sent_at = pending
            answers = [
                str(entry[-1]).strip()
                for entry in getattr(client.state, "messages", ())
                if float(entry[0]) >= sent_at and
                self_improvement.from_server(entry)]

            def about_wand(pattern: str) -> bool:
                for text in answers:
                    match = re.match(pattern, text, re.I)
                    if match and match.group(1).casefold() in wand_name:
                        return True
                return False

            recorder = getattr(client, "record_action", None)
            failed = False
            if stage == "mark":
                if about_wand(r"Marked item (.+?)\.?$"):
                    await client.apply(scroll_tag)
                    self._recharge = (wand_tag, wand_name, scroll_tag,
                                      "read", now)
                    return
                if about_wand(r"Unmarked item (.+?)\.?$"):
                    # It was marked already: mark it again.
                    await client.mark_item(wand_tag)
                    self._recharge = (wand_tag, wand_name, scroll_tag,
                                      "mark", now)
                    return
                if now - sent_at <= self.RECHARGE_ANSWER_SECONDS:
                    return
                failed = True
            else:
                glowed = about_wand(r"The (.+?) glows with power\.?$")
                exploded = about_wand(r"The (.+?) vibrates violently, "
                                      r"then explodes!?$")
                if glowed:
                    wand_charges(client).pop(wand_tag, None)
                    note_empty_wands(client, wand_name, 0)
                    self._wand_examined.discard(wand_tag)
                elif not exploded:
                    if now - sent_at <= self.RECHARGE_ANSWER_SECONDS:
                        return
                    failed = True
                if recorder is not None and not failed:
                    recorder("recall-wand-recharge",
                             f"tag={wand_tag} " +
                             ("recharged" if glowed else "exploded"))
            self._recharge = None
            if failed:
                failures = recharge_failures(client)
                failures[scroll_tag] = failures.get(scroll_tag, 0) + 1
                self._recharge_retry_at = now + (
                    self.RECHARGE_RETRY_SECONDS *
                    2 ** (failures[scroll_tag] - 1))
                if recorder is not None:
                    recorder("recall-wand-recharge",
                             f"tag={wand_tag} no answer "
                             f"({failures[scroll_tag]}/"
                             f"{RECHARGE_SCROLL_ATTEMPTS})")
            return
        if (now < self._recharge_retry_at or not reads_scrolls(client) or
                spell_blocked_here(client)):
            return
        scroll = usable_recharge_scroll(client)
        wand = empty_recall_wand(client)
        if scroll is None or wand is None:
            return
        await client.mark_item(wand.tag)
        self._recharge = (wand.tag, wand.name.casefold(), scroll.tag,
                          "mark", now)

    def remember_engagement(self, client: AtrinikClient, x: int, y: int,
                            target_id: int) -> None:
        m = client.state.map
        cx, cy = m.width // 2, m.height // 2
        melee_gap = max(abs(x - cx), abs(y - cy))
        if (melee_gap <= 2 and
                self._melee_target_id != target_id):
            # Neutral farms normally enter melee_kite before melee_position,
            # so the latter is not a reliable place to begin the swing-cycle
            # clock. Anchor it as soon as the committed target closes to the
            # one-empty-tile kiting gap; the Wizardry handoff can then
            # pre-empt a second queued swing even when target-HP packets
            # remain stale.
            self._melee_target_id = target_id
            self._melee_cycle_anchor = time.monotonic()
            self._melee_anchor_message_at = time.time()
            self._melee_dodged_cycle = -1
            self._melee_positioned_cycle = -1
            log.info("melee cycle anchored: target=%s gap=%s",
                     target_id, melee_gap)
        self._engaged_target = (
            target_id, m.path,
            m.world_x + x - cx,
            m.world_y + y - cy,
            time.monotonic())
        if self._fight_start_hp is None:
            self._fight_start_hp = int(
                client.state.stats.get("hp", 0) or 0)
        self._last_threat_origin = (
            m.path, m.world_x + x - cx, m.world_y + y - cy,
            time.monotonic())

    @staticmethod
    def spell_fire_direction(spell: Item, x: int, y: int,
                             cx: int, cy: int) -> int | None:
        """Return an exact FIRE direction, or None until position is aligned."""
        flags = int(spell.extra.get("flags", 0) or 0)
        if not flags & c.SPELL_DESC_DIRECTION:
            # Targeted spells use the target selected immediately before FIRE;
            # the official client's `/cast` command sends direction zero.
            return 0
        dx, dy = x - cx, y - cy
        if dx and dy and abs(dx) != abs(dy):
            return None
        delta = (max(-1, min(1, dx)), max(-1, min(1, dy)))
        return next((direction for direction, value in c.DIRECTION_DELTAS.items()
                     if value == delta), None)

    @staticmethod
    def projectile_line_clear(client: AtrinikClient, target_x: int,
                              target_y: int, target_id: int, *,
                              origin_x: int | None = None,
                              origin_y: int | None = None) -> bool:
        """Require a neutral-farm projectile ray to contain one creature."""
        m = client.state.map
        cx = m.width // 2 if origin_x is None else origin_x
        cy = m.height // 2 if origin_y is None else origin_y
        dx = target_x - cx
        dy = target_y - cy
        if not dx and not dy:
            return False
        if dx and dy and abs(dx) != abs(dy):
            return False
        step_x = max(-1, min(1, dx))
        step_y = max(-1, min(1, dy))
        for other_x, other_y, other in m.targets(friendly=False):
            if other.target_id == target_id:
                continue
            rel_x, rel_y = other_x - cx, other_y - cy
            if ((step_x == 0 and rel_x != 0) or
                    (step_y == 0 and rel_y != 0)):
                continue
            if step_x and (rel_x == 0 or rel_x // step_x <= 0):
                continue
            if step_y and (rel_y == 0 or rel_y // step_y <= 0):
                continue
            steps_x = abs(rel_x) if step_x else abs(rel_y)
            steps_y = abs(rel_y) if step_y else steps_x
            if steps_x == steps_y:
                return False
        return True

    def _current_map_node(self, client: AtrinikClient):
        """The farm map's authored terrain, if she stands on that map."""
        node = self.map_node
        if node is None or node.path != client.state.map.path:
            return None
        return node

    def _ray_blocked_by_terrain(self, client: AtrinikClient,
                                origin: tuple[int, int],
                                cell: tuple[int, int]) -> bool:
        """Whether a wall or door stands at view cell (origin + offset): on
        the farm map, or in a walk's fight on the map she stands on and,
        across its seams, the maps tiled to it (walk_terrain)."""
        m = client.state.map
        world = (m.world_x + origin[0] + cell[0] - m.width // 2,
                 m.world_y + origin[1] + cell[1] - m.height // 2)
        terrain = self.walk_terrain(client)
        if terrain is not None:
            found = seam_square(terrain[0], terrain[1], *world)
            if found is None:
                return False
            other, x, y = found
            return (x, y) in other.blocked or (x, y) in other.doors
        node = self._current_map_node(client)
        if node is None:
            return False
        return world in node.blocked or world in node.doors

    def _ray_split(self, client: AtrinikClient, x: int, y: int,
                   origin: tuple[int, int]
                   ) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
        """The ray's cells before the target cell, and those after it."""
        return ray_split(x - origin[0], y - origin[1], self.BULLET_RANGE)

    def bullet_ray_clear(self, client: AtrinikClient, x: int, y: int,
                         target_id: int, *,
                         origin: tuple[int, int] | None = None) -> bool:
        """Whether an aimed spell from origin reaches view x, y unobstructed.

        Every cell the server's flight crosses before the target cell
        counts (ray_cells). An authored wall or door there stops it, and
        another creature there would take the hit (and the aggro) instead.
        On a neutral farm the path beyond the target counts too: damage the
        target does not absorb flies on (common_object_projectile_hit) and
        would wake a bystander behind it.
        """
        m = client.state.map
        origin = origin or (m.width // 2, m.height // 2)
        if (x, y) == origin:
            return False
        before, after = self._ray_split(client, x, y, origin)
        others = {(body_x - origin[0], body_y - origin[1])
                  for other_x, other_y, other in m.targets(friendly=False)
                  if other.target_id != target_id
                  for body_x, body_y in body_squares(other_x, other_y, other)}
        for cell in before:
            if (cell in others or
                    self._ray_blocked_by_terrain(client, origin, cell)):
                return False
        if self.neutral_targets:
            for cell in after:
                if self._ray_blocked_by_terrain(client, origin, cell):
                    break
                if cell in others:
                    return False
        return True

    def _line_key(self, client: AtrinikClient, target_id: int,
                  origin: tuple[int, int]) -> tuple[int, str, int, int]:
        m = client.state.map
        return (target_id, m.path,
                m.world_x + origin[0] - m.width // 2,
                m.world_y + origin[1] - m.height // 2)

    def aimed_fire_direction(self, client: AtrinikClient, spell: Item,
                             x: int, y: int, target_id: int, *,
                             origin: tuple[int, int] | None = None
                             ) -> int | None:
        """A FIRE direction that reaches the target at view x, y, or None.

        An aimed projectile (magic bullet) flies straight at the selected
        target from any angle, so it needs only a clear path; the direction
        sent is the one nearest it. So does a fielded caster's cone, which
        needs the target within its reach (finisher_cone_shot). Other
        directional spells still need one of the eight exact lines, clear
        of other creatures on a neutral farm. Targeted spells return 0. A
        square from which casts at this target did nothing (see
        FUTILE_CAST_LIMIT) has no shot either.
        """
        m = client.state.map
        origin = origin or (m.width // 2, m.height // 2)
        if self._line_futile(self._line_key(client, target_id, origin)):
            return None
        if self.fielded_cone(spell):
            # The server aims a cone at the selected target from any angle
            # (cast_cone): it needs the target within its reach, not a line.
            shot = self.finisher_cone_shot(client, x, y, target_id,
                                           origin=origin)
            return shot.direction if shot is not None else None
        if aimed_projectile_spell(spell):
            if not self.bullet_ray_clear(client, x, y, target_id,
                                         origin=origin):
                return None
            return self._attack_direction(origin[0], origin[1], x, y) or None
        direction = self.spell_fire_direction(spell, x, y, *origin)
        if (direction and self.neutral_targets and
                not self.projectile_line_clear(
                    client, x, y, target_id,
                    origin_x=origin[0], origin_y=origin[1])):
            return None
        return direction

    def combat_spell_item(self, client: AtrinikClient) -> Item | None:
        if not self.combat_spell:
            return None
        return next((
            item for item in client.state.inventory
            if item.item_type == c.TYPE_SPELL and
            self.combat_spell in item.name.casefold()), None)

    def healing_mana_reserve(self, client: AtrinikClient) -> int:
        """Keep enough SP for three casts of the cheapest known heal."""
        costs = [
            int(item.extra.get("cost", 0) or 0)
            for item in client.state.inventory
            if item.item_type == c.TYPE_SPELL and
            re.search(r"heal", item.name, re.I) and
            int(item.extra.get("cost", 0) or 0) > 0
        ]
        return min(costs, default=0) * 3

    async def bank_mana_crystal(self, client: AtrinikClient) -> bool:
        """Resting on a full bar, store mana in the crystal until it is
        full; the rest then refills the bar (see ManaCrystal)."""
        if (int(client.state.stats.get("food", 0) or 0) <= 0 and
                not food_obsolete(client)):
            # Mana regenerates only with food: keep the bar she has.
            return False
        return await ManaCrystal.bank(client)

    async def draw_mana_crystal(self, client: AtrinikClient) -> bool:
        """In a spell-only fight, draw from the crystal once the next cast
        would dip into the healing reserve."""
        if not self.spell_only_training(client):
            return False
        spell = self.combat_spell_item(client)
        if spell is None:
            return False
        crystal = ManaCrystal.carried(client)
        if crystal is not None:
            # Account the last apply even while casting needs no draw.
            ManaCrystal.settle(client, crystal)
        if self.offensive_spell_affordable(client, spell):
            return False
        return await ManaCrystal.draw(
            client, sp=self._sync_offensive_spell_budget(client))

    def offensive_spell_affordable(self, client: AtrinikClient,
                                   spell: Item) -> bool:
        """Spend mana only when the emergency healing reserve remains."""
        cost = int(spell.extra.get("cost", 0) or 0)
        sp = self._sync_offensive_spell_budget(client)
        return cost <= sp and sp - cost >= self.healing_mana_reserve(client)

    def _sync_offensive_spell_budget(self, client: AtrinikClient) -> int:
        """Reconcile locally committed spell costs with delayed SP packets."""
        now = time.monotonic()
        observed = int(client.state.stats.get("sp", 0) or 0)
        maximum = int(client.state.stats.get("maxsp", 0) or 0)
        quiet = now - self._last_offensive_commit_at
        if (self._spell_budget_sp is None or quiet >= 10.0 or
                (maximum > 0 and observed >= maximum and quiet >= 5.0)):
            self._spell_budget_sp = observed
        else:
            delta = observed - self._spell_budget_observed_sp
            if delta < 0:
                # A cost acknowledgement cannot make already reserved mana
                # available a second time.
                self._spell_budget_sp = min(
                    self._spell_budget_sp, observed)
            elif delta > 0:
                # Credit only regeneration actually visible from the server.
                self._spell_budget_sp = min(
                    observed, self._spell_budget_sp + delta)
        self._spell_budget_observed_sp = observed
        return min(observed, self._spell_budget_sp)

    def commit_offensive_spell(self, client: AtrinikClient,
                               spell: Item) -> None:
        """Reserve an issued spell's SP before its stats acknowledgement."""
        available = self._sync_offensive_spell_budget(client)
        cost = int(spell.extra.get("cost", 0) or 0)
        self._spell_budget_sp = max(0, available - cost)
        self._spell_budget_observed_sp = int(
            client.state.stats.get("sp", 0) or 0)
        self._last_offensive_commit_at = time.monotonic()
        # A cast is a shot: the no-shot clock (caster_stalled) starts over.
        self._caster_stall = None
        # Wall-clock like message stamps: the analyzer attributes hit text
        # shortly after one of these to the spell (FarmAnalyzer.observe_spells).
        casts = getattr(client, "offensive_casts", None)
        if casts is None:
            casts = client.offensive_casts = deque(maxlen=20)
        casts.append((time.time(), spell.name.casefold()))

    def training_skill_item(self, client: AtrinikClient) -> Item | None:
        if not self.combat_skill:
            return None
        return next((
            item for item in client.state.inventory
            if item.item_type == c.TYPE_SKILL and
            self.combat_skill in item.name.casefold()), None)

    def casts_firestorm(self, client: AtrinikClient) -> bool:
        """Whether this farm casts an area spell (Firestorm and the
        others of builds.AREA_SPELLS), which strikes several at once:
        configured and known. Merely knowing one is not enough."""
        return (
            self.combat_spell in AREA_SPELLS and
            any(item.item_type == c.TYPE_SPELL and
                item.name.casefold() == self.combat_spell
                for item in client.state.inventory))

    def single_target_wizardry(self, client: AtrinikClient) -> bool:
        """Whether Wizardry training must fight one creature at a time.

        Until this farm casts Firestorm (casts_firestorm), a second
        creature beside the target only adds damage taken, never Wizardry
        XP.
        """
        return bool(
            "wizardry" in self.combat_skill and
            self.training_active(client) and
            not self.casts_firestorm(client))

    # A fielded caster's caster-out-of-mana record repeats at most this
    # often: each regenerated cast would otherwise start a new one.
    DRY_RECORD_SECONDS = 60.0

    def spell_only_training(self, client: AtrinikClient) -> bool:
        """Whether every hit on a training target must be the trained spell.

        The server splits kill XP by each skill's share of the damage dealt
        (award_kill_exp), so a sword hit on a Wizardry training target feeds
        Slash, not Wizardry. The whole fight is cast; out of mana she keeps
        her distance until it regenerates.
        """
        if not ("wizardry" in self.combat_skill and
                self.training_active(client)):
            self._caster_dry = False
            return False
        if self.no_shot_melee(client):
            # No shot at the target beside her (caster_stalled): this fight
            # is her weapon's, by the ordinary melee rules.
            return False
        # A bar too small for one cast beyond the healing reserve can never
        # cast: then the weapon trains (the profile ranks it that way too).
        spell = self.combat_spell_item(client)
        maxsp = int(client.state.stats.get("maxsp", 0) or 0)
        cost = int(spell.extra.get("cost", 0) or 0) if spell else 0
        if spell is not None and self.fielded_caster and self._wields_weapon(client):
            # A fielded caster who cannot afford a cast above her healing
            # reserve, with no charged mana crystal to draw from, fights
            # with her weapon by the ordinary melee rules until she can
            # cast again (a caster-out-of-mana record at most every
            # DRY_RECORD_SECONDS, not one per regenerated cast).
            sp = int(client.state.stats.get("sp", 0) or 0)
            reserve = self.healing_mana_reserve(client)
            # Only a bar that can ever pay a cast is "dry"; one that never
            # can is the ordinary weapon path below, with no rests for SP.
            # Before her stats arrive (no maximum yet) she is not dry.
            castable = maxsp > 0 and cost <= maxsp - reserve
            dry = (castable and cost > sp - reserve and
                   not ManaCrystal.has_charge(client))
            engaged_id = self._engaged_target[0] if self._engaged_target else None
            if recent_hostile_contact(client):
                # A fight: the dry rest's stall clock counts quiet rest only
                # (the rest gate resets it for a visible engagement too).
                self._dry_rest_sp = None
            if (self._caster_dry and castable and sp < maxsp and
                    ((engaged_id is not None and engaged_id == self._dry_target) or
                     recent_hostile_contact(client))):
                # Dry stays latched for the rest of the fight: one
                # regenerated cast does not flip her back to the spell and
                # away from melee; the rest between pulls refills her bar.
                dry = True
            now = time.monotonic()
            if dry and not self._caster_dry and now - self._caster_dry_at >= self.DRY_RECORD_SECONDS:
                self._caster_dry_at = now
                recorder = getattr(client, "record_action", None)
                if recorder is not None:
                    recorder("caster-out-of-mana", f"{spell.name}: fighting with her weapon")
            if dry and not self._caster_dry:
                # The fight she ran dry in: a new pull is a new fight.
                self._dry_target = engaged_id
            self._caster_dry = dry
            if not dry:
                self._dry_rest_sp = None
            if dry:
                return False
        else:
            self._caster_dry = False
            self._dry_rest_sp = None
        return spell is not None and (
            maxsp <= 0 or cost <= maxsp - self.healing_mana_reserve(client))

    # A dry caster rests for SP out of a fight only while it rises: after
    # this long without a point gained (no regeneration: no food, a
    # depletion) she fights with her weapon as the ordinary farm does.
    DRY_REST_STALL_SECONDS = 60.0

    def _dry_rest_rising(self, client: AtrinikClient) -> bool:
        sp = int(client.state.stats.get("sp", 0) or 0)
        now = time.monotonic()
        if self._dry_rest_sp is None or sp > self._dry_rest_sp:
            self._dry_rest_sp, self._dry_rest_since = sp, now
        elif sp < self._dry_rest_sp:
            # Spent (a cast): the clock goes on, from the lower SP.
            self._dry_rest_sp = sp
        return now - self._dry_rest_since < self.DRY_REST_STALL_SECONDS

    @staticmethod
    def _wields_weapon(client: AtrinikClient) -> bool:
        state = client.state
        weapon = state.items.get(state.equipment.get(c.EQUIP_WEAPON, 0))
        return (weapon is not None and weapon.item_type == c.TYPE_WEAPON and
                bool(weapon.flags & c.ITEM_APPLIED))

    # Without a usable heal or a ready recall, she pulls only from this
    # share of her health up (owner decision, 2026-11-22: a recall is not
    # relied on, so not engaging while out of heals is what keeps her safe).
    UNPREPARED_PULL_HEALTH = UNPREPARED_HEALTH

    async def _unprepared_rest(self, client: AtrinikClient,
                               ratio: float) -> None:
        """Rest where she stands, combat off, until a heal is usable again
        (her SP regenerates), a recall is ready, or her health is back to
        UNPREPARED_PULL_HEALTH, for at most UNPREPARED_REST_LIMIT_SECONDS
        (UnpreparedHold). Recorded once per rest. Whatever comes at her
        meanwhile is still fought."""
        if self._unprepared_resting:
            return
        self._unprepared_resting = True
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("unprepared-rest",
                     f"hp={ratio:.0%}: no usable heal and no ready recall")
        await client.clear_actions()
        await client.set_combat(False)

    def unprepared_resting(self) -> bool:
        """Whether an unprepared rest is under way (for the stuck alert)."""
        return self._unprepared_resting and self._unprepared_hold.holding()

    def training_rest_active(self) -> bool:
        """Whether a mana rest was confirmed on the farm just now."""
        return (self._training_resting and
                time.monotonic() - self._training_rest_at <= 1.0)

    def training_active(self, client: AtrinikClient) -> bool:
        skill = self.training_skill_item(client)
        if skill is None:
            return False
        level = int(skill.extra.get("level", 0) or 0)
        return (not self.combat_skill_until_level or
                level < self.combat_skill_until_level)

    def observed_target_hp(self, client: AtrinikClient, obj) -> int:
        """Return selected HP and update this target's damage-per-hit model."""
        hp = int(obj.target_hp or 0)
        if (hp <= 0 and
                getattr(client.state, "target_id", 0) == obj.target_id):
            hp = int(client.state.stats.get("target_hp", 0) or 0)
        if hp <= 0:
            return 0
        now = time.monotonic()
        previous = self._target_damage.get(obj.target_id)
        estimate, samples = 0.0, 0
        if previous is not None:
            old_hp, old_at, estimate, samples = previous
            delta = old_hp - hp
            if 0 < delta <= 60 and self._finishing_target_id != obj.target_id:
                # Stats can coalesce more than one melee swing. Normalize the
                # percentage delta by elapsed weapon cycles before feeding the
                # time-weighted moving estimate.
                interval = max(
                    0.5, float(client.state.stats.get("weapon_speed", 2) or 2))
                hits = max(1, round(max(0.0, now - old_at) / interval))
                sample = delta / hits
                weight = min(0.70, max(0.25, (now - old_at) / interval * 0.35))
                estimate = (sample if samples == 0 else
                            estimate * (1.0 - weight) + sample * weight)
                samples += 1
            elif hp > old_hp:
                estimate, samples = 0.0, 0
        self._target_damage[obj.target_id] = (hp, now, estimate, samples)
        return hp

    def finisher_window(self, target_id: int) -> int:
        """Adaptive HP% handoff covering an in-flight and one queued hit."""
        observation = self._target_damage.get(target_id)
        wizard_training = "wizardry" in self.combat_skill.casefold()
        if observation is None:
            return 18
        if observation[3] == 0:
            # A neutral can leave and re-enter the viewport between its first
            # two packets, so the first HP value observed may already be after
            # a large melee hit. Treat an unknown sub-75% neutral as ready;
            # the untouched 100% packet still remains outside this window.
            return 75 if self.neutral_targets and wizard_training else 18
        damage_per_hit = observation[2]
        if self.neutral_targets and wizard_training:
            # Targeted combat can already have the next Slash swing queued
            # when its HP update reaches us. On low-HP catch-up monsters a
            # second ordinary hit can then land while combat-off and steal the
            # kill before the first spell is accepted. Hand off after the
            # first measured hit, retaining enough margin for two in-flight
            # hits plus the buffer step used by neutral spell finishers.
            return max(18, min(
                75, round(damage_per_hit * 2.4 + 4.0)))
        return max(6, min(40, round(damage_per_hit * 2.1 + 2.0)))

    def should_finish_before_healing(
            self, client: AtrinikClient, threats: list[tuple],
            nearby_count: int, ratio: float) -> bool:
        """Finish one nearly dead neutral instead of extending its fight."""
        if (not self.neutral_targets or nearby_count != 1 or
                self._engaged_target is None):
            return False
        target_id = self._engaged_target[0]
        engaged = next((entry for entry in threats
                        if entry[3].target_id == target_id), None)
        if engaged is None:
            return False
        # Preserve a meaningful two-hit player margin even on farms whose
        # ordinary flee threshold is intentionally very conservative.
        floor = max(0.55, self.safety.flee_below - 0.15)
        target_hp = self.observed_target_hp(client, engaged[3])
        finish = floor < ratio <= self.safety.heal_below and (
            0 < target_hp <= 25)
        if finish and target_id not in self._finish_race_targets:
            recorder = getattr(client, "record_action", None)
            if recorder is not None:
                recorder(
                    "combat-finish-window",
                    f"target={target_id} target-hp={target_hp}% "
                    f"player-hp={ratio * 100:.0f}% floor={floor * 100:.0f}%")
            self._finish_race_targets.add(target_id)
        return finish

    def should_training_finish(self, client: AtrinikClient, obj) -> bool:
        if not self.training_active(client):
            return False
        hp = self.observed_target_hp(client, obj)
        return 0 < hp <= self.finisher_window(obj.target_id)

    def primary_combat_spell(self, client: AtrinikClient) -> Item | None:
        """Use configured spell pressure until finisher logic takes control."""
        if self.fielded_caster:
            # Refresh the latch (off the farm map nothing else may have).
            self.spell_only_training(client)
        if self._caster_dry or self.no_shot_melee(client):
            # Latched dry, or no shot at the target beside her: this fight
            # is her weapon's.
            return None
        if self.neutral_targets:
            # Dense passive farms are safe only while exactly one creature has
            # been deliberately pulled. Directional pressure during the chase
            # can clip another neutral spawn; retain the isolated ranged pull
            # and close-range finisher, but let melee handle the middle.
            return None
        if (self.combat_skill_until_level and self.combat_skill and
                not self.training_active(client)):
            return None
        return self.combat_spell_item(client)

    def observed_training_melee_hit(self, client: AtrinikClient, obj) -> bool:
        """Whether this committed target has received its setup melee hit."""
        if (not self.neutral_targets or
                "wizardry" not in self.combat_skill.casefold() or
                self._melee_target_id != obj.target_id):
            return False
        semantic = map_object_semantic(client, obj).casefold()
        messages = getattr(client.state, "messages", ())
        for entry in reversed(messages):
            if len(entry) <= 3:
                continue
            if entry[0] < self._melee_anchor_message_at:
                break
            match = re.match(
                r"You hit (.+?) for .+? with ([^.]+)\.$", entry[3], re.I)
            damage_type = match.group(2).casefold() if match else ""
            if (match and any(school in damage_type for school in (
                    "impact", "slash", "cleave", "pierce")) and
                    _same_semantic_identity(
                        match.group(1).casefold(), semantic)):
                return True
        return False

    async def training_finisher(self, client: AtrinikClient, x: int, y: int,
                                obj) -> bool:
        """Attempt the killing blow with the explicitly requested skill."""
        if self.fielded_caster:
            # Refresh the latch (off the farm map nothing else may have).
            self.spell_only_training(client)
        if self._caster_dry or self.no_shot_melee(client):
            # A fielded caster latched dry fights this fight with her weapon:
            # no finisher cast, kite or neutral buffer turns combat off. So
            # does one whose spell had no shot at a target within two tiles
            # (caster_stalled).
            return False
        hp = int(client.state.stats.get("hp", 0) or 0)
        maxhp = max(1, int(client.state.stats.get("maxhp", 1) or 1))
        pending_for_target = bool(
            self._finisher_pending_feedback is not None and
            self._finisher_pending_feedback[0] == obj.target_id)
        # Do not start a training handoff while already hurt, but once a spell
        # is in flight retain ownership of the finisher down to the genuine
        # flee threshold.  Dropping it at 79% previously re-enabled Slash
        # after Sera had already spent the mana and stood still for the cast.
        # Spell-only training has no melee to fall back to: by the time it
        # runs, safety has had its chance to heal (a neutral farm's isolated
        # kite heals only at its flee threshold, as before), so it casts
        # down to the flee threshold.
        spells_only = self.spell_only_training(client)
        if (hp / maxhp <= self.safety.flee_below or
                (hp / maxhp < 0.80 and not pending_for_target and
                 not spells_only)):
            return False
        target_hp = self.observed_target_hp(client, obj)
        window = self.finisher_window(obj.target_id)
        weapon_interval = max(
            0.8, float(client.state.stats.get("weapon_speed", 2.0) or 2.0))
        timed_neutral_handoff = bool(
            self.neutral_targets and
            "wizardry" in self.combat_skill.casefold() and
            self._melee_target_id == obj.target_id and
            self._melee_cycle_anchor > 0.0 and
            time.monotonic() - self._melee_cycle_anchor >=
            weapon_interval * 1.05)
        melee_hit_handoff = self.observed_training_melee_hit(
            client, obj)
        if (not self.training_active(client) or
                (target_hp <= 0 and not spells_only) or
                (target_hp > window and not timed_neutral_handoff and
                 not melee_hit_handoff and not spells_only)):
            return False
        skill = self.training_skill_item(client)
        if skill is None:
            return False

        if "wizardry" in skill.name.casefold():
            spell = self.combat_spell_item(client)
            if spell is None:
                return False
            if not self.offensive_spell_affordable(client, spell):
                # Spell-only training waits out its mana too: a melee
                # finish would hand Slash its damage share of the kill.
                if spells_only or self.neutral_targets:
                    # Once a deliberately pulled passive has entered the
                    # Wizardry handoff, falling back to automatic melee at the
                    # healing reserve steals the kill and defeats catch-up
                    # training.  The target is safe to retain: stop attacking
                    # and preserve the gap until regeneration funds another
                    # cast (or the ordinary health gate forces a retreat).
                    await client.clear_actions()
                    await client.set_combat(False)
                    moved = await self.spell_kite(
                        client, x, y, obj, spell, spells_only)
                    self._last_action = time.monotonic()
                    # Spell-only training reports a kite that could not
                    # step, so travel defence can fight a cornering attacker.
                    return moved or not spells_only
                return False
            if spells_only and self.fielded_cone(spell):
                return await self.cone_finisher(
                    client, x, y, obj, spell, target_hp)
            now = time.monotonic()
            cooldown = max(
                0.8, float(client.state.stats.get("action_time", 0) or 0))
            if self._finishing_target_id != obj.target_id:
                self._finishing_target_id = obj.target_id
                self._finisher_casts = 0
                self._finisher_pending_feedback = None
                self._last_finisher_at = 0.0
            pending = self._finisher_pending_feedback
            if pending is not None and pending[0] == obj.target_id:
                _, fired_hp, fired_at = pending
                if target_hp < fired_hp:
                    # The last cast has been reflected in target state.  A
                    # further cast is now an informed decision rather than a
                    # duplicate based on the pre-cast HP packet.
                    self._finisher_pending_feedback = None
                    self._observe_cast_effect(client, effective=True)
                elif now - fired_at < max(
                        self.FINISHER_FEEDBACK_GRACE_SECONDS,
                        cooldown + 0.50):
                    # The action timer is otherwise dead time.  Keep the
                    # committed monster one or more tiles away while waiting
                    # for authoritative HP feedback, preserving an available
                    # firing line where terrain permits.
                    await self.spell_kite(
                        client, x, y, obj, spell, spells_only)
                    return True
                else:
                    # Missed spells and rounded HP percentages must not hold
                    # the fight forever.  Retry after one bounded server
                    # feedback interval.
                    self._finisher_pending_feedback = None
                    self._observe_cast_effect(client, effective=False)
            if (self._finishing_target_id == obj.target_id and
                    now - self._last_finisher_at < cooldown):
                if spells_only:
                    # Between casts she keeps her range (caster_kite).
                    await self.caster_kite(client, x, y, obj, spell)
                return True
            if (not spells_only and
                    self._finisher_casts >= self.WIZARD_FINISHER_CAST_LIMIT):
                return False
            m = client.state.map
            cx, cy = m.width // 2, m.height // 2
            distance = max(abs(x - cx), abs(y - cy))
            if (self.neutral_targets and self._finisher_casts == 0 and
                    distance <= 2):
                # A passive target is already committed and will follow.  Buy
                # a short firing buffer before the first cast so the spell's
                # action timer is spent at range rather than trading free
                # melee hits while Sera waits for target-HP feedback.
                await client.clear_actions()
                await client.set_combat(False)
                if await self.spell_kite(
                        client, x, y, obj, spell, spells_only):
                    self._last_action = time.monotonic()
                    return True
            direction = self.aimed_fire_direction(
                client, spell, x, y, obj.target_id)
            if direction is None:
                # No clear shot from here (a wall, another creature in the
                # path, a square whose casts did nothing, or off the eight
                # lines for a spell that is not aimed): sidestep to a square
                # that has one, never inside the caster range. Walking at it
                # led her into melee. Too long without a shot sets it aside.
                if await self.caster_stalled(client, obj, distance):
                    return True
                if await self.caster_kite(client, x, y, obj, spell):
                    await client.set_combat(False)
                    self._last_action = time.monotonic()
                    return True
                recorder = getattr(client, "record_action", None)
                if recorder is not None:
                    recorder("spell-line-blocked",
                             f"target={obj.target_id} hp={target_hp}%")
                return False
            self._last_finisher_at = now
            log.info(
                "wizard finisher: target=%s hp=%s%% window=%s%% timed=%s "
                "melee-hit=%s spell=%s sp=%s",
                obj.target_id, target_hp, window,
                int(timed_neutral_handoff), int(melee_hit_handoff), spell.name,
                client.state.stats.get("sp", 0))
            # Disable automatic melee so it cannot steal the finishing blow.
            await client.clear_actions()
            await client.set_combat(False)
            await client.fire(direction, spell.tag)
            self.commit_offensive_spell(client, spell)
            self._last_spell_at = now
            self._finisher_casts += 1
            self._finisher_pending_feedback = (
                obj.target_id, target_hp, time.monotonic())
            self._finisher_fired_line = (
                self._line_key(client, obj.target_id, (cx, cy)), time.time())
            self._caster_stall = None
            self._last_action = time.monotonic()
            return True

        matching_weapon = next((
            item for item in client.state.inventory
            if item.item_type in (c.TYPE_WEAPON, c.TYPE_BOW) and
            item.required_skill_tag == skill.tag), None)
        now = time.monotonic()
        cooldown = max(
            0.8, float(client.state.stats.get("action_time", 0) or 0))
        if (self._finishing_target_id == obj.target_id and
                now - self._last_finisher_at < cooldown):
            return True
        self._finishing_target_id = obj.target_id
        self._last_finisher_at = now
        equipped_tags = set(client.state.equipment.values())
        if matching_weapon is not None and matching_weapon.tag not in equipped_tags:
            if not self._normal_weapon_tag:
                self._normal_weapon_tag = (
                    client.state.equipment.get(c.EQUIP_WEAPON) or
                    client.state.equipment.get(c.EQUIP_WEAPON_RANGED) or 0)
            await client.apply(matching_weapon.tag)
            self._last_action = time.monotonic()
            return True
        if matching_weapon is not None:
            # Targeted combat auto-attacks as soon as the weapon timer is
            # ready; no movement command into an occupied enemy is required.
            await client.set_combat(True, force=True)
            self._last_action = time.monotonic()
            return True

        # Active combat skills such as unarmed attacks can be fired directly.
        m = client.state.map
        direction = self.spell_fire_direction(
            Item(0, extra={"flags": c.SPELL_DESC_DIRECTION}),
            x, y, m.width // 2, m.height // 2)
        if direction is not None:
            await client.set_combat(False)
            await client.clear_actions()
            await client.fire(direction, skill.tag)
            self._last_action = time.monotonic()
            return True
        return False

    async def cone_finisher(self, client: AtrinikClient, x: int, y: int,
                            obj, spell: Item, target_hp: int) -> bool:
        """training_finisher for a fielded cone caster: cast whenever the
        server takes a cast (cast_timer_ready) and the target is within the
        cone's reach (finisher_cone_shot), from any angle.

        Between casts she holds her range (caster_kite: CONE_MIN_RANGE to
        CONE_MAX_RANGE, stepping back from an adjacent target). The cone
        has burnt out before her timer runs (five ticks against nine), so
        the last cast's effect is judged then, from the target's health or
        any hit since (_observe_cast_effect), instead of holding the next
        cast for feedback. Without a shot she steps to a square with one,
        or sets the target aside after CASTER_STALL_SECONDS, as the aimed
        finisher does.
        """
        now = time.monotonic()
        if self._finishing_target_id != obj.target_id:
            self._finishing_target_id = obj.target_id
            self._finisher_casts = 0
            self._finisher_pending_feedback = None
            self._last_finisher_at = 0.0
        if not self.cast_timer_ready(client, now):
            await self.caster_kite(client, x, y, obj, spell)
            return True
        pending = self._finisher_pending_feedback
        if pending is not None:
            self._finisher_pending_feedback = None
            self._observe_cast_effect(
                client, effective=bool(pending[0] == obj.target_id and
                                       target_hp < pending[1]))
        m = client.state.map
        cx, cy = m.width // 2, m.height // 2
        distance = max(abs(x - cx), abs(y - cy))
        shot = self.finisher_cone_shot(client, x, y, obj.target_id)
        if shot is None:
            if await self.caster_stalled(client, obj, distance):
                return True
            if await self.caster_kite(client, x, y, obj, spell):
                await client.set_combat(False)
                self._last_action = time.monotonic()
                return True
            recorder = getattr(client, "record_action", None)
            if recorder is not None:
                recorder("spell-line-blocked",
                         f"target={obj.target_id} hp={target_hp}% "
                         f"distance={distance}")
            return False
        if not await self.send_cone_cast(client, spell, shot):
            return False
        log.info("cone finisher: target=%s hp=%s%% ring=%s aligned=%s sp=%s",
                 obj.target_id, target_hp, shot.ring, int(shot.aligned),
                 client.state.stats.get("sp", 0))
        self._finisher_casts = 1
        self._finisher_pending_feedback = (
            obj.target_id, target_hp, time.monotonic())
        self._finisher_fired_line = (
            self._line_key(client, obj.target_id, (cx, cy)), time.time())
        return True

    @staticmethod
    def _attack_direction(player_x: int, player_y: int,
                          target_x: int, target_y: int) -> int:
        delta = (max(-1, min(1, target_x - player_x)),
                 max(-1, min(1, target_y - player_y)))
        return next((direction for direction, step in c.DIRECTION_DELTAS.items()
                     if step == delta), 0)

    def _melee_square_open(self, client: AtrinikClient, x: int, y: int,
                           target_x: int, target_y: int) -> bool:
        m = client.state.map
        if not (0 <= x < m.width and 0 <= y < m.height):
            return False
        if max(abs(x - target_x), abs(y - target_y)) != 1:
            return False
        if not self.within_farm_map(client, x, y):
            return False
        tile = m.tiles.get((x, y))
        return tile is None or not tile.targets

    def _facing_exposure(self, client: AtrinikClient, facing: int,
                         player_x: int, player_y: int) -> int:
        """Score enemy side/back rolls caused by Sera facing away."""
        if not facing:
            return 0
        score = 0
        for enemy_x, enemy_y, _ in client.state.map.targets(friendly=False):
            if max(abs(enemy_x - player_x), abs(enemy_y - player_y)) > 1:
                continue
            enemy_attack = self._attack_direction(
                enemy_x, enemy_y, player_x, player_y)
            difference = min((facing - enemy_attack) % 8,
                             (enemy_attack - facing) % 8)
            if difference == 0:
                score += 100
            elif difference == 1:
                score += 30
        return score

    def _kite_step_pending(self, client: AtrinikClient, target_id: int,
                           now: float) -> bool:
        if self._kite_step_attempt is None:
            return False
        (path, source_x, source_y, destination_x, destination_y,
         sent_at, attempted_target) = self._kite_step_attempt
        m = client.state.map
        position = (m.path, m.world_x, m.world_y)
        if attempted_target != target_id or m.path != path:
            self._kite_step_attempt = None
            return False
        if position == (path, destination_x, destination_y):
            self._kite_blocked.pop(
                (path, destination_x, destination_y), None)
            self._kite_step_attempt = None
            return False
        if (position != (path, source_x, source_y) or
                now - sent_at >= movement_ack_timeout(client)):
            self._kite_blocked[(path, destination_x, destination_y)] = now
            self._kite_step_attempt = None
            return False
        return True

    # Another hostile this close (in tiles) stops melee kiting.
    KITE_CROWD_RADIUS = 3

    async def melee_kite(self, client: AtrinikClient, x: int, y: int,
                         obj, *, map_node: MapNode | None = None,
                         preserve_spell_line: Item | None = None) -> bool:
        """Move as soon as a pursuer closes to one empty intervening tile."""
        m = client.state.map
        current_node = map_node
        if current_node is not None and current_node.path != m.path:
            # Another map's terrain (the farm's, seen from a transit map)
            # says nothing about these coordinates.
            current_node = None
        if current_node is None and self.map_node is not None:
            if self.map_node.path == m.path:
                current_node = self.map_node
        cx, cy = m.width // 2, m.height // 2
        distance = max(abs(x - cx), abs(y - cy))
        target_hp = int(getattr(obj, "target_hp", 0) or
                        client.state.stats.get("target_hp", 0) or 0)
        # Kiting buys free ticks against one pursuer; among others it walks
        # into fresh aggro, so with another hostile close by stand and swing.
        # A spell finisher's kite keeps its firing line and is not a melee
        # cycle, so crowding does not stop it.
        crowded = preserve_spell_line is None and any(
            other.target_id != obj.target_id and
            max(abs(ox - cx), abs(oy - cy)) <= self.KITE_CROWD_RADIUS
            for ox, oy, other in m.targets(friendly=False))
        if (distance not in (1, 2, 3, 4) or target_hp <= 0 or target_hp > 100 or
                self._engaged_target is None or
                self._engaged_target[0] != obj.target_id):
            self._kite_gap_target_id = 0
            self._kite_gap_since = 0.0
            return False
        now = time.monotonic()
        # A step already sent resolves first, so no second move races it.
        if self._kite_step_pending(client, obj.target_id, now):
            return True
        if crowded:
            self._kite_gap_target_id = 0
            self._kite_gap_since = 0.0
            return False
        action_time = effective_action_time(client, now)
        maintain_gap_step = False
        if distance in (2, 3, 4):
            if self._kite_gap_target_id != obj.target_id:
                self._kite_gap_target_id = obj.target_id
                self._kite_gap_since = now
            maintain_gap_step = (
                distance in (2, 3) and
                (preserve_spell_line is not None or
                 action_time > self.MELEE_SWING_HOLD_SECONDS))
            if maintain_gap_step:
                # Maintain two empty tiles rather than trusting a distance-two
                # viewport snapshot. Fast pursuers can advance twice between
                # 500 ms control ticks; this extra protocol-latency buffer
                # keeps their coalesced update from becoming adjacency before
                # Sera's next escape packet reaches the server.
                self._kite_gap_since = now
            # Let the committed monster close the empty tile. If it cannot,
            # fall back to the normal collision-aware approach rather than
            # deadlocking against an immobile or obstructed target. A
            # A move can briefly show three empty tiles, so distance four is
            # held rather than immediately approaching back into danger.
            if not maintain_gap_step and self.pull_waiting(obj.target_id):
                # A pulled target gets the longer post-pull wait at its
                # anchor, which approaches only a target still alone.
                return False
            if (not maintain_gap_step and
                    now - self._kite_gap_since <= self.MELEE_GAP_TIMEOUT):
                return True
            if not maintain_gap_step:
                self._kite_gap_target_id = 0
                self._kite_gap_since = 0.0
                return False
        else:
            self._kite_gap_target_id = 0
            self._kite_gap_since = 0.0
        if (distance == 1 and
                action_time <= self.MELEE_SWING_HOLD_SECONDS and
                preserve_spell_line is None):
            # Remain adjacent just long enough for automatic melee to fire.
            return True
        if distance == 4:
            self._kite_gap_target_id = 0
            self._kite_gap_since = 0.0
            return False
        self._kite_blocked = {
            key: blocked_at for key, blocked_at in self._kite_blocked.items()
            if now - blocked_at <= 20.0
        }
        other_targets = [
            (tx, ty) for tx, ty, other in m.targets(friendly=False)
            if other.target_id != obj.target_id]
        # Kite a pulled target back toward its clear anchor; local separation
        # alone drifted her toward the next pack.
        anchor = self.target_anchor(client, obj.target_id)
        candidates = []
        for direction, (dx, dy) in c.DIRECTION_DELTAS.items():
            if not direction:
                continue
            nx, ny = cx + dx, cy + dy
            desired_distance = distance + 1 if maintain_gap_step else 2
            if max(abs(x - nx), abs(y - ny)) != desired_distance:
                continue
            if not (0 <= nx < m.width and 0 <= ny < m.height):
                continue
            world_x, world_y = m.world_x + dx, m.world_y + dy
            if current_node is not None:
                if not (0 <= world_x < current_node.width and
                        0 <= world_y < current_node.height):
                    continue
            elif not self.within_farm_map(client, nx, ny):
                continue
            if (m.path, world_x, world_y) in self._kite_blocked:
                continue
            if (current_node is not None and
                    not current_node.walkable(world_x, world_y)):
                continue
            tile = m.tiles.get((nx, ny))
            if tile is not None and tile.targets:
                continue
            separation = min((max(abs(tx - nx), abs(ty - ny))
                              for tx, ty in other_targets), default=99)
            mobility = retreat_mobility(
                current_node, (world_x, world_y), depth=2)[1]
            aligned = int(
                preserve_spell_line is not None and
                self.spell_fire_direction(
                    preserve_spell_line, x, y, nx, ny) is not None)
            anchor_distance = 0 if anchor is None else max(
                abs(anchor[0] - world_x), abs(anchor[1] - world_y))
            # The anchor only breaks ties between steps that keep clear of
            # the default four-tile detection radius of every other hostile.
            candidates.append((aligned, min(separation, 4), -anchor_distance,
                               separation, mobility, random.random(),
                               direction, world_x, world_y))
        if not candidates:
            return False
        *_, direction, world_x, world_y = max(candidates)
        await client.clear_actions()
        await client.move(direction, run=False)
        self._kite_step_attempt = (
            m.path, m.world_x, m.world_y, world_x, world_y, now,
            obj.target_id)
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder(
                "melee-kite-gap" if maintain_gap_step else "melee-kite",
                f"target={obj.target_id} action-time={action_time:.2f} "
                f"step={world_x},{world_y}")
        return True

    def _observe_cast_effect(self, client: AtrinikClient, *,
                             effective: bool) -> None:
        """Learn whether the finisher's last cast did anything.

        A cast with no target-HP drop and no "You hit" line before its
        feedback timed out did nothing: a wall the terrain data misses, or
        a creature the bullet cannot hurt. FUTILE_CAST_LIMIT such casts
        from one square at one target mark that line futile, so
        aimed_fire_direction refuses it and she sidesteps instead of
        spending her mana into it.
        """
        fired = self._finisher_fired_line
        self._finisher_fired_line = None
        if fired is None:
            return
        line, fired_at = fired
        effective = effective or any(
            len(entry) > 3 and float(entry[0]) >= fired_at and
            str(entry[3]).startswith("You hit ")
            for entry in getattr(client.state, "messages", ()))
        if effective:
            self._futile_counts.pop(line, None)
            return
        count = self._futile_counts.get(line, 0) + 1
        self._futile_counts[line] = count
        if count >= self.FUTILE_CAST_LIMIT:
            self._mark_futile_line(line)
            recorder = getattr(client, "record_action", None)
            if recorder is not None:
                recorder("spell-line-futile",
                         f"target={line[0]} from={line[2]},{line[3]} "
                         f"casts={count}")

    async def caster_stalled(self, client: AtrinikClient, obj,
                             distance: int) -> bool:
        """After CASTER_STALL_SECONDS without a shot, give the target up to
        something else; True when it did.

        Beyond two tiles it is set aside with the pull set-aside: hidden
        from target choice but still a threat, and released as soon as it
        comes within two tiles, where it can reach her (pulled_aside).

        Within two tiles a set-aside would be released at once, so before
        she stood there for good: live on 2026-12-10, 65 minutes two tiles
        from a quest's stone giant with her cone blocked, combat off, no
        step to a square with a shot and no damage dealt, until the quest
        trip's time limit. Now a fielded caster wielding a weapon fights it
        with the weapon by the ordinary melee rules (no_shot_melee) for the
        rest of that engagement, as she does out of mana. Spell-only
        training that is not a fielded build, or one without a weapon,
        holds as before; so does a target she can neither shoot nor reach
        (the farm's and trip's own time limits end that).
        """
        now = time.monotonic()
        if self._caster_stall is None or self._caster_stall[0] != obj.target_id:
            self._caster_stall = (obj.target_id, now)
            return False
        if now - self._caster_stall[1] < self.CASTER_STALL_SECONDS:
            return False
        if distance <= 2:
            if not (self.fielded_caster and self._wields_weapon(client)):
                return False
            self._caster_stall = None
            self._no_shot_melee_id = obj.target_id
            self._last_action = now
            recorder = getattr(client, "record_action", None)
            if recorder is not None:
                recorder("caster-no-shot-melee",
                         f"target={obj.target_id} distance={distance}")
            return True
        self._caster_stall = None
        await client.clear_actions()
        await client.set_combat(False)
        clear_target = getattr(client, "clear_target", None)
        if clear_target is not None:
            await clear_target()
        self._pull_set_aside[obj.target_id] = now + self.PULL_SET_ASIDE_SECONDS
        self.release_engagement(obj.target_id)
        self._last_action = now
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("caster-stall-set-aside",
                     f"target={obj.target_id} distance={distance}")
        return True

    def no_shot_melee(self, client: AtrinikClient) -> bool:
        """Whether she fights her engaged target with her weapon because
        her spell had no shot at it within two tiles (caster_stalled).

        It holds for that engagement only, and only while she wields a
        weapon. Once she is engaged with anything else, or with nothing
        (released, abandoned or killed), it is over: the same creature
        met again is cast at again. A creature only briefly out of view
        stays engaged (observe_engaged_target), so that does not end it.
        """
        engaged = self._engaged_target[0] if self._engaged_target else 0
        if self._no_shot_melee_id and engaged != self._no_shot_melee_id:
            self._no_shot_melee_id = 0
        return bool(self._no_shot_melee_id) and self._wields_weapon(client)

    async def spell_kite(self, client: AtrinikClient, x: int, y: int,
                         obj, spell: Item, spells_only: bool) -> bool:
        """Keep a spell target at range: caster range while training."""
        if spells_only:
            return await self.caster_kite(client, x, y, obj, spell)
        return await self.melee_kite(
            client, x, y, obj, map_node=self.map_node,
            preserve_spell_line=spell)

    async def caster_kite(self, client: AtrinikClient, x: int, y: int,
                          obj, spell: Item) -> bool:
        """Hold a spell target CASTER_MIN_RANGE to CASTER_MAX_RANGE tiles away
        (a fielded cone caster: CONE_MIN_RANGE to CONE_MAX_RANGE).

        Closer than the minimum, she steps back, preferring squares with a
        clear shot. At range with no clear shot (a wall or another creature
        in the path), she steps to a square that has one, preferring one no
        closer to the target, never inside the minimum or beyond the
        maximum; a cone caster whose target is beyond her maximum may close
        in on it, one step at a time. Separation from other hostiles wins
        over both, then the pull anchor. True while a step is sent or still
        in flight; False when she should hold where she is.
        """
        m = client.state.map
        cx, cy = m.width // 2, m.height // 2
        distance = max(abs(x - cx), abs(y - cy))
        now = time.monotonic()
        if self._kite_step_pending(client, obj.target_id, now):
            return True
        low, high = self.caster_range(spell)
        closing = self.fielded_cone(spell) and distance > high
        backing_off = distance < low
        if not backing_off and self.aimed_fire_direction(
                client, spell, x, y, obj.target_id) is not None:
            return False
        node = self._current_map_node(client)
        self._kite_blocked = {
            key: blocked_at for key, blocked_at in self._kite_blocked.items()
            if now - blocked_at <= 20.0
        }
        others = [(tx, ty) for tx, ty, other in m.targets(friendly=False)
                  if other.target_id != obj.target_id]
        anchor = self.target_anchor(client, obj.target_id)
        candidates = []
        for direction, (dx, dy) in c.DIRECTION_DELTAS.items():
            nx, ny = cx + dx, cy + dy
            step_distance = max(abs(x - nx), abs(y - ny))
            if (step_distance <= distance if backing_off else
                    not low <= step_distance <= high and
                    not (closing and low <= step_distance < distance)):
                continue
            world_x, world_y = m.world_x + dx, m.world_y + dy
            if (not self.within_farm_map(client, nx, ny) or
                    (m.path, world_x, world_y) in self._kite_blocked or
                    (node is not None and not node.walkable(world_x, world_y))):
                continue
            tile = m.tiles.get((nx, ny))
            if tile is not None and tile.targets:
                continue
            clear = self.aimed_fire_direction(
                client, spell, x, y, obj.target_id,
                origin=(nx, ny)) is not None
            if (not backing_off and not clear and
                    not (closing and step_distance > high)):
                continue
            separation = min((max(abs(tx - nx), abs(ty - ny))
                              for tx, ty in others), default=99)
            anchor_distance = 0 if anchor is None else max(
                abs(anchor[0] - world_x), abs(anchor[1] - world_y))
            mobility = retreat_mobility(node, (world_x, world_y), depth=2)[1]
            candidates.append((
                min(separation, 4), clear,
                min(step_distance, low),
                step_distance >= distance, -anchor_distance,
                mobility, random.random(), direction, world_x, world_y,
                step_distance))
        if not candidates:
            return False
        (_, clear, _, _, _, _, _, direction, world_x, world_y,
         step_distance) = max(candidates)
        await client.clear_actions()
        await client.move(direction, run=False)
        self._kite_step_attempt = (
            m.path, m.world_x, m.world_y, world_x, world_y, now,
            obj.target_id)
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("caster-kite",
                     f"target={obj.target_id} distance={distance}->"
                     f"{step_distance} clear={int(clear)} "
                     f"step={world_x},{world_y}")
        return True

    def _mark_futile_line(self, line: tuple) -> None:
        """A line (target, her square) whose casts did nothing, for
        FUTILE_LINE_SECONDS."""
        self._futile_lines.add(line)
        self._futile_line_at[line] = time.monotonic()

    def _line_futile(self, line: tuple) -> bool:
        """Whether casts along this line did nothing lately (a futile line
        expires after FUTILE_LINE_SECONDS: a door opens, a creature
        moves)."""
        if line not in self._futile_lines:
            return False
        now = time.monotonic()
        # One marked without a time counts from when it is first read.
        if now - self._futile_line_at.setdefault(line, now) < self.FUTILE_LINE_SECONDS:
            return True
        self._futile_lines.discard(line)
        self._futile_line_at.pop(line, None)
        return False

    def _note_side_cast(self, target_id: int) -> None:
        """Start the finisher's cooldown after a pursuit or pack cast.

        Otherwise the finisher, seeing no cast of its own, would fire again
        the next tick, before the action timer allowed it.
        """
        now = time.monotonic()
        self._last_spell_at = self._last_action = now
        self._finishing_target_id = target_id
        self._finisher_casts = 0
        self._finisher_pending_feedback = None
        self._last_finisher_at = now

    def spell_ready(self, client: AtrinikClient, spell: Item | None) -> bool:
        """Whether an offensive cast is affordable and its timer has run.

        A fielded cone caster reads the server's own action timer
        (cast_timer_ready); other casts count from their last cast.
        """
        if spell is None or not self.offensive_spell_affordable(client, spell):
            return False
        if self.fielded_cone(spell):
            return self.cast_timer_ready(client)
        return time.monotonic() - self._last_spell_at >= max(
            0.8, float(client.state.stats.get("action_time", 0) or 0))

    def pack_line(self, client: AtrinikClient, x: int, y: int, obj,
                  pack_ids: set[int]) -> int:
        """Pack members an aimed bullet at view x, y would pass through.

        Zero when the path to it is not clear. Counting starts with the
        target, the first creature hit, and runs on along the same heading
        to the bullet's range or a wall.
        """
        m = client.state.map
        origin = (m.width // 2, m.height // 2)
        if (self._line_futile(self._line_key(client, obj.target_id, origin)) or
                not self.bullet_ray_clear(client, x, y, obj.target_id)):
            return 0
        positions = {
            (other_x - origin[0], other_y - origin[1]): other.target_id
            for other_x, other_y, other in m.targets(friendly=False)}
        hit = {obj.target_id}
        for cell in self._ray_split(client, x, y, origin)[1]:
            if self._ray_blocked_by_terrain(client, origin, cell):
                break
            if positions.get(cell, 0) in pack_ids:
                hit.add(positions[cell])
        return len(hit)

    async def pack_cast(self, client: AtrinikClient, pack: list,
                        fight_ids: set[int] | None = None, *,
                        min_covered: int = 1) -> bool:
        """Cast at a pack of two or more instead of running from it.

        Damage the target does not absorb (a kill, a block, protection)
        flies on to the next creature in its path
        (common_object_projectile_hit), so she prefers a shot through two
        or more, aimed at the most wounded front creature.
        Without such a line she shoots the most wounded only while none is
        within two tiles. Otherwise, or between casts, the caller retreats,
        which keeps her distance. The caller has already checked her health
        against the pack flee threshold. A fielded cone caster casts by the
        cone rules instead (cone_pack_cast); ``fight_ids`` are the hostiles
        already in the fight, the pack's ids by default, and its shot covers
        at least ``min_covered`` of them (a walk's: two).
        """
        self._pack_split_reason = ""
        if not self.spell_only_training(client):
            return False
        spell = self.combat_spell_item(client)
        if self.fielded_cone(spell):
            return await self.cone_pack_cast(
                client, pack, spell,
                fight_ids if fight_ids is not None else
                {entry[3].target_id for entry in pack},
                min_covered=min_covered)
        if not aimed_projectile_spell(spell) or not self.spell_ready(
                client, spell):
            return False
        pack_ids = {entry[3].target_id for entry in pack}
        shots = []
        for distance, x, y, obj in pack:
            through = self.pack_line(client, x, y, obj, pack_ids)
            if through:
                shots.append((through >= 2, -int(obj.target_hp or 100),
                              through, -distance, x, y, obj))
        if not shots:
            return False
        double, _, through, _, x, y, obj = max(shots)
        if not double and min(entry[0] for entry in pack) <= 2:
            return False
        if not await select_target(client, x, y, obj.target_id):
            return False
        m = client.state.map
        direction = self._attack_direction(
            m.width // 2, m.height // 2, x, y)
        self.remember_engagement(client, x, y, obj.target_id)
        await client.clear_actions()
        await client.set_combat(False)
        await client.fire(direction, spell.tag)
        self.commit_offensive_spell(client, spell)
        self._note_side_cast(obj.target_id)
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("pack-cast",
                     f"target={obj.target_id} through={through} "
                     f"pack={len(pack)}")
        return True

    # -- Fielded cone casters (COMBAT.md, "Firestorm pack tactics") --------

    def fielded_cone(self, spell: Item | None) -> bool:
        """Whether this farm's fielded caster build casts a cone (Firestorm,
        Icestorm) with ``spell``: the cone rules apply only then."""
        return bool(self.fielded_caster and cone_spell(spell))

    def cone_caster_spell(self, client: AtrinikClient) -> Item | None:
        """The cone a fielded caster fights with while she can cast it
        (spell_only_training: not latched dry; harmful_magic_refused), else
        None."""
        if (not self.fielded_caster or not self.spell_only_training(client) or
                harmful_magic_refused(client, self._authored_node(client.state.map.path))):
            return None
        spell = self.combat_spell_item(client)
        return spell if cone_spell(spell) else None

    def caster_range(self, spell: Item | None) -> tuple[int, int]:
        """The range caster_kite holds a spell target at."""
        if self.fielded_cone(spell):
            return self.CONE_MIN_RANGE, self.CONE_MAX_RANGE
        return self.CASTER_MIN_RANGE, self.CASTER_MAX_RANGE

    def cone_shot(self, client: AtrinikClient, x: int, y: int,
                  target_id: int, fight_ids=frozenset(), *,
                  origin: tuple[int, int] | None = None) -> ConeShot | None:
        """The cone a cast at the target on view x, y would burn, from
        ``origin`` (her square), or None when it would not reach the target.

        The server aims the cone at the selected target (cast_cone), so
        the axis is the exact vector to it at any angle: on one of the
        eight lines it is the 90-degree wedge, otherwise the 45-degree one
        (cone_rings). Authored walls and doors stop it. Hostiles inside in
        ``fight_ids`` count as covered, with their hits; the rest are
        bystanders the cast would wake.
        """
        m = client.state.map
        origin = origin or (m.width // 2, m.height // 2)
        axis = (x - origin[0], y - origin[1])
        if axis == (0, 0):
            return None
        rings = cone_rings(axis, lambda dx, dy: self._ray_blocked_by_terrain(
            client, origin, (dx, dy)))
        ring = rings.get(axis)
        if ring is None or target_id in self.walk_spared:
            return None
        covered = [target_id]
        hits = 0
        bystanders = dangerous = 0
        deepest = ring
        target_seen = False
        for other_x, other_y, other in m.targets(friendly=False):
            if other.target_id == target_id:
                target_seen = True
                if not self.cone_useless(client, other, origin):
                    hits += cone_hits(ring)
                continue
            other_ring = rings.get((other_x - origin[0], other_y - origin[1]))
            if other_ring is None:
                continue
            if self.spared(client, other):
                bystanders += 1
                dangerous += 1
            elif other.target_id in fight_ids:
                covered.append(other.target_id)
                deepest = max(deepest, other_ring)
                if not self.cone_useless(client, other, origin):
                    hits += cone_hits(other_ring)
            else:
                bystanders += 1
                if (self.authored_caster(client, other) or
                        self.out_of_league(client, other)):
                    dangerous += 1
        if not target_seen:
            # Nothing on that square to judge: the geometry alone.
            hits += cone_hits(ring)
        return ConeShot(
            target_id=target_id, x=x, y=y,
            direction=self._attack_direction(origin[0], origin[1], x, y),
            distance=max(abs(axis[0]), abs(axis[1])), ring=ring,
            aligned=cone_aligned(*axis), covered=tuple(covered), hits=hits,
            bystanders=bystanders, dangerous=dangerous, deepest=deepest)

    def cone_useless(self, client: AtrinikClient, obj,
                     origin: tuple[int, int] | None = None) -> bool:
        """Whether her cone cannot hurt this creature: authored immune to
        its element (authored_cone_immunities), immune by her own casts
        (_cone_futile_ids), or casts at it from ``origin`` did nothing
        (_futile_lines)."""
        now = time.monotonic()
        if self._cone_futile_ids.get(obj.target_id, 0.0) > now:
            return True
        element = self.cone_element_now(client)
        immunities = authored_cone_immunities()
        if element and any(
                element in immunities.get(name.casefold().strip(), ())
                for name in (obj.name, map_object_visual_name(client, obj),
                             map_object_semantic(client, obj))
                if name):
            return True
        m = client.state.map
        origin = origin or (m.width // 2, m.height // 2)
        return self._line_futile(self._line_key(client, obj.target_id, origin))

    def cone_element_now(self, client: AtrinikClient) -> str:
        """The element of the cone she fights with: her configured spell's,
        else that of the cone any build casts (pack_cone_spell)."""
        element = cone_element(self.combat_spell)
        if element:
            return element
        spell = self.pack_cone_spell(client)
        return cone_element(spell.name) if spell is not None else ""

    def spared(self, client: AtrinikClient, obj) -> bool:
        """Whether no cone of hers may burn this creature: one the walk
        leaves in peace (walk_spared, lent with its terrain), another
        player, or an authored peaceful one she is not here for
        (ignore_unrequested_peaceful)."""
        return (obj.target_id in self.walk_spared or
                self.ignore_unrequested_peaceful(client, obj))

    def finisher_cone_shot(self, client: AtrinikClient, x: int, y: int,
                           target_id: int, *,
                           origin: tuple[int, int] | None = None
                           ) -> ConeShot | None:
        """A fielded cone caster's shot at one target, or None: the target
        within CONE_MAX_RANGE rings, not from a square whose casts at it did
        nothing, and on a neutral farm with no bystander inside, as the
        aimed rules keep other creatures off the ray there. Never one the
        cone cannot hurt (cone_useless), nor one that would wake an
        authored caster or an out-of-league kind behind it."""
        m = client.state.map
        origin = origin or (m.width // 2, m.height // 2)
        if self._line_futile(self._line_key(client, target_id, origin)):
            return None
        shot = self.cone_shot(client, x, y, target_id, origin=origin)
        if (shot is None or shot.ring > self.CONE_MAX_RANGE or
                not shot.hits or shot.dangerous or
                (self.neutral_targets and shot.bystanders)):
            return None
        return shot

    def best_cone_shot(self, client: AtrinikClient, candidates,
                       fight_ids, *, bystanders: bool = False,
                       min_covered: int = 1,
                       adds_first: bool = False) -> ConeShot | None:
        """The cone shot worth the most among ``candidates`` (entries ending
        in view x, y, object): the most hits, then an aligned (wider) cone,
        then the nearer target ring, then the most wounded target. Only
        shots worth a finisher cast (the hits of ring CONE_MAX_RANGE)
        count, none that would wake an authored caster or an out-of-league
        kind, unless ``bystanders`` none that would wake anyone, and none
        covering fewer than ``min_covered`` fighters. With ``adds_first``
        (a melee build's pack cone, attack_now) the shot covering
        the most of the pack's adds (not authored casters) comes first,
        aimed at an add: the small ones die before the dangerous one."""
        m = client.state.map
        origin = (m.width // 2, m.height // 2)
        worth = cone_hits(self.CONE_MAX_RANGE)
        casters = ({obj.target_id for _, _, obj in m.targets(friendly=False)
                    if self.authored_caster(client, obj)}
                   if adds_first else set())
        shots = []
        for entry in candidates:
            x, y, obj = entry[-3:]
            if self._line_futile(self._line_key(client, obj.target_id, origin)):
                continue
            shot = self.cone_shot(client, x, y, obj.target_id, fight_ids)
            if (shot is None or shot.hits < worth or shot.dangerous or
                    (shot.bystanders and not bystanders) or
                    len(shot.covered) < min_covered):
                continue
            adds = (sum(target_id not in casters for target_id in shot.covered),
                    obj.target_id not in casters) if adds_first else ()
            shots.append((adds + (shot.hits, shot.aligned, -shot.ring,
                                  -int(getattr(obj, "target_hp", 0) or 100),
                                  -shot.bystanders, -shot.distance), shot))
        return max(shots, key=lambda item: item[0], default=(None, None))[1]

    def cast_timer_ready(self, client: AtrinikClient,
                         now: float | None = None) -> bool:
        """Whether the server takes a fielded cone caster's cast now.

        The server drops a fire while her action timer
        runs (socket_command_fire), and answers one it takes with a new
        timer (the action_time stat). So a cast sent and not yet answered
        holds the next one for CAST_ACK_SECONDS. Only an answer of the
        cone's own timer (CONE_TIMER_TICKS ticks of SERVER_TICK_SECONDS,
        within half a tick) is its acknowledgement; one tick alone (CONE_FAILED_TIMER_TICKS) means the
        cone failed without its SP. Any other timer answering after the send (an
        automatic swing) means the cone was dropped, and so does no answer
        in time: she casts again (cast-dropped). The answer is the first
        timer within CAST_ACK_SECONDS of the send (action_answer_since),
        whenever this is asked: live, on 2026-12-27, a cone that ended a
        fight was settled at the next one, 4 to 15 s later, by a swing in
        between, and about 800 a day read as dropped. A healing cast in flight
        holds the cone until its own answer, for at most the heal's own
        wait for one (SafetyPolicy.heal_confirm_seconds), so the two
        answers are never confused: the heal is settled from the first
        timer in that wait (heal_timer_answer), and a cone sent within it
        would answer for it. SafetyPolicy._heal waits for a cone in
        flight the same way. Otherwise she casts once the timer
        as last reported has run out, plus one server tick
        (HEAL_TIMER_MARGIN), as heals wait.
        """
        now = time.monotonic() if now is None else now
        observed = float(getattr(client.state, "stat_observed_at", {}).get(
            "action_time", 0.0) or 0.0)
        install_action_timer_log(client)
        sent = self._cone_cast_sent
        if sent is not None:
            answer = action_answer_since(client, sent[0], sent[0] + self.CAST_ACK_SECONDS)
            tick = SERVER_TICK_SECONDS
            if answer is None:
                # A stall of hers can hold the cone's own timer up a little.
                late = action_answer_since(client, sent[0], sent[0] + self.CAST_LATE_SECONDS)
                if late is not None and any(abs(late[1] - ticks * tick) <= tick / 2 for ticks in
                                            (self._cone_cast_ticks, CONE_FAILED_TIMER_TICKS)):
                    answer = late
            if answer is None:
                if now - sent[0] < self.CAST_ACK_SECONDS:
                    return False
                if action_timers_kept_since(client, sent[0]):
                    self._cone_cast_dropped(client, sent, "unanswered")
                # Else its answer is no longer known: no verdict.
            else:
                answered, timer = answer
                if abs(timer - CONE_FAILED_TIMER_TICKS * tick) <= tick / 2:
                    # Taken, but it found no clear first step: no SP spent.
                    self._refund_cone_cast(sent)
                elif abs(timer - self._cone_cast_ticks * tick) <= tick / 2:
                    # The cast's own timer: its round trip is measured.
                    self._ack_latency = min(self.CAST_ACK_SECONDS,
                                            max(0.0, answered - sent[0]))
                else:
                    # Her swing's timer: the FIRE was dropped while her
                    # action timer ran. Any other timer may be a cast the
                    # server took and refused with a word: not counted as
                    # silent.
                    swing = swing_timer(client)
                    self._cone_cast_dropped(
                        client, sent,
                        "timer" if swing and abs(timer - swing) <= tick / 2 else "")
            self._cone_cast_sent = None
            _set_client(client, "offensive_cast_pending_until", 0.0)
        heal = getattr(self.safety, "_heal_pending", None)
        # Only a heal fired on the timer answers with one; a potion or
        # scroll never does (SafetyPolicy._heal).
        if (heal is not None and heal[3] in TIMED_HEAL_TYPES and
                observed < heal[0] and
                now - heal[0] < getattr(self.safety, "heal_confirm_seconds",
                                        self.CAST_ACK_SECONDS)):
            return False
        return not effective_action_time(client, now - HEAL_TIMER_MARGIN)

    def _refund_cone_cast(self, sent: tuple[float, int, int]) -> None:
        """Credit back the SP a cone cast reserved that the server did not
        spend (_sync_offensive_spell_budget never credits more than her SP)."""
        if self._spell_budget_sp is not None:
            self._spell_budget_sp += sent[1]

    def _cone_cast_dropped(self, client: AtrinikClient,
                           sent: tuple[float, int, int], silent: str = "") -> None:
        """Undo a dropped cast's bookkeeping: the SP it reserved, and its
        feedback and line, so it neither holds the finisher nor counts as a
        cast that did nothing. ``silent`` ("timer" or "unanswered") counts
        it as a FIRE the server dropped without a word
        (client.note_silent_refusal), unless the server said why or just
        had (fire_told_recently)."""
        sent_at, _, target_id = sent
        self._refund_cone_cast(sent)
        effect = self._cone_effect
        if effect is not None and effect[2] == sent_at:
            self._cone_effect = None
        fired = self._finisher_fired_line
        if fired is not None and fired[0][0] == target_id:
            self._finisher_fired_line = None
        pending = self._finisher_pending_feedback
        if pending is not None and pending[0] == target_id:
            self._finisher_pending_feedback = None
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("cast-dropped",
                     f"target={target_id}: no answer of its own timer "
                     f"within {self.CAST_ACK_SECONDS:g} s; casting again")
        refusal = getattr(client, "note_silent_refusal", None)
        if (silent and callable(refusal) and
                not fire_told_recently(client, sent_at)):
            refusal(silent, "a cone spell")

    def cone_cast_due(self, client: AtrinikClient, now: float) -> bool:
        """Whether a fielded cone caster mid-fight (a cone cast within
        CONE_FIGHT_SECONDS) may cast now: her tick then skips the tick
        throttle, so the cast goes as soon as the timer allows."""
        return bool(self._last_cone_cast_at and
                    now - self._last_cone_cast_at <= self.CONE_FIGHT_SECONDS and
                    self.cast_timer_ready(client, now))

    def _cone_wake_at(self, client: AtrinikClient, now: float) -> float:
        """When the engine should tick next for a fielded cone caster's next
        cast (TaskEngine.run): a guard pass just before her timer runs out,
        then the cast; 0 out of a cone fight."""
        if (not self._last_cone_cast_at or
                now - self._last_cone_cast_at > self.CONE_FIGHT_SECONDS):
            return 0.0
        if self._cone_cast_sent is not None:
            return self._cone_cast_sent[0] + self.CAST_ACK_SECONDS
        observed = float(getattr(client.state, "stat_observed_at", {}).get(
            "action_time", 0.0) or 0.0)
        expiry = observed + float(client.state.stats.get("action_time", 0) or 0)
        # One guard pass a server tick before the timer runs out, so combat
        # is off again before the server's automatic swing could come, then
        # the cast.
        if now < expiry - self.GUARD_LEAD_SECONDS:
            return expiry - self.GUARD_LEAD_SECONDS
        return expiry + HEAL_TIMER_MARGIN

    async def hold_caster_combat_off(self, client: AtrinikClient,
                                     now: float) -> None:
        """Keep a fielded cone caster's combat mode off.

        Every damaging hit while combat is off turns it on and selects the
        attacker (attack_player_retarget); an automatic swing would then
        switch her skill and hold her next cast for her weapon's delay. The
        hold (caster_combat_hold, renewed here for CASTER_HOLD_SECONDS)
        makes install_caster_combat_guard's handler answer each such target
        packet at once, and stops a heal from turning combat back on
        (SafetyPolicy._restore_heal_combat). Each tick also turns it off,
        at most every COMBAT_GUARD_SECONDS, should a packet have slipped
        by. A breakout or stand that found no cone shot and turned to the
        sword is left alone for MELEE_FALLBACK_SECONDS after its last swing
        order.
        """
        if (now - self._melee_fallback_at < self.MELEE_FALLBACK_SECONDS or
                melee_intended(client, self.MELEE_FALLBACK_SECONDS)):
            _set_client(client, "caster_combat_hold_until", 0.0)
            return
        install_caster_combat_guard(client)
        _set_client(client, "caster_combat_hold_until",
                    now + self.CASTER_HOLD_SECONDS)
        if (getattr(client.state, "combat", False) and
                now - self._combat_guard_at >= self.COMBAT_GUARD_SECONDS):
            self._combat_guard_at = now
            await client.set_combat(False)

    async def send_cone_cast(self, client: AtrinikClient, spell: Item,
                             shot: ConeShot) -> bool:
        """Select the shot's target and cast at it, combat off.

        The target must be selected: the server aims the cone at it. Clear
        goes first: the server runs it as soon as it reads it, and it
        empties the queue of player commands read with it
        (socket_server_command_queue_reset), a target sent before it
        included. False when the target cannot be selected (select_target).
        """
        await client.clear_actions()
        await client.set_combat(False)
        if not await select_target(client, shot.x, shot.y, shot.target_id):
            return False
        now = time.monotonic()
        self._cone_cast_sent = (
            now, int(spell.extra.get("cost", 0) or 0), shot.target_id)
        self._cone_cast_ticks = SPELL_TIMER_TICKS.get(
            spell.name.casefold(), CONE_TIMER_TICKS)
        _set_client(client, "offensive_cast_pending_until",
                    now + self.CAST_ACK_SECONDS)
        m = client.state.map
        origin = (m.width // 2, m.height // 2)
        # The last cone is judged now at the latest, as this one replaces it.
        self._settle_cone_effect(client, now, force=True)
        # Hit lines name the creature as the server does (its name).
        names = {obj.target_id: (obj.name or map_object_visual_name(
                     client, obj) or "").casefold().strip()
                 for _, _, obj in m.targets(friendly=False)
                 if obj.target_id in shot.covered}
        self._cone_effect = (
            time.time(), shot.covered, now,
            tuple(self._line_key(client, target_id, origin)
                  for target_id in shot.covered),
            cone_element(spell.name), shot.deepest or shot.ring,
            tuple(names.get(target_id, "") for target_id in shot.covered))
        # Casting the cone again: the guard is back (a sword fallback's
        # pause ends).
        self._melee_fallback_at = float("-inf")
        await client.fire(shot.direction, spell.tag)
        self.commit_offensive_spell(client, spell)
        self._note_side_cast(shot.target_id)
        self._last_cone_cast_at = now
        self._cone_cast_count += 1
        self._caster_stall = None
        # A cast answers a pursuit, as the pursuit cast does: steps between
        # casts count towards a pursued stand afresh.
        self._pursued_retreats = 0
        return True

    async def cast_blind(self, client: AtrinikClient, direction: int,
                         node=None) -> str:
        """Send her cone in a direction, at an attacker she cannot see on
        the authored map ``node``.

        "cast": it went. "hold": it goes as soon as her timer allows. "":
        no cone, no SP to spare, or a creature she can see within its reach,
        who might be a bystander."""
        m = client.state.map
        cx, cy = m.width // 2, m.height // 2
        spell = self.pack_cone_spell(client)
        if (spell is None or
                harmful_magic_refused(client, node) or
                any(max(abs(x - cx), abs(y - cy)) <= self.CONE_MAX_RANGE + 1
                    for x, y, _ in m.targets() if (x, y) != (cx, cy))):
            return ""
        now = time.monotonic()
        if not self.cast_timer_ready(client, now):
            await self._hold_for_cone(client, now)
            return "hold"
        if not self.offensive_spell_affordable(client, spell):
            return ""
        await client.clear_actions()
        await client.set_combat(False)
        # A target she still sees, farther off, would take the cone's aim.
        await client.clear_target()
        self._settle_cone_effect(client, now, force=True)
        self._cone_cast_sent = (now, int(spell.extra.get("cost", 0) or 0), 0)
        self._cone_cast_ticks = CONE_TIMER_TICKS
        _set_client(client, "offensive_cast_pending_until",
                    now + self.CAST_ACK_SECONDS)
        await client.fire(direction, spell.tag)
        self.commit_offensive_spell(client, spell)
        self._note_side_cast(0)
        self._last_cone_cast_at = now
        self._cone_cast_count += 1
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("navigation-unseen-attacker-cast",
                     f"direction={direction} sp={client.state.stats.get('sp', 0)}")
        return "cast"

    def _settle_cone_effect(self, client: AtrinikClient, now: float, *,
                            force: bool = False) -> None:
        """Judge the last cone cast once its hits can have arrived: the
        tick of its deepest covered ring plus CONE_EFFECT_TICKS
        (SERVER_TICK_SECONDS), and her round trip twice, and once its own
        answer has come; at the latest when her next cone goes
        (send_cone_cast, ``force``).

        A cast with a damaging hit line of its element resets the count.
        After CONE_FUTILE_LIMIT casts in a row with none, the fighters the
        last one covered are futile for cones from that square (its line
        keys, as the finisher's futile lines, for FUTILE_LINE_SECONDS), and
        each whose own named hit lines came but all said 0 (immune) for
        CONE_FUTILE_SECONDS anywhere (_cone_futile_ids). cone_useless then scores them for no hits, so a
        pack of them is split ("futile") instead of draining her SP.
        """
        pending = self._cone_effect
        if pending is None:
            return
        fired_at, covered, sent_at, lines, element, deepest, names = pending
        due = sent_at + ((deepest + self.CONE_EFFECT_TICKS) *
                         SERVER_TICK_SECONDS + 2 * self._ack_latency)
        observed = float(getattr(client.state, "stat_observed_at", {}).get(
            "action_time", 0.0) or 0.0)
        unanswered = (self._cone_cast_sent is not None and
                      self._cone_cast_sent[0] == sent_at and observed < sent_at)
        if not force and (now < due or unanswered):
            return
        self._cone_effect = None
        hits = cone_damage_since(client, fired_at, element)
        # Only hits on the fighters it covered count, a bystander's do not.
        # A hit line names a creature by its name alone (send_attack_msg's
        # op->name), its map name may add a title ("Gorbag the orc
        # captain"): a fighter matches a line naming it or its name's start.
        def lines_of(name: str) -> list[bool]:
            return [damaged for hit, damaged in hits.items()
                    if name == hit or name.startswith(hit + " ")]

        matched = {name: lines_of(name) for name in names if name}
        unmatched = [name for name, found in matched.items() if not found]
        known = {hit for hit in hits for name in matched
                 if name == hit or name.startswith(hit + " ")}
        damage = any(any(found) for found in matched.values()) or bool(
            unmatched and any(damaged for hit, damaged in hits.items()
                              if hit not in known))
        if damage:
            self._cone_futile_casts = 0
            return
        self._cone_futile_casts += 1
        if self._cone_futile_casts < self.CONE_FUTILE_LIMIT:
            return
        self._cone_futile_casts = 0
        for line in lines:
            self._mark_futile_line(line)
        # Immune anywhere: only a fighter whose own lines came, all for 0.
        immune = [target_id for target_id, name in zip(covered, names)
                  if matched.get(name) and not any(matched[name])]
        for target_id in immune:
            self._cone_futile_ids[target_id] = now + self.CONE_FUTILE_SECONDS
        hit_lines = bool(immune)
        self._cone_futile_ids = {
            target_id: until for target_id, until in self._cone_futile_ids.items()
            if until > now}
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("cone-futile",
                     "targets=" + ",".join(str(target_id) for target_id in covered) +
                     f" casts={self.CONE_FUTILE_LIMIT} " +
                     ("immune" if hit_lines else "no hits"))

    def cone_pack_hopeless(self, client: AtrinikClient, pack: list,
                           spell: Item) -> str:
        """Why a fielded cone caster splits this pack rather than cast at
        it, or "": more than PACK_CAST_MAX_PACK, an authored caster or an
        out-of-league kind among them, none her cone can hurt
        (cone_useless), or SP for fewer than PACK_CAST_MIN_CASTS casts
        beyond the healing reserve with no charge in her mana crystal.
        While an aborted storm pull keeps her escaping (storm_pull_abort),
        "storm-" and its reason: then she tops up rather than fights on
        (cone_fighting)."""
        abort = self._storm_abort
        if (abort is not None and
                abort[0] not in self.STORM_HANDBACK_REASONS and
                time.monotonic() < abort[1]):
            return f"storm-{abort[0]}"
        tactics = self.pack_tactics(client, pack)
        if self.lesson_splits(client, pack, tactics):
            return "lesson-split"
        cost = max(1, int(spell.extra.get("cost", 0) or 0))
        spare = (self._sync_offensive_spell_budget(client) -
                 self.healing_mana_reserve(client))
        # Casts her SP beyond the healing reserve and her crystal pay for
        # (types/power_crystal.c: a draw gives min(missing, stored)).
        maxsp = int(client.state.stats.get("maxsp", 0) or 0)
        crystal = max(0, ManaCrystal.known_charge(client) or 0)
        if maxsp > 0:
            # A draw gives at most what she is missing (power_crystal.c):
            # one full bar beyond what she has.
            crystal = min(crystal, maxsp)
        casts = (max(0, spare) + crystal) // cost
        # Clear the pack rather than run (owner request, 2026-12-21) when
        # she wins it: her outlook holds and her SP pays a cast for every
        # member (PACK_CAST_STRONG_CASTS; an "engage" lesson,
        # PACK_CAST_MIN_CASTS).
        # A pack beyond PACK_CAST_MAX_PACK always needs a cast a member; an
        # "engage" lesson lets a smaller one (casters or not) be
        # fought on PACK_CAST_MIN_CASTS + 1.
        engage = "engage" in tactics and len(pack) <= self.PACK_CAST_MAX_PACK
        needed = (self.PACK_CAST_MIN_CASTS + 1 if engage else
                  max(self.PACK_CAST_MIN_CASTS + 1, len(pack)))
        strong = (len(pack) <= self.PACK_CAST_STRONG_MAX and casts >= needed and
                  self.pack_outlook_holds(client, pack))
        if len(pack) > self.PACK_CAST_MAX_PACK and not strong:
            return f"pack-of-{len(pack)}"
        for entry in pack:
            obj = entry[3]
            # An authored caster within her cone's reach is fought first
            # (best_cone_shot covers it) when she wins the pack.
            if self.authored_caster(client, obj) and not (
                    strong and entry[0] <= self.CONE_MAX_RANGE):
                return "caster"
            if self.out_of_league(client, obj):
                return "out-of-league"
        if all(self.cone_useless(client, entry[3]) for entry in pack):
            return "futile"
        if (spare < cost * self.PACK_CAST_MIN_CASTS and
                not ManaCrystal.has_charge(client)):
            return "low-sp"
        return ""

    # A "heal_first" lesson tops her up to this share before she fights on,
    # under self_improvement.HEAL_CAP; never in a fight her graded line
    # holds (heal_first ``lesson``).
    HEAL_FIRST_RATIO = 0.85
    # The top-up for the next burst aims this share above what it needs.
    HEAL_FIRST_MARGIN = 0.05

    def heal_first(self, client: AtrinikClient, fighters: list, *,
                   lesson: bool = True) -> float:
        """The health share she tops up to before she casts again
        (cone_fighting, FarmTask tick's SafetyPolicy.enforce ``heal_to``),
        or 0.0: enough that the next burst (the worst recent one, or a
        learned one of ``fighters``, what hits her or her map) leaves her
        above RECALL_HARD_FLOOR before any heal, or HEAL_FIRST_RATIO with a
        "heal_first" lesson for them while ``lesson``. The tick passes
        ``lesson=False`` in a fight her graded line holds
        (graded_fight_line): a lesson never lifts her heal line above the
        graded one while she is winning (live, 2026-12-21, "heal_first"
        lessons for small kinds topped her up to 90% mid-pack); the next
        burst's own top-up still applies. So only a fielded cone caster's
        top-up (cone_fighting, and the tick's) heeds the lesson. The
        graded step before a recall:
        heal, then rejoin. Never above 0.98, and 0.0 unless the heal she
        would use now is a timed heal she can use (a healing spell she can
        afford, a rod or a wand): she fights on rather than wait idle for
        SP, and never drinks her potions or reads her scrolls to top up
        past her usual lines (those stay for the flee line)."""
        heal = self.safety._usable_heal(client)
        if heal is None or heal.item_type not in TIMED_HEAL_TYPES:
            return 0.0
        stats = client.state.stats
        maxhp = max(1, int(stats.get("maxhp", 1) or 1))
        ratio = int(stats.get("hp", 0) or 0) / maxhp
        names = self.danger_names(client, fighters)
        view = self.danger_outlook(client, ratio, names=names)
        target = 0.0
        if not view.burst_headroom:
            target = (view.floor_hp + view.burst) / maxhp + self.HEAL_FIRST_MARGIN
        if lesson and "heal_first" in self.pack_tactics(client, fighters):
            target = max(target, self.HEAL_FIRST_RATIO)
        target = min(0.98, target)
        return target if target > ratio else 0.0

    @staticmethod
    def danger_names(client: AtrinikClient, entries) -> list[str]:
        """The names her learned kinds and lessons are looked up by: each
        creature's plain name (``entries``: (distance, x, y, object)), what
        hit her in the last danger.BURST_MEMORY_SECONDS (a spell's hit line
        names the spell, not its caster) and her map's key
        (danger.map_key)."""
        names = {plain(entry[3].name).casefold() for entry in entries
                 if plain(entry[3].name)}
        names |= danger.recent_hitters(getattr(client.state, "messages", ()),
                                       time.time())
        names.add(danger.map_key(client.state.map.path))
        return sorted(names)

    def pack_tactics(self, client: AtrinikClient, entries) -> set[str]:
        """Her lessons (danger.LessonReader.tactic; owner decision,
        2026-12-21, "Tactics auto") for the creatures of ``entries`` and
        what hits her now; empty without lessons."""
        lessons = getattr(client, "combat_lessons", None)
        if lessons is None or not getattr(lessons, "active", False):
            return set()
        return {tactic for name in self.danger_names(client, entries)
                if (tactic := lessons.tactic(name))}

    def lesson_splits(self, client: AtrinikClient, pack: list,
                      tactics: set[str] | None = None) -> bool:
        """Whether a "split" lesson has her split ``pack``: not one whose
        every member is clearly weaker than her (weak_threat_count) while
        her outlook holds (pack_outlook_holds).

        Live on 2026-12-23, at level 66 and full health, lessons on two
        level 40 kinds that hit for 22 and 51 of her 614 health had her
        back away from every pair of them, several steps a second; each
        batch of fights renewed them."""
        if tactics is None:
            tactics = self.pack_tactics(client, pack)
        return "split" in tactics and not (
            self.weak_threat_count(client, pack) == len(pack) and
            self.pack_outlook_holds(client, pack))

    def pack_outlook_holds(self, client: AtrinikClient, pack: list) -> bool:
        """Whether her outlook (danger_outlook, the pack's learned kinds
        included) holds with room for the next burst before any heal."""
        stats = client.state.stats
        ratio = (int(stats.get("hp", 0) or 0) /
                 max(1, int(stats.get("maxhp", 1) or 1)))
        # Her heals may spend only the healing reserve: the rest of her SP
        # pays the casts (cone_pack_hopeless).
        sp = int(stats.get("sp", 0) or 0)
        view = self.danger_outlook(client, ratio, names=self.danger_names(client, pack),
                                   sp=min(sp, self.healing_mana_reserve(client)))
        return view.survives and view.burst_headroom

    # The graded fight line (graded_fight_line) never drops below this:
    # below it the fixed lines decide, whatever the outlook says.
    GRADED_FLEE_MIN = 0.50
    # Her heal line in a graded fight is this far above the graded line
    # (her flee line there): a heal in between holds her square.
    GRADED_HEAL_BAND = 0.10

    def graded_build(self, client: AtrinikClient) -> bool:
        """Whether the every-build rules (graded_fight_line,
        attack_now) apply: not a fielded caster build, dry or not,
        and not spell-only training, which keep their own rules."""
        return not self.fielded_caster and not self.spell_only_training(client)

    def graded_fight_line(self, client: AtrinikClient,
                          fighters: list) -> float | None:
        """Her flee line in a fight her outlook holds (owner report,
        2026-12-21: she healed at 64-82% in a pack she could win): the
        share the next burst of ``fighters`` (danger_outlook, their
        learned kinds included) needs to leave her above
        RECALL_HARD_FLOOR and danger.BURST_MARGIN before her first heal,
        plus HEAL_FIRST_MARGIN, never below GRADED_FLEE_MIN; or None
        without fighters or when the outlook fails (then the fixed lines
        decide, and the recall rules after them). The farm tick flees at
        it and heals up to GRADED_HEAL_BAND above it (SafetyPolicy.enforce
        ``line`` and ``heal_line``), or higher for the next burst
        (heal_first)."""
        if not fighters:
            return None
        stats = client.state.stats
        maxhp = max(1, int(stats.get("maxhp", 1) or 1))
        ratio = int(stats.get("hp", 0) or 0) / maxhp
        view = self.danger_outlook(client, ratio,
                                   names=self.danger_names(client, fighters))
        if not view.survives:
            self._graded = None
            return None
        needed = max(view.floor_hp + view.burst,
                     danger.BURST_MARGIN * maxhp + view.burst +
                     view.steady * view.first_heal) / maxhp
        line = max(self.GRADED_FLEE_MIN, needed + self.HEAL_FIRST_MARGIN)
        self._graded = (time.time(), round(line, 3), view.detail())
        return line

    def pack_cone_spell(self, client: AtrinikClient) -> Item | None:
        """The cone she clears a pack with: a fielded cone caster's
        (cone_caster_spell); for any other build a cone spell she knows
        (Firestorm before Icestorm), unless harmful spells are refused
        where she stands (owner report, 2026-12-21: a melee build never cast
        it)."""
        if self.fielded_caster:
            return self.cone_caster_spell(client)
        if harmful_magic_refused(client, self._authored_node(client.state.map.path)):
            return None
        known = [item for item in client.state.inventory
                 if item.item_type == c.TYPE_SPELL and cone_spell(item)]
        for name, _ in CONE_ELEMENTS:
            spell = next((item for item in known
                          if name in item.name.casefold()), None)
            if spell is not None:
                return spell
        return None

    def pack_add_first(self, client: AtrinikClient, pack: list):
        """The pack member her weapon fights first: the add she is on while
        it stands beside her; else an add before an authored caster or an
        out-of-league kind, one beside her before one farther, then the
        most wounded, then the nearest."""
        engaged_id = self._engaged_target[0] if self._engaged_target else 0
        current = next((entry for entry in pack
                        if entry[3].target_id == engaged_id), None)
        if (current is not None and current[0] <= 1 and
                not self.authored_caster(client, current[3]) and
                not self.out_of_league(client, current[3])):
            return current
        return min(pack, key=lambda entry: (
            self.authored_caster(client, entry[3]) or
            self.out_of_league(client, entry[3]),
            entry[0] > 1,
            int(getattr(entry[3], "target_hp", 0) or 100),
            entry[0]), default=None)

    # At a lone enemy a build that is not a caster's casts its cone only
    # while this share of her SP is left after the cast: the rest is for a
    # pack, a heal and an escape.
    LONE_CAST_SP_SHARE = 0.5

    def cone_outpaces_weapon(self, client: AtrinikClient, spell: Item,
                             shot: ConeShot) -> bool:
        """Whether this cone does more damage a second than her weapon: its
        hits on everyone it covers (cone_hit_damage at her Wizardry level,
        less each kind's authored protection) over its action timer,
        against the dam stat over the weapon_speed stat, every swing taken
        to hit. True while her weapon's stats are unknown."""
        stats = client.state.stats
        swing = float(stats.get("weapon_speed", 0) or 0)
        if swing <= 0:
            return True
        element = cone_element(spell.name)
        protections = authored_cone_protections()
        guarded = [max((protections.get(name.casefold().strip(), {}).get(element, 0)
                        for name in (obj.name, map_object_visual_name(client, obj))
                        if name), default=0)
                   for _, _, obj in client.state.map.targets(friendly=False)
                   if obj.target_id in shot.covered]
        protection = round(sum(guarded) / len(guarded)) if guarded else 0
        cone = (shot.hits * cone_hit_damage(self.storm_level(client), protection) /
                (CONE_TIMER_TICKS * SERVER_TICK_SECONDS))
        return cone > float(stats.get("dam", 0) or 0) / swing

    def lone_cone_shot(self, client: AtrinikClient, entry, spell: Item,
                       fight_ids: set[int]) -> ConeShot | None:
        """Her cone at one enemy (distance, x, y, object), or None when her
        weapon fights it: the cone reaches it, wakes nobody and outpaces
        her weapon (cone_outpaces_weapon), her SP pays it beyond the
        healing reserve and, for a build that is not a caster's, leaves
        LONE_CAST_SP_SHARE of her bar. Never on a neutral farm, at a
        peaceful creature, nor while her farm trains another skill (the
        kill's XP goes by damage)."""
        if (self.neutral_targets or entry[0] > self.CONE_MAX_RANGE or
                self.authored_peaceful(client, entry[3]) or
                not self.offensive_spell_affordable(client, spell)):
            return None
        if self.graded_build(client):
            left = (self._sync_offensive_spell_budget(client) -
                    int(spell.extra.get("cost", 0) or 0))
            if (left < self.LONE_CAST_SP_SHARE *
                    int(client.state.stats.get("maxsp", 0) or 0) or
                    (self.combat_skill_until_level and
                     self.training_active(client))):
                return None
        shot = self.best_cone_shot(client, [entry], fight_ids)
        if shot is None or not self.cone_outpaces_weapon(client, spell, shot):
            return None
        return shot

    def _weapon_plan(self, client: AtrinikClient, pack: list,
                     reason: str) -> str:
        """"melee" when her weapon fights a pack no cone goes at (``reason``),
        the adds first (pack_add_first): all but at most one member are
        clearly weaker than her (weak_threat_count: a blind outlook, no
        hits yet, is no evidence), at most PACK_CAST_MAX_PACK of them, and
        her outlook holds (graded_fight_line). Else "", the pack is split
        (_pack_split_reason says why)."""
        if self.weak_threat_count(client, pack) < len(pack) - 1:
            self._pack_split_reason = reason
        elif len(pack) > self.PACK_CAST_MAX_PACK:
            self._pack_split_reason = f"pack-of-{len(pack)}"
        elif self.graded_fight_line(client, pack) is None:
            self._pack_split_reason = "outlook"
        else:
            self._pack_split_reason = ""
            return "melee"
        return ""

    def attack_plan(self, client: AtrinikClient, fighters: list,
                    fight_ids: set[int]
                    ) -> tuple[str, Item | None, ConeShot | None]:
        """How she fights ``fighters`` ((distance, x, y, object)) now, on
        the farm and on any walk, sending nothing: "cone" with the spell
        and the shot, "melee" for her weapon, or "" for a pack she splits
        (_pack_split_reason says why).

        One enemy: whichever kills it faster at a fair mana cost
        (lone_cone_shot). A pack, for a build that is not a fielded caster
        or spell-only training (graded_build; those keep pack_cast's
        rules): her cone (pack_cone_spell) when the pack is not hopeless
        for it (cone_pack_hopeless, up to PACK_CAST_STRONG_MAX), her SP
        beyond the healing reserve pays it, and the shot covering the most
        adds (best_cone_shot ``adds_first``) covers two of the fight and
        outpaces her weapon; else her weapon, when it wins (_weapon_plan).
        A "split" lesson (lesson_splits) or an out-of-league kind splits a
        pack first."""
        self._pack_split_reason = ""
        spell = self.pack_cone_spell(client)
        if len(fighters) == 1:
            shot = (self.lone_cone_shot(client, fighters[0], spell, fight_ids)
                    if spell is not None else None)
            return ("cone", spell, shot) if shot is not None else ("melee", None, None)
        if not self.graded_build(client):
            spell = self.cone_caster_spell(client)
            reason = ("cannot-cast" if spell is None else
                      self.cone_pack_hopeless(client, fighters, spell))
            shot = (self.best_cone_shot(
                client, [entry for entry in fighters
                         if entry[0] <= self.CONE_MAX_RANGE],
                fight_ids, min_covered=2) if not reason else None)
            self._pack_split_reason = reason or ("" if shot else "no-shot")
            return ("cone" if shot else ""), spell, shot
        if self.lesson_splits(client, fighters):
            self._pack_split_reason = "lesson-split"
            return "", None, None
        if any(self.out_of_league(client, entry[3]) for entry in fighters):
            self._pack_split_reason = "out-of-league"
            return "", None, None
        shot = None
        reason = (self.cone_pack_hopeless(client, fighters, spell)
                  if spell is not None else "no-cone")
        if not reason and not self.offensive_spell_affordable(client, spell):
            reason = "low-sp"
        if not reason:
            shot = self.best_cone_shot(
                client, [entry for entry in fighters
                         if entry[0] <= self.CONE_MAX_RANGE],
                fight_ids, min_covered=2, adds_first=True)
            if shot is None:
                reason = "no-shot"
            elif not self.cone_outpaces_weapon(client, spell, shot):
                reason = "weapon-faster"
        if not reason:
            return "cone", spell, shot
        return self._weapon_plan(client, fighters, reason), None, None

    async def attack_now(self, client: AtrinikClient, fighters: list,
                         fight_ids: set[int], *, step=None,
                         min_covered: int = 1) -> str:
        """The one attack decision, for the farm's tick and every walk's
        defence, carried out for the cone (attack_plan).

        "cast": her cone went. "hold": it goes as soon as her timer
        allows; combat is off until then. "melee": her weapon's fight, the
        caller's to swing (a pack: pack_add_first). "": the caller splits
        the pack. A fielded caster's or spell-only training's pack keeps
        its own rules (pack_cast, ``min_covered``; between casts
        cone_pack_hold, by ``step``)."""
        if len(fighters) >= 2 and not self.graded_build(client):
            if await self.pack_cast(client, fighters, fight_ids,
                                    min_covered=min_covered):
                return "cast"
            return ("hold" if await self.cone_pack_hold(client, fighters, step)
                    else "")
        mode, spell, shot = self.attack_plan(client, fighters, fight_ids)
        if mode == "cone":
            now = time.monotonic()
            if not self.cast_timer_ready(client, now):
                mode = "hold"
                await self._hold_for_cone(client, now)
            elif await self._send_shot(client, spell, shot, len(fighters)):
                mode = "cast"
            else:
                # Unselectable: no cone this tick.
                mode = ("melee" if len(fighters) == 1 else
                        self._weapon_plan(client, fighters, "unselectable"))
        if mode and self.graded_build(client):
            self._pack_mode = (time.time(), mode, len(fighters))
        return mode

    async def _hold_for_cone(self, client: AtrinikClient, now: float) -> None:
        """Her timer runs: combat off until the cone goes, or her own swing
        would take the timer and the server drop the cast
        (cast_timer_ready). As a fielded caster holds
        (hold_caster_combat_off): a hit's retarget is answered at once and
        a heal does not turn combat back on. Her own swing's combat order
        (melee_intended) yields to the cone: the guard would otherwise
        stand aside for it. The hold lapses CASTER_HOLD_SECONDS after the
        last renewal."""
        _set_client(client, "combat_on_requested_at", 0.0)
        self._melee_fallback_at = float("-inf")
        await self.hold_caster_combat_off(client, now)

    async def _send_shot(self, client: AtrinikClient, spell: Item,
                         shot: ConeShot, size: int) -> bool:
        """Cast this cone at a fight of ``size`` and engage its target;
        False when the target cannot be selected."""
        if not await self.send_cone_cast(client, spell, shot):
            return False
        self.remember_engagement(client, shot.x, shot.y, shot.target_id)
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            stats = client.state.stats
            recorder(
                "farm-pack-cast" if size > 1 else "lone-cast",
                f"target={shot.target_id} covered={len(shot.covered)} "
                f"hits={shot.hits} distance={shot.distance} ring={shot.ring} "
                f"aligned={int(shot.aligned)} pack={size} "
                f"hp={stats.get('hp', 0)}/{stats.get('maxhp', 0)} "
                f"sp={stats.get('sp', 0)}")
        return True

    async def cone_pack_cast(self, client: AtrinikClient, pack: list,
                             spell: Item, fight_ids: set[int], *,
                             min_covered: int = 1) -> bool:
        """A fielded cone caster's cast at a pack of two or more.

        Unless the pack is hopeless (cone_pack_hopeless), she draws on the
        mana crystal when the cast is not affordable, then, once the server
        takes a cast (cast_timer_ready), casts the shot worth the most
        (best_cone_shot: any pack member within the cone's reach as the
        target, no bystander woken, at least ``min_covered`` fighters
        covered). True when she cast or drew. False
        otherwise, with _pack_split_reason saying why the pack should be
        split; "" means she waits for her timer (cone_pack_hold).
        """
        reason = self.cone_pack_hopeless(client, pack, spell)
        if reason:
            self._pack_split_reason = reason
            return False
        now = time.monotonic()
        if not self.offensive_spell_affordable(client, spell):
            # Not hopeless, so the crystal holds a charge.
            if await self.draw_mana_crystal(client):
                self._last_action = now
                return True
            return False
        if not self.cast_timer_ready(client, now):
            return False
        candidates = [entry for entry in pack
                      if entry[0] <= self.CONE_MAX_RANGE]
        shot = self.best_cone_shot(client, candidates, fight_ids,
                                   min_covered=min_covered)
        if shot is None:
            self._pack_split_reason = "no-shot"
            return False
        if not await self._send_shot(client, spell, shot, len(pack)):
            self._pack_split_reason = "unselectable"
            return False
        return True

    async def cone_pack_hold(self, client: AtrinikClient, pack: list,
                             step=None) -> bool:
        """Between a fielded cone caster's pack casts: step back once from
        an adjacent pack member (the farm retreat's step, or ``step``, a
        coroutine function of the client: a walk's own retreat step, as the
        farm's knows only the farm map), so the pack stays at the cone's
        one to two tiles without melee contact, and otherwise hold her
        square. False when the pack is to be split (_pack_split_reason) or
        the cone rules do not apply."""
        if self._pack_split_reason or self.cone_caster_spell(client) is None:
            return False
        if any(entry[0] <= 1 for entry in pack):
            await (step or self.low_health_retreat)(client)
        self._last_action = time.monotonic()
        return True

    async def cone_stand(self, client: AtrinikClient, candidates,
                         kind: str, ratio: float) -> bool:
        """A cornered breakout or pursued stand, on any build: the cone
        (pack_cone_spell) at the best of ``candidates`` (the attackers
        beside her, entries ending in view x, y, object) instead of the
        sword, a bystander or not: an authored caster's cone first, as the
        sword's breakout fights one first. Between casts she holds, combat
        off. True when she cast, drew on her crystal or holds; False when
        she cannot cast (no SP and, for a fielded caster, no crystal
        charge), no cone reaches any of them, or her weapon outpaces it,
        before she holds: then the sword rules apply."""
        spell = self.pack_cone_spell(client)
        graded = self.graded_build(client)
        if spell is None or not candidates:
            return False
        m = client.state.map
        fight_ids = {obj.target_id for _, _, obj in m.targets(friendly=False)}
        casters = [entry for entry in candidates
                   if not self.caster_rank(client, entry[-1])]
        shot = ((self.best_cone_shot(client, casters, fight_ids,
                                     bystanders=True) if casters else None) or
                self.best_cone_shot(client, candidates, fight_ids,
                                    bystanders=True))
        if shot is None or (graded and not self.cone_outpaces_weapon(
                client, spell, shot)):
            return False
        now = time.monotonic()
        if not self.offensive_spell_affordable(client, spell):
            if graded or not ManaCrystal.has_charge(client):
                return False
            await self.draw_mana_crystal(client)
            self._last_action = now
            return True
        if not self.cast_timer_ready(client, now):
            if graded:
                await self._hold_for_cone(client, now)
            elif getattr(client.state, "combat", False):
                await client.set_combat(False)
            self._last_action = now
            return True
        if not await self.send_cone_cast(client, spell, shot):
            return False
        self.remember_engagement(client, shot.x, shot.y, shot.target_id)
        if self._cornered_breakout_target:
            self._cornered_breakout_target = shot.target_id
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder(f"{kind}-cast",
                     f"target={shot.target_id} covered={len(shot.covered)} "
                     f"hits={shot.hits} ring={shot.ring} hp={ratio:.0%} "
                     f"sp={client.state.stats.get('sp', 0)}")
        return True

    def _note_melee_fallback(self, client: AtrinikClient, now: float) -> None:
        """A breakout or stand turns to the sword: the caster combat guard
        stands aside (MELEE_FALLBACK_SECONDS) and its hold ends, before the
        combat-on is sent, so the server's answer is not turned off."""
        self._melee_fallback_at = now
        _set_client(client, "caster_combat_hold_until", 0.0)

    def _stand_targets(self, client: AtrinikClient, visible_threats) -> list:
        """The attackers beside her a cone stand may aim at ((x, y, object),
        from low_health_retreat's visible threats): neither set aside nor
        authored-peaceful, as for the sword's stand."""
        m = client.state.map
        cx, cy = m.width // 2, m.height // 2
        return [
            (x, y, obj) for x, y, obj in visible_threats
            if max(abs(x - cx), abs(y - cy)) <= 1 and
            not target_set_aside(client.state, obj.target_id) and
            not self.ignore_unrequested_peaceful(client, obj)]

    def cone_fighting(self, client: AtrinikClient, threats, active,
                      hostile_contact: bool) -> bool:
        """Whether a fielded cone caster fights back rather than top up her
        health (threats: (distance, x, y, object); active: the tick's
        active-threat test).

        A heal fired like a spell and a cast share her action timer, so
        above the flee line each top-up would cost a cast. So she skips it
        while she can cast (or draw on her crystal for a cast), her heal
        is one fired on that timer, and a cast will follow: with two or more
        active threats within 4 tiles a pack she does not split
        (cone_pack_hopeless) with a shot worth casting (best_cone_shot);
        otherwise an active threat within CONE_MAX_RANGE she fights, as the
        tick chooses one (her engaged target when she has one; else one
        hitting her, one within 3 tiles or one the farm hunts; never one set
        aside as a pull or out of league), with a shot (finisher_cone_shot).
        The flee line's heal or retreat still comes first. While a storm
        pull wakes or gathers its group (storm_holding) no cast follows yet,
        so she tops up.
        """
        spell = self.cone_caster_spell(client)
        if spell is None or self.storm_holding() or not (
                self.offensive_spell_affordable(client, spell) or
                ManaCrystal.has_charge(client)):
            return False
        heal = self.safety._usable_heal(client)
        if heal is not None and heal.item_type not in TIMED_HEAL_TYPES:
            return False
        fighters = [entry for entry in threats
                    if entry[0] <= self.CONE_MAX_RANGE and active(entry)]
        if fighters and self.heal_first(client, fighters):
            # Top up first (the tick heals to heal_first's share).
            return False
        if len(fighters) >= 2:
            if self.cone_pack_hopeless(client, fighters, spell):
                return False
            fight_ids = {entry[3].target_id for entry in threats
                         if active(entry)}
            return self.best_cone_shot(client, fighters, fight_ids) is not None
        engaged_id = self._engaged_target[0] if self._engaged_target else 0

        def fought(distance: int, obj) -> bool:
            if engaged_id:
                return obj.target_id == engaged_id
            return bool(
                hostile_contact or distance <= 3 or
                self.target_pattern is None or
                self.target_pattern.search(map_object_semantic(client, obj)))

        return any(
            fought(distance, obj) and
            not self.pulled_aside(client, obj, distance) and
            not self.out_of_league_idle(client, obj, hostile_contact) and
            self.finisher_cone_shot(client, x, y, obj.target_id) is not None
            for distance, x, y, obj in fighters)

    # -- Storm pulls (COMBAT.md, "Storm pull planner") ---------------------

    def storm_spell(self, client: AtrinikClient) -> Item | None:
        """The cone a storm pull casts, or None when the planner does not
        apply: it needs a fielded cone caster who can cast
        (cone_caster_spell), an aggressive farm and the residents' health
        from her circuit (resident_hp)."""
        if self.neutral_targets or not self.resident_hp:
            return None
        return self.cone_caster_spell(client)

    @staticmethod
    def storm_level(client: AtrinikClient) -> int:
        """Her Wizardry level."""
        return max((int(item.extra.get("level", 0) or 0)
                    for item in client.state.inventory
                    if item.item_type == c.TYPE_SKILL and
                    item.name.casefold() == "wizardry spells"), default=0)

    @classmethod
    def storm_hit(cls, client: AtrinikClient) -> float:
        """Her cone's mean damage a hit at her Wizardry level."""
        return cone_hit_damage(cls.storm_level(client))

    def storm_budget(self, client: AtrinikClient, spell: Item) -> int:
        """The casts her SP beyond the healing reserve and her crystal's
        charge pay together (a draw refills her SP for more casts)."""
        cost = max(1, int(spell.extra.get("cost", 0) or 0))
        spare = max(0, self._sync_offensive_spell_budget(client) -
                    self.healing_mana_reserve(client))
        return (spare + max(0, ManaCrystal.known_charge(client) or 0)) // cost

    def storm_need(self, client: AtrinikClient, members, *,
                   spare: bool = True) -> int:
        """The casts a gathered group needs (storm_casts_needed, plus
        STORM_SPARE_CASTS with ``spare``). ``members`` are (health, kind):
        each kind's authored protection against the cone's element cuts
        the damage its hits take (cone_hit_damage), counted as that much
        more health at the unprotected hit."""
        level = self.storm_level(client)
        hit = cone_hit_damage(level)
        element = cone_element(self.combat_spell)
        protections = authored_cone_protections()
        healths = []
        for health, kind in members:
            protection = protections.get(
                str(kind).casefold().strip(), {}).get(element, 0)
            if protection >= 100:
                healths.append(10 ** 6)
                continue
            healths.append(health * hit / max(
                1e-9, cone_hit_damage(level, protection)))
        return (storm_casts_needed(healths, hit) +
                (self.STORM_SPARE_CASTS if spare else 0))

    def storm_kind(self, client: AtrinikClient, obj) -> str:
        """A visible monster's resident kind: the most specific kind of
        resident_hp that names it, else its own name."""
        semantic = map_object_semantic(client, obj).casefold()
        return max((kind for kind in self.resident_hp
                    if _same_semantic_identity(kind, semantic)),
                   key=len, default=str(obj.name).casefold())

    def storm_immune(self, client: AtrinikClient, obj) -> bool:
        """Whether her cone cannot hurt this monster anywhere: the content
        makes its kind immune to the cone's element
        (authored_cone_immunities), or her own casts found it immune
        (_cone_futile_ids, from _settle_cone_effect). A storm pull never
        gathers one: no cast of hers would kill it."""
        if self._cone_futile_ids.get(obj.target_id, 0.0) > time.monotonic():
            return True
        element = cone_element(self.combat_spell)
        immunities = authored_cone_immunities()
        return bool(element) and any(
            element in immunities.get(name.casefold().strip(), ())
            for name in (obj.name, map_object_visual_name(client, obj))
            if name)

    def resident_health(self, client: AtrinikClient, obj) -> int:
        """A visible monster's health left: the authored maximum of the
        toughest resident kind that names it (resident_hp; the toughest
        resident's for a kind the map does not list) times its health
        bar."""
        semantic = map_object_semantic(client, obj).casefold()
        hp = max((value for kind, value in self.resident_hp.items()
                  if _same_semantic_identity(kind, semantic)),
                 default=max(self.resident_hp.values()))
        share = min(100, int(getattr(obj, "target_hp", 0) or 100))
        return max(1, hp * share // 100)

    def patrol_swept(self) -> bool:
        """Whether she stood on every patrol square since something she
        farms was last in view (restart_sweep), or went round them all twice
        and reached no other: a square with no way to it, or never her turn, holds
        up no sweep. Twice, since the first round passes over the ones she
        walks to through kept-out squares (press_on)."""
        return bool(self.patrol) and (
            self._patrol_index - self._sweep_from >= 2 * len(self.patrol) or
            all((int(x), int(y)) in self.patrol_seen for x, y in self.patrol))

    def note_patrol_square(self, square) -> None:
        """She stood on (or held beside) a patrol square. One new to this
        sweep starts the two rounds over: it may open others."""
        square = (int(square[0]), int(square[1]))
        if square not in self.patrol_seen:
            self.patrol_seen.add(square)
            self._sweep_from = self._patrol_index

    def restart_sweep(self) -> None:
        """Something she farms is in view, or she comes to the map anew."""
        self.patrol_seen.clear()
        self._sweep_from = self._patrol_index

    def turn_patrol_skip(self, client: AtrinikClient,
                         goal: tuple[int, int]) -> bool:
        """Whether the patrol passes its next square ``goal`` for now: an
        in-turn square (turn_squares) that is not her turn yet.

        It lies inside one neighbour's reach, so she goes there only with
        that neighbour's spawn square in view when she sets out (nothing
        shows her whether it is down otherwise; the plan puts the
        neighbour's own pull square before this one) and no two creatures in
        view reaching the square: one alone is the pull itself, or the
        neighbour back up.
        """
        goal = (int(goal[0]), int(goal[1]))
        if goal not in self.turn_squares:
            return False
        m = client.state.map
        near = self.turn_squares[goal]
        if near is not None and self._turn_open != goal and (
                abs(near[0] - m.world_x) > m.width // 2 or
                abs(near[1] - m.world_y) > m.height // 2):
            return True
        reaching = {
            obj.target_id for x, y, obj in m.targets(friendly=False)
            if max(abs(m.world_x + x - m.width // 2 - goal[0]),
                   abs(m.world_y + y - m.height // 2 - goal[1])) <=
            self.detection_radius(client, obj)}
        return len(reaching) > 1

    def storm_patrol_skip(self, client: AtrinikClient,
                          goal: tuple[int, int]) -> bool:
        """Whether the patrol passes its next square ``goal``: a storm
        group's square (storm_groups) whose gathered kill her SP and crystal
        cannot pay now (storm_need against storm_budget), with a kind out
        of her league (out_of_league: it out-healed her lately), or any
        while she casts no cone (dry).

        Passing one she records storm-pull-skip with its reason
        (``budget``, ``out-of-league``, ``no-cone``); stepping toward one
        she can pull,
        storm-pull-plan (note_storm_plan). Each names the square, the
        group's size, the casts it needs, her budget, the most of its
        toughest kind she could gather on it (``cap``, 2 to
        PACK_CAST_MAX_PACK; 0 for none) and its kinds, and is recorded once
        until that square's verdict changes: an unreachable square the
        patrol cycles past records nothing more.
        """
        group = self.storm_groups.get(goal)
        self._storm_goal = None
        if not group:
            return False
        names = "+".join(sorted({member[2] for member in group}))
        spell = self.storm_spell(client)
        if spell is None:
            # Not a cone caster's farm now (dry): the square would walk her
            # into the whole group's radii.
            self._note_storm_patrol(
                client, goal, "storm-pull-skip",
                f"goal={goal[0]},{goal[1]} group={len(group)} "
                f"kinds={names} reason=no-cone")
            return True
        healths = [member[3] for member in group]
        need = self.storm_need(client, [(member[3], member[2])
                                        for member in group])
        budget = self.storm_budget(client, spell)
        now = time.monotonic()
        kinds = {self._kind_key(member[2]) for member in group}
        reason = (
            "out-of-league" if any(
                until > now and self._kind_key(kind) in kinds
                for kind, until in (getattr(
                    client, "out_of_league_kinds", None) or {}).items()) else
            "budget" if need > budget else "")
        skip = bool(reason)
        self._storm_goal = None if skip else goal
        cap = storm_group_cap(
            max(healths), budget, self.storm_hit(client),
            self.STORM_SPARE_CASTS, self.PACK_CAST_MAX_PACK)
        self._storm_plan = (goal, (
            f"goal={goal[0]},{goal[1]} group={len(group)} need={need} "
            f"budget={budget} cap={cap} kinds={names}"))
        if skip:
            self._note_storm_patrol(
                client, goal, "storm-pull-skip",
                f"{self._storm_plan[1]} reason={reason}")
        return skip

    def note_storm_plan(self, client: AtrinikClient,
                        goal: tuple[int, int]) -> None:
        """She steps toward ``goal``: storm-pull-plan, when it is the storm
        group square storm_patrol_skip let her pull."""
        plan = self._storm_plan
        if plan is not None and plan[0] == goal and self._storm_goal == goal:
            self._note_storm_patrol(client, goal, "storm-pull-plan", plan[1])

    def _note_storm_patrol(self, client: AtrinikClient,
                           goal: tuple[int, int], action: str,
                           detail: str) -> None:
        _, marked, reason = detail.rpartition(" reason=")
        verdict = f"{action} {reason if marked else ''}"
        if self._storm_notes.get(goal) == verdict:
            return
        self._storm_notes[goal] = verdict
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder(action, detail)

    def note_storm_chasers(self, client: AtrinikClient, threats,
                           now: float) -> list:
        """Remember who chases her; return those in view (threat entries).

        A monster notices her within its sensing range (its detection
        radius here), on one of its own moves, and then chases her: it
        keeps her as its enemy until it dies or she has been
        MAX_AGGRO_RANGE (Euclidean, as the server measures) or more away
        for MAX_AGGRO_TIME of its moves. It has no threat table and losing
        sight of her does not end it. So a monster within its detection
        radius is watched (_storm_seen: its square, distance and whether it
        would sense her there, _storm_senses), and is a chaser once it has
        left that square (if it would not sense her, only by coming
        nearer: the graph's sight counts every blocking tile, the server's
        only those that block view), stands beside her or is her engaged
        target. A chaser stays one while in view and nearer than
        that, and is forgotten after storm_forget out of view or that far
        away, or at once when it is gone from view within
        STORM_KILL_TILES of her just after "You killed" (killed: one only
        hidden, behind a corner, stays); a candidate when it is out of view
        or out of its radius again.
        """
        m = client.state.map
        cx, cy = m.width // 2, m.height // 2
        engaged = self._engaged_target[0] if self._engaged_target else 0
        visible = {entry[3].target_id: entry for entry in threats}
        for distance, x, y, obj in threats:
            target_id = obj.target_id
            if (target_id in self._storm_chasers or
                    self.authored_peaceful(client, obj)):
                continue
            square = (m.world_x + x - cx, m.world_y + y - cy)
            first = self._storm_seen.get(target_id)
            if first is None:
                if distance > self.detection_radius(client, obj):
                    continue
                self._storm_seen[target_id] = first = (
                    square, distance, self._storm_senses(client, square, obj))
            moved = first[0] != square and (first[2] or distance < first[1])
            if moved or distance <= 1 or target_id == engaged:
                self._storm_seen.pop(target_id, None)
                self._storm_chasers[target_id] = now
                self._storm_forget[target_id] = self.storm_forget(
                    client, obj)
        for target_id, (first_square, first_distance, _) in list(
                self._storm_seen.items()):
            entry = visible.get(target_id)
            if (entry is None or
                    entry[0] > self.detection_radius(client, entry[3])):
                self._storm_seen.pop(target_id, None)
                continue
            # Whether it would sense her where she stands now.
            self._storm_seen[target_id] = (
                first_square, first_distance, self._storm_senses(
                    client, (m.world_x + entry[1] - cx,
                             m.world_y + entry[2] - cy), entry[3]))
        chasers = []
        for target_id, seen in list(self._storm_chasers.items()):
            entry = visible.get(target_id)
            forget = self._storm_forget.get(
                target_id, self.STORM_CHASER_SECONDS)
            if entry is None:
                if (now - seen > forget or
                        (self._storm_reach.get(target_id, 99) <=
                         self.STORM_KILL_TILES and
                         recent_player_kill(client))):
                    self._forget_storm_chaser(target_id)
                continue
            self._storm_reach[target_id] = entry[0]
            self._storm_health[target_id] = self.resident_health(
                client, entry[3])
            dx, dy = entry[1] - cx, entry[2] - cy
            if math.isqrt(dx * dx + dy * dy) >= MAX_AGGRO_RANGE:
                far = self._storm_far_since.setdefault(target_id, now)
                if now - far > forget:
                    self._forget_storm_chaser(target_id)
                    continue
            else:
                self._storm_far_since.pop(target_id, None)
                self._storm_chasers[target_id] = now
            chasers.append(entry)
        return chasers

    def _forget_storm_chaser(self, target_id: int) -> None:
        for store in (self._storm_chasers, self._storm_far_since,
                      self._storm_reach, self._storm_forget,
                      self._storm_health):
            store.pop(target_id, None)

    def storm_forget(self, client: AtrinikClient, obj) -> float:
        """How long a chaser of this kind keeps chasing with her out of its
        reach: the server drops her on its MAX_AGGRO_TIME + 1st chase move
        9 tiles or more away, and it chases at four times its arch speed a
        server tick (resident_speed; the slowest resident's for a kind the
        map does not list). Never less than STORM_CHASER_SECONDS."""
        speed = self.resident_speed.get(
            self.storm_kind(client, obj),
            min(self.resident_speed.values(), default=0.0))
        if speed <= 0:
            return self.STORM_CHASER_SECONDS
        return max(self.STORM_CHASER_SECONDS,
                   (MAX_AGGRO_TIME + 1) * SERVER_TICK_SECONDS / (4 * speed))

    def _storm_senses(self, client: AtrinikClient, square: tuple[int, int],
                      obj) -> bool:
        """Whether the monster on world ``square`` would sense her where
        she stands (senses: its detection radius as a Euclidean range, in
        sight on the farm map's authored walls)."""
        m = client.state.map
        node = self.map_node if (self.map_node is not None and
                                 self.map_node.path == m.path) else None
        return senses(node, square, (m.world_x, m.world_y),
                      self.detection_radius(client, obj))

    def storm_chaser(self, target_id: int) -> bool:
        """Whether this monster chases her in a storm pull (an active
        threat wherever it is)."""
        return target_id in self._storm_chasers

    async def storm_pull_tick(self, client: AtrinikClient, threats) -> bool:
        """A fielded cone caster's storm pull, before the pack rules.

        ``threats`` are the tick's (distance, view x, view y, object). A
        pull starts when two or more chasers come at her before her first
        cast at them: she gathers them (_storm_gather) and turns to cast
        once they are bunched in one cone (storm-pull-turn); after that
        she fights it (_storm_fight). Before that she waits briefly for a
        group to show it chases her, and wakes a storm group from its
        square (_storm_tag). The pull aborts (storm_pull_abort) when more
        chasers come than her SP and crystal pay or than a pack she casts at
        (PACK_CAST_MAX_PACK), or with an authored caster or an
        out-of-league kind among them; she then escapes (_storm_escape)
        until they give up, for at most STORM_ABORT_SECONDS. True when it
        took the tick.
        """
        spell = self.storm_spell(client)
        now = time.monotonic()
        self._storm_held = False
        abort = self._storm_abort
        escaping = bool(abort is not None and
                        abort[0] not in self.STORM_HANDBACK_REASONS and
                        now < abort[1])
        if spell is None and not escaping:
            # Not (or no longer: dry) a cone caster's farm. An escape goes
            # on dry: the chasers still chase her.
            self.storm_pull_abort(client, "dry")
            self._storm_abort = None
            self._storm_chasers.clear()
            self._storm_seen.clear()
            self._storm_far_since.clear()
            self._storm_reach.clear()
            self._storm_forget.clear()
            self._storm_health.clear()
            return False
        chasers = self.note_storm_chasers(client, threats, now)
        if not self._storm_chasers:
            if self._storm is not None:
                self._storm_done(client, now)
            self._storm_quiet_at = now
            self._storm_abort = None
            if not self._storm_seen:
                self._storm_tag_since = 0.0
                return False
            self._storm_held = await self._storm_tag(client, chasers, now)
            return self._storm_held
        abort = self._storm_abort
        if abort is not None:
            if abort[0] in self.STORM_HANDBACK_REASONS or now >= abort[1]:
                return False
            return await self._storm_escape(client, chasers, now)
        storm = self._storm
        if storm is None:
            if (self._last_cone_cast_at and
                    self._last_cone_cast_at >= self._storm_quiet_at):
                # A fight already under way: the pack rules go on.
                return False
            if len(chasers) < 2:
                self._storm_held = await self._storm_tag(
                    client, chasers, now)
                return self._storm_held
            storm = self._storm_begin(client, spell, chasers, now)
        reason = self._storm_abort_reason(client, spell, storm, chasers)
        if reason:
            self.storm_pull_abort(client, reason)
            return await self._storm_escape(client, chasers, now)
        storm.most = max(storm.most, len(self._storm_chasers))
        if not storm.turned_at and self._last_cone_cast_at > storm.started:
            # Another rule cast first (a breakout): the fight is on.
            storm.turned_at = self._last_cone_cast_at
        if storm.turned_at:
            return await self._storm_fight(client, spell, storm, chasers, now)
        return await self._storm_gather(client, spell, storm, chasers, now)

    def _storm_begin(self, client: AtrinikClient, spell: Item, chasers,
                     now: float) -> StormPull:
        """Start a storm pull at the chasers in view: storm-pull-gather."""
        m = client.state.map
        goal = self._storm_goal
        group = self.storm_groups.get(goal) if goal is not None else None
        if group is not None and max(
                abs(goal[0] - m.world_x),
                abs(goal[1] - m.world_y)) > self._storm_group_reach(group):
            goal, group = None, None
        count = len(self._storm_chasers)
        storm = StormPull(
            started=now, planned=len(group) if group else count,
            budget=self.storm_budget(client, spell),
            need=self.storm_need(client, self._storm_members(client,
                                                             chasers)),
            goal=goal, most=count,
            casts_at_start=self._cone_cast_count)
        self._storm = storm
        self._storm_step_dir = 0
        self._storm_tag_since = 0.0
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            kinds = "+".join(sorted({self.storm_kind(client, entry[3])
                                     for entry in chasers}))
            recorder("storm-pull-gather",
                     f"chasers={count} planned={storm.planned} "
                     f"need={storm.need} budget={storm.budget} "
                     f"kinds={kinds}" +
                     (f" goal={goal[0]},{goal[1]}" if goal else ""))
        return storm

    def _storm_abort_reason(self, client: AtrinikClient, spell: Item,
                            storm: StormPull, chasers) -> str:
        """Why the storm pull must stop, or "": more chasers than a pack
        she casts at ("joined"), an authored caster or an out-of-league
        kind, one her cone cannot hurt ("futile", storm_immune), or chasers
        her SP and crystal do not pay (storm_need against
        storm_budget): before she turns, with a spare cast ("budget", or
        "joined" with more than planned); after it, their health left
        without the spare, so a fight she can no longer pay for (heals spent
        her SP, the cones covered fewer than planned) is fled rather than
        handed to the pack rules. More than planned that she can pay become
        the plan."""
        count = len(self._storm_chasers)
        if count > self.PACK_CAST_MAX_PACK:
            return "joined"
        for entry in chasers:
            if self.authored_caster(client, entry[3]):
                return "caster"
            if self.out_of_league(client, entry[3]):
                return "out-of-league"
            if self.storm_immune(client, entry[3]):
                return "futile"
        joined = count > storm.planned
        turned = bool(storm.turned_at or
                      self._last_cone_cast_at > storm.started)
        members = self._storm_members(client, chasers)
        seen = {entry[3].target_id for entry in chasers}
        members += [(self._storm_health.get(
            target_id, max(self.resident_hp.values())), "")
            for target_id in self._storm_chasers if target_id not in seen]
        if self.storm_need(client, members, spare=not turned) > \
                self.storm_budget(client, spell):
            return "joined" if joined else "budget"
        storm.planned = max(storm.planned, count)
        return ""

    async def _storm_unpaid(self, client: AtrinikClient, chasers,
                            now: float) -> bool:
        """A storm cast that did not go: out of SP with no crystal charge,
        the pull ends as unpaid ("budget") and she escapes; a target that
        could not be selected leaves the tick to the pack rules."""
        spell = self.storm_spell(client)
        if spell is not None and (
                self.offensive_spell_affordable(client, spell) or
                ManaCrystal.has_charge(client)):
            return False
        self.storm_pull_abort(client, "budget")
        return await self._storm_escape(client, chasers, now)

    def _storm_members(self, client: AtrinikClient, chasers) -> list:
        """The chasers in view as storm_need's (health left, kind)."""
        return [(self.resident_health(client, entry[3]),
                 self.storm_kind(client, entry[3])) for entry in chasers]

    async def _storm_escape(self, client: AtrinikClient, chasers,
                            now: float) -> bool:
        """After an abort she does not engage the chasers: she flees in a
        straight line (_storm_step, never within 2 tiles of one and waking
        nobody else), faster than they follow, so they fall
        MAX_AGGRO_RANGE behind long enough to drop her. With them all out
        of view she keeps on in the same direction while she can. With no
        step and one beside her the farm retreat takes the tick
        (low_health_retreat: its step, or its breakout); with none beside
        her she holds."""
        fight_ids = {entry[3].target_id for entry in chasers}
        if not chasers:
            await self._storm_keep_going(client, now)
        elif (not await self._storm_step(client, chasers, fight_ids, now,
                                         flee=True) and
              any(entry[0] <= 1 for entry in chasers)):
            # One beside her and no flee step: the farm retreat (its step
            # or its breakout with her cone or her weapon) beats standing
            # to be hit.
            await self.low_health_retreat(client)
        self._last_action = now
        return True

    async def _storm_keep_going(self, client: AtrinikClient,
                                now: float) -> bool:
        """One more flee step in the last step's direction, when that
        square is walkable, empty, on the farm map and wakes nobody
        (retreat_hazards): storm-pull-flee."""
        direction = self._storm_step_dir
        if not direction:
            return False
        if self._kite_step_pending(client, self.STORM_STEP_ID, now):
            return True
        m = client.state.map
        cx, cy = m.width // 2, m.height // 2
        dx, dy = c.DIRECTION_DELTAS[direction]
        world_x, world_y = m.world_x + dx, m.world_y + dy
        node = self._current_map_node(client)
        tile = m.tiles.get((cx + dx, cy + dy))
        if (not self.within_farm_map(client, cx + dx, cy + dy) or
                (m.path, world_x, world_y) in self._kite_blocked or
                (node is not None and (
                    not node.walkable(world_x, world_y) or
                    (world_x, world_y) in node.occupied)) or
                (tile is not None and tile.targets) or
                any(max(abs(hx - cx - dx), abs(hy - cy - dy)) <= radius
                    for hx, hy, radius in self.retreat_hazards(
                        client, set()))):
            return False
        await client.clear_actions()
        await client.move(direction, run=False)
        self._kite_step_attempt = (
            m.path, m.world_x, m.world_y, world_x, world_y, now,
            self.STORM_STEP_ID)
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("storm-pull-flee", f"step={world_x},{world_y} chasers=0")
        return True

    def storm_pull_abort(self, client: AtrinikClient, reason: str) -> None:
        """Stop the storm pull in progress (storm-pull-abort with the
        reason). After STORM_HANDBACK_REASONS (below the flee line, no cone
        to cast, dry) the usual rules decide at once; after the others she
        escapes (_storm_escape) and tops up rather than fights on
        (cone_pack_hopeless) for at most STORM_ABORT_SECONDS. No new pull
        starts until nobody chases her."""
        storm = self._storm
        if storm is None:
            return
        self._storm = None
        self._storm_abort = (
            reason, time.monotonic() + self.STORM_ABORT_SECONDS)
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            stats = client.state.stats
            recorder("storm-pull-abort",
                     f"reason={reason} chasers={len(self._storm_chasers)} "
                     f"planned={storm.planned} "
                     f"turned={int(bool(storm.turned_at))} "
                     f"hp={stats.get('hp', 0)}/{stats.get('maxhp', 0)} "
                     f"sp={stats.get('sp', 0)}")

    def _storm_done(self, client: AtrinikClient, now: float) -> None:
        """Nobody chases her any more: storm-pull-done."""
        storm = self._storm
        self._storm = None
        if storm is None:
            return
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("storm-pull-done",
                     f"chasers={storm.most} "
                     f"casts={self._cone_cast_count - storm.casts_at_start} "
                     f"seconds={now - storm.started:.0f}")

    async def _storm_gather(self, client: AtrinikClient, spell: Item,
                            storm: StormPull, chasers, now: float) -> bool:
        """Gather the chasers into one cone, then turn and cast.

        She turns (_storm_turn) once one cone covers every chaser in view
        and they are bunched at ring STORM_TURN_RING or nearer, or one is
        beside her; or after STORM_GATHER_SECONDS with the best cone
        there is. While they come at her from one side (one_wedge) and
        none is beside her, she holds and lets them close. Otherwise she
        steps away (_storm_step), being faster, so they follow her from one
        side; with no step she turns at once. With one chaser left in view
        the usual rules fight it.
        """
        if len(chasers) < 2:
            return False
        m = client.state.map
        cx, cy = m.width // 2, m.height // 2
        fight_ids = {entry[3].target_id for entry in chasers}
        reach = [entry for entry in chasers if entry[0] <= self.CONE_MAX_RANGE]
        shot = self.best_cone_shot(client, reach, fight_ids) if reach else None
        adjacent = any(entry[0] <= 1 for entry in chasers)
        everyone = bool(shot is not None and
                        len(shot.covered) == len(chasers))
        bunched = bool(everyone and shot.hits >= len(chasers) * CONE_RING_HITS[
            self.STORM_TURN_RING - 1])
        late = now - storm.started >= self.STORM_GATHER_SECONDS
        if shot is not None and (late or (everyone and (bunched or adjacent))):
            return await self._storm_turn(client, spell, storm, shot,
                                          chasers, now)
        if late:
            # Nothing to cast at after the whole gather: the usual rules,
            # as a fight (one beside her: no cone wakes nobody) or for good.
            if adjacent:
                storm.turned_at = now
            else:
                self.storm_pull_abort(client, "stalled")
            return False
        if not adjacent and one_wedge(
                [(entry[1] - cx, entry[2] - cy) for entry in chasers]):
            # They come at her from one side: let them close.
            self._last_action = now
            self._storm_held = True
            return True
        if await self._storm_counted_step(client, storm, chasers, fight_ids,
                                          now):
            self._storm_held = True
            return True
        if shot is not None:
            return await self._storm_turn(client, spell, storm, shot,
                                          chasers, now)
        if adjacent:
            return False
        self._last_action = now
        self._storm_held = True
        return True

    async def _storm_cast(self, client: AtrinikClient, spell: Item,
                          shot: ConeShot, now: float) -> bool | None:
        """Cast ``shot``'s cone. Short of SP she draws on a charged crystal
        first; while her timer runs she holds. True when she cast (then
        engaged with its target), None when she drew or holds, False when
        she can neither cast nor draw or the target cannot be selected."""
        if not self.offensive_spell_affordable(client, spell):
            if (ManaCrystal.has_charge(client) and
                    await self.draw_mana_crystal(client)):
                self._last_action = now
                return None
            return False
        if not self.cast_timer_ready(client, now):
            self._last_action = now
            return None
        if not await self.send_cone_cast(client, spell, shot):
            return False
        self.remember_engagement(client, shot.x, shot.y, shot.target_id)
        return True

    async def _storm_turn(self, client: AtrinikClient, spell: Item,
                          storm: StormPull, shot: ConeShot, chasers,
                          now: float) -> bool:
        """Turn and cast the gathered group's cone (_storm_cast):
        storm-pull-turn. False when she can neither cast nor draw."""
        cast = await self._storm_cast(client, spell, shot, now)
        if cast is False:
            return await self._storm_unpaid(client, chasers, now)
        if not cast:
            return True
        storm.turned_at = now
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("storm-pull-turn",
                     f"target={shot.target_id} "
                     f"covered={len(shot.covered)}/{len(chasers)} "
                     f"hits={shot.hits} ring={shot.ring} "
                     f"aligned={int(shot.aligned)} "
                     f"gathered={now - storm.started:.1f}s "
                     f"steps={storm.steps}")
        return True

    async def _storm_fight(self, client: AtrinikClient, spell: Item,
                           storm: StormPull, chasers, now: float) -> bool:
        """After the turn, while two or more chasers are in view.

        Whenever the server takes a cast she casts the cone worth the most
        (best_cone_shot, as a pack cast: storm-pull-cast). Between casts
        she steps away (_storm_step) from one beside her, or to bring them
        back into one cone, and otherwise holds while they close. The pack
        rules decide instead with one chaser left in view, when she can
        neither cast nor draw, and when no cone is worth casting with one
        beside her.
        """
        if len(chasers) < 2:
            return False
        m = client.state.map
        cx, cy = m.width // 2, m.height // 2
        fight_ids = {entry[3].target_id for entry in chasers}
        reach = [entry for entry in chasers if entry[0] <= self.CONE_MAX_RANGE]
        shot = self.best_cone_shot(client, reach, fight_ids) if reach else None
        adjacent = any(entry[0] <= 1 for entry in chasers)
        if shot is not None and self.cast_timer_ready(client, now):
            cast = await self._storm_cast(client, spell, shot, now)
            if cast is False:
                return await self._storm_unpaid(client, chasers, now)
            recorder = getattr(client, "record_action", None)
            if cast and recorder is not None:
                recorder("storm-pull-cast",
                         f"target={shot.target_id} "
                         f"covered={len(shot.covered)}/{len(chasers)} "
                         f"hits={shot.hits} ring={shot.ring} "
                         f"aligned={int(shot.aligned)}")
            return True
        if shot is None and (adjacent or now - max(
                storm.turned_at, self._last_cone_cast_at) >=
                self.STORM_GATHER_SECONDS):
            if not adjacent:
                # No cone to cast for as long as a gather may take: the
                # chasers do not come (a wall, a pen). The usual rules.
                self.storm_pull_abort(client, "stalled")
            return False
        if adjacent or not one_wedge(
                [(entry[1] - cx, entry[2] - cy) for entry in chasers]):
            if await self._storm_counted_step(client, storm, chasers,
                                              fight_ids, now):
                return True
        self._last_action = now
        return True

    async def _storm_counted_step(self, client: AtrinikClient,
                                  storm: StormPull, chasers,
                                  fight_ids: set[int], now: float) -> bool:
        """_storm_step, counting a step sent (not one still in flight) in
        the pull's ``steps``."""
        attempt = self._kite_step_attempt
        if not await self._storm_step(client, chasers, fight_ids, now):
            return False
        if self._kite_step_attempt is not attempt:
            storm.steps += 1
        return True

    def storm_holding(self) -> bool:
        """Whether the storm pull's last tick held or stepped to wake or
        gather its group, so no cast follows at once."""
        return self._storm_held

    def _storm_group_reach(self, group) -> int:
        """How close to a storm group's square she wakes it from: at least
        STORM_TAG_TILES, or the widest radius of its members (a member with
        a radius of 5 notices her 5 tiles out)."""
        members = {(x, y) for x, y, _, _ in group}
        return max([self.STORM_TAG_TILES] + [
            radius for x, y, radius in self.resident_spawns
            if (x, y) in members])

    async def _storm_step(self, client: AtrinikClient, chasers,
                          fight_ids: set[int], now: float, *,
                          flee: bool = False) -> bool:
        """One gather step (storm-pull-step), or with ``flee`` one step of
        an aborted pull's escape (storm-pull-flee).

        A walkable, empty square of the farm map that wakes nobody else
        (retreat_hazards) and is no nearer than 2 tiles to a chaser; a
        gather step also keeps every chaser within STORM_LEASH_TILES
        (Euclidean). Among those: for a gather step one that puts every
        chaser in one cone (one_wedge); then one with room to go on (no dead
        end) and one away from the chasers, away first when fleeing; then
        an orthogonal step
        (chasers following her along a line arrive in a column or side by
        side behind her, one cone; after diagonal steps they arrive at
        right angles), then the last step's direction (no dithering), then
        the farthest away.
        """
        if self._kite_step_pending(client, self.STORM_STEP_ID, now):
            return True
        m = client.state.map
        cx, cy = m.width // 2, m.height // 2
        node = self._current_map_node(client)
        hazards = self.retreat_hazards(client, fight_ids)
        mean_x = sum(entry[1] for entry in chasers) / len(chasers)
        mean_y = sum(entry[2] for entry in chasers) / len(chasers)
        here = (cx - mean_x) ** 2 + (cy - mean_y) ** 2
        candidates = []
        for direction, (dx, dy) in c.DIRECTION_DELTAS.items():
            if not direction:
                continue
            nx, ny = cx + dx, cy + dy
            world_x, world_y = m.world_x + dx, m.world_y + dy
            if (not self.within_farm_map(client, nx, ny) or
                    (m.path, world_x, world_y) in self._kite_blocked or
                    (node is not None and (
                        not node.walkable(world_x, world_y) or
                        (world_x, world_y) in node.occupied))):
                continue
            tile = m.tiles.get((nx, ny))
            if tile is not None and tile.targets:
                continue
            if any(max(abs(hx - nx), abs(hy - ny)) <= radius
                   for hx, hy, radius in hazards):
                continue
            offsets = [(x - nx, y - ny) for _, x, y, _ in chasers]
            separation = min(max(abs(ox), abs(oy)) for ox, oy in offsets)
            leash = max(math.isqrt(ox * ox + oy * oy) for ox, oy in offsets)
            if separation < 2 or (
                    not flee and leash > self.STORM_LEASH_TILES):
                continue
            depth = retreat_mobility(node, (world_x, world_y),
                                     blocked={(m.world_x, m.world_y)},
                                     depth=3)[0]
            away = (nx - mean_x) ** 2 + (ny - mean_y) ** 2 - here
            room, gains = depth >= 3, away > 0
            candidates.append((
                not flee and one_wedge(offsets),
                gains if flee else room, room if flee else gains,
                not (dx and dy), direction == self._storm_step_dir, away,
                -direction, direction, world_x, world_y))
        if not candidates:
            return False
        wedge, *_, direction, world_x, world_y = max(candidates)
        await client.clear_actions()
        await client.move(direction, run=False)
        self._kite_step_attempt = (
            m.path, m.world_x, m.world_y, world_x, world_y, now,
            self.STORM_STEP_ID)
        self._storm_step_dir = direction
        self._last_action = now
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("storm-pull-flee" if flee else "storm-pull-step",
                     f"step={world_x},{world_y} chasers={len(chasers)}" +
                     ("" if flee else f" wedge={int(wedge)}"))
        return True

    async def _storm_tag(self, client: AtrinikClient, chasers,
                         now: float) -> bool:
        """Before any cast at them, let a group show that it chases her,
        and wake a storm group from its square: storm-pull-tag.

        A monster notices her only on one of its own moves, so one seen
        within its radius (_storm_seen) may not chase her yet, and the
        pack rules would cast at the first two within reach before they
        come at her. The square the patrol heads for (storm_patrol_skip) is
        inside the sensing range of the whole group, while whoever notices
        her first on the way would be cast at alone. So with at most one
        chaser and two or more that may chase her, or a storm group's
        square within STORM_TAG_TILES, she holds; short of the square she
        steps onto it. A lone chaser beside her she steps off (it follows,
        being slower), never out of the radius of one yet to notice her.
        Her steps keep 2 tiles from the chaser and out of the radius of
        any other resident. It lasts until two chase her (the gather) or
        STORM_TAG_SECONDS have passed (the usual rules), never with another
        creature beside her, an authored caster, an out-of-league kind or
        one her cone cannot hurt to wake, nor for a group square she can no
        longer pay for. "Close" is
        STORM_TAG_TILES, or the widest radius of its members.
        """
        if len(chasers) > 1:
            return False
        m = client.state.map
        cx, cy = m.width // 2, m.height // 2
        chaser = chasers[0] if chasers else None
        chaser_id = chaser[3].target_id if chaser else 0
        waking_objects = [obj for _, _, obj in m.targets(friendly=False)
                          if obj.target_id in self._storm_seen or
                          obj.target_id == chaser_id]
        # Those that would sense her where she stands (_storm_seen).
        candidates = [(x, y, self.detection_radius(client, obj))
                      for x, y, obj in m.targets(friendly=False)
                      if self._storm_seen.get(obj.target_id, (0, 0, False))[2]]
        if any(max(abs(x - cx), abs(y - cy)) <= 1
               for x, y, obj in m.targets(friendly=False)
               if obj.target_id != chaser_id):
            return False
        if any(self.authored_caster(client, obj) or
               self.out_of_league(client, obj) or
               self.storm_immune(client, obj) for obj in waking_objects):
            # Never wait for those: the pack rules split them.
            return False
        goal = self._storm_goal
        group = self.storm_groups.get(goal) if goal is not None else None
        remaining = (max(abs(goal[0] - m.world_x), abs(goal[1] - m.world_y))
                     if group is not None else 0)
        spell = self.storm_spell(client)
        if group is not None and (
                remaining > self._storm_group_reach(group) or
                spell is None or
                self.storm_need(client, [(member[3], member[2])
                                         for member in group]) >
                self.storm_budget(client, spell)):
            # Too far, or no longer paid for (a pull there just spent it).
            group, remaining = None, 0
        if group is None and len(chasers) + len(candidates) < 2:
            return False
        tag_goal = goal if group is not None else None
        if tag_goal != self._storm_tag_goal:
            # Each square gets its own STORM_TAG_SECONDS.
            self._storm_tag_goal = tag_goal
            self._storm_tag_since = 0.0
        if not self._storm_tag_since:
            self._storm_tag_since = now
        if now - self._storm_tag_since > self.STORM_TAG_SECONDS:
            return False
        beside = chaser is not None and chaser[0] <= 1
        if not remaining and not beside:
            # They notice her on their own moves.
            self._last_action = now
            return True
        if self._kite_step_pending(client, self.STORM_STEP_ID, now):
            return True
        node = self._current_map_node(client)
        # The spawns of those she is waking are theirs, not hazards, and so
        # are the group's members in view (by their spawns); any other
        # hostile in view is one by its radius.
        waking = [(x, y) for x, y, _ in candidates] + (
            [chaser[1:3]] if chaser else [])
        members = {(x, y) for x, y, _, _ in group or ()}
        others = [(x, y, self.detection_radius(client, obj))
                  for x, y, obj in m.targets(friendly=False)
                  if obj not in waking_objects and
                  not self.authored_peaceful(client, obj) and not any(
                      max(abs(cx + spawn_x - m.world_x - x),
                          abs(cy + spawn_y - m.world_y - y)) <= 1
                      for spawn_x, spawn_y in members)]
        steps = []
        for direction, (dx, dy) in c.DIRECTION_DELTAS.items():
            if not direction:
                continue
            nx, ny = cx + dx, cy + dy
            world_x, world_y = m.world_x + dx, m.world_y + dy
            left = (max(abs(goal[0] - world_x), abs(goal[1] - world_y))
                    if remaining else 0)
            if ((remaining and not beside and left >= remaining) or
                    not self.within_farm_map(client, nx, ny) or
                    (m.path, world_x, world_y) in self._kite_blocked or
                    (node is not None and (
                        not node.walkable(world_x, world_y) or
                        (world_x, world_y) in node.occupied))):
                continue
            tile = m.tiles.get((nx, ny))
            if tile is not None and tile.targets:
                continue
            if chaser and max(abs(chaser[1] - nx), abs(chaser[2] - ny)) < 2:
                continue
            if beside and any(max(abs(x - nx), abs(y - ny)) > radius
                              for x, y, radius in candidates):
                continue
            if any(max(abs(x - nx), abs(y - ny)) <= radius
                   for x, y, radius in others):
                continue
            if any(max(abs(spawn_x - world_x), abs(spawn_y - world_y)) <=
                   radius
                   for spawn_x, spawn_y, radius in self.resident_spawns
                   if (spawn_x, spawn_y) not in members and not any(
                       max(abs(cx + spawn_x - m.world_x - x),
                           abs(cy + spawn_y - m.world_y - y)) <= 1
                       for x, y in waking)):
                continue
            steps.append((left, bool(dx and dy), -direction, direction,
                          world_x, world_y))
        if not steps:
            if beside:
                return False
            # The chaser stands between her and the square: hold.
            self._last_action = now
            return True
        *_, direction, world_x, world_y = min(steps)
        await client.clear_actions()
        await client.move(direction, run=False)
        self._kite_step_attempt = (
            m.path, m.world_x, m.world_y, world_x, world_y, now,
            self.STORM_STEP_ID)
        self._last_action = now
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("storm-pull-tag",
                     (f"goal={goal[0]},{goal[1]} " if group else "") +
                     f"step={world_x},{world_y} chaser={chaser_id}")
        return True

    def stationary_caster(self, client: AtrinikClient, x: int, y: int,
                          obj, now: float | None = None) -> bool:
        """Require two observations on one authored tile before orbiting."""
        if not self.authored_caster(client, obj):
            self._caster_anchor = None
            return False
        now = time.monotonic() if now is None else now
        m = client.state.map
        cx, cy = m.width // 2, m.height // 2
        anchor = (
            obj.target_id, m.path,
            m.world_x + x - cx, m.world_y + y - cy)
        if self._caster_anchor is None or self._caster_anchor[:4] != anchor:
            self._caster_anchor = (*anchor, now)
            return False
        return now - self._caster_anchor[4] >= 0.45

    async def caster_orbit(self, client: AtrinikClient, x: int, y: int,
                           obj) -> bool:
        """Circle an isolated stationary caster, pausing only for a swing."""
        m = client.state.map
        cx, cy = m.width // 2, m.height // 2
        if max(abs(x - cx), abs(y - cy)) != 1:
            return False
        now = time.monotonic()
        if self._kite_step_pending(client, obj.target_id, now):
            return True
        action_time = effective_action_time(client, now)
        if action_time <= self.MELEE_SWING_HOLD_SECONDS:
            return True
        ring = (
            (-1, -1), (0, -1), (1, -1), (1, 0),
            (1, 1), (0, 1), (-1, 1), (-1, 0),
        )
        relative = (cx - x, cy - y)
        if relative not in ring:
            return False
        index = ring.index(relative)
        directions = (1, -1) if self._caster_clockwise else (-1, 1)
        target_world_x = m.world_x + x - cx
        target_world_y = m.world_y + y - cy
        other_targets = {
            (tx, ty) for tx, ty, other in m.targets(friendly=False)
            if other.target_id != obj.target_id
        }
        for step in directions:
            offset_x, offset_y = ring[(index + step) % len(ring)]
            world_x = target_world_x + offset_x
            world_y = target_world_y + offset_y
            view_x = cx + world_x - m.world_x
            view_y = cy + world_y - m.world_y
            direction = self._attack_direction(cx, cy, view_x, view_y)
            if not direction or (view_x, view_y) in other_targets:
                continue
            if not self.within_farm_map(client, view_x, view_y):
                continue
            if (self.map_node is not None and
                    (not self.map_node.walkable(world_x, world_y) or
                     (world_x, world_y) in self.map_node.occupied)):
                continue
            tile = m.tiles.get((view_x, view_y))
            if tile is not None and tile.targets:
                continue
            await client.clear_actions()
            await client.move(direction, run=False)
            self._kite_step_attempt = (
                m.path, m.world_x, m.world_y, world_x, world_y, now,
                obj.target_id)
            if step != directions[0]:
                self._caster_clockwise = not self._caster_clockwise
            recorder = getattr(client, "record_action", None)
            if recorder is not None:
                recorder(
                    "caster-orbit",
                    f"target={obj.target_id} action-time={action_time:.2f} "
                    f"step={world_x},{world_y} clockwise="
                    f"{int(self._caster_clockwise)}")
            return True
        return False

    async def melee_position(self, client: AtrinikClient, x: int, y: int,
                             obj) -> bool:
        """Dodge mid-cycle, then seek a safe side/back attack position."""
        m = client.state.map
        cx, cy = m.width // 2, m.height // 2
        if max(abs(x - cx), abs(y - cy)) != 1:
            return False
        now = time.monotonic()
        interval = max(0.8, float(
            client.state.stats.get("weapon_speed", 2.0) or 2.0))
        target_facing = self._attack_direction(cx, cy, x, y)
        if self._melee_target_id != obj.target_id:
            self._melee_target_id = obj.target_id
            self._melee_cycle_anchor = now
            self._melee_dodged_cycle = -1
            self._melee_positioned_cycle = -1
            # Automatic melee is immediately eligible on a new target and
            # attack_object faces Sera toward it before resolving the roll.
            self._melee_facing = target_facing
            return False
        elapsed = max(0.0, now - self._melee_cycle_anchor)
        cycle = int(elapsed // interval)
        phase = (elapsed % interval) / interval
        if phase < 0.15:
            # The predicted automatic swing faces Sera back toward the target.
            self._melee_facing = target_facing

        # (attack direction from candidate, x, y, movement direction). Include
        # holding the current square so a safe backstab position is preserved.
        candidates = [(target_facing, cx, cy, 0)]
        for direction, (dx, dy) in c.DIRECTION_DELTAS.items():
            px, py = x - dx, y - dy
            move_direction = self._attack_direction(cx, cy, px, py)
            if (max(abs(px - cx), abs(py - cy)) <= 1 and
                    (px, py) != (cx, cy) and move_direction and
                    self._melee_square_open(client, px, py, x, y)):
                candidates.append((direction, px, py, move_direction))

        # attack_object() faces Sera toward the target before rolling. Matching
        # the monster facing is therefore a backstab (+5); either neighbour is
        # a sidestab (+2). Defensive exposure is ranked first so gaining that
        # bonus never deliberately gives an adjacent enemy the same bonus.
        facing = int(getattr(obj, "direction", 0) or 0)
        if phase >= 0.68 and self._melee_positioned_cycle != cycle and facing:
            desired = [facing, ((facing - 2) % 8) + 1, (facing % 8) + 1]
            ranked = sorted(candidates, key=lambda entry: (
                self._facing_exposure(
                    client, entry[3] or self._melee_facing,
                    entry[1], entry[2]),
                desired.index(entry[0]) if entry[0] in desired else 99,
                bool(entry[3]),
            ))
            _, _, _, move_direction = ranked[0]
            self._melee_positioned_cycle = cycle
            if move_direction:
                recorder = getattr(client, "record_action", None)
                if recorder is not None:
                    exposure = self._facing_exposure(
                        client, move_direction,
                        cx + c.DIRECTION_DELTAS[move_direction][0],
                        cy + c.DIRECTION_DELTAS[move_direction][1])
                    recorder(
                        "melee-position",
                        f"target={obj.target_id} phase={phase:.2f} "
                        f"monster_facing={facing} exposure={exposure}")
                await client.move(move_direction)
                self._melee_facing = move_direction
                return True
            return False

        # One lateral step in the middle of each weapon cycle changes the
        # monster attack vector. Its remembered enemy coordinate then grants
        # the monster-turn penalty (-6) on the next roll.
        movable = [entry for entry in candidates if entry[3]]
        if (0.25 <= phase < 0.68 and
                self._melee_dodged_cycle != cycle and movable):
            current_attack = target_facing
            preferred_delta = 1 if self._dodge_clockwise else 7
            ranked = sorted(movable, key=lambda entry: (
                self._facing_exposure(
                    client, entry[3], entry[1], entry[2]),
                (entry[0] - current_attack) % 8 != preferred_delta,
                min((entry[0] - current_attack) % 8,
                    (current_attack - entry[0]) % 8),
            ))
            _, px, py, move_direction = ranked[0]
            recorder = getattr(client, "record_action", None)
            if recorder is not None:
                recorder(
                    "melee-dodge",
                    f"target={obj.target_id} phase={phase:.2f} "
                    f"exposure={self._facing_exposure(client, move_direction, px, py)}")
            await client.move(move_direction)
            self._melee_facing = move_direction
            self._melee_dodged_cycle = cycle
            self._dodge_clockwise = not self._dodge_clockwise
            return True
        return False

    async def approach_target(self, client: AtrinikClient, x: int, y: int,
                              obj) -> bool:
        """Take one collision-aware step toward a visible hostile."""
        m = client.state.map
        cx, cy = m.width // 2, m.height // 2
        now = time.monotonic()
        if self._approach_attempt is not None:
            (path, source_x, source_y, destination_x, destination_y,
             attempted_at, target_id) = self._approach_attempt
            if (path == m.path and target_id == obj.target_id and
                    (m.world_x, m.world_y) == (source_x, source_y)):
                if now - attempted_at < 0.8:
                    return True
                self._approach_blocked[(
                    path, destination_x, destination_y)] = now
                recorder = getattr(client, "record_action", None)
                if recorder is not None:
                    recorder(
                        "approach-blocked",
                        f"target={target_id} tile={destination_x},{destination_y}")
            elif (path == m.path and
                  (m.world_x, m.world_y) ==
                  (destination_x, destination_y)):
                self._approach_blocked.pop(
                    (path, destination_x, destination_y), None)
            self._approach_attempt = None
        self._approach_blocked = {
            key: blocked_at for key, blocked_at in self._approach_blocked.items()
            if now - blocked_at <= 20.0
        }
        current_distance = max(abs(x - cx), abs(y - cy))
        threats = [(tx, ty) for tx, ty, other in m.targets(friendly=False)
                   if other.target_id != obj.target_id]
        candidates = []
        for direction, (dx, dy) in c.DIRECTION_DELTAS.items():
            nx, ny = cx + dx, cy + dy
            if not (0 <= nx < m.width and 0 <= ny < m.height):
                continue
            if not self.within_farm_map(client, nx, ny):
                continue
            tile = m.tiles.get((nx, ny))
            if tile is not None and tile.targets:
                continue
            world_x, world_y = m.world_x + dx, m.world_y + dy
            if (m.path, world_x, world_y) in self._approach_blocked:
                continue
            if self.map_node is not None and not self.map_node.walkable(
                    world_x, world_y):
                continue
            distance = max(abs(x - nx), abs(y - ny))
            if distance >= current_distance:
                continue
            separation = min((max(abs(tx - nx), abs(ty - ny))
                              for tx, ty in threats), default=99)
            candidates.append((
                distance,
                abs(x - nx) + abs(y - ny),
                self._facing_exposure(client, direction, nx, ny),
                -separation,
                direction,
            ))
        if not candidates:
            return False
        _, _, _, _, direction = min(candidates)
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("approach-step",
                     f"target={obj.target_id} direction={direction}")
        dx, dy = c.DIRECTION_DELTAS[direction]
        await client.clear_actions()
        await client.move(direction)
        self._approach_attempt = (
            m.path, m.world_x, m.world_y,
            m.world_x + dx, m.world_y + dy, now, obj.target_id)
        return True

    async def pursue_selected_target_last_seen(
            self, client: AtrinikClient, nearest_threat) -> bool:
        """Follow an off-screen ranged pull briefly, then abandon it safely."""
        if self._engaged_target is None:
            return False
        target_id, path, world_x, world_y, last_seen = self._engaged_target
        now = time.monotonic()
        if (target_id == self._lure_target_id and
                self._lure_progress_at and
                now - self._lure_progress_at >= self.LURE_STALL_SECONDS):
            target_world = self._lure_target_world or (world_x, world_y)
            return await self.abandon_unreachable_lure(
                client, target_id, target_world, now)
        if (getattr(client.state, "target_id", 0) != target_id or
                int(client.state.stats.get("target_hp", 0) or 0) <= 0 or
                client.state.map.path != path):
            return False
        age = now - last_seen
        if nearest_threat is not None and nearest_threat[0] <= 4:
            return False
        if age <= 1.5:
            # MAP2 can omit the moving target for one recentering frame. Hold
            # the deliberately created pull distance instead of immediately
            # pursuing and undoing the ranged setup.
            return True
        direction = self.patrol_step_direction(
            (client.state.map.world_x, client.state.map.world_y),
            (world_x, world_y))
        if age > 12.0 or not direction:
            await client.clear_actions()
            await client.set_combat(False)
            await client.clear_target()
            self._engaged_target = None
            self._fight_start_hp = None
            self._last_action = time.monotonic()
            recorder = getattr(client, "record_action", None)
            if recorder is not None:
                recorder("engagement-abandon",
                         f"target={target_id} last_seen={age:.1f}s")
            return True
        await client.clear_actions()
        await client.move(direction)
        self._last_action = time.monotonic()
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("engagement-pursue",
                     f"target={target_id} direction={direction} "
                     f"last_seen={age:.1f}s")
        return True

    async def restore_normal_weapon(self, client: AtrinikClient,
                                    live_target_ids: set[int]) -> bool:
        if (not self._finishing_target_id or
                self._finishing_target_id in live_target_ids):
            return False
        self._finishing_target_id = 0
        tag, self._normal_weapon_tag = self._normal_weapon_tag, 0
        item = client.state.items.get(tag)
        if item is not None and not item.flags & c.ITEM_APPLIED:
            await client.apply(tag)
            self._last_action = time.monotonic()
            return True
        return False

    async def restore_combat_loadout(self, client: AtrinikClient) -> bool:
        """Unready stale launchers and one-shot maintenance devices.

        A recall device readied by emergency_recall is left alone for that
        apply's own window: unreadying it before the fire cancels the recall.
        A stale apply never keeps it readied.
        """
        readying = (
            self._emergency_recall_source
            if self._emergency_recall_apply_at and
            time.monotonic() - self._emergency_recall_apply_at <=
            self.RECALL_APPLY_WINDOW_SECONDS else 0)
        # Readying a recall device puts the bow away on the server; an apply
        # of the bow sent after it would ready the bow again instead.
        # Bow training keeps its bow and arrows while its rule holds
        # (bow_training_shot), and an apply that puts the bow away is not
        # sent twice.
        launchers = not (self.allow_launchers or readying or recall_open(client) or
                         self.bow_in_hand())
        ranged_item = next((
            item for item in client.state.inventory
            if (item.item_type in (c.TYPE_ROD, c.TYPE_WAND) or
                launchers and item.item_type in (c.TYPE_BOW, c.TYPE_ARROW)) and
            item.flags & c.ITEM_APPLIED and item.tag != readying), None)
        if ranged_item is None:
            return False
        if ranged_item.item_type in (c.TYPE_ROD, c.TYPE_WAND):
            recall_apply_open(client, ranged_item)  # it did become readied
        await client.apply(ranged_item.tag)
        self._pull_launcher_tag = 0
        self._last_action = time.monotonic()
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            action = (
                "device-unready" if ranged_item.item_type in
                (c.TYPE_ROD, c.TYPE_WAND) else
                "launcher-unready" if ranged_item.item_type == c.TYPE_BOW else
                "ammunition-unready")
            recorder(action,
                     f"{ranged_item.name}: restore configured combat loadout")
        return True

    # Seconds without hostile contact before she drops obsolete food.
    FOOD_DROP_QUIET_SECONDS = 10.0
    # A stack still carried after a drop is tried again after this, doubled
    # each time, and given up after FOOD_DROP_TRIES drops.
    FOOD_DROP_RETRY_SECONDS = 60.0
    FOOD_DROP_TRIES = 3

    async def drop_obsolete_food(self, client: AtrinikClient) -> bool:
        """Drop one stack of obsolete food; True if the drop was sent.

        Where food is obsolete (hunger.food_obsolete) carried food is junk
        (obsolete_food). The caller picks the map (navigation.food_drop_map:
        open country or a dungeon, never a town, shop or unique map); this
        needs a quiet square too: no target and no hostile contact for
        FOOD_DROP_QUIET_SECONDS.

        Drops are kept per name, with the tag last dropped. A drop failed
        only while that same tag is still carried (loot merged into it is
        dropped with it): then the name is dropped again after
        FOOD_DROP_RETRY_SECONDS, doubled each time, and after FOOD_DROP_TRIES
        drops it is kept, recorded once (``obsolete-food-kept``). Once the
        dropped tag is gone the drop worked, and a new stack of that name
        (fresh loot) starts afresh.
        """
        junk = obsolete_food(client)
        carried = {item.tag for item in junk}
        self._food_drops = {name: entry for name, entry in self._food_drops.items()
                            if entry[3] in carried}
        now = time.monotonic()
        due = []
        for item in junk:
            name = item.name.casefold()
            tries, retry_at, kept, tag = self._food_drops.get(
                name, (0, 0.0, False, 0))
            if now < retry_at:
                continue
            if tries >= self.FOOD_DROP_TRIES:
                if not kept:
                    self._food_drops[name] = (tries, retry_at, True, tag)
                    log.warning("%s stays in her pack after %d drops", item.name, tries)
                    recorder = getattr(client, "record_action", None)
                    if recorder is not None:
                        recorder("obsolete-food-kept",
                                 f"{item.name}: still carried after {tries} drops")
                continue
            due.append(item)
        state = client.state
        if (not due or getattr(state, "target_id", 0) or
                recent_hostile_contact(client, self.FOOD_DROP_QUIET_SECONDS)):
            return False
        item = due[0]
        name = item.name.casefold()
        tries = self._food_drops.get(name, (0, 0.0, False, 0))[0] + 1
        self._food_drops[name] = (
            tries, now + self.FOOD_DROP_RETRY_SECONDS * 2 ** (tries - 1), False,
            item.tag)
        await client.move_item(0, item.tag, item.quantity)
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("obsolete-food-drop", f"{item.quantity} {item.name}")
        self._last_action = now
        return True

    async def maintain_inventory(self, client: AtrinikClient) -> bool:
        """Protect rare loot and apply only clear, usable gear upgrades."""
        level = int(client.state.stats.get("level", 0))
        # Reconnect inventory replay can restore a previous process's applied
        # ranged state.  Establish the configured combat loadout before lore,
        # spellbook, lock, or upgrade work so a long optional-maintenance queue
        # cannot postpone shield-safe combat readiness.
        if await self.restore_combat_loadout(client):
            return True
        self.inventory_policy.caster_stats = bool(
            "wizardry" in self.combat_skill and self.training_active(client))
        self.inventory_policy.caster_profile = (
            CasterProfile.from_client(client)
            if self.inventory_policy.caster_stats else None)
        self.inventory_policy.gear_style = self.gear_style_override or gear_style(
            self.combat_skill, self.inventory_policy.caster_stats)
        # Whether each book was tried at her Literacy level now, read for
        # every book at once on the first one that passes the flag checks
        # (AtrinikClient.lore_books_attempted).
        lore_attempted: Callable[[Item], bool] | None = None
        for item in client.state.inventory:
            unread = (item.item_type == c.TYPE_BOOK and
                      item.tag not in self._lore_book_attempts and
                      not item.flags & c.ITEM_NO_SKILL_IDENT and
                      not item.flags & (c.ITEM_UNPAID | c.ITEM_CURSED |
                                        c.ITEM_DAMNED))
            if unread and lore_attempted is None:
                lore_attempted = _lore_attempted(client)
            if unread and not lore_attempted(item):
                # A readable book grants literacy XP only once. Applying an
                # already-read or too-difficult book is harmless, while doing
                # this before sale/storage makes otherwise discarded lore a
                # permanent character and identification improvement.
                await client.apply(item.tag)
                self._lore_book_attempts.add(item.tag)
                marker = getattr(client, "mark_lore_book_attempted", None)
                if marker is not None:
                    marker(item)
                recorder = getattr(client, "record_action", None)
                if recorder is not None:
                    recorder("read-lore-book", item.name)
                self._last_action = time.monotonic()
                return True
            if (item.item_type == c.TYPE_SPELLBOOK and
                    item.tag not in self._spellbook_attempts and
                    self.inventory_policy.identified(item) and
                    not item.flags & (c.ITEM_UNPAID | c.ITEM_CURSED |
                                      c.ITEM_DAMNED)):
                # The server rejects already-known or above-level spells
                # without consuming the book. Unknown/cursed spellbooks stay
                # protected until identification makes learning safe.
                await client.apply(item.tag)
                self._spellbook_attempts.add(item.tag)
                recorder = getattr(client, "record_action", None)
                if recorder is not None:
                    recorder("learn-spellbook", item.name)
                self._last_action = time.monotonic()
                return True
            if (item.tag not in self._unidentified_unapply_attempts and
                    item.flags & c.ITEM_APPLIED and
                    item.item_type in (
                        *self.inventory_policy.equipment_types,
                        c.TYPE_ARROW) and
                    not self.inventory_policy.identified(item)):
                # Older bot runs may already have equipped unknown gear. Try
                # to remove it before storage; a truly cursed item may refuse,
                # but it must never be silently accepted as safe equipment.
                await client.apply(item.tag)
                self._unidentified_unapply_attempts.add(item.tag)
                recorder = getattr(client, "record_action", None)
                if recorder is not None:
                    recorder("unidentified-unequip", item.name)
                self._last_action = time.monotonic()
                return True
            # Locking makes an otherwise compatible stack distinct. Undo locks
            # left by older bot versions on all known stackable item classes.
            if (item.flags & c.ITEM_LOCKED and
                    self.inventory_policy.stackable(item)):
                await client.lock_item(item.tag)
                self._protected_items.discard(item.tag)
                self._last_action = time.monotonic()
                return True
            if (item.flags & c.ITEM_LOCKED and
                    not item.flags & c.ITEM_APPLIED and
                    not self.inventory_policy.should_lock(item)):
                # Unknown loot is locked while its properties are unsafe.
                # Reconcile that lock after identification so an ordinary
                # item can enter the batched sale path instead of consuming
                # carrying capacity forever.
                await client.lock_item(item.tag)
                self._protected_items.discard(item.tag)
                self._last_action = time.monotonic()
                return True
            if (item.tag not in self._protected_items and
                    self.inventory_policy.should_lock(item) and
                    not item.flags & c.ITEM_LOCKED and
                    # A device weaker than her cast is for sale
                    # (dead_weight_consumables): no lock of hers keeps it.
                    not (item.item_type in (c.TYPE_WAND, c.TYPE_ROD) and
                         weaker_than_her_cast(client, item.name))):
                await client.lock_item(item.tag)
                self._protected_items.add(item.tag)
                self._last_action = time.monotonic()
                return True
        equipped = [client.state.items[tag]
                    for tag in client.state.equipment.values()
                    if tag in client.state.items]
        equipped_by_tag = {item.tag: item for item in equipped}
        scorer = gear_scorer(client, self.inventory_policy)
        # One scale per family, as GearScorer.compare compares.
        score_item = scorer.order

        def bound_of(candidate: Item) -> str | None:
            """Why her rules would not equip ``candidate`` now: "" when it is
            a clear upgrade, a safety bound name (an owner override may lift
            it, choices.py), or None when it is never an option (worn,
            unpaid, above her level, not gear, not this build's launcher)."""
            # The owning circuit decides whether launchers belong to this
            # build.  Do not let the generic optimizer briefly ready an
            # incidental bow from loot or a restored inventory: on the live
            # hybrid character that suppressed the equipped shield's
            # protections between spell-training milestones.  Explicit
            # ranged tasks retain normal launcher upgrade behavior.
            if (not self.allow_launchers and
                    candidate.item_type in (c.TYPE_BOW, c.TYPE_ARROW)):
                return None
            if (candidate.flags & (c.ITEM_APPLIED | c.ITEM_UNPAID) or
                    candidate.required_level > level or
                    candidate.item_type not in self.inventory_policy.equipment_types):
                return None
            if candidate.tag in self._upgrade_attempts:
                return "tried"
            if not self.inventory_policy.identified(candidate):
                return "unidentified"
            if candidate.flags & (c.ITEM_CURSED | c.ITEM_DAMNED):
                return "cursed"
            current = current_of(candidate)
            # Weapon-school concentration is more valuable than a modest
            # generic score increase. Never switch the trained weapon or
            # launcher family as an incidental inventory-maintenance action.
            if (candidate.item_type in (c.TYPE_WEAPON, c.TYPE_BOW) and
                    current and candidate.required_skill_tag and
                    any(item.required_skill_tag and
                        item.required_skill_tag != candidate.required_skill_tag
                        for item in current)):
                return "school-switch"
            # One scale for both: effective stats when all were examined,
            # else the name score (GearScorer.beats).
            upgrade, _ = scorer.beats(candidate, current, len(slots_of(candidate)))
            return "" if upgrade else "not-upgrade"

        def slots_of(candidate: Item) -> tuple[int, ...]:
            return self.inventory_policy.equipment_slots.get(candidate.item_type, ())

        def current_of(candidate: Item) -> list[Item]:
            return [equipped_by_tag[tag] for slot in slots_of(candidate)
                    if (tag := client.state.equipment.get(slot)) in equipped_by_tag]

        def displaced(candidate: Item) -> Item | None:
            """With both ring slots full, the ring to take off first: the
            server would take off the one that comes later in inventory
            order, which may be the better one."""
            slots, current = slots_of(candidate), current_of(candidate)
            if not len(current) >= len(slots) > 1:
                return None
            # Full slots: beats names the weakest worn ring.
            return scorer.beats(candidate, current, len(slots))[1]

        def stuck(candidate: Item) -> bool:
            # A cursed ring she cannot take off blocks that upgrade only.
            worst = displaced(candidate)
            return worst is not None and bool(worst.flags & (c.ITEM_CURSED | c.ITEM_DAMNED))

        ranked = sorted(client.state.inventory, key=score_item, reverse=True)
        first = next((candidate for candidate in ranked
                      if bound_of(candidate) == "" and not stuck(candidate)), None)
        if first is None:
            return False
        routed = self._routed_gear(client, first, ranked, bound_of, scorer)
        if routed is None:
            # Her choice among close upgrades is still being asked
            # (GEAR_CHOICE_WAIT): nothing is worn meanwhile.
            return False
        candidate, decision = routed
        if stuck(candidate):
            candidate = first
        elif decision is not None:
            # Applied: what she did (and a one-shot override used up).
            from . import choices as model_choices
            model_choices.broker(client).done(decision, f"equipped {candidate.name}")
        worst = displaced(candidate)
        if worst is not None:
            await client.apply(worst.tag)
        await client.apply(candidate.tag)
        self._upgrade_attempts.add(candidate.tag)
        self._last_action = time.monotonic()
        return True

    # How long the equip loop waits for her choice among close upgrades
    # (choices.py): gear is never urgent, and nothing is worn meanwhile.
    GEAR_CHOICE_WAIT = 15.0

    def _routed_gear(self, client: AtrinikClient, first: Item, ranked: list[Item],
                     bound_of: Callable[[Item], str | None], scorer: Any
                     ) -> tuple[Item, Any] | None:
        """The item to wear in ``first``'s slot family: her rules' pick
        (``first``, the best-scored clear upgrade), or one the model picked
        among the clear upgrades of the same family (choices.py), or one
        an owner override picked, with its decision (None for her rules'
        own pick); None while the choice waits."""
        from . import choices as model_choices
        from .equipment import stat_lines
        broker = model_choices.broker(client)
        if not broker.active and not broker.has_overrides("gear", str(first.item_type)):
            return first, None
        options = []
        for item in ranked:
            if item.item_type != first.item_type:
                continue
            bound = bound_of(item)
            if bound is None:
                continue
            stats = scorer.effective(item)
            facts: dict[str, Any] = {"score": scorer.order(item),
                                     "level": item.required_level}
            if stats is not None:
                facts.update((label, value) for label, value in stat_lines(stats)[:8])
            options.append(model_choices.Option(str(item.tag), item.name, facts, bound))
        worn = [item.name for item in client.state.inventory
                if item.flags & c.ITEM_APPLIED and item.item_type == first.item_type]
        situation_key = str(first.item_type)
        request = model_choices.request(client, "gear", situation_key, options, str(first.tag))
        if worn:
            request = model_choices.replace(request, situation={
                **request.situation, "wears": worn[:2]})
        decision = broker.decide(request, wait=self.GEAR_CHOICE_WAIT)
        if decision is None:
            return None
        chosen = next((item for item in ranked if str(item.tag) == decision.pick), first)
        return chosen, (decision if chosen is not first else None)

    def _item_count(self, client: AtrinikClient) -> int:
        if self.item_pattern is None:
            return 0
        return sum(item.quantity for item in client.state.inventory
                   if self.item_pattern.search(item.name))

    async def loot_nearby(self, client: AtrinikClient) -> bool:
        """Reach/open a nearby corpse and transfer its wanted contents.

        The corpse under her or beside her is the shared CorpseLooter's
        (with this farm's rules); then a probable hidden corpse of its own
        engagement, then wanted ground items. Never while something is on
        her (under_hostile_contact); contact that cannot hurt her
        (loot_contact_harmless) allows only the corpse under or beside her.
        """
        looter = self._bind_looter(client)
        handled = await looter.loot_here_and_adjacent(client, self)
        if handled is not None:
            return handled
        if self.under_hostile_contact(client):
            # Contact that cannot hurt her (harmless_contact) lets her loot
            # the corpse under or beside her, never a probe or ground walk.
            return False
        now = time.monotonic()
        m = client.state.map
        cx, cy = m.width // 2, m.height // 2
        # A corpse can be hidden in the map packet by a higher-priority object
        # on the same layer. Probe the last tile of a target which disappeared
        # while engaged; arriving there exposes every below-inventory object.
        position = (m.path, m.world_x, m.world_y)
        if self._suspected_corpse_probe is not None:
            key, start, sent_at = self._suspected_corpse_probe
            if position != start:
                self._suspected_corpse_probe = None
            elif now - sent_at < movement_ack_timeout(client):
                return True
            else:
                created, attempts = self._suspected_corpse_tiles.get(
                    key, (now, self.CORPSE_PROBE_ATTEMPTS))
                self._suspected_corpse_probe = None
                attempts += 1
                if attempts >= self.CORPSE_PROBE_ATTEMPTS:
                    self._suspected_corpse_tiles.pop(key, None)
                    self._ignored_corpse_tiles.add(key)
                    log.info("abandoned unreachable probable corpse at %s", key)
                else:
                    self._suspected_corpse_tiles[key] = (created, attempts)
        transit = self._transit_node(client)
        for key in [key for key in self._suspected_corpse_tiles
                    if not self.corpse_tile_standable(*key) or (
                        transit is not None and key[0] == transit.path and
                        not loot_step_square_ok(transit, *key))]:
            self._suspected_corpse_tiles.pop(key, None)
            self._ignored_corpse_tiles.add(key)
        candidates = []
        for key, (created, attempts) in self._suspected_corpse_tiles.items():
            if key[0] != m.path or attempts >= self.CORPSE_PROBE_ATTEMPTS:
                continue
            distance = max(abs(key[1] - m.world_x), abs(key[2] - m.world_y))
            if distance <= self._corpse_probe_range(key):
                candidates.append((distance, created, attempts, key))
        if candidates:
            distance, created, attempts, key = min(candidates)
            if distance == 0:
                if now - created < 0.75:
                    return True
                self._suspected_corpse_tiles.pop(key, None)
                self._ignored_corpse_tiles.add(key)
                log.info("no corpse found at inferred death tile %s", key)
            else:
                living = {
                    (m.world_x + view_x - cx,
                     m.world_y + view_y - cy)
                    for view_x, view_y, obj in m.targets(friendly=False)
                    if obj.target_id
                }
                # Off the farm map a farm walk's map routes the probe
                # (walk_terrain): the farm map's grid is another map's.
                probe_node = self._transit_node(client) or self.map_node
                if probe_node is None:
                    delta = (
                        max(-1, min(1, key[1] - m.world_x)),
                        max(-1, min(1, key[2] - m.world_y)),
                    )
                    direction = next((
                        value for value, step in c.DIRECTION_DELTAS.items()
                        if step == delta), 0)
                else:
                    direction = self.patrol_step_direction(
                        (m.world_x, m.world_y), (key[1], key[2]), living,
                        node=probe_node)
                if not direction:
                    # A passive creature can temporarily occupy the corpse or
                    # a one-tile chokepoint. Do not turn that transient
                    # occupancy into a permanent unreachable-corpse verdict.
                    if living and now - created < 30.0:
                        recorder = getattr(client, "record_action", None)
                        if recorder is not None:
                            recorder(
                                "corpse-probe-postponed",
                                f"{key[0]} ({key[1]}, {key[2]}) "
                                "blocked-by-living-occupant")
                        return False
                    attempts += 1
                    if attempts >= self.CORPSE_PROBE_ATTEMPTS:
                        self._suspected_corpse_tiles.pop(key, None)
                        self._ignored_corpse_tiles.add(key)
                        log.info(
                            "abandoned unroutable probable corpse at %s",
                            key)
                    else:
                        self._suspected_corpse_tiles[key] = (
                            created, attempts)
                    return False
                dx, dy = c.DIRECTION_DELTAS[direction]
                await client.clear_actions()
                mover = getattr(client, "move", None)
                if mover is not None:
                    await mover(direction)
                else:
                    await client.move_to_view(cx + dx, cy + dy)
                self._suspected_corpse_probe = (key, position, now)
                self._last_action = now
                return True
        wanted_ground = [item for item in client.state.ground
                         if self.item_pattern is not None and
                         self.item_pattern.search(item.name) and
                         self.loot.wants(item) and not re.search(
                             r"^(wood|passage|floor|wall|stairs?|ladder|"
                             r"portal|exit)$", item.name.strip(), re.I)]
        if wanted_ground:
            for item in wanted_ground[:5]:
                await client.move_item(
                    client.state.player_tag, item.tag, item.quantity)
            self._last_action = time.monotonic()
            return True
        return False

    def pull_spell_item(self, client: AtrinikClient) -> Item | None:
        configured = self.combat_spell_item(client)
        if configured is not None:
            return configured
        # Never a cone: it does not reach that far, and in a fight
        # attack_now casts it. Never a swarm: its long timer would hold
        # her heals and swings.
        return next((item for item in client.state.inventory
                     if item.item_type == c.TYPE_SPELL and
                     not cone_spell(item) and
                     not UNAIMED_SPELL.search(item.name) and
                     int(item.extra.get("flags", 0) or 0) &
                     (c.SPELL_DESC_DIRECTION | c.SPELL_DESC_ENEMY) and
                     not re.search(r"heal|cure|protection", item.name, re.I)),
                    None)

    def detection_radius(self, client: AtrinikClient, obj) -> int:
        """Tiles within which a monster acquires her: authored, else 4."""
        semantic = map_object_semantic(client, obj).casefold()
        return max((
            radius for identity, radius in
            self.aggressive_detection_ranges.items()
            if identity and identity in semantic
        ), default=4)

    def is_active_threat(self, client: AtrinikClient, entry,
                         safety_threats, proven_attackers) -> bool:
        """Whether a threat (distance, x, y, object) is in the fight: her
        engaged target, a storm pull's chaser, one hitting her by the hit
        text (``proven_attackers``; ``safety_threats``: every hostile in
        view), or an aggressive one within its detection radius
        (detection_radius). The farm tick's active-threat test; a walk's
        cone fight on the farm map uses it too."""
        obj = entry[3]
        semantic = map_object_semantic(client, obj).casefold()
        direct_detection = entry[0] <= self.detection_radius(client, obj)
        current_engaged = (
            self._engaged_target[0] if self._engaged_target else 0)
        if obj.target_id == current_engaged:
            return True
        if self.storm_chaser(obj.target_id):
            # It chases her in a storm pull, however far it trails.
            return True
        matched = [
            name for name in proven_attackers
            if _same_semantic_identity(name, semantic)
        ]
        if matched:
            # Every hostile in view, passers-by too: who is active
            # feeds the safety counts as before (safety_threats).
            engaged_semantic = next((
                map_object_semantic(client, candidate[3]).casefold()
                for candidate in safety_threats
                if candidate[3].target_id == current_engaged), "")
            if engaged_semantic and any(
                    _same_semantic_identity(name, engaged_semantic)
                    for name in matched):
                return bool(
                    not self.neutral_targets and
                    not self.authored_peaceful(client, obj) and
                    direct_detection)
            if self.neutral_targets:
                # Combat messages provide a species name, not an object
                # ID. If the committed neutral briefly leaves the viewport,
                # never attribute one same-species hit to every visible
                # bystander. Select one representative per ambiguous name;
                # differently named adds still become separate threats.
                candidates = [
                    candidate for candidate in safety_threats
                    if any(_same_semantic_identity(
                        name, map_object_semantic(
                            client, candidate[3]).casefold())
                        for name in matched)
                ]
                representative = min(
                    candidates,
                    key=lambda candidate: (
                        candidate[3].target_id != getattr(
                            client.state, "target_id", 0),
                        candidate[0]),
                    default=None)
                return bool(
                    representative and
                    obj.target_id == representative[3].target_id)
            return True
        if self.neutral_targets:
            return False
        return (not self.authored_peaceful(client, obj) and
                direct_detection)

    def neighbour_radius(self, client: AtrinikClient, obj) -> int:
        """How far a monster joins a fight: detection, 6+ for ranged ones."""
        radius = self.detection_radius(client, obj)
        semantic = map_object_semantic(client, obj).casefold()
        if any(marker in semantic for marker in RANGED_RESIDENT_MARKERS):
            radius = max(radius, RANGED_RESIDENT_RADIUS)
        return radius

    def _lone_target(self, client: AtrinikClient, candidate: tuple,
                     fight_square: tuple[int, int]) -> bool:
        """Whether a candidate (distance, view x, view y, object) comes alone.

        No other visible hostile may have the candidate, or the view square
        she fights it from, inside its own detection radius. A fixed two-tile
        check let orc packs of two or three join pulls and kill Sera seven
        times in forty minutes. Authored-peaceful creatures never join.
        """
        _, x, y, obj = candidate[:4]
        fight_x, fight_y = fight_square
        for other_x, other_y, other in client.state.map.targets(
                friendly=False):
            if (other.target_id == obj.target_id or
                    self.authored_peaceful(client, other)):
                continue
            radius = self.neighbour_radius(client, other)
            if (max(abs(other_x - x), abs(other_y - y)) <= radius or
                    max(abs(other_x - fight_x),
                        abs(other_y - fight_y)) <= radius):
                return False
        return True

    def pull_anchor(self, client: AtrinikClient, x: int,
                    y: int) -> tuple[int, int]:
        """The world square she fights the target at view x, y from.

        That is the clear pull square of the target's spawn when she can
        reach it, otherwise the square she stands on.
        """
        m = client.state.map
        cx, cy = m.width // 2, m.height // 2
        here = (m.world_x, m.world_y)
        # Pull squares are coordinates of the farm map alone.
        if self.map_node is None or self.map_node.path != m.path:
            return here
        world_x, world_y = m.world_x + x - cx, m.world_y + y - cy
        spawn_distance, goal = min((
            (max(abs(spawn_x - world_x), abs(spawn_y - world_y)), goal)
            for (spawn_x, spawn_y), goal in self.pull_squares.items()),
            default=(99, here))
        if (spawn_distance <= self.PULL_SQUARE_SPAWN_RANGE and
                max(abs(goal[0] - here[0]), abs(goal[1] - here[1])) <=
                self.PULL_SQUARE_REACH):
            return goal
        return here

    @staticmethod
    def anchor_view(client: AtrinikClient,
                    anchor: tuple[int, int]) -> tuple[int, int]:
        m = client.state.map
        return (m.width // 2 + anchor[0] - m.world_x,
                m.height // 2 + anchor[1] - m.world_y)

    def lone_pull_candidate(self, client: AtrinikClient,
                            candidate: tuple) -> bool:
        """Whether a candidate is alone at its position and its anchor."""
        _, x, y, _ = candidate[:4]
        return self._lone_target(client, candidate, self.anchor_view(
            client, self.pull_anchor(client, x, y)))

    def begin_pull_wait(self, client: AtrinikClient, target_id: int,
                        anchor: tuple[int, int]) -> None:
        self._pull_anchor = (
            target_id, client.state.map.path, anchor[0], anchor[1])
        self._pull_wait_since = time.monotonic()
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("pull-wait",
                     f"target={target_id} anchor={anchor[0]},{anchor[1]}")

    def pulled_aside(self, client: AtrinikClient, obj,
                     distance: int) -> bool:
        """Whether a pull set-aside still hides this monster from targeting.

        It ends only when it expires or the monster arrives within two
        tiles, where a melee attacker must be: a pulled orc that arrives late
        is fought, not ignored while she commits to its packmate. Standing
        within its detection radius does not end it, or she would walk up to
        a monster that is not alone and pull its packmate too. Combat text
        does not end it either: it names attackers only by species, so a
        packmate's arrow or a stale line from an earlier kill would release
        it and walk her into the pack.
        """
        expiry = self._pull_set_aside.get(obj.target_id, 0.0)
        if expiry <= time.monotonic() or distance <= 2:
            self._pull_set_aside.pop(obj.target_id, None)
            return False
        return True

    def pull_waiting(self, target_id: int) -> bool:
        return bool(self._pull_wait_since and
                    self._pull_anchor is not None and
                    self._pull_anchor[0] == target_id)

    def target_anchor(self, client: AtrinikClient,
                      target_id: int) -> tuple[int, int] | None:
        """The world anchor of a pulled target on this map, if any."""
        anchor = self._pull_anchor
        if (anchor is None or anchor[0] != target_id or
                anchor[1] != client.state.map.path):
            return None
        return anchor[2], anchor[3]

    async def step_toward_anchor(self, client: AtrinikClient, x: int, y: int,
                                 obj) -> bool:
        """Take one step back toward the pull anchor, never toward the target."""
        anchor = self.target_anchor(client, obj.target_id)
        m = client.state.map
        if anchor is None:
            return False
        now = time.monotonic()
        if self._kite_step_pending(client, obj.target_id, now):
            return True
        remaining = max(abs(anchor[0] - m.world_x),
                        abs(anchor[1] - m.world_y))
        if not remaining:
            return False
        cx, cy = m.width // 2, m.height // 2
        target_distance = max(abs(x - cx), abs(y - cy))
        steps = []
        for direction, (dx, dy) in c.DIRECTION_DELTAS.items():
            if not direction:
                continue
            nx, ny = cx + dx, cy + dy
            world_x, world_y = m.world_x + dx, m.world_y + dy
            anchor_distance = max(abs(anchor[0] - world_x),
                                  abs(anchor[1] - world_y))
            if (anchor_distance >= remaining or
                    max(abs(x - nx), abs(y - ny)) < target_distance or
                    (m.path, world_x, world_y) in self._kite_blocked or
                    not self.within_farm_map(client, nx, ny) or
                    not self.retreat_tile_walkable(m.path, world_x, world_y)):
                continue
            tile = m.tiles.get((nx, ny))
            if tile is not None and tile.targets:
                continue
            steps.append((anchor_distance, random.random(),
                          direction, world_x, world_y))
        if not steps:
            return False
        _, _, direction, world_x, world_y = min(steps)
        await client.clear_actions()
        await client.move(direction, run=False)
        self._kite_step_attempt = (
            m.path, m.world_x, m.world_y, world_x, world_y, now,
            obj.target_id)
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("pull-anchor-step",
                     f"target={obj.target_id} step={world_x},{world_y}")
        return True

    async def post_pull_wait(self, client: AtrinikClient, x: int, y: int,
                             obj) -> bool:
        """Hold at the anchor for a pulled target, then approach only if alone.

        Walking to a pulled target that did not come led Sera into its pack.
        Returns True while holding or once the target is set aside.
        """
        if not self.pull_waiting(obj.target_id):
            return False
        now = time.monotonic()
        m = client.state.map
        distance = max(abs(x - m.width // 2), abs(y - m.height // 2))
        # Only arrival (handled by the caller) or the timeout ends the wait.
        # Combat text cannot say which same-species monster hit her, so a
        # ranged target shooting her waits it out; safety and the pack-split
        # retreat still react to the damage.
        if now - self._pull_wait_since < self.PULL_WAIT_SECONDS:
            await self.step_toward_anchor(client, x, y, obj)
            return True
        self._pull_wait_since = 0.0
        recorder = getattr(client, "record_action", None)
        if self._lone_target(client, (distance, x, y, obj), (x, y)):
            if recorder is not None:
                recorder("pull-wait-approach", f"target={obj.target_id}")
            return False
        await client.clear_actions()
        await client.set_combat(False)
        clear_target = getattr(client, "clear_target", None)
        if clear_target is not None:
            await clear_target()
        self._pull_set_aside[obj.target_id] = (
            now + self.PULL_SET_ASIDE_SECONDS)
        self.release_engagement(obj.target_id)
        log.info("pulled target %s did not come and is not alone; "
                 "setting it aside for %.0fs", obj.target_id,
                 self.PULL_SET_ASIDE_SECONDS)
        if recorder is not None:
            recorder("pull-wait-set-aside", f"target={obj.target_id}")
        return True

    # Bow training: how far she shoots (a short bow's arrow flies 9
    # squares), and how long an apply of the bow or arrows may stay
    # unanswered; then it was refused, and the bow is left alone.
    BOW_RANGE = 9
    # She takes the bow out only this far above her heal line, and keeps it
    # in hand down to the line.
    BOW_HEALTH_MARGIN = 0.08
    BOW_APPLY_SECONDS = 3.0
    BOW_REFUSED_SECONDS = 600.0
    # How often the same reason not to shoot is recorded (_no_bow).
    BOW_REASON_SECONDS = 1800.0
    # A held bow not used for this long goes away; a fight not shot at for
    # BOW_FIGHT_GAP_SECONDS is over.
    BOW_IDLE_SECONDS = 3.0
    BOW_FIGHT_GAP_SECONDS = 10.0
    # A target shot at and let go of is no reason to measure nothing for
    # longer than this while it stands in view (bow_training_now).
    BOW_WORN_SECONDS = 60.0
    # A target whose health reached no new low for this long is fought with
    # her weapon for BOW_GIVE_UP_SECONDS. The kill itself has no limit: at
    # archery 1 one takes about three minutes.
    BOW_NO_PROGRESS_SECONDS = 45.0
    BOW_GIVE_UP_SECONDS = 300.0
    # No second arrow within this long of the last: the server's timer (12
    # ticks for a short bow) may not have been reported yet.
    BOW_SHOT_GAP_SECONDS = 1.0

    # Her arrows in a corpse: how far she goes for them, how long at most,
    # how long an emptied corpse's last arrows may take to show, and when a
    # target still alive has got away with them.
    ARROW_CORPSE_RANGE = 15
    ARROW_COLLECT_SECONDS = 60.0
    ARROW_SHOW_SECONDS = 3.0
    ARROW_TARGET_SECONDS = 120.0
    # Out of view this long beside a corpse, it is dead: a map update can
    # leave a living one out for a moment.
    ARROW_GONE_SECONDS = 2.0

    def _track_arrows(self, client: AtrinikClient, now: float) -> None:
        """Follow the arrows she shot at one target until they are back, or
        will not be, and record it (``bow-arrows``). Until then she starts no
        other kill with the bow (bow_training_shot)."""
        out = self._arrows_out
        if out is None:
            return
        m = client.state.map
        cx, cy = m.width // 2, m.height // 2
        for x, y, obj in m.targets(friendly=False):
            if obj.target_id == out.target_id:
                # Alive, whatever a corpse on its square made of it.
                out.key = (m.path, m.world_x + x - cx, m.world_y + y - cy)
                out.seen_at, out.died_at, out.done_at = now, 0.0, 0.0
                break
        if not out.died_at:
            if now - out.seen_at >= self.ARROW_GONE_SECONDS:
                # Killed while she fought another (a storm): its corpse lies
                # where it was last seen.
                if out.key is not None and out.key[0] == m.path:
                    tile = m.tiles.get((cx + out.key[1] - m.world_x,
                                        cy + out.key[2] - m.world_y))
                    if tile is not None and any(
                            "corpse" in map_object_semantic(client, obj).casefold()
                            for obj in tile.objects.values()):
                        out.died_at = now
                        self._ignored_corpse_tiles.discard(out.key)
                        if self.corpse_tile_standable(*out.key):
                            self._suspected_corpse_tiles.setdefault(out.key, (now, 0))
            if not out.died_at and now - out.shot_at > self.ARROW_TARGET_SECONDS:
                self._settle_arrows(client, "target not killed")
            return
        if self._arrows_missing(client, out) <= 0:
            self._settle_arrows(client, "collected")
        elif now - out.died_at > self.ARROW_COLLECT_SECONDS:
            self._settle_arrows(client, "not collected in time")
        elif out.key in self._suspected_corpse_tiles or corpse_looter(client).busy(client):
            out.done_at = 0.0
        elif not out.done_at:
            out.done_at = now
        elif now - out.done_at > self.ARROW_SHOW_SECONDS:
            self._settle_arrows(client, "corpse done")

    @staticmethod
    def _arrows_missing(client: AtrinikClient, out: ArrowsOut) -> int:
        from . import builds
        return out.carried - builds.arrow_count(builds.training_arrows(
            client.state.inventory, builds.training_level(client.state)))

    def _settle_arrows(self, client: AtrinikClient, result: str) -> None:
        from . import builds
        out, self._arrows_out = self._arrows_out, None
        recorder = getattr(client, "record_action", None)
        if out is None or recorder is None:
            return
        lost = max(0, self._arrows_missing(client, out))
        gained = max(0, builds.skill_experience(client.state) - out.experience)
        load = f" load={InventoryPolicy().weight_ratio(client):.0%}" if lost else ""
        recorder("bow-arrows", f"{result}: target={out.name} lost={lost} of {out.carried} "
                               f"archery-xp={gained}{load}")

    def _bow_wake_at(self, client: AtrinikClient) -> float:
        """When the server takes her next arrow, for the engine to tick just
        then (TaskEngine.sleep_seconds); 0 with no kill under way."""
        fight = self._bow_fight
        if fight is None:
            return 0.0
        observed = float(getattr(client.state, "stat_observed_at", {}).get(
            "action_time", 0.0) or 0.0)
        return max(fight.shot_at + self.BOW_SHOT_GAP_SECONDS, observed + float(
            client.state.stats.get("action_time", 0) or 0) + HEAL_TIMER_MARGIN)

    def bow_in_hand(self) -> bool:
        """Whether bow training readied, used or put away the bow just now
        (BOW_IDLE_SECONDS): the loadout upkeep leaves it alone."""
        return (time.monotonic() - max(self._bow_step_at, self._bow_put_away_at) <=
                self.BOW_IDLE_SECONDS)

    def bow_training_now(self, client: AtrinikClient) -> bool:
        """Whether a training kill is under way: its slow XP says nothing
        about the spot (FarmCircuitTask._observe_underperforming_spot). Nor
        does a kill her arrows began and her weapon ends: it lasts until the
        target is neither fought nor in view, and BOW_IDLE_SECONDS more for
        its XP to arrive. One she let go of counts for BOW_WORN_SECONDS in
        view."""
        now = time.monotonic()
        target_id, until, fought_at = self._bow_worn
        if self._bow_fight is not None:
            return True
        if not target_id:
            return False
        if self._engaged_target is not None and self._engaged_target[0] == target_id:
            fought_at = now
        if (fought_at == now or now - fought_at <= self.BOW_WORN_SECONDS and
                any(obj.target_id == target_id
                    for _, _, obj in client.state.map.targets(friendly=False))):
            self._bow_worn = (target_id, now + self.BOW_IDLE_SECONDS, fought_at)
            return True
        if now < until:
            return True
        self._bow_worn = (0, 0.0, 0.0)
        return False

    def bow_training_shot(self, client: AtrinikClient, ratio: float) -> BowShot | None:
        """The creature she may shoot for archery experience now, or None
        (docs/AUTOPLAY.md, "Bow training").

        All of it must hold: her spot passes the encounter limits with her
        bow and without her shield (bow_spot_safe); her weapon's own rules
        fight here (graded_build) and no spell trains; she carries the kit
        (builds.training_kit); her health is above her heal line, by
        BOW_HEALTH_MARGIN when she has yet to take the bow out, and what the
        next burst needs (heal_first); her
        recall rod can fire here, and no recall is open or in flight; and
        exactly one hostile is in view, no caster and never above her level,
        whatever its spawn rolled (outclassed_ids), within BOW_RANGE with a
        clear flight path, on a square its corpse can be reached on."""
        from . import agenda, builds
        now = time.monotonic()
        least = self.safety.heal_below
        if now - self._bow_step_at > self.BOW_IDLE_SECONDS:
            # Not in hand: health about the line would swap it in and out.
            least = max(least, min(0.98, least + self.BOW_HEALTH_MARGIN))
        if (self.bow_spot_safe is None or now < self._bow_refused_until or
                not self.graded_build(client) or self.combat_spell or
                ratio <= least or
                recall_open(client) or self._recall_under_way() or
                self._emergency_recall_landing(client)):
            return None
        m = client.state.map
        cx, cy = m.width // 2, m.height // 2
        seen = {}
        for x, y, obj in m.targets(friendly=False):
            entry = (max(abs(x - cx), abs(y - cy)), x, y, obj)
            if obj.target_id not in seen or entry[0] < seen[obj.target_id][0]:
                seen[obj.target_id] = entry
        if len(seen) != 1:
            return None
        entry = next(iter(seen.values()))
        distance, x, y, obj = entry
        if (not 1 <= distance <= self.BOW_RANGE or
                self.ignore_unrequested_peaceful(client, obj) or
                now < self._bow_given_up.get(obj.target_id, 0.0) or
                not self.within_farm_map(client, x, y) or
                not self.target_tile_walkable(client, x, y) or
                not self.bullet_ray_clear(client, x, y, obj.target_id)):
            return None
        direction = self._attack_direction(cx, cy, x, y)
        # The server refuses a shot into a wall right beside her, in the
        # sent direction, whatever way the arrow then flies (bow.c).
        if self._ray_blocked_by_terrain(client, (cx, cy), c.DIRECTION_DELTAS[direction]):
            return None
        fight = self._bow_fight
        kit = (builds.training_kit(client.state, least=1)
               if fight is not None and fight.target_id == obj.target_id
               else builds.training_kit(client.state))
        if kit is None:
            from . import builds
            level = builds.training_level(client.state)
            if level:
                self._no_bow(client, "no short bow with her" if builds.training_bow(
                    client.state.inventory, level) is None else
                    f"fewer than {builds.MIN_AMMO} arrows with her")
            return None
        if ratio < self.heal_first(client, [entry], lesson=False):
            return None
        out = self._arrows_out
        if out is not None and out.died_at and out.target_id != obj.target_id:
            return None     # The last kill's arrows first (_track_arrows).
        if self.outclassed_ids is None or obj.target_id not in self.outclassed_ids(
                client, [entry], packs=False, gap=-1):
            name = obj.name or map_object_visual_name(client, obj) or "a creature"
            return self._no_bow(client, f"{name} casts, or may be above her level")
        if not agenda.ready_rod(client) or spell_blocked_here(client):
            return self._no_bow(client, "no recall by rod here")
        if not self.bow_spot_safe(client):
            return self._no_bow(client, "her spot is not rated safe with the bow")
        return BowShot(distance, x, y, obj, direction, kit[0], kit[1][0])

    def _no_bow(self, client: AtrinikClient, why: str) -> None:
        """Say why she leaves the bow she carries alone (``bow-training-no``),
        each reason once in BOW_REASON_SECONDS."""
        said = getattr(client, "bow_reasons_said", None)
        if not isinstance(said, dict):
            said = {}
            _set_client(client, "bow_reasons_said", said)
        now = time.monotonic()
        recorder = getattr(client, "record_action", None)
        if recorder is not None and now - said.get(why, float("-inf")) >= self.BOW_REASON_SECONDS:
            said[why] = now
            recorder("bow-training-no", why)

    async def keep_bow_training(self, client: AtrinikClient, shot: BowShot | None,
                                now: float) -> None:
        """Every tick: count her health lost in a training kill, and put the
        bow away once its rule no longer holds (or it goes unused), whatever
        she does next: with it in hand her shield protects nothing."""
        self._track_arrows(client, now)
        fight = self._bow_fight
        if fight is not None:
            hp = int(client.state.stats.get("hp", 0) or 0)
            fight.lost += max(0, fight.hp - hp)
            fight.hp = hp
            if now - fight.step_at > self.BOW_FIGHT_GAP_SECONDS:
                self.end_bow_fight(client, "stopped")
        if (self.allow_launchers or self.bow_spot_safe is None or recall_open(client) or
                now - self._bow_put_away_at <= self.BOW_IDLE_SECONDS or
                shot is not None and now - self._bow_step_at <= self.BOW_IDLE_SECONDS):
            return
        self._bow_step_at = float("-inf")
        self._bow_apply = (0, 0.0)
        bow = next((item for item in client.state.inventory
                    if item.item_type == c.TYPE_BOW and item.flags & c.ITEM_APPLIED), None)
        if bow is not None:
            self._bow_put_away_at = now
            await client.apply(bow.tag)

    async def bow_training_step(self, client: AtrinikClient, shot: BowShot) -> bool:
        """One tick of a whole kill with the bow: ready the arrows, then the
        bow, each by one apply, then an arrow each time the server takes one.
        False when she fights on without it."""
        now = time.monotonic()
        if any(item.item_type in (c.TYPE_ROD, c.TYPE_WAND) and
               item.flags & c.ITEM_APPLIED for item in client.state.inventory):
            # Its own put-away (restore_combat_loadout) is not confirmed yet:
            # her weapon until it is.
            return False
        target_id = shot.obj.target_id
        fight = self._bow_fight
        if fight is None or fight.target_id != target_id:
            if fight is not None:
                self.end_bow_fight(client, "stopped")
            from . import builds
            fight = self._bow_fight = BowFight(
                target_id, builds.training_level(client.state), shot.distance, now,
                int(client.state.stats.get("hp", 0) or 0), progress_at=now,
                name=(shot.obj.name or map_object_visual_name(client, shot.obj) or
                      "a creature"))
            await client.clear_actions()
        self._bow_step_at = fight.step_at = now
        self.remember_engagement(client, shot.x, shot.y, target_id)
        await self.hold_caster_combat_off(client, now)
        if getattr(client.state, "combat", False):
            await client.set_combat(False)
        for item in (shot.arrows, shot.bow):
            if item.flags & c.ITEM_APPLIED:
                continue
            tag, sent_at = self._bow_apply
            if tag != item.tag:
                self._bow_apply = (item.tag, now)
                if item is shot.bow:
                    # Not in hand, so its last put-away is confirmed: the
                    # next one goes at once (keep_bow_training).
                    self._bow_put_away_at = float("-inf")
                await client.apply(item.tag)
            elif now - sent_at > self.BOW_APPLY_SECONDS:
                # Refused (cursed, above her level), or never answered. Not
                # sent again: a second apply of a readied bow puts it away.
                self._bow_refused_until = now + self.BOW_REFUSED_SECONDS
                self._bow_step_at = float("-inf")
                self.end_bow_fight(client, f"refused {item.name}")
                return False
            fight.progress_at = now
            self._last_action = now
            return True
        self._bow_apply = (0, 0.0)
        target_hp = int(shot.obj.target_hp or 0)
        if target_hp <= 0 and getattr(client.state, "target_id", 0) == target_id:
            target_hp = int(client.state.stats.get("target_hp", 0) or 0)
        if 0 < target_hp < fight.target_hp:
            fight.target_hp, fight.progress_at = target_hp, now
        elif now - fight.progress_at > self.BOW_NO_PROGRESS_SECONDS:
            self._bow_given_up[target_id] = now + self.BOW_GIVE_UP_SECONDS
            self._bow_step_at = float("-inf")
            self.end_bow_fight(client, "gave up")
            return False
        if (getattr(client.state, "target_id", 0) != target_id and
                not await select_target(client, shot.x, shot.y, target_id)):
            self.release_engagement(target_id)
            return True
        if (now - fight.shot_at < self.BOW_SHOT_GAP_SECONDS or
                effective_action_time(client, now - HEAL_TIMER_MARGIN) or
                heal_waiting(client)):
            return True
        if self._arrows_out is None or self._arrows_out.target_id != target_id:
            from . import builds
            self._settle_arrows(client, "target let go")
            self._arrows_out = ArrowsOut(
                target_id, fight.name, builds.arrow_count(builds.training_arrows(
                    client.state.inventory, builds.training_level(client.state))),
                builds.skill_experience(client.state), now)
        self._arrows_out.shot_at = now
        # By its tag: the server fires it only while it is the readied one.
        await client.fire(shot.direction, shot.bow.tag)
        fight.shots += 1
        fight.shot_at = now
        self._bow_worn = (target_id, now + self.BOW_IDLE_SECONDS, now)
        return True

    def end_bow_fight(self, client: AtrinikClient, result: str) -> None:
        """Record a training kill, or its end without one (``bow-training``),
        so the trial can be measured; one that never shot only if refused."""
        fight, self._bow_fight = self._bow_fight, None
        recorder = getattr(client, "record_action", None)
        if fight is None or recorder is None or not (
                fight.shots or result.startswith("refused")):
            return
        recorder("bow-training",
                 f"{result}: target={fight.name} archery={fight.archery} shots={fight.shots} "
                 f"seconds={time.monotonic() - fight.started_at:.0f} "
                 f"health-lost={fight.lost} distance={fight.distance} "
                 f"target-health={min(100, fight.target_hp)}%")

    async def ranged_pull(self, client: AtrinikClient,
                          targets: list[tuple]) -> bool:
        """Aggro one aligned distant target before walking into its pack."""
        now = time.monotonic()
        if now - self._last_pull_at < 2.5:
            return False
        m = client.state.map
        cx, cy = m.width // 2, m.height // 2
        aligned = []
        isolated = []
        all_hostiles = list(m.targets(friendly=False))
        direction_spell = Item(
            0, extra={"flags": c.SPELL_DESC_DIRECTION})
        spell = self.pull_spell_item(client)
        spell_ready = bool(
            spell is not None and
            self.offensive_spell_affordable(client, spell))
        # An aimed spell pulls from where she stands, at any angle with a
        # clear path; launchers and other spells need an exact line. So does
        # a fielded caster's cone (the server aims it at the target), which
        # reaches no farther than her cone range.
        cone_pull = self.fielded_cone(spell)
        aimed_pull = spell_ready and (
            aimed_projectile_spell(spell) or cone_pull)
        reach = self.CONE_MAX_RANGE if cone_pull else 7
        for distance, x, y, obj in targets:
            if not 2 < distance <= reach:
                continue
            direction = self.spell_fire_direction(
                direction_spell, x, y, cx, cy)
            if self.lone_pull_candidate(client, (distance, x, y, obj)):
                entry = (distance, x, y, obj, direction)
                isolated.append(entry)
                if aimed_pull:
                    aimed = self.aimed_fire_direction(
                        client, spell, x, y, obj.target_id)
                    if aimed is not None:
                        aligned.append((distance, x, y, obj, aimed))
                elif (direction is not None and
                        (not self.neutral_targets or
                         self.projectile_line_clear(
                             client, x, y, obj.target_id))):
                    aligned.append(entry)
        # Launcher eligibility is a durable build choice, not merely a
        # consequence of whether this leg currently trains with a spell.  If
        # ranged pressure is disabled, approach with the shielded melee
        # loadout instead of briefly readying an untrained launcher and
        # suppressing shield protections.
        # A launcher pull would hand the bow a share of a training kill.
        allow_launcher = (self.allow_launchers and
                          not self.spell_only_training(client))
        launcher = next((item for item in client.state.inventory
                         if allow_launcher and
                         item.item_type == c.TYPE_BOW and
                         item.flags & c.ITEM_APPLIED), None)
        if allow_launcher and launcher is None:
            launcher = next((item for item in client.state.inventory
                             if item.item_type == c.TYPE_BOW), None)
        def compatible_ammunition(item: Item) -> bool:
            if (launcher is None or item.item_type != c.TYPE_ARROW or
                    not self.inventory_policy.identified(item)):
                return False
            launcher_name = launcher.name.casefold()
            ammo_name = item.name.casefold()
            if "crossbow" in launcher_name:
                return "bolt" in ammo_name
            if "bow" in launcher_name:
                return "arrow" in ammo_name and "bolt" not in ammo_name
            if "sling" in launcher_name:
                return "stone" in ammo_name or "bullet" in ammo_name
            return True
        ammo = next((
            item for item in client.state.inventory
            if item.flags & c.ITEM_APPLIED and
            compatible_ammunition(item)), None)
        if not spell_ready and launcher is not None and ammo is None:
            ammo = max(
                (item for item in client.state.inventory
                 if compatible_ammunition(item)),
                key=lambda item: (
                    "accuracy" not in item.name.casefold(),
                    item.quantity, -item.quality),
                default=None)
            if ammo is not None:
                await client.apply(ammo.tag)
                self._last_action = now
                recorder = getattr(client, "record_action", None)
                if recorder is not None:
                    recorder("pull-ammo-equip", ammo.name)
                return True
        pull_source_ready = bool(
            (spell is not None and
             self.offensive_spell_affordable(client, spell)) or
            (launcher is not None and ammo is not None))
        if not aligned and isolated and pull_source_ready:
            # Passive targets do not close the gap until damaged. Walk
            # laterally into one of the eight exact FIRE lines instead of
            # approaching straight into melee range. Each tick must strictly
            # improve alignment and preserve at least a two-tile buffer.
            alignment_steps = []
            for distance, x, y, obj, _ in isolated:
                target_dx, target_dy = x - cx, y - cy
                current_error = min(
                    abs(target_dx), abs(target_dy),
                    abs(abs(target_dx) - abs(target_dy)))
                for move_direction, (step_x, step_y) in (
                        c.DIRECTION_DELTAS.items()):
                    if not move_direction:
                        continue
                    next_cx, next_cy = cx + step_x, cy + step_y
                    next_distance = max(
                        abs(x - next_cx), abs(y - next_cy))
                    if not 3 <= next_distance <= reach:
                        continue
                    fire_direction = self.spell_fire_direction(
                        direction_spell, x, y, next_cx, next_cy)
                    if (fire_direction is not None and
                            self.neutral_targets and
                            not self.projectile_line_clear(
                                client, x, y, obj.target_id,
                                origin_x=next_cx, origin_y=next_cy)):
                        continue
                    next_dx, next_dy = x - next_cx, y - next_cy
                    next_error = min(
                        abs(next_dx), abs(next_dy),
                        abs(abs(next_dx) - abs(next_dy)))
                    if fire_direction is None and next_error >= current_error:
                        continue
                    world_x = m.world_x + step_x
                    world_y = m.world_y + step_y
                    if (self.map_node is not None and
                            (not self.map_node.walkable(world_x, world_y) or
                             (world_x, world_y) in self.map_node.occupied)):
                        continue
                    if (self.map_node is None and
                            not self.within_farm_map(
                                client, next_cx, next_cy)):
                        continue
                    tile = m.tiles.get((next_cx, next_cy))
                    if tile is not None and tile.targets:
                        continue
                    separation = min((
                        max(abs(other_x - next_cx),
                            abs(other_y - next_cy))
                        for other_x, other_y, other in all_hostiles
                        if other.target_id != obj.target_id), default=99)
                    alignment_steps.append((
                        fire_direction is None, next_error, -separation,
                        abs(next_distance - distance), random.random(),
                        move_direction, obj.target_id, fire_direction))
            if alignment_steps:
                (*_, move_direction, target_id,
                 fire_direction) = min(alignment_steps)
                await client.clear_actions()
                await client.set_combat(False)
                await client.move(move_direction, run=False)
                self._last_action = now
                recorder = getattr(client, "record_action", None)
                if recorder is not None:
                    recorder(
                        "ranged-pull-align",
                        f"target={target_id} direction={move_direction} "
                        f"fire-direction={fire_direction or 0}")
                return True
        if not aligned:
            return False
        _, x, y, obj, direction = min(
            aligned, key=lambda value: value[0])
        if spell_ready:
            assert spell is not None
            if cone_pull:
                # The cone goes once the server takes a cast.
                shot = self.finisher_cone_shot(client, x, y, obj.target_id)
                if (shot is None or not self.cast_timer_ready(client, now) or
                        not await self.send_cone_cast(client, spell, shot)):
                    return False
                self.remember_engagement(client, x, y, obj.target_id)
                self.begin_pull_wait(
                    client, obj.target_id, self.pull_anchor(client, x, y))
                self._last_pull_at = self._last_action = now
                return True
            await client.clear_actions()
            await client.set_combat(False)
            if not await select_target(client, x, y, obj.target_id):
                return False
            self.remember_engagement(client, x, y, obj.target_id)
            await client.fire(direction, spell.tag)
            self.commit_offensive_spell(client, spell)
            self.begin_pull_wait(
                client, obj.target_id, self.pull_anchor(client, x, y))
            self._last_pull_at = self._last_action = now
            return True
        if launcher is not None and ammo is not None:
            if not launcher.flags & c.ITEM_APPLIED:
                await client.apply(launcher.tag)
            else:
                await client.clear_actions()
                await client.set_combat(False)
                if not await select_target(client, x, y, obj.target_id):
                    return False
                self.remember_engagement(client, x, y, obj.target_id)
                await client.fire(direction, launcher.tag)
                self.begin_pull_wait(
                    client, obj.target_id, self.pull_anchor(client, x, y))
                self._last_pull_at = now
            self._pull_launcher_tag = launcher.tag
            self._last_action = now
            return True
        return False

    # A retreat square learned as blocked is tried again after this long.
    RETREAT_BLOCKED_SECONDS = 30.0

    def retreat_ack_pending(self, client: AtrinikClient,
                            now: float | None = None) -> bool:
        """Resolve or wait for the one outstanding direct retreat step."""
        m = client.state.map
        now = time.monotonic() if now is None else now
        position = (m.path, m.world_x, m.world_y)
        # What held a step back passes: a creature moves on, a paralysis ends.
        for square, since in list(self._retreat_blocked_at.items()):
            if now - since >= self.RETREAT_BLOCKED_SECONDS:
                del self._retreat_blocked_at[square]
                self._retreat_blocked.discard(square)
        if self._retreat_attempt is not None:
            path, from_x, from_y, to_x, to_y, sent_at = self._retreat_attempt
            if position == (path, to_x, to_y):
                self._retreat_attempt = None
            elif (position != (path, from_x, from_y) or
                  now - sent_at >= movement_ack_timeout(client)):
                # Paralysed, the server takes no step: that square is no
                # obstacle, and the wait ends all the same (a heal is next).
                if not ailments.active(client.state, "paralysis"):
                    self._retreat_blocked.add((path, to_x, to_y))
                    self._retreat_blocked_at[path, to_x, to_y] = now
                self._retreat_attempt = None
            else:
                return True
        return False

    # Retreat steps with an attacker still adjacent before Sera turns to fight
    # it, and the health share below which she keeps running regardless.
    PURSUIT_STAND_STEPS = 3
    STAND_HEALTH_FLOOR = 0.35
    # Retreat steps further apart than this are not one pursuit.
    PURSUIT_WINDOW_SECONDS = 6.0

    def out_healed(self, client: AtrinikClient, ratio: float,
                   hostile_contact: bool) -> bool:
        """Whether heals losing the fight keep her disengaging.

        It starts, from the flee threshold down and under hostile contact,
        when heals_losing says so, and is recorded once
        (``out-healed-disengage``). The kinds that hit her in its window
        are then out of her league (out_of_league). It lasts
        OUT_HEALED_HOLD_SECONDS past her last hit, and ends at once above
        the heal threshold.
        """
        now = time.monotonic()
        if self._out_healed_until > now:
            if ratio > self.safety.heal_below:
                self._out_healed_until = 0.0
                return False
            if hostile_contact:
                self._out_healed_until = now + self.OUT_HEALED_HOLD_SECONDS
            return True
        if (not hostile_contact or ratio > self.safety.flee_below or
                not heals_losing(client, self.OUT_HEALED_CEILING,
                                 self.OUT_HEALED_WINDOW_SECONDS)):
            return False
        self._out_healed_until = now + self.OUT_HEALED_HOLD_SECONDS
        kinds = sorted(recent_hostile_attackers(
            client, seconds=self.OUT_HEALED_WINDOW_SECONDS))
        store = getattr(client, "out_of_league_kinds", None)
        if store is None:
            store = client.out_of_league_kinds = {}
        for kind in kinds:
            store[kind] = now + self.OUT_OF_LEAGUE_SECONDS
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("out-healed-disengage",
                     f"hp={ratio:.0%} kinds={','.join(kinds) or 'unknown'}")
        return True

    @staticmethod
    def _kind_key(value: str) -> str:
        """A creature kind, normalized: case, underscores and word order."""
        value = re.sub(r"\.\d+$", "", str(value).casefold().replace("_", " "))
        return " ".join(sorted(value.split()))

    @classmethod
    def out_of_league(cls, client: AtrinikClient, obj) -> bool:
        """Whether this creature's kind out-healed her lately (out_healed).

        The kind is matched exactly, by its name or visual name (a mark for
        "rat" is not one for "pirate"). Kept on the client, so a rebuilt
        farm task (a failure review) still knows; expired kinds are
        forgotten.
        """
        store = getattr(client, "out_of_league_kinds", None)
        if not store:
            return False
        now = time.monotonic()
        for kind, until in list(store.items()):
            if until <= now:
                store.pop(kind, None)
        names = {cls._kind_key(obj.name),
                 cls._kind_key(map_object_visual_name(client, obj))}
        return any(cls._kind_key(kind) in names for kind in store)

    def out_of_league_idle(self, client: AtrinikClient, obj,
                           hostile_contact: bool) -> bool:
        """An out-of-league creature that is not hitting her: not fought.

        Only one whose kind hit her in this contact may be fought.
        """
        if not self.out_of_league(client, obj):
            return False
        if not hostile_contact:
            return True
        names = {self._kind_key(obj.name),
                 self._kind_key(map_object_visual_name(client, obj))}
        return not any(self._kind_key(name) in names
                       for name in recent_hostile_attackers(client))

    def out_healed_running(self, client: AtrinikClient, now: float) -> bool:
        """Whether she is running from losing heals (out_healed): the
        disengage holds, she has a usable heal, and a gain-only retreat
        found a gaining step within OUT_HEALED_GAIN_SECONDS. Without a heal
        or a way out, standing is her defence, as before."""
        return (self._out_healed_until > now and
                now - self._out_healed_gain_at <= self.OUT_HEALED_GAIN_SECONDS
                and self.safety._usable_heal(client) is not None)

    # The cleared trail keeps squares this long, and at most this many
    # (note_trail).
    TRAIL_SECONDS = 300.0
    TRAIL_SQUARES = 200
    # A spawn whose radius held a trail square this recently is no hazard
    # (retreat_hazards).
    TRAIL_QUIET_SECONDS = 60.0

    def loot_contact_harmless(self, client: AtrinikClient) -> bool:
        """CorpseLooter hook: whether the contact on her cannot hurt her
        (harmless_contact, by this farm's outclassed_ids, which its walk
        sets), so a corpse is looted under it."""
        return harmless_contact(client, self.outclassed_ids)

    def under_hostile_contact(self, client: AtrinikClient,
                              seconds: float = 3.0) -> bool:
        """Whether something is on her: a hit or miss within ``seconds``
        that no kill has resolved, or an attacker beside her (her engaged
        target, or a kind whose hits of the last 10 s name it)."""
        if unresolved_hostile_contact(client, seconds):
            return True
        m = client.state.map
        cx, cy = m.width // 2, m.height // 2
        engaged_id = self._engaged_target[0] if self._engaged_target else 0
        attackers = recent_hostile_attackers(client)
        for x, y, obj in m.targets(friendly=False):
            if max(abs(x - cx), abs(y - cy)) > 1 or not obj.target_id:
                continue
            if obj.target_id == engaged_id:
                return True
            semantic = map_object_semantic(client, obj).casefold()
            if any(_same_semantic_identity(name, semantic)
                   for name in attackers):
                return True
        return False

    def note_trail(self, client: AtrinikClient) -> None:
        """Remember her square as cleared trail while nothing is on her.

        The farm's own ticks and its walk (NavigateThenTask) call this, so
        the trail holds the way she came in. A retreat prefers it
        (low_health_retreat): those squares woke nothing when she crossed
        them.
        """
        m = client.state.map
        node = self.map_node
        if (self.way_in is None and node is not None and
                node.path == m.path):
            self.way_in = (m.path, m.world_x, m.world_y)
        if self.under_hostile_contact(client):
            self._safe_hold = None
            return
        now = time.monotonic()
        self.note_safe_square(client, now)
        self._cleared_trail[(m.path, m.world_x, m.world_y)] = now
        if len(self._cleared_trail) > self.TRAIL_SQUARES:
            kept = sorted(self._cleared_trail.items(),
                          key=lambda item: item[1])[-self.TRAIL_SQUARES:]
            self._cleared_trail = dict(kept)
        if (self._cleared_trail and
                min(self._cleared_trail.values()) < now - self.TRAIL_SECONDS):
            self._cleared_trail = {
                key: seen for key, seen in self._cleared_trail.items()
                if seen >= now - self.TRAIL_SECONDS}

    # A square held this long with no hostile within its detection radius
    # is a safe square (note_safe_square); a trip keeps at most this many,
    # the most recently confirmed.
    SAFE_HOLD_SECONDS = 10.0
    SAFE_SQUARES = 64

    def note_safe_square(self, client: AtrinikClient, now: float) -> None:
        """Remember her square as safe once she has held it for
        SAFE_HOLD_SECONDS with nothing on her (note_trail's caller checks
        that) and no hostile in view within its detection radius: a rest
        between pulls, a wait for the next spawn, a quiet stretch of her
        walk in. The retreat routes back to one (safe_retreat_choice)."""
        m = client.state.map
        cx, cy = m.width // 2, m.height // 2
        if any(max(abs(x - cx), abs(y - cy)) <=
               self.detection_radius(client, obj)
               for x, y, obj in m.targets(friendly=False)
               if not self.authored_peaceful(client, obj) and
               not self.ignore_unrequested_peaceful(client, obj)):
            self._safe_hold = None
            return
        key = (m.path, m.world_x, m.world_y)
        if self._safe_hold is None or self._safe_hold[0] != key:
            self._safe_hold = (key, now)
            return
        if now - self._safe_hold[1] < self.SAFE_HOLD_SECONDS:
            return
        self._safe_squares[key] = now
        if len(self._safe_squares) > self.SAFE_SQUARES:
            kept = sorted(self._safe_squares.items(),
                          key=lambda item: item[1])[-self.SAFE_SQUARES:]
            self._safe_squares = dict(kept)

    def safe_seam_squares(self, client: AtrinikClient) -> frozenset:
        """The farm map's edge squares (walkable, unoccupied) on each side
        tiled to a map with no aggressive spawn: a way off the farm that
        leads nowhere hostile, unlike the seam onto world_17_74 at 16:15.
        Corners count only through their sides."""
        node = self.map_node
        graph = getattr(client, "world_graph", None)
        if node is None or graph is None or not node.terrain:
            return frozenset()
        if (self._safe_seam_cache is not None and
                self._safe_seam_cache[0] == node.path):
            return self._safe_seam_cache[1]
        spawns = getattr(graph, "named_spawns", {}) or {}
        squares = set()
        for (side_x, side_y), other in self.seam_neighbours(client).items():
            if side_x and side_y:
                continue
            if any(not spawn.peaceful
                   for spawn in spawns.get(other.path, ())):
                continue
            if side_x:
                x = 0 if side_x < 0 else node.width - 1
                edge = ((x, y) for y in range(node.height))
            else:
                y = 0 if side_y < 0 else node.height - 1
                edge = ((x, y) for x in range(node.width))
            squares.update(point for point in edge
                           if node.walkable(*point) and
                           point not in node.occupied)
        found = frozenset(squares)
        self._safe_seam_cache = (node.path, found)
        return found

    def safe_retreat_choice(self, client: AtrinikClient, threats, hazards,
                            *, gain_only: bool = False):
        """The first step of the walk back to a safe square, as a
        low_health_retreat choice, or None.

        Used when no step gains distance (a corner, a map edge) or the
        best one crosses a seam. The goal is the nearest remembered safe
        square of this map (note_safe_square); only with none reachable
        the way in or an edge square onto a map with no aggressive spawn
        (safe_seam_squares), never a seam into the unknown. The walk
        (safe_square_route) keeps out of every hazard radius she is not
        already in (retreat_hazards) and pays for each square beside a
        threat. ``gain_only`` takes it only when the step itself gains
        distance from the nearest threat. Sets _safe_route_note for the
        decision record.
        """
        self._safe_route_note = None
        node = self._current_map_node(client)
        if node is None or not threats:
            return None
        m = client.state.map
        cx, cy = m.width // 2, m.height // 2
        start = (m.world_x, m.world_y)
        threat_world = [(m.world_x + x - cx, m.world_y + y - cy)
                        for x, y in threats]
        hazard_world = [(m.world_x + x - cx, m.world_y + y - cy, radius)
                        for x, y, radius in hazards]
        blocked = {(x, y) for path, x, y in self._retreat_blocked
                   if path == m.path}
        remembered = [(x, y) for path, x, y in self._safe_squares
                      if path == m.path]
        exits = set(self.safe_seam_squares(client))
        if self.way_in is not None and self.way_in[0] == m.path:
            exits.add(self.way_in[1:])
        if start in exits or start in remembered:
            # Already there: the ordinary ranking (a seam step onto a safe
            # side included) or the breakout decides, not a shuffle to the
            # next such square.
            return None
        # One search a call: the remembered squares outrank the exits,
        # the nearer of each first.
        remembered_set = set(remembered)
        if not remembered_set and not exits:
            return None
        route = safe_square_route(
            node, start, remembered_set | exits, threats=threat_world,
            hazards=hazard_world, blocked=blocked,
            best=lambda point: int(point in remembered_set), stop_at=1)
        if route is None or len(route) < 2:
            return None
        kind = "safe" if route[-1] in remembered_set else "exit"
        world_x, world_y = route[1]
        dx, dy = world_x - start[0], world_y - start[1]
        direction = next((value for value, delta in
                          c.DIRECTION_DELTAS.items()
                          if value and delta == (dx, dy)), 0)
        if not direction or any(
                (cx + dx, cy + dy) in body_squares(x, y, obj)
                for x, y, obj in m.targets()):
            return None
        separation = min(max(abs(cx + dx - x), abs(cy + dy - y))
                         for x, y in threats)
        nearest = min(max(abs(x - cx), abs(y - cy)) for x, y in threats)
        if separation < nearest or (gain_only and separation <= nearest):
            # Never closer to the nearest threat than she is.
            return None
        escape_depth, escape_area = retreat_mobility(
            node, (world_x, world_y),
            blocked=blocked | {start, *threat_world})
        self._safe_route_note = (kind, route[-1], len(route) - 1)
        on_trail = int((m.path, world_x, world_y) in self._cleared_trail)
        return (1, int(separation >= 2), 0, min(separation, 2), on_trail,
                separation, escape_depth, escape_area, 0, 0.0, direction,
                world_x, world_y)

    def retreat_hazards(self, client: AtrinikClient,
                        fight_ids: set[int]) -> list[tuple[int, int, int]]:
        """What a retreat step must not wake: (view x, view y, radius).

        Each visible hostile not in the fight (``fight_ids``, or within 2
        tiles of her) with its detection radius (none on a neutral farm),
        and each unengaged known resident spawn of the farm map
        (resident_spawns) with its authored radius. A spawn with a hostile
        in view within a tile of it is that hostile's (counted as itself,
        or in the fight), one within its radius of a hostile in the fight
        is taken to be that fighter's, and one in view whose radius held a
        cleared trail square within TRAIL_QUIET_SECONDS is empty or asleep.
        Live on world_16_74 her retreats from two treants ran past the
        other spawns and the pack grew to eight in 23 s.
        """
        m = client.state.map
        cx, cy = m.width // 2, m.height // 2
        visible = []
        fighters = []
        hazards = []
        for x, y, obj in m.targets(friendly=False):
            if (self.authored_peaceful(client, obj) or
                    self.ignore_unrequested_peaceful(client, obj)):
                continue
            visible.append((x, y))
            if (obj.target_id in fight_ids or
                    max(abs(x - cx), abs(y - cy)) <= 2):
                fighters.append((x, y))
                continue
            if self.neutral_targets:
                # On a neutral farm nothing acquires her by proximity.
                continue
            hazards.append((x, y, self.detection_radius(client, obj)))
        node = self.map_node
        if node is not None and node.path != m.path:
            return hazards
        now = time.monotonic()
        quiet = [(x, y) for (path, x, y), seen in self._cleared_trail.items()
                 if path == m.path and
                 now - seen <= self.TRAIL_QUIET_SECONDS]
        for spawn_x, spawn_y, radius in self.resident_spawns:
            view_x = cx + spawn_x - m.world_x
            view_y = cy + spawn_y - m.world_y
            if (view_x, view_y) in m.tiles and any(
                    max(abs(x - spawn_x), abs(y - spawn_y)) <= radius
                    for x, y in quiet):
                # In view with nobody near it (below), and she stood within
                # its radius lately with nothing on her: it is empty
                # (killed) or did not wake.
                if not any(max(abs(view_x - x), abs(view_y - y)) <= 1
                           for x, y in visible):
                    continue
            if any(max(abs(view_x - x), abs(view_y - y)) <= 1
                   for x, y in visible):
                continue
            if any(max(abs(view_x - x), abs(view_y - y)) <= radius
                   for x, y in fighters):
                continue
            hazards.append((view_x, view_y, radius))
        return hazards

    @staticmethod
    def pack_flee(flee_below: float, near: int) -> float:
        """The flee line for this many threats within 4 tiles: the farm
        tick's dynamic_flee, but for a fielded cone caster
        (pack_flee_line)."""
        return max(flee_below,
                   0.94 if near >= 3 else 0.80 if near >= 2 else 0.0)

    def pack_flee_line(self, client: AtrinikClient, pack: list | int) -> float:
        """The farm tick's flee line for this pack, the active threats
        within 4 tiles as (distance, x, y, object) (dynamic_flee, and the
        pursuit cast's floor): pack_flee, but a fielded cone caster who
        can cast and fights three or more with the cone (not a pack she
        would split, cone_pack_hopeless) has CONE_PACK_FLEE (owner
        decision, 2026-12-06), never below her own flee threshold."""
        if isinstance(pack, int):
            # A bare count: no pack to judge, so other builds' line.
            return self.pack_flee(self.safety.flee_below, pack)
        near = len(pack)
        if near >= 3:
            spell = self.cone_caster_spell(client)
            if (spell is not None and
                    not self.cone_pack_hopeless(client, pack, spell)):
                return max(self.safety.flee_below, self.CONE_PACK_FLEE)
        return self.pack_flee(self.safety.flee_below, near)

    # A retreat holds rather than shuffles (low_health_retreat) above her
    # heal line while the nearest threat is farther than this, in squares,
    # and no step gains on it; noted at most this often (seconds).
    RETREAT_HOLD_DISTANCE = 4
    # After a hold she farms on this long past that attacker's last hit.
    FARM_ON_SECONDS = 20.0
    RETREAT_HOLD_NOTE_SECONDS = 30.0

    async def low_health_retreat(self, client: AtrinikClient,
                                 gain_only: bool = False) -> bool:
        """Run one tile away from the visible pack, learning blocked steps.

        With ``gain_only`` (heals losing, see out_healed) only a step that
        takes her farther from the nearest threat counts, at once rather
        than at the fighting retreat's cadence, and with no stand or cast
        on the way. Without one it does nothing and returns False, before
        touching any latch, so the caller's healing and the usual retreat
        decide. It also returns False, letting a heal go first, while a
        step has gone unanswered for OUT_HEALED_ACK_WAIT_SECONDS, and when
        a heal is ready with none sent for OUT_HEALED_HEAL_GAP_SECONDS.
        Gain-only steps leave the pursuit count alone. While she is running
        from losing heals (out_healed_running), no call makes a pursued
        stand or cast, and a stand already latched ends; otherwise the
        ordinary retreat, stands among them, is unchanged.
        """
        m = client.state.map
        now = time.monotonic()
        attempt = self._retreat_attempt
        if self.retreat_ack_pending(client, now):
            return not (gain_only and attempt is not None and
                        now - attempt[5] >= self.OUT_HEALED_ACK_WAIT_SECONDS)
        cx, cy = m.width // 2, m.height // 2
        engaged_id = self._engaged_target[0] if self._engaged_target else 0
        proven_attackers = recent_hostile_attackers(client)
        visible_threats = [
            (x, y, obj) for x, y, obj in m.targets(friendly=False)
            if (not self.neutral_targets or
                obj.target_id == engaged_id or
                any(name in (
                    map_object_semantic(client, obj)
                ).casefold() for name in proven_attackers))]
        fight = combat_allowed(client) and not heal_waiting(client)
        breakout = None if gain_only else next((
            (x, y, obj) for x, y, obj in visible_threats
            if fight and obj.target_id == self._cornered_breakout_target and
            body_gap(x, y, obj, cx, cy) <= 1), None)
        ratio = (int(client.state.stats.get("hp", 0) or 0) /
                 max(1, int(client.state.stats.get("maxhp", 1) or 1)))
        out_healed = self.out_healed_running(client, now)
        # A gaining gain-only step normally clears the stand latch first;
        # out_healed here only guards against one left over.
        if (breakout is not None and self._stand_latch and
                (ratio <= self.STAND_HEALTH_FLOOR or out_healed)):
            # A stand chosen over a failing retreat ends at the critical
            # floor: run again rather than fight to the death. The
            # engagement stays, so recovery cannot rebind to a bystander.
            await client.set_combat(False)
            breakout = None
            self._cornered_breakout_target = 0
            self._stand_latch = False
        if breakout is not None and self.caster_rank(client, breakout[2]):
            # A caster beside her is fought first, latched fight or not.
            caster = next((
                (x, y, obj) for x, y, obj in visible_threats
                if body_gap(x, y, obj, cx, cy) <= 1 and
                not target_set_aside(client.state, obj.target_id) and
                not self.ignore_unrequested_peaceful(client, obj) and
                not self.caster_rank(client, obj)), None)
            if caster is not None:
                breakout = caster
                self._cornered_breakout_target = caster[2].target_id
        if breakout is not None:
            # With no walkable escape square, repeatedly alternating one
            # forced swing with combat-off retreat ticks makes neither
            # progress and lets the pack win. Keep attacking the selected
            # adjacent blocker until it dies or moves far enough to expose
            # the exit. Safety may still spend a newly regenerated heal on
            # intervening ticks, after which this latch restores the breakout.
            x, y, obj = breakout
            # A fielded cone caster with SP casts it instead of the sword.
            if await self.cone_stand(
                    client, self._stand_targets(client, visible_threats),
                    "pursued-stand" if self._stand_latch else
                    "cornered-breakout", ratio):
                return True
            self.remember_engagement(client, x, y, obj.target_id)
            await client.clear_actions()
            if await select_target(client, x, y, obj.target_id):
                self._note_melee_fallback(client, now)
                await client.set_combat(True, force=True)
                self._last_action = now
                return True
            # The blocker cannot be selected: fall back to retreating.
            self.release_engagement(obj.target_id)
            await client.set_combat(False)
        if self._cornered_breakout_target and not gain_only:
            self._cornered_breakout_target = 0
            self._stand_latch = False
        threats = [(x, y) for x, y, _ in visible_threats]
        origin = None
        if self._engaged_target is not None:
            _, target_path, target_x, target_y, observed_at = (
                self._engaged_target)
            origin = (target_path, target_x, target_y, observed_at)
        elif (self._last_threat_origin is not None and
              now - self._last_threat_origin[3] <= 20.0):
            origin = self._last_threat_origin
        if not threats and origin is not None:
            target_path, target_x, target_y, _ = origin
            if target_path == m.path:
                threats = [(cx + target_x - m.world_x,
                            cy + target_y - m.world_y)]
            else:
                current_grid = re.search(
                    r"/world_(-?\d+)_(-?\d+)(?:_|$)", m.path)
                target_grid = re.search(
                    r"/world_(-?\d+)_(-?\d+)(?:_|$)", target_path)
                if current_grid and target_grid:
                    grid_dx = ((int(current_grid.group(1)) >
                                int(target_grid.group(1))) -
                               (int(current_grid.group(1)) <
                                int(target_grid.group(1))))
                    grid_dy = ((int(current_grid.group(2)) >
                                int(target_grid.group(2))) -
                               (int(current_grid.group(2)) <
                                int(target_grid.group(2))))
                    # Put a synthetic threat toward the previous map seam;
                    # maximizing separation then runs farther into this map.
                    threats = [(cx - grid_dx, cy - grid_dy)]
        if not threats:
            return False
        if (not gain_only and len(threats) == 1 and
                self._last_retreat_step_at and
                now - self._last_retreat_step_at < max(
                    2.0, movement_ack_timeout(client))):
            # A fighting retreat needs a dodge cadence, not continuous
            # movement. Give the committed monster time to follow and Sera’s
            # automatic attack/heal cycle time to resolve between steps.
            return True
        if visible_threats:
            # Every square they stand on (body_squares), to keep clear of.
            threats = [square for x, y, obj in visible_threats
                       for square in body_squares(x, y, obj)]
        occupied = {square for x, y, obj in m.targets()
                    for square in body_squares(x, y, obj)}
        choices = []
        mobility_blocked = {
            (x, y) for path, x, y in self._retreat_blocked
            if path == m.path}
        mobility_blocked.add((m.world_x, m.world_y))
        mobility_blocked.update(
            (m.world_x + x - cx, m.world_y + y - cy)
            for x, y in threats)
        # Between otherwise equal steps, prefer the engaged pull's anchor.
        anchor = (self.target_anchor(client, engaged_id)
                  if engaged_id else None)
        # A step must not wake what is not yet in the fight
        # (retreat_hazards); among the rest the cleared trail she came in
        # on comes first once a step is clear of every threat.
        pursuit = (self._pursuit_ids if now - self._pursuit_last_at <=
                   self.PURSUIT_WINDOW_SECONDS else set())
        hazards = self.retreat_hazards(client, {engaged_id, *pursuit} - {0})
        seam_choices = []
        for direction, (dx, dy) in c.DIRECTION_DELTAS.items():
            if not direction:
                continue
            view_x, view_y = cx + dx, cy + dy
            world_x, world_y = m.world_x + dx, m.world_y + dy
            if (m.path, world_x, world_y) in self._retreat_blocked:
                continue
            seam = None
            if not self.within_farm_map(client, view_x, view_y):
                # Across a seam: only a walkable square of the map tiled
                # there, kept apart below, and not again within
                # SEAM_STEP_COOLDOWN_SECONDS (the walk back brings her
                # straight back over it).
                if now - self._seam_step_at < self.SEAM_STEP_COOLDOWN_SECONDS:
                    continue
                seam = self.seam_retreat_square(client, world_x, world_y)
                if seam is None:
                    continue
            elif not self.retreat_tile_walkable(m.path, world_x, world_y):
                continue
            if (view_x, view_y) in occupied:
                continue
            separation = min(max(abs(view_x - x), abs(view_y - y))
                             for x, y in threats)
            if seam is None:
                escape_depth, escape_area = retreat_mobility(
                    self.map_node, (world_x, world_y),
                    blocked=mobility_blocked)
            else:
                # The escape there must lead away from the seam: its
                # depth is how far from the seam edge she can get.
                other, local_x, local_y = seam
                side_x = (world_x >= self.map_node.width) - (world_x < 0)
                side_y = (world_y >= self.map_node.height) - (world_y < 0)
                escape_depth, escape_area = seam_escape(
                    other, (local_x, local_y), (side_x, side_y), {
                        (local_x + x - cx - dx, local_y + y - cy - dy)
                        for x, y in threats})
            anchor_distance = 0 if anchor is None else max(
                abs(anchor[0] - world_x), abs(anchor[1] - world_y))
            hazard = sum(
                max(abs(view_x - x), abs(view_y - y)) <= radius
                for x, y, radius in hazards)
            on_trail = int((m.path, world_x, world_y) in self._cleared_trail)
            # Whether the step gets her clear of every threat's side: at
            # once (separation 2), or by a hazard-free, walkable square
            # beside it that is. A step that can do neither only circles
            # an attacker with combat off.
            clear = separation >= 2 or (seam is None and any(
                (nx, ny) != (-dx, -dy) and
                (m.path, world_x + nx, world_y + ny)
                not in self._retreat_blocked and
                not any(obj.target_id for obj in getattr(m.tiles.get((
                    view_x + nx, view_y + ny)), "objects", {}).values()) and
                self.within_farm_map(client, view_x + nx, view_y + ny) and
                self.retreat_tile_walkable(
                    m.path, world_x + nx, world_y + ny) and
                min(max(abs(view_x + nx - x), abs(view_y + ny - y))
                    for x, y in threats) >= 2 and
                not any(max(abs(view_x + nx - x), abs(view_y + ny - y)) <=
                        radius for x, y, radius in hazards)
                for nx, ny in c.DIRECTION_DELTAS.values() if nx or ny))
            # The order: a continuation, then getting clear, then fewest
            # hazards woken, then off every threat's side now, then the
            # trail, then the separation itself and the escape. Choice
            # index 5 is the separation, 10 the direction, 11 and 12 the
            # world square.
            (choices if seam is None else seam_choices).append((
                int(escape_depth >= 2), int(clear), -hazard,
                min(separation, 2), on_trail, separation, escape_depth,
                escape_area, -anchor_distance, random.random(), direction,
                world_x, world_y))
        if seam_choices and not any(choice[0] for choice in choices):
            # Every step on the farm map is a dead end (a seam pocket): a
            # step onto the map tiled there may serve, provided it gains
            # distance from the nearest threat and has no more hostiles
            # around it than her square has.
            nearest = min(max(abs(x - cx), abs(y - cy)) for x, y in threats)
            hostiles = [(x, y) for x, y, obj in m.targets(friendly=False)
                        if not self.ignore_unrequested_peaceful(client, obj)]

            def crowd(view: tuple[int, int]) -> int:
                return sum(max(abs(view[0] - x), abs(view[1] - y)) <= 4
                           for x, y in hostiles)

            here_crowd = crowd((cx, cy))
            choices.extend(
                choice for choice in seam_choices
                if choice[0] and choice[5] > nearest and crowd(
                    (cx + choice[11] - m.world_x,
                     cy + choice[12] - m.world_y)) <= here_crowd)
        # No step gains distance (a corner, a map edge), or the best one
        # crosses a seam into a map she may know nothing about: walk back
        # to a safe square instead, the nearest remembered one first
        # (safe_retreat_choice). Live on world_16_74 her one-step retreats
        # ended cornered at a map edge, and at 16:15 one took the seam.
        nearest_now = min(max(abs(x - cx), abs(y - cy)) for x, y in threats)
        best = max(choices) if choices else None
        if best is None or not any(
                choice[0] and choice[5] > nearest_now and
                self.within_farm_map(client, cx + choice[11] - m.world_x,
                                     cy + choice[12] - m.world_y)
                for choice in choices) or not self.within_farm_map(
                    client, cx + best[11] - m.world_x,
                    cy + best[12] - m.world_y):
            safe = self.safe_retreat_choice(
                client, threats, hazards, gain_only=gain_only)
            if safe is not None:
                choices = [safe]
        else:
            self._safe_route_note = None
        if gain_only:
            # Only a step that sheds the nearest threat; an equal-distance
            # one shuffles her beside it with her heals still losing.
            nearest = min(max(abs(x - cx), abs(y - cy)) for x, y in threats)
            # The gap counts from the last heal that landed (a dropped
            # cast heals nothing); one in flight is not due.
            last_heal = self.safety._last_heal
            if (now - last_heal >= self.OUT_HEALED_HEAL_GAP_SECONDS and
                    not self.safety.heal_in_flight() and
                    self.safety._usable_heal(client) is not None):
                # Running never shuts healing out: a heal due goes first.
                return False
            choices = [choice for choice in choices if choice[5] > nearest]
            if not choices:
                return False
            self._out_healed_gain_at = now
            # Running ends a stand; combat goes off with the step below.
            self._cornered_breakout_target = 0
            self._stand_latch = False
        if not choices:
            # If every legal exit is occupied, continued flee commands can
            # never succeed. Fight the adjacent blocker to open one escape
            # square, while keeping the rest of the pack out of combat.
            blockers = [
                (body_gap(x, y, obj, cx, cy), x, y, obj)
                for x, y, obj in visible_threats
                if fight and body_gap(x, y, obj, cx, cy) <= 1]
            if blockers:
                _, x, y, obj = min(blockers, key=lambda entry: (
                    entry[0], self.caster_rank(client, entry[3])))
                self._cornered_breakout_target = obj.target_id
                # A fielded cone caster with SP casts it at the blockers.
                if await self.cone_stand(
                        client, self._stand_targets(client, visible_threats),
                        "cornered-breakout", ratio):
                    return True
                self.remember_engagement(client, x, y, obj.target_id)
                await client.clear_actions()
                if not await select_target(client, x, y, obj.target_id):
                    self._cornered_breakout_target = 0
                    self.release_engagement(obj.target_id)
                    await client.set_combat(False)
                    return False
                self._note_melee_fallback(client, now)
                await client.set_combat(True, force=True)
                recorder = getattr(client, "record_action", None)
                if recorder is not None:
                    recorder("cornered-breakout",
                             f"blocking_target={obj.target_id}")
                self._last_action = now
                return True
            return False
        (viable, _, unhazard, _, on_trail, separation, escape_depth,
         escape_area, _, _, direction, world_x, world_y) = max(choices)
        recorder = getattr(client, "record_action", None)
        if (not gain_only and not out_healed and
                self._safe_route_note is None and
                all(any(name in map_object_semantic(client, obj).casefold()
                        for _, _, obj in visible_threats)
                    for name in proven_attackers) and
                separation <= nearest_now and
                nearest_now > self.RETREAT_HOLD_DISTANCE and
                ratio >= self.safety.heal_below and
                self._outpaced_until <= now):
            # Above her heal line, with nothing within RETREAT_HOLD_DISTANCE,
            # every recent attacker in view (an unseen one keeps the
            # retreat) and no step that gains on the nearest threat, a step only
            # shuffles her (live 2026-12-21: twenty minutes between two
            # squares at full health, eight squares from a creature she was
            # not fighting). She holds her square; healing, the flee line
            # and the fight rules still run, and the retreat resumes once
            # one comes near or her health falls.
            if (recorder is not None and now - self._retreat_hold_noted_at >=
                    self.RETREAT_HOLD_NOTE_SECONDS):
                self._retreat_hold_noted_at = now
                recorder("retreat-hold",
                         f"nearest={nearest_now} hp={ratio:.0%} "
                         f"reason=no-gain")
            self._retreat_held = True
            self._last_action = now
            return True
        hp = int(client.state.stats.get("hp", 0) or 0)
        maxhp = max(1, int(client.state.stats.get("maxhp", 1) or 1))
        healing_costs = [
            int(item.extra.get("cost", 0) or 0)
            for item in client.state.inventory
            if item.item_type == c.TYPE_SPELL and
            re.search(r"heal", item.name, re.I) and
            int(item.extra.get("cost", 0) or 0) > 0
        ]
        next_heal = min(healing_costs, default=0)
        sp = int(client.state.stats.get("sp", 0) or 0)
        emergency_disengage = (
            hp / maxhp <= self.safety.flee_below or
            (next_heal > 0 and sp < next_heal) or
            self._outpaced_until > now or
            gain_only or out_healed
        )
        # A retreat that sheds nobody is worse than standing: the pursuers
        # keep hitting while melee stays off, and the heals run dry. Once an
        # attacker has stayed adjacent through PURSUIT_STAND_STEPS retreat
        # steps, and health is above the critical floor, turn and fight one of
        # them, the most wounded, through the breakout latch until it dies.
        adjacent = [(x, y, obj) for x, y, obj in visible_threats
                    if body_gap(x, y, obj, cx, cy) <= 1]
        # A pursuit is consecutive steps, close in time, against at least one
        # of the same attackers; anything else starts a new count.
        adjacent_ids = {obj.target_id for _, _, obj in adjacent}
        # The server hides some squares even beside her: with nothing in view
        # and the hits going on, the pursuers are still there. Live, on
        # 2026-12-24, two of them were in view from every other square only:
        # she stepped to and fro before them for eight minutes.
        hidden = not visible_threats and recent_hostile_contact(client)
        if (now - self._pursuit_last_at > self.PURSUIT_WINDOW_SECONDS or
                not (hidden or adjacent_ids & self._pursuit_ids)):
            self._pursued_retreats = 0
        # On a neutral farm a same-species bystander may look like the
        # attacker; stand only against the engaged target there. Never stand
        # against authored-peaceful actors or ones set aside as unselectable;
        # their tiles still count as threats for the escape.
        stand_candidates = [
            entry for entry in adjacent
            if (not self.neutral_targets or entry[2].target_id == engaged_id) and
            not target_set_aside(client.state, entry[2].target_id) and
            not self.ignore_unrequested_peaceful(client, entry[2])]
        # While Wizardry trains, a pursuer gets the spell, not the sword: a
        # melee stand hands Slash its share of the kill (live, pursued
        # stands at full health put slash hits in Wizardry kills). She casts
        # above the flee threshold the tick uses for this many threats
        # (dynamic_flee), when she can afford it and has a clear shot; the
        # melee stand remains otherwise. Between casts she keeps running.
        spell = (self.combat_spell_item(client)
                 if self.spell_only_training(client) else None)
        near = (sum(body_gap(x, y, obj, cx, cy) <= 4 for x, y, obj in visible_threats)
                if visible_threats else
                sum(max(abs(tx - cx), abs(ty - cy)) <= 4 for tx, ty in threats))
        cast_floor = self.pack_flee_line(client, [
            (max(abs(tx - cx), abs(ty - cy)), tx, ty, obj)
            for tx, ty, obj in visible_threats
            if max(abs(tx - cx), abs(ty - cy)) <= 4])
        castable = [
            (entry, cast_direction) for entry in stand_candidates
            if (cast_direction := self.aimed_fire_direction(
                client, spell, entry[0], entry[1], entry[2].target_id))
            is not None
        ] if (spell is not None and ratio > cast_floor and
              self.offensive_spell_affordable(client, spell)) else []
        caster_stand = bool(castable)
        if (caster_stand and fight and not (gain_only or out_healed) and
                self._pursued_retreats >= self.PURSUIT_CAST_STEPS and
                self.spell_ready(client, spell)):
            if self.fielded_cone(spell):
                # The cone covering the most of them, at any angle.
                shot = self.best_cone_shot(
                    client, [entry for entry, _ in castable],
                    {obj.target_id for _, _, obj in visible_threats},
                    bystanders=True)
                if shot is not None and await self.send_cone_cast(
                        client, spell, shot):
                    self._pursued_retreats = 0
                    self.remember_engagement(
                        client, shot.x, shot.y, shot.target_id)
                    if recorder is not None:
                        recorder("pursued-cast",
                                 f"target={shot.target_id} "
                                 f"adjacent={len(adjacent)} "
                                 f"covered={len(shot.covered)} "
                                 f"hp={ratio:.0%}")
                    return True
            (x, y, obj), cast_direction = min(castable, key=lambda item: (
                int(getattr(item[0][2], "target_hp", 0) or 100),
                item[0][2].target_id != engaged_id))
            if not self.fielded_cone(spell) and await select_target(
                    client, x, y, obj.target_id):
                self._pursued_retreats = 0
                self.remember_engagement(client, x, y, obj.target_id)
                await client.clear_actions()
                await client.set_combat(False)
                await client.fire(cast_direction, spell.tag)
                self.commit_offensive_spell(client, spell)
                self._note_side_cast(obj.target_id)
                if recorder is not None:
                    recorder("pursued-cast",
                             f"target={obj.target_id} adjacent={len(adjacent)} "
                             f"hp={ratio:.0%}")
                return True
        stand_due = bool(
            stand_candidates and not caster_stand and fight and
            not (gain_only or out_healed) and
            self._pursued_retreats >= self.PURSUIT_STAND_STEPS and
            ratio > self.STAND_HEALTH_FLOOR)
        if stand_due and len(adjacent) >= 2 and (
                emergency_disengage or healing_outpaced(client)):
            # Losing against two or more beside her (the disengage below,
            # or heals that no longer keep up), a stand only trades blows
            # with the whole pack: a step that sheds the nearest attacker
            # comes first (the gain-only rule; an equal-distance step
            # would shuffle her beside them). Without one she stands.
            nearest = min(max(abs(x - cx), abs(y - cy)) for x, y in threats)
            gaining = [choice for choice in choices if choice[5] > nearest]
            if gaining:
                (viable, _, unhazard, _, on_trail, separation, escape_depth,
                 escape_area, _, _, direction, world_x, world_y) = max(
                     gaining)
                if recorder is not None:
                    recorder("pursued-stand-declined",
                             f"adjacent={len(adjacent)} hp={ratio:.0%}")
                stand_due = False
        if stand_due:
            x, y, obj = min(stand_candidates, key=lambda entry: (
                self.caster_rank(client, entry[2]),
                int(getattr(entry[2], "target_hp", 0) or 100),
                entry[2].target_id != engaged_id))
            self._pursued_retreats = 0
            self._cornered_breakout_target = obj.target_id
            self._stand_latch = True
            # A fielded cone caster with SP stands with it, not the sword.
            if await self.cone_stand(
                    client, self._stand_targets(client, stand_candidates),
                    "pursued-stand", ratio):
                return True
            self.remember_engagement(client, x, y, obj.target_id)
            await client.clear_actions()
            if await select_target(client, x, y, obj.target_id):
                self._note_melee_fallback(client, now)
                await client.set_combat(True, force=True)
                if recorder is not None:
                    recorder("pursued-stand",
                             f"target={obj.target_id} adjacent={len(adjacent)} "
                             f"hp={ratio:.0%}")
                self._last_action = now
                return True
            self._cornered_breakout_target = 0
            self._stand_latch = False
            self.release_engagement(obj.target_id)
            await client.set_combat(False)
        if not gain_only and not hidden:
            self._pursued_retreats = (
                self._pursued_retreats + 1 if adjacent else 0)
            self._pursuit_ids = adjacent_ids
            self._pursuit_last_at = now
        if recorder is not None:
            recorder(
                "retreat-choice",
                f"direction={direction} separation={separation} "
                f"escape_depth={escape_depth} escape_area={escape_area} "
                f"continuation={viable}" +
                (f" hazards={-unhazard}" if unhazard else "") +
                (" trail=1" if on_trail else "") +
                (f" {note[0]}={note[1][0]},{note[1][1]} steps={note[2]}"
                 if (note := self._safe_route_note) is not None
                 else "") + (
                    "" if self.within_farm_map(
                        client, cx + world_x - m.world_x,
                        cy + world_y - m.world_y) else " seam=1"))
        await client.clear_actions()
        engaged_id = self._engaged_target[0] if self._engaged_target else 0
        if emergency_disengage and recorder is not None:
            recorder(
                "emergency-disengage",
                f"hp={hp}/{maxhp} sp={sp} next-heal={next_heal} "
                f"target={engaged_id}")
        # Spell-only training never swings at its target while retreating.
        defensive = next((
            (x, y, obj) for x, y, obj in m.targets(friendly=False)
            if fight and not emergency_disengage and len(visible_threats) == 1 and
            obj.target_id == engaged_id and
            not self.spell_only_training(client)), None)
        if defensive is None:
            await client.set_combat(False)
        else:
            x, y, obj = defensive
            if await select_target(client, x, y, obj.target_id):
                await client.set_combat(True, force=True)
            else:
                await client.set_combat(False)
        # The protocol run bit is persistent directional running, not a
        # faster single step. Use one controlled step so fleeing cannot cross
        # map seams or plough through another pack before the next assessment.
        await client.move(direction, run=False)
        self._retreat_attempt = (m.path, m.world_x, m.world_y,
                                 world_x, world_y, now)
        if not self.within_farm_map(client, cx + world_x - m.world_x,
                                    cy + world_y - m.world_y):
            self._seam_step_at = now
        self._last_retreat_step_at = now
        self._last_action = now
        return True

    # How long a readied recall device waits for its applied state before
    # the apply is abandoned (emergency_recall, restore_combat_loadout).
    RECALL_APPLY_WINDOW_SECONDS = 3.0

    @staticmethod
    def emergency_recall_candidates(client: AtrinikClient) -> list[Item]:
        """Return paid, identified recall sources in survival-first order.

        A wand known to be empty (see observe_wand_feedback) is left out,
        and so, until RECALL_DEVICE_RETRY_SECONDS have passed, is a device
        that just said it cannot fire (an uncharged rod).
        """
        retry = getattr(client, "recall_device_retry_at", {}) or {}
        now = time.monotonic()
        policy = InventoryPolicy()
        candidates = [
            item for item in client.state.inventory
            if re.search(r"\bword of recall\b", item.name, re.I) and
            not item.flags & (c.ITEM_UNPAID | c.ITEM_CURSED | c.ITEM_DAMNED)
            and not wand_known_empty(client, item)
            and float(retry.get(item.tag, 0.0)) <= now
            and (
                item.item_type == c.TYPE_SPELL and
                int(item.extra.get("cost", 0) or 0) <=
                int(client.state.stats.get("sp", 0) or 0) or
                item.item_type in (c.TYPE_ROD, c.TYPE_WAND) and
                policy.identified(item)
            )
        ]
        # A rechargeable rod preserves both mana and finite wand charges. A
        # wand is still preferable to spending the last healing mana.
        priority = {c.TYPE_ROD: 0, c.TYPE_WAND: 1, c.TYPE_SPELL: 2}
        return sorted(candidates, key=lambda item: priority[item.item_type])

    def _recall_fired(self, client: AtrinikClient, source: Item) -> None:
        """Watch a fired wand for "says poof", then examine it again.

        A fire can fizzle (a no-magic square) without spending a charge, so
        the count is not decremented blind: it is forgotten, and the next
        quiet farm tick reads it again from the examine text.
        """
        if source.item_type != c.TYPE_WAND:
            return
        self._recall_wand_fired = (source.tag, time.time())
        wand_charges(client).pop(source.tag, None)
        self._wand_examined.discard(source.tag)

    @staticmethod
    def note_recall_wand_empty(client: AtrinikClient) -> None:
        """Let recall shopping run now if no recall source is left.

        Its daily interval would otherwise delay a replacement for up to a
        day after the last wand ran dry.
        """
        if any(re.search(r"\bword of recall\b", item.name, re.I) and
               (item.item_type == c.TYPE_SPELL or
                item.item_type in (c.TYPE_ROD, c.TYPE_WAND) and
                not wand_known_empty(client, item))
               for item in client.state.inventory):
            return
        setter = getattr(client, "set_last_recall_shop_check", None)
        if setter is not None:
            setter(0.0)
        elif hasattr(client.state, "last_recall_shop_check_at"):
            client.state.last_recall_shop_check_at = 0.0

    def transit_threat_count(self, client: AtrinikClient, node=None) -> int:
        """Active threats within 4 tiles of her, as tick counts them
        (transit_threats)."""
        return len(self.transit_threats(client, node))

    def transit_threats(self, client: AtrinikClient, node=None) -> list:
        """Active threats within 4 tiles of her, as tick counts them:
        (distance, view x, view y, object).

        For the circuit's recall decision on a transit map (where the farm's
        own target, zone and neutral handling do not apply): the engaged
        target, a creature named by recent hits on her, or one that is not
        authored peaceful (on ``node``) and within its detection radius.
        """
        m = client.state.map
        cx, cy = m.width // 2, m.height // 2
        attackers = recent_hostile_attackers(client)
        engaged = self._engaged_target[0] if self._engaged_target else 0
        threats = []
        for x, y, obj in m.targets(friendly=False):
            distance = max(abs(x - cx), abs(y - cy))
            if distance > 4:
                continue
            semantic = map_object_semantic(client, obj).casefold()
            if (obj.target_id == engaged or
                    any(_same_semantic_identity(name, semantic)
                        for name in attackers) or
                    (not self.authored_peaceful(client, obj, node) and
                     distance <= self.detection_radius(client, obj))):
                threats.append((distance, x, y, obj))
        return threats

    # Health at or below this share always recalls under hostile contact.
    RECALL_HARD_FLOOR = 0.35
    # The damage rate a recall judges is measured over this window, and
    # projected over this horizon: a level-17 wand's force takes about 9 s
    # to land, after her action timer allows the fire.
    RECALL_DAMAGE_WINDOW_SECONDS = 8.0
    RECALL_DAMAGE_HORIZON_SECONDS = 12.0
    # Of that horizon, her timer is a recall's this long: the wait for it,
    # then about 5 s the rod's fire holds it (its last_grace). No healing
    # spell fits in. Of 97 recalls held on 2026-12-24 to 26 this calls 6,
    # five of them within 70 s of a recall she made anyway.
    RECALL_BUSY_SECONDS = 7.0
    # More attackers than this around her, none clearly weaker, are a crowd
    # (the owner's pull limit): hurt, or short of SP, she leaves.
    CROWD_LIMIT = 6
    CROWD_HEALTH = 0.70
    # About two of her cone casts and the healing reserve (88 of 290 SP).
    CROWD_SP_SHARE = 0.30
    # A held recall is recorded at most this often.
    RECALL_HELD_NOTE_SECONDS = 10.0

    def danger_outlook(self, client: AtrinikClient, ratio: float, *,
                       names: Iterable[str] = (),
                       sp: int | None = None,
                       recalling: bool = False) -> "danger.Outlook":
        """Her outlook (danger.outlook; owner decision 2026-12-21, "Survive
        the next burst"): one more of the worst burst of the last
        danger.BURST_MEMORY_SECONDS, or a learned kind's among ``names``
        when larger, plus the steady damage of RECALL_DAMAGE_WINDOW_SECONDS
        for RECALL_DAMAGE_HORIZON_SECONDS, against RECALL_HARD_FLOOR after
        the heals her SP (a healing spell, at her measured heal) and at
        most danger.POTIONS_COUNTED potions or scrolls still pay for.
        ``recalling``: only the heals that fit beside a recall
        (RECALL_BUSY_SECONDS), to decide whether to start one."""
        stats = client.state.stats
        maxhp = max(1, int(stats.get("maxhp", 1) or 1))
        now = time.time()
        messages = list(getattr(client.state, "messages", ()))
        heal_costs = [
            int(item.extra.get("cost", 0) or 0)
            for item in client.state.inventory
            if item.item_type == c.TYPE_SPELL and
            re.search(r"heal", item.name, re.I) and
            int(item.extra.get("cost", 0) or 0) > 0]
        kit = getattr(getattr(client, "farm_analyzer", None), "profile", None)
        amount = danger.observed_heal_amount(messages, now) or float(
            getattr(kit, "heal_amount", 0.0) or 0.0)
        delay = float(getattr(kit, "heal_delay", 0.0) or 0.0)
        patterns = self.safety.healing_patterns
        potions = [heal_estimate(item.name)
                   for item in client.state.inventory
                   if item.item_type in (c.TYPE_POTION, c.TYPE_SCROLL) and
                   usable_heal_item(client, item, patterns)
                   for _ in range(min(danger.POTIONS_COUNTED,
                                      max(1, int(item.quantity or 1))))]
        kinds = getattr(client.state, "combat_kinds", None) or {}
        sustained = {plain(obj.name).casefold()
                     for _, _, obj in client.state.map.targets(friendly=False)
                     if plain(obj.name)}
        return danger.outlook(
            messages, now=now, hp=round(ratio * maxhp), maxhp=maxhp,
            floor=self.RECALL_HARD_FLOOR,
            window=self.RECALL_DAMAGE_WINDOW_SECONDS,
            horizon=self.RECALL_DAMAGE_HORIZON_SECONDS,
            sp=int(stats.get("sp", 0) or 0) if sp is None else int(sp),
            heal_cost=min(heal_costs, default=0),
            heal_amount=amount, heal_delay=delay, potions=potions,
            spells=not spell_blocked_here(client),
            known_burst=danger.known_burst(kinds, names), sustained=sustained,
            busy=self.RECALL_BUSY_SECONDS if recalling else 0.0)

    def fast_damage(self, client: AtrinikClient,
                    ratio: float) -> tuple[bool, int, int]:
        """Whether the danger is real by her outlook (danger_outlook): one
        more worst burst and the steady damage until a recall lands would
        take her to RECALL_HARD_FLOOR even after the heals she can pay for;
        with the window's damage and her maximum health. Live, on
        2026-12-21, one fire burst of about 190, projected as a rate, made
        her recall at 68% health with 205 SP."""
        view = self.danger_outlook(client, ratio)
        return not view.survives, view.window_damage, view.maxhp

    def only_weak_blockers(self, client: AtrinikClient, threats, *,
                           ratio: float, hostile_contact: bool) -> bool:
        """Whether only creatures clearly weaker than her hurt her, and
        not fast: hostile contact, health above RECALL_HARD_FLOOR, no
        fast_damage, and every one of ``threats`` (at least one; the ones
        a recall counts) weak (weak_threat_count). Then the walk's
        low-health retreat is no answer: her lesson-raised flee line
        would keep her stepping away from them between heals, and the
        walk's defence fights the one in her way instead."""
        threats = list(threats)
        if (not hostile_contact or not threats or
                ratio <= self.RECALL_HARD_FLOOR or
                self.fast_damage(client, ratio)[0]):
            return False
        return self.weak_threat_count(client, threats) >= len(threats)

    def weak_threat_count(self, client: AtrinikClient, threats,
                          outclassed: Callable[..., set[int]] | None = None) -> int:
        """How many of ``threats`` (distance, view x, view y, object; the
        ones a recall counts) are clearly weaker than her: outclassed by
        the highest level they can have (NavigateThenTask.outclassed_in) one
        by one, with no pack rule, since the damage she takes judges a weak
        pack (emergency_recall). One of unknown level, or a caster of the
        map, is never weaker; without the world graph's levels
        (``outclassed``, else outclassed_ids) none is."""
        threats = list(threats)
        outclassed = self.outclassed_ids or outclassed
        if outclassed is None or not threats:
            return 0
        weak = outclassed(client, threats, packs=False)
        return sum(entry[3].target_id in weak for entry in threats)

    def crowded(self, client: AtrinikClient, ratio: float, strong: int) -> bool:
        """Whether ``strong`` attackers near her, none clearly weaker, are
        more than she stays among: over CROWD_LIMIT with her at or below
        CROWD_HEALTH, or below CROWD_SP_SHARE of her SP. Above both her cone
        may still win it. A fixed share, not her heal line: lessons raise
        that, and a crowd recall teaches one. A crowd's casters outrun any estimate from the bursts so far: live, on
        2026-12-26, eleven took her from 69% to 40% in four seconds, and a
        recall takes about ten to land."""
        if strong <= self.CROWD_LIMIT:
            return False
        if ratio <= self.CROWD_HEALTH:
            return True
        stats = client.state.stats
        return (int(stats.get("sp", 0) or 0) <
                self.CROWD_SP_SHARE * int(stats.get("maxsp", 0) or 0))

    async def emergency_recall(self, client: AtrinikClient, *, ratio: float,
                               nearby_count: int,
                               hostile_contact: bool,
                               healing_outpaced: bool = False,
                               weak_count: int = 0) -> bool:
        """Start Word of Recall during a likely-fatal retreat.

        Critical, under hostile contact, is health at or below
        RECALL_HARD_FLOOR, always. Above it (owner decision, 2026-12-21,
        "Survive the next burst"), at or below the flee line, or the heal
        line with ``healing_outpaced``, she recalls only when her outlook
        fails (danger_outlook): one more of the worst recent burst and the
        steady damage until the recall lands would take her to the floor
        even after the heals she can still pay for. Otherwise she steps
        back, heals and rejoins, and ``emergency-recall-held`` records the
        outlook (at most every RECALL_HELD_NOTE_SECONDS). Live, on
        2026-12-21, one fire burst projected as a rate recalled her at 68%
        and 78% health with 125 to 219 SP; on 2026-12-18, weak blockers at
        87%. A crowd around her (crowded) calls one at any health. Each
        recall records its trigger: ``floor``, ``damage`` or ``crowd``.

        The server's recall force keeps building while the player moves and
        takes damage, so subsequent ticks continue normal retreat instead of
        standing still. This method returns true only while readying/firing a
        device consumes the current action tick.

        A fire counts only once the server answers it (RECALL_BUILDING_MESSAGE
        within RECALL_CONFIRM_SECONDS): only then is the emergency-recall
        decision recorded and the RECALL_IN_FLIGHT_SECONDS guard held. The
        server drops a fire while her previous action is
        still recovering (socket_command_fire's action_attack check), so
        none is sent before her action timer has run out; meanwhile she
        keeps retreating and drinking potions, but casts no healing spell
        (recall_waiting), which would restart the timer. Live, Sera
        "recalled" three times, 30 s apart, on the underground city
        entrance and died there: no recall had started, and each guard
        waited out its 30 s. An unanswered or refused fire is recorded as
        emergency-recall-dropped and retried on the next eligible tick; a
        lagging answer costs at most an extra charge, since the retry also
        waits for the timer her last fire set.
        """
        now = time.monotonic()
        if self._recall_wand_fired is not None:
            tag, fired_at = self._recall_wand_fired
            if observe_wand_feedback(client, tag, fired_at):
                # The wand was empty ("The wand says poof."): no recall is
                # coming, so the next candidate may be tried at once.
                self._recall_wand_fired = None
                self._recall_answered(client)
                self._emergency_recall_cast_at = 0.0
                self._emergency_recall_sent_at = 0.0
                self._emergency_recall_source = 0
                self.note_recall_wand_empty(client)
                recorder = getattr(client, "record_action", None)
                if recorder is not None:
                    recorder("recall-wand-empty", f"tag={tag}")
            elif time.time() - fired_at > 5.0:
                self._recall_wand_fired = None
        if self._emergency_recall_sent_at:
            answer = self._recall_answer(client)
            if answer is None and (now - self._emergency_recall_sent_at <=
                                   self.RECALL_CONFIRM_SECONDS):
                # Awaiting the server's answer: keep retreating meanwhile.
                return False
            if answer is True:
                self._confirm_recall(client)
            else:
                self._drop_recall(client, answer or "no answer from the server")
        if self._emergency_recall_cast_at:
            # A recall in flight is never followed by another within 30 s,
            # even on another map: either it has landed her at the savebed,
            # still hurt and with the hits that triggered it inside the
            # contact window, or she crossed a seam while the force builds.
            # Clearing on the map change fired a second recall (and a second
            # emergency-recall decision, which escalates the farm review)
            # the moment it arrived.
            if now - self._emergency_recall_cast_at <= self.RECALL_IN_FLIGHT_SECONDS:
                return False
            # A no-magic square can fizzle the delayed force. Permit a later
            # retry instead of suppressing recall forever in this FarmTask.
            self._emergency_recall_cast_at = 0.0
            self._emergency_recall_source = 0
            self._abandon_recall_home(client, "not home within "
                                      f"{int(self.RECALL_IN_FLIGHT_SECONDS)} s "
                                      "of the force building")
        if self._emergency_recall_apply_at:
            source = client.state.items.get(self._emergency_recall_source)
            ready = source is not None and (
                source.item_type == c.TYPE_SPELL or
                bool(source.flags & c.ITEM_APPLIED))
            if ready:
                assert source is not None
                return await self._fire_when_recovered(client, source)
            if (now - self._emergency_recall_apply_at <=
                    self.RECALL_APPLY_WINDOW_SECONDS):
                # Waiting for the readied device's applied state.
                self._hold_for_recall(client)
                return True
            self._emergency_recall_apply_at = 0.0
            self._emergency_recall_source = 0
            _set_client(client, "recall_waiting_until", 0.0)
            self._abandon_recall_home(client, "the rod was not readied")
        if not hostile_contact:
            return False
        healing_costs = [
            int(item.extra.get("cost", 0) or 0)
            for item in client.state.inventory
            if item.item_type == c.TYPE_SPELL and
            re.search(r"heal", item.name, re.I) and
            int(item.extra.get("cost", 0) or 0) > 0
        ]
        next_heal = min(healing_costs, default=0)
        sp = int(client.state.stats.get("sp", 0) or 0)
        healing_exhausted = bool(next_heal and sp < next_heal)
        # Healing that no longer keeps up recalls at the heal threshold
        # rather than after chaining heals down to the flee threshold.
        def lines_call(flee: float, heal: float) -> bool:
            return (nearby_count >= 2 and ratio <= flee or
                    healing_exhausted and ratio <= flee or
                    healing_outpaced and ratio <= heal)

        floor = ratio <= self.RECALL_HARD_FLOOR
        # At or below her flee line any real danger may call it, one
        # attacker's burst included; the heal line only when healing no
        # longer keeps up.
        called = (lines_call(self.safety.flee_below, self.safety.heal_below) or
                  ratio <= self.safety.flee_below)
        crowd = self.crowded(client, ratio, nearby_count - weak_count)
        if not floor and not called and not crowd:
            return False
        # Above the floor, only real danger recalls (owner decision,
        # 2026-12-21, "Survive the next burst"): her outlook
        # (danger_outlook) must fail. Otherwise she steps back, heals and
        # rejoins: the caller's retreat and heals run on. Creatures clearly
        # weaker than her, or a strong one that does not hurt her fast,
        # never call it alone any more.
        view = self.danger_outlook(client, ratio, recalling=True)
        if not floor and not crowd and view.survives:
            if now - self._recall_held_noted_at >= self.RECALL_HELD_NOTE_SECONDS:
                self._recall_held_noted_at = now
                recorder = getattr(client, "record_action", None)
                if recorder is not None:
                    recorder("emergency-recall-held",
                             f"hp={ratio:.0%} nearby={nearby_count} "
                             f"weak={weak_count} sp={sp} {view.detail()}")
            return False
        trigger = ("floor" if floor else
                   "crowd" if view.survives else "damage")
        candidates = self.emergency_recall_candidates(client)
        # Every recall source is magic: none works where magic is blocked.
        if not candidates or spell_blocked_here(client):
            return False
        source = candidates[0]
        # An emergency recall of its own: no trip home's recall is under
        # way any more (the checks above expired it), and this one must
        # count as the emergency it is.
        self._abandon_recall_home(client, "an emergency recall took over")
        self._emergency_recall_source = source.tag
        self._emergency_recall_trigger = trigger
        await client.clear_actions()
        await client.set_combat(False)
        if (source.item_type in (c.TYPE_ROD, c.TYPE_WAND) and
                not source.flags & c.ITEM_APPLIED and
                not recall_apply_open(client, source)):
            await ready_recall_device(client, source)
            self._emergency_recall_apply_at = now
            self._hold_for_recall(client)
            return True
        self._emergency_recall_apply_at = now
        return await self._fire_when_recovered(client, source)

    # How long a sent recall fire waits for the server's answer, and how
    # long a confirmed recall holds off another one.
    RECALL_CONFIRM_SECONDS = 3.0
    RECALL_IN_FLIGHT_SECONDS = 30.0

    def emergency_recall_under_way(self) -> bool:
        """Whether an emergency recall was sent and may still land; never a
        trip home's own recall."""
        fired = max(self._emergency_recall_sent_at, self._emergency_recall_cast_at)
        return bool(fired and not self._home_recall_at and
                    time.monotonic() - fired <= self.RECALL_IN_FLIGHT_SECONDS)

    @staticmethod
    def _hold_for_recall(client: AtrinikClient) -> None:
        """Recall mode (recall_waiting) for the next second, renewed each
        tick, from readying the device on: a hit that turns combat back on
        is answered as it arrives (install_caster_combat_guard)."""
        install_caster_combat_guard(client)
        _set_client(client, "recall_waiting_until", time.monotonic() + 1.0)

    async def _fire_when_recovered(self, client: AtrinikClient,
                                   source: Item) -> bool:
        """Fire the ready ``source`` once her action timer has run out.

        Until then the source stays readied (its apply time is renewed, so
        loadout upkeep leaves it alone however long the timer) and False is
        returned, so the caller's retreat and potions still run.
        """
        recall_apply_open(client, source)  # settled, if it shows as readied
        # One server tick past the client's countdown, as heals wait: a
        # device's fire that comes too early is dropped without a word.
        if (float(client.state.stats.get("action_time", 0) or 0) > 0 and
                effective_action_time(client, time.monotonic() - HEAL_TIMER_MARGIN)):
            self._emergency_recall_apply_at = time.monotonic()
            self._hold_for_recall(client)
            if getattr(client.state, "combat", False):
                # A hit turns combat mode back on (attack_player_retarget),
                # and an auto-swing would restart the timer.
                await client.set_combat(False)
            return False
        await self._fire_recall(client, source)
        return True

    async def recall_pending_step(self, client: AtrinikClient) -> bool:
        """One tick of recall mode: no combat, only potions and retreat.

        True while a recall waits for her action timer (recall_waiting):
        combat mode stays off, safety may use a potion or scroll (spells
        are held back, SafetyPolicy._known_heal), and otherwise she steps
        away; low_health_retreat neither breaks out nor stands while
        combat_allowed is False. The recall fires on the first tick the
        timer allows (emergency_recall).
        """
        if combat_allowed(client):
            return False
        if getattr(client.state, "combat", False):
            await client.set_combat(False)
        heal_action = self.safety._heal_action
        await self.safety.enforce(client)
        if self.safety._heal_action == heal_action:
            await self.low_health_retreat(client)
        self._last_action = time.monotonic()
        return True

    async def _fire_recall(self, client: AtrinikClient, source: Item) -> None:
        """Send the recall fire from ``source``; its answer is read later."""
        self._emergency_recall_feedback = _message_position(client)
        # By its tag, a device too: the server fires the readied device only
        # if it is this one, and refuses otherwise. Tag 0 fires whatever is
        # readied, an arrow from a bow included.
        await client.fire(0, source.tag)
        if source.item_type in (c.TYPE_ROD, c.TYPE_WAND):
            self._recall_fired(client, source)
        self._emergency_recall_sent_at = time.monotonic()
        # Until the server answers, nothing may clear its command buffer
        # (AtrinikClient.send). It runs commands in order, so a heal sent
        # behind the fire does it no harm.
        _set_client(client, "recall_unanswered_until",
                    self._emergency_recall_sent_at + self.RECALL_CONFIRM_SECONDS)
        _set_client(client, "recall_waiting_until", 0.0)
        self._emergency_recall_apply_at = 0.0
        self._emergency_recall_source = source.tag
        self._emergency_recall_origin = client.state.map.path

    @staticmethod
    def _recall_answered(client: AtrinikClient) -> None:
        """The sent fire is settled: clears go out again."""
        _set_client(client, "recall_unanswered_until", 0.0)
        _set_client(client, "recall_waiting_until", 0.0)

    def _recall_answer(self, client: AtrinikClient) -> bool | str | None:
        """True once the recall force builds, the refusal text if refused,
        None while the server has not answered the sent fire."""
        state = client.state
        messages = list(getattr(state, "messages", ()))
        offset = int(getattr(state, "message_offset", 0) or 0)
        for entry in messages[max(0, self._emergency_recall_feedback - offset):]:
            if not self_improvement.from_server(entry):
                continue
            text = str(entry[-1]).strip()
            if RECALL_BUILDING_MESSAGE.match(text):
                return True
            if (RECALL_REFUSED_MESSAGE.match(text) or
                    FIRE_NOT_HERS_MESSAGE.match(text) or
                    FIRE_RECOVERING_MESSAGE.match(text)):
                return text
        return None

    def _confirm_recall(self, client: AtrinikClient) -> None:
        """The recall force is building: hold off another, and record it.

        A trip home's recall (start_recall_home) is no emergency: it is
        recorded only once it lands her home (recall_home_step)."""
        self._recall_answered(client)
        self._emergency_recall_cast_at = self._emergency_recall_sent_at
        self._emergency_recall_sent_at = 0.0
        source = client.state.items.get(self._emergency_recall_source)
        if self._home_recall_at:
            log.info("recall home via %s is building",
                     source.name if source is not None else "recall")
            return
        if self._emergency_recall_trigger == "margin":
            # Judged again once the force builds: fast damage that came
            # while she waited to fire makes it a real one.
            stats = client.state.stats
            ratio = (int(stats.get("hp", 0) or 0) /
                     max(1, int(stats.get("maxhp", 1) or 1)))
            if self.fast_damage(client, ratio)[0]:
                self._emergency_recall_trigger = "damage"
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("emergency-recall",
                     f"via {source.name if source is not None else 'recall'}" +
                     (f" trigger={self._emergency_recall_trigger}"
                      if self._emergency_recall_trigger else ""))

    def _drop_recall(self, client: AtrinikClient, reason: str) -> None:
        """No recall is coming from the sent fire: allow another at once.

        A device that said it cannot fire now (an uncharged rod) gives way
        to the next source for RECALL_DEVICE_RETRY_SECONDS. A blocked square
        or map is remembered by spell_blocked_here.
        """
        tag = self._emergency_recall_source
        source = client.state.items.get(tag)
        if RECALL_DEVICE_REFUSED_MESSAGE.match(reason):
            retry = getattr(client, "recall_device_retry_at", None)
            if retry is None:
                retry = client.recall_device_retry_at = {}
            retry[tag] = time.monotonic() + RECALL_DEVICE_RETRY_SECONDS
        elif source is not None and recall_apply_open(client, source):
            # Refused, or no word: the apply did not ready it, or the fire
            # behind it has gone off. It may be applied again, but another
            # source goes first.
            _set_client(client, "recall_apply_tag", 0)
            if len(self.emergency_recall_candidates(client)) > 1:
                retry = getattr(client, "recall_device_retry_at", None)
                if retry is None:
                    retry = client.recall_device_retry_at = {}
                retry[tag] = time.monotonic() + RECALL_DEVICE_RETRY_SECONDS
        self._recall_answered(client)
        self._emergency_recall_sent_at = 0.0
        self._emergency_recall_cast_at = 0.0
        self._emergency_recall_source = 0
        kind = "recall home" if self._home_recall_at else "emergency recall"
        action = (RECALL_RECORDS[self._home_recall_action]
                  if self._home_recall_at else "emergency-recall-dropped")
        # A trip home's recall that did not start ends here: she walks
        # (recall_home_step answers "walk").
        self._home_recall_at = 0.0
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder(action,
                     f"via {source.name if source is not None else tag}: {reason}")
        log.warning("%s via %s did not start: %s", kind,
                    source.name if source is not None else tag, reason)

    # Within this many squares of her savebed, a recall has landed her home.
    RECALL_HOME_TOLERANCE = 2

    @staticmethod
    def home_recall_rod(client: AtrinikClient) -> Item | None:
        """The rod a trip home recalls by: a rod of word of recall among
        emergency_recall_candidates (paid, identified, uncursed, and not
        within RECALL_DEVICE_RETRY_SECONDS of saying it cannot fire).

        Never a wand or the spell (owner decision, 2026-12-11: "Rod only,
        wands for emergencies"): a rod regains a charge every few seconds
        (types/rod.c), while a wand's charges are finite and the spell
        spends the mana her heals need."""
        return next((item for item in FarmTask.emergency_recall_candidates(client)
                     if item.item_type == c.TYPE_ROD), None)

    def _recall_under_way(self) -> bool:
        """Whether a recall of this farm task's is readied, fired or in
        flight now, each step judged by its own window. Bookkeeping older
        than that is left over (only emergency_recall expires it, and it
        runs only under contact): live, a landed emergency recall would
        otherwise hold off every trip home's recall for the rest of a
        recovery."""
        now = time.monotonic()
        return bool(
            self._home_recall_at and
            now - self._home_recall_at <= RECALL_HOME_TIMEOUT_SECONDS or
            self._emergency_recall_apply_at and
            now - self._emergency_recall_apply_at <= self.RECALL_APPLY_WINDOW_SECONDS or
            self._emergency_recall_sent_at and
            now - self._emergency_recall_sent_at <= self.RECALL_CONFIRM_SECONDS or
            self._emergency_recall_cast_at and
            now - self._emergency_recall_cast_at <= self.RECALL_IN_FLIGHT_SECONDS)

    def _emergency_recall_landing(self, client: AtrinikClient) -> bool:
        """Whether an emergency recall confirmed within
        RECALL_IN_FLIGHT_SECONDS may still land her: any task's, read from
        her shared decisions. A trip home's own farm task is often a fresh
        one (farm_home_walk) that never saw the circuit's recall, and the
        server builds a second force beside the first (cast_wor)."""
        cutoff = time.time() - self.RECALL_IN_FLIGHT_SECONDS
        for record in reversed(getattr(client, "decision_history", ())):
            if not isinstance(record, dict):
                continue
            if float(record.get("time", 0.0) or 0.0) < cutoff:
                return False
            if record.get("action") == "emergency-recall":
                return True
        return False

    def _abandon_recall_home(self, client: AtrinikClient, reason: str) -> None:
        """The emergency recall's own bookkeeping ended or replaced the
        trip home's recall: it is no trip home any more (recorded as its
        RECALL_RECORDS drop, recall-home-dropped or errand-recall-dropped),
        so an emergency recall it starts counts as one, and the trip's own
        timeout never clears its guard."""
        if not self._home_recall_at:
            return
        self._home_recall_at = 0.0
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder(RECALL_RECORDS[self._home_recall_action], reason)

    def recall_home_blocker(self, client: AtrinikClient, node=None) -> str:
        """Why a trip home may not recall now; empty when it may.

        Only out of combat: no recall already under way, no hostile contact
        in the last 10 s, and no threat as transit_threat_count counts them
        (the engaged target, a creature hitting her, or one within its
        detection radius, on ``node``). Never where magic is known to be
        blocked (spell_blocked_here): the server refuses the fire there.
        And only with a ready rod (home_recall_rod)."""
        if self._recall_under_way() or self._emergency_recall_landing(client):
            return "a recall under way"
        if spell_blocked_here(client):
            return "magic is blocked here"
        if (unresolved_hostile_contact(client, seconds=10.0) or
                self.transit_threat_count(client, node)):
            return "a threat near her"
        if self.home_recall_rod(client) is None:
            return "no ready rod of word of recall"
        return ""

    async def start_recall_home(self, client: AtrinikClient, node=None, *,
                                action: str = RECALL_HOME) -> str:
        """Start a trip home by a ready rod of word of recall.

        Answers why not (recall_home_blocker), or an empty string once the
        rod is being readied or fired: recall_home_step then follows it on
        every tick. It is the emergency recall's own apply, fire, answer
        and in-flight bookkeeping (emergency_recall, _fire_when_recovered,
        _recall_answer), so the fire waits for her action timer in recall
        mode (recall_waiting), and a recall in flight holds off an
        emergency one, which would bring her to the same savebed.
        ``action``: what it is recorded as once it lands (RECALL_HOME, or
        RECALL_ERRAND for a town trip that goes home first); given up, as
        its RECALL_RECORDS drop.
        """
        blocker = self.recall_home_blocker(client, node)
        if blocker:
            return blocker
        rod = self.home_recall_rod(client)
        assert rod is not None
        now = time.monotonic()
        # Whatever older bookkeeping is left over (_recall_under_way) is
        # past its window: none of it is under way.
        self._emergency_recall_sent_at = 0.0
        self._emergency_recall_cast_at = 0.0
        self._home_recall_at = now
        self._home_recall_wall = time.time()
        self._home_recall_action = action
        self._emergency_recall_source = rod.tag
        self._emergency_recall_origin = client.state.map.path
        self._emergency_recall_apply_at = now
        await client.clear_actions()
        await client.set_combat(False)
        if not rod.flags & c.ITEM_APPLIED and not recall_apply_open(client, rod):
            await ready_recall_device(client, rod)
        else:
            await self._fire_when_recovered(client, rod)
        return ""

    def _recall_landed_home(self, client: AtrinikClient) -> bool:
        state = client.state
        xy = getattr(state, "savebed_xy", None)
        m = state.map
        return (bool(m.path) and m.path == getattr(state, "savebed_map", "") and
                xy is not None and
                max(abs(m.world_x - int(xy[0])), abs(m.world_y - int(xy[1]))) <=
                self.RECALL_HOME_TOLERANCE)

    def _end_recall_home(self, client: AtrinikClient, dropped: str = "") -> None:
        """The trip home's recall is over: landed, or given up for the
        walk with the reason ``dropped``. Nothing of it holds off an
        emergency recall afterwards: the rod regains its charge within
        seconds."""
        source = client.state.items.get(self._emergency_recall_source)
        via = source.name if source is not None else "recall"
        origin = self._emergency_recall_origin
        self._home_recall_at = 0.0
        self._emergency_recall_source = 0
        self._emergency_recall_apply_at = 0.0
        self._emergency_recall_sent_at = 0.0
        self._emergency_recall_cast_at = 0.0
        self._recall_answered(client)
        recorder = getattr(client, "record_action", None)
        if dropped:
            log.warning("recall home via %s given up: %s", via, dropped)
            if recorder is not None:
                recorder(RECALL_RECORDS[self._home_recall_action],
                         f"via {via}: {dropped}")
        else:
            log.info("recalled home from %s via %s", origin, via)
            if recorder is not None:
                recorder(self._home_recall_action,
                         f"from {origin or '?'} via {via}")

    async def recall_home_step(self, client: AtrinikClient) -> str:
        """One tick of the trip home's recall (start_recall_home).

        "busy" while it is readied, fired, answered or in flight: the
        caller holds her where she is (recall_pending_step first).
        "home" once she is at her savebed: landed by it (recorded as its
        action, recall-home or errand-recall), or home by a death or before
        it built (recorded as its drop: no trip by recall). "walk" once
        none is under way any more, recorded as that action's
        RECALL_RECORDS drop:
        refused or unanswered (_drop_recall), not landed within
        RECALL_IN_FLIGHT_SECONDS of building (fizzled: the server tells
        the force, not her) or within RECALL_HOME_TIMEOUT_SECONDS in all.
        """
        if not self._home_recall_at:
            return "walk"
        now = time.monotonic()
        if self._recall_landed_home(client):
            # Home by a death meanwhile (a respawn at her savebed), or
            # before any recall built: nothing to walk to, and no trip
            # by recall to count.
            died = any(
                isinstance(record, dict) and record.get("action") == "death" and
                float(record.get("time", 0.0) or 0.0) >= self._home_recall_wall
                for record in getattr(client, "decision_history", ()))
            if died:
                self._end_recall_home(client, "home by a death")
            elif self._emergency_recall_cast_at:
                self._end_recall_home(client)
            else:
                self._end_recall_home(client, "home before the recall")
            return "home"
        if now - self._home_recall_at > RECALL_HOME_TIMEOUT_SECONDS:
            self._end_recall_home(
                client, f"not home within {int(RECALL_HOME_TIMEOUT_SECONDS)} s")
            return "walk"
        if self._emergency_recall_sent_at:
            answer = self._recall_answer(client)
            if answer is None and (now - self._emergency_recall_sent_at <=
                                   self.RECALL_CONFIRM_SECONDS):
                return "busy"
            if answer is True:
                self._confirm_recall(client)
            else:
                self._drop_recall(client, answer or "no answer from the server")
                return "walk"
        if self._emergency_recall_cast_at:
            if now - self._emergency_recall_cast_at <= self.RECALL_IN_FLIGHT_SECONDS:
                return "busy"
            self._end_recall_home(
                client, f"not home within {int(self.RECALL_IN_FLIGHT_SECONDS)} s "
                        "of the force building")
            return "walk"
        if self._emergency_recall_apply_at:
            source = client.state.items.get(self._emergency_recall_source)
            if source is not None and source.flags & c.ITEM_APPLIED:
                await self._fire_when_recovered(client, source)
                return "busy"
            if now - self._emergency_recall_apply_at <= self.RECALL_APPLY_WINDOW_SECONDS:
                return "busy"
            self._end_recall_home(client, "the rod was not readied")
            return "walk"
        self._end_recall_home(client, "the recall stopped")
        return "walk"

    async def check_recall_wand(self, client: AtrinikClient) -> None:
        """Examine a recall wand of unknown charge while nothing threatens.

        The client sees a wand's charges only in its examine text, so an
        empty wand looked like a working escape until "The wand says poof."
        in the fight that needed it. Each wand is examined once per farm
        task while its charge is unknown, and again after each fire.
        """
        if self._wand_examine is not None:
            tag, sent_at = self._wand_examine
            observe_wand_feedback(client, tag, sent_at)
            charges = wand_charges(client).get(tag)
            if charges is None and time.time() - sent_at <= 5.0:
                return
            self._wand_examine = None
            if charges == 0:
                self.note_recall_wand_empty(client)
            elif charges:
                # A recall wand with charges (bought or recharged): no
                # recall note any more.
                setter = getattr(client, "set_recall_unavailable", None)
                if setter is not None:
                    setter("")
                elif hasattr(client.state, "recall_unavailable"):
                    client.state.recall_unavailable = ""
            if charges is not None:
                recorder = getattr(client, "record_action", None)
                if recorder is not None:
                    recorder("recall-wand-charges", f"tag={tag} charges={charges}")
            return
        examine = getattr(client, "examine", None)
        wand = self.next_recall_wand(client)
        # One examine in flight at a time: a gear examine answers first.
        if wand is None or examine is None or gear_examine_pending(client):
            return
        self._wand_examined.add(wand.tag)
        self._wand_examine = (wand.tag, time.time())
        await examine(wand.tag)

    def next_recall_wand(self, client: AtrinikClient) -> Item | None:
        """The next recall wand of unknown charge to examine, if any."""
        policy = InventoryPolicy()
        return next((
            item for item in client.state.inventory
            if item.item_type == c.TYPE_WAND and
            re.search(r"\bword of recall\b", item.name, re.I) and
            policy.identified(item) and
            item.tag not in wand_charges(client) and
            item.tag not in self._wand_examined), None)

    def remember_safe_position(self, client: AtrinikClient) -> None:
        """Retain a short breadcrumb trail from before hostile contact."""
        m = client.state.map
        now = time.monotonic()
        position = (m.path, m.world_x, m.world_y)
        self._safe_position_history = [
            entry for entry in self._safe_position_history
            if now - entry[3] <= 20.0]
        if (not self._safe_position_history or
                self._safe_position_history[-1][:3] != position):
            self._safe_position_history.append((*position, now))
            self._safe_position_history = self._safe_position_history[-12:]

    def wary_squares(self, client: AtrinikClient, threats,
                     now: float) -> tuple[set[tuple[int, int]],
                                          set[tuple[int, int]]]:
        """The squares in reach of a creature that out-healed her
        (out_of_league), in view or last seen within WARY_SECONDS on this
        map: her patrol goes round them. Then those of the ones in view
        alone: only these mark a spawn square as a wall, a mark that lasts
        past the memory.

        Live on 2026-12-23 one stood behind trees, in view from one square
        of her way and hidden from the next. Forgotten as soon as it was
        out of sight, it had her step to and fro between the two."""
        m = client.state.map
        for _, x, y, obj in threats:
            if self.out_of_league(client, obj):
                self._wary_seen[obj.target_id] = (
                    m.path, m.world_x + x - m.width // 2,
                    m.world_y + y - m.height // 2,
                    self.detection_radius(client, obj), now, obj)
        self._wary_seen = {
            target_id: seen for target_id, seen in self._wary_seen.items()
            if seen[0] == m.path and now - seen[4] <= self.WARY_SECONDS and
            self.out_of_league(client, seen[5])}
        wary, in_view = set(), set()
        for _, wx, wy, reach, seen_at, _ in self._wary_seen.values():
            squares = {(px, py) for px in range(wx - reach, wx + reach + 1)
                       for py in range(wy - reach, wy + reach + 1)}
            wary |= squares
            if seen_at == now:
                in_view |= squares
        return wary, in_view

    def far_attackers(self, client: AtrinikClient) -> set[tuple[int, int]]:
        """The squares within RETREAT_HOLD_DISTANCE of a creature that hit
        her from farther off, while she farms on (_farm_on_until); else none.

        Her patrol stays out of them: closer, the retreat would take her
        back a step, and she would pace between the two."""
        if time.monotonic() >= self._farm_on_until:
            return set()
        m = client.state.map
        attackers = recent_hostile_attackers(client)
        reach = self.RETREAT_HOLD_DISTANCE
        return {
            (px, py) for x, y, obj in m.targets(friendly=False)
            if any(name in map_object_semantic(client, obj).casefold()
                   for name in attackers)
            for wx, wy in ((m.world_x + x - m.width // 2,
                            m.world_y + y - m.height // 2),)
            for px in range(wx - reach, wx + reach + 1)
            for py in range(wy - reach, wy + reach + 1)}

    def far_contact(self, client: AtrinikClient) -> bool:
        """Whether what hits her does so from afar and in view: she is at or
        above her heal line, heals are not losing, every recent attacker is
        in view and nothing is within RETREAT_HOLD_DISTANCE."""
        attackers = recent_hostile_attackers(client)
        # A block or dodge alone does not name its attacker.
        if not attackers or self._outpaced_until > time.monotonic():
            return False
        m = client.state.map
        cx, cy = m.width // 2, m.height // 2
        stats = client.state.stats
        ratio = (int(stats.get("hp", 0) or 0) /
                 max(1, int(stats.get("maxhp", 1) or 1)))
        seen = [(max(abs(x - cx), abs(y - cy)),
                 map_object_semantic(client, obj).casefold())
                for x, y, obj in m.targets(friendly=False)]
        return (ratio >= self.safety.heal_below and bool(seen) and
                min(seen)[0] > self.RETREAT_HOLD_DISTANCE and
                all(any(name in kind for _, kind in seen)
                    for name in attackers))

    def _invisible_step_open(self, client: AtrinikClient,
                             direction: int) -> bool:
        """Whether the retreat from an unseen attacker may step that way."""
        delta = c.DIRECTION_DELTAS.get(direction)
        if not direction or delta is None:
            return False
        m = client.state.map
        view_x, view_y = m.width // 2 + delta[0], m.height // 2 + delta[1]
        square = (m.world_x + delta[0], m.world_y + delta[1])
        if (not self.within_farm_map(client, view_x, view_y) or
                (m.path, *square) in self._retreat_blocked or
                not self.retreat_tile_walkable(m.path, *square)):
            return False
        tile = m.tiles.get((view_x, view_y))
        return tile is None or not any(
            obj.target_id for obj in tile.objects.values())

    # How long she backs away from an attacker she cannot see. Longer, and a
    # healthy Sera farms on: backing away has not shaken it off, and her
    # patrol can bring it into view, where she can fight it.
    UNSEEN_CONTACT_SECONDS = 10.0

    def unseen_farm_on(self, client: AtrinikClient, now: float) -> bool:
        """Whether she farms on under an attacker that stays out of view:
        nothing in view could be it, she is at or above her heal line and
        heals keep up.

        Live, on 2026-12-23, a ghoul hit her over a map border whose far side
        her client was sent nothing of: she stepped to and fro, then stood
        still for ten minutes."""
        m = client.state.map
        path, since, last = self._unseen_contact
        if path != m.path or now - last > self.UNSEEN_CONTACT_SECONDS:
            since = now
        self._unseen_contact = (m.path, since, now)
        stats = client.state.stats
        ratio = (int(stats.get("hp", 0) or 0) /
                 max(1, int(stats.get("maxhp", 1) or 1)))
        if (now - since < self.UNSEEN_CONTACT_SECONDS or
                ratio < self.safety.heal_below or
                self._outpaced_until > now or healing_outpaced(client)):
            return False
        attackers = recent_hostile_attackers(client)
        # A missile's or a spell's hit names it, not who sent it, and a
        # blocked blow names nobody here: then it may be anyone in view.
        # The maps name creatures the archetypes do not (is_monster).
        named = getattr(getattr(client, "world_graph", None), "is_monster",
                        authored_monster_speeds().__contains__)
        nameless = not attackers or not all(map(named, attackers))
        cx, cy = m.width // 2, m.height // 2
        # One the server would not let her target she cannot fight either:
        # waiting for it only paces her until it may be tried again.
        return not any(
            nameless or
            max(abs(x - cx), abs(y - cy)) <= self.RETREAT_HOLD_DISTANCE or
            any(name in map_object_semantic(client, obj).casefold()
                for name in attackers)
            for x, y, obj in m.targets(friendly=False)
            if not (target_set_aside(client.state, obj.target_id) or
                    self.target_temporarily_unreachable(obj.target_id)))

    def release_unseen_opponent(self, client: AtrinikClient,
                                engaged_id: int, ratio: float) -> bool:
        """Forget the opponent that has struck her from out of view for
        UNSEEN_CONTACT_SECONDS while she is at or above her heal line and
        heals keep up: she fights what she sees, or farms on.

        Live, on 2026-12-23, one hit her from a square the server's camera
        cover hides, with another of its name in view seven squares off: she
        stood still at full health for ten minutes, until restarted."""
        now = time.monotonic()
        key = (client.state.map.path, engaged_id)
        held, since, last = self._unseen_opponent
        if held != key or now - last > self.UNSEEN_CONTACT_SECONDS:
            since = now
        self._unseen_opponent = (key, since, now)
        if (now - since < self.UNSEEN_CONTACT_SECONDS or
                ratio < self.safety.heal_below or
                self._outpaced_until > now or healing_outpaced(client)):
            return False
        self._unseen_opponent = (None, now, now)
        self.release_engagement(engaged_id)
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("unseen-opponent-released", f"target={engaged_id}")
        return True

    async def invisible_contact_retreat(self, client: AtrinikClient) -> bool:
        """Backtrack toward recent safe ground when an attacker is off-screen."""
        m = client.state.map
        now = time.monotonic()
        if self.retreat_ack_pending(client, now):
            return True
        if (self._last_retreat_step_at and
                now - self._last_retreat_step_at < max(
                    2.0, movement_ack_timeout(client))):
            return True
        current = (m.world_x, m.world_y)
        anchors = [entry for entry in self._safe_position_history
                   if entry[0] == m.path and entry[1:3] != current and
                   now - entry[3] <= 20.0]
        direction = 0
        if anchors:
            direction = self.patrol_step_direction(
                current, (anchors[0][1], anchors[0][2]))
        if not direction and self._invisible_step_open(
                client, self._invisible_escape_direction):
            direction = self._invisible_escape_direction
        if not direction:
            # Login/restart may resume inside an attack before a breadcrumb
            # exists. Move away from the nearest authored farm waypoints; if
            # none exist, any clear controlled step is safer than standing in
            # an unseen melee attack indefinitely.
            choices = []
            for candidate, (dx, dy) in c.DIRECTION_DELTAS.items():
                if not self._invisible_step_open(client, candidate):
                    continue
                world_x, world_y = m.world_x + dx, m.world_y + dy
                separation = (min(max(abs(world_x - x), abs(world_y - y))
                                  for x, y in self.patrol)
                              if self.patrol else 0)
                choices.append((separation, random.random(), candidate))
            if choices:
                direction = max(choices)[2]
        if not self._invisible_step_open(client, direction):
            return False
        dx, dy = c.DIRECTION_DELTAS[direction]
        world_x, world_y = m.world_x + dx, m.world_y + dy
        await client.clear_actions()
        await client.set_combat(False)
        await client.move(direction, run=False)
        self._retreat_attempt = (m.path, m.world_x, m.world_y,
                                 world_x, world_y, now)
        self._last_retreat_step_at = now
        self._invisible_escape_direction = direction
        self._last_action = now
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("invisible-retreat",
                     f"direction={direction} anchor=" +
                     (f"{anchors[0][1]},{anchors[0][2]}" if anchors else
                      "continued"))
        return True

    async def invisible_finisher_hold(
            self, client: AtrinikClient, engaged_id: int,
            health_ratio: float) -> bool:
        """Briefly let a nearly-dead off-screen pursuer enter auto-swing range."""
        target_hp = int(client.state.stats.get("target_hp", 0) or 0)
        action_time = float(client.state.stats.get("action_time", 0) or 0)
        now = time.monotonic()
        if (self.spell_only_training(client) or
                engaged_id <= 0 or
                getattr(client.state, "target_id", 0) != engaged_id or
                not 0 < target_hp <= 15 or health_ratio < 0.80 or
                action_time > 0.80 or
                now < self._invisible_finish_cooldown_until):
            return False
        if self._invisible_finish_target != engaged_id:
            self._invisible_finish_target = engaged_id
            self._invisible_finish_started_at = now
        if now - self._invisible_finish_started_at > 1.5:
            self._invisible_finish_target = 0
            self._invisible_finish_started_at = 0.0
            self._invisible_finish_cooldown_until = now + 2.0
            return False
        await client.clear_actions()
        await client.set_combat(True, force=True)
        self._last_action = now
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("invisible-finish-hold",
                     f"target={engaged_id} target-hp={target_hp}% "
                     f"action-time={action_time:.2f}")
        return True

    def target_tile_walkable(self, client: AtrinikClient, x: int,
                             y: int) -> bool:
        """Whether the authored player graph permits standing on a target."""
        if self.map_node is None:
            return True
        m = client.state.map
        cx, cy = m.width // 2, m.height // 2
        # A caster beside her across a seam (caster_first) stands on the
        # map tiled there.
        found = seam_square(self.map_node, self.seam_neighbours(client),
                            m.world_x + x - cx, m.world_y + y - cy)
        if found is None:
            return False
        node, world_x, world_y = found
        return ((node is not self.map_node and not node.terrain) or
                node.walkable(world_x, world_y))

    def patrol_holds(self, client: AtrinikClient, here: tuple[int, int],
                     square: tuple[int, int]) -> bool:
        """Whether she holds on ``here`` rather than step to the patrol's
        next ``square``, counting it as visited.

        She must stand on a patrol square of the farm map (map_node), and
        ``square`` must be within PATROL_HOLD_TILES of it and be the pull
        square of one or more lone spawns (pull_squares; a storm group's
        square is never passed this way: standing on it wakes the group).
        Each of those spawns must sense her on ``here`` whenever it would
        on ``square`` (senses, with the range of ``square``: in sight, and
        no farther), so the step would wake none she does not wake
        already. Any other
        patrol (a quest's squares, squares to stand on and pick up) she
        walks as before. On a storm group's square she holds only while
        she can pay for its group (storm_patrol_skip); one she cannot pay
        for she steps off, as before.
        """
        node = self.map_node
        square = (int(square[0]), int(square[1]))
        if (node is None or node.path != client.state.map.path or
                square == here or square in self.storm_groups or
                max(abs(square[0] - here[0]), abs(square[1] - here[1])) >
                self.PATROL_HOLD_TILES or
                not any(tuple(point) == here for point in self.patrol)):
            return False
        spawns = [spawn for spawn, goal in self.pull_squares.items()
                  if goal == square]
        if not spawns or not all(
                senses(node, spawn, here, math.isqrt(
                    (spawn[0] - square[0]) ** 2 +
                    (spawn[1] - square[1]) ** 2))
                for spawn in spawns):
            return False
        return (here not in self.storm_groups or
                not self.storm_patrol_skip(client, here))

    def patrol_stall(self, client: AtrinikClient, here: tuple[int, int],
                     now: float, passer_squares) -> bool:
        """Bound a patrol hold (patrol-hold, reason no-step): count it, and
        once she has found no step for PATROL_STALL_SECONDS, decide.

        Live on 2026-12-21 the pull plan's kept-out squares (pull_avoidance:
        every targeted spawn's radius, the pulled one's own included) filled
        a three-square corridor between her and her patrol square, and she
        held for minutes. The first patrol square, from the current one on,
        with a way to it once those squares are let in becomes one she
        routes to that way for the rest of this farm (patrol-stall
        decision=route-through): a resident it wakes is one of the kinds
        she farms, fought under her danger, graded-line and pack rules.
        With no way to any square even so, the patrol is given up
        (patrol_stalled, decision=move-on): the circuit takes its next leg
        or spot. So it is, with no route-through, when she is struck on a
        patrol square that long: press_on already takes a way through that
        is safe and no crowd's. Behind walls alone (walled_off) she gives
        it up after PATROL_WALLED_SECONDS. Returns whether a route was chosen (the patrol index then
        names its square)."""
        exp = int(client.state.stats.get("exp", 0) or 0)
        standing = any(tuple(point) == here for point in self.patrol)
        on_patrol = standing and not recent_hostile_contact(client)
        gained, self._patrol_stall_exp = exp > self._patrol_stall_exp, exp
        if self._patrol_stall_since is None or on_patrol or gained:
            # Standing on a patrol square she farms from it (the others
            # may wait), but not while something she cannot fight there
            # strikes her; a kill's experience is no stall either.
            self._patrol_stall_since = now
            return False
        held = now - self._patrol_stall_since
        walled = (not self.patrol_stalled and not standing and
                  self.PATROL_WALLED_SECONDS <= held < self.PATROL_STALL_SECONDS and
                  self.walled_off(client, here))
        if held < self.PATROL_STALL_SECONDS and not walled:
            return False
        self._patrol_stall_since = now
        recorder = getattr(client, "record_action", None)
        count = len(self.patrol)
        for offset in range(0 if standing or walled else count):
            index = (self._patrol_index + offset) % count
            goal = tuple(self.patrol[index])
            if (goal == here or goal in self._patrol_relaxed or
                    self.storm_patrol_skip(client, goal) or
                    self.turn_patrol_skip(client, goal)):
                continue
            # Learned blocks are left out of the probe too: once the goal is
            # let through the kept-out squares, the patrol's own reset
            # (patrol-blocks-reset) clears any that still cut the way.
            direction, _ = self.patrol_step(here, goal, set(), passer_squares)
            if not direction:
                continue
            self._patrol_relaxed.add(goal)
            self._patrol_index = self._sweep_from = index
            if recorder is not None:
                recorder("patrol-stall",
                         f"decision=route-through goal={goal[0]},{goal[1]} "
                         f"held={held:.0f}s reason=kept-out-squares")
            return True
        if not self.patrol_stalled:
            self.patrol_walled = walled
        if not self.patrol_stalled and recorder is not None:
            recorder("patrol-stall",
                     f"decision=move-on held={held:.0f}s reason="
                     f"{'struck-on-square' if standing else 'walled-off' if walled else 'no-route'}")
        self.patrol_stalled = True
        return False

    def clear_patrol_stall(self) -> None:
        """Her patrol starts over."""
        self._patrol_stall_since = None
        self.patrol_stalled = self.patrol_walled = False

    def patrol_given_up(self, client: AtrinikClient) -> bool:
        """Whether to move on from this patrol (patrol_stalled). One given
        up behind walls (patrol_walled) starts over once she stands
        elsewhere: a fight may take her off the map before she can move on,
        and back in on the patrol's side."""
        m = client.state.map
        if self.patrol_walled and not self.walled_off(client, (m.world_x, m.world_y)):
            self.clear_patrol_stall()
        return self.patrol_stalled

    def walled_off(self, client: AtrinikClient, here: tuple[int, int]) -> bool:
        """Whether the map's own walls, a closed gate or any lock
        included (MapNode.walkable, as her patrol steps go), part
        ``here`` from every patrol square: no creature, kept-out square or
        learned block counts.

        Live on 2026-12-24 a fight took her over a map border into a pocket
        of the next map with no way on inside that map, and she held there
        for 161 s, until she was restarted by hand."""
        node = self.map_node
        if (node is None or not node.terrain or not self.patrol or
                node.path != client.state.map.path):
            return False
        goals = {tuple(point) for point in self.patrol}
        found, queue = {here}, [here]
        while queue:
            x, y = queue.pop()
            if (x, y) in goals:
                return False
            for dx, dy in c.DIRECTION_DELTAS.values():
                step = x + dx, y + dy
                if step not in found and node.walkable(*step, wade=True):
                    found.add(step)
                    queue.append(step)
        return True

    def press_on(self, client: AtrinikClient, here: tuple[int, int],
                 goal: tuple[int, int], excluded: set[tuple[int, int]],
                 passer_squares, *, safe: bool) -> tuple[int, bool]:
        """Her step to a patrol square with no way round the kept-out
        squares (patrol_step's answer), through them.

        Those squares are the plan's, not a creature's: waiting never opens
        them. The other squares get their turn first; one passed over
        PATROL_PASS_OVERS times is walked to while she is ``safe`` (at or
        above her heal line, nothing awake to her in view, and nothing hitting
        her but what stays unseen: unseen_farm_on), but never
        where PATROL_CROWD spawns or more would wake at once. Whatever does
        is fought under her danger, graded-line and pack rules. Otherwise
        she holds, and patrol_stall bounds that."""
        if not safe:
            return 0, False
        if goal not in self._patrol_pressed:
            passed = self._patrol_passed_over.get(goal, 0) + 1
            self._patrol_passed_over[goal] = passed
            if passed <= self.PATROL_PASS_OVERS:
                return 0, False
        reached: dict[tuple[int, int], int] = {}
        for x, y, radius in {*self.resident_spawns}:
            for px in range(x - radius, x + radius + 1):
                for py in range(y - radius, y + radius + 1):
                    reached[(px, py)] = reached.get((px, py), 0) + 1
        crowded = {point for point, count in reached.items()
                   if count >= self.PATROL_CROWD}
        direction, through = self.patrol_step(
            here, goal, excluded | crowded, passer_squares)
        if direction and goal not in self._patrol_pressed:
            self._patrol_pressed.add(goal)
            recorder = getattr(client, "record_action", None)
            if recorder is not None:
                recorder("patrol-press-on", f"goal={goal[0]},{goal[1]} "
                                            "reason=kept-out-squares")
        return direction, through

    def patrol_step(self, here: tuple[int, int], goal: tuple[int, int],
                    excluded: set[tuple[int, int]],
                    passer_squares) -> tuple[int, bool]:
        """Her patrol step toward ``goal`` round ``excluded``
        (patrol_step_direction), and whether it goes on into passers-by:
        round them where a way goes round them, else on into one, which
        then blocks her way (FarmTask.tick). A way into one comes before a
        way round them over a spawn square."""
        direction = (self.patrol_step_direction(
            here, goal, excluded, held=frozenset(passer_squares),
            over_spawns=False)
            if passer_squares else 0)
        through = bool(passer_squares and not direction)
        return (direction or
                self.patrol_step_direction(here, goal, excluded)), through

    def patrol_step_direction(
            self, start: tuple[int, int], goal: tuple[int, int],
            excluded: set[tuple[int, int]] | None = None, *,
            held: frozenset[tuple[int, int]] = frozenset(),
            over_spawns: bool = True, node=None) -> int:
        """Find one authored-map step without crossing a coordinate seam,
        round ``excluded``, the map's walk-on exits (but the goal: one
        teleports her off the patrol) and ``held`` (squares passers-by
        stand on; unlike the others they may close the goal). Round its
        occupied squares too, where a way goes round them, else over them
        (``over_spawns``).
        ``node``: the map to route on, the farm map by default.

        An occupied square is where a creature spawns, no wall. Live on
        2026-12-22 a guard's, in a corridor one square wide, cut her off
        from the boss beyond it. What stands there she fights by the usual
        rules. One that stopped her step SPAWN_WALL_BUMPS times (something
        she does not fight), or that a creature she will not fight can
        reach (the tick), is a wall after all: else she would go back and
        forth between two such squares for good."""
        node = node if node is not None else self.map_node
        if node is None or start == goal:
            return 0
        width = node.width
        height = node.height
        if not all(0 <= x < width and 0 <= y < height
                   for x, y in (start, goal)):
            return 0
        blocked = set(excluded or ()) | set(node.automatic_exits)
        blocked.discard(goal)
        blocked |= set(held)
        spawns = set(node.occupied) - blocked - {start, goal}
        walls = {(x, y) for x, y in spawns
                 if not over_spawns or self._spawn_bumps.get(
                     (node.path, x, y), 0) >= self.SPAWN_WALL_BUMPS}
        for closed in ((blocked | spawns, blocked | walls)
                       if spawns != walls else (blocked | walls,)):
            walkable = bytes(
                (x, y) == start or (
                    (x, y) not in closed and node.walkable(x, y))
                for y in range(height) for x in range(width))
            result = grid_search(
                width, height, walkable, start[1] * width + start[0],
                (goal[1] * width + goal[0],))
            if result.status == "found":
                break
        if result.status != "found" or len(result.path) < 2:
            return 0
        step = result.path[1] % width, result.path[1] // width
        delta = step[0] - start[0], step[1] - start[1]
        return next((direction for direction, value in
                     c.DIRECTION_DELTAS.items() if value == delta), 0)

    def hunts(self, client: AtrinikClient, x: int, y: int, obj) -> bool:
        """Whether she is on this farm for the creature on view x, y: any
        creature when it names no species; else its species
        (target_pattern), a priority spawn's named creature, any creature
        on or beside a priority spawn (as the tick ranks them), or a
        peaceful occupant of one (_spawn_blocker_ids). Any other is a
        bystander, a passer-by when far below her (passers_by)."""
        if self.target_pattern is None:
            return True
        semantic = map_object_semantic(client, obj)
        if (self.target_pattern.search(semantic) or
                obj.target_id in self._spawn_blocker_ids):
            return True
        m = client.state.map
        world_x = m.world_x + x - m.width // 2
        world_y = m.world_y + y - m.height // 2
        return any(
            named.casefold() in semantic.casefold() or
            max(abs(world_x - spawn_x), abs(world_y - spawn_y)) <= 1
            for spawn_x, spawn_y, named in self.priority_spawns)

    def spell_cannot_hurt(self, client: AtrinikClient, obj) -> bool:
        """Whether the spell she fights with cannot hurt this creature: she
        fights with a cone she can cast (cone_caster_spell), and the
        content makes it immune to the cone's element or her casts at it
        did nothing (cone_useless)."""
        return (self.cone_caster_spell(client) is not None and
                self.cone_useless(client, obj))

    def passers_by(self, client: AtrinikClient, threats
                   ) -> tuple[set[int], tuple | None]:
        """The passers-by among ``threats`` (distance, view x, view y,
        object) and the one she fights of them (COMBAT.md, "Passers-by on
        the way"): ids, then that threat or None.

        A passer-by is outclassed (outclassed_ids: the walk's
        outclassed_in, with packs her spell cannot hurt passed:
        spell_cannot_hurt) and not one she is here for (hunts). She fights
        one only once it blocks her patrol step (the tick's patrol) or,
        engaged with nothing, passers-by alone have hit her where she
        stands for PASSER_PEST_SECONDS (PasserPest); either stays her fight
        while she is engaged with it (engage_blocker) and it keeps within
        CASTER_MAX_RANGE, the farthest she kites.
        """
        if self.outclassed_ids is None or not threats:
            self._passer_pest.since = None
            return set(), None
        outclassed = self.outclassed_ids(
            client, threats,
            futile=lambda obj: self.spell_cannot_hurt(client, obj))
        candidates = [entry for entry in threats
                      if entry[3].target_id in outclassed and
                      not self.hunts(client, entry[1], entry[2], entry[3])]
        engaged_id = self._engaged_target[0] if self._engaged_target else 0
        blocker = next((entry for entry in candidates
                        if engaged_id == self._passer_blocker_id and
                        entry[3].target_id == engaged_id and
                        entry[0] <= self.CASTER_MAX_RANGE), None)
        if engaged_id:
            # A fight of hers is no stand under passers-by's hits.
            self._passer_pest.since = None
        else:
            pest = self._passer_pest.due(
                client, threats, {entry[3].target_id for entry in candidates})
            if pest is not None:
                recorder = getattr(client, "record_action", None)
                if recorder is not None:
                    recorder("passer-pest", f"target={pest[3].target_id}")
                self.engage_blocker(client, pest[1], pest[2], pest[3])
                blocker = pest
        passers = {entry[3].target_id for entry in candidates
                   if entry is not blocker}
        return passers, blocker

    def release_passers(self, client: AtrinikClient,
                        passers: set[int]) -> None:
        """Let passers-by be: an engagement with one is dropped."""
        engaged_id = self._engaged_target[0] if self._engaged_target else 0
        if engaged_id in passers:
            self.release_engagement(engaged_id)
            recorder = getattr(client, "record_action", None)
            if recorder is not None:
                recorder("passer-left", f"target={engaged_id}")

    async def drop_passer_target(self, client: AtrinikClient,
                                 passers: set[int]) -> bool:
        """Turn combat off and clear the target when a passer-by is her
        selected target with combat on: a hit while combat is off selects
        the attacker and turns combat on (the server's
        attack_player_retarget). True when sent: the tick ends there, as a
        clear sent after them in the same server tick would drop them
        (socket_server_command_queue_reset)."""
        if not (getattr(client.state, "combat", False) and
                getattr(client.state, "target_id", 0) in passers):
            return False
        await client.set_combat(False)
        clear_target = getattr(client, "clear_target", None)
        if clear_target is not None:
            await clear_target()
        return True

    def engage_blocker(self, client: AtrinikClient, x: int, y: int,
                       obj) -> None:
        """Engage the passer-by she fights (passers_by): her fight while she
        is engaged with it, whichever layer found it. When her spell cannot
        hurt it (cone_useless: immune, or casts at it did nothing) and she
        wields a weapon, the fight is her weapon's by the ordinary melee
        rules, as for a target her spell has no shot at (no_shot_melee):
        for this engagement only, spells-only or not."""
        self.remember_engagement(client, x, y, obj.target_id)
        self._passer_blocker_id = obj.target_id
        if (self._no_shot_melee_id == obj.target_id or
                self.combat_spell_item(client) is None or
                not self.cone_useless(client, obj) or
                not self._wields_weapon(client)):
            return
        self._no_shot_melee_id = obj.target_id
        # The caster combat guard stands aside before combat goes on.
        self._note_melee_fallback(client, time.monotonic())
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("passer-weapon", f"target={obj.target_id}")

    async def lure_off_unwalkable_tile(self, client: AtrinikClient, x: int,
                                       y: int, threats: list[tuple]) -> bool:
        """Stop attacking and step back until a flying target follows ashore."""
        if self.map_node is None:
            return False
        m = client.state.map
        now = time.monotonic()
        if self.retreat_ack_pending(client, now):
            return True
        cx, cy = m.width // 2, m.height // 2
        target_world = (m.world_x + x - cx, m.world_y + y - cy)
        target_id = next((
            obj.target_id for _, view_x, view_y, obj in threats
            if (view_x, view_y) == (x, y)), 0)
        if (target_id != self._lure_target_id or
                self._lure_target_world is None):
            self._lure_progress_at = now
        elif target_world != self._lure_target_world:
            # Only movement by the target is progress. Player shoreline
            # oscillation must not reset this timer.
            self._lure_progress_at = now
        if (target_id and self._lure_progress_at and
                now - self._lure_progress_at >= self.LURE_STALL_SECONDS):
            return await self.abandon_unreachable_lure(
                client, target_id, target_world, now)
        if (target_id and target_id == self._lure_target_id and
                target_world == self._lure_target_world and
                now - self._last_lure_step_at < 3.5):
            # Give the flyer time to enter the player-walkable square which
            # was just vacated. Moving again on every position update outruns
            # it forever and turns a one-tile lure into a map-wide chase.
            return True
        candidates = []
        for direction, (dx, dy) in c.DIRECTION_DELTAS.items():
            if not direction:
                continue
            point = (m.world_x + dx, m.world_y + dy)
            if (not self.map_node.walkable(*point) or
                    point in self.map_node.occupied or
                    (m.path, *point) in self._retreat_blocked):
                continue
            tile = m.tiles.get((cx + dx, cy + dy))
            if tile is not None and any(
                    obj.target_id for obj in tile.objects.values()):
                continue
            target_distance = max(
                abs(point[0] - target_world[0]),
                abs(point[1] - target_world[1]))
            pack_distance = min((
                max(abs(cx + dx - tx), abs(cy + dy - ty))
                for _, tx, ty, _ in threats), default=target_distance)
            candidates.append((target_distance, pack_distance,
                               random.random(), direction, point))
        await client.clear_actions()
        await client.set_combat(False)
        if not candidates:
            self._last_action = time.monotonic()
            return True
        _, _, _, direction, point = max(candidates)
        await client.move(direction, run=False)
        self._retreat_attempt = (
            m.path, m.world_x, m.world_y, point[0], point[1], now)
        self._lure_target_id = target_id
        self._lure_target_world = target_world
        self._last_lure_step_at = now
        self._last_retreat_step_at = now
        self._last_action = now
        log.info("luring target from unwalkable tile %s to player ground",
                 target_world)
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("lure-to-ground",
                     f"target={target_world[0]},{target_world[1]} "
                     f"step={point[0]},{point[1]}")
        return True

    def release_engagement(self, target_id: int) -> None:
        """Forget the engagement with an actor that cannot be selected."""
        if self._no_shot_melee_id == target_id:
            # Its weapon fight (no_shot_melee) ends with the engagement.
            self._no_shot_melee_id = 0
        if (self._engaged_target is not None and
                self._engaged_target[0] == target_id):
            self._engaged_target = None
            # A fight that ends without a kill is not measured.
            self._fight_start_hp = None

    def target_temporarily_unreachable(self, target_id: int) -> bool:
        now = time.monotonic()
        expiry = self._unreachable_targets.get(target_id, 0.0)
        if expiry <= now:
            self._unreachable_targets.pop(target_id, None)
            return False
        return True

    async def abandon_unreachable_lure(
            self, client: AtrinikClient, target_id: int,
            target_world: tuple[int, int], now: float | None = None) -> bool:
        """Release a passive water target that made no pursuit progress."""
        now = time.monotonic() if now is None else now
        stalled_for = max(0.0, now - self._lure_progress_at)
        await client.clear_actions()
        await client.set_combat(False)
        await client.clear_target()
        self._unreachable_targets[target_id] = (
            now + self.UNREACHABLE_TARGET_COOLDOWN_SECONDS)
        if (self._engaged_target is not None and
                self._engaged_target[0] == target_id):
            self._engaged_target = None
            self._fight_start_hp = None
        self._lure_target_id = 0
        self._lure_target_world = None
        self._lure_progress_at = 0.0
        self._last_lure_step_at = 0.0
        self._last_action = now
        log.info(
            "abandoning unreachable water target %s at %s after %.1fs "
            "without target movement", target_id, target_world, stalled_for)
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder(
                "water-lure-abandon",
                f"target={target_id} tile={target_world[0]},{target_world[1]} "
                f"stalled={stalled_for:.1f}s")
        return True

    async def tick(self, client: AtrinikClient) -> None:
        if self.status == TaskStatus.READY:
            await self.start(client)
        # One corpse store from her first tick: the walk's corpse detour
        # reads the client's.
        self._bind_looter(client)
        if self.status != TaskStatus.RUNNING or client.state.phase != "playing":
            return
        if self.level_until and client.state.stats.get("level", 0) >= self.level_until:
            self.complete()
            return
        if self.item_pattern and self._item_count(client) >= self.quantity:
            self.complete()
            return
        if self.zone and self.zone.casefold() not in (
                client.state.map.path + " " + client.state.map.region).casefold():
            self.fail(f"outside requested zone {self.zone!r}; a route is required")
            return
        if not self.under_hostile_contact(client):
            # The objects she passes (lock_trials.py), as on a trip.
            from . import lock_trials
            lock_trials.offer(client, "farming")
        now = time.monotonic()
        cone_cast_due = False
        if self.cone_caster_spell(client) is not None:
            # A fielded cone caster: combat mode stays off (no auto-melee),
            # the last cone is judged once it has burnt out, and mid-fight
            # her next cast goes as soon as the server takes it, throttle
            # or not, with the engine woken for it.
            await self.hold_caster_combat_off(client, now)
            self._settle_cone_effect(client, now)
            cone_cast_due = self.cone_cast_due(client, now)
            _set_client(client, "engine_wake_at", self._cone_wake_at(client, now))
        else:
            # Not (or no longer) able to cast: no hold, so her weapon's
            # rules may turn combat on (a dry caster). Another build's
            # cone hold (_hold_for_cone) lasts until it expires
            # (CASTER_HOLD_SECONDS), so a throttled tick keeps it, and its
            # next cast goes as soon as the server takes it too.
            mode = self._pack_mode
            if now - self._bow_step_at <= self.BOW_IDLE_SECONDS:
                # She shoots (bow_training_step): no swing between shots,
                # and the next arrow as soon as the server takes it.
                await self.hold_caster_combat_off(client, now)
                _set_client(client, "engine_wake_at", self._bow_wake_at(client))
            elif (mode and mode[1] == "hold" and
                    time.time() - mode[0] < self.CASTER_HOLD_SECONDS):
                cone_cast_due = self.cone_cast_due(client, now)
                _set_client(client, "engine_wake_at", self._cone_wake_at(client, now))
            else:
                _set_client(client, "caster_combat_hold_until", 0.0)
                _set_client(client, "engine_wake_at", 0.0)
        if now - self._last_action < 0.30 and not cone_cast_due:
            return
        hp = int(client.state.stats.get("hp", 0) or 0)
        maxhp = max(1, int(client.state.stats.get("maxhp", 1) or 1))
        ratio = hp / maxhp
        m = client.state.map
        cx, cy = m.width // 2, m.height // 2
        initial_threats = [
            (max(abs(x - cx), abs(y - cy)), x, y, obj)
            for x, y, obj in m.targets(friendly=False)
            if self.within_farm_map(client, x, y) and
            not self.target_temporarily_unreachable(obj.target_id) and
            not target_set_aside(client.state, obj.target_id) and
            not self.ignore_unrequested_peaceful(client, obj)
        ]
        # A caster hurting her within reach (caster_first) is fought before
        # melee attackers; one beside her across a seam is a threat too.
        caster = self.caster_first(client)
        if caster is not None and not any(
                entry[3].target_id == caster[3].target_id
                for entry in initial_threats):
            initial_threats.append(caster)
        # A kill is terminal evidence for older contact. Keep the longer raw
        # contact window elsewhere for transient selected-target tracking, but
        # do not let a dead monster manufacture off-screen retreat steps before
        # its corpse is collected. Any hit which arrives after the kill still
        # takes precedence and triggers the normal escape path.
        hostile_contact = unresolved_hostile_contact(client, seconds=10.0)
        # Passers-by (passers_by; COMBAT.md, "Passers-by on the way"):
        # outclassed creatures she is not here for are left out of every
        # fight below but the one she fights of them, and their hits alone
        # start none (fight_contact). Safety still counts them
        # (safety_threats).
        safety_threats = initial_threats
        passers, blocker = self.passers_by(client, initial_threats)
        fight_contact = hostile_contact
        if passers:
            self.release_passers(client, passers)
            fight_contact = hostile_contact and not passer_contact(
                client, initial_threats, passers, 10.0)
            initial_threats = [entry for entry in initial_threats
                               if entry[3].target_id not in passers]
        passer_squares = {
            (m.world_x + entry[1] - cx, m.world_y + entry[2] - cy):
            entry for entry in safety_threats
            if entry[3].target_id in passers}
        proven_attackers = recent_hostile_attackers(client)
        self.note_trail(client)

        def active_threat(entry) -> bool:
            return self.is_active_threat(
                client, entry, safety_threats, proven_attackers)

        if not hostile_contact and not safety_threats:
            self.remember_safe_position(client)
            await self.check_recall_wand(client)
            if self._wand_examine is None and not gear_examine_pending(client):
                await self.recharge_recall_wand(client)
            if self._wand_examine is None:
                # Examine carried gear for its effective stats, one item at
                # a time behind any wand examine (equipment.GearExaminer).
                await gear_examiner(client).tick(
                    client, self.inventory_policy,
                    carried_gear_score(client, self.inventory_policy),
                    recall=working_recall(client))
        # A hit never commits her to a set-aside pull or to a packmate within
        # its reach: combat text cannot say which one attacked, and fighting
        # the packmate drags the set-aside monster in too. Within two tiles
        # a set-aside pull is released anyway.
        set_aside_threats = [
            entry for entry in initial_threats
            if self.pulled_aside(client, entry[3], entry[0])]
        contact_threats = [
            entry for entry in initial_threats
            if entry not in set_aside_threats and not any(
                max(abs(entry[1] - aside[1]), abs(entry[2] - aside[2])) <=
                self.neighbour_radius(client, aside[3])
                for aside in set_aside_threats)]
        if (fight_contact and self._engaged_target is None and
                contact_threats):
            _, x, y, obj = min(contact_threats, key=lambda entry: (
                entry[0], self.caster_rank(client, entry[3])))
            # An aggressive monster can land its first hit before the normal
            # target scan. Commit it before emergency healing preempts combat.
            self.remember_engagement(client, x, y, obj.target_id)
        engaged_id = self._engaged_target[0] if self._engaged_target else 0
        nearby_threats = [entry for entry in safety_threats
                          if entry[0] <= 4 and active_threat(entry)]
        nearby_count = len(nearby_threats)
        outpaced = hostile_contact and healing_outpaced(client)
        out_healed = self.out_healed(client, ratio, hostile_contact)
        if await self.emergency_recall(
                client, ratio=ratio, nearby_count=nearby_count,
                hostile_contact=hostile_contact, healing_outpaced=outpaced,
                weak_count=(self.weak_threat_count(client, nearby_threats)
                            if hostile_contact else 0)):
            self._last_action = time.monotonic()
            return
        if await self.recall_pending_step(client):
            return
        # Bow training: the shot her rule allows now, or None and the bow
        # goes away before anything else she does.
        bow_shot = self.bow_training_shot(client, ratio)
        await self.keep_bow_training(client, bow_shot, now)
        if (fight_contact and self._engaged_target is None and
                not contact_threats and set_aside_threats):
            # Hit with only set-aside pulls and their packmates in view: step
            # away from the visible threats. The unseen-contact fallback could
            # step toward a set-aside monster it does not account for.
            # On a neutral farm it may see no threat at all; then fall back
            # to the unseen-contact retreat rather than stand under fire.
            heal_action = self.safety._heal_action
            await self.safety.enforce(client)
            if (self.safety._heal_action == heal_action and
                    not await self.low_health_retreat(client)):
                await self.invisible_contact_retreat(client)
            self._last_action = time.monotonic()
            return
        if (fight_contact and self._engaged_target is None and
                not initial_threats):
            # An off-screen first contact can occur just after a map seam.
            # A position recorded moments before the hit is not necessarily
            # safe: once we start escaping, never navigate back toward it.
            heal_action = self.safety._heal_action
            await self.safety.enforce(client)
            if self.safety._heal_action != heal_action:
                self._last_action = time.monotonic()
                return
            now = time.monotonic()
            origin = self._last_threat_origin
            current = (m.world_x, m.world_y)
            older_anchors = [
                entry for entry in self._safe_position_history
                if entry[0] == m.path and entry[1:3] != current]
            far_contact = self.far_contact(client)
            unseen_on = self.unseen_farm_on(client, now)
            if origin is None or now - origin[3] > 20.0:
                # That retreat is from what she cannot see.
                if older_anchors and not far_contact and not unseen_on:
                    await self.invisible_contact_retreat(client)
                    return
                self._last_threat_origin = (
                    m.path, m.world_x, m.world_y, now)
            if not unseen_on and not (
                    far_contact and now < self._farm_on_until):
                self._farm_on_until = float("-inf")
                self._retreat_held = False
                if (await self.low_health_retreat(client) and
                        not self._retreat_held):
                    return
                if not self._retreat_held:
                    await self.invisible_contact_retreat(client)
                    return
            # Healthy, whatever hit her far off and in view, and no step
            # gaining on it: she farms on rather than stand and wait for it
            # to leave. A step of hers toward it makes the step back a gain,
            # so she does not ask again while it stays far (far_contact). Her
            # health lines below still turn her back.
            self._farm_on_until = now + self.FARM_ON_SECONDS
        fighters_near = [entry for entry in safety_threats
                         if entry[0] <= 4 and active_threat(entry)]
        dynamic_flee = self.pack_flee_line(client, fighters_near)
        # A fight her outlook holds has the graded line (graded_fight_line):
        # never the fixed one's 83-94%, which healed her through a pack
        # she could win (owner report, 2026-12-21).
        # A fielded caster (her own pack rules: CONE_PACK_FLEE,
        # cone_fighting, heal_first) and spell-only training keep theirs.
        graded = (self.graded_fight_line(client, fighters_near)
                  if (fight_contact or fighters_near) and
                  self.graded_build(client) else None)
        if graded is not None:
            # She flees at the graded line, never under what the next burst
            # needs, and heals up to GRADED_HEAL_BAND above it: a heal in
            # the band holds her square, as before.
            dynamic_flee = min(dynamic_flee, graded)
        isolated_kite = bool(
            self.neutral_targets and nearby_count == 1 and
            self._engaged_target is not None and
            any(entry[3].target_id == self._engaged_target[0]
                for entry in initial_threats) and
            ratio > dynamic_flee)
        finish_before_healing = self.should_finish_before_healing(
            client, initial_threats, nearby_count, ratio)
        if (out_healed and not finish_before_healing and
                self.safety._usable_heal(client) is not None and any(
                entry[0] <= 2 and active_threat(entry)
                for entry in safety_threats)):
            # Heals are losing (out_healed): with an attacker within reach,
            # a step that sheds it comes before the next heal, and no stand
            # turns her back. Without one, healing and the usual retreat
            # below decide, as before.
            if await self.low_health_retreat(client, gain_only=True):
                return
        # Above the flee line a fielded cone caster with SP fights back
        # rather than stop to top up (cone_fighting): a heal would cost the
        # cast it shares her action timer with.
        top_up = not self.cone_fighting(
            client, initial_threats, active_threat, fight_contact)
        # Before the next burst she heals higher than her heal line
        # (heal_first): to where that burst leaves her above the floor.
        heal_to = (self.heal_first(client, [
            entry for entry in initial_threats
            if entry[0] <= self.CONE_MAX_RANGE and active_threat(entry)],
            lesson=graded is None)
            if fight_contact and (graded is not None or
                                  self.cone_caster_spell(client) is not None)
            else 0.0)
        # With two threats near (the pack-split retreat's count), that
        # retreat decides: a cover step between its steps only
        # alternates with them.
        if (not out_healed and nearby_count <= 1 and
                self.cover_allowed(client, ratio, dynamic_flee,
                                   top_up=top_up) and
                await self.break_caster_sight(client)):
            # Shot at by a caster she is not going for: out of its line.
            return
        if (outpaced and
                self.safety.flee_below < ratio <=
                max(self.safety.heal_below, dynamic_flee, heal_to)):
            # Up to the pack's raised flee line and the next burst's
            # top-up too: her capped heal line can sit under them, and
            # neither heal below may chain heals before this disengage
            # (COMBAT.md, "Bounded lessons").
            # Heals no longer keep up with the damage (healing_outpaced):
            # chaining more of them only spends the health she needs to
            # get away. Disengage now; at the flee threshold healing
            # resumes alongside the retreat.
            now = time.monotonic()
            if self._outpaced_until <= now:
                recorder = getattr(client, "record_action", None)
                if recorder is not None:
                    recorder("healing-outpaced", f"hp={ratio:.0%}")
            self._outpaced_until = now + self.OUTPACED_DISENGAGE_SECONDS
            if await self.low_health_retreat(client):
                return
        if ratio <= dynamic_flee and not finish_before_healing:
            # A storm pull gives way to the escape rules (storm-pull-abort).
            self.storm_pull_abort(client, "health")
            heal_action = self.safety._heal_action
            # At her flee line she heals before she steps away, the pack's
            # raised line included: her heal line may sit under it now
            # (self_improvement.HEAL_CAP; COMBAT.md, "Bounded lessons").
            await self.safety.enforce(client, heal_to=dynamic_flee)
            if self.safety._heal_action != heal_action:
                self._last_action = time.monotonic()
                return
            if await self.low_health_retreat(client):
                return
            self._last_action = time.monotonic()
            return
        # Without a top-up (cone_fighting) safety still settles heals and
        # feeds her; the flee line above still heals or retreats.
        if (not finish_before_healing and not isolated_kite and
                not await self.safety.enforce(
                    client, top_up=top_up, heal_to=heal_to,
                    heal_line=(graded + self.GRADED_HEAL_BAND
                               if graded is not None else None),
                    line=(dynamic_flee if graded is not None else None))):
            self._last_action = time.monotonic()
            return
        # Safety has had its say: a passer-by's hit that turned combat on
        # starts no fight.
        if await self.drop_passer_target(client, passers):
            self._last_action = time.monotonic()
            return

        cx, cy = client.state.map.width // 2, client.state.map.height // 2
        targets = []
        threats = []
        pulled_aside_ids: set[int] = set()
        for x, y, obj in client.state.map.targets(friendly=False):
            if not self.within_farm_map(client, x, y):
                continue
            if (self.target_temporarily_unreachable(obj.target_id) or
                    target_set_aside(client.state, obj.target_id) or
                    obj.target_id in passers):
                continue
            semantic = map_object_semantic(client, obj)
            world_x = client.state.map.world_x + x - cx
            world_y = client.state.map.world_y + y - cy
            priority_rank = None
            on_spawn = False
            for rank, (spawn_x, spawn_y, named) in enumerate(
                    self.priority_spawns):
                near = max(abs(world_x - spawn_x),
                           abs(world_y - spawn_y)) <= 1
                on_spawn = on_spawn or near
                if named.casefold() in semantic.casefold() or near:
                    priority_rank = (rank if priority_rank is None else
                                     min(priority_rank, rank))
            # A spawn point holds one creature at a time. An authored-peaceful
            # occupant of a named spawn (the evil treant that Kotung's shared
            # spawn rolls 90% of the time) is the reroll blocker, not a
            # bystander: leaving it alive means the named target never spawns.
            # Only standing on the spawn qualifies; the same species elsewhere
            # is still unrequested wildlife, whatever the spawn's candidates.
            if not on_spawn and self.ignore_unrequested_peaceful(client, obj):
                continue
            if on_spawn and self.authored_peaceful(client, obj):
                self._spawn_blocker_ids.add(obj.target_id)
            if priority_rank is not None:
                previous = self._priority_target_ids.get(
                    obj.target_id, priority_rank)
                self._priority_target_ids[obj.target_id] = min(
                    previous, priority_rank)
            distance = max(abs(x - cx), abs(y - cy))
            threats.append((distance, x, y, obj))
            if self.pulled_aside(client, obj, distance):
                pulled_aside_ids.add(obj.target_id)
                continue
            # Some authored monsters disguise themselves until disturbed.
            # Their live face/name therefore cannot match the farm pattern,
            # but a hostile occupying the authored named-spawn point is the
            # exact reroll target and must not be skipped (Fahrgorm appears as
            # a tied bollard while dormant).
            if (self.target_pattern and
                    not self.target_pattern.search(semantic) and
                    priority_rank is None):
                continue
            # A kind whose hits outpaced her heals is not pulled again for
            # a while (out_of_league_idle): only one hitting her is fought.
            if self.out_of_league_idle(client, obj, hostile_contact):
                continue
            targets.append((distance, x, y, obj))
        if caster is not None and not any(
                entry[3].target_id == caster[3].target_id
                for entry in threats):
            # An adjacent caster across a seam is a threat she fights.
            threats.append(caster)
        if self._engaged_target is not None:
            # Once it has stopped hitting her, an engagement with such a
            # kind is dropped rather than walked back to.
            engaged_entry = next((
                entry for entry in threats
                if entry[3].target_id == self._engaged_target[0]), None)
            # The passer-by she fights is fought to the end: let go, it
            # would only block her again.
            if (engaged_entry is not None and
                    (blocker is None or engaged_entry[3].target_id !=
                     blocker[3].target_id) and
                    self.out_of_league_idle(
                        client, engaged_entry[3], hostile_contact)):
                self.release_engagement(engaged_entry[3].target_id)
                targets = [entry for entry in targets
                           if entry[3].target_id != engaged_entry[3].target_id]
        self._visible_target_count = len(targets)
        self.observe_engaged_target(
            client, threats, preserve_transient=True)
        if await self.restore_combat_loadout(client):
            return
        if await self.restore_normal_weapon(
                client, {entry[3].target_id for entry in threats}):
            return
        nearest_threat = min(threats, key=lambda value: value[0], default=None)
        if (self._engaged_target is not None and
                self._engaged_target[0] in pulled_aside_ids):
            # Never fight a still-set-aside pull, however it became engaged.
            self.release_engagement(self._engaged_target[0])
        engaged_id = self._engaged_target[0] if self._engaged_target else 0
        engaged = next((entry for entry in threats
                        if entry[3].target_id == engaged_id), None)
        if engaged is not None:
            # A fight is progress: the patrol's stall clock starts over.
            self._patrol_stall_since = None
            self._unseen_opponent = (None, 0.0, 0.0)
        # A fielded cone caster gathers a fresh group of chasers into one
        # cone before the pack rules fight it (storm_pull_tick).
        if await self.storm_pull_tick(client, threats):
            return
        nearby_pack = [
            entry for entry in threats
            if entry[0] <= 4 and active_threat(entry)]
        pack_target = None
        if len(nearby_pack) >= 2:
            # Health is above the pack flee threshold here (dynamic_flee).
            # A fielded cone caster's cone covers whoever is already in the
            # fight; anyone else inside is a bystander it would wake.
            fight_ids = {entry[3].target_id for entry in threats
                         if active_threat(entry)} | {engaged_id}
            # Never a set-aside pull by another build than a fielded
            # caster's: a pack holding one is split as before.
            if self.graded_build(client) and any(
                    entry[3].target_id in pulled_aside_ids
                    for entry in nearby_pack):
                fight = ""
                self._pack_split_reason = "set-aside"
            else:
                fight = await self.attack_now(client, nearby_pack, fight_ids)
            if fight in ("cast", "hold"):
                if self.graded_build(client):
                    self._last_action = time.monotonic()
                return
            if fight == "melee":
                pack_target = self.pack_add_first(client, nearby_pack)
        if len(nearby_pack) >= 2 and pack_target is None:
            recorder = getattr(client, "record_action", None)
            if recorder is not None:
                recorder("farm-pack-split", "targets=" + ",".join(
                    str(entry[3].target_id) for entry in nearby_pack) + (
                        f" reason={self._pack_split_reason}"
                        if self._pack_split_reason else ""))
            await self.low_health_retreat(client)
            return
        if not self.neutral_targets and not engaged_id:
            # Aggressive residents visible beyond their authored acquisition
            # radius are route context, not yet combatants. Continue to the
            # isolated pull square instead of selecting one early and walking
            # directly across intervening detection zones.
            targets = [entry for entry in targets if active_threat(entry)]
        if (engaged_id and engaged is None and
                recent_hostile_contact(client)):
            # Healing temporarily targets the player and viewport scrolling
            # may hide the committed monster. Incoming combat text proves it
            # is still active: keep escaping that attacker and never replace
            # it with newly visible wildlife.
            if await self.invisible_finisher_hold(
                    client, engaged_id, ratio):
                return
            if not self.release_unseen_opponent(client, engaged_id, ratio):
                await self.low_health_retreat(client)
            return
        # Finish loot when safe, but never probe a corpse through an attacker
        # already in melee range.
        if (engaged is None and
                (nearest_threat is None or nearest_threat[0] > 2)) and \
                await self.loot_nearby(client):
            return
        if (self.combat_skill_until_level and self.combat_skill and
                not self.training_active(client) and engaged is None and
                not recent_hostile_contact(client) and
                not self._looter.busy(client) and
                not self.corpse_probe_pending(client)):
            # The circuit parent can only review a newly reached skill cap
            # after this farm child becomes idle. Do that between completed
            # loot and the next passive pull, otherwise a dense respawn loop
            # can keep reacquiring now-grey targets forever.
            await client.clear_actions()
            await client.set_combat(False)
            self.complete()
            return
        # Hits from passers-by alone keep no rest from her: she stands, and
        # if they go on for PASSER_PEST_SECONDS she fights one (passers_by).
        hit = recent_hostile_contact(client) and not passer_contact(
            client, safety_threats, passers, 5.0)
        quiet = (engaged is None and
                 (nearest_threat is None or nearest_threat[0] > 2) and
                 not any(active_threat(entry) for entry in threats
                         if entry[3].target_id not in pulled_aside_ids) and
                 not hit)
        if not quiet:
            # A dry caster's rest-stall clock counts quiet rest time only.
            self._dry_rest_sp = None
        if quiet and (self.spell_only_training(client) or
                      (self._caster_dry and self._dry_rest_rising(client))):
            # Spell-only training pulls on a full mana bar, so most of a
            # fight is cast without waiting for mana mid-fight. Resting out
            # of combat also ramps regeneration up (Meditation). Mana
            # regenerates only while she has food in her stomach.
            if await self.bank_mana_crystal(client):
                self._last_action = time.monotonic()
                return
            sp = int(client.state.stats.get("sp", 0) or 0)
            maxsp = int(client.state.stats.get("maxsp", 0) or 0)
            food = int(client.state.stats.get("food", 0) or 0)
            if 0 < maxsp and sp < maxsp and (food > 0 or food_obsolete(client)):
                # A rest is new unless confirmed just now: one left behind by
                # a detour starts over (clears, combat off, logged).
                if not self.training_rest_active():
                    # Restart before upkeep can take the tick.
                    self._training_resting = True
                    recorder = getattr(client, "record_action", None)
                    if recorder is not None:
                        recorder("training-rest", f"sp={sp}/{maxsp}")
                    await client.clear_actions()
                    await client.set_combat(False)
                self._training_rest_at = time.monotonic()
                if await self.maintain_inventory(client):
                    return
                self._last_action = time.monotonic()
                return
        self._training_resting = False
        if (engaged is None and
                (nearest_threat is None or nearest_threat[0] > 2) and
                not any(active_threat(entry) for entry in threats
                        if entry[3].target_id not in pulled_aside_ids) and
                not hit):
            if self.pull_rest_due(client):
                # A kill cost much of her health (or the spot's kills do):
                # rest to near full before the next pull, combat off.
                now = time.monotonic()
                # A rest is new unless confirmed just now: one interrupted
                # by a fight or a detour clears, turns combat off and is
                # logged again; its limit still counts from the first.
                if not self._pull_rest_first:
                    self._pull_rest_first = now
                if not self.pull_rest_active():
                    self._pull_rest_since = now
                    stats = client.state.stats
                    recorder = getattr(client, "record_action", None)
                    if recorder is not None:
                        recorder(
                            "pull-rest",
                            f"hp={stats.get('hp', 0)}/{stats.get('maxhp', 0)} "
                            f"sp={stats.get('sp', 0)}/{stats.get('maxsp', 0)}")
                    await client.clear_actions()
                    await client.set_combat(False)
                self._pull_rest_at = now
                if await self.maintain_inventory(client):
                    return
                self._last_action = now
                return
            self._pull_rest_since = 0.0
        if pack_target is not None:
            # A pack she fights: the adds before the dangerous one
            # (attack_now), caster_first included.
            targets = [pack_target]
        elif caster is not None and caster[3].target_id not in pulled_aside_ids:
            # A caster hurting her within reach comes before any melee
            # attacker, the engaged one included (caster_first).
            targets = [caster]
        elif engaged is not None:
            # Finish the creature deliberately pulled/engaged instead of
            # switching to whichever add happens to step one tile closer.
            targets = [engaged]
        elif any(entry[0] <= 3 and entry[3].target_id not in pulled_aside_ids
                 for entry in threats):
            # A set-aside monster standing near her does not make its
            # packmates targets; it is fought once it arrives or attacks.
            if self.neutral_targets:
                active = [entry for entry in threats if active_threat(entry)]
                if active:
                    targets = active
            else:
                targets = threats
            targets = [entry for entry in targets
                       if entry[3].target_id not in pulled_aside_ids and
                       not self.out_of_league_idle(
                           client, entry[3], hostile_contact)]
        unprepared = (engaged is None and
                      self._unprepared_hold.active(client, self.safety))
        if not unprepared:
            self._unprepared_resting = False
        if not self.rest_for_departure or engaged is not None:
            # A fight in between: combat off is sent again after it.
            self._departure_resting = False
        if ((self.hold_new_pulls or unprepared or self.rest_for_departure)
                and engaged is None):
            # Farming is about to stop (hold_new_pulls), or she has neither
            # a usable heal nor a ready recall below
            # UNPREPARED_PULL_HEALTH: no new pull, only what is beside her
            # or already coming at her.
            targets = [entry for entry in targets
                       if entry[0] <= 1 or active_threat(entry)]
            if not targets:
                if unprepared:
                    await self._unprepared_rest(client, ratio)
                elif self.rest_for_departure and not self._departure_resting:
                    self._departure_resting = True
                    await client.clear_actions()
                    await client.set_combat(False)
                self._last_action = time.monotonic()
                return
        # One at a time (isolated_target) when she chooses whom to pull:
        # nothing within two tiles of her, and no Firestorm for a pack.
        one_at_a_time = (engaged is None and
                         (nearest_threat is None or nearest_threat[0] > 2) and
                         not self.casts_firestorm(client))
        if engaged is None and self.single_target_wizardry(client):
            # Pull only a lone creature (see _lone_target); one already
            # beside her or coming at her is fought regardless.
            targets = [
                entry for entry in targets
                if entry[0] <= 1 or active_threat(entry) or
                self.lone_pull_candidate(client, entry)]
        if (bow_shot is not None and pack_target is None and
                {entry[3].target_id for entry in targets} == {bow_shot.obj.target_id} and
                await self.bow_training_step(client, bow_shot)):
            return
        if (engaged is None and pack_target is None and
                nearest_threat is not None and nearest_threat[0] > 2):
            pull_candidate = min(
                targets, key=lambda value: (
                    not one_at_a_time or
                    not self.isolated_target(value, threats), value[0]),
                default=None)
            finisher_ready = bool(
                pull_candidate and
                self.should_training_finish(client, pull_candidate[3]))
            if not finisher_ready and await self.ranged_pull(client, targets):
                return
            # Distinguish an actually clustered target from an isolated
            # target which merely needs one alignment step for ranged fire.
            candidate = pull_candidate
            clustered = bool(not self.neutral_targets and candidate and any(
                other[3].target_id != candidate[3].target_id and
                max(abs(other[1] - candidate[1]),
                    abs(other[2] - candidate[2])) <= 2
                for other in threats))
            if clustered and await self.low_health_retreat(client):
                return
        if (nearest_threat is not None and nearest_threat[0] <= 2 and
                self._pull_launcher_tag):
            launcher = client.state.items.get(self._pull_launcher_tag)
            self._pull_launcher_tag = 0
            if launcher is not None and launcher.flags & c.ITEM_APPLIED:
                await client.apply(launcher.tag)
                self._last_action = time.monotonic()
                return
        if targets:
            # One at a time: an isolated target (isolated_target) before a
            # nearer one beside others.
            distance, x, y, obj = min(
                targets, key=lambda value: (
                    self._priority_target_ids.get(
                        value[3].target_id, len(self.priority_spawns)),
                    one_at_a_time and
                    not self.isolated_target(value, threats),
                    value[0]))
            if blocker is not None and obj.target_id == blocker[3].target_id:
                # With her weapon when her spell cannot hurt it.
                self.engage_blocker(client, x, y, obj)
            else:
                self.remember_engagement(client, x, y, obj.target_id)
            if distance <= 2 and self.pull_waiting(obj.target_id):
                # The pulled target came to her: fight it normally.
                self._pull_wait_since = 0.0
            if (getattr(client.state, "target_id", 0) != obj.target_id and
                    not await select_target(client, x, y, obj.target_id)):
                # Set aside as unselectable: let go of it, and of the combat
                # earlier retries enabled, so the next tick chooses another
                # actor or patrols on without swinging at whatever it meets.
                self.release_engagement(obj.target_id)
                await client.set_combat(False)
                return
            if not self.target_tile_walkable(client, x, y):
                # Never land a killing blow over water/void: the corpse and
                # rare drop would be unreachable. Keep the target selected,
                # disable auto-melee and make the flyer follow onto shore.
                await self.lure_off_unwalkable_tile(client, x, y, threats)
                return
            self._lure_target_id = 0
            self._lure_target_world = None
            self._lure_progress_at = 0.0
            self._last_lure_step_at = 0.0
            if await self.draw_mana_crystal(client):
                self._last_action = time.monotonic()
                return
            # One enemy: her cone when it kills faster (attack_now); in a
            # pack her weapon fights, attack_now chose already. A caster
            # build's own finisher casts below.
            if (pack_target is None and self.graded_build(client) and
                    await self.attack_now(
                        client, [(distance, x, y, obj)],
                        {entry[3].target_id for entry in threats
                         if active_threat(entry)} | {obj.target_id}) in
                    ("cast", "hold")):
                self._last_action = time.monotonic()
                return
            if await self.training_finisher(client, x, y, obj):
                return
            if self.spell_only_training(client):
                # Never melee a training target: whenever the spell cannot
                # be cast (hurt, line blocked), keep the distance with
                # combat off; safety and retreat handle her health.
                await client.clear_actions()
                await client.set_combat(False)
                spell = self.combat_spell_item(client)
                if spell is not None:
                    await self.caster_kite(client, x, y, obj, spell)
                self._last_action = time.monotonic()
                return
            semantic = map_object_semantic(client, obj)
            # Peaceful creatures must be provoked deliberately: the requested
            # species, and a peaceful blocker occupying a named spawn.
            force = bool(
                (self.target_pattern and self.target_pattern.search(semantic)) or
                obj.target_id in self._spawn_blocker_ids)
            await client.set_combat(True, force=force)
            spell_alignment_pending = False
            if self.combat_spell:
                spell = self.primary_combat_spell(client)
                if spell is not None:
                    direction = self.spell_fire_direction(
                        spell, x, y, cx, cy)
                    if (direction is not None and
                            self.offensive_spell_affordable(client, spell)):
                        now = time.monotonic()
                        if now - self._last_spell_at >= max(
                                0.8, float(client.state.stats.get(
                                    "action_time", 0) or 0)):
                            await client.fire(direction, spell.tag)
                            self.commit_offensive_spell(client, spell)
                            self._last_spell_at = now
                        self._last_action = now
                        return
                    spell_alignment_pending = direction is None
            active_visible = [
                entry for entry in threats if active_threat(entry)]
            isolated_caster = bool(
                len(active_visible) == 1 and
                active_visible[0][3].target_id == obj.target_id and
                self.authored_caster(client, obj))
            stationary_caster = bool(
                isolated_caster and
                self.stationary_caster(client, x, y, obj))
            # Just behind cover: a melee target comes to her rather than
            # she steps back into a caster's line. A caster she is going
            # for she goes for (break_caster_sight never covers from it).
            covering = bool(self._cover_hold_until > time.monotonic() and
                            not self.authored_caster(client, obj))
            if not spell_alignment_pending and not covering:
                if (stationary_caster and
                        await self.caster_orbit(client, x, y, obj)):
                    self._last_action = time.monotonic()
                    return
                if (not stationary_caster and
                        await self.melee_kite(client, x, y, obj)):
                    self._last_action = time.monotonic()
                    return
            if distance <= 1:
                # Target + combat mode drives automatic melee. Movement is
                # reserved for deliberate dodging and positional bonuses.
                await self.melee_position(client, x, y, obj)
            elif (not covering and
                  not await self.post_pull_wait(client, x, y, obj)):
                # One approach/alignment step per safety tick avoids a queued
                # path traversing several unseen aggro radii.
                await self.approach_target(client, x, y, obj)
            self._last_action = time.monotonic()
            return

        if await self.pursue_selected_target_last_seen(
                client, nearest_threat):
            return

        if await self.maintain_inventory(client):
            return

        # A just-seen engaged target may be absent from one scrolling
        # MAP2 frame. Hold position instead of cancelling the pull with
        # a patrol path.
        if self._engaged_target is not None:
            self._last_action = time.monotonic()
            return

        if self.patrol:
            now = time.monotonic()
            position = (client.state.map.path, client.state.map.world_x,
                        client.state.map.world_y)
            # Time away from the patrol (a fight, a rest, loot, a detour)
            # is no stall: the clock starts over (patrol_stall).
            if now - self._patrol_ticked_at > self.PATROL_STALL_GAP_SECONDS:
                self._patrol_stall_since = None
            self._patrol_ticked_at = now
            exp = int(client.state.stats.get("exp", 0) or 0)
            if self._spawn_bumps and exp > self._spawn_bump_exp:
                # What stood in her way may be what she killed.
                self._spawn_bumps.clear()
            if self._patrol_step_attempt is not None:
                path, from_x, from_y, to_x, to_y, sent_at = (
                    self._patrol_step_attempt)
                if position == (path, to_x, to_y):
                    # A step that landed is progress; one only sent is not
                    # (a wall learned square by square stays one stall).
                    self.clear_patrol_stall()
                    self._patrol_step_attempt = None
                    self._spawn_bumps.pop((path, to_x, to_y), None)
                elif (self._patrol_step_through and
                      position == (path, from_x, from_y) and
                      path == client.state.map.path and
                      (to_x, to_y) in passer_squares and
                      now - sent_at >= movement_ack_timeout(client)):
                    # A passer-by on the square her step went on to, no way
                    # going round passers-by: it blocks her way, and she
                    # fights it. (One that stepped into a step going round
                    # them is an ordinary failed step.)
                    self._patrol_step_attempt = None
                    _, x, y, obj = passer_squares[(to_x, to_y)]
                    recorder = getattr(client, "record_action", None)
                    if recorder is not None:
                        recorder("passer-in-way",
                                 f"target={obj.target_id} at={to_x},{to_y}")
                    self.engage_blocker(client, x, y, obj)
                    self._last_action = now
                    return
                elif (position != (path, from_x, from_y) or
                      now - sent_at >= movement_ack_timeout(client)):
                    self._patrol_blocked.add((path, to_x, to_y))
                    self._patrol_step_attempt = None
                    # Only where she still stands: a step that landed before
                    # a fight moved her on is no failed one.
                    if (position == (path, from_x, from_y) and
                            self.map_node is not None and
                            (to_x, to_y) in self.map_node.occupied):
                        self._spawn_bump_exp = exp
                        self._spawn_bumps[(path, to_x, to_y)] = (
                            self._spawn_bumps.get((path, to_x, to_y), 0) + 1)
                else:
                    return
            world_x, world_y = self.patrol[self._patrol_index % len(self.patrol)]
            here = (client.state.map.world_x, client.state.map.world_y)
            if any((int(x), int(y)) == here for x, y in self.patrol):
                self.note_patrol_square(here)
            if here == (world_x, world_y):
                self._patrol_index += 1
                world_x, world_y = self.patrol[self._patrol_index % len(self.patrol)]
            # A storm group square whose group she cannot pay is passed
            # (storm_patrol_skip), and an in-turn square before its turn
            # (turn_patrol_skip); with none left she holds.
            for _ in range(len(self.patrol)):
                if not (self.storm_patrol_skip(client, (world_x, world_y)) or
                        self.turn_patrol_skip(client, (world_x, world_y))):
                    self._turn_open = (int(world_x), int(world_y))
                    break
                self._patrol_index += 1
                world_x, world_y = self.patrol[
                    self._patrol_index % len(self.patrol)]
            else:
                self._last_action = time.monotonic()
                return
            # Live on 2026-12-11 she paced between two neighbouring squares
            # every 2 s while she waited for respawns (patrol_holds).
            if self.patrol_holds(
                    client, (client.state.map.world_x,
                             client.state.map.world_y),
                    (world_x, world_y)):
                self.note_patrol_square((world_x, world_y))
                self._patrol_index += 1
                self._patrol_stall_since = None
                self._last_action = time.monotonic()
                return
            if self.map_node is not None:
                here = (client.state.map.world_x, client.state.map.world_y)
                goal = (world_x, world_y)
                avoid = (set() if goal in self._patrol_relaxed else
                         self.pull_avoidance.get(goal, set()))
                blocks = {(x, y) for path, x, y in self._patrol_blocked
                          if path == client.state.map.path}
                # Never up to a far attacker she farms on from.
                far = self.far_attackers(client)
                avoid = avoid | far
                # Round one that out-healed her, where a way goes round it:
                # it is not fought, so its reach is no place to walk.
                wary, wary_in_view = self.wary_squares(client, threats, now)
                # Never over a spawn square in its reach.
                for px, py in wary_in_view & self.map_node.occupied:
                    self._spawn_bump_exp = exp
                    self._spawn_bumps[(client.state.map.path, px, py)] = (
                        self.SPAWN_WALL_BUMPS)
                direction = 0
                if wary:
                    direction, self._patrol_step_through = self.patrol_step(
                        here, goal, blocks | avoid | wary, passer_squares)
                if not direction:
                    direction, self._patrol_step_through = self.patrol_step(
                        here, goal, blocks | avoid, passer_squares)
                hold_reason = "no-step"
                if not direction and avoid and here != goal:
                    direction, self._patrol_step_through = self.press_on(
                        client, here, goal, blocks | wary | far,
                        passer_squares,
                        # Holding shakes off no attacker she cannot see: she
                        # farms on under it (unseen_farm_on), so here too.
                        safe=(ratio >= self.safety.heal_below and
                              (not hostile_contact or
                               self.unseen_farm_on(client, now)) and
                              not any(active_threat(entry)
                                      for entry in safety_threats)))
                if not direction and blocks:
                    # Live on 2026-12-18 squares learned as blocked cut
                    # every way to her one patrol square at Torathog's
                    # outpost, and she stood still for 46 minutes. When
                    # they alone cut it, she forgets them (as navigation
                    # does: LEARNED_BLOCK_RESET_SECONDS) and steps, at
                    # most once a PATROL_BLOCK_RESET_SECONDS, so a square
                    # truly blocked is not retried every step.
                    direction, through = self.patrol_step(
                        here, goal, avoid, passer_squares)
                    if (direction and now - self._patrol_blocks_reset_at <
                            self.PATROL_BLOCK_RESET_SECONDS):
                        direction, hold_reason = 0, "learned-blocks"
                    if direction:
                        self._patrol_blocks_reset_at = now
                        self._patrol_step_through = through
                        self._patrol_blocked = {
                            entry for entry in self._patrol_blocked
                            if entry[0] != client.state.map.path}
                        recorder = getattr(client, "record_action", None)
                        if recorder is not None:
                            recorder("patrol-blocks-reset",
                                     f"goal={world_x},{world_y} "
                                     f"count={len(blocks)}")
                if direction:
                    self.note_storm_plan(client, (world_x, world_y))
                    await client.clear_actions()
                    mover = getattr(client, "move", None)
                    if mover is not None:
                        dx, dy = c.DIRECTION_DELTAS[direction]
                        await mover(direction)
                        self._patrol_step_attempt = (
                            client.state.map.path,
                            client.state.map.world_x,
                            client.state.map.world_y,
                            client.state.map.world_x + dx,
                            client.state.map.world_y + dy, now)
                    else:
                        dx, dy = c.DIRECTION_DELTAS[direction]
                        await client.move_to_view(cx + dx, cy + dy)
                else:
                    if (here != goal and self.patrol_stall(
                            client, here, now, passer_squares)):
                        # A way through the kept-out squares: on it from
                        # the next tick.
                        self._last_action = time.monotonic()
                        return
                    # No step to it: she holds where she stands, noted at
                    # most once a minute so a long hold shows. On it (one
                    # patrol square: a wait for respawns) she does not.
                    if (here != goal and
                            now - self._patrol_hold_noted_at >= 60.0):
                        self._patrol_hold_noted_at = now
                        recorder = getattr(client, "record_action", None)
                        if recorder is not None:
                            recorder("patrol-hold",
                                     f"goal={world_x},{world_y} "
                                     f"reason={hold_reason}")
                    self._patrol_index += 1
                self._last_action = time.monotonic()
                return
            # Patrol waypoints are stable authored-map coordinates, not
            # viewport cells. This lets a policy survive scrolling viewports.
            x = max(1, min(client.state.map.width - 2,
                           cx + world_x - client.state.map.world_x))
            y = max(1, min(client.state.map.height - 2,
                           cy + world_y - client.state.map.world_y))
        else:
            margin = 3
            if self.map_bounds is not None:
                # Explore in short local hops. Viewport-edge patrol clicks can
                # traverse several aggro radii before the next safety tick.
                world_x = random.randint(
                    max(0, client.state.map.world_x - 3),
                    min(self.map_bounds[0] - 1,
                        client.state.map.world_x + 3))
                world_y = random.randint(
                    max(0, client.state.map.world_y - 3),
                    min(self.map_bounds[1] - 1,
                        client.state.map.world_y + 3))
                x = max(1, min(client.state.map.width - 2,
                               cx + world_x - client.state.map.world_x))
                y = max(1, min(client.state.map.height - 2,
                               cy + world_y - client.state.map.world_y))
            else:
                x = random.randint(
                    margin, client.state.map.width - margin - 1)
                y = random.randint(
                    margin, client.state.map.height - margin - 1)
        await client.move_to_view(x, y)
        self._last_action = time.monotonic()


class BuyGroundItemsTask(BotTask):
    """Buy a named unpaid stack from the shop square underfoot."""

    def __init__(self, item_pattern: str, quantity: int, *,
                 cash_reserve: int | None = None):
        super().__init__(f"buy:{item_pattern}")
        self.pattern = re.compile(item_pattern, re.I)
        self.quantity = max(1, int(quantity))
        self.cash_reserve = (None if cash_reserve is None else
                             max(0, int(cash_reserve)))
        self._initial = 0
        self._goal = 0
        self._feedback_start = 0
        self._attempt_at = 0.0
        self._attempt_inventory_quantity = 0
        self._candidate = 0
        self._examined_at = 0.0
        self._examine_attempts = 0

    def _inventory_quantity(self, client: AtrinikClient) -> int:
        return sum(item.quantity for item in client.state.inventory
                   if self.pattern.search(item.name))

    async def start(self, client: AtrinikClient) -> None:
        await super().start(client)
        self._initial = self._inventory_quantity(client)
        self._goal = self._initial + self.quantity
        self._feedback_start = client.state.message_count

    async def tick(self, client: AtrinikClient) -> None:
        if self.status == TaskStatus.READY:
            await self.start(client)
        feedback = "\n".join(
            entry[3].casefold() for entry in
            client.state.messages_since(self._feedback_start) if len(entry) > 3)
        # "You lack the skill to use that." is a dropped cast, no shop's.
        if re.search(r"\b(you lack(?! the skill)|not enough money|cannot afford)\b",
                     feedback):
            # A server can place an unaffordable item in inventory but refuse
            # every shop exit. Return it immediately instead of declaring the
            # pickup complete and trapping navigation inside the shop.
            unpaid = next((item for item in client.state.inventory
                           if self.pattern.search(item.name) and
                           item.flags & c.ITEM_UNPAID), None)
            if unpaid is not None:
                await client.move_item(0, unpaid.tag, unpaid.quantity)
            self.fail("shop rejected purchase: insufficient money")
            return
        inventory_quantity = self._inventory_quantity(client)
        if inventory_quantity >= self._goal:
            self.complete()
            return
        if self._attempt_at:
            if inventory_quantity > self._attempt_inventory_quantity:
                # Shop stock is commonly authored in stacks of five.  Treat
                # each authoritative inventory increase as one completed
                # purchase and begin another quote/pickup cycle until the
                # requested reserve is actually present.
                self._attempt_at = 0.0
                self._candidate = 0
                self._examined_at = 0.0
                self._examine_attempts = 0
                self._feedback_start = client.state.message_count
            elif time.monotonic() - self._attempt_at > 2.5:
                self.fail("shop purchase produced no item or payment feedback")
                return
            else:
                return
        stock = next((item for item in client.state.ground
                      if self.pattern.search(item.name)), None)
        if stock is None:
            self.fail("requested shop stock is not underfoot")
            return
        now = time.monotonic()
        if self.cash_reserve is not None:
            if not self._candidate:
                self._candidate = stock.tag
                self._feedback_start = client.state.message_count
                await client.examine(stock.tag)
                self._examine_attempts = 1
                recorder = getattr(client, "record_action", None)
                if recorder is not None:
                    recorder("shop-cost-check", stock.name)
                self._examined_at = now
                return
            quoted = "\n".join(
                entry[3] for entry in
                client.state.messages_since(self._feedback_start)
                if len(entry) > 3)
            cost = BuyShopUpgradeTask.parse_cost(quoted)
            if cost is None:
                if now - self._examined_at <= 2.0:
                    return
                if self._examine_attempts < 3:
                    self._feedback_start = client.state.message_count
                    await client.examine(self._candidate)
                    self._examine_attempts += 1
                    self._examined_at = now
                    recorder = getattr(client, "record_action", None)
                    if recorder is not None:
                        recorder(
                            "shop-cost-check-retry",
                            f"tag={self._candidate} attempt="
                            f"{self._examine_attempts}/3")
                    return
                self.fail("shop examination did not report a price")
                return
            wallet = BuyShopUpgradeTask.wallet_value(client)
            if cost > max(0, wallet - self.cash_reserve):
                self.fail(
                    f"shop item costs {format_money(cost)}, wallet "
                    f"{format_money(wallet)}, reserve "
                    f"{format_money(self.cash_reserve)}")
                return
            stock = client.state.items.get(self._candidate)
            if stock is None or stock.location != 0:
                self.fail("shop stock disappeared before purchase")
                return
        remaining = self._goal - self._inventory_quantity(client)
        await BuyShopUpgradeTask.send_purchase(
            client, cost if self.cash_reserve is not None else 0,
            lambda: client.move_item(
                client.state.player_tag, stock.tag,
                min(stock.quantity, remaining)))
        self._attempt_inventory_quantity = inventory_quantity
        self._attempt_at = now


class BuyShopUpgradeTask(BotTask):
    """Buy one meaningful, identified and budgeted upgrade underfoot.

    Each purchase is kept in her memory (``purchase_identity``,
    ``client.note_upgrade_purchase``): stock she bought before is never
    bought again within PURCHASE_MEMORY_SECONDS. Gear is not used up, so a
    second purchase only repeats one that was undone: live (issue 235) the
    name-score fallback rated plain shop stock an upgrade, the equip loop
    left it unworn, the junk sale or apartment storage shed it, and the
    next sweep bought it again, day after day."""

    coin_values = COIN_VALUES
    PURCHASE_MEMORY_SECONDS = 30 * 24 * 3600.0

    def __init__(self, *, min_improvement: int = 25,
                 cash_reserve: int = 1_000,
                 spend_fraction: float = 0.25,
                 allow_launchers: bool = True,
                 caster_stats: bool = False,
                 style: str = ""):
        super().__init__("buy-shop-upgrade")
        self.min_improvement = max(1, int(min_improvement))
        self.cash_reserve = max(0, int(cash_reserve))
        self.spend_fraction = max(0.01, min(1.0, float(spend_fraction)))
        self.allow_launchers = bool(allow_launchers)
        # The owning circuit sets this while she trains Wizardry, as the
        # farm's maintain_inventory does for carried gear.
        self.policy = InventoryPolicy(caster_stats=bool(caster_stats))
        # GearScorer's profile; caster while she trains Wizardry.
        self.policy.gear_style = style or (
            "caster" if caster_stats else "melee")
        self._candidate = 0
        self._feedback_start = 0
        self._examined_at = 0.0
        self._move_at = 0.0
        self._rejected: set[int] = set()
        # Stock set aside as bought before (_skip_bought_before).
        self._bought_before: set[int] = set()
        self._inventory_before: set[int] = set()
        self._purchase_name = ""
        self._purchase_face = 0
        # What she bought (purchase_identity), for a sweep that sees it
        # paid before it saw it unpaid (note_paid).
        self.purchase_identity_sent = ""

    @staticmethod
    def purchase_identity(client: AtrinikClient, item: Item) -> str:
        """What makes two shop stocks the same purchase: the face's name
        and the shown name, folded (a material or a "+N" is in the name).
        Never the tag, which a restock or a login changes."""
        name = " ".join(str(item.name).split()).casefold()
        if not name:
            return ""
        face = str((getattr(client, "faces", {}) or {}).get(item.face, "") or "")
        return f"{face.casefold()}|{name}"

    def bought_before(self, client: AtrinikClient, item: Item) -> bool:
        """Whether she bought this stock within PURCHASE_MEMORY_SECONDS."""
        purchases = getattr(client.state, "upgrade_purchases", None) or {}
        at = purchases.get(self.purchase_identity(client, item))
        return at is not None and time.time() - at < self.PURCHASE_MEMORY_SECONDS

    @classmethod
    def note_paid(cls, client: AtrinikClient) -> None:
        """Remember each purchase once it is paid for. Stock is hers only
        once she crosses the shop mat: one that clears ITEM_UNPAID is
        remembered (``client.note_upgrade_purchase``); one that leaves her
        pack unpaid (back to the shop) is not. Her unpaid stock is kept in
        ``client.state.unpaid_stock`` (tag -> identity and how many paid
        copies she carried then), so a sweep that ends or fails
        before she pays leaves it to the next one, which checks before it
        buys anything. Pickup timing does not matter, nor whether this
        process saw the pickup. ShopUpgradeSweepTask calls it each tick
        and after its checkout."""
        unpaid = getattr(client.state, "unpaid_stock", None)
        if unpaid is None:
            return
        noter = getattr(client, "note_upgrade_purchase", None)
        carried = {item.tag: item for item in client.state.inventory}

        def paid_copies(identity: str) -> int:
            # By quantity, not tag: a login renumbers every tag, and a
            # paid stack may take the bought one in.
            return sum(max(1, int(other.quantity or 1)) for other in carried.values()
                       if not other.flags & c.ITEM_UNPAID and
                       cls.purchase_identity(client, other) == identity)

        for tag, (identity, copies) in tuple(unpaid.items()):
            item = carried.get(tag)
            if item is not None and item.flags & c.ITEM_UNPAID:
                continue
            del unpaid[tag]
            # Paid under its tag, or (gone: a merge or a login renumbered
            # it) more paid copies of it than she carried before.
            paid = item is not None or paid_copies(identity) > copies
            if paid and identity and noter is not None:
                noter(identity)
        for item in carried.values():
            if item.flags & c.ITEM_UNPAID and item.tag not in unpaid:
                identity = cls.purchase_identity(client, item)
                unpaid[item.tag] = (identity, paid_copies(identity))

    def _skip_bought_before(self, client: AtrinikClient) -> None:
        """Set aside the stock she bought before, recording each one this
        task would otherwise have weighed (``_select``'s rules)."""
        recorder = getattr(client, "record_action", None)
        for item in client.state.ground:
            if (not item.flags & c.ITEM_UNPAID or item.tag in self._bought_before or
                    not self.bought_before(client, item)):
                continue
            self._bought_before.add(item.tag)
            weighed = (self._upgrade_score(client, item) >= 0 or
                       (item.quality == 255 and
                        self._prototype(client, item) is not None and
                        self._structurally_eligible(client, item)))
            if weighed and recorder is not None:
                recorder("shop-upgrade-skip", f"{item.name} reason=bought-before")

    @classmethod
    def parse_cost(cls, text: str) -> int | None:
        match = re.search(r"would cost you ([^.]+)\.", text, re.I)
        if match is None:
            return None
        total = 0
        for amount, denomination in re.findall(
                r"(\d+)\s+(copper|silver|gold|jade|mithril|amber)",
                match.group(1), re.I):
            total += int(amount) * cls.coin_values[denomination.casefold()]
        return total or None

    @classmethod
    def wallet_value(cls, client: AtrinikClient) -> int:
        return (cls.carried_wallet_value(client) +
                int(getattr(client.state, "bank_balance", 0) or 0))

    @classmethod
    def carried_wallet_value(cls, client: AtrinikClient) -> int:
        total = 0
        for item in client.state.inventory:
            if item.item_type != c.TYPE_MONEY:
                continue
            denomination = next((name for name in cls.coin_values
                                 if name in item.name.casefold()), None)
            if denomination is not None:
                total += cls.coin_values[denomination] * item.quantity
        return total

    @classmethod
    def account_purchase(cls, client: AtrinikClient, cost: int) -> int:
        """Reserve the bank-funded portion until inventory payment lands.

        Returns the amount reserved from the bank balance.
        """
        bank_spend = max(0, int(cost) - cls.carried_wallet_value(client))
        if not bank_spend or not getattr(client.state, "bank_balance_known", False):
            return 0
        balance = int(client.state.bank_balance)
        reserved = min(bank_spend, max(0, balance))
        cls._set_bank_balance(client, balance - reserved)
        return reserved

    @staticmethod
    def _set_bank_balance(client: AtrinikClient, balance: int) -> None:
        """Record a locally accounted balance. It is no new observation of
        the bank, so the last observation time is kept."""
        setter = getattr(client, "set_bank_balance", None)
        if setter is not None:
            setter(balance, observed_at=float(
                getattr(client.state, "bank_balance_observed_at", 0.0) or 0.0))
        else:
            client.state.bank_balance = balance

    @classmethod
    async def send_purchase(cls, client: AtrinikClient, cost: int,
                            send: Callable[[], Awaitable[Any]]) -> None:
        """Reserve a purchase's bank funds, then send its request.

        When the connection is lost during the send, the server may or may
        not have processed the purchase, so the reserved balance is neither
        kept nor refunded: it is forgotten, and the next budgeted purchase
        reads the bank's real balance first.
        """
        reserved = cls.account_purchase(client, cost)
        try:
            await send()
        except ConnectionError:
            if reserved:
                forget = getattr(client, "forget_bank_balance", None)
                if forget is not None:
                    forget()
                else:
                    client.state.bank_balance = 0
                    client.state.bank_balance_known = False
            raise

    @staticmethod
    def _prototype(client: AtrinikClient, item: Item
                   ) -> EquipmentPrototype | None:
        face = getattr(client, "faces", {}).get(item.face, "").casefold()
        candidates = equipment_face_catalog().get(face, ())
        if item.item_type:
            candidates = tuple(
                value for value in candidates
                if value.item_type == item.item_type)
        identities = {(value.item_type, value.item_skill)
                      for value in candidates}
        if len(identities) != 1:
            return None
        return max(candidates, key=lambda value: value.base_score,
                   default=None)

    def _hydrate_ground_type(self, client: AtrinikClient, item: Item
                             ) -> EquipmentPrototype | None:
        prototype = self._prototype(client, item)
        if prototype is None:
            return None
        if not item.item_type:
            item.item_type = prototype.item_type
        item.extra.setdefault("inferred_item_skill", prototype.item_skill)
        item.extra.setdefault("inferred_skill_name", prototype.skill_name)
        item.extra.setdefault("inferred_item_level", prototype.item_level)
        return prototype

    def _skill_name(self, client: AtrinikClient, item: Item) -> str:
        inferred = str(item.extra.get("inferred_skill_name", ""))
        if inferred:
            return inferred.casefold()
        skill = client.state.items.get(item.required_skill_tag)
        return skill.name.casefold() if skill is not None else ""

    def _structurally_eligible(self, client: AtrinikClient, candidate: Item
                               ) -> bool:
        prototype = self._hydrate_ground_type(client, candidate)
        if (candidate.item_type not in self.policy.equipment_types or
                candidate.flags & (c.ITEM_CURSED | c.ITEM_DAMNED)):
            return False
        # A configured spell build deliberately keeps its shield readied and
        # never fires physical launchers. Do not spend progression funds on
        # equipment which the combat policy is guaranteed not to use.
        if candidate.item_type == c.TYPE_BOW and not self.allow_launchers:
            return False
        required_level = candidate.required_level or (
            prototype.item_level if prototype is not None else 0)
        if required_level > int(client.state.stats.get("level", 0)):
            return False
        slots = self.policy.equipment_slots.get(candidate.item_type, ())
        current = [client.state.items[tag] for slot in slots
                   if (tag := client.state.equipment.get(slot))
                   in client.state.items]
        if candidate.item_type in (c.TYPE_WEAPON, c.TYPE_BOW) and current:
            candidate_skill = self._skill_name(client, candidate)
            current_skills = {self._skill_name(client, item)
                              for item in current}
            current_skills.discard("")
            if (candidate_skill and current_skills and
                    candidate_skill not in current_skills):
                return False
        return True

    def _gear_score(self, client: AtrinikClient, item: Item) -> int:
        prototype = self._prototype(client, item)
        examined = item.extra.get("examined_gear_score")
        base = (int(examined) if examined is not None else
                prototype.base_score if prototype is not None else 0)
        return self.policy.gear_score(item) + shown_defence(client, item) + base

    def _upgrade_score(self, client: AtrinikClient, candidate: Item) -> int:
        """The candidate's gain over what she owns for its slot, on
        GearScorer's scale (the equip loop's), or -1 when it is no upgrade
        by min_improvement."""
        if (not self._structurally_eligible(client, candidate) or
                not self.policy.identified(candidate)):
            return -1
        slots = self.policy.equipment_slots.get(candidate.item_type, ())
        current = [client.state.items[tag] for slot in slots
                   if (tag := client.state.equipment.get(slot))
                   in client.state.items]
        if len(slots) == 1:
            # A useful one-slot item may be carried but intentionally not
            # readied yet (notably a bow awaiting ammunition/training). Count
            # the best owned copy as the purchase baseline so a resumed sweep
            # cannot buy the same apparent "empty-slot upgrade" repeatedly.
            current_by_tag = {item.tag: item for item in current}
            current_by_tag.update({
                item.tag: item for item in client.state.inventory
                if item.item_type == candidate.item_type and
                not item.flags & c.ITEM_UNPAID and
                self.policy.identified(item)
            })
            current = list(current_by_tag.values())
        # The same scorer as the equip loop, on one scale: effective stats
        # when the stock and what she owns were all examined, else the
        # name score (with this examine's score for the stock).
        # A purchase adds the stock's weight; what she owns stays carried.
        scorer = gear_scorer(client, self.policy,
                             lambda item: self._gear_score(client, item),
                             weight_for=WEIGHT_UNOWNED)
        free = len(current) < len(slots)
        if free:
            # A free slot (the second ring): nothing worn is displaced; a
            # spare she already carries is the baseline, so she never buys
            # what the equip loop declined to wear.
            # Only a spare the equip loop could wear (its filters).
            level = int(client.state.stats.get("level", 0) or 0)
            current = [item for item in client.state.inventory
                       if item.item_type == candidate.item_type and
                       not item.flags & (c.ITEM_APPLIED | c.ITEM_UNPAID |
                                         c.ITEM_CURSED | c.ITEM_DAMNED) and
                       item.required_level <= level and
                       self.policy.identified(item)]
        mine, theirs, effective = scorer.compare(candidate, current)
        scored = list(zip(theirs, current))
        baseline = ((max if len(slots) == 1 or free else min)(
            scored, key=lambda value: value[0]) if scored else None)
        improvement = mine - (baseline[0] if baseline is not None else 0)
        # Once she is loaded, GearScorer charges the stock's weight
        # (weight_cost): a purchase adds it; what she owns stays carried.
        # A free slot displaces nothing, so no caster displacement margin.
        margin = (scorer.displacement_margin(baseline[1], effective)
                  if baseline is not None and not free else 0)
        if improvement < self.min_improvement + margin:
            return -1
        # The name score is no common scale: the stock was just examined, so
        # its armour class and protections count in full, while what she
        # wears counts by its name until its own examine is answered, which
        # every reconnect undoes. Live, plain starter armour so beat her
        # best mail. Where stats are known for both, they must agree.
        if not effective and baseline is not None:
            gain = scorer.known_value(candidate)
            for rival in current if len(slots) == 1 or free else [baseline[1]]:
                owned = scorer.known_value(rival)
                if (gain is not None and owned is not None and
                        gain - owned < self.min_improvement):
                    return -1
        return improvement

    def _select(self, client: AtrinikClient) -> Item | None:
        candidates = [item for item in client.state.ground
                      if item.flags & c.ITEM_UNPAID and
                      item.tag not in self._rejected and
                      item.tag not in self._bought_before]
        known = [item for item in candidates
                 if self._upgrade_score(client, item) >= 0]
        if known:
            return max(known, key=lambda item: self._upgrade_score(client, item))
        # Ground packets omit type/quality. Examine only stock whose face maps
        # unambiguously to compatible equipment; the examine response must
        # prove identification before it can be purchased.
        unknown = [item for item in candidates
                   if item.quality == 255 and
                   self._prototype(client, item) is not None and
                   self._structurally_eligible(client, item)]
        return max(unknown, key=lambda item: self._prototype(
            client, item).base_score, default=None)

    def _apply_examine_metadata(self, client: AtrinikClient, candidate: Item,
                                feedback: str,
                                answer_lines: Sequence[str] | None = None) -> bool:
        """Read the stock's examine. ``answer_lines``: the game-channel
        lines its answer may be in (never chat); the feedback's lines when
        not given."""
        # The examine answer's base stats, read as GearExaminer reads
        # carried gear's: only the line that answers for this item's name
        # (never another item's answer or a chat line), its description in
        # the name for a ring, amulet or trinket. A line with no stats is
        # stored too, so the stock is on the same scale as her own gear.
        lines = feedback.splitlines() if answer_lines is None else answer_lines
        answer = next((line for line in lines
                       if examine_answers(line.strip(), candidate.name)), None)
        if answer is not None:
            rest = re.sub(r"^That is an? ", "That is ", answer.strip())[
                len(f"That is {candidate.name}"):]
            shown = (candidate.name + rest
                     if candidate.item_type in MAGIC_HIDDEN_TYPES else rest)
            candidate.extra["gear_examine"] = {
                "name": candidate.name,
                "base": base_to_json(parse_description(shown) or BaseStats()),
                "text": answer.strip()[:120],
                "at": time.time()}
        quality = re.search(
            r"Qua:\s*(\d+)\s+Con:\s*(Indestructible|\d+)",
            feedback, re.I)
        if quality is not None:
            candidate.quality = int(quality.group(1))
            candidate.condition = (candidate.quality
                                   if quality.group(2).casefold() ==
                                   "indestructible" else
                                   int(quality.group(2)))
        level = re.search(
            r"needs a level of (\d+)(?: in ([^.]+))? to use", feedback, re.I)
        if level is not None:
            candidate.required_level = int(level.group(1))
            if level.group(2):
                candidate.extra["inferred_skill_name"] = (
                    level.group(2).strip().casefold())
        # Ground-item packets deliberately omit the rolled equipment fields.
        # The examination description is authoritative for the actual shop
        # instance, including magical bonuses, protections and attack speed.
        # Preserve a normalized score on this exact object rather than
        # comparing only its static face/archetype prototype.
        fields = {
            key.casefold(): int(value)
            for key, value in re.findall(
                r"\b(wc|dam|ac|block|absorb)([+-]\d+)%?",
                feedback, re.I)
        }
        damage = fields.get("dam", 0)
        delay = re.search(r"\(([0-9]+(?:\.[0-9]+)?) sec\)",
                          feedback, re.I)
        damage_score = damage * 20
        if candidate.item_type == c.TYPE_WEAPON and delay is not None:
            seconds = max(0.125, float(delay.group(1)))
            damage_score = int(damage * 40 / seconds)
        protections = re.search(
            r"\(Protections:\s*([^)]*)\)", feedback, re.I)
        # Weighted as in an item name, where shown_defence already counts
        # them when the stock's ground name shows them.
        shown, named = parse_description(feedback), parse_description(candidate.name)
        points = protection_need.points(client)
        protection_score = (
            0 if shown is None or named is not None and named.protections else
            round(defence_worth(points, shown.protections,
                                off=_replaced_protections(client, candidate))))
        attack_score = 0
        attacks = re.search(r"\(Attacks:\s*([^)]*)\)", feedback, re.I)
        if attacks is not None:
            attack_parts = [
                (name.casefold(), int(value))
                for name, value in re.findall(
                    r"([a-z_ ]+)\s*[+]([0-9]+)%",
                    attacks.group(1), re.I)
            ]
            physical = {"impact", "slash", "cleave", "pierce"}
            # Every ordinary weapon reports its base physical distribution,
            # normally one school at +100%. It is not a +100 bonus and the
            # source-derived baseline does not score it. Count only physical
            # excess above 100 plus genuine secondary attack types so an
            # examined shop weapon is comparable with carried equipment.
            physical_total = sum(
                value for name, value in attack_parts if name.strip() in physical)
            attack_score = max(0, physical_total - 100) + sum(
                value for name, value in attack_parts if name.strip() not in physical)
        stat_matches = re.findall(
            r"\b(Str|Dex|Con|Int|Pow|Cha)([+-]\d+)\b",
            feedback, re.I)
        resource_matches = re.findall(
            r"\b(hp|mana)([+-]\d+)\b", feedback, re.I)
        caster = self.policy.caster_stats and caster_bonuses(feedback)
        if caster:
            # gear_score values these from the stock's name, or from this
            # examination when the ground name lacks them; never twice.
            candidate.extra["examined_caster_bonuses"] = caster
            stat_matches = [
                (name, value) for name, value in stat_matches
                if name.casefold() not in ("int", "pow")]
            resource_matches = [
                (name, value) for name, value in resource_matches
                if name.casefold() != "mana"]
        stat_score = sum(int(value) * 40 for _, value in stat_matches)
        resource_score = sum(int(value) for _, value in resource_matches)
        special_score = (
            0 if shown is None or named is not None and named.specials else
            round(defence_worth(points, (), shown.specials)))
        if (fields or delay is not None or protections is not None or
                attacks is not None or stat_matches or resource_matches or
                special_score or caster):
            candidate.extra["examined_gear_score"] = (
                damage_score + fields.get("wc", 0) * 10 +
                fields.get("ac", 0) * 20 +
                fields.get("block", 0) * 2 +
                fields.get("absorb", 0) * 2 + protection_score +
                attack_score + stat_score + resource_score + special_score)
            candidate.extra["examined_gear_detail"] = {
                **fields, "protections": protection_score,
                "attacks": attack_score, "stats": stat_score,
                "resources": resource_score, "special": special_score,
            }
        return self.policy.identified(candidate)

    async def tick(self, client: AtrinikClient) -> None:
        if self.status == TaskStatus.READY:
            await self.start(client)
        if self.policy.caster_stats:
            self.policy.caster_profile = CasterProfile.from_client(client)
        now = time.monotonic()
        if self._move_at:
            item = client.state.items.get(self._candidate)
            arrived = (item is not None and
                       item.location == client.state.player_tag)
            if not arrived:
                arrived = any(
                    candidate.tag not in self._inventory_before and
                    candidate.name.casefold() == self._purchase_name and
                    (not self._purchase_face or
                     candidate.face == self._purchase_face)
                    for candidate in client.state.inventory)
            if arrived:
                self.complete()
            elif now - self._move_at > 2.5:
                self.fail("shop upgrade did not enter inventory")
            return
        if not self._candidate:
            self._skip_bought_before(client)
            candidate = self._select(client)
            if candidate is None:
                unpaid = [
                    item for item in client.state.ground
                    if item.flags & c.ITEM_UNPAID and
                    item.tag not in self._bought_before
                ]
                meaningful = sum(
                    self._upgrade_score(client, item) >= 0 or
                    (item.quality == 255 and
                     self._prototype(client, item) is not None and
                     self._structurally_eligible(client, item))
                    for item in unpaid)
                recorder = getattr(client, "record_action", None)
                if recorder is not None:
                    recorder(
                        "shop-upgrade-scan",
                        f"stock={len(unpaid)} meaningful={meaningful} "
                        f"budget-rejected={len(self._rejected)} " +
                        (f"bought-before={len(self._bought_before)} "
                         if self._bought_before else "") +
                        "result=no-upgrade")
                self.complete()
                return
            self._candidate = candidate.tag
            self._feedback_start = client.state.message_count
            await client.examine(candidate.tag)
            recorder = getattr(client, "record_action", None)
            if recorder is not None:
                recorder("shop-upgrade-check", candidate.name)
            self._examined_at = now
            return
        feedback = "\n".join(
            entry[3] for entry in client.state.messages_since(self._feedback_start)
            if len(entry) > 3)
        cost = self.parse_cost(feedback)
        if cost is None:
            if now - self._examined_at <= 2.0:
                return
            rejected = client.state.items.get(self._candidate)
            recorder = getattr(client, "record_action", None)
            if recorder is not None:
                recorder(
                    "shop-upgrade-skip",
                    f"{rejected.name if rejected is not None else self._candidate} "
                    "reason=no-identified-price")
            self._rejected.add(self._candidate)
            self._candidate = 0
            self._examined_at = 0.0
            return
        candidate = client.state.items.get(self._candidate)
        if candidate is None:
            self.fail("shop upgrade disappeared after examination")
            return
        identified = self._apply_examine_metadata(
            client, candidate, feedback,
            [str(entry[3]) for entry in client.state.messages_since(self._feedback_start)
             if len(entry) > 3 and entry[1] == c.CHAT_TYPE_GAME])
        improvement = self._upgrade_score(client, candidate)
        if not identified or improvement < 0:
            recorder = getattr(client, "record_action", None)
            if recorder is not None:
                recorder(
                    "shop-upgrade-skip",
                    f"{candidate.name} reason=" +
                    ("unidentified" if not identified else "no-improvement"))
            self._rejected.add(self._candidate)
            self._candidate = 0
            self._examined_at = 0.0
            return
        wallet = self.wallet_value(client)
        budget = min(max(0, wallet - self.cash_reserve),
                     int(wallet * self.spend_fraction))
        if cost > budget:
            rejected = client.state.items.get(self._candidate)
            recorder = getattr(client, "record_action", None)
            if recorder is not None:
                recorder(
                    "shop-upgrade-reject",
                    f"{rejected.name if rejected is not None else self._candidate} "
                    f"cost={format_money(cost)} budget={format_money(budget)}")
            self._rejected.add(self._candidate)
            self._candidate = 0
            self._examined_at = 0.0
            return
        candidate = client.state.items.get(self._candidate)
        if candidate is None:
            self.fail("shop upgrade disappeared before purchase")
            return
        self._inventory_before = {
            item.tag for item in client.state.inventory}
        self._purchase_name = candidate.name.casefold()
        self._purchase_face = candidate.face
        self.purchase_identity_sent = self.purchase_identity(client, candidate)
        await self.send_purchase(
            client, cost, lambda: client.move_item(
                client.state.player_tag, candidate.tag, candidate.quantity))
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("shop-upgrade-buy",
                     f"{candidate.name} cost={format_money(cost)} "
                     f"budget={format_money(budget)}")
        self._move_at = now


@lru_cache(maxsize=1)
def authored_plurals() -> dict[str, frozenset[str]]:
    """Folded archetype names mapped to their folded authored plurals
    (``name_pl``) in the locked content. The server names a stack of more
    than one by its plural (object_get_display_name in item.c), so "buy 25
    free-range chicken leg" arrives as "free-range chicken legs". Loaded
    once; without content, none."""
    try:
        records = load_archetypes()
    except Exception as error:
        log.warning("authored plurals unavailable: %s", error)
        return {}
    plurals: dict[str, set[str]] = {}
    for arch, record in records.items():
        attrs = record.get("attrs", {}) or {}
        name = str(attrs.get("name") or arch).strip().casefold()
        plural = str(attrs.get("name_pl") or "").strip().casefold()
        if name and plural:
            plurals.setdefault(name, set()).add(plural)
    return {name: frozenset(values) for name, values in plurals.items()}


def stock_names(name: str) -> frozenset[str]:
    """The folded names stock bought under ``name`` can carry in her
    inventory: the name itself and, for a stack, its authored plural.
    Without an authored plural the server keeps the singular; when the
    content is unavailable a regular "s"/"es" plural is also accepted."""
    folded = name.strip().casefold()
    if not folded:
        return frozenset()
    plurals = authored_plurals()
    if plurals:
        return frozenset({folded, *plurals.get(folded, ())})
    return frozenset({folded, f"{folded}s", f"{folded}es"})


class BuyDialogueStockTask(BotTask):
    """Inspect an identified dialogue merchant and buy matching stock.

    With ``try_alternatives``, stock she cannot afford (beyond
    ``cash_reserve``) is passed over for the next matching choice; when
    none is affordable it fails naming the cheapest quote. A quote it
    cannot pay is still recorded under ``observation_key`` (the cheapest
    one), so later decisions know the real price.
    """

    LINK = re.compile(r"\[a=([^:\]]*):([^\]]*)\]", re.I)

    def __init__(self, merchant: str, item_pattern: str, *, quantity: int = 1,
                 preferred: tuple[str, ...] = (), cash_reserve: int = 1_000,
                 observation_key: str = "", max_purchases: int = 1,
                 distinct_patterns: tuple[str, ...] = (),
                 try_alternatives: bool = False):
        super().__init__(f"buy-dialogue-stock:{item_pattern}")
        self.merchant = merchant
        self.item_pattern = re.compile(item_pattern, re.I)
        self.quantity = max(1, int(quantity))
        self.preferred = tuple(value.casefold() for value in preferred)
        self.cash_reserve = max(0, int(cash_reserve))
        self.observation_key = observation_key
        self.max_purchases = max(1, int(max_purchases))
        self.distinct_patterns = tuple(
            re.compile(value, re.I) for value in distinct_patterns)
        self.try_alternatives = try_alternatives
        # The cheapest quote she could not pay: (item, unit cost).
        self.cheapest_unaffordable: tuple[str, int] | None = None
        self._declined: set[str] = set()
        self._stock: list[str] = []
        self.checked = False
        self.purchased = False
        self.purchase_count = 0
        self._bought_names: set[str] = set()
        self._bought_groups: set[int] = set()
        self._stage = ""
        self._sent_at = 0.0
        self._item_name = ""
        self._cost = 0
        # Her inventory just before paying: quantity by tag.
        self._inventory_before: dict[int, int] = {}

    @classmethod
    def _destinations(cls, client: AtrinikClient) -> list[str]:
        interface = client.state.interface
        if interface is None:
            return []
        result = []
        for markup in interface.links:
            match = cls.LINK.search(markup)
            if match is not None:
                result.append(match.group(2))
        return result

    def _dialogue_diagnostic(self, client: AtrinikClient) -> str:
        """Describe what the merchant actually answered, for live diagnosis."""
        interface = client.state.interface
        if interface is None:
            return f" (no dialogue opened by {self.merchant!r})"
        labels = [re.sub(r"\[/?[a-z]+(=[^\]]*)?\]", "", link).strip()
                  for link in interface.links]
        shown = "; ".join(label for label in labels[:6] if label)[:200]
        return (f" ({self.merchant!r} dialogue {interface.title!r} offered no stock"
                f" links; {len(labels)} link(s): {shown or 'none'})")

    @staticmethod
    def _interface_payload(client: AtrinikClient) -> str:
        interface = client.state.interface
        if interface is None:
            return ""
        parts = [interface.text]
        for item in interface.objects:
            parts.extend((item.name, str(item.extra.get("message", ""))))
        return "\n".join(parts)

    @staticmethod
    def _coin_value(text: str) -> int | None:
        total = sum(
            int(amount) * COIN_VALUES[denomination.casefold()]
            for amount, denomination in re.findall(
                r"(\d+)\s+(copper|silver|gold|jade|mithril|amber)",
                text, re.I)
        )
        return total or None

    def _select_stock(self, client: AtrinikClient,
                      destinations: list[str]) -> str:
        choices = [
            destination[4:] for destination in destinations
            if destination.casefold().startswith("buy ") and
            not re.match(r"buy\s+\d+\s", destination, re.I) and
            self.item_pattern.search(destination[4:]) and
            destination[4:].casefold() not in self._bought_names and
            destination[4:].casefold() not in self._declined and
            not any(index in self._bought_groups and pattern.search(
                        destination[4:])
                    for index, pattern in enumerate(self.distinct_patterns))
        ]
        wizardry = next((
            item for item in client.state.inventory
            if item.item_type == c.TYPE_SKILL and
            item.name.casefold() == "wizardry spells"), None)
        wizardry_level = int(
            wizardry.extra.get("level", 0) if wizardry is not None else 0)

        def priority(name: str) -> tuple[int, str]:
            folded = name.casefold()
            preferred = next((
                index for index, pattern in enumerate(self.preferred)
                if pattern in folded), len(self.preferred))
            if self.preferred:
                return preferred, folded
            if wizardry_level >= 12:
                order = ("spellbook", "rod", "wand")
            else:
                order = ("rod", "wand", "spellbook")
            return (next((index for index, word in enumerate(order)
                          if word in folded), len(order)), folded)

        return min(choices, key=priority, default="")

    async def tick(self, client: AtrinikClient) -> None:
        if self.status == TaskStatus.READY:
            await self.start(client)
        now = time.monotonic()
        if not self._stage:
            client.state.interface = None
            await client.talk("hello", self.merchant)
            self._stage = "stock"
            self._sent_at = now
            return
        if self._stage == "stock":
            destinations = self._destinations(client)
            if not destinations:
                if now - self._sent_at <= 5.0:
                    return
                self.fail("merchant stock dialogue did not arrive" +
                          self._dialogue_diagnostic(client))
                return
            self.checked = True
            self._stock = list(destinations)
            self._item_name = self._select_stock(client, destinations)
            if not self._item_name:
                self.complete()
                return
            client.state.interface = None
            await client.talk(f"buy {self._item_name}", self.merchant)
            self._stage = "quote"
            self._sent_at = now
            return
        if self._stage == "quote":
            destinations = self._destinations(client)
            quantity = next((
                destination for destination in destinations
                if destination.casefold() ==
                f"buy {self.quantity} {self._item_name}".casefold()), "")
            payload = self._interface_payload(client)
            cost = self._coin_value(payload)
            if not quantity or cost is None:
                if now - self._sent_at <= 5.0:
                    return
                if (self.cheapest_unaffordable is not None and
                        self.observation_key):
                    # An alternative's quote never came: what she could
                    # not pay is still the price to remember.
                    recorder = getattr(client, "record_vendor_quote", None)
                    if recorder is not None:
                        recorder(self.observation_key,
                                 *self.cheapest_unaffordable)
                self.fail("merchant utility quote was incomplete")
                return
            wallet = BuyShopUpgradeTask.wallet_value(client)
            total_cost = cost * self.quantity
            quote_recorder = getattr(client, "record_vendor_quote", None)
            if total_cost > max(0, wallet - self.cash_reserve):
                if (self.cheapest_unaffordable is None or
                        cost < self.cheapest_unaffordable[1]):
                    self.cheapest_unaffordable = (self._item_name, int(cost))
                if self.try_alternatives:
                    self._declined.add(self._item_name.casefold())
                    alternative = self._select_stock(client, self._stock)
                    if alternative:
                        self._item_name = alternative
                        client.state.interface = None
                        await client.talk(f"buy {alternative}", self.merchant)
                        self._sent_at = now
                        return
                item, unit = self.cheapest_unaffordable
                if quote_recorder is not None and self.observation_key:
                    quote_recorder(self.observation_key, item, unit)
                self.fail(
                    f"merchant stock costs "
                    f"{format_money(unit * self.quantity)}, wallet "
                    f"{format_money(wallet)}, reserve "
                    f"{format_money(self.cash_reserve)}")
                return
            self._cost = total_cost
            if quote_recorder is not None and self.observation_key:
                quote_recorder(
                    self.observation_key, self._item_name, int(cost))
            self._inventory_before = {
                item.tag: max(1, int(item.quantity or 1))
                for item in client.state.inventory}
            client.state.interface = None
            await BuyShopUpgradeTask.send_purchase(
                client, total_cost, lambda: client.talk(quantity, self.merchant))
            self._stage = "buy"
            self._sent_at = now
            return
        if self._stage == "buy":
            # What she bought is a new item or a grown stack, named like
            # the pattern or like the stock: a stack of more than one
            # carries its plural (stock_names), which an exact singular
            # pattern does not match.
            names = stock_names(self._item_name)
            arrived = next((
                item for item in client.state.inventory
                if (self.item_pattern.search(item.name) or
                    item.name.casefold() in names) and
                max(1, int(item.quantity or 1)) >
                self._inventory_before.get(item.tag, 0)), None)
            if arrived is not None:
                self.purchased = True
                self.purchase_count += 1
                self._bought_names.add(self._item_name.casefold())
                self._bought_groups.update(
                    index for index, pattern in enumerate(
                        self.distinct_patterns)
                    if pattern.search(self._item_name))
                recorder = getattr(client, "record_action", None)
                if recorder is not None:
                    recorder(
                        "dialogue-stock-buy",
                        f"{arrived.name} cost={format_money(self._cost)}")
                if self.purchase_count < self.max_purchases:
                    # Dynamic merchants may expose several independently
                    # rolled utility items. Re-open the stock after each
                    # successful purchase so one daily visit can inspect all
                    # distinct useful rolls without buying duplicate names.
                    self._stage = ""
                    self._sent_at = 0.0
                    self._item_name = ""
                    self._cost = 0
                else:
                    self.complete()
                return
            payload = self._interface_payload(client).casefold()
            if "don't have enough money" in payload or \
                    "do not have enough money" in payload:
                self.fail("merchant rejected stock purchase")
            elif now - self._sent_at > 8.0:
                self.fail("merchant stock did not enter inventory")


# Healing consumables the farm circuit's heal restock counts and buys
# (FarmCircuitTask._needs_heal_restock): potions and balms, and scrolls
# once she can read them. Reading a scroll needs both the literacy and the
# wizardry spells skill (types/scroll.c); no healing spell comes as dust,
# which is thrown, not applied to herself.
# Names carry a material ("paper scroll of ...") and a level ("(lvl 20)").
HEAL_STOCK_FORMS = re.compile(r"\b(?:potion|balm|(scroll))s?\b", re.I)
# A device level in an item name, such as "(lvl 20)".
HEAL_ITEM_LEVEL = re.compile(r"\(lvl (\d+)\)", re.I)
# The cast level heal_estimate assumes when the name gives none.
DEFAULT_HEAL_ITEM_LEVEL = 10


def reads_scrolls(client: AtrinikClient) -> bool:
    """Whether she has both skills reading a scroll needs."""
    skills = {item.name.casefold() for item in client.state.inventory
              if item.item_type == c.TYPE_SKILL}
    return {"literacy", "wizardry spells"} <= skills


def usable_heal_consumable(client: AtrinikClient, name: str,
                           safety: "SafetyPolicy | None" = None) -> bool:
    """Whether a potion, balm or scroll of this name is a heal she can use:
    named like the heals SafetyPolicy applies (healing_patterns), and a
    scroll only while she reads scrolls (reads_scrolls)."""
    folded = name.casefold()
    patterns = (safety or SafetyPolicy()).healing_patterns
    form = HEAL_STOCK_FORMS.search(folded)
    if form is None or not any(pattern in folded for pattern in patterns):
        return False
    return form.group(1) is None or reads_scrolls(client)


def heal_consumables(client: AtrinikClient,
                     safety: "SafetyPolicy | None" = None) -> int:
    """How many healing potions, balms and scrolls she carries that her
    safety policy would use (usable_heal_item). Healing spells, rods and
    wands are not counted: the restock is the backup for when her SP or
    charges run out."""
    patterns = (safety or SafetyPolicy()).healing_patterns
    return sum(
        max(1, int(item.quantity or 1)) for item in client.state.inventory
        if item.item_type in (c.TYPE_POTION, c.TYPE_SCROLL) and
        usable_heal_item(client, item, patterns))


def heal_estimate(name: str) -> float:
    """The health one use of a healing item of this name restores on
    average, as the server rolls it at the item's level (spell_effect.c):
    greater healing rndm(4, 5 + L) twice plus 12, any other heal as minor
    healing, rndm(2, 5 + L) plus 6. Only a ranking: the level is read from
    the name, else DEFAULT_HEAL_ITEM_LEVEL."""
    folded = name.casefold()
    match = HEAL_ITEM_LEVEL.search(folded)
    level = int(match.group(1)) if match else DEFAULT_HEAL_ITEM_LEVEL
    if "greater healing" in folded:
        return level + 21.0
    return level / 2 + 9.5


class BuyHealingStockTask(BotTask):
    """Buy healing consumables from a dialogue merchant: the biggest heal
    (heal_estimate) she can use and pay for, so greater healing before
    minor, then the most heal per copper.

    It opens the merchant's stock and asks the price of every healing
    choice she can use (usable_heal_consumable), then buys up to
    ``quantity`` of the best one, keeping ``cash_reserve``. When the
    merchant had fewer (a rolled balm or potion is often a single one),
    the next best she can still pay for makes up the rest. The cheapest
    price is recorded under ``observation_key``. With no usable healing
    stock it completes without buying (``checked``, not ``purchased``);
    when she can pay for none it fails naming the cheapest price.
    ``bought`` counts every heal that arrived; ``bought_name`` is the
    first (best) one bought.
    """

    QUOTE_WAIT_SECONDS = 5.0
    ARRIVAL_WAIT_SECONDS = 8.0

    def __init__(self, merchant: str, *, quantity: int,
                 cash_reserve: int = 1_000, observation_key: str = "",
                 safety: SafetyPolicy | None = None,
                 per_copper: bool = False, spend_share: float = 1.0,
                 min_quantity: int = 0):
        super().__init__(f"buy-healing-stock:{merchant}")
        self.merchant = merchant
        self.quantity = max(1, int(quantity))
        self.cash_reserve = max(0, int(cash_reserve))
        # ``per_copper``: the most heal per copper first, not the biggest
        # heal (the cure-funding farm saves for the cure). ``spend_share``:
        # at most this share of what she has above the reserve goes on
        # heals in one visit, though always enough for the cheapest one.
        self.per_copper = bool(per_copper)
        self.spend_share = min(1.0, max(0.0, float(spend_share)))
        # spend_share leaves at least enough for this many of the cheapest.
        self.min_quantity = max(0, int(min_quantity))
        self._budget: int | None = None
        self._spent = 0
        self.observation_key = observation_key
        self.safety = safety
        # Price per item, by stock name.
        self.quotes: dict[str, int] = {}
        self.checked = False
        self.purchased = False
        self.bought = 0
        self.bought_name = ""
        # The choice being bought now, how many were asked for, and the
        # names already bought (never asked again).
        self._buying = ""
        self._count = 0
        self._bought_names: set[str] = set()
        self._pending: list[str] = []
        self._asking = ""
        self._stage = ""
        self._sent_at = 0.0
        self._quantity_before = 0
        self._heals_before = 0
        self._reserved = 0

    def _same_name(self, client: AtrinikClient) -> int:
        names = stock_names(self._buying)
        return sum(max(1, int(item.quantity or 1))
                   for item in client.state.inventory
                   if item.name.casefold() in names)

    async def _ask(self, client: AtrinikClient, now: float) -> None:
        self._asking = self._pending.pop(0)
        client.state.interface = None
        await client.talk(f"buy {self._asking}", self.merchant)
        self._stage = "quote"
        self._sent_at = now

    async def _buy(self, client: AtrinikClient, now: float) -> None:
        if not self.quotes:
            self.fail("merchant gave no healing price")
            return
        cheapest = min(self.quotes.items(),
                       key=lambda entry: (entry[1], entry[0].casefold()))
        recorder = getattr(client, "record_vendor_quote", None)
        if (recorder is not None and self.observation_key and
                not self._bought_names):
            recorder(self.observation_key, *cheapest)
        wallet = BuyShopUpgradeTask.wallet_value(client)
        spare = max(0, wallet - self.cash_reserve)
        if self._budget is None:
            # At least min_quantity of the cheapest: the cap never keeps
            # her below the low mark, and never pays more than that needs.
            self._budget = max(int(spare * self.spend_share),
                               cheapest[1] * max(1, self.min_quantity))
        spare = min(spare, self._budget - self._spent)
        affordable = [entry for entry in self.quotes.items()
                      if entry[1] <= spare and
                      entry[0].casefold() not in self._bought_names]
        if not affordable:
            if self._bought_names:
                # Some bought, the rest is out of reach: done.
                self.complete()
                return
            self.fail(f"healing stock costs at least "
                      f"{format_money(cheapest[1])}, wallet "
                      f"{format_money(wallet)}, reserve "
                      f"{format_money(self.cash_reserve)}")
            return
        # The biggest heal first: one greater heal in a fight is worth
        # several minor ones (live, 2026-11-25, five minor-healing
        # scrolls at heal per copper could not keep up with a treant).
        name, cost = max(affordable, key=lambda entry: (
            0.0 if self.per_copper else heal_estimate(entry[0]),
            heal_estimate(entry[0]) / entry[1],
            -entry[1], entry[0].casefold()))
        count = min(self.quantity - self.bought, spare // cost)
        self._buying, self._count = name, count
        self._quantity_before = self._same_name(client)
        self._heals_before = heal_consumables(client, self.safety)
        client.state.interface = None
        # The merchant's dialogue takes any count (Merchant.Seller.dialog)
        # and sells at most what it has in stock: what arrives is counted
        # on arrival.
        balance = int(getattr(client.state, "bank_balance", 0) or 0)
        await BuyShopUpgradeTask.send_purchase(
            client, cost * count,
            lambda: client.talk(f"buy {count} {name}", self.merchant))
        self._reserved = max(0, balance - int(
            getattr(client.state, "bank_balance", 0) or 0))
        self._stage = "buy"
        self._sent_at = now

    async def tick(self, client: AtrinikClient) -> None:
        if self.status == TaskStatus.READY:
            await self.start(client)
        now = time.monotonic()
        if not self._stage:
            client.state.interface = None
            await client.talk("hello", self.merchant)
            self._stage = "stock"
            self._sent_at = now
            return
        if self._stage == "stock":
            destinations = BuyDialogueStockTask._destinations(client)
            if not destinations:
                if now - self._sent_at <= self.QUOTE_WAIT_SECONDS:
                    return
                self.fail("merchant stock dialogue did not arrive")
                return
            self.checked = True
            self._pending = sorted(dict.fromkeys(
                destination[4:] for destination in destinations
                if destination.casefold().startswith("buy ") and
                not re.match(r"buy\s+\d+\s", destination, re.I) and
                usable_heal_consumable(client, destination[4:], self.safety)),
                key=str.casefold)
            if not self._pending:
                self.complete()
                return
            await self._ask(client, now)
            return
        if self._stage == "quote":
            offered = any(
                re.fullmatch(rf"buy\s+\d+\s+{re.escape(self._asking)}",
                             destination, re.I)
                for destination in BuyDialogueStockTask._destinations(client))
            cost = BuyDialogueStockTask._coin_value(
                BuyDialogueStockTask._interface_payload(client))
            if not offered or cost is None:
                if now - self._sent_at <= self.QUOTE_WAIT_SECONDS:
                    return
                # No price for this one (sold out meanwhile): the others.
            else:
                self.quotes[self._asking] = int(cost)
            if self._pending:
                await self._ask(client, now)
            else:
                await self._buy(client, now)
            return
        if self._stage == "buy":
            # Its inventory name may differ from the stock name ("paper
            # scroll of ..."), so more usable heals count as arrival too.
            arrived = max(self._same_name(client) - self._quantity_before,
                          heal_consumables(client, self.safety) -
                          self._heals_before)
            if arrived > 0:
                self.purchased = True
                arrived = min(arrived, self._count)
                if arrived < self._count:
                    # The merchant had fewer: give back what the bank
                    # funds reserved for the rest (account_purchase).
                    refund = min(self._reserved, (self._count - arrived) *
                                 self.quotes[self._buying])
                    if refund and getattr(client.state, "bank_balance_known",
                                          False):
                        BuyShopUpgradeTask._set_bank_balance(
                            client, int(client.state.bank_balance) + refund)
                self.bought += arrived
                self._spent += arrived * self.quotes[self._buying]
                self.bought_name = self.bought_name or self._buying
                self._bought_names.add(self._buying.casefold())
                recorder = getattr(client, "record_action", None)
                if recorder is not None:
                    recorder("heal-restock-buy",
                             f"{arrived} {self._buying} at "
                             f"{format_money(self.quotes[self._buying])}"
                             " each")
                if self.bought < self.quantity:
                    # Short: the next best choice makes up the rest.
                    await self._buy(client, now)
                else:
                    self.complete()
                return
            payload = BuyDialogueStockTask._interface_payload(client).casefold()
            if "carry that much" in payload:
                self.fail("merchant: she cannot carry that much")
            elif ("don't have enough money" in payload or
                  "do not have enough money" in payload):
                self.fail("merchant rejected the healing purchase")
            elif now - self._sent_at > self.ARRIVAL_WAIT_SECONDS:
                self.fail("healing stock did not enter inventory")


@dataclass(slots=True)
class JunkPolicy:
    patterns: tuple[str, ...] = ()
    tags: frozenset[int] = frozenset()
    # Regexes. A ring, not ring mail (armour sells like any spare gear).
    keep_patterns: tuple[str, ...] = (
        "quest", "key", "unique", "talisman", "mana crystal", r"\bring\b(?! mail)",
        "amulet"
    )
    # Also sell identified books and worthless-plus items
    # (InventoryPolicy.sellable_junk). Off for an operator's targeted sale,
    # which sells only what its patterns or tags name.
    sell_identified_junk: bool = False
    # Sold although preserve() would keep them: cursed or damned potions,
    # spare empty recall wands, duplicate plain containers, spare magical or
    # quality gear no build uses (FarmCircuitTask._sale_policy). Still
    # never a ring, an amulet or anything unidentified.
    sell_tags: frozenset[int] = frozenset()
    # Never sold, whatever else matches: the best item of some build
    # (storage.best_sets).
    keep_tags: frozenset[int] = frozenset()
    # Her live server has the new "+N" rule: a +N light (not a cursed
    # one) is no junk then (InventoryPolicy.worthless_plus).
    plus_n_effect: bool = False

    def junk(self, item: Item) -> bool:
        name = item.name.casefold()
        if item.flags & c.ITEM_APPLIED:
            return False
        # A locked item only when named for sale: SellJunkTask unlocks it.
        if item.flags & c.ITEM_LOCKED and item.tag not in self.sell_tags:
            return False
        if not InventoryPolicy().identified(item):
            return False
        # What an examination concluded (choices.py, GearExaminer), written
        # only where it differs from her rules: an owner's "sell" (an
        # override) sells an item they would keep; a "keep" only spares
        # identified junk (the sell_identified_junk branch below), never a
        # sale named by sell_tags, tags, patterns or the operator.
        verdict = item.extra.get("choice_verdict")
        if not (isinstance(verdict, dict) and verdict.get("name") == item.name):
            verdict = {}
        if verdict.get("verdict") == "sell" and verdict.get("overridden"):
            return True
        if item.tag in self.keep_tags or item.item_type in (c.TYPE_RING, c.TYPE_AMULET):
            return False
        # A key ring is no key and no jewellery ring: neither keep pattern
        # is about it (storage.key_ring).
        from .storage import key_ring
        if not key_ring(item) and any(re.search(pattern, name)
                                      for pattern in self.keep_patterns):
            return False
        if item.tag in self.sell_tags:
            return True
        policy = InventoryPolicy(plus_n_effect=self.plus_n_effect)
        if (self.sell_identified_junk and policy.sellable_junk(item) and
                verdict.get("verdict") != "keep"):
            return True
        if policy.preserve(item):
            return False
        return (item.tag in self.tags or
                bool(self.patterns) and any(re.search(pattern, name)
                                            for pattern in self.patterns))


class SellJunkTask(BotTask):
    """Sell configured junk by dropping it on an Atrinik shop floor.

    ``funding_tags`` (FarmCircuitTask._valuable_sale_tags) are sold after the
    rest, and only while ``funded`` says the need is not yet met: once it
    is, the remaining ones stay carried.
    """

    def __init__(self, merchant: str, policy: JunkPolicy, *,
                 funding_tags: frozenset[int] = frozenset(),
                 funded: Callable[[AtrinikClient], bool] | None = None):
        super().__init__(f"sell-junk:{merchant}")
        self.merchant = merchant
        self.policy = policy
        self.funding_tags = funding_tags
        self.funded = funded
        self._queue: list[int] = []
        self._last_action = 0.0
        self._pending: int | None = None
        self._feedback_start = 0
        # The item whose lock she toggled off, and when.
        self._unlocking: tuple[int, float] | None = None
        # When the last sale was confirmed (monotonic).
        self._confirmed_at = float("-inf")

    # A lock toggle not shown within this long leaves that item unsold.
    UNLOCK_SECONDS = 3.0
    # After a confirmed sale, the payment's coins may follow the removal
    # by a packet: ``funded`` is asked only this long after it.
    COIN_SETTLE_SECONDS = 0.5

    async def start(self, client: AtrinikClient) -> None:
        await super().start(client)
        self._queue = sorted(
            (item.tag for item in client.state.inventory if self.policy.junk(item)),
            key=lambda tag: tag in self.funding_tags)

    async def tick(self, client: AtrinikClient) -> None:
        if self.status == TaskStatus.READY:
            await self.start(client)
        if self._pending is not None:
            if await _confirm_shop_sale(self, client):
                self._pending = None
                self._confirmed_at = time.monotonic()
            return
        while self._queue and self._queue[0] not in client.state.items:
            self._queue.pop(0)
        if (self._queue and self._queue[0] in self.funding_tags and
                self.funded is not None):
            if time.monotonic() - self._confirmed_at < self.COIN_SETTLE_SECONDS:
                return
            funded = self.funded(client)
        else:
            funded = False
        if funded:
            # Funded: the valuables left (all at the end) stay.
            self._queue = [tag for tag in self._queue
                           if tag not in self.funding_tags]
        if not self._queue:
            self.complete()
            return
        if time.monotonic() - self._last_action < 0.6:
            return
        item = client.state.items[self._queue[0]]
        if item.flags & c.ITEM_LOCKED:
            # Only an item the policy names for sale is queued locked
            # (JunkPolicy.sell_tags): unlock it first.
            if self._unlocking is None or self._unlocking[0] != item.tag:
                self._unlocking = (item.tag, time.monotonic())
                await client.lock_item(item.tag)
                self._last_action = time.monotonic()
            elif time.monotonic() - self._unlocking[1] > self.UNLOCK_SECONDS:
                self._queue.pop(0)
            return
        self._queue.pop(0)
        if item.location != client.state.player_tag:
            self.fail(f"{item.name} is no longer in inventory")
            return
        self._pending = item.tag
        self._feedback_start = client.state.message_count
        await client.move_item(0, item.tag, item.quantity)
        self._last_action = time.monotonic()


class SellItemsTask(BotTask):
    """Sell selected inventory items by dropping them on a shop floor."""

    def __init__(self, merchant: str, tags: tuple[int, ...]):
        super().__init__(f"sell-items:{merchant}")
        self.merchant = merchant
        self.tags = list(dict.fromkeys(tags))
        self._last_action = 0.0
        self._pending: int | None = None
        self._feedback_start = 0

    async def tick(self, client: AtrinikClient) -> None:
        if self.status == TaskStatus.READY:
            await self.start(client)
        if self._pending is not None:
            if await _confirm_shop_sale(self, client):
                self._pending = None
            return
        if time.monotonic() - self._last_action < 0.6:
            return
        while self.tags and self.tags[0] not in client.state.items:
            self.tags.pop(0)
        if not self.tags:
            self.complete()
            return
        item = client.state.items[self.tags.pop(0)]
        if item.location != client.state.player_tag:
            self.fail(f"{item.name} is no longer in inventory")
            return
        if item.flags & (c.ITEM_APPLIED | c.ITEM_LOCKED):
            self.fail(f"refusing to sell applied or locked item {item.name}")
            return
        if not InventoryPolicy().identified(item):
            self.fail(f"refusing to sell unidentified item {item.name}")
            return
        self._pending = item.tag
        self._feedback_start = client.state.message_count
        await client.move_item(0, item.tag, item.quantity)
        self._last_action = time.monotonic()


async def _confirm_shop_sale(task: SellJunkTask | SellItemsTask,
                             client: AtrinikClient) -> bool:
    """Confirm shop-floor payment; recover an item dropped elsewhere."""
    feedback = "\n".join(
        entry[3].casefold() for entry in
        client.state.messages_since(task._feedback_start) if len(entry) > 3)
    if "you receive" in feedback or "we're not interested" in feedback:
        return True
    item = client.state.items.get(task._pending)
    if item is None:
        # Removal is authoritative if chat was coalesced or scrolled away.
        return True
    if item.location == client.state.player_tag:
        return False
    if time.monotonic() - task._last_action < 1.5:
        return False
    await client.move_item(client.state.player_tag, item.tag, item.quantity)
    task.fail("item was dropped but not sold; stand on an actual shop floor")
    return False


class BankTask(BotTask):
    def __init__(self, banker: str, deposit: str = "all"):
        super().__init__(f"bank:{banker}")
        self.banker, self.deposit = banker, deposit
        self._sent = False

    async def tick(self, client: AtrinikClient) -> None:
        if self.status == TaskStatus.READY:
            await self.start(client)
        if not self._sent:
            await client.talk(f"deposit {self.deposit}", self.banker)
            self._sent = True
            return
        # Player chat is no bank feedback, however it is worded.
        feedback = [entry[3].casefold()
                    for entry in client.state.messages[-10:]
                    if entry[1] not in c.PLAYER_CHAT_TYPES]
        if client.state.interface is not None:
            feedback.append(client.state.interface.text.casefold())
        combined = "\n".join(feedback)
        if "you deposit" in combined or "don't have any money" in combined:
            update_bank_balance(client.state, combined)
            self.complete()
        elif ("didn't quite catch" in combined or
              "don't have that many" in combined):
            self.fail("bank rejected deposit request")


class BankBalanceTask(BotTask):
    """Ask a nearby banker for the authoritative persistent balance."""

    # Seconds a refresh waits for the banker's answer before failing.
    REFRESH_TIMEOUT_SECONDS = 10.0

    def __init__(self, banker: str, *, refresh: bool = False):
        super().__init__(f"bank-balance:{banker}")
        self.banker = banker
        # Ask even with a balance known, and accept only an answer observed
        # after the request (the client stamps every balance it reads), so
        # an old open dialogue can never confirm the stale cached value.
        self.refresh = refresh
        self._sent = False
        # Wall-clock send time, compared with the client's observation stamp;
        # the timeout runs on the monotonic clock, immune to clock changes.
        self._sent_at = 0.0
        self._sent_monotonic = 0.0

    async def tick(self, client: AtrinikClient) -> None:
        if self.status == TaskStatus.READY:
            await self.start(client)
        if not self.refresh and client.state.bank_balance_known:
            self.complete()
            return
        if not self._sent:
            self._sent_at = time.time()
            self._sent_monotonic = time.monotonic()
            await client.talk("balance", self.banker)
            self._sent = True
            return
        if self.refresh:
            observed = float(getattr(client.state, "bank_balance_observed_at", 0.0) or 0.0)
            if observed >= self._sent_at:
                self.complete()
            elif time.monotonic() - self._sent_monotonic > self.REFRESH_TIMEOUT_SECONDS:
                self.fail("banker did not report a fresh balance")
            return
        feedback = "\n".join(
            entry[3] for entry in client.state.messages[-10:]
            if len(entry) > 3 and entry[1] not in c.PLAYER_CHAT_TYPES)
        if client.state.interface is not None:
            feedback += "\n" + client.state.interface.text
        if update_bank_balance(client.state, feedback):
            self.complete()


class TempleServiceTask(BotTask):
    """Purchase one priest service and verify its status effect disappeared."""

    def __init__(self, priest: str, service: str, condition: str, cost: int, *,
                 present: Callable[[AtrinikClient], bool] | None = None):
        super().__init__(f"temple:{service}:{priest}")
        self.priest = priest
        self.service = service
        self.condition = condition.casefold()
        self.cost = max(0, int(cost))
        # Whether what the service removes is still there; by default a
        # status force named ``condition`` (depletion). Remove curse and
        # remove damnation pass a check of the items they are bought for.
        self.present = present
        self._sent_at = 0.0
        self._feedback_start = 0

    def _condition_present(self, client: AtrinikClient) -> bool:
        if self.present is not None:
            return bool(self.present(client))
        return any(item.item_type == c.TYPE_FORCE and
                   item.name.casefold() == self.condition
                   for item in client.state.inventory)

    async def tick(self, client: AtrinikClient) -> None:
        if self.status == TaskStatus.READY:
            await self.start(client)
            self._feedback_start = client.state.message_count
        if not self._condition_present(client):
            setter = getattr(client, "set_depletion_points", None)
            if setter is not None and self.condition == "depletion":
                setter(0)
            self.complete()
            return
        feedback = "\n".join(
            entry[3].casefold() for entry in
            client.state.messages_since(self._feedback_start) if len(entry) > 3)
        if client.state.interface is not None:
            feedback += "\n" + client.state.interface.text.casefold()
        if "do not have enough money" in feedback:
            self.fail("cannot afford temple service costing "
                      f"{format_money(self.cost)}")
            return
        if not self._sent_at:
            wallet = BuyShopUpgradeTask.wallet_value(client)
            if wallet < self.cost:
                self.fail(f"temple service costs {format_money(self.cost)}, "
                          f"wallet {format_money(wallet)}")
                return
            # A dialogue left over from an earlier visit must not pass for
            # this purchase's answer.
            client.state.interface = None
            await BuyShopUpgradeTask.send_purchase(
                client, self.cost,
                lambda: client.talk(f"buy {self.service}", self.priest))
            self._sent_at = time.monotonic()
            recorder = getattr(client, "record_action", None)
            if recorder is not None:
                recorder("temple-service",
                         f"{self.service} from {self.priest} "
                         f"cost={format_money(self.cost)}")
            return
        if time.monotonic() - self._sent_at > 8.0:
            # Only the priest's "You pay ..." confirms the fee was taken; an
            # unanswered request (no reply, or a dropped connection) is not.
            if "you pay" in feedback:
                self.fail(f"temple service took payment but did not remove "
                          f"{self.condition}")
            else:
                self.fail(f"temple service did not answer the purchase of "
                          f"{self.condition}")


class TempleFoodTask(BotTask):
    """Ask a priest for the free temple food service and verify she ate.

    Temple.py fills the asker's food to 500 when it is below that, so this
    is the survival fallback while merchant food is unavailable.
    """

    FED = 400
    TIMEOUT_SECONDS = 8.0

    def __init__(self, priest: str):
        super().__init__(f"temple:food:{priest}")
        self.priest = priest
        self._sent_at = 0.0
        self._feedback_start = 0

    async def tick(self, client: AtrinikClient) -> None:
        if self.status == TaskStatus.READY:
            await self.start(client)
            self._feedback_start = client.state.message_count
        if (food_obsolete(client) or
                int(client.state.stats.get("food", 0) or 0) >= self.FED):
            # Fed, or food never drains (hunger.food_obsolete).
            self.complete()
            return
        if not self._sent_at:
            # Only an answer to this request counts: a dialogue left open
            # from an earlier visit must not pass for it.
            client.state.interface = None
            self._feedback_start = client.state.message_count
            await client.talk("food", self.priest)
            self._sent_at = time.monotonic()
            recorder = getattr(client, "record_action", None)
            if recorder is not None:
                recorder("temple-food", self.priest)
            return
        feedback = "\n".join(
            entry[3].casefold() for entry in
            client.state.messages_since(self._feedback_start) if len(entry) > 3)
        if client.state.interface is not None:
            feedback += "\n" + client.state.interface.text.casefold()
        if "stomach is filled" in feedback or "very hungry to me" in feedback:
            self.complete()
            return
        if time.monotonic() - self._sent_at > self.TIMEOUT_SECONDS:
            self.fail(f"{self.priest} did not answer the temple food request")


def identify_kind(item_type: int, name: str) -> tuple[int, str]:
    """What an unknown item is known by across relogs and stacks (its tag
    is not): its type and its casefolded name, singular ("scrolls" and
    "scroll" are one kind; unknown items show their base name)."""
    name = str(name).casefold().strip()
    if name.endswith("s") and not name.endswith("ss"):
        name = name[:-1]
    return int(item_type or 0), name


class MassIdentifyTask(BotTask):
    """Buy a smith's flat-price inventory identification service.

    The smith identifies only items of at most his level (server
    do_cast_identify: "The ... is too powerful for this identify!"). Once
    he has served her, what he left unknown is no failure: the task
    completes, and ``too_powerful`` lists those items' (type, name) so the
    next trip goes to a smith above ``smith_level``
    (navigation.note_too_powerful)."""

    # The server's line for an item above the smith's level (spell_effect.c
    # do_cast_identify, the item's base name), casefolded.
    TOO_POWERFUL = re.compile(r"^the (.{1,128}?) is too powerful for this identify!?$",
                              re.M)

    def __init__(self, smith: str, cost: int, *, cash_reserve: int = 1_000,
                 reason: str = "", smith_level: int = 0):
        super().__init__(f"mass-identify:{smith}")
        self.smith = smith
        self.smith_level = max(0, int(smith_level))
        # Why she came (FarmCircuitTask._identify_due_reason), for the record.
        self.reason = str(reason or "")
        self.cost = max(0, int(cost))
        self.cash_reserve = max(0, int(cash_reserve))
        self._unknown_tags: set[int] = set()
        # Each unknown item's (type, casefolded name), as its tag may not
        # outlive a relog.
        self._signatures: dict[int, tuple[int, str]] = {}
        # What the smith served but left unknown, once complete.
        self.too_powerful: list[tuple[int, str]] = []
        self._sent_at = 0.0
        self._acknowledged_at = 0.0
        self._feedback_start = 0

    async def tick(self, client: AtrinikClient) -> None:
        policy = InventoryPolicy()
        if self.status == TaskStatus.READY:
            await self.start(client)
            self._feedback_start = client.state.message_count
            self._unknown_tags = {
                item.tag for item in client.state.inventory
                if not item.flags & c.ITEM_UNPAID and
                not policy.identified(item)
            }
            self._signatures = {
                tag: identify_kind(client.state.items[tag].item_type,
                                   client.state.items[tag].name)
                for tag in self._unknown_tags}
        remaining = [
            tag for tag in self._unknown_tags
            if tag in client.state.items and
            not policy.identified(client.state.items[tag])
        ]
        if self._unknown_tags and not remaining:
            self.complete()
            return
        feedback = "\n".join(
            entry[3].casefold() for entry in
            client.state.messages_since(self._feedback_start) if len(entry) > 3)
        if client.state.interface is not None:
            feedback += "\n" + client.state.interface.text.casefold()
        if "don't have enough money" in feedback or \
                "do not have enough money" in feedback:
            self.fail("cannot afford mass identification costing "
                      f"{format_money(self.cost)}")
            return
        if self._sent_at and not self._acknowledged_at and \
                "thank you for your business" in feedback:
            # A large inventory is described back to the client one item at a
            # time after the service succeeds.  Keep waiting for those item
            # updates instead of treating that resynchronization as failure.
            self._acknowledged_at = time.monotonic()
        if not self._unknown_tags:
            self.complete()
            return
        if not self._sent_at:
            wallet = BuyShopUpgradeTask.wallet_value(client)
            required = self.cost + self.cash_reserve
            if wallet < required:
                self.fail(
                    f"mass identification needs {format_money(required)} "
                    f"including reserve, wallet {format_money(wallet)}")
                return
            client.state.interface = None
            await BuyShopUpgradeTask.send_purchase(
                client, self.cost,
                lambda: client.talk("buy identify_all", self.smith))
            self._sent_at = time.monotonic()
            recorder = getattr(client, "record_action", None)
            if recorder is not None:
                recorder(
                    "mass-identify",
                    f"smith={self.smith} cost={format_money(self.cost)} "
                    f"items={len(self._unknown_tags)}"
                    + (f" reason={self.reason}" if self.reason else ""))
            return
        # Only the server's own lines name what was too powerful: a line
        # per item, by its base name (singular, as identify_kind keeps it).
        named = {identify_kind(0, name)[1]
                 for name in self.TOO_POWERFUL.findall("\n".join(
                     entry[3].casefold() for entry in
                     client.state.messages_since(self._feedback_start)
                     if len(entry) > 3))}
        if (self._acknowledged_at and remaining and
                all(self._signatures.get(tag, (0, ""))[1] in named
                    for tag in remaining)):
            # Served, and every item still unknown is one he named too
            # powerful. Anything else (a marked sack he identified instead,
            # an update still on its way) is no proof of a level.
            self._complete_partial(client, remaining)
            return
        timeout = 60.0 if self._acknowledged_at else 10.0
        started = self._acknowledged_at or self._sent_at
        if time.monotonic() - started > timeout:
            self.fail(
                f"mass identification left {len(remaining)} items unknown")

    def _complete_partial(self, client: AtrinikClient, remaining: list[int]) -> None:
        self.too_powerful = sorted({self._signatures[tag] for tag in remaining
                                    if tag in self._signatures})
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("identify-too-powerful",
                     f"smith={self.smith} level={self.smith_level} "
                     f"left {len(remaining)} item(s) unknown: " +
                     ", ".join(name for _, name in self.too_powerful[:8]))
        self.complete()


class DepositItemsTask(BotTask):
    """Deposit matching items in an already visible/open house container."""

    # A move the server has not carried out within this long was refused.
    # Each item is offered once: a full container answers "That won't fit
    # in the <container>!" (server types/player.c) and keeps refusing it.
    MOVE_CONFIRM_SECONDS = 5.0
    STORAGE_FULL = "storage container is full"
    STORAGE_REFUSED = "storage container refused"
    WONT_FIT = re.compile(r"\bthat won't fit in the (.+?)!", re.I)
    # The server's god-given refusals (socket/item.c esrv_move_object): an
    # item itself, or a container holding one.
    GODGIVEN = ("You can't store god-given items outside your inventory!",
                "First remove all god-given items from this container!")

    def __init__(self, container_name: str, patterns: tuple[str, ...] = (),
                 *, unidentified_only: bool = False,
                 valuable_only: bool = False,
                 predicate: Callable[[Item], bool] | None = None,
                 indexer: "storage.ChestIndexer | None" = None,
                 then_retrieve: "RetrieveItemsTask | None" = None):
        super().__init__(f"deposit:{container_name}")
        self.container_name = container_name.casefold()
        # A sack she named (storage.PLACED_SACK) is found by its exact name;
        # the server's "won't fit" names it by its base name ("linen sack",
        # types/player.c sack_can_hold), not hers.
        self.exact = bool(storage.PLACED_SACK.match(container_name.strip()))
        self.refusal_name = "sack" if self.exact else self.container_name
        self.patterns = tuple(re.compile(pattern, re.I) for pattern in patterns)
        self.unidentified_only = unidentified_only
        self.valuable_only = valuable_only
        # Items matching it are deposited too (the apartment's storable set).
        self.predicate = predicate
        # Keeps her apartment index current (storage.ChestIndexer).
        self.indexer = indexer
        # Run in the same visit once everything is deposited.
        self.then_retrieve = then_retrieve
        self._opened = False
        # When each item's move was sent (by tag).
        self._sent: dict[int, float] = {}
        # Items the container refused, once nothing else is left to offer.
        self.refused = 0
        # Whether the server said this container has no room.
        self.full = False
        # The items it refused, and those refused as god-given (the
        # server's own reason, socket/item.c esrv_move_object): only those
        # are never offered again.
        self.refused_tags: set[int] = set()
        self.godgiven_tags: set[int] = set()
        self._godgiven_seen = False
        self._feedback_start = 0

    @property
    def sent_tags(self) -> set[int]:
        """The items it offered to the container."""
        return set(self._sent)

    async def tick(self, client: AtrinikClient) -> None:
        if self.status == TaskStatus.READY:
            await self.start(client)
            self._feedback_start = client.state.message_count
        container = next((item for item in (*client.state.ground,
                                            *client.state.inventory)
                          if (item.name.casefold() == self.container_name if self.exact
                              else self.container_name in item.name.casefold())), None)
        if container is None:
            self.fail("storage container is not visible")
            return
        if not self._opened and not container.flags & c.ITEM_CONTAINER_OPEN:
            await client.apply(container.tag)
            self._opened = True
            return
        if self.indexer is not None:
            self.indexer.observe(client, container)
        for entry in client.state.messages_since(self._feedback_start):
            match = self.WONT_FIT.search(entry[3]) if len(entry) > 3 else None
            if match and self.refusal_name in match.group(1).casefold():
                self.full = True
            if len(entry) > 3 and any(text in entry[3] for text in self.GODGIVEN):
                self._godgiven_seen = True
        self._feedback_start = client.state.message_count
        policy = InventoryPolicy(plus_n_effect=live_plus_n_effect(client))
        items = [
            item for item in client.state.inventory
            if (self.unidentified_only and
                policy.apartment_unidentified(item)) or
               (self.valuable_only and policy.apartment_valuable(item)) or
               (self.predicate is not None and self.predicate(item)) or
               (not self.unidentified_only and not self.valuable_only and
                any(pattern.search(item.name) for pattern in self.patterns))
        ]
        # Unidentified valuables may have been locked by an older policy.
        # Unlock one first, then deposit it on the next authoritative update.
        locked = next((item for item in items
                       if item.flags & c.ITEM_LOCKED and
                       not item.flags & c.ITEM_APPLIED), None)
        if locked is not None:
            await client.lock_item(locked.tag)
            return
        items = [item for item in items
                 if not item.flags & (c.ITEM_APPLIED | c.ITEM_LOCKED)]
        now = time.monotonic()
        fresh = [item for item in items if item.tag not in self._sent]
        if fresh:
            for item in fresh[:5]:
                self._sent[item.tag] = now
                if self.indexer is not None:
                    self.indexer.deposit_sent(item)
                await client.move_item(container.tag, item.tag, item.quantity)
            return
        if any(now - self._sent[item.tag] < self.MOVE_CONFIRM_SECONDS
               for item in items):
            return
        # Everything still carried was offered and refused. Live: a full
        # spruce chest refused the same items four times a second for
        # twenty minutes, until hunger pulled her away. Only the server's
        # "won't fit" with nothing accepted this visit means full: one item
        # too heavy for the room left, or any other refusal (a chest no
        # longer active, say), is an ordinary failure.
        self.refused = len(items)
        self.refused_tags = {item.tag for item in items}
        if self._godgiven_seen and not self.full:
            # Only "won't fit" says the chest is full; with the god-given
            # answer and no other, what is still carried is god-given.
            self.godgiven_tags = set(self.refused_tags)
        follow = self.then_retrieve
        if follow is not None and follow.status not in (
                TaskStatus.COMPLETE, TaskStatus.FAILED):
            # Taking sellable stock back out still frees room for next time.
            await follow.tick(client)
            if follow.status not in (TaskStatus.COMPLETE, TaskStatus.FAILED):
                return
        if follow is not None and follow.status == TaskStatus.FAILED:
            self.fail(follow.error)
        elif self.refused:
            carried = {item.tag for item in client.state.inventory}
            accepted = any(tag not in carried for tag in self._sent)
            reason = (self.STORAGE_FULL if self.full and not accepted
                      else self.STORAGE_REFUSED)
            self.fail(f"{reason}: {self.refused} item(s) not stored")
        else:
            self.complete()


class RetrieveItemsTask(BotTask):
    """Retrieve matching items from an already visible house container."""

    # A move the server has not carried out within this long was ignored.
    MOVE_CONFIRM_SECONDS = 5.0

    def __init__(self, container_name: str, patterns: tuple[str, ...] = (), *,
                 require_match: bool = False,
                 predicate: Callable[[Item], bool] | None = None,
                 select: Callable[[AtrinikClient, list[Item]], set[int]] | None = None,
                 indexer: "storage.ChestIndexer | None" = None,
                 max_weight_ratio: float | None = None,
                 most: dict[int, int] | None = None):
        super().__init__(f"retrieve:{container_name}")
        self.container_name = container_name.casefold()
        # A sack she named is found by its exact name (DepositItemsTask).
        self.exact = bool(storage.PLACED_SACK.match(container_name.strip()))
        self.patterns = tuple(re.compile(pattern, re.I) for pattern in patterns)
        self.require_match = bool(require_match)
        # Items matching either a name pattern or this predicate are taken.
        self.predicate = predicate
        # Or chosen from all the container holds at once (the tags to take):
        # the best of her active build's set, say.
        self.select = select
        # Keeps her apartment index current (storage.ChestIndexer).
        self.indexer = indexer
        # Stop taking more once carrying this share of the weight limit.
        self.max_weight_ratio = max_weight_ratio
        # The most to take of a stack (tag -> number); without an entry the
        # whole stack. ``select`` may fill it. Such a part is asked for once:
        # the stack stays in the container, smaller, under its own tag.
        self.most = most if most is not None else {}
        self._part_of: dict[int, int] = {}
        # Tags moved out of the container (requested; the server confirms).
        self.retrieved: set[int] = set()
        self._matched = False
        self._opened = False
        self._opened_at = 0.0
        self._feedback_start = 0
        self._reopen_attempted = False
        # When each item's move was first sent (by tag).
        self._sent_at: dict[int, float] = {}

    async def tick(self, client: AtrinikClient) -> None:
        if self.status == TaskStatus.READY:
            await self.start(client)
        container = next((item for item in (*client.state.ground,
                                            *client.state.inventory)
                          if (item.name.casefold() == self.container_name if self.exact
                              else self.container_name in item.name.casefold())), None)
        if container is None:
            self.fail("storage container is not visible")
            return
        now = time.monotonic()
        contents_known = container.tag in client.state.inventories
        if not self._opened:
            if contents_known:
                self._opened = True
                self._opened_at = now - 1.0
            else:
                # The ground item's open-face flag is shared map state: after
                # a reconnect it can be set even though this player has no
                # active container. Applying that chest opens it rather than
                # closing it. Therefore always request it once and use the
                # authoritative item packet (or explicit close feedback
                # below), never infer player state from the visual flag.
                self._feedback_start = client.state.message_count
                await client.apply(container.tag)
                self._opened = True
                self._opened_at = now
                return
        # Never equate a not-yet-delivered inventory with an empty chest.
        if not contents_known:
            feedback = "\n".join(
                entry[3].casefold() for entry in
                client.state.messages_since(self._feedback_start)
                if len(entry) > 3)
            if (not self._reopen_attempted and
                    re.search(r"\byou (?:close|leave) ", feedback)):
                # Any close since her own apply counts: the server names the
                # chest by its base name ("You close spruce chest."), and an
                # apply while another container is open closes that one
                # without opening this chest (types/container.c apply_func).
                # This process really did already have the chest selected;
                # the first application closed it. Apply once more to open it
                # and establish a fresh response window.
                self._reopen_attempted = True
                self._feedback_start = client.state.message_count
                await client.apply(container.tag)
                self._opened_at = now
                return
            if now - self._opened_at > 5.0:
                where = ("underfoot" if any(item.tag == container.tag
                                            for item in client.state.ground)
                         else "carried")
                known = sorted(tag for tag, contents in client.state.inventories.items()
                               if tag not in (0, client.state.player_tag))
                self.fail("storage container contents did not load"
                          f" ({container.name!r} tag={container.tag} {where};"
                          f" received container contents for {known[:6] or 'none'})")
            return
        if now - self._opened_at < 0.5:
            return
        if self.indexer is not None:
            self.indexer.observe(client, container)
        contents = [item for tag in client.state.inventories.get(container.tag, [])
                    if (item := client.state.items.get(tag)) is not None]
        selected = self.select(client, contents) if self.select is not None else set()
        items = [
            item for item in contents
            if (any(pattern.search(item.name) for pattern in self.patterns) or
                (self.predicate is not None and self.predicate(item)) or
                item.tag in selected) and
            # A part that has left its stack is taken.
            item.quantity >= self._part_of.get(item.tag, 0)
        ]

        def taking(item: Item) -> int:
            return min(item.quantity, self.most.get(item.tag, item.quantity))
        limit = float(client.state.stats.get("weight_limit", 0) or 0)
        if self.max_weight_ratio is not None and limit > 0:
            # Take only what fits under the cap, counting what she carries and
            # what was already requested but has not arrived yet.
            pending = [item for item in items if item.tag in self.retrieved]
            room = limit * self.max_weight_ratio - sum(
                item.weight * item.quantity for item in client.state.inventory) - sum(
                item.weight * taking(item) for item in pending)
            fresh = []
            for item in items:
                if item.tag in self.retrieved:
                    continue
                weight = item.weight * taking(item)
                if weight <= room:
                    fresh.append(item)
                    room -= weight
            items = pending + fresh
        if not items:
            if self.require_match and not self._matched:
                self.fail("required storage item was not found")
            else:
                self.complete()
            return
        self._matched = True
        # A move the server ignores (the chest is no longer this player's
        # open container, say) would otherwise be resent forever.
        stuck = [item for item in items[:5] if item.tag in self._sent_at and
                 now - self._sent_at[item.tag] > self.MOVE_CONFIRM_SECONDS]
        if stuck:
            self.fail(f"storage items did not move: {len(stuck)} item(s)"
                      " still in the container")
            return
        for item in items[:5]:
            if item.tag in self._part_of:
                continue
            number = taking(item)
            self.retrieved.add(item.tag)
            self._sent_at.setdefault(item.tag, now)
            if number < item.quantity:
                self._part_of[item.tag] = item.quantity
            elif self.indexer is not None:
                self.indexer.retrieval_sent(item)
            await client.move_item(client.state.player_tag, item.tag, number)


class PickUpFloorTask(BotTask):
    """Pick up the loose items on the square she stands on, up to a share
    of her weight limit: after an apartment upgrade the server leaves
    everything the old apartment held in one pile at the new one's entry
    (server main.c swap_apartments). ``moved`` is what she took, ``empty``
    that the square holds nothing left; a piece whose move the server does
    not carry out is passed over (``stuck``), not retried."""

    MOVE_CONFIRM_SECONDS = 5.0
    # The square's items arrive after she steps on it; an empty square is
    # believed only after this long (a lagging packet must not end a
    # restow with the pile still there).
    SETTLE_SECONDS = 3.0

    def __init__(self, max_weight_ratio: float):
        super().__init__("pick-up-floor")
        self.max_weight_ratio = max_weight_ratio
        self.empty = False
        self.stuck: set[int] = set()
        self._sent_at: dict[int, float] = {}
        self._arrived_at = 0.0

    @property
    def moved(self) -> set[int]:
        """The pieces she sent for that left the square."""
        return set(self._sent_at) - self.stuck

    async def tick(self, client: AtrinikClient) -> None:
        now = time.monotonic()
        if self.status == TaskStatus.READY:
            await self.start(client)
            self._arrived_at = now
        if now - self._arrived_at < self.SETTLE_SECONDS:
            return
        # Ground items carry no type; a weighed, paid, unlocked item is loot.
        pile = [item for item in client.state.ground
                if float(item.weight or 0) > 0 and
                not item.flags & (c.ITEM_UNPAID | c.ITEM_LOCKED)]
        waiting = False
        for item in pile:
            sent = self._sent_at.get(item.tag)
            if sent is not None and item.tag not in self.stuck:
                if now - sent > self.MOVE_CONFIRM_SECONDS:
                    # The server would not let her take it (too heavy, say).
                    self.stuck.add(item.tag)
                else:
                    waiting = True
        if waiting:
            return
        left = [item for item in pile if item.tag not in self.stuck]
        if not left:
            self.empty = not pile
            self.complete()
            return
        limit = float(client.state.stats.get("weight_limit", 0) or 0)
        room = limit * self.max_weight_ratio - sum(
            item.weight * item.quantity for item in client.state.inventory)
        fresh = []
        for item in sorted(left, key=lambda item: item.weight * item.quantity):
            if item.tag in self._sent_at:
                continue
            weight = item.weight * item.quantity
            if weight <= room:
                fresh.append(item)
                room -= weight
        if not fresh:
            self.complete()
            return
        for item in fresh[:5]:
            self._sent_at[item.tag] = now
            await client.move_item(client.state.player_tag, item.tag, item.quantity)


class PlaceSackTask(BotTask):
    """Name one of the sacks she carries (/rename on the marked item,
    commands/player/rename.c) and set it down on the square she stands on,
    where it serves as one more apartment container. ``dropped`` says the
    drop was sent, so a lost confirmation still counts the sack as placed."""

    STEP_SECONDS = 6.0

    def __init__(self, name: str):
        super().__init__(f"place-sack:{name}")
        self.name = name
        self.phase = "mark"
        self.tag = 0
        self._at = 0.0
        self._feedback_start = 0
        self._remarked = False
        self.dropped = False
        # Sacks of that name already underfoot: never taken for this one.
        self._before: set[int] = set()

    async def tick(self, client: AtrinikClient) -> None:
        now = time.monotonic()
        if self.status == TaskStatus.READY:
            await self.start(client)
            self._before = {item.tag for item in client.state.ground
                            if item.name == self.name}
        feedback = "\n".join(
            entry[3].casefold() for entry in
            client.state.messages_since(self._feedback_start) if len(entry) > 3)
        if self.phase == "mark":
            stock = storage.sack_stock(client.state.inventory)
            if not stock:
                self.fail("no sack to place")
                return
            self.tag = stock[0].tag
            self._feedback_start = client.state.message_count
            await client.mark_item(self.tag)
            self.phase, self._at = "rename", now
            return
        item = client.state.items.get(self.tag)
        if self.phase == "rename":
            if "unmarked item" in feedback and not self._remarked:
                # It was marked already: marking toggles.
                self._remarked = True
                self._feedback_start = client.state.message_count
                await client.mark_item(self.tag)
                self._at = now
            elif "marked item" in feedback or (item is not None and item.name == self.name):
                self._feedback_start = client.state.message_count
                await client.command(f"/rename {self.name}")
                self.phase, self._at = "drop", now
            elif now - self._at > self.STEP_SECONDS:
                self.fail("the sack was not marked")
            return
        if self.phase == "drop":
            if item is not None and item.name == self.name:
                await client.move_item(0, self.tag, item.quantity)
                self.dropped = True
                self.phase, self._at = "landed", now
            elif now - self._at > self.STEP_SECONDS:
                self.fail(f"the sack was not renamed {self.name!r}")
            return
        if any(ground.name == self.name and ground.tag not in self._before
               for ground in client.state.ground):
            self.complete()
        elif now - self._at > self.STEP_SECONDS:
            self.fail(f"{self.name!r} did not land underfoot")


class ApartmentUpgradeTask(BotTask):
    """Buy the next apartment tier from the apartment seller (Darlin in
    Brynknot, python/generic/apartment_seller.py): ``buy2 <tier>`` pays the
    price and swaps her apartment, moving everything it held."""

    BOUGHT = "you're now the proud owner of the"
    OWNED = "it seems you already own the"
    NO_MONEY = "you don't have enough money"

    def __init__(self, seller: str, tier: str, price: int):
        super().__init__(f"apartment-upgrade:{tier}")
        self.seller = seller
        self.tier = tier
        self.price = max(0, int(price))
        self._sent_at = 0.0
        self._feedback_start = 0

    @staticmethod
    def _forget_bank(client: AtrinikClient) -> None:
        """send_purchase reserved the bank-funded share as spent; when the
        purchase did not (or may not have) take it, the next budgeted
        purchase reads the bank's real balance first."""
        forget = getattr(client, "forget_bank_balance", None)
        if forget is not None:
            forget()

    async def tick(self, client: AtrinikClient) -> None:
        if self.status == TaskStatus.READY:
            await self.start(client)
            self._feedback_start = client.state.message_count
        feedback = "\n".join(
            entry[3].casefold() for entry in
            client.state.messages_since(self._feedback_start) if len(entry) > 3)
        if client.state.interface is not None:
            feedback += "\n" + client.state.interface.text.casefold()
        if self._sent_at:
            if self.BOUGHT in feedback:
                self.complete()
            elif self.OWNED in feedback:
                # Nothing was paid: the reserved bank funds are not spent.
                self._forget_bank(client)
                self.complete()
            elif self.NO_MONEY in feedback:
                self._forget_bank(client)
                self.fail(f"cannot afford the {self.tier} apartment costing "
                          f"{format_money(self.price)}")
            elif time.monotonic() - self._sent_at > 8.0:
                # Paid or not, unknown: the bank's real balance is read again.
                self._forget_bank(client)
                self.fail(f"{self.seller} did not answer the {self.tier} "
                          "apartment purchase")
            return
        wallet = BuyShopUpgradeTask.wallet_value(client)
        if wallet < self.price:
            self.fail(f"the {self.tier} apartment costs {format_money(self.price)}, "
                      f"wallet {format_money(wallet)}")
            return
        client.state.interface = None
        await BuyShopUpgradeTask.send_purchase(
            client, self.price, lambda: client.talk(f"buy2 {self.tier}", self.seller))
        self._sent_at = time.monotonic()
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("apartment-upgrade",
                     f"{self.tier} from {self.seller} cost={format_money(self.price)}")


class BindSavebedTask(BotTask):
    """Apply an underfoot savebed and verify server confirmation."""

    CONFIRM = re.compile(r"\s*you save and your save bed location is updated\.?\s*", re.I)
    # Ground items arrive without their type, so savebeds are recognized by
    # name: the authored name of the target bed, or any of the usual ones.
    NAME = re.compile(r"\bto reality$|^save bed$", re.I)

    def __init__(self, names: tuple[str, ...] = ()):
        super().__init__("bind-savebed")
        self.names = {name.casefold() for name in names}
        self.message_index = 0
        self.applied_at = 0.0
        self.arrived_at = 0.0

    async def start(self, client: AtrinikClient) -> None:
        await super().start(client)
        self.message_index = client.state.message_count
        self.arrived_at = time.monotonic()

    async def tick(self, client: AtrinikClient) -> None:
        if self.status == TaskStatus.READY:
            await self.start(client)
        for entry in client.state.messages_since(self.message_index):
            text = entry[3] if len(entry) > 3 else ""
            if self.CONFIRM.fullmatch(text):
                # The server binds the respawn to the tile the player stands on.
                m = client.state.map
                setter = getattr(client, "set_savebed", None)
                if setter is not None:
                    setter(m.path, m.world_x, m.world_y)
                else:
                    client.state.savebed_map = m.path
                    client.state.savebed_xy = (m.world_x, m.world_y)
                    client.state.apartment_bed_bound = m.path == getattr(
                        client.state, "owned_apartment", STARTER_APARTMENT)
                self.complete()
                return
        self.message_index = client.state.message_count
        now = time.monotonic()
        if self.applied_at:
            if now - self.applied_at > 4.0:
                self.fail("savebed application was not confirmed")
            return
        bed = next((item for item in client.state.ground
                    if item.item_type == 106 or item.name.casefold() in self.names or
                    self.NAME.search(item.name.strip())), None)
        if bed is None:
            if now - self.arrived_at > 3.0:
                self.fail("savebed is not underfoot")
            return
        await client.apply(bed.tag)
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("bind-savebed", bed.name)
        self.applied_at = now


# Objects in her inventory that hit her as themselves (server poisoning,
# force, disease and symptom types): no attacker of a fight.
OWN_FORCE_TYPES = frozenset({c.TYPE_POISONING, c.TYPE_FORCE, c.TYPE_DISEASE,
                             c.TYPE_SYMPTOM})
# A failing fight recorder logs its traceback once, then a count at most
# this often (seconds).
FIGHT_ERROR_REPORT_SECONDS = 600.0


@lru_cache(maxsize=1)
def disease_names() -> frozenset[str]:
    """The folded names (and plurals) of the authored diseases (type 158) in
    the locked content. The server names each symptom after its disease
    (disease.c), so a symptom's damage reads "flu hit you ...". Diseases and
    symptoms are system objects the client is never sent, so only the
    content names them. Loaded once; without content, none."""
    try:
        records = load_archetypes()
    except Exception as error:
        log.warning("disease names unavailable: %s", error)
        return frozenset()
    names: set[str] = set()
    for arch, record in records.items():
        attrs = record.get("attrs", {})
        if str(attrs.get("type", "")).strip() != str(c.TYPE_DISEASE):
            continue
        for name in (attrs.get("name") or arch, attrs.get("name_pl")):
            if name and plain(str(name)):
                names.add(plain(str(name)))
    return frozenset(names)


def own_force_names(state: Any) -> frozenset[str]:
    """The folded names damage over time hits her under, which are no
    attacker: an authored disease (its symptoms carry its name,
    disease_names) or a force she carries (OWN_FORCE_TYPES)."""
    return disease_names() | frozenset(
        plain(item.name) for item in state.inventory
        if item.item_type in OWN_FORCE_TYPES and item.name)


def fight_view(client: AtrinikClient, recorder: terrain.FightRecorder
               ) -> terrain.FightView | None:
    """What this step shows the fight recorder: her square, the new server
    lines and, during a fight, the creatures and players in view (players
    only counted). None while she is not playing."""
    state = client.state
    m = state.map
    if state.phase != "playing" or not m.path or not state.player_name:
        recorder.position = None
        return None
    count = state.message_count
    if recorder.position is None or recorder.position > count:
        # From now on: the history before this step is no fight of ours.
        recorder.position = count
    messages = state.messages_since(recorder.position)
    recorder.position = count
    graph = getattr(client, "world_graph", None)
    node = getattr(graph, "nodes", {}).get(m.path) if graph is not None else None
    def scan() -> tuple[list[terrain.Hostile], int]:
        content = getattr(client, "authored_content", None)
        own = plain(state.player_name)
        # Casters spawned across a seam shoot into her map too.
        casters = area_caster_identities(node, tiled_neighbours(graph, node))
        cx, cy = m.width // 2, m.height // 2
        hostiles: list[terrain.Hostile] = []
        players = 0
        for x, y, obj in m.targets():
            if is_player(obj, own, content):
                players += 1
                continue
            if obj.is_friend or plain(obj.name) == own:
                continue
            semantic = map_object_semantic(client, obj).casefold()
            ranged = (any(marker in semantic for marker in RANGED_RESIDENT_MARKERS) or
                      any(_same_semantic_identity(identity, semantic) for identity in casters))
            hostiles.append(terrain.Hostile(
                m.world_x + x - cx, m.world_y + y - cy, ranged,
                plain(obj.name or map_object_visual_name(client, obj))))
        return hostiles, players

    # Damage over time names its force as the hitter: an authored disease
    # (its symptoms carry its name) or a force she carries.
    ignored = own_force_names(state) if messages else frozenset()
    return terrain.FightView(
        now=time.time(), character=state.player_name, map=m.path,
        x=m.world_x, y=m.world_y, node=node, messages=messages, scan=scan,
        ignored=ignored)


# A kind's single burst counts as learned (danger.learn_bursts) at this
# share of her maximum health: a burst that alone costs a fifth of her bar.
KIND_BURST_SHARE = 0.20


def learn_from_fight(client: AtrinikClient, row: dict) -> None:
    """After a fight (observe_fight): the kinds whose bursts hurt her
    (GameState.combat_kinds), and a note for her lessons between fights
    (danger.LessonReader, its own thread); then record the lessons that
    thread produced, on this loop."""
    state = client.state
    if row.get("character") != state.player_name:
        return
    messages = list(getattr(state, "messages", ()))
    maxhp = max(1, int(state.stats.get("maxhp", 1) or 1))
    ended = float(row.get("ended", 0.0) or 0.0)
    seconds = max(1.0, ended - float(row.get("started", ended) or ended) + 2.0)
    protection_need.note_fight(client, messages, ended, seconds)
    # Only authored names (monsters, their spells): never a player's.
    content = getattr(client, "authored_content", None)
    names = getattr(content, "names", None)

    def authored(name: str) -> bool:
        return names is not None and name in names

    kinds = getattr(state, "combat_kinds", None) or {}
    learned = danger.learn_bursts(kinds, messages, now=ended, seconds=seconds,
                                  maxhp=maxhp, share=KIND_BURST_SHARE)
    learned = {name: entry for name, entry in learned.items()
               if name in kinds or authored(name)}
    # A spell's hit line names the spell, not its caster: the fight's worst
    # burst by one hitter (a spell's name, or one creature; never a pack's
    # blows summed) is kept for the map too (danger.map_key).
    burst = danger.worst_single_hitter_burst(
        danger.damage_events(messages, ended, seconds))
    key = danger.map_key(str(row.get("map", "")))
    if row.get("map") and burst >= KIND_BURST_SHARE * maxhp:
        old = learned.get(key) or kinds.get(key) or {}
        learned[key] = {"burst": max(burst, int(old.get("burst", 0) or 0)), "at": ended}
    learned = danger.load_kinds(learned, ended)
    if learned != kinds:
        setter = getattr(client, "set_combat_kinds", None)
        if setter is not None:
            setter(learned)
        else:
            state.combat_kinds = learned
    lessons = getattr(client, "combat_lessons", None)
    if lessons is None or not getattr(lessons, "active", False):
        return
    sp_max = int(state.stats.get("maxsp", 0) or 0)
    note = danger.fight_note(
        row, messages,
        area=str(row.get("map", "")).rsplit("/", 1)[-1],
        sp_ratio=(int(state.stats.get("sp", 0) or 0) / sp_max) if sp_max else None,
        maxhp=maxhp,
        trace=damage_sources.tracer(
            getattr(client, "world_graph", None), str(row.get("map", "")),
            [*(row.get("creatures") or ()),
             *(event[2] for event in danger.damage_events(messages, ended, seconds))]))
    for part in ("kinds", "other_damage"):
        note[part] = {name: value for name, value in note[part].items()
                      if authored(name)}
    lessons.offer(note)
    recorder = getattr(client, "record_action", None)
    for action, detail in lessons.drain():
        if recorder is not None:
            recorder(action, detail)


def observe_fight(client: AtrinikClient) -> int:
    """Feed one engine step to her fight recorder (terrain.py) and keep the
    fights that ended; returns how many were kept. Recording changes nothing
    she does and never raises into play."""
    recorder = getattr(client, "fight_recorder", None)
    if recorder is None:
        return 0
    try:
        if recorder.ray is None:
            recorder.ray = cover_cells
        view = fight_view(client, recorder)
        if view is None:
            return 0
        rows = recorder.observe(view)
        kept = sum(bool(client.store_fight(row)) for row in rows)
        for row in rows:
            try:
                learn_from_fight(client, row)
            except Exception:
                # Learning never costs the recorder its fight.
                log.exception("learning from a fight failed")
    except Exception:
        # A broken recorder must not keep failing: forget its fight. A
        # repeated failure is logged once in full, then counted.
        now = time.monotonic()
        failures = getattr(recorder, "failures", 0) + 1
        reported = getattr(recorder, "failure_reported_at", None)
        if reported is None:
            log.exception("fight recorder failed")
            recorder.failure_reported_at, failures = now, 0
        elif now - reported >= FIGHT_ERROR_REPORT_SECONDS:
            log.error("fight recorder failed %d more times", failures)
            recorder.failure_reported_at, failures = now, 0
        recorder.failures = failures
        with contextlib.suppress(Exception):
            recorder.reset()
        return 0
    if getattr(recorder, "failure_reported_at", None) is not None:
        # Recovered: report what was not, and log the next failure in full.
        if recorder.failures:
            log.error("fight recorder failed %d more times", recorder.failures)
        recorder.failure_reported_at, recorder.failures = None, 0
    return kept


class TaskEngine:
    # The pause after an unexpected error in an engine step (seconds): it
    # doubles with each consecutive failed step up to the maximum, and a
    # clean step resets it.
    error_backoff = 1.0
    error_backoff_max = 60.0
    # A repeated identical error logs its traceback once, then a count at
    # most this often (seconds).
    error_report_seconds = 60.0

    def __init__(self, client: AtrinikClient, tick_rate: float = 0.25):
        self.client = client
        self.tick_rate = tick_rate
        self.task: BotTask | None = None
        self.last_task: dict[str, str | float] | None = None
        self.running = True
        self.inventory_policy = InventoryPolicy()
        self.idle_safety = SafetyPolicy(eat_action="idle-hunger",
                                        fruitless_meal_limit=3)
        # Feeds a connected character that has no task (autoplay's
        # IdleSurvival, which needs the world graph). Stop means "no tasks
        # except survival": in Atrinik a connected character keeps starving.
        self.idle_survival: Any = None
        # Set only while the owner's operator assist runs (web dashboard):
        # nothing of hers acts, so she stands still on her square.
        self.operator_hold = ""
        # Idle looting (_loot_idle): its rules, and the square she stood on
        # before stepping onto a corpse beside her (with when, and the
        # steps back tried).
        self._idle_loot_host = CorpseLootHost()
        self._idle_loot_origin: tuple[
            tuple[str, int, int], float, int,
            tuple[str, int, int]] | None = None
        # The owner's dashboard Stop holds her idle: set by Stop (and at
        # startup by a persisted Stop), cleared by any task the dashboard
        # starts. Metrics tell it from a task that failed or ended.
        self.owner_stop_hold = False
        self._normalized_stack_locks: set[int] = set()
        # The last engine step error, its unreported repeats and when it
        # was last reported (``_report_step_error``).
        self._error_key: tuple | None = None
        self._error_text = ""
        self._error_repeats = 0
        self._error_reported_at = 0.0
        # Consecutive failed engine steps, the last one's error and when the
        # run of failures began (wall clock): the dashboard's /api/state and
        # its engine-error alert. A clean step clears them.
        self.step_error = ""
        self.step_error_count = 0
        self.step_error_since = 0.0

    def running_context(self) -> str:
        """What the engine is running, for the event-loop watchdog
        (planner.LoopWatchdog): its task and that task's child, or idle,
        and the client's action context."""
        task = self.task
        names = ["idle"] if task is None else [task.name]
        child = getattr(task, "child", None)
        if isinstance(child, BotTask):
            names.append(child.name)
        text = " > ".join(names)
        context = getattr(self.client, "action_context", "")
        return f"{text} ({context})" if context else text

    def set_task(self, task: BotTask | None) -> None:
        if task is None or task is not self.task:
            # A lock trial belongs to the task that offered it: a Stop or a
            # new task drops it. A lever left pulled is recorded on a Stop,
            # and still put back when another task goes on.
            from . import lock_trials
            if (lock_trials.pending(self.client) is not None or
                    lock_trials.offers(self.client).restore is not None):
                lock_trials.abandon(self.client, "task stopped" if task is None
                                    else lock_trials.TASK_REPLACED)
        self.task = task
        if task is not None:
            recorder = getattr(self.client, "record_action", None)
            if recorder is not None:
                recorder("task-start", task.name)

    def chat_context(self) -> dict[str, str]:
        """Summarize active intent for factual player-chat responses."""
        context = {"destination": "", "combat_skill": "", "farm_target": ""}
        pending = [self.task]
        seen = set()
        while pending:
            current = pending.pop(0)
            if current is None or id(current) in seen:
                continue
            seen.add(id(current))
            if current.__class__.__name__ == "NavigateTask":
                destination = str(getattr(current, "destination", ""))
                if destination:
                    context["destination"] = destination
            if isinstance(current, FarmTask):
                if current.combat_skill:
                    context["combat_skill"] = current.combat_skill
                if current.target_pattern is not None:
                    context["farm_target"] = current.target_pattern.pattern
            for attribute in ("child", "navigation", "task"):
                child = getattr(current, attribute, None)
                if child is not None:
                    pending.append(child)
        return context

    async def _normalize_inventory_locks(self) -> bool:
        if self.client.state.phase != "playing":
            return False
        for item in self.client.state.inventory:
            if (item.tag not in self._normalized_stack_locks and
                    item.flags & c.ITEM_LOCKED and
                    self.inventory_policy.stackable(item)):
                await self.client.lock_item(item.tag)
                self._normalized_stack_locks.add(item.tag)
                log.info("unlocked stackable inventory item %s x%s",
                         item.name, item.quantity)
                return True
        return False

    async def _protect_idle(self) -> bool:
        """Keep an idle or just-completed character alive between tasks.

        Without a task (after Stop, or once a task ends) she still heals,
        eats what she carries and, through ``idle_survival``, walks to free
        food when she has none. Nothing else runs: no farming, no questing.
        """
        survival = self.idle_survival
        if (self.task is not None or
                self.client.state.phase != "playing"):
            if survival is not None:
                # A task owns her now, or the connection is gone: a trip in
                # flight is rebuilt if she still needs it; after a connection
                # drop, to the priest already chosen (TempleFoodPlanner).
                survival.drop(task_took_over=self.task is not None)
            return False
        if survival is not None:
            self.client.action_context = "idle-survival"
            try:
                if await survival.tick(self.client, self.idle_safety):
                    return True
            finally:
                self.client.action_context = ""
        self.client.action_context = "idle-safety"
        try:
            if not await self.idle_safety.enforce(self.client):
                return True
        finally:
            self.client.action_context = ""
        self.client.action_context = "idle-loot"
        try:
            return await self._loot_idle()
        finally:
            self.client.action_context = ""

    # An idle step onto a corpse beside her is undone within this long, or
    # not at all (_loot_idle).
    IDLE_LOOT_RETURN_SECONDS = 60.0

    async def _loot_idle(self) -> bool:
        """Loot a fresh kill of hers while no task runs (COMBAT.md, "She
        loots every kill").

        Idle (no task, also after the owner's Stop) she defends herself
        where she stands, and live stood there for hours killing respawns
        without looting. Now she opens the corpse under her, or steps onto
        one beside her, loots it and steps back to the square she stood
        on: never further, and never more than that one step away (no
        second step before she is back). Only her fresh kills, and nothing
        new while she is burdened (CorpseLootHost.may_open), never with
        something on her or a hostile within two squares that could hurt
        her (harmless_contact), nor below half health; the CorpseLooter's trap, ignore and unstandable-tile rules
        apply, and a step needs the world graph's node (no exit, door or
        off-map square). The
        operator assist hold (``operator_hold``) stops the whole engine
        step, this included. True while it acts.
        """
        client = self.client
        state = client.state
        m = getattr(state, "map", None)
        if (m is None or not getattr(m, "path", "") or
                not hasattr(client, "move")):
            return False
        host = self._idle_loot_host
        looter = corpse_looter(client)
        here = (m.path, m.world_x, m.world_y)
        away = self._idle_loot_origin
        if away is None and not host.may_loot(client):
            return False
        graph = getattr(self.idle_survival, "graph", None)
        host.map_node = getattr(graph, "nodes", {}).get(m.path)
        if graph is not None and host.outclassed is None:
            from .navigation import NavigateThenTask
            host.outclassed = functools.partial(
                NavigateThenTask.outclassed_in, graph=graph)
        if away is None:
            opening = stepping = host.may_open(client)
        else:
            # Stepped off her square: only the corpses on the square she
            # stepped onto are opened, and no second step is taken before
            # she is back (no drift across the field).
            opening = here == away[3] and host.may_open(client)
            stepping = False
        stepped = looter.step_attempt is not None
        handled = await looter.loot_here_and_adjacent(
            client, host, open_new=opening, step=stepping)
        if (handled and not stepped and away is None and
                looter.step_attempt is not None):
            # She stepped onto a corpse beside her: remember where she
            # stood, and the square stepped onto.
            target = (looter.step_attempt[0], looter.step_attempt[3],
                      looter.step_attempt[4])
            self._idle_loot_origin = (here, time.monotonic(), 0, target)
        if handled is not None:
            return bool(handled)
        return await self._idle_loot_return(client, host, looter)

    async def _idle_loot_return(self, client: AtrinikClient,
                                host: CorpseLootHost,
                                looter: CorpseLooter) -> bool:
        """Step back to the square she stood on before an idle loot step."""
        if self._idle_loot_origin is None:
            return False
        origin, since, attempts, target = self._idle_loot_origin
        m = client.state.map
        now = time.monotonic()
        delta = (origin[1] - m.world_x, origin[2] - m.world_y)
        if (origin[0] != m.path or delta == (0, 0) or
                max(abs(delta[0]), abs(delta[1])) > 1 or attempts >= 3 or
                now - since > self.IDLE_LOOT_RETURN_SECONDS):
            self._idle_loot_origin = None
            return False
        if (looter.busy(client) or now - host._last_action < 0.65 or
                (host.under_hostile_contact(client) and
                 not host.loot_contact_harmless(client))):
            return False
        direction = next((
            value for value, step in c.DIRECTION_DELTAS.items()
            if step == delta), 0)
        if not direction:
            self._idle_loot_origin = None
            return False
        await client.clear_actions()
        await client.move(direction)
        host._last_action = now
        self._idle_loot_origin = (origin, since, attempts + 1, target)
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("idle-loot-return", f"{origin[0]} ({origin[1]}, {origin[2]})")
        return True

    def _end_task(self, task: BotTask) -> None:
        """Clear ``task``, if it is still the task, and record its end.

        Cleared first: a bookkeeping error then never leaves an ended task
        current to be ticked again.
        """
        if self.task is task:
            self.task = None
        log.info("task %s ended: %s %s", task.name, task.status.value,
                 task.error)
        self.last_task = {
            "name": task.name,
            "status": task.status.value,
            "error": task.error,
            "started_at": task.started_at,
            "ended_at": time.time(),
        }
        # A task that tells what it did (a reading trip: reading.py).
        end_summary = getattr(task, "end_summary", None)
        if callable(end_summary):
            try:
                self.last_task["summary"] = end_summary()
            except Exception:
                log.exception("task %s: its summary failed", task.name)
        recorder = getattr(self.client, "record_action", None)
        if recorder is not None:
            recorder("task-end", f"{task.name} {task.status.value}"
                     + (f": {task.error}" if task.error else ""))

    async def _follow_up(self, task: BotTask) -> None:
        """Start what an ended task hands on to (``follow_up``, an async
        callable: a reading trip's return to the owner's task before it,
        reading.py), once, and only while nothing else holds her: no new
        task, no owner Stop, no operator assist."""
        follow = getattr(task, "follow_up", None)
        if follow is None:
            return
        task.follow_up = None
        if self.task is not None or self.owner_stop_hold or self.operator_hold:
            return
        try:
            await follow()
        except ConnectionError:
            raise
        except Exception:
            log.exception("task %s: its follow-up failed", task.name)

    async def _tick_task(self, task: BotTask) -> None:
        """Tick ``task`` once and end it once it completes or fails.

        The dashboard's Stop and task replacement (``web_server``) set
        ``self.task`` while this awaits the tick: live, Stop shortly after
        start-up set it to None mid-tick and the status check after the
        await killed the process (and with it Stop, as systemd restarted
        autoplay). So only the ``task`` passed in is read after an await,
        and a task that is no longer current is left as its replacer left
        it: Stop already failed and recorded it.
        """
        self.client.action_context = task.name
        try:
            await task.tick(self.client)
        except ConnectionError as exc:
            # The server went away mid-tick (live: a MAIN upgrade shut
            # it down while autoplay was clearing actions, and autoplay
            # ended for good). Hold a task that rebuilds its in-flight
            # work through the reconnect, like a disconnect noticed
            # between ticks; any other task fails as before.
            if getattr(task, "survives_disconnect", False):
                log.warning("task %s paused: connection lost (%s)",
                            task.name, exc or "closed")
            elif self.task is task:
                log.exception("task %s failed", task.name)
                task.fail(str(exc))
        except Exception as exc:
            if self.task is task:
                log.exception("task %s failed", task.name)
                task.fail(str(exc))
            else:
                # Stopped or replaced meanwhile: keep the operator's reason.
                log.warning("task %s raised after it was %s: %s", task.name,
                            task.error or "replaced", exc, exc_info=True)
        finally:
            self.client.action_context = ""
        if self.task is not task:
            # The handler cleared her actions before the rest of this tick
            # ran, which may have sent more: undo them before the next task
            # (or idle survival) starts from a clean slate.
            if self.client.state.phase == "playing":
                with contextlib.suppress(ConnectionError):
                    await self.client.clear_actions()
                    await self.client.set_combat(False)
                    await self.client.clear_target()
            return
        if task.status in (TaskStatus.COMPLETE, TaskStatus.FAILED):
            self._end_task(task)
            await self._follow_up(task)

    async def _step(self) -> None:
        if self.operator_hold:
            return
        # What she does, for the owner's review (activity.py): never raises,
        # and nothing of hers reads it.
        recorder = getattr(self.client, "activity_record", None)
        if recorder is not None:
            recorder.observe(self)
        if await self._normalize_inventory_locks():
            return
        if await self._protect_idle():
            return
        # Read once: the awaits above may have changed it.
        task = self.task
        if task is None:
            return
        state = self.client.state
        if state.phase != "playing" or not state.map.path:
            # Hold the task through a whole reconnect: while disconnected
            # or connecting there is no writer to send on, and "playing"
            # arrives before the first MAP2, so do not plan against the
            # empty map that login just reset either. A lock trial is
            # dropped, never held: what it watched is gone.
            from . import lock_trials
            lock_trials.disconnected(self.client)
            return
        if await self._tick_lock_trial(task):
            return
        await self._tick_task(task)

    async def _tick_lock_trial(self, task: BotTask) -> bool:
        """A lock trial a trip or farm of ``task`` offered (lock_trials.py,
        behind try_locks): ticked instead of ``task`` until it ends, then
        ``task`` goes on. Whether this tick ran it."""
        from . import lock_trials
        trial = lock_trials.pending(self.client)
        if trial is None:
            return False
        owner = getattr(trial, "engine_task", None)
        if owner is None:
            trial.engine_task = owner = task
        if owner is not task:
            # Replaced meanwhile: the trial goes with it.
            lock_trials.abandon(self.client, lock_trials.TASK_REPLACED)
            return False
        self.client.action_context = trial.name
        try:
            await trial.tick(self.client)
        except ConnectionError as exc:
            # The server went away: the trial is dropped, never resumed.
            log.warning("lock trial %s dropped: connection lost (%s)", trial.name, exc)
            lock_trials.abandon(self.client, lock_trials.CONNECTION_LOST)
            trial.fail(str(exc))
        except Exception as exc:
            log.exception("lock trial %s failed", trial.name)
            lock_trials.abandon(self.client, f"error: {exc}")
            trial.fail(str(exc))
        finally:
            self.client.action_context = ""
        if trial.status in (TaskStatus.COMPLETE, TaskStatus.FAILED):
            lock_trials.finished(self.client)
        return True

    def _report_step_error(self, exc: Exception) -> None:
        """Log an engine step error: a new one in full, a repeat counted."""
        frame = exc.__traceback__
        while frame is not None and frame.tb_next is not None:
            frame = frame.tb_next
        key = (type(exc).__name__, str(exc),
               (frame.tb_frame.f_code.co_filename, frame.tb_lineno)
               if frame is not None else None)
        now = time.monotonic()
        if key != self._error_key:
            # Repeats of the previous error are reported before the new one.
            self._flush_step_errors()
            self._error_key, self._error_repeats = key, 0
            self._error_text = f"{type(exc).__name__}: {exc}"
            self._error_reported_at = now
            log.error("task engine step failed", exc_info=exc)
            return
        self._error_repeats += 1
        if now - self._error_reported_at >= self.error_report_seconds:
            self._flush_step_errors()
            self._error_reported_at = now

    def _flush_step_errors(self) -> None:
        """Log the unreported repeats of the last step error, if any."""
        if self._error_repeats:
            log.error("task engine step failed %d more times: %s",
                      self._error_repeats, self._error_text)
            self._error_repeats = 0

    def _step_failed(self, exc: Exception) -> None:
        self._report_step_error(exc)
        if not self.step_error_count:
            self.step_error_since = time.time()
        self.step_error_count += 1
        # Escaped on the dashboard, but kept short so the alert bar stays
        # readable when an exception carries a packet or a long path list.
        self.step_error = f"{type(exc).__name__}: {exc}"[:200]

    def _step_succeeded(self) -> None:
        self._flush_step_errors()
        # A later failure, even the same one, is new again.
        self._error_key = None
        self.step_error, self.step_error_count = "", 0
        self.step_error_since = 0.0

    async def run(self) -> None:
        while self.running:
            # Her fight records (terrain.py): read-only, never raises.
            observe_fight(self.client)
            # The owner's fights, behind watch_owner (owner_watch.py): the same.
            owner_watch.observe_owner(self.client)
            # An owner override of her heal and flee lines (choices.py,
            # Revision 3) while it lasts; her own once it ends. Never raises.
            self._apply_owner_thresholds()
            # The owner's chat goals (guidance.py): a goal's farming
            # objective. Its threshold overrides reach her through the
            # applier above (the store is the broker's overrides). Never
            # raises.
            guidance.apply(self)
            try:
                await self._step()
            except ConnectionError as exc:
                # Upkeep raced a disconnect: the reconnect carries on, and a
                # task survives it as it does between ticks.
                log.warning("task engine step lost its connection (%s)",
                            exc or "closed")
                # Neither clean nor failed: a flapping connection must not
                # reset a run of upkeep failures or its alert.
                await asyncio.sleep(self.tick_rate)
                continue
            except Exception as exc:
                # Nothing ends the engine but ``running``: before, an error
                # here ended the whole process, and systemd restarted it
                # straight into autoplay. A task's own tick errors fail it in
                # ``_tick_task``; anything else here (upkeep, bookkeeping, a
                # stale tick's cleanup) is not the task's, which is kept.
                self.client.action_context = ""
                self._step_failed(exc)
                await asyncio.sleep(max(self.tick_rate, min(
                    self.error_backoff_max,
                    self.error_backoff * 2 ** min(
                        self.step_error_count - 1, 16))))
                continue
            # A step only counts as clean when it ran in play: while she is
            # disconnected ``_step`` returns early without running upkeep.
            if self.step_error_count and self.client.state.phase == "playing":
                self._step_succeeded()
            # Shadow planning (route_shadow.py): a bounded slice of the
            # learned plans' searches after each step, and its pending rows
            # written, idle or not. Never raises.
            route_shadow.step(self.client)
            await asyncio.sleep(self.sleep_seconds())
        route_shadow.close(self.client)

    def _apply_owner_thresholds(self) -> None:
        from . import choices
        broker = choices.broker(self.client)
        try:
            # The policies it changed are the engine's: each gets her own
            # lines back when the override ends, in the tree or not.
            import collections
            changed = self.__dict__.setdefault("_owner_thresholds",
                                               collections.OrderedDict())
            choices.apply_threshold_overrides(
                choices.task_policies(self.task), broker.overrides, broker.clock(),
                changed)
        except Exception:
            log.exception("owner threshold overrides not applied")

    # The shortest pause between steps a wake request can ask for.
    MIN_WAKE_SECONDS = 0.02

    def sleep_seconds(self, now: float | None = None) -> float:
        """The pause before the next step: the tick rate, or less when a
        task asked to be woken sooner (the client's ``engine_wake_at``,
        monotonic; a fielded cone caster's next cast, FarmTask). A wake
        time already past, or beyond the tick, changes nothing."""
        wake = float(getattr(self.client, "engine_wake_at", 0.0) or 0.0)
        now = time.monotonic() if now is None else now
        if not now < wake < now + self.tick_rate:
            return self.tick_rate
        return max(self.MIN_WAKE_SECONDS, wake - now)
