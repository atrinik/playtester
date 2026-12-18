"""Dashboard alerts: what needs the operator's attention right now.

Raised for repeated deaths, starvation, an idle character that cannot reach
food, a character that is stuck while autoplay runs, a lost connection, a
task engine whose steps keep failing, and an event loop that stalled. Autoplay adds its own while farming
is unsafe, and its non-blocking recall note (AutoplayTask.recovery_alerts),
and a warning note while the farm spot it farms rates dangerous by the
analyzer's encounter model (``farm_encounter``).
The client keeps a ``ProgressWatch`` current; the dashboard serves the active
alerts on every live poll.
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any, Iterable

from .hunger import food_obsolete

DEATH_WINDOW_SECONDS = 3600.0
REPEATED_DEATHS = 2
STUCK_SECONDS = 20 * 60.0
DISCONNECTED_SECONDS = 180.0
# Below this food level, with at most one meal left, she must go and get
# food (navigation.hungry).
HUNGRY_FOOD = 180
# An idle character's failed food trip stays alerted this long unless she
# eats since; IdleSurvival retries at most hourly.
IDLE_FOOD_ALERT_SECONDS = 2 * 3600.0
IDLE_HUNGER_ACTIONS = ("idle-hunger", "idle-hunger-fed", "idle-hunger-failed")
# Consecutive failed task engine steps before the engine-error alert, and
# how long they last before it turns critical. A failing step runs no task
# and no idle survival, so she stands there.
ENGINE_ERROR_STEPS = 5
ENGINE_ERROR_CRITICAL_SECONDS = 10 * 60.0
# An event-loop stall (planner.LoopWatchdog: nothing ran, not even her
# safety or the connection) stays alerted this long.
LOOP_STALL_ACTION = "event-loop-stall"
LOOP_STALL_ALERT_SECONDS = 15 * 60.0
# The alert groups the window's stalls by a short source label
# (stall_source) in at most this many parts, the last perhaps "other".
LOOP_STALL_GROUPS = 3
# What held the loop, by the innermost STALL_SOURCE_FRAMES project frames
# of a stall's "blocked in" stack (LoopWatchdog): the first rule, in this
# order, that one of them matches. (file, function prefix or "", label).
STALL_SOURCE_FRAMES = 3
STALL_SOURCES = (
    ("client.py", "_lore", "lore books"),
    ("client.py", "lore_", "lore books"),
    ("pathfinding.py", "", "route checks"),
    ("navigation.py", "local_path", "route checks"),
    ("navigation.py", "_transition", "route checks"),
    ("navigation.py", "_expand_component_states", "route checks"),
    ("navigation.py", "_component_states", "route checks"),
    ("memory.py", "route_", "route memory"),
    ("route_costs.py", "", "route memory"),
    ("route_events.py", "", "route memory"),
    ("route_shadow.py", "", "route memory"),
    ("equipment.py", "", "equipment"),
    ("tasks.py", "equipment", "equipment"),
    ("model.py", "inventory", "inventory"),
    ("unlocks.py", "carried_objects", "inventory"),
    ("client.py", "_handle_map", "map updates"),
    ("web_server.py", "", "dashboard"),
    ("internals.py", "", "dashboard"),
)
_STALL_LAG = re.compile(r"^(\d+(?:\.\d+)?)s late")
# The stack is the record's last cause (LoopWatchdog.observe); a record cut
# at its DETAIL_LIMIT has no samples suffix and perhaps half a last frame.
_STALL_STACK = re.compile(r"; blocked in (.+?)( \(\d+/\d+ samples\))?$")
_STALL_FRAME = re.compile(r"^(\S+?):\d+ (\S+)$")
# Her own modules: a stack's other frames (the standard library's, a
# lambda's "<string>") are what her code called, not who called it.
_PROJECT_FILES = frozenset(path.name for path in Path(__file__).parent.glob("*.py")
                           if path.name != "__init__.py")
# Only file names are sampled, and asyncio's tasks.py shares hers: a
# fallback label skips the event loop's own frames, by file and function
# (her own _run or _step, in other files, are kept).
_LOOP_FRAMES = frozenset((
    ("tasks.py", "__step"), ("tasks.py", "__wakeup"), ("tasks.py", "__step_run_and_handle_result"),
    ("base_events.py", "_run_once"), ("base_events.py", "run_forever"),
    ("base_events.py", "run_until_complete"), ("events.py", "_run")))



class ProgressWatch:
    """When experience, position and the connection last changed."""

    def __init__(self, now: float | None = None):
        now = time.time() if now is None else now
        self.exp: Any = None
        self.exp_changed_at = now
        self.position: tuple | None = None
        self.moved_at = now
        self.disconnected_since: float | None = None

    def observe(self, state: Any, now: float | None = None) -> None:
        now = time.time() if now is None else now
        phase = getattr(state, "phase", "")
        m = getattr(state, "map", None)
        # A reconnect swaps in an empty placeholder map and clears stats; only
        # a playing character on a real map can move or gain experience.
        if phase == "playing" and getattr(m, "path", ""):
            exp = (getattr(state, "stats", {}) or {}).get("exp")
            if exp != self.exp:
                self.exp, self.exp_changed_at = exp, now
            position = (m.path, getattr(m, "world_x", 0), getattr(m, "world_y", 0))
            if position != self.position:
                self.position, self.moved_at = position, now
        if phase == "playing":
            self.disconnected_since = None
        elif phase == "disconnected" and self.disconnected_since is None:
            # Reconnect attempts pass through connecting/login phases; the
            # outage lasts until she is playing again.
            self.disconnected_since = now


def death_count(decisions: Iterable[dict], since: float) -> int:
    """Deaths recorded since ``since``.

    kill_player (server types/player.c) sends one notice per defeat, so each
    death record is one death. The client keeps each in its own record, with
    its own time; only a record persisted before that carries a ``count``.
    """
    return sum(max(1, int(record.get("count", 1) or 1))
               for record in decisions
               if isinstance(record, dict) and record.get("action") == "death" and
               float(record.get("time", 0.0) or 0.0) >= since)


def idle_food_failure(decisions: Iterable[dict], now: float) -> dict | None:
    """The idle survival guard's latest outcome, when it is a recent failure.

    Eating or a new trip since the failure clears it; ``active`` also
    clears it once her live state no longer needs food.
    """
    latest = None
    for record in decisions:
        if (isinstance(record, dict) and
                record.get("action") in IDLE_HUNGER_ACTIONS and
                (latest is None or float(record.get("time", 0.0) or 0.0) >=
                 float(latest.get("time", 0.0) or 0.0))):
            latest = record
    if (latest is None or latest.get("action") != "idle-hunger-failed" or
            now - float(latest.get("time", 0.0) or 0.0) >=
            IDLE_FOOD_ALERT_SECONDS):
        return None
    return latest


def stall_source(detail: str) -> str:
    """A short label for what held the loop in one event-loop-stall
    record: the STALL_SOURCES label of its innermost project frames, else
    the innermost project frame as "file:function" (any frame without
    one; the event loop's own frames, _LOOP_FRAMES, only when no other
    frame is left), else "gc" for a stall with only collection time,
    else "unsampled"."""
    detail = str(detail or "")
    stack = _STALL_STACK.search(detail)
    parts = [part.strip() for part in stack.group(1).split(" < ")] if stack else []
    if stack and not stack.group(2):
        parts = parts[:-1]   # cut at the record's limit: perhaps half a name
    frames = []
    for part in parts:
        match = _STALL_FRAME.match(part)
        if match is not None:
            frames.append((match.group(1), match.group(2)))
    own = [frame for frame in frames if frame[0] in _PROJECT_FILES]
    for file, prefix, label in STALL_SOURCES:
        if any(name == file and function.startswith(prefix)
               for name, function in own[:STALL_SOURCE_FRAMES]):
            return label
    def named(found):
        return [frame for frame in found if frame not in _LOOP_FRAMES]

    fallback = named(own) or own or named(frames) or frames
    if fallback:
        return "{}:{}".format(*fallback[0])
    return "gc" if "; gc " in detail else "unsampled"


def loop_stall_text(decisions: Iterable[dict], now: float) -> tuple[str, str] | None:
    """The loop-stall alert's text and detail, or None without a stall in
    LOOP_STALL_ALERT_SECONDS: the window's stalls grouped by stall_source,
    largest first, the last stall's lag; the detail is the last stall's
    whole record."""
    latest, groups = None, {}
    for record in decisions:
        if (isinstance(record, dict) and record.get("action") == LOOP_STALL_ACTION and
                now - float(record.get("time", 0.0) or 0.0) < LOOP_STALL_ALERT_SECONDS):
            label = stall_source(record.get("detail", ""))
            groups[label] = groups.get(label, 0) + max(1, int(record.get("count", 1) or 1))
            if (latest is None or float(record.get("time", 0.0) or 0.0) >=
                    float(latest.get("time", 0.0) or 0.0)):
                latest = record
    if latest is None:
        return None
    detail = str(latest.get("detail", ""))
    lag = _STALL_LAG.match(detail)
    last = f"last {lag.group(1)} s late" if lag else "last just now"
    ranked = sorted(groups.items(), key=lambda item: (-item[1], item[0]))
    total = sum(groups.values())
    if total == 1:
        return f"Event loop stalled: {ranked[0][0]} ({last})", detail
    # At most LOOP_STALL_GROUPS parts, "other" being the last of them.
    shown = (ranked if len(ranked) <= LOOP_STALL_GROUPS
             else ranked[:LOOP_STALL_GROUPS - 1])
    parts = [f"{count} {label}" for label, count in shown]
    rest = total - sum(count for _, count in shown)
    if rest:
        parts.append(f"{rest} other")
    return f"Event loop stalls: {', '.join(parts)} ({last})", detail


def active(state: Any, decisions: Iterable[dict], watch: ProgressWatch, *,
           autoplay_started_at: float | None, task_running: bool = False,
           engine_error: dict | None = None,
           waiting_explained: bool = False,
           farm_encounter: str = "",
           now: float | None = None) -> list[dict[str, str]]:
    """The alerts that apply right now, most severe first.

    ``autoplay_started_at`` is when the running autoplay task started, or
    None when autoplay is not running; ``task_running`` is whether any task
    runs; ``engine_error`` is the task engine's run of failed steps
    (``error``, ``count``, ``since``), or None. ``waiting_explained``:
    autoplay's recovery phase waits at her savebed on a blocker it alerts
    itself (cure-unfunded and the like), so no stuck alert; a stalled
    errand still raises one. ``farm_encounter``: the encounter warning for
    the circuit autoplay farms now (farm_analyzer.encounter_warning, kept
    by FarmCircuitTask._note_encounter), "" for none; it never blocks.
    """
    now = time.time() if now is None else now
    alerts: list[dict[str, str]] = []
    if engine_error and int(engine_error.get("count", 0)) > ENGINE_ERROR_STEPS:
        since = float(engine_error.get("since", now) or now)
        minutes = int(max(0.0, now - since) // 60)
        alerts.append({
            "id": "engine-error",
            "level": ("critical" if now - since >= ENGINE_ERROR_CRITICAL_SECONDS
                      else "warn"),
            "text": (f"Task engine failing: {engine_error['count']} steps in a "
                     f"row for {minutes} min: {engine_error.get('error', '')}")})
    if (watch.disconnected_since is not None and
            now - watch.disconnected_since >= DISCONNECTED_SECONDS):
        minutes = int((now - watch.disconnected_since) // 60)
        alerts.append({"id": "disconnected", "level": "critical",
                       "text": f"Disconnected for {minutes} min"})
    deaths = death_count(decisions, now - DEATH_WINDOW_SECONDS)
    if deaths >= REPEATED_DEATHS:
        alerts.append({"id": "deaths", "level": "critical",
                       "text": f"{deaths} deaths in the last hour"})
    stats = getattr(state, "stats", {}) or {}
    # Where food is obsolete (hunger.food_obsolete) food 0 does nothing.
    hunger_matters = not food_obsolete(state)
    if (hunger_matters and
            getattr(state, "phase", "") == "playing" and "food" in stats and
            int(stats.get("food") or 0) <= 0):
        alerts.append({"id": "starving", "level": "critical",
                       "text": "Starving: food is 0"})
    # Only while she is still idle and still needs food: fed by hand, or by
    # a task the operator started, the failure no longer matters.
    failure = (idle_food_failure(decisions, now)
               if hunger_matters and not task_running and
               getattr(state, "phase", "") == "playing" and "food" in stats and
               int(stats.get("food") or 0) < HUNGRY_FOOD else None)
    if failure is not None:
        alerts.append({"id": "idle-food", "level": "critical",
                       "text": "Idle and cannot reach food: "
                               f"{failure.get('detail', '')}"})
    stall = loop_stall_text(decisions, now)
    if stall is not None:
        # The top bar shows the grouped text; the last stack is its detail.
        alerts.append({"id": "loop-stall", "level": "warn",
                       "text": stall[0], "detail": stall[1]})
    if autoplay_started_at is not None and getattr(state, "phase", "") == "playing":
        # Inactivity before this autoplay run started is not being stuck.
        since = max(watch.exp_changed_at, watch.moved_at, autoplay_started_at)
        if not waiting_explained and now - since >= STUCK_SECONDS:
            alerts.append({"id": "stuck", "level": "warn",
                           "text": f"No XP or movement for {int((now - since) // 60)} min"})
        # Since 2026-12-05 a warned spot is farmed only as the fallback
        # when none passes (navigation._analyzer_farm_choice); it warns.
        if farm_encounter:
            alerts.append({"id": "farm-encounter", "level": "warn",
                           "text": "Farm spot rated dangerous by the encounter model: "
                                   + farm_encounter})
    return alerts
