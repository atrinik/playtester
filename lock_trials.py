"""Safe lock, lever and sign trials (docs/LEARNING_AND_FEEDBACK.md 4.4, F7).

"F7 as built" in that document records how this differs from the design.
When she passes within ``OFFER_RADIUS`` squares of an object she has not
tried, navigation and farming offer a trial (``offer``). Behind the owner's
``try_locks`` flag, default off, the task engine runs it as a
``LockTrialTask`` between two ticks of the trip or farm that offered it.
With the flag off nothing is tried: each offer is a ``lock-trial-shadow``
decision saying what she would have tried and why she would or would not.

Three layers decide, all of them fail closed:

1. **Resolution from content** (4.4.1, ``resolve``). The world graph
   collects every door with a lock, lever, plain sign and other object
   that a connection or an apply script makes act (``collect_sites``),
   with every object on its map that shares its ``connected`` value.
   A lever (or other object) is refused, and marked ``forbidden``, unless
   every target is a gate, door, plain sign or handle with no event
   script; an unknown target type refuses too. It is also refused when its
   connection reaches tiled maps (``path_repelled``), when its map's
   difficulty or a hostile resident is above her level, when it is a
   one-shot handle (``exp -1``), and when it has an event script. A sign
   with a script or a read limit is refused. Magic mouths and inventory
   checkers are never candidates (4.4.2).
2. **Preconditions** (4.4.3, ``preconditions``): full HP and SP; learned
   danger of her map and cell below ``PROBE_MAX_DANGER_SECONDS``; the
   shared daily budget (``ProbeBudget``: ``PROBES_PER_DAY`` trials, once a
   subject a day, stopped for the day by the first failure); no hostile
   within its join radius of her or of the object and no unseen hit in
   ``UNSEEN_CONTACT_SECONDS``; food above the hunger warning; a ready
   recall source; no owner block on her map and no hazard cell; no other
   player in view; not player housing or a shop's door; and not tried in
   the last ``RETRY_SECONDS`` once settled. Anything that changes the
   world (a lever, or another object) also needs ``/who`` to report her as
   the only player online, asked right before the pull.
3. **What she read** for any other appliable object (4.4.2): it is
   applied only when its examine text, or the stored text of a plain sign
   or a book she has already read, states that its only effect is opening
   or closing a gate or door, or showing text (``states_only_safe_effect``).
   She never reads a world book for it.

**Facts only order candidates.** ``rank_candidates`` orders the objects in
reach by the facts she holds about them. Deterministic facts weigh most; a
fact whose parser starts with ``llm/`` (F17's local interpreter) adds at
most ``LLM_WEIGHT_CAP``. No fact enters ``resolve``, ``preconditions`` or
``states_only_safe_effect``, so none ever makes a trial safe enough to run.
This module writes no ``route_requirements`` row (that is F8) and drafts
no feedback.

A trial writes one ``interactions`` row a step (bump, apply, restore,
examine) and the object's ``locks`` row: its state, attempts, refusals
and hint. A lever is watched for ``WATCH_SECONDS``: a new hostile within
``SPAWN_RADIUS`` squares (``spawned``) or any HP loss (``damaged``) ends
the trial at once, marks the lever ``forbidden``, stops the day's trials
and hands her back to the trip or farm that offered it, whose retreat and
recall take over. A map change (``teleported``) or a trap also stops the
day. A lever with ``exp`` 0 is pulled again after the watch (``restore``);
``exp`` > 0 resets itself. A door's refusal is not a failure: it does not
stop the day's trials.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterable, Mapping, Sequence

from . import constants as c
from . import facts as facts_module
from .tasks import BotTask, TaskStatus

log = logging.getLogger(__name__)

# She is offered objects within this many squares of her (4.4).
OFFER_RADIUS = 3
# ROUTING 4.6's probe limits, shared with ROUTING P10's probes (F7 defines
# the counter; P10 reuses it): trials a day, and the learned danger of
# her map and cell above which none starts.
PROBES_PER_DAY = 3
PROBE_MAX_DANGER_SECONDS = 300.0
# Nothing settled (opened, toggled, suspected-unopenable, forbidden,
# trapped) is tried again within a week.
RETRY_SECONDS = 7 * 24 * 3600.0
# The watch after a lever, and the squares a new monster counts within.
WATCH_SECONDS = 10.0
SPAWN_RADIUS = 8
# No unseen hit within this long before a trial.
UNSEEN_CONTACT_SECONDS = 10.0
# A hostile joins within this many squares, a ranged one within the
# larger (tasks._lone_target's radii: FarmTask.neighbour_radius).
JOIN_RADIUS = 4
RANGED_JOIN_RADIUS = 6
# PR #97's hunger warning (alerts.HUNGRY_FOOD).
HUNGRY_FOOD = 180
# How long she waits for the server's answer to a bump, an apply, /who
# or Find Traps. Only a door that opened settles sooner:
# damage may still follow any other text.
ANSWER_SECONDS = 3.0
# Her walk to the object: she stands still this long first (steps of the
# trip's walk may still be under way), takes at most REACH_STEPS steps by her
# map, and is clicked on again after STUCK_SECONDS without a step, WALK_CLICKS
# clicks from one square.
SETTLE_SECONDS = 0.5
SETTLE_LIMIT = 3.0
REACH_STEPS = 5
STUCK_SECONDS = 1.0
WALK_CLICKS = 2
STEP_SECONDS = 0.8
# The ground list of a new square may come a moment after she stands on it.
GROUND_SECONDS = 1.0
# Once trials that tried nothing have cost her this much in a UTC day, no more
# are offered that day.
FRUITLESS_SECONDS = 6.0
# A quest trip's mark (quest_trip) holds this long.
QUEST_TRIP_SECONDS = 5.0
# A lever left pulled (PendingRestore) is put back within this time, from at
# most this many steps away, with one try in this many seconds.
RESTORE_SECONDS = 5 * 60.0
RESTORE_STEPS = 12
RESTORE_STEP_SECONDS = 1.5
RESTORE_RETRY_SECONDS = 60.0
# An offer lapses unless the trip or farm repeats it this often.
OFFER_SECONDS = 2.0
# Shadow decisions: one a subject and reason set a UTC day.
SHADOW_KEYS_LIMIT = 5000

# Why a trial ends when she is no longer playing (disconnected).
CONNECTION_LOST = "connection lost"
# Why it ends when another task takes over (Go here, and autoplay after it).
TASK_REPLACED = "task replaced"

# The shared daily budget, in her memory's state (one row a character).
BUDGET_KIND = "probe_budget"
BUDGET_SAVE_TIMEOUT = 0.25

# Lock states (4.2), and those that settle an object for RETRY_SECONDS.
STATES = ("unknown", "refused", "opened", "toggled", "suspected-unopenable",
          "forbidden", "trapped")
SETTLED = frozenset({"opened", "toggled", "suspected-unopenable", "forbidden",
                     "trapped"})
# Outcomes that stop the day's trials (4.4.3: damage, a spawn, a trap or a
# recall; a teleport is a recall's kind of surprise).
# Her memory's budget, lock rows and facts are read at most this often a
# map (and again after her own write), so a walk past many objects reads
# SQLite on the event loop rarely.
MEMORY_REFRESH_SECONDS = 30.0
# Map event objects (MAP_EVENT_OBJ): their scripts may run on any apply,
# examine or skill use on the map (server MEVENT_APPLY, MEVENT_EXAMINE,
# MEVENT_SKILL_USED), so nothing on such a map is tried.
MAP_EVENT_OBJ = 127

# Server object types (classic-server include/define.h).
DOOR, GATE, BUTTON, HANDLE, SIGN = 20, 91, 92, 93, 98
SPAWN_POINT, EVENT_OBJECT, MONSTER = 81, 118, 80
# Targets a lever may drive (4.4.1): gates, doors, plain signs, handles.
ALLOWED_TARGETS = frozenset({GATE, DOOR, SIGN, HANDLE})
# Objects a connection triggers or that trigger one by being walked on or
# having something dropped on them: never an "other appliable object".
NOT_APPLIED = frozenset({
    GATE, BUTTON, SPAWN_POINT, EVENT_OBJECT,
    11,   # duplicator
    17,   # pedestal
    18,   # altar
    26,   # timed gate
    31,   # trigger altar
    32,   # trigger pedestal
    42,   # creator
    51,   # detector
    55,   # marker
    62,   # firewall
    64,   # inventory checker
    66,   # exit (navigation's)
    112,  # director
    127,  # map event object
})
KINDS = ("door", "lever", "sign", "other")

# "The X is locked." / "won't budge" (types/handle.c), and the door lines
# (types/door.c, observations.DOOR_OPENED*).
LEVER_LOCKED = re.compile(r"^The .+ is locked\.$")
LEVER_STUCK = re.compile(r"^The .+ won't budge\.$")
DOOR_OPENED = re.compile(r"^You open the (?P<name>.+?) with the (?P<key>.+)\.$")
DOOR_OPENED_FOR_YOU = re.compile(r"^The .+ is opened for you\.$")
WHO_TOTAL = re.compile(r"^There (?:is|are) (?P<count>\d+) players? online\.$")
NO_TRAP = "You can't detect any trap here."
# A trap she sees (server rune.c trap_show / skills.c find_traps).
TRAP_SPOTTED = re.compile(r"^You spot an? .+!$")
TRAP_SIGNS = "You detect trap signs!"

# An examine or hint that states the object's only effect (4.4.2): it
# opens or closes a gate or door, or it shows text; and none of the words
# of any other effect.
_SAFE_EFFECT = re.compile(
    r"\b(?:opens?|closes?|raises?|lowers?|operates?|controls?|unlocks?|locks?)"
    r"(?:\s+(?:and|or)\s+(?:opens?|closes?|raises?|lowers?))?"
    r"\s+(?:the\s+|a\s+|this\s+|that\s+|nearby\s+)*(?:\w+\s+)?"
    r"(?:gate|door|portcullis|doors|gates)\b"
    r"|\b(?:shows?|displays?|reveals?)\s+(?:a\s+|the\s+)?(?:message|text|writing|inscription)\b",
    re.I)
_OTHER_EFFECT = re.compile(
    r"\b(?:summon\w*|spawn\w*|monsters?|creatures?|guards?|trap\w*|teleport\w*|"
    r"fire|flames?|burn\w*|lava|flood\w*|poison\w*|explo\w*|danger\w*|deadly|"
    r"death|die|kill\w*|curse\w*|release\w*|awake\w*|wake\w*|alarm\w*|"
    r"bridge|floor|pit|collapse\w*|beware|warning|never)\b", re.I)


@dataclass(frozen=True, slots=True)
class Target:
    """An object that shares a lever's connection on its map."""
    obj_type: int
    arch: str
    x: int
    y: int
    scripted: bool = False
    # A sign: no script and no read limit.
    plain: bool = True
    # A handle with exp -1: a connection would leave it stuck for everyone.
    one_shot: bool = False


