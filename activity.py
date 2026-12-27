"""What she spends her time on, and what each stall looked like.

docs/REVIEW.md, step 1. Three private tables in her memory database:

- ``activity``: a row about every 30 seconds of play: what she was doing,
  where, her figures, her steps and her most frequent actions.
- ``activity_events``: a trip that ended, a death, an emergency recall, a
  farm chosen, and the model users' counters every ten minutes.
- ``stall_scenes``: a snapshot when she gains no XP and is held by an
  attacker she cannot see, paces, walks in circles or stands idle.

Her decisions are not stored again: ``decision_log`` (memory.py) keeps them
for 30 days, and a scene's times say which of them belong to it.

**It only records.** Nothing that decides what she does reads these tables or
this recorder (AGENTS.md), and no hook raises into play.

**The game's loop never writes.** The hooks compare a few values and append
to bounded lists. A daemon thread screens the texts with her private terms
and writes once a minute; what a locked or full database refuses waits for
the next time, deaths and scenes kept first.
"""

from __future__ import annotations

import concurrent.futures
import functools
import json
import logging
import re
import sqlite3
import threading
import time
from collections import Counter, deque
from typing import Any, Callable, Iterable, NamedTuple

from .observations import is_player, plain
from .self_improvement import from_server, parse_hit
from .terrain import DAMAGE_OVER_TIME

log = logging.getLogger(__name__)

ACTIVITIES = ("farm", "respawn-wait", "rest", "waiting", "town", "quest", "hunt", "explore",
              "reading", "errand", "recovery", "travel", "go-here", "stopped", "other")

# Samples (seconds): one this often, one when her activity or map changes but
# no closer together than this, and a longer pause between two looks is a gap
# (she was held, or the loop stood still): it is no time of hers.
SAMPLE_SECONDS = 30.0
SAMPLE_LEAST_SECONDS = 5.0
GAP_SECONDS = 10.0
# After a failed step the engine waits up to a minute (TaskEngine.run): that
# is her standing still, not a gap.
ERROR_GAP_SECONDS = 75.0
TOP_ACTIONS = 10

# Stall rules (docs/REVIEW.md): squares and seconds.
NEAR = 3
HELD_SECONDS, HELD_HITS = 120.0, 3
PACING_SECONDS, PACING_STEPS, PACING_SQUARES = 180.0, 40, 4
# A pacing scene goes on down to this many steps, so one near the limit is
# not many scenes.
PACING_STEPS_ON = 30
CIRCLING_SECONDS, CIRCLING_ENTRIES, CIRCLING_LEAST = 900.0, 4, 180.0
IDLE_SECONDS = 180.0
CHECK_SECONDS = 5.0
# A rule replaces a running scene of a lower one: being held says more than
# standing idle.
RANK = {"idle": 0, "circling": 1, "pacing": 2, "held": 2}
# The same rule on the same map this soon again counts in the first scene.
SCENE_REPEAT_SECONDS = 30 * 60.0
SCENES_AN_HOUR = 12
# A stall of this many minutes goes into her decision log, and counts
# towards a report (feedback_producers, "long-stall").
LONG_STALL_MINUTES = 10
SCENE_BYTES = 48 * 1024
SCENE_MESSAGES = 40
SCENE_TRAIL = 300
SCENE_CREATURES = 20
TEXT_LIMIT = 300
BUCKET_SECONDS = 10.0

# How long after a death her new XP is waited for.
DEATH_XP_SECONDS = 10.0
# A circuit's next errand starts a tick or more after the last one ended:
# this long without one, and the stretch is over.
TOWN_PAUSE_SECONDS = 30.0
# How long an ended trip waits for her coins to be known: a quest's reward
# shows in her bags only after the reconnect that follows it.
TRIP_MONEY_SECONDS = 120.0
MODELS_SECONDS = 600.0
# The clients' model users, and the counters each one's status() may have.
MODEL_USERS = ("interpreter", "leads", "journals", "thoughts", "pictures",
               "combat_lessons", "choices", "embeddings", "owner_chat", "reviewer")
MODEL_COUNTERS = ("sent", "answered", "no_answer", "errors")

# Writing.
FLUSH_SECONDS = 60.0
WRITE_TIMEOUT = 2.0
TERMS_TIMEOUT = 5.0
PENDING_LIMIT = 200
ERROR_REPORT_SECONDS = 600.0

_MISS = re.compile(r"^(?P<who>.+?) misses you\b", re.I)
_BLOCKED = re.compile(r"^you block (?P<who>.+?)!?$", re.I)


class Doing(NamedTuple):
    """What she is doing: an ACTIVITIES name, of what, and whether a stated
    wait (a respawn, a rest, a Stop) explains standing still."""

    activity: str
    subject: str = ""
    explained: bool = False


def _live(task: Any) -> bool:
    return getattr(getattr(task, "status", None), "value", "") in ("ready", "running")


# What each autoplay phase is; "adaptive-farming" is told by its circuit.
PHASES = {
    "bootstrap": "waiting", "intro-quest": "quest", "quest": "quest", "key": "quest", "hunt": "hunt",
    "explore": "explore", "curiosity": "explore", "temple-food": "errand",
    "owner-hint": "errand", "lead-errand": "errand", "recovery": "recovery",
    "errand-home": "travel", "farm-home-first": "travel",
}


def farm_name(circuit: Any) -> str:
    spot = getattr(circuit, "spot", None) or {}
    return str(spot.get("name") or spot.get("path") or getattr(circuit, "name", ""))