@dataclass(frozen=True, slots=True)
class TrialSite:
    """One object she could try, resolved from authored content."""
    kind: str            # door | lever | sign | other
    map: str
    x: int
    y: int
    name: str
    arch: str = ""
    obj_type: int = 0
    connected: str = ""
    exp: int = 0
    scripted: bool = False
    read_limit: int = 0
    locked: bool = False      # a lock id (slaying): a key opens it
    cross_map: bool = False   # path_repelled: its connection reaches tiled maps
    targets: tuple[Target, ...] = ()
    difficulty: int = 0
    resident_level: int = 0   # the highest hostile monster level on its map
    gate_arch: bool = False   # a door drawn as a gate (AuthoredSource's kind)
    map_scripted: bool = False  # its map has a map event object

    @property
    def source_key(self) -> str:
        """The observations' key of this object (observations.AuthoredSource)."""
        prefix = {"door": "gate" if self.gate_arch else "door"}.get(self.kind, self.kind)
        return f"{prefix}:{self.map}:{self.x},{self.y}"

    @property
    def subject(self) -> str:
        return f"lock:{self.map}:{self.x},{self.y}"

    @property
    def changes_world(self) -> bool:
        """A lever or any other object that toggles a gate or door (4.4.3)."""
        return self.kind in ("lever", "other")


@dataclass(frozen=True, slots=True)
class Resolution:
    """What 4.4.1 says about a site: the action, and why it is refused."""
    action: str                  # bump | apply | examine | none
    refusal: str = ""            # "" when allowed
    forbidden: bool = False      # the lock is marked forbidden

    @property
    def allowed(self) -> bool:
        return not self.refusal


# ---------------------------------------------------------------------------
# Content resolution (4.4.1)


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def collect_sites(source: str, node: Any, objects: Sequence[tuple[dict, dict | None]],
                  archetypes: Mapping[str, dict], attr: Callable[..., Any]) -> list[TrialSite]:
    """The trial sites of one parsed map (WorldGraph.build calls it with the
    map's flattened objects and the archetypes): every root object of
    ``KINDS``, with the objects sharing its connection as targets."""
    def get(obj: dict, key: str) -> Any:
        base = archetypes.get(obj["arch"], {}).get("attrs", {})
        return attr(obj["attrs"], key, base.get(key))

    def placed(obj: dict, parent: dict | None) -> tuple[int, int]:
        x, y = attr(obj["attrs"], "x"), attr(obj["attrs"], "y")
        if parent is not None:
            x = attr(parent["attrs"], "x") if x is None else x
            y = attr(parent["attrs"], "y") if y is None else y
        return _int(x), _int(y)

    def scripted(obj: dict) -> bool:
        return any(_int(get(child, "type")) == EVENT_OBJECT or child["arch"] == "event_obj"
                   for child in obj["children"])

    roots = [obj for obj, parent in objects if parent is None]
    resident = 0
    for obj, parent in objects:
        if get(obj, "monster") != "1":
            continue
        peaceful = (get(obj, "unaggressive") == "1" or get(obj, "friendly") == "1" or
                    get(obj, "no_attack") == "1" or get(obj, "invulnerable") == "1")
        if not peaceful:
            resident = max(resident, _int(get(obj, "level")))
    by_connection: dict[str, list[dict]] = {}
    for obj in roots:
        connected = str(get(obj, "connected") or "").strip()
        if connected and connected != "0":
            by_connection.setdefault(connected, []).append(obj)
    difficulty = _int(getattr(node, "difficulty", 0))
    map_scripted = any(_int(get(obj, "type")) == MAP_EVENT_OBJ for obj in roots)
    sites: list[TrialSite] = []
    for obj in roots:
        obj_type = _int(get(obj, "type"))
        name = str(get(obj, "name") or obj["arch"].replace("_", " "))
        x, y = placed(obj, None)
        connected = str(get(obj, "connected") or "").strip()
        if connected == "0":
            connected = ""
        own_script = scripted(obj)
        if obj_type == DOOR:
            if not get(obj, "slaying"):
                continue
            kind = "door"
        elif obj_type == HANDLE:
            kind = "lever"
        elif obj_type == SIGN:
            if "magic_mouth" in obj["arch"] or get(obj, "sys_object") == "1":
                continue
            kind = "sign"
        elif obj_type not in NOT_APPLIED and (connected or own_script) and \
                get(obj, "monster") != "1" and obj_type not in (c.TYPE_BOOK, c.TYPE_CONTAINER):
            kind = "other"
        else:
            continue
        targets = tuple(
            Target(_int(get(other, "type")), other["arch"], *placed(other, None),
                   scripted=scripted(other),
                   plain=not scripted(other) and not _int(get(other, "food")),
                   one_shot=_int(get(other, "type")) == HANDLE and _int(get(other, "exp")) == -1)
            for other in by_connection.get(connected, ()) if other is not obj
        ) if connected else ()
        sites.append(TrialSite(
            kind, source, x, y, name, obj["arch"], obj_type, connected,
            _int(get(obj, "exp")), own_script, _int(get(obj, "food")) if obj_type == SIGN else 0,
            bool(get(obj, "slaying")), bool(_int(get(obj, "path_repelled"))), targets,
            difficulty, resident, "gate" in obj["arch"].casefold(), map_scripted))
    return sites


def resolve(site: TrialSite, level: int) -> Resolution:
    """4.4.1 for one site at her level: the action and every refusal,
    targets first (so the Altar of Loki is refused for its spawn points)."""
    if site.map_scripted:
        return Resolution({"door": "bump", "sign": "apply", "lever": "apply"}.get(
            site.kind, "examine"), "map event script", True)
    if site.kind == "door":
        return Resolution("bump")
    forbidden: list[str] = []
    if site.kind == "sign":
        if site.scripted:
            forbidden.append("scripted sign")
        if site.read_limit:
            forbidden.append("sign with a read limit")
        return Resolution("apply", "; ".join(forbidden), bool(forbidden))
    action = "apply" if site.kind == "lever" else "examine"
    refused_types = sorted({(target.obj_type, target.arch) for target in site.targets
                            if target.obj_type not in ALLOWED_TARGETS})
    if refused_types:
        forbidden.append("drives refused targets (" + ", ".join(
            f"{arch} type {obj_type}" for obj_type, arch in refused_types) + ")")
    scripted = sorted({target.arch for target in site.targets
                       if target.obj_type in ALLOWED_TARGETS and target.scripted})
    if scripted:
        forbidden.append("drives scripted " + ", ".join(scripted))
    limited = sorted({target.arch for target in site.targets
                      if target.obj_type == SIGN and not target.scripted and not target.plain})
    if limited:
        forbidden.append("drives a sign with a read limit (" + ", ".join(limited) + ")")
    if any(target.one_shot for target in site.targets):
        forbidden.append("drives a one-shot handle")
    if site.scripted:
        forbidden.append("event script")
    if site.kind == "lever" and site.exp == -1:
        forbidden.append("one-shot lever")
    if site.cross_map:
        forbidden.append("connection reaches tiled maps")
    if site.kind == "other" and not site.targets and not site.scripted:
        # No connection to resolve and no script: nothing she can say it
        # does, so nothing to try.
        forbidden.append("no resolvable effect")
    if forbidden:
        return Resolution(action, "; ".join(forbidden), True)
    # Not forbidden: these change as she levels.
    if site.difficulty > level:
        return Resolution(action, f"map difficulty {site.difficulty} above her level")
    if site.resident_level > level:
        return Resolution(action, f"a resident of level {site.resident_level} above her level")
    return Resolution(action)


def states_only_safe_effect(texts: Iterable[str]) -> bool:
    """Whether her readings positively state that the object's only effect
    is opening or closing a gate or door, or showing text (4.4.2): one text
    says so and none names any other effect."""
    texts = [str(text) for text in texts if str(text or "").strip()]
    return any(_SAFE_EFFECT.search(text) for text in texts) and \
        not any(_OTHER_EFFECT.search(text) for text in texts)


# ---------------------------------------------------------------------------
# Ranking: the facts she holds order the candidates (F17's hook)

# A deterministic fact counts its confidence (twice when confirmed); an
# LLM fact (parser "llm/...", confidence at most 0.5) counts
# LLM_WEIGHT_SCALE of its confidence, and all of a site's LLM facts
# together at most LLM_WEIGHT_CAP: enough to break a tie, less than any
# deterministic fact a parser stores (facts.py's lowest confidence is 0.3).
LLM_WEIGHT_SCALE = 0.2
LLM_WEIGHT_CAP = 0.1
LLM_CONFIDENCE_CAP = 0.5


def is_llm_fact(fact: Mapping[str, Any]) -> bool:
    """A fact from an LLM interpreter (4.3.3): a hypothesis only."""
    return facts_module.is_hypothesis(dict(fact))


def fact_subjects(site: TrialSite) -> frozenset[str]:
    """The fact subjects that are about this site."""
    point = f"{site.map}:{site.x},{site.y}"
    return frozenset({site.source_key, site.subject, f"lever-opens:{point}",
                      f"{site.kind}:{point}", f"door:{point}", f"gate:{point}"})


def site_score(site: TrialSite, facts: Iterable[Mapping[str, Any]]) -> tuple[float, float]:
    """The site's (deterministic, LLM) weights from the facts about it.
    Refuted and expired facts weigh nothing."""
    subjects = fact_subjects(site)
    name = site.name.casefold().strip()
    deterministic = llm = 0.0
    for fact in facts:
        if str(fact.get("status") or "candidate") in ("refuted", "expired"):
            continue
        subject = str(fact.get("subject") or "")
        value = str(fact.get("value") or "").casefold()
        if subject not in subjects and not (name and value and name in value):
            continue
        try:
            confidence = max(0.0, min(1.0, float(fact.get("confidence") or 0.0)))
        except (TypeError, ValueError):
            continue
        if is_llm_fact(fact):
            llm += min(confidence, LLM_CONFIDENCE_CAP) * LLM_WEIGHT_SCALE
        else:
            deterministic += confidence * (2.0 if fact.get("status") == "confirmed" else 1.0)
    return deterministic, min(llm, LLM_WEIGHT_CAP)


def rank_candidates(sites: Sequence[TrialSite], facts: Iterable[Mapping[str, Any]] = (), *,
                    origin: tuple[int, int] | None = None) -> list[TrialSite]:
    """The order to try ``sites`` in: a permutation of them, never fewer.

    ``facts`` are fact rows (BotMemory.facts, facts.Fact.row(), F17's
    ``parser = "llm/<model>/<prompt>"`` rows): their weight (site_score),
    highest first, then the nearest to ``origin``, then the subject. An LLM
    fact adds at most LLM_WEIGHT_CAP, so it reorders sites of nearly equal
    deterministic weight and never removes or admits one: whether a site is
    tried is resolve, preconditions and states_only_safe_effect alone,
    which take no facts."""
    facts = list(facts)

    def key(site: TrialSite) -> tuple:
        deterministic, llm = site_score(site, facts)
        distance = (max(abs(site.x - origin[0]), abs(site.y - origin[1]))
                    if origin is not None else 0)
        return (-(deterministic + llm), distance, site.subject)

    return sorted(sites, key=key)


# ---------------------------------------------------------------------------
# The shared daily budget (ROUTING 4.6's probe limits)


def utc_day(at: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(at))


@dataclass(slots=True)
class ProbeBudget:
    """PROBES_PER_DAY trials and probes a UTC day, once a subject a day,
    stopped for the day by the first failure. Stored in her memory as
    ``BUDGET_KIND``; ROUTING P10's probes spend from the same counter."""
    day: str = ""
    used: int = 0
    subjects: list[str] = field(default_factory=list)
    stopped: str = ""

    @classmethod
    def load(cls, value: Any, now: float) -> "ProbeBudget":
        today = utc_day(now)
        if not isinstance(value, dict) or value.get("day") != today:
            return cls(today)
        subjects = [str(s) for s in value.get("subjects") or [] if isinstance(s, str)]
        return cls(today, max(0, _int(value.get("used"))), subjects[:64],
                   str(value.get("stopped") or ""))

    def value(self) -> dict[str, Any]:
        return {"day": self.day, "used": self.used, "subjects": self.subjects[-64:],
                "stopped": self.stopped}

    def refusal(self, subject: str) -> str:
        if self.stopped:
            return f"the day's trials stopped: {self.stopped}"
        if self.used >= PROBES_PER_DAY:
            return f"{PROBES_PER_DAY} trials today"
        if subject in self.subjects:
            return "tried today"
        return ""

    def spend(self, subject: str) -> None:
        self.used += 1
        if subject not in self.subjects:
            self.subjects.append(subject)

    def stop(self, reason: str) -> None:
        self.stopped = self.stopped or reason


def load_budget(memory: Any, character: str, now: float) -> ProbeBudget | None:
    """Her budget for today, or None when her memory cannot be read now
    (then no trial starts)."""
    try:
        return ProbeBudget.load(memory.load(character, BUDGET_KIND, {},
                                            timeout=BUDGET_SAVE_TIMEOUT), now)
    except (sqlite3.Error, OSError, ValueError) as error:
        log.warning("probe budget unreadable: %s", error)
        return None


def save_budget(memory: Any, character: str, budget: ProbeBudget) -> bool:
    try:
        memory.save(character, BUDGET_KIND, budget.value(), timeout=BUDGET_SAVE_TIMEOUT)
        return True
    except (sqlite3.Error, OSError, ValueError) as error:
        log.warning("probe budget not saved: %s", error)
        return False


# ---------------------------------------------------------------------------
# Preconditions (4.4.3)


@dataclass(slots=True)
class TrialContext:
    """What 4.4.3 reads, snapshotted from her client (``context``)."""
    level: int = 1
    hp: int = 0
    maxhp: int = 1
    sp: int = 0
    maxsp: int = 0
    food: int | None = None       # None: food no longer drains
    recall_ready: bool = False
    hostile_near: bool = False
    unseen_contact: bool = False
    players_in_view: int = 0
    map_danger: float | None = None
    cell_danger: float | None = None
    owner_blocked: bool = False
    housing: bool = False
    shop: bool = False
    budget: ProbeBudget | None = None
    lock_state: str = "unknown"
    last_attempt: float = 0.0
    attempts: int = 0
    now: float = 0.0


def preconditions(site: TrialSite, ctx: TrialContext) -> list[str]:
    """Every 4.4.3 precondition the site fails now; empty when all hold.
    ``/who`` is asked by the trial itself, right before a lever."""
    failed: list[str] = []
    if ctx.hp < ctx.maxhp or ctx.sp < ctx.maxsp:
        failed.append("not at full HP and SP")
    if ctx.map_danger is None or ctx.cell_danger is None:
        failed.append("learned danger unknown")
    elif max(ctx.map_danger, ctx.cell_danger) >= PROBE_MAX_DANGER_SECONDS:
        failed.append("learned danger at or above the probe limit")
    budget = ctx.budget
    if budget is None:
        failed.append("probe budget unreadable")
    else:
        reason = budget.refusal(site.subject)
        if reason:
            failed.append(reason)
    if ctx.hostile_near:
        failed.append("a hostile within its join radius")
    if ctx.unseen_contact:
        failed.append("a hit in the last 10 s")
    if ctx.food is not None and ctx.food <= HUNGRY_FOOD:
        failed.append("hungry")
    if not ctx.recall_ready:
        failed.append("no ready recall source")
    if ctx.owner_blocked:
        failed.append("owner block")
    if ctx.players_in_view:
        failed.append("another player in view")
    if ctx.housing:
        failed.append("player housing")
    if ctx.shop and site.kind == "door":
        failed.append("a shop's door")
    if ctx.lock_state in SETTLED and ctx.now - ctx.last_attempt < RETRY_SECONDS:
        failed.append(f"{ctx.lock_state} within 7 days")
    elif (site.kind == "sign" and ctx.attempts and
            ctx.now - ctx.last_attempt < RETRY_SECONDS):
        failed.append("read within 7 days")
    return failed


def _peaceful(client: Any, obj: Any, node: Any) -> bool:
    identities = getattr(node, "peaceful_identities", None) or ()
    name = re.sub(r"\.\d+$", "", str(getattr(obj, "name", "")).casefold().strip()
                  .replace("_", " "))
    return bool(name) and name in identities


def hostile_near(client: Any, site: TrialSite, node: Any = None) -> bool:
    """A non-peaceful creature in view within its join radius of her or of
    the object (a player counts in players_in_view instead)."""
    from .observations import is_player
    m = client.state.map
    cx, cy = m.width // 2, m.height // 2
    ox, oy = cx + site.x - m.world_x, cy + site.y - m.world_y
    own = str(client.state.player_name or "")
    content = getattr(client, "authored_content", None)
    for x, y, obj in m.targets(friendly=False):
        if is_player(obj, own, content) or _peaceful(client, obj, node):
            continue
        name = str(getattr(obj, "name", "")).casefold()
        radius = RANGED_JOIN_RADIUS if any(
            marker in name for marker in ("archer", "bowman", "slinger", "mage")) else JOIN_RADIUS
        if max(abs(x - cx), abs(y - cy)) <= radius or max(abs(x - ox), abs(y - oy)) <= radius:
            return True
    return False