def _services(circuit: Any) -> list[tuple[str, Any]]:
    """The circuit's own trips under way: they tick instead of the farm."""
    return [(name, task) for name in (*circuit.TRIP_ATTRIBUTES, "_expedition_return")
            if (task := getattr(circuit, name, None)) is not None]


def _circuit(circuit: Any) -> Doing:
    from .tasks import FarmTask

    name = farm_name(circuit)
    services = _services(circuit)
    if services:
        return Doing({"_key_hunt": "errand", "_expedition_return": "travel"}.get(
            services[0][0], "town"), name)
    if getattr(circuit, "_curious", None) is not None:
        return Doing("town", name)
    child = circuit.child
    if child is None:
        return Doing("waiting", name)
    if getattr(child.navigation.status, "value", "") != "complete":
        return Doing("travel", name)
    farm = child.task
    # Never FarmTask.pull_rest_due here: asking it ends a rest that is over.
    if isinstance(farm, FarmTask) and (
            farm.pull_rest_active() or farm.training_rest_active() or
            circuit.unprepared_resting()):
        return Doing("rest", name, True)
    if getattr(circuit, "waiting_for_respawns", False):
        return Doing("respawn-wait", name, True)
    return Doing("farm", name)


def doing(engine: Any) -> Doing:
    """What she is doing now, from the running task, its child, autoplay's
    phase and, in a farm circuit, its service or wait. It only reads their
    state: asking a task a question can change it. The phase alone is
    wrong: after a failed farm it stays "adaptive-farming" with no child
    while she waits to try again."""
    from .autoplay import AutoplayTask
    from .navigation import (FarmCircuitTask, NavigateTask, NavigateThenTask,
                             RecoveryTask)
    from .reading import ExploreTask, ReadingTripTask
    from .tasks import FarmTask

    task = getattr(engine, "task", None)
    if task is None:
        if _live(getattr(getattr(engine, "idle_survival", None), "child", None)):
            return Doing("errand", "food")
        # Her owner's Stop explains it; a task that failed or ended does not.
        return Doing("stopped", explained=bool(getattr(engine, "owner_stop_hold", False)))
    name = str(getattr(task, "name", ""))
    if isinstance(task, AutoplayTask):
        child = task.child
        if child is None:
            # An emergency recall ends her trip at once; until it lands she
            # defends herself (AutoplayTask._trip_recall).
            guard = getattr(getattr(task, "_recaller", None), "guard", None)
            if guard is not None and guard.emergency_recall_under_way():
                return Doing("recovery")
            return Doing("waiting")
        if isinstance(child, FarmCircuitTask):
            return _circuit(child)
        outing = getattr(task, "_outing", None)
        return Doing(PHASES.get(task.phase, "other"),
                     str(outing.label if outing is not None else child.name),
                     bool(getattr(child, "resting", False)))
    if isinstance(task, FarmCircuitTask):
        return _circuit(task)
    if isinstance(task, RecoveryTask):
        return Doing("recovery", name)
    if isinstance(task, ReadingTripTask):
        return Doing("explore" if isinstance(task, ExploreTask) else "reading", name)
    if name.startswith("go-here:"):
        return Doing("go-here", name.removeprefix("go-here:"))
    if isinstance(task, NavigateThenTask) and isinstance(task.task, FarmTask):
        arrived = getattr(task.navigation.status, "value", "") == "complete"
        return Doing("farm" if arrived else "travel", task.task.name)
    if isinstance(task, FarmTask):
        return Doing("farm", name)
    if isinstance(task, (NavigateTask, NavigateThenTask)):
        return Doing("travel", name)
    if name.startswith("quest:"):
        return Doing("quest", name)
    return Doing("other", name)


def _reported_wait(client: Any, engine: Any) -> bool:
    """Whether a recovery waits at her savebed for a blocker it already
    reports (RecoveryTask.alerts): an explained wait."""
    from .navigation import RecoveryTask

    task = getattr(engine, "task", None)
    for found in (task, getattr(task, "child", None)):
        if isinstance(found, RecoveryTask):
            return bool(found.waiting(client) and found.alerts(client))
    return False


def _goal(engine: Any) -> str:
    """Where the walk under way goes, else what she does."""
    from .internals import task_tree
    from .navigation import NavigateTask

    tasks = task_tree(engine)
    return next((str(task.destination) for task in reversed(tasks)
                 if isinstance(task, NavigateTask)),
                str(tasks[-1].name) if tasks else "")


def _held_back(client: Any, now: float, monotonic: float) -> list[list[Any]]:
    """The farms and kinds she keeps off now: [what, why, seconds left]."""
    state = client.state
    found: list[list[Any]] = []
    for path, until in (getattr(state, "farm_zone_quarantine", None) or {}).items():
        found.append([str(path), "quarantine", float(until) - now])
    for path, record in (getattr(state, "farm_xp_yield", None) or {}).items():
        if isinstance(record, dict):
            found.append([str(path), "low XP", float(record.get("until", 0) or 0) - now])
    for kind, until in (getattr(client, "out_of_league_kinds", None) or {}).items():
        found.append([str(kind), "out of league", float(until) - monotonic])
    found = [[what, why, round(left)] for what, why, left in found if left > 0]
    return sorted(found, key=lambda row: -row[2])[:20]


def _money(client: Any) -> int | None:
    """Her coins and bank balance; None while they are not all known (a
    login: her bags come after the map)."""
    from .tasks import BuyShopUpgradeTask

    state = client.state
    if (state.phase != "playing" or not getattr(state, "bank_balance_known", False) or
            not getattr(state, "inventory_replay_complete", True)):
        return None
    return int(BuyShopUpgradeTask.wallet_value(client))