def context(client: Any, site: TrialSite, *, budget: ProbeBudget | None,
            lock: Mapping[str, Any] | None, now: float) -> TrialContext:
    """Her state for ``preconditions``, read from her client."""
    from . import route_blocks, route_costs, route_events
    from .hunger import food_obsolete
    from .observations import players_in_view
    from .tasks import FarmTask, unresolved_hostile_contact
    stats = client.state.stats
    graph = getattr(client, "world_graph", None)
    node = (getattr(graph, "nodes", {}) or {}).get(site.map)
    m = client.state.map
    try:
        view = route_costs.learned_model(client).view(now, route_costs.current_kit(client))
        map_danger = view.map_danger(m.path)
        cell_danger = max(view.cells.get(route_events.cell_subject(m.path, m.world_x,
                                                                   m.world_y), 0.0),
                          view.cells.get(route_events.cell_subject(site.map, site.x,
                                                                   site.y), 0.0))
    except Exception as error:
        log.warning("lock trial: learned danger unavailable: %s", error)
        map_danger = cell_danger = None
    try:
        blocked = route_blocks.map_subject(m.path) in route_blocks.active_subjects(client) or \
            route_blocks.map_subject(site.map) in route_blocks.active_subjects(client)
    except Exception:
        blocked = True
    region = str(getattr(node, "region", "") or m.region or "").casefold()
    path = site.map.casefold()
    return TrialContext(
        level=_int(stats.get("level"), 1),
        hp=_int(stats.get("hp")), maxhp=max(1, _int(stats.get("maxhp"), 1)),
        sp=_int(stats.get("sp")), maxsp=_int(stats.get("maxsp")),
        food=None if food_obsolete(client) else _int(stats.get("food")),
        recall_ready=bool(FarmTask.emergency_recall_candidates(client)),
        hostile_near=hostile_near(client, site, node),
        unseen_contact=unresolved_hostile_contact(client, UNSEEN_CONTACT_SECONDS),
        players_in_view=len(players_in_view(client.state,
                                            getattr(client, "authored_content", None))),
        map_danger=map_danger, cell_danger=cell_danger, owner_blocked=blocked,
        housing=any(word in path or word in region for word in ("apartment", "house")),
        shop=bool(getattr(node, "shop", False)),
        budget=budget,
        lock_state=str((lock or {}).get("state") or "unknown"),
        last_attempt=float((lock or {}).get("last_attempt") or 0.0),
        attempts=_int((lock or {}).get("attempts")),
        now=now)


# ---------------------------------------------------------------------------
# Offers (navigation and farming) and shadow decisions


def enabled(client: Any) -> bool:
    """The owner's try_locks flag (default off)."""
    return bool(getattr(getattr(client, "config", None), "try_locks", False))


def sites_near(client: Any, radius: int = OFFER_RADIUS) -> list[TrialSite]:
    graph = getattr(client, "world_graph", None)
    m = client.state.map
    by_map = getattr(graph, "trial_sites", None)
    if not isinstance(by_map, dict):
        return []
    sites = by_map.get(m.path, ())
    return [site for site in sites
            if max(abs(site.x - m.world_x), abs(site.y - m.world_y)) <= radius]


@dataclass(slots=True)
class Decision:
    site: TrialSite
    resolution: Resolution
    failed: list[str]
    lock: dict[str, Any] | None

    @property
    def allowed(self) -> bool:
        return self.resolution.allowed and not self.failed

    def detail(self) -> str:
        site = self.site
        what = {"bump": "bump", "apply": "apply", "examine": "examine, then apply only "
                "if it states its only effect is a gate, door or text"}[self.resolution.action]
        reasons = ([self.resolution.refusal] if self.resolution.refusal else []) + self.failed
        verdict = "would try" if not reasons else "would not: " + "; ".join(reasons)
        extra = " (and /who must show her alone)" if site.changes_world and not reasons else ""
        return (f"{site.kind} {site.name!r} at {site.map} {site.x},{site.y}: "
                f"{what}; {verdict}{extra}")


@dataclass(slots=True)
class PendingRestore:
    """A lever she pulled and could not put back at once: a threat came, or
    the connection was lost."""
    site: TrialSite
    reason: str
    # Its square's map layers before the pull and after it: what tells her
    # whether it is still pulled (a restarted server has reset it).
    before: dict[int, tuple]
    after: dict[int, tuple]
    since: float = field(default_factory=lambda: time.monotonic())
    next_at: float = float("-inf")

    def pulled(self, now: Mapping[int, tuple]) -> bool | None:
        """Whether the lever still shows as pulled; None when she cannot
        tell."""
        changed = [layer for layer in {*self.before, *self.after}
                   if self.before.get(layer) != self.after.get(layer)]
        if not self.before or not self.after or not changed or not now:
            return None
        if all(now.get(layer) == self.after.get(layer) for layer in changed):
            return True
        if all(now.get(layer) == self.before.get(layer) for layer in changed):
            return False
        return None


class LockTrialOffers:
    """Her offers and shadow decisions (one per client): what navigation
    and farming offer between ticks, and the trial the engine runs."""

    def __init__(self) -> None:
        self.offered_at = 0.0
        self.offered_by = ""
        self.square: tuple[str, int, int] | None = None
        self.decisions: list[Decision] = []
        self.shadowed: set[tuple[str, str, str]] = set()
        self.task: "LockTrialTask | None" = None
        self.refused_logged: set[tuple[str, str]] = set()
        # Subjects a trial ended on today (UTC day): not offered again that
        # day, whatever the trial wrote, so a refusal inside a trial (/who,
        # an unreachable square, no answer) never makes her try again at once.
        self.ended: dict[str, str] = {}
        # Her memory as last read for one map (MEMORY_REFRESH_SECONDS):
        # (map, monotonic, budget, lock rows by key, facts).
        self.cache: tuple[str, float, Any, dict[str, dict[str, Any]],
                          list[dict[str, Any]]] | None = None
        # The lever she still has to put back, if any.
        self.restore: PendingRestore | None = None
        # The UTC day and the seconds that trials which tried nothing took.
        self.fruitless: tuple[str, float] = ("", 0.0)
        # When autoplay last said that she is on a quest trip.
        self.quest_trip_at = float("-inf")
        # Trials the engine has run: a walk that sees it change restarts its
        # stall timers (NavigateTask._resume_after_trial).
        self.runs = 0


def offers(client: Any) -> LockTrialOffers:
    found = getattr(client, "_lock_trial_offers", None)
    if found is None:
        found = LockTrialOffers()
        try:
            client._lock_trial_offers = found
        except AttributeError:
            pass
    return found


def _memory(client: Any) -> Any:
    store = getattr(client, "_memory_store", None)
    return store() if callable(store) else None


def _character(client: Any) -> str:
    return str(getattr(client, "_memory_character", "") or client.state.player_name or "")


def _remembered(client: Any, now: float) -> tuple[ProbeBudget | None, dict[str, dict[str, Any]],
                                                  list[dict[str, Any]]]:
    """Her budget, the lock rows of her map's sites and (with try_locks on,
    the only time they order anything) her facts: read at most every
    MEMORY_REFRESH_SECONDS a map. An unreadable memory gives no budget, so
    no trial starts."""
    state = offers(client)
    path = client.state.map.path
    cached = state.cache
    if cached is not None and cached[0] == path and \
            time.monotonic() - cached[1] < MEMORY_REFRESH_SECONDS and \
            (cached[2] is None or cached[2].day == utc_day(now)):
        return cached[2], cached[3], cached[4]
    memory = _memory(client)
    character = _character(client)
    budget = None
    locks: dict[str, dict[str, Any]] = {}
    facts: list[dict[str, Any]] = []
    if memory is not None and character:
        budget = load_budget(memory, character, now)
        graph = getattr(client, "world_graph", None)
        keys = [site.source_key for site in (getattr(graph, "trial_sites", {}) or {})
                .get(path, ())]
        try:
            locks = {row["source_key"]: row for row in memory.locks(
                character, keys=keys, limit=1000, timeout=BUDGET_SAVE_TIMEOUT)} if keys else {}
            if enabled(client):
                # Deterministic facts, and the interpreter's hypotheses
                # (F17), which BotMemory.facts leaves out: both only order
                # candidates (rank_candidates).
                facts = [*memory.facts(character, limit=500, timeout=BUDGET_SAVE_TIMEOUT),
                         *memory.hypotheses(character, limit=500,
                                            timeout=BUDGET_SAVE_TIMEOUT)]
        except (sqlite3.Error, OSError, AttributeError) as error:
            log.warning("lock trial: memory unavailable: %s", error)
            budget = None
    state.cache = (path, time.monotonic(), budget, locks, facts)
    return budget, locks, facts


def forget(client: Any) -> None:
    """Her own write changed her memory: read it again on the next offer."""
    offers(client).cache = None


def decide(client: Any, sites: Sequence[TrialSite], now: float) -> list[Decision]:
    """Each site's decision, in rank_candidates order."""
    budget, locks, facts = _remembered(client, now)
    m = client.state.map
    level = _int(client.state.stats.get("level"), 1)
    decisions = []
    for site in rank_candidates(sites, facts, origin=(m.world_x, m.world_y)):
        lock = locks.get(site.source_key)
        resolution = resolve(site, level)
        failed = preconditions(site, context(client, site, budget=budget, lock=lock, now=now))
        if resolution.allowed and not failed and stand_path(client, site) is None:
            # Beside her as the crow flies, but behind a wall or a door.
            failed = [f"no way to it within {REACH_STEPS} steps"]
        decisions.append(Decision(site, resolution, failed, lock))
    return decisions


def offer(client: Any, host: str) -> None:
    """A trip (``navigation``) or farm (``farming``) offers the objects in
    reach: on a new square, each is decided; with try_locks off each
    decision is a lock-trial-shadow record (one a subject and verdict a
    day), with it on the first allowed one becomes the engine's
    LockTrialTask. Never raises."""
    try:
        _offer(client, host)
    except Exception:
        log.exception("lock trial offer failed")