class _Trip:
    """A trip under way: one of autoplay's outings, or a farm circuit's
    stretch of town errands."""

    def __init__(self, kind: str, label: str, key: Any, task: Any, at: float, now: float):
        self.kind, self.label, self.key, self.task = kind, label, key, task
        self.at, self.seen = at, now
        # Time played on it, and of a town stretch since its last errand.
        self.seconds = self.pause = 0.0
        self.money: int | None = None
        # A town stretch in a pause: when its last errand ended, and her
        # coins then.
        self.over: tuple[float, int | None] | None = None
        self.actions: Counter[str] = Counter()
        self.result: tuple[str, str] | None = None
        # A town stretch's errands by name, each with its last known end.
        self.errands: dict[str, Any] = {}

    def outcome(self) -> tuple[str, str]:
        if self.result is not None:
            return self.result
        if self.kind != "town":
            return "interrupted", ""
        ends = {name: getattr(getattr(task, "status", None), "value", "")
                for name, task in self.errands.items()}
        failed = [f"{name}: {getattr(self.errands[name], 'error', '')}"
                  for name, end in ends.items() if end == "failed"]
        if failed:
            return "failed", "; ".join(failed)
        if all(end == "complete" for end in ends.values()):
            return "done", ""
        return "interrupted", ""

    def stops(self) -> int | None:
        """The places she did something at; None for a trip that counts none."""
        if self.kind == "town":
            return sum(getattr(getattr(task, "status", None), "value", "") == "complete"
                       for task in self.errands.values())
        counts = getattr(self.task, "counts", None)
        if not isinstance(counts, dict):
            return None
        return sum(int(counts.get(name, 0) or 0) for name in ("npcs", "signs", "bookcases", "looks"))


class _Scene:
    """A stall under way, or one that ended a short while ago."""

    def __init__(self, key: str, rule: str, place: tuple[str, int, int],
                 goal: str, at: float, now: float):
        self.key, self.rule, self.place, self.goal = key, rule, place, goal
        # ``since`` is when it was noticed (again).
        self.at, self.since = at, now
        # When she last did what the rule names (circling: entered the map).
        self.seen_at, self.seen = at, now
        self.checked = now
        # ``told``: the seconds already in her decision log (long-stall).
        self.count, self.seconds, self.told = 1, 0.0, 0.0
        self.ended = 0.0


def _quiet(hook: Callable) -> Callable:
    """A hook that never fails play: the first error in full, then at most
    one line every ten minutes."""

    @functools.wraps(hook)
    def guarded(self: "ActivityRecorder", *args: Any, **kwargs: Any) -> None:
        if not self.active:
            return
        try:
            hook(self, *args, **kwargs)
        except Exception:
            self._failed(hook.__name__)
    return guarded