def _offer(client: Any, host: str) -> None:
    state = offers(client)
    m = client.state.map
    square = (m.path, m.world_x, m.world_y)
    now = time.time()
    if state.task is not None and state.task.status == TaskStatus.READY and \
            time.monotonic() - state.task.created_at > OFFER_SECONDS:
        # Offered by a trip the engine did not run (idle survival's): stale.
        state.task = None
    state.offered_at, state.offered_by = time.monotonic(), host
    if state.restore is not None and state.task is None:
        _offer_restore(client, state)
    if square == state.square or state.task is not None or state.restore is not None:
        return
    state.square = square
    day = utc_day(now)
    sites = [site for site in sites_near(client) if state.ended.get(site.subject) != day]
    if not sites:
        state.decisions = []
        return
    state.decisions = decide(client, sites, now)
    on = enabled(client)
    if len(state.shadowed) > SHADOW_KEYS_LIMIT:
        state.shadowed.clear()
    for decision in state.decisions:
        if decision.lock is not None and decision.lock.get("state") in SETTLED and \
                now - float(decision.lock.get("last_attempt") or 0.0) < RETRY_SECONDS:
            continue
        if not on:
            key = (decision.site.subject, day, decision.detail())
            if key not in state.shadowed:
                state.shadowed.add(key)
                record = getattr(client, "record_action", None)
                if record is not None:
                    record("lock-trial-shadow", decision.detail())
        if not decision.resolution.allowed:
            refuse(client, decision.site, decision.resolution, now)
    if not on:
        return
    if state.fruitless[0] == day and state.fruitless[1] >= FRUITLESS_SECONDS:
        return
    # A lever's watch takes too long for a quest trip: she tries it when she
    # farms or explores there.
    quest = time.monotonic() - state.quest_trip_at < QUEST_TRIP_SECONDS
    chosen = next((decision for decision in state.decisions if decision.allowed and
                   not (quest and decision.site.changes_world)), None)
    if chosen is not None:
        state.task = LockTrialTask(chosen.site, chosen.resolution, chosen.lock)


def quest_trip(client: Any) -> None:
    """A trip's word, each tick, that a lever's watch would hold it up:
    autoplay's quest and key trips, and the owner's Go here."""
    offers(client).quest_trip_at = time.monotonic()


def _restore_reasons(client: Any, site: TrialSite) -> list[str]:
    """Why she does not put ``site``'s lever back now. The budget, the
    7-day rule and full health are the first pull's business."""
    if client.state.map.path != site.map:
        return ["left the map"]
    ctx = context(client, site, budget=None, lock=None, now=time.time())
    reasons = []
    if ctx.hostile_near or ctx.unseen_contact:
        reasons.append("a threat arrived")
    if ctx.players_in_view:
        reasons.append("another player in view")
    if ctx.owner_blocked:
        reasons.append("owner block")
    if ctx.hp * 2 < ctx.maxhp:
        reasons.append("hurt")
    return reasons


def _offer_restore(client: Any, state: LockTrialOffers) -> None:
    """Put the lever she left pulled back once it is safe and near, or
    record that she could not."""
    left = state.restore
    now = time.monotonic()
    if now - left.since > RESTORE_SECONDS or not enabled(client):
        _unrestored(client, left.site, left.reason)
        return
    if now < left.next_at:
        return
    left.next_at = now + 1.0  # the next look; a try that starts sets its own
    if _restore_reasons(client, left.site) or \
            stand_path(client, left.site, RESTORE_STEPS) is None:
        return
    state.task = LockTrialTask(left.site, Resolution("apply"), restoring=left)


def _unrestored(client: Any, site: TrialSite, reason: str) -> None:
    """She cannot put this lever back: recorded, and no longer tried."""
    offers(client).restore = None
    record = getattr(client, "record_action", None)
    if record is not None:
        record("lock-trial-unrestored", f"{site.subject}: {reason}")


def refuse(client: Any, site: TrialSite, resolution: Resolution, now: float) -> None:
    """A 4.4.1 refusal: the lock row (forbidden when it says so) and the
    refusal metric, once a subject a process."""
    state = offers(client)
    key = (site.subject, resolution.refusal)
    if key in state.refused_logged:
        return
    state.refused_logged.add(key)
    metrics = getattr(client, "metrics", None)
    if metrics is not None and hasattr(metrics, "lock_trial_refused"):
        metrics.lock_trial_refused(_reason_label(resolution.refusal))
    memory = _memory(client)
    character = _character(client)
    if memory is None or not character:
        return
    try:
        memory.upsert_lock(character, {
            "source_key": site.source_key, "kind": site.kind, "at": now,
            "state": "forbidden" if resolution.forbidden else None,
            "hypotheses_json": json.dumps({"refusal": resolution.refusal})})
    except (sqlite3.Error, OSError) as error:
        log.warning("lock row not saved: %s", error)


_REASON_LABELS = {"scripted sign": "script", "event script": "script",
                  "map event script": "script", "drives a one-shot handle": "one-shot",
                  "one-shot lever": "one-shot", "sign with a read limit": "read-limit",
                  "no resolvable effect": "unresolved",
                  "connection reaches tiled maps": "cross-map"}


def _reason_label(reason: str) -> str:
    """A bounded metric label for a 4.4.1 refusal (its first reason)."""
    reason = reason.split("; ", 1)[0]
    if reason in _REASON_LABELS:
        return _REASON_LABELS[reason]
    if reason.startswith("drives"):
        return "target"
    return "level" if "level" in reason else "other"


def pending(client: Any) -> "LockTrialTask | None":
    """The trial the engine should run now: offered by a trip or farm in
    the last OFFER_SECONDS, with try_locks on."""
    state = offers(client)
    if state.task is None:
        return None
    if not enabled(client):
        abandon(client, "try_locks turned off")
        return None
    if state.task.status == TaskStatus.READY and \
            time.monotonic() - state.offered_at > OFFER_SECONDS:
        state.task = None
        return None
    return state.task


def finished(client: Any) -> None:
    """The engine's trial ended: its subject is done for today, and offers
    start again on her next square."""
    state = offers(client)
    task = state.task
    if task is not None:
        day = utc_day(time.time())
        if not task.tried and task.restoring is None:
            spent = state.fruitless[1] if state.fruitless[0] == day else 0.0
            state.fruitless = (day, spent + time.monotonic() - task.created_at)
        state.runs += 1
        state.ended[task.site.subject] = day
        if len(state.ended) > SHADOW_KEYS_LIMIT:
            state.ended.clear()
    state.task = None
    state.cache = None


def disconnected(client: Any) -> None:
    """She is not playing (TaskEngine._step): the trial under way is
    dropped, never resumed after the login. A lever it left pulled is put
    back then, if it still is."""
    if offers(client).task is not None:
        abandon(client, CONNECTION_LOST)


def abandon(client: Any, reason: str) -> None:
    """A trial dropped before it ended (a Stop, a new task, the flag off):
    a lever pulled and not restored is recorded as lock-trial-unrestored,
    unless she plays on: only the connection was lost, or another task took
    over (PendingRestore)."""
    state = offers(client)
    plays_on = reason in (CONNECTION_LOST, TASK_REPLACED)
    task = state.task
    if task is not None and task.status == TaskStatus.READY:
        # Offered and never started: nothing was tried, so it may be
        # offered again today.
        state.task = None
        state.cache = None
        if state.restore is not None and not plays_on:
            _unrestored(client, state.restore.site, reason)
        return
    harm = task.unseen_harm(client, reason) if task is not None and plays_on else ""
    if harm:
        # It came since her last look: never pulled again, not even back.
        task.forbid(client, harm)
        task.fail(harm)
    elif task is not None and task.status == TaskStatus.RUNNING and task.left_pulled:
        if plays_on:
            task.leave_pulled(client, reason)
        else:
            task.unrestored_logged = True
            _unrestored(client, task.site, reason)
        task.fail(reason)
    elif task is not None and task.restoring is not None and (
            not plays_on or state.restore is None) and \
            not task.unrestored_logged:
        # Dropped for good, or in the middle of the pull back.
        _unrestored(client, task.site, reason)
    elif task is None and state.restore is not None and not plays_on:
        _unrestored(client, state.restore.site, reason)
    finished(client)


# ---------------------------------------------------------------------------
# The trial


def _messages(client: Any, position: int) -> list[str]:
    return [str(entry[3]).strip() for entry in client.state.messages_since(position)
            if len(entry) > 3]


def _view(client: Any, x: int, y: int) -> tuple[int, int]:
    m = client.state.map
    return m.width // 2 + x - m.world_x, m.height // 2 + y - m.world_y


def _stands(client: Any, site: TrialSite, node: Any) -> list[tuple[int, int]]:
    """Where she could stand for the trial: beside a door (not diagonally,
    on a walkable square), on any other object."""
    if site.kind != "door":
        return [(site.x, site.y)]
    return [point for point in ((site.x + dx, site.y + dy)
                                for dx, dy in ((0, 1), (0, -1), (1, 0), (-1, 0)))
            if node.walkable(*point)]


def stand_path(client: Any, site: TrialSite, limit: int = REACH_STEPS,
               ) -> list[tuple[int, int]] | None:
    """Her shortest way by the authored map to a square for the trial, from
    her own square to that one; None when there is none of at most ``limit``
    steps that ends in her view."""
    graph = getattr(client, "world_graph", None)
    node = (getattr(graph, "nodes", {}) or {}).get(site.map)
    m = client.state.map
    if node is None or m.path != site.map:
        return None
    here = (m.world_x, m.world_y)
    ways = []
    for stand in _stands(client, site, node):
        if abs(stand[0] - here[0]) > m.width // 2 or abs(stand[1] - here[1]) > m.height // 2:
            continue
        way = [here] if stand == here else graph.local_path(site.map, here, stand)
        if way and len(way) - 1 <= limit:
            ways.append(way)
    return min(ways, key=lambda way: (len(way), way[-1]), default=None)


def _layers(client: Any, x: int, y: int) -> dict[int, tuple]:
    """What each map layer of a square shows, creatures left out."""
    tile = client.state.map.tiles.get(_view(client, x, y))
    return {} if tile is None else {
        layer: (obj.face, obj.animation, obj.direction)
        for layer, obj in tile.objects.items() if not obj.target_id}


def _tile_signature(client: Any, x: int, y: int) -> tuple:
    tile = client.state.map.tiles.get(_view(client, x, y))
    if tile is None:
        return ()
    # A creature (it has a target id) walking over the square is not the
    # square changing.
    return tuple(sorted((layer, obj.face, obj.animation, obj.direction)
                        for layer, obj in tile.objects.items() if not obj.target_id))


class LockTrialTask(BotTask):
    """One trial of one site (module docstring), run by the task engine
    between two ticks of the trip or farm that offered it. Every step
    checks again; any doubt ends it without touching the object."""

    def __init__(self, site: TrialSite, resolution: Resolution,
                 lock: Mapping[str, Any] | None = None, *,
                 restoring: PendingRestore | None = None):
        super().__init__(f"lock-{'restore' if restoring else 'trial'}:"
                         f"{site.kind}:{site.map}:{site.x},{site.y}")
        # Only putting back a lever that an earlier trial left pulled.
        self.restoring = restoring
        # Whether she did something to the object (its budget is spent).
        self.tried = False
        self.stand: tuple[int, int] | None = None
        self.site = site
        self.resolution = resolution
        self.lock = dict(lock or {})
        self.phase = "settle"
        self.phase_at = 0.0
        self.position = 0
        self.outcome = ""
        self.texts: list[str] = []
        self.before: dict[str, Any] = {}
        self.effects: dict[str, Any] = {}
        self.restored = False
        self.unrestored_logged = False
        self.budget: ProbeBudget | None = None
        self.retreat = False
        self.created_at = time.monotonic()

    # Helpers.

    def _now(self) -> float:
        return time.monotonic()

    def _enter(self, phase: str, client: Any) -> None:
        self.phase, self.phase_at = phase, self._now()
        self.position = client.state.message_count

    def _elapsed(self) -> float:
        return self._now() - self.phase_at

    def _record(self, client: Any, action: str, detail: str) -> None:
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder(action, detail)

    @property
    def left_pulled(self) -> bool:
        """Whether she has pulled a lever that does not reset itself and
        has not put it back."""
        return (self.phase in ("watch", "restore") and self.restoring is None and
                self.site.exp == 0 and not self.restored and not self.unrestored_logged)

    def leave_pulled(self, client: Any, reason: str) -> None:
        """Leave the lever as it is for now: offered again as a restore once
        it is safe (_offer_restore)."""
        self.unrestored_logged = True
        offers(client).restore = PendingRestore(
            self.site, reason, self.before.get("lever", {}), self.before.get("pulled", {}))
        self._record(client, "lock-trial-restore-later", f"{self.site.subject}: {reason}")

    def _end(self, client: Any, reason: str = "", *, failed: bool = False) -> None:
        if failed:
            self.fail(reason)
        else:
            self.complete()
        finished(client)

    def _context(self, client: Any) -> TrialContext:
        memory = _memory(client)
        character = _character(client)
        self.budget = load_budget(memory, character, time.time()) \
            if memory is not None and character else None
        return context(client, self.site, budget=self.budget, lock=self.lock, now=time.time())

    def _still_allowed(self, client: Any) -> list[str]:
        if self.restoring is not None:
            return _restore_reasons(client, self.site)
        level = _int(client.state.stats.get("level"), 1)
        resolution = resolve(self.site, level)
        if not resolution.allowed:
            return [resolution.refusal]
        if client.state.map.path != self.site.map:
            return ["left the map"]
        return preconditions(self.site, self._context(client))

    def _ground_object(self, client: Any) -> Any:
        """The object underfoot, by its whole name: the server sends no type
        for what lies on the ground (item.c esrv_draw_look), so a type counts
        only when there is one. None when two things share the name."""
        from .observations import plain
        name = plain(self.site.name)
        found = [item for item in client.state.ground
                 if name and plain(item.name) == name and
                 item.item_type in (0, self.site.obj_type)]
        return found[0] if len(found) == 1 else None

    async def _underfoot(self, client: Any) -> Any:
        """The object underfoot, or None: while its square's list may still
        come, or with the trial ended."""
        m = client.state.map
        if (m.world_x, m.world_y) != (self.site.x, self.site.y):
            await self._refuse_now(client, ["moved off it"])
            return None
        target = self._ground_object(client)
        if target is None and self._elapsed() > GROUND_SECONDS:
            await self._refuse_now(client, ["not underfoot"])
        return target

    def _write(self, client: Any, action: str, outcome: str, *,
               state: str | None = None, refused: bool = False, opened_with: str = "",
               attempt: bool = True, settle: bool = False) -> None:
        """One interactions row and the lock row; ``settle`` stamps the
        attempt time without counting an attempt (trapped), so the
        retry rule holds."""
        forget(client)
        memory = _memory(client)
        character = _character(client)
        if memory is None or not character:
            return
        m = client.state.map
        now = time.time()
        stats = client.state.stats
        try:
            memory.record_interaction(character, {
                "at": now, "map": m.path, "x": m.world_x, "y": m.world_y,
                "source_key": self.site.source_key, "action": action,
                "preconditions_json": json.dumps({
                    "hp": stats.get("hp"), "maxhp": stats.get("maxhp"), "sp": stats.get("sp"),
                    "maxsp": stats.get("maxsp"), "food": stats.get("food"),
                    "level": stats.get("level")}),
                "resolved_targets_json": json.dumps([
                    {"type": t.obj_type, "arch": t.arch, "x": t.x, "y": t.y}
                    for t in self.site.targets]),
                "outcome": outcome, "effects_json": json.dumps(self.effects),
                "observation_ids": json.dumps(self.texts[:20])})
            memory.upsert_lock(character, {
                "source_key": self.site.source_key, "kind": self.site.kind, "at": now,
                "state": state, "opened_with": opened_with or None,
                "attempt": attempt, "settle": settle, "refusal": refused,
                "hint": self.texts[0] if refused and self.texts else None})
        except (sqlite3.Error, OSError) as error:
            log.warning("lock trial not recorded: %s", error)
        metrics = getattr(client, "metrics", None)
        if metrics is not None and hasattr(metrics, "lock_trial") and \
                (action != "examine" or outcome == "trap"):
            metrics.lock_trial(self.site.kind, outcome)

    def _stop_day(self, client: Any, reason: str) -> None:
        memory = _memory(client)
        character = _character(client)
        budget = load_budget(memory, character, time.time()) \
            if memory is not None and character else None
        if budget is not None:
            budget.stop(reason)
            save_budget(memory, character, budget)

    def _spend(self, client: Any) -> bool:
        memory = _memory(client)
        character = _character(client)
        budget = self.budget
        if memory is None or not character or budget is None or \
                budget.refusal(self.site.subject):
            return False
        budget.spend(self.site.subject)
        self.tried = save_budget(memory, character, budget)
        return self.tried

    # The trial.

    async def tick(self, client: Any) -> None:
        if self.status == TaskStatus.READY:
            await self.start(client)
            if self.restoring is not None:
                self.restoring.next_at = self._now() + RESTORE_RETRY_SECONDS
            self._enter("settle", client)
        if self.status != TaskStatus.RUNNING:
            return
        if self.phase in ("who", "traps", "examine") and self._threat(client):
            await self._refuse_now(client, ["a threat arrived"])
            return
        step = getattr(self, f"_tick_{self.phase.replace('-', '_')}")
        await step(client)

    def _threat(self, client: Any) -> bool:
        ctx = self._context(client)
        return ctx.hostile_near or ctx.unseen_contact

    async def _refuse_now(self, client: Any, reasons: list[str]) -> None:
        self._record(client, "lock-trial-refused", f"{self.site.subject}: {'; '.join(reasons)}")
        self._end(client, "; ".join(reasons), failed=True)

    def _stood_for(self, client: Any) -> float:
        """Seconds since she last moved, as this phase has seen it."""
        m = client.state.map
        here = (m.world_x, m.world_y)
        if self.before.get("here") != here:
            self.before["here"], self.before["here_at"] = here, self._now()
        return self._now() - self.before["here_at"]

    async def _tick_settle(self, client: Any) -> None:
        """Stop the trip's walk and wait until she stands still: a click is
        aimed from where she is, and a step still under way moves its goal a
        square on."""
        reasons = self._still_allowed(client)
        if reasons:
            await self._refuse_now(client, reasons)
            return
        if not self.before.get("cleared"):
            self.before["cleared"] = True
            await client.clear_actions()
        if self._stood_for(client) >= SETTLE_SECONDS:
            self._enter("approach", client)
            await self._tick_approach(client)
        elif self._elapsed() >= SETTLE_LIMIT:
            await self._refuse_now(client, ["kept moving"])

    async def _tick_approach(self, client: Any) -> None:
        reasons = self._still_allowed(client)
        if reasons:
            await self._refuse_now(client, reasons)
            return
        if self.stand is None:
            way = stand_path(client, self.site,
                             RESTORE_STEPS if self.restoring else REACH_STEPS)
            if way is None:
                await self._refuse_now(client, ["no way to it"])
                return
            self.stand = way[-1]
            self.before["walk_seconds"] = STUCK_SECONDS * WALK_CLICKS + \
                (RESTORE_STEP_SECONDS if self.restoring else STEP_SECONDS) * len(way)
        stood = self._stood_for(client)
        m = client.state.map
        if (m.world_x, m.world_y) == self.stand:
            await client.clear_actions()
            self._enter("who" if self.site.changes_world else "traps", client)
            return
        if self.before.get("walk_at") != (m.world_x, m.world_y):
            # On her way, however slowly: only clicks that move her nowhere
            # count.
            self.before["walk_at"] = (m.world_x, m.world_y)
            self.before["clicks"] = min(self.before.get("clicks", 0), 1)
        clicks = self.before.get("clicks", 0)
        waited = min(stood, self._now() - self.before.get("clicked_at", float("-inf")))
        if clicks and waited < STUCK_SECONDS and \
                self._elapsed() < self.before["walk_seconds"]:
            return
        if clicks >= WALK_CLICKS or self._elapsed() >= self.before["walk_seconds"]:
            await client.clear_actions()
            await self._refuse_now(client, ["could not reach it"])
            return
        self.before["clicks"], self.before["clicked_at"] = clicks + 1, self._now()
        await client.move_to_view(*_view(client, *self.stand))

    async def _tick_who(self, client: Any) -> None:
        if not self.before.get("who_sent"):
            self.before["who_sent"] = True
            self.position = client.state.message_count
            await client.command("/who")
            return
        for text in _messages(client, self.position):
            match = WHO_TOTAL.match(text)
            if match is not None:
                count = int(match.group("count"))
                self.effects["players_online"] = count
                if count != 1:
                    await self._refuse_now(client, [f"/who reports {count} players online"])
                    return
                self._enter("put_back" if self.restoring else "traps", client)
                return
        if self._elapsed() > ANSWER_SECONDS:
            await self._refuse_now(client, ["/who did not answer"])

    async def _tick_put_back(self, client: Any) -> None:
        """The delayed restore: pull the lever once, if it still shows as
        she left it."""
        reasons = self._still_allowed(client)
        if reasons:
            await self._refuse_now(client, reasons)
            return
        target = await self._underfoot(client)
        if target is None:
            return
        pulled = self.restoring.pulled(_layers(client, self.site.x, self.site.y))
        if pulled is None:
            _unrestored(client, self.site, "cannot tell whether it is still pulled")
            self._end(client, "cannot tell", failed=True)
            return
        # This is its last pull, whatever the answer.
        offers(client).restore = None
        if not pulled:
            self.restored = True
            self._record(client, "lock-trial-restored", f"{self.site.subject}: already back")
            self._end(client)
            return
        self._snapshot(client)
        self._enter("restore", client)
        await client.apply(target.tag)

    def _find_traps(self, client: Any) -> Any:
        return next((item for item in client.state.inventory
                     if item.item_type == c.TYPE_SKILL and
                     item.name.casefold() == "find traps"), None)

    async def _tick_traps(self, client: Any) -> None:
        first = not int(self.lock.get("attempts") or 0)
        skill = self._find_traps(client)
        if self.site.kind == "sign" or not first or skill is None:
            self._enter("act", client)
            await self._tick_act(client)
            return
        if not self.before.get("searched"):
            self.before["searched"] = True
            self.position = client.state.message_count
            await client.fire(0, skill.tag)
            return
        texts = _messages(client, self.position)
        if NO_TRAP in texts:
            self._enter("act", client)
            return
        if TRAP_SIGNS in texts or any(TRAP_SPOTTED.match(text) for text in texts):
            # Found, or signs of one: she leaves it alone (she never uses
            # Remove Traps, whose failure sets it off). Not a failure: she
            # touched nothing, so the day goes on.
            self.effects["find_traps"] = "found"
            self.texts = texts[:20]
            self._write(client, "examine", "trap", state="trapped", attempt=False, settle=True)
            self._record(client, "lock-trial-trapped", self.site.subject)
            self._end(client, "trapped")
            return
        if self._elapsed() > ANSWER_SECONDS:
            # No answer (the server drops a fire while her last action
            # recovers): nothing is known, so nothing is tried today.
            await self._refuse_now(client, ["Find Traps did not answer"])

    def _snapshot(self, client: Any) -> None:
        """What ``_surprise`` compares with, before each act; the object's
        own look is the one before the first pull (PendingRestore)."""
        m = client.state.map
        cx, cy = m.width // 2, m.height // 2
        self.before.update({
            "hp": _int(client.state.stats.get("hp")), "map": m.path,
            "hostiles": {obj.target_id for _, _, obj in m.targets(friendly=False)},
            "tiles": {(t.x, t.y): _tile_signature(client, t.x, t.y)
                      for t in self.site.targets if (t.x, t.y) != (m.world_x, m.world_y)},
            "center": (cx, cy)})
        if self.site.changes_world:
            self.before.setdefault("lever", _layers(client, self.site.x, self.site.y))
        self.before["changed"] = set()

    async def _tick_act(self, client: Any) -> None:
        reasons = self._still_allowed(client)
        if reasons:
            await self._refuse_now(client, reasons)
            return
        if self.site.kind == "other":
            self._enter("examine", client)
            await self._tick_examine(client)
            return
        target = direction = None
        m = client.state.map
        if self.site.kind == "door":
            delta = (self.site.x - m.world_x, self.site.y - m.world_y)
            direction = next((d for d, step in c.DIRECTION_DELTAS.items()
                              if step == delta and 0 in step), None)
            if direction is None:
                await self._refuse_now(client, ["not beside the door"])
                return
        else:
            target = await self._underfoot(client)
            if target is None:
                return
        if not self._spend(client):
            await self._refuse_now(client, ["probe budget unavailable"])
            return
        self._snapshot(client)
        self._enter("answer" if self.site.kind != "lever" else "watch", client)
        if direction is not None:
            self.before["door_from"] = (m.world_x, m.world_y)
            await client.move(direction)
        else:
            await client.apply(target.tag)

    async def _tick_examine(self, client: Any) -> None:
        """Any other appliable object: examine it, read her stored plain
        signs and books that name it, and go on only when they state its
        only effect."""
        if not self.before.get("examined"):
            target = await self._underfoot(client)
            if target is None:
                return
            self.before["examined"] = target.tag
            self.position = client.state.message_count
            await client.examine(target.tag)
            return
        if self._elapsed() < ANSWER_SECONDS:
            return
        texts = [*_messages(client, self.position), *hint_texts(client, self.site)]
        self.texts = texts[:20]
        if not states_only_safe_effect(texts):
            self._write(client, "examine", "unknown", attempt=False)
            self._record(client, "lock-trial-shadow",
                         f"{self.site.subject}: what she read does not state its only effect")
            self._end(client, "no positive hint")
            return
        reasons = self._still_allowed(client)
        if reasons:
            await self._refuse_now(client, reasons)
            return
        target = self._ground_object(client)
        if target is None or not self._spend(client):
            await self._refuse_now(client, ["not underfoot or no budget"])
            return
        self._snapshot(client)
        self._enter("watch", client)
        await client.apply(target.tag)

    async def _tick_answer(self, client: Any) -> None:
        """A door or a sign: its answer within ANSWER_SECONDS. A trap that
        a door's opening springs shows as damage, which comes first."""
        if await self._surprise(client):
            return
        texts = _messages(client, self.position)
        self.texts = texts[:20]
        m = client.state.map
        if self.site.kind == "door":
            opened = next((DOOR_OPENED.match(text) for text in texts
                           if DOOR_OPENED.match(text)), None)
            if opened is not None:
                self._settle(client, "bump", "opened", "opened", opened_with=opened.group("key"))
                return
            if any(DOOR_OPENED_FOR_YOU.match(text) for text in texts):
                self._settle(client, "bump", "opened", "opened", opened_with="force")
                return
            if (m.world_x, m.world_y) != self.before.get("door_from") and \
                    m.path == self.before.get("map"):
                self._settle(client, "bump", "opened", "opened", opened_with="none")
                return
        if self._elapsed() < ANSWER_SECONDS:
            return
        if self.site.kind == "door":
            # Refused (its text is the hint) or no answer: not a failure.
            self._settle(client, "bump", "refused" if texts else "no-effect", "refused",
                         refused=bool(texts))
        else:
            self._settle(client, "apply", "read" if texts else "no-effect", None)

    def _new_hostiles(self, client: Any) -> list[tuple[int, int]]:
        """Creatures in view within SPAWN_RADIUS that were not there before
        the act: not players, not authored peaceful."""
        from .observations import is_player
        m = client.state.map
        cx, cy = m.width // 2, m.height // 2
        own = str(client.state.player_name or "")
        content = getattr(client, "authored_content", None)
        graph = getattr(client, "world_graph", None)
        node = (getattr(graph, "nodes", {}) or {}).get(self.site.map)
        return [(x, y) for x, y, obj in m.targets(friendly=False)
                if obj.target_id not in self.before.get("hostiles", set()) and
                max(abs(x - cx), abs(y - cy)) <= SPAWN_RADIUS and
                not is_player(obj, own, content) and not _peaceful(client, obj, node)]

    def _harm(self, client: Any) -> tuple[str, list[tuple[int, int]]]:
        """A spawn, damage or map change since the act, or "", and what
        came."""
        m = client.state.map
        outcome = ""
        new: list[tuple[int, int]] = []
        if m.path != self.before.get("map"):
            outcome = "teleported"
        elif _int(client.state.stats.get("hp")) < int(self.before.get("hp", 0)):
            outcome = "damaged"
        elif self.site.kind != "door":
            # A door that opens shows the room behind it: what is there was
            # not spawned by it (4.4.4's spawn check is the lever's watch).
            new = self._new_hostiles(client)
            if new:
                outcome = "spawned"
                self.effects["spawned"] = len(new)
        return outcome, new

    def unseen_harm(self, client: Any, reason: str) -> str:
        """What a pull did that its next tick would have seen, as the trial
        is dropped for ``reason``. A lost connection's empty map and stats
        say nothing."""
        if self.status != TaskStatus.RUNNING or self.phase not in ("watch", "restore") or \
                self.unrestored_logged:
            return ""
        if reason == CONNECTION_LOST and (client.state.map.path != self.before.get("map") or
                                          "hp" not in client.state.stats):
            return ""
        return self._harm(client)[0]

    def forbid(self, client: Any, outcome: str) -> None:
        """Record a harmful act: the object forbidden, the day's trials
        stopped, and a lever she leaves for good."""
        back = self.phase == "restore"  # the pull that puts a lever back
        self._write(client, "restore" if back else
                    "apply" if self.site.kind != "door" else "bump", outcome,
                    state="forbidden", attempt=not back)
        self._stop_day(client, f"{outcome} at {self.site.subject}")
        self._record(client, "lock-trial-retreat" if self.retreat else "lock-trial-failed",
                     f"{self.site.subject}: {outcome}")
        if self.site.changes_world and self.site.exp == 0:
            self._record(client, "lock-trial-unrestored",
                         f"{self.site.subject}: "
                         f"{'pulled back, then' if back else 'not restored'} ({outcome})")
        self.unrestored_logged = True

    async def _surprise(self, client: Any) -> bool:
        """Harm since the act: the trial ends at once, the object is
        forbidden and the day's trials stop; on a spawn or damage she
        retreats (``_retreat``)."""
        outcome, new = self._harm(client)
        if not outcome:
            return False
        # Said below, whatever drops the trial while she retreats.
        self.unrestored_logged = True
        self.retreat = outcome in ("spawned", "damaged")
        try:
            if self.retreat:
                # Leave first; the records follow, even when a send of the
                # retreat fails (the connection lost, her death).
                await self._retreat(client, new)
        finally:
            self.forbid(client, outcome)
        self._end(client, f"{outcome}: retreat" if self.retreat else outcome, failed=True)
        return True

    async def _retreat(self, client: Any, hostiles: Sequence[tuple[int, int]]) -> None:
        """Leave at once: combat off, one step away from what came onto a
        square her map knows is walkable, and her recall source fired (a
        spell, or a rod or wand already readied; an unreadied one is
        readied for the trip's own recall to fire). The trip or farm that
        offered the trial goes on from there with its own retreat and
        recall. Her recall bookkeeping is the trip's own (FarmTask), so the
        trip does not know this fire was sent and may send its own."""
        from .tasks import FarmTask
        await client.clear_actions()
        await client.set_combat(False)
        m = client.state.map
        cx, cy = m.width // 2, m.height // 2
        if hostiles:
            hx = sum(x for x, _ in hostiles) / len(hostiles)
            hy = sum(y for _, y in hostiles) / len(hostiles)
            away = ((cx > hx) - (cx < hx), (cy > hy) - (cy < hy))
            direction = next((d for d, step in c.DIRECTION_DELTAS.items() if step == away),
                             None)
            graph = getattr(client, "world_graph", None)
            node = (getattr(graph, "nodes", {}) or {}).get(m.path)
            walkable = getattr(node, "walkable", None)
            if direction is not None and walkable is not None and \
                    walkable(m.world_x + away[0], m.world_y + away[1]):
                # One step, never a run: a run goes on into walls, traps
                # or exits until something stops it.
                await client.move(direction)
        sources = FarmTask.emergency_recall_candidates(client)
        if not sources:
            return
        source = sources[0]
        if source.item_type in (c.TYPE_ROD, c.TYPE_WAND) and not source.flags & c.ITEM_APPLIED:
            await client.apply(source.tag)
            self._record(client, "lock-trial-recall", f"{self.site.subject}: readied {source.name}")
            return
        if source.item_type in (c.TYPE_ROD, c.TYPE_WAND):
            await client.fire(0)
            note = getattr(client, "_note_spell_cast", None)
            if note is not None:
                note(source)
        else:
            await client.fire(0, source.tag)
        self._record(client, "lock-trial-recall", f"{self.site.subject}: {source.name}")

    async def _tick_watch(self, client: Any) -> None:
        """A lever's (or other object's) watch: its answer, then
        WATCH_SECONDS of looking for a spawn, damage, a map change and
        tiles that changed (a lever that resets itself within the watch
        still counts, since every tick is compared)."""
        texts = _messages(client, self.position)
        self.texts = texts[:20]
        if any(LEVER_LOCKED.match(text) or LEVER_STUCK.match(text) for text in texts):
            self._settle(client, "apply", "refused", "refused", refused=True)
            return
        if await self._surprise(client):
            return
        self.before["pulled"] = _layers(client, self.site.x, self.site.y)
        changed: set = self.before.setdefault("changed", set())
        changed.update(point for point, signature in self.before.get("tiles", {}).items()
                       if _tile_signature(client, *point) != signature)
        if self._elapsed() < WATCH_SECONDS:
            return
        self.effects["tiles_changed"] = [list(point) for point in sorted(changed)]
        outcome = "toggled" if changed else "no-effect"
        self._write(client, "apply", outcome, state="toggled" if changed else None)
        if changed:
            self._lever_fact(client, sorted(changed))
        if self.site.exp == 0:
            self._enter("restore", client)
            ground = self._ground_object(client)
            reasons = _restore_reasons(client, self.site)
            if ground is None or reasons:
                self.leave_pulled(client, "; ".join(reasons) or "not underfoot")
                self._end(client, "not restored yet", failed=True)
                return
            self._snapshot(client)
            await client.apply(ground.tag)
            return
        self._end(client)

    async def _tick_restore(self, client: Any) -> None:
        texts = _messages(client, self.position)
        if any(LEVER_LOCKED.match(text) or LEVER_STUCK.match(text) for text in texts):
            self._record(client, "lock-trial-unrestored", f"{self.site.subject}: refused")
            self._write(client, "restore", "refused", attempt=False)
            self._end(client, "not restored", failed=True)
            return
        # Pulling it back is a pull too.
        if await self._surprise(client):
            return
        if self._elapsed() < ANSWER_SECONDS:
            return
        self.restored = True
        self._write(client, "restore", "restored", attempt=False)
        if self.restoring is not None:
            self._record(client, "lock-trial-restored", self.site.subject)
        self._end(client)

    def _settle(self, client: Any, action: str, outcome: str, state: str | None, *,
                refused: bool = False, opened_with: str = "") -> None:
        self._write(client, action, outcome, state=state, refused=refused,
                    opened_with=opened_with)
        self._record(client, "lock-trial", f"{self.site.subject}: {outcome}")
        self._end(client)

    def _lever_fact(self, client: Any, changed: Sequence[tuple[int, int]]) -> None:
        """A lever whose effect was seen: a candidate lever-opens fact."""
        memory = _memory(client)
        character = _character(client)
        if memory is None or not character:
            return
        try:
            for x, y in changed:
                memory.record_fact(character, {
                    "kind": "lever-opens", "subject": f"lever-opens:{self.site.map}:"
                    f"{self.site.x},{self.site.y}", "value": f"{self.site.map}:{x},{y}",
                    "confidence": 0.6, "status": "candidate", "parser": "lock-trial/1",
                    "detail": "", "observation_id": None, "inputs": "",
                    "expires_at": None, "at": time.time()})
        except (sqlite3.Error, OSError) as error:
            log.warning("lever fact not saved: %s", error)