class ActivityRecorder:
    """Her activity record (module docstring), one per client. Off, and every
    hook a no-op, until ``start``."""

    def __init__(self, client: Any, *, clock: Callable[[], float] = time.time,
                 monotonic: Callable[[], float] = time.monotonic, version: str = ""):
        self.client, self.clock, self.monotonic = client, clock, monotonic
        self.version = version
        self.active = False
        self.run = 0.0
        self.engine: Any = None
        self.failures, self._failure_at = 0, float("-inf")
        # For the thread: rows to write, oldest first.
        self._lock = threading.Lock()
        self._writing = threading.Lock()
        self._pending: list[dict[str, Any]] = []
        self.written = self.dropped = 0
        self._write_warned = False
        self._terms: Callable[[], Iterable[str]] | None = None
        self._map_paths: Callable[[], Iterable[str]] = lambda: ()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._models_at = float("-inf")
        self._scene_number = 0
        self._recent: dict[tuple[str, str], _Scene] = {}
        self._fired: deque[float] = deque(maxlen=SCENES_AN_HOUR)
        self.character = ""
        self._death: dict[str, Any] | None = None
        self._trip: _Trip | None = None
        # The last trip's event, waiting for her coins: [event, before, until].
        self._ended: tuple[dict[str, Any], int, float] | None = None
        self._farm: tuple[str, str] | None = None
        self._scene: _Scene | None = None
        self._forget()

    # State of the loop's side.

    def _forget(self) -> None:
        """Start every count and window afresh (a reconnect, a gap)."""
        self._looked: float | None = None
        self._last: tuple[Any, ...] | None = None
        self._spent: dict[tuple[str, str, str], list[Any]] = {}
        self._sample_seconds = 0.0
        self._moved = 0
        self._squares: set[tuple[str, int, int]] = set()
        self._actions: Counter[str] = Counter()
        self._doing: tuple[str, str, str] | None = None
        now = self.monotonic()
        self._exp: int | None = None
        self._gained = now
        self._anchor: tuple[str, int, int] | None = None
        self._anchored = self._explained = now
        self._steps: deque[tuple[float, tuple[str, int, int]]] = deque(maxlen=4000)
        self._entries: deque[tuple[float, str, str]] = deque(maxlen=200)
        self._hits: deque[float] = deque(maxlen=200)
        self._buckets: deque[tuple[float, Counter[str]]] = deque()
        self._checked = now
        # Steps, actions and blows since the last look. The next look counts
        # them, or drops them with a gap: a hold is no play of hers.
        self._fresh: deque[tuple[float, str, Any]] = deque(maxlen=4000)
        self._view: tuple[float, frozenset[str], bool, bool] = (
            float("-inf"), frozenset(), False, False)

    def _failed(self, name: str) -> None:
        self.failures += 1
        now = self.monotonic()
        if now - self._failure_at >= ERROR_REPORT_SECONDS:
            self._failure_at = now
            log.exception("activity record: %s failed (%d failures so far)",
                          name, self.failures)

    def _put(self, kind: str, row: dict[str, Any], keep: int = 0) -> None:
        """Queue a row for the thread; ``keep`` is what goes last when the
        queue is full (3 deaths and recalls, 2 scenes, 1 other events, 0
        samples). A scene has one update waiting at most: its latest."""
        if not self.character:
            return
        entry = {"kind": kind, "character": self.character, "keep": keep, "row": row}
        with self._lock:
            if kind == "scene-update":
                self._pending = [old for old in self._pending if not (
                    old["kind"] == kind and old["row"]["key"] == row["key"])]
            self._pending.append(entry)
            self._trim()

    def _trim(self) -> None:
        while len(self._pending) > PENDING_LIMIT:
            least = min(entry["keep"] for entry in self._pending)
            index = next(i for i, entry in enumerate(self._pending) if entry["keep"] == least)
            del self._pending[index]
            self.dropped += 1

    def _event(self, kind: str, data: dict[str, Any], *, at: float | None = None,
               keep: int = 1) -> None:
        self._put("event", {"at": self.clock() if at is None else at, "kind": kind,
                            "run": self.run, "version": self.version, "data": data}, keep)

    # The hooks, on the loop.

    @_quiet
    def observe(self, engine: Any) -> None:
        """One engine step (TaskEngine._step)."""
        self.engine = engine
        client, state = self.client, self.client.state
        now, wall = self.monotonic(), self.clock()
        playing = state.phase == "playing" and bool(state.map.path)
        character = str(state.player_name or "") if playing else self.character
        if self.character and character != self.character:
            # The state is the new one's already: what the hooks saw, and the
            # coins, are not hers.
            self._fresh.clear()
            self._close("another character", coins=False)
        if character != self.character:
            self.character = character
            self._recent.clear()
            self._farm = None
        if not playing:
            if self._looked is not None:
                self._close("disconnected", trip=False)
            # A trip can outlive a reconnect; one dropped meanwhile ends here.
            self._watch_trip(client, engine, now, wall)
            return
        gap = ERROR_GAP_SECONDS if getattr(engine, "step_error_count", 0) else GAP_SECONDS
        if self._looked is not None and now - self._looked > gap:
            self._end_sample()
            self._end_scene("gap")
            self._forget()
            if self._trip is not None:
                self._trip.seen = now
        self._absorb()
        what = doing(engine)
        m = state.map
        place = (m.path, m.world_x, m.world_y)
        exp = int(state.stats.get("exp", 0) or 0)
        self._sample(what, place, exp, now, wall)
        self._watch_death(exp, now)
        self._watch_trip(client, engine, now, wall)
        self._watch_farm(client, engine, now, wall)
        self._watch_stall(what, place, exp, now, wall)

    @_quiet
    def moved(self, position: tuple[str, int, int]) -> None:
        """A map update put her on another square (client._note_position)."""
        self._fresh.append((self.monotonic(), "moved", position))

    @_quiet
    def acted(self, action: str, detail: str) -> None:
        """One client.record_action entry."""
        self._fresh.append((self.monotonic(), "acted", action))
        trip = self._trip
        if trip is not None and trip.kind != "town" and action.startswith("autoplay-trip-"):
            end = action.removeprefix("autoplay-trip-")
            trip.result = ("failed" if end == "danger" else end, detail)
        if action == "emergency-recall":
            m = self.client.state.map
            self._event("recall", {
                "map": m.path, "x": m.world_x, "y": m.world_y, "detail": detail,
                "raised_margins": "trigger=margin" in detail}, keep=3)

    @_quiet
    def heard(self, entry: tuple) -> None:
        """One server line (client._handle_drawinfo): the time of a
        creature's blow from something not in view."""
        text = str(entry[-1]).strip()
        if " hit you" not in text and " misses you" not in text and \
                not _BLOCKED.match(text):
            return
        if not from_server(entry):
            return
        from .tasks import ailment_hit
        if ailment_hit(self.client, text):
            return
        hit = parse_hit(text)
        named = _MISS.match(text) or _BLOCKED.match(text)
        who = plain(hit[0]) if hit is not None else plain(named["who"]) if named else ""
        if who in DAMAGE_OVER_TIME:
            return
        names, hostile, nameless = self._in_view()
        if who in names or nameless or (hostile and not self._creature(who)):
            # In view, or it may be: a hostile without a name, or the arrow
            # or spell of one (the line names what struck her).
            return
        self._fresh.append((self.monotonic(), "blow", None))

    def _creature(self, name: str) -> bool:
        """Whether ``name`` is an authored monster's, not a projectile's."""
        known = getattr(getattr(self.client, "world_graph", None), "is_monster", None)
        return bool(name and callable(known) and known(name))

    def _absorb(self) -> None:
        """Count what the hooks saw since the last look."""
        while self._fresh:
            at, kind, value = self._fresh.popleft()
            if kind == "blow":
                self._hits.append(at)
            elif kind == "moved":
                self._moved += 1
                if len(self._squares) < 1000:
                    self._squares.add(value)
                self._steps.append((at, value))
            else:
                self._actions[value] += 1
                if self._trip is not None:
                    self._trip.actions[value] += 1
                if not self._buckets or at - self._buckets[-1][0] >= BUCKET_SECONDS:
                    self._buckets.append((at, Counter()))
                    while at - self._buckets[0][0] > CIRCLING_SECONDS + BUCKET_SECONDS:
                        self._buckets.popleft()
                self._buckets[-1][1][value] += 1

    @_quiet
    def died(self, report: dict[str, Any] | None) -> None:
        """Her death's post-mortem (client._record_post_mortem)."""
        if not report:
            return
        self._send_death(None)
        exp = self._exp
        self._death = {"since": self.monotonic(), "at": float(report["time"]), "data": {
            "map": report.get("map"), "x": report.get("x"), "y": report.get("y"),
            "cause": report.get("cause"), "exp_before": exp, "exp_after": None,
            "activity": self._doing[0] if self._doing else "",
            "subject": self._doing[1] if self._doing else ""}}

    # Samples.

    def _sample(self, what: Doing, place: tuple[str, int, int], exp: int,
                now: float, wall: float) -> None:
        if self._looked is not None and self._last is not None:
            spent = now - self._looked
            key = self._last[0]
            entry = self._spent.setdefault(key, [0.0, self._last])
            entry[0] += spent
            entry[1] = self._last
            self._sample_seconds += spent
        self._looked = now
        key = (what.activity, what.subject, place[0])
        changed = self._doing is not None and key != self._doing
        if self._sample_seconds >= SAMPLE_SECONDS or (
                changed and self._sample_seconds >= SAMPLE_LEAST_SECONDS):
            self._end_sample()
        self._doing = key
        stats = self.client.state.stats
        self._last = (key, place, exp, int(stats.get("level", 0) or 0),
                      int(stats.get("hp", 0) or 0), int(stats.get("sp", 0) or 0), wall)

    def _end_sample(self) -> None:
        """Queue the time since the last row, under what most of it went to."""
        if not self._spent or self._last is None:
            return
        (activity, subject, path), (_, seen) = max(
            self._spent.items(), key=lambda item: item[1][0])
        _, _, exp, level, hp, sp, wall = self._last
        self._put("sample", {
            "at": wall, "seconds": round(self._sample_seconds, 2), "run": self.run,
            "version": self.version, "activity": activity, "subject": subject,
            "map": path, "x": seen[1][1], "y": seen[1][2], "exp": exp, "level": level,
            "hp": hp, "sp": sp, "moved": self._moved, "squares": len(self._squares),
            "actions": dict(self._actions.most_common(TOP_ACTIONS))})
        self._spent, self._sample_seconds = {}, 0.0
        self._moved, self._squares = 0, set()
        self._actions = Counter()

    # Events.

    def _watch_death(self, exp: int, now: float) -> None:
        death = self._death
        if death is not None and (exp != death["data"]["exp_before"] or
                                  now - death["since"] >= DEATH_XP_SECONDS):
            self._send_death(exp)

    def _send_death(self, exp: int | None) -> None:
        death, self._death = self._death, None
        if death is not None:
            death["data"]["exp_after"] = exp
            self._event("death", death["data"], at=death["at"], keep=3)

    def _watch_trip(self, client: Any, engine: Any, now: float, wall: float) -> None:
        """Notice a trip that began or ended. Looking at what is under way,
        not at the places that end it, no end can be missed: an outcome,
        another phase taking over, a disconnect or a Stop."""
        from .navigation import FarmCircuitTask

        task = getattr(engine, "task", None)
        child = getattr(task, "child", None)
        circuit = next((found for found in (task, child)
                        if isinstance(found, FarmCircuitTask)), None)
        outing = getattr(task, "_outing", None)
        services = [] if circuit is None else [
            (name, service) for name, service in _services(circuit)
            if name != "_expedition_return"]
        key = outing if outing is not None else circuit if services else None
        playing = client.state.phase == "playing"
        trip = self._trip
        # Between two errands of one stretch no service is under way.
        between = (trip is not None and trip.kind == "town" and key is None and
                   circuit is trip.key and trip.pause <= TOWN_PAUSE_SECONDS)
        if trip is not None and trip.key is not key and not between:
            self._end_trip(now)
            trip = None
        self._settle(now)
        if trip is None:
            if key is None:
                return
            kind, label = ((outing.kind, outing.label) if outing is not None else
                           ("town", farm_name(circuit)))
            trip = self._trip = _Trip(kind, label, key,
                                      child if outing is not None else circuit, wall, now)
        if playing and now - trip.seen <= ERROR_GAP_SECONDS and self._looked is not None:
            trip.pause += now - trip.seen
            if key is not None:
                # A pause counts once another errand follows it.
                trip.seconds += trip.pause
                trip.pause = 0.0
        trip.seen = now
        if key is not None:
            trip.over = None
        elif trip.over is None:
            trip.over = (wall, _money(client))
        if trip.money is None:
            trip.money = _money(client)
        for name, service in services:
            trip.errands[name.lstrip("_").replace("_", "-")] = service

    def _end_trip(self, now: float) -> None:
        trip, self._trip = self._trip, None
        if trip is None:
            return
        self._settle(now, last=True)
        result, why = trip.outcome()
        event = {
            "at": trip.over[0] if trip.over else self.clock(),
            "kind": trip.kind, "label": trip.label, "started": trip.at,
            "seconds": round(trip.seconds, 1),
            "result": result, "why": why, "stops": trip.stops(),
            "errands": sorted(trip.errands), "money": None,
            "actions": dict(trip.actions.most_common(TOP_ACTIONS))}
        if trip.over is not None and None not in (trip.over[1], trip.money):
            event["money"] = trip.over[1] - trip.money
        if trip.money is None or event["money"] is not None:
            self._event("trip", event, at=event.pop("at"))
        else:
            self._ended = (event, trip.money, now + TRIP_MONEY_SECONDS)

    def _settle(self, now: float, *, last: bool = False, coins: bool = True) -> None:
        """Send the ended trip once her coins are known, or without them."""
        if self._ended is None:
            return
        event, before, until = self._ended
        money = _money(self.client) if coins else None
        if money is None and now < until and not last:
            return
        self._ended = None
        event["money"] = None if money is None else money - before
        self._event("trip", event, at=event.pop("at"))

    def _watch_farm(self, client: Any, engine: Any, now: float, wall: float) -> None:
        from .navigation import FarmCircuitTask

        task = getattr(engine, "task", None)
        circuit = next((found for found in (task, getattr(task, "child", None))
                        if isinstance(found, FarmCircuitTask)), None)
        if circuit is None:
            return
        spot = getattr(circuit, "spot", None) or {}
        farm = (farm_name(circuit), str(spot.get("path") or ""))
        if farm == self._farm:
            return
        before, self._farm = self._farm, farm
        self._event("farm-choice", {
            "farm": farm[0], "path": farm[1], "before": before[0] if before else "",
            "xp_hour": spot.get("xp_hour"), "held_back": _held_back(client, wall, now)})

    # Stalls.

    def _in_view(self) -> tuple[frozenset[str], bool, bool]:
        """The names of the others in view, whether a hostile is among them,
        and whether one of those has no name."""
        now = self.monotonic()
        at, names, hostile, nameless = self._view
        if now - at > 0.5:
            state = self.client.state
            own = plain(state.player_name)
            found = [(plain(obj.name), obj.is_friend) for _, _, obj in state.map.targets()]
            names = frozenset(name for name, _ in found if name and name != own)
            foes = [name for name, friend in found if not friend and name != own]
            hostile, nameless = bool(foes), "" in foes
            self._view = (now, names, hostile, nameless)
        return names, hostile, nameless

    def _watch_stall(self, what: Doing, place: tuple[str, int, int], exp: int,
                     now: float, wall: float) -> None:
        if self._exp is None or exp > self._exp:
            self._gained = now
        self._exp = exp
        anchor = self._anchor
        entered = not self._entries or self._entries[-1][1] != place[0]
        if entered:
            self._entries.append((now, place[0], _goal(self.engine)))
        if anchor is None or not _near(anchor, place):
            self._anchor, self._anchored = place, now
        if what.explained:
            self._explained = now
        self._watch_scene(what, now, wall, entered)
        if not entered and now - self._checked < CHECK_SECONDS:
            return
        self._checked = now
        rule, since = self._rule(now, what)
        if rule and (self._scene is None or RANK[rule] > RANK[self._scene.rule]):
            if rule == "idle" and _reported_wait(self.client, self.engine):
                self._explained = now
                return
            self._end_scene(rule)
            self._begin_scene(rule, now - since, what, place, now, wall)

    def _rule(self, now: float, what: Doing) -> tuple[str, float]:
        """The stall rule that holds now, the most telling first, and since
        when."""
        since = max(self._anchored, self._gained)
        still = now - since
        if still >= HELD_SECONDS and sum(
                at >= now - HELD_SECONDS for at in self._hits) >= HELD_HITS:
            return "held", since
        # A hunt at its door goes in and out on purpose (hunts.HuntTask, which
        # has limits of its own); its walk there is judged as any.
        door = what.activity == "hunt" and _goal(self.engine).startswith("farm:")
        if not door and now - self._gained >= PACING_SECONDS and self._pacing(now):
            return "pacing", now - PACING_SECONDS
        if self._entries and not door:
            _, path, goal = self._entries[-1]
            same = [at for at, *entry in self._entries
                    if entry == [path, goal] and at > self._gained and
                    now - at <= CIRCLING_SECONDS]
            # A fight along a map's edge crosses it often, but not for long.
            if len(same) >= CIRCLING_ENTRIES and same[-1] - same[0] >= CIRCLING_LEAST:
                return "circling", same[0]
        since = max(since, self._explained)
        if now - since >= IDLE_SECONDS:
            return "idle", since
        return "", now

    def _pacing(self, now: float, least: int = PACING_STEPS) -> bool:
        squares: set[tuple[str, int, int]] = set()
        count = 0
        for at, square in reversed(self._steps):
            if at < now - PACING_SECONDS:
                break
            count += 1
            squares.add(square)
            if len(squares) > PACING_SQUARES:
                return False
        return count >= least

    def _watch_scene(self, what: Doing, now: float, wall: float, entered: bool) -> None:
        """Whether the stall under way ended."""
        scene = self._scene
        if scene is None:
            return
        check = now - scene.checked >= CHECK_SECONDS
        if check:
            scene.checked = now
        if self._gained > scene.since:
            why = "xp"
        elif scene.rule == "circling":
            path, goal = self._entries[-1][1:]
            if entered and goal != scene.goal:
                why = "other goal"
            elif entered and path == scene.place[0]:
                scene.seen, scene.seen_at = now, wall
                return
            elif now - scene.seen > CIRCLING_SECONDS:
                why = "moved on"
            else:
                return
        elif scene.rule == "pacing":
            # Its squares may lie on two maps: the rule itself says when it
            # ended, and her last step until when it held.
            if not check:
                return
            if self._pacing(now, PACING_STEPS_ON):
                scene.seen_at, scene.seen = wall - (now - self._steps[-1][0]), self._steps[-1][0]
                return
            why = "moved on"
        elif self._anchored > scene.since:
            why = "moved on"
        elif scene.rule == "idle" and (what.explained or (
                check and _reported_wait(self.client, self.engine))):
            self._explained = now
            why = "waiting"
        elif scene.rule == "held" and what.explained and sum(
                at >= now - HELD_SECONDS for at in self._hits) < HELD_HITS:
            # The blows stopped, and she had a reason to stand there anyway.
            why = "waiting"
        else:
            scene.seen, scene.seen_at = now, wall
            return
        self._end_scene(why)

    def _begin_scene(self, rule: str, window: float, what: Doing,
                     place: tuple[str, int, int], now: float, wall: float) -> None:
        """A stall that has already lasted ``window`` seconds."""
        goal = self._entries[-1][2] if self._entries else ""
        found = self._recent.get((rule, place[0]))
        if found is not None and now - found.ended <= SCENE_REPEAT_SECONDS:
            # Again: the first scene's count and time go on.
            found.count += 1
            found.place, found.goal = place, goal
            found.since = found.seen = now
            window = min(window, now - found.ended)
            found.seconds += window
            if rule == "held":
                found.told += window
            found.at, found.seen_at = wall, wall
            self._scene = found
            self._update_scene(found, None, "")
            return
        while self._fired and now - self._fired[0] > 3600.0:
            self._fired.popleft()
        if len(self._fired) >= SCENES_AN_HOUR:
            self.dropped += 1
            # Known, so the same stall does not try again on every check.
            self._scene = _Scene("", rule, place, goal, wall, now)
            return
        self._fired.append(now)
        self._scene_number += 1
        scene = self._scene = _Scene(f"{self.run:.0f}-{self._scene_number}", rule,
                                     place, goal, wall, now)
        scene.seconds = window
        if rule == "held":
            # Why she stood there before the blows is not known.
            scene.told = window
        self._put("scene", {
            "key": scene.key, "at": wall - window, "rule": rule, "map": place[0],
            "x": place[1], "y": place[2], "run": self.run, "version": self.version,
            "activity": what.activity, "subject": what.subject, "ended": None,
            "seconds": round(window, 1), "count": 1, "reason": "",
            "data": self._snapshot(place, goal, now, wall, window)}, keep=2)

    def _snapshot(self, place: tuple[str, int, int], goal: str, now: float,
                  wall: float, window: float) -> dict[str, Any]:
        """What the thread needs of a scene, copied: the state moves on."""
        from .internals import task_tree

        client, state = self.client, self.client.state
        actions: Counter[str] = Counter()
        for at, counts in self._buckets:
            if at >= now - window - BUCKET_SECONDS:
                actions.update(counts)
        trail = [[round(at - now, 1), *square] for at, square in self._steps
                 if at >= now - window]
        m = state.map
        own, content = plain(state.player_name), getattr(client, "authored_content", None)
        creatures, players = [], 0
        for x, y, obj in m.targets():
            if plain(obj.name) == own:
                continue
            if is_player(obj, own, content):
                players += 1
            elif len(creatures) < SCENE_CREATURES:
                creatures.append([str(obj.name)[:TEXT_LIMIT], x - m.width // 2,
                                  y - m.height // 2, "friend" if obj.is_friend else ""])
        messages = [[entry[0], str(entry[3])[:TEXT_LIMIT]] for entry in
                    state.messages_since(state.message_count - 5 * SCENE_MESSAGES)
                    if entry[0] >= wall - window][-SCENE_MESSAGES:]
        return {
            "goal": goal, "steps": len(trail),
            "squares": len({tuple(row[1:]) for row in trail}),
            "unseen_blows": sum(at >= now - window for at in self._hits),
            "stats": {name: state.stats.get(name) for name in
                      ("exp", "level", "hp", "maxhp", "sp", "maxsp", "food")},
            "tasks": [[str(task.name)[:TEXT_LIMIT], str(getattr(task, "phase", "") or "")]
                      for task in task_tree(self.engine)[:10]],
            "context": str(getattr(client, "action_context", "") or "")[:TEXT_LIMIT],
            "actions": dict(actions.most_common(30)), "creatures": creatures,
            "players_in_view": players, "trail": trail[-SCENE_TRAIL:],
            "messages": messages}

    def _update_scene(self, scene: _Scene, ended: float | None, reason: str) -> None:
        if scene.key:
            self._put("scene-update", {
                "key": scene.key, "ended": ended, "seconds": round(scene.seconds, 1),
                "count": scene.count, "reason": reason}, keep=2)

    def _end_scene(self, why: str) -> None:
        scene, self._scene = self._scene, None
        if scene is None:
            return
        scene.seconds += max(0.0, scene.seen - scene.since)
        scene.ended = scene.seen
        if scene.key:
            self._recent[(scene.rule, scene.place[0])] = scene
            while len(self._recent) > 50:
                del self._recent[next(iter(self._recent))]
        self._update_scene(scene, scene.seen_at, why)
        minutes = int((scene.seconds - scene.told) // 60)
        if minutes >= LONG_STALL_MINUTES:
            scene.told = scene.seconds
            self.client.record_action(
                "long-stall", f"{scene.rule} for {minutes} min on {scene.place[0]}")

    # Ends.

    def _close(self, why: str, *, trip: bool = True, coins: bool = True) -> None:
        """She is gone (a disconnect, another character, the end): what was
        under way ends with her last look, and nothing is spread over the
        gap."""
        self._absorb()
        self._end_sample()
        self._end_scene(why)
        if trip:
            self._settle(self.monotonic(), last=True, coins=coins)
            self._end_trip(self.monotonic())
            self._settle(self.monotonic(), last=True, coins=coins)
        self._send_death(None)
        self._forget()

    # The thread.

    def start(self, terms: Callable[[], Iterable[str]],
              map_paths: Callable[[], Iterable[str]] = lambda: ()) -> None:
        """Begin to record. ``terms`` reads her private terms and is called
        on the thread; ``map_paths`` are the authored maps, never screened."""
        if self._thread is not None:
            return
        self._terms, self._map_paths = terms, map_paths
        self.run = self.clock()
        self._forget()
        self.active = True
        self._thread = threading.Thread(target=self._run, name="sera-activity", daemon=True)
        self._thread.start()

    def stop(self, terms: Iterable[str] | None = None) -> None:
        """End the record: a clean stop writes what is left. ``terms`` are
        her private terms now, since the loop no longer answers the thread.
        Without them nothing more is written: it would wait for itself."""
        if self._thread is None:
            return
        try:
            self._close("the bot stopped")
            self._models()
        except Exception:
            self._failed("stop")
        self.active = False
        self._stop.set()
        if terms is not None:
            known = list(terms)
            self._terms = lambda: known
            self.flush()

    def _run(self) -> None:
        self._models_at = self.monotonic() + MODELS_SECONDS
        while not self._stop.wait(FLUSH_SECONDS):
            try:
                if self.monotonic() >= self._models_at:
                    self._models_at = self.monotonic() + MODELS_SECONDS
                    self._models()
                self.flush()
            except Exception:
                self._failed("flush")

    def _models(self) -> None:
        """Every model user's counters (since the bot started) as one row."""
        users = {}
        for name in MODEL_USERS:
            user = getattr(self.client, name, None)
            if not callable(getattr(user, "status", None)):
                continue
            status = user.status()
            if status.get("active"):
                users[name] = {"model": str(status.get("model") or ""), **{
                    key: int(status[key]) for key in MODEL_COUNTERS
                    if isinstance(status.get(key), int)}}
        if users:
            self._event("models", {"users": users})

    def flush(self) -> bool:
        """Screen and write what is pending; whether nothing is left over.
        Never on the loop while she plays."""
        with self._lock:
            # Only these: a name she learns while the terms are read may be
            # in a later row.
            due = list(self._pending)
        try:
            if self._terms is None:
                raise RuntimeError("her private terms are not known yet")
            # Before the lock: a stop must never wait for this answer, which
            # the loop itself gives.
            terms = list(self._terms())
        except (sqlite3.Error, OSError, TimeoutError, RuntimeError,
                concurrent.futures.CancelledError) as error:
            self._not_written(error)
            return False
        with self._writing:
            with self._lock:
                asked = {id(entry) for entry in due}
                entries = [entry for entry in self._pending if id(entry) in asked]
                self._pending = [entry for entry in self._pending if id(entry) not in asked]
            groups: dict[str, list[dict[str, Any]]] = {}
            for entry in entries:
                groups.setdefault(entry["character"], []).append(entry)
            return all([self._flush(character, rows, terms)
                        for character, rows in groups.items()])

    def _not_written(self, error: BaseException) -> None:
        if not self._write_warned and not self._stop.is_set():
            self._write_warned = True
            log.warning("activity record not written yet (retrying): %s",
                        error or type(error).__name__)

    def _flush(self, character: str, entries: list[dict[str, Any]],
               terms: list[str]) -> bool:
        waiting, bad = self._try(character, entries, terms), 0
        if waiting is None:
            # One of them can never be written: the others go without it.
            waiting = []
            for index, entry in enumerate(entries):
                left = self._try(character, [entry], terms)
                if left is None:
                    bad += 1
                elif left:
                    waiting = entries[index:]
                    break
        self.dropped += bad
        self.written += len(entries) - len(waiting) - bad
        if waiting:
            with self._lock:
                self._pending[:0] = waiting
                self._trim()
        else:
            self._write_warned = False
        return not waiting and not bad

    def _try(self, character: str, entries: list[dict[str, Any]],
             terms: list[str]) -> list[dict[str, Any]] | None:
        """Write them: [] when done, all of them when the database is locked
        or full (next time), None when one of them is bad."""
        try:
            self._write(character, entries, terms)
        except (sqlite3.OperationalError, OSError) as error:
            self._not_written(error)
            return entries
        except Exception:
            self._failed("write")
            return None
        return []

    def _write(self, character: str, entries: list[dict[str, Any]],
               terms: list[str]) -> None:
        from .controls import Screen

        screen = Screen(terms, self._map_paths())
        rows: dict[str, list[dict[str, Any]]] = {}
        for entry in entries:
            row = {key: value if key in ("key", "version") else screen.value(value)
                   for key, value in entry["row"].items()}
            if entry["kind"] == "scene":
                row["data"] = fit(row["data"])
            rows.setdefault(entry["kind"], []).append(row)
        self.client._memory_store().record_activity(
            character, samples=rows.get("sample", ()), events=rows.get("event", ()),
            scenes=rows.get("scene", ()), updates=rows.get("scene-update", ()),
            now=self.clock(), timeout=WRITE_TIMEOUT)


def _near(one: tuple[str, int, int], other: tuple[str, int, int]) -> bool:
    return (one[0] == other[0] and
            max(abs(one[1] - other[1]), abs(one[2] - other[2])) <= NEAR)


def fit(data: dict[str, Any], limit: int = SCENE_BYTES) -> dict[str, Any]:
    """A scene's data cut to ``limit`` bytes of JSON: the older half of its
    trail and messages goes first, as often as needed."""
    data = dict(data)
    while len(json.dumps(data, ensure_ascii=False, default=str).encode(
            "utf-8", "replace")) > limit:
        key = max(("trail", "messages", "creatures", "tasks"),
                  key=lambda name: len(json.dumps(data.get(name) or [], default=str)))
        rows = data.get(key) or []
        if not rows:
            return {"trimmed": True}
        data[key] = rows[(len(rows) + 1) // 2:]
        data["trimmed"] = True
    return data