def hint_texts(client: Any, site: TrialSite, radius: int = 8) -> list[str]:
    """The stored texts that speak of this object: a plain sign beside it
    (within one square), and a plain sign within ``radius`` squares or a
    book she has read (4.6 allowed them; she never reads a world book for
    this) that names it. LLM facts are not texts and are not read here."""
    memory = _memory(client)
    character = _character(client)
    if memory is None or not character:
        return []
    graph = getattr(client, "world_graph", None)
    near = {other.source_key: max(abs(other.x - site.x), abs(other.y - site.y))
            for other in (getattr(graph, "trial_sites", {}) or {}).get(site.map, ())
            if other.kind == "sign" and resolve(other, 999).allowed and
            max(abs(other.x - site.x), abs(other.y - site.y)) <= radius}
    try:
        rows = memory.observations_from(character, sorted(near), timeout=BUDGET_SAVE_TIMEOUT) \
            if near else []
        books = memory.observations(character, limit=50, source_kind="book",
                                    timeout=BUDGET_SAVE_TIMEOUT)
    except (sqlite3.Error, OSError, TypeError) as error:
        log.warning("lock trial: hints unavailable: %s", error)
        return []
    name = site.name.casefold().strip()

    def names_it(text: str) -> bool:
        return len(name) >= 3 and name in text.casefold()

    texts = []
    for row in rows:
        text = str(row.get("text") or "")
        if row.get("authored") and (near.get(str(row.get("source_key") or ""), radius + 1) <= 1
                                    or names_it(text)):
            texts.append(text)
    texts.extend(str(row.get("text") or "") for row in books
                 if row.get("authored") and names_it(str(row.get("text") or "")))
    return texts
