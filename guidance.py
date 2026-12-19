"""The owner's guidance from the dashboard chat with Sera (owner decisions,
2026-12-18, revisions 2 and 3 of the chat design; docs/CHAT.md).

Four kinds, each kept in her memory (``sera_guidance``) and shown, with a
Remove button, on the dashboard's Sera tab:

``hint``
    "Check out this place": a low-risk scheduled goal. Autoplay walks there
    between tasks or between farm pulls, when it would start an optional
    trip anyway (``next_hint``, autoplay.AutoplayTask._start_owner_hint),
    and records how it went. Each hint is tried at most ``HINT_TRIES``
    times.
``goal``
    Standing guidance. Its text is what the model-made choices are told
    (``goal_texts``, read as ``client.owner_goals``); an optional farming
    objective is what her farming follows while the goal lasts
    (``GameState.owner_goal_objective``, read by
    navigation.effective_farm_objective; depletion still forces "safety").
``fact``
    A *told* fact: something the owner says is true. Kept apart from what
    she saw (her ``facts`` table never holds one), at confidence at most
    ``TOLD_CONFIDENCE``. She tries to verify it: one naming an authored
    map adds a hint to go and look, and one naming a subject is marked
    ``seen`` once a fact of her own names it (``verify``). Like the
    interpreter's hypotheses, nothing that plans a route, fights, files
    feedback or judges a hint reads told facts.
``override``
    An owner override of a gameplay safety rule (Revision 3): explicit,
    scoped, expiring. It is created only when the owner confirms a
    proposal on the dashboard, never by the model alone. It matches PR E's
    ``choices.OwnerOverride`` and the store answers ``choices.OwnerOverrides``
    (``active``, ``consume``), so model-made choices read it once both
    land. The broker's threshold applier lifts her heal and flee lines
    from a ``threshold`` one (choices.apply_threshold_overrides). A used
    one-shot stays removable until it expires, which ends the farm hold
    it left (``revoked``). It never relaxes ordinary-player-only play, the operator
    assist, feedback screening or credentials: ``OVERRIDE_KINDS`` has no
    such kind.

Every item records the owner chat message it came from (``owner_turn``)
and that message, screened (``owner_words``), and the text of every goal,
hint note and told fact *is* that message, word for word (owner decision,
2026-12-19, "Confirm redirects"): the model only fills structured fields,
checked here as values (``validate_hint``, ``validate_goal``,
``validate_fact``). A redirect (a hint's walk, a goal's farming
objective, a fact's walk to go and look) is stored only when the owner
confirms its card (sera_chat); a plain goal, a told fact without a map
and a removal are stored at once.

The store keeps every row in memory under a lock that is held for
in-memory work only, never across the database: a change queues a
snapshot of its row, and a writer thread (or the chat's own thread, which
can wait) writes the snapshots in order outside the lock. The tick loop
(``apply``, ``overrides``, ``next_hint``, ``hint_finished``, ``consume``)
never waits for the database once the rows are loaded; a failed write
keeps the change in memory and is retried with the next one (logged).
"""

from __future__ import annotations

import copy
import logging
import re
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

log = logging.getLogger(__name__)

KINDS = ("hint", "goal", "fact", "override")
ACTIVE, DONE, FAILED, REMOVED, EXPIRED, USED, SEEN = (
    "active", "done", "failed", "removed", "expired", "used", "seen")
TEXT_LIMIT = 300
WORDS_LIMIT = 300
HINT_HOURS, HINT_MAX_HOURS = 24.0, 7 * 24.0
GOAL_HOURS, GOAL_MAX_HOURS = 72.0, 30 * 24.0
FACT_HOURS, FACT_MAX_HOURS = 7 * 24.0, 30 * 24.0
# A told fact is a hypothesis: never more sure than the interpreter's.
TOLD_CONFIDENCE = 0.5
HINT_TRIES = 2
HINT_RETRY_SECONDS = 15 * 60.0
# A hint refused as dangerous waits 15, then 30 minutes; the third ends it.
HINT_WAITS = 3
ACTIVE_LIMIT = 30
# The longest a write from the tick loop or a request waits for a locked
# database (seconds); the chat thread waits longer.
LOOP_TIMEOUT = 0.25
THREAD_TIMEOUT = 5.0
GOALS_LIMIT = 5

# Owner overrides (Revision 3). "threshold" lifts a SafetyPolicy line
# (heal_below, flee_below) to ``value``; the rest are PR E's choice kinds:
# an override picks an option (``pick``) or lifts a bound (``lift``).
THRESHOLD = "threshold"
THRESHOLDS = ("heal_below", "flee_below")
THRESHOLD_RANGE = (0.0, 0.95)
CHOICE_KINDS = ("examine", "conclusion", "gear", "farm", "build")
OVERRIDE_KINDS = (THRESHOLD, *CHOICE_KINDS)
ONCE_MAX_MINUTES = 60.0
STANDING_MAX_MINUTES = 7 * 24 * 60.0
OVERRIDE_MINUTES = 60.0


class GuidanceError(ValueError):
    """Refused guidance; the message is safe to show the model and owner."""


@dataclass(frozen=True)
class Override:
    """One owner override, the shape of PR E's ``choices.OwnerOverride``."""

    kind: str
    scope: str = "*"
    pick: str = ""
    lift: str = ""
    value: float | None = None
    once: bool = False
    expires_at: float | None = None
    note: str = ""
    id: str = field(default_factory=lambda: secrets.token_hex(6))

    def live(self, now: float) -> bool:
        return self.expires_at is None or now < self.expires_at

    def covers(self, kind: str, key: str) -> bool:
        return self.kind == kind and self.scope in ("*", key)


def _text(value: Any, limit: int = TEXT_LIMIT) -> str:
    return " ".join(str(value or "").split())[:limit]


def _hours(value: Any, default: float, maximum: float) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        raise GuidanceError("hours must be a number")
    if not 0 < value <= maximum:
        raise GuidanceError(f"hours must be above 0 and at most {maximum:g}")
    return float(value)


def validate_override(spec: dict[str, Any]) -> dict[str, Any]:
    """The canonical override fields of ``spec``, or GuidanceError."""
    if not isinstance(spec, dict):
        raise GuidanceError("an override must be an object")
    kind = str(spec.get("kind") or "")
    if kind not in OVERRIDE_KINDS:
        raise GuidanceError("an override lifts one of her gameplay safety rules: kind must "
                            "be one of " + ", ".join(OVERRIDE_KINDS) + " (ordinary-player "
                            "play, the operator assist, feedback screening and credentials "
                            "are never overridden)")
    scope = _text(spec.get("scope") or "*", 120) or "*"
    pick, lift = _text(spec.get("pick"), 80), _text(spec.get("lift"), 80)
    value = spec.get("value")
    once = bool(spec.get("once", False))
    if kind == THRESHOLD:
        if once:
            # A threshold holds for every step until it ends: there is no
            # single decision to spend it on.
            raise GuidanceError("a threshold override is standing: give minutes, "
                                "not once")
        if lift not in THRESHOLDS:
            raise GuidanceError("a threshold override lifts heal_below or flee_below")
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
            raise GuidanceError("a threshold override needs value, a fraction of her HP")
        low, high = THRESHOLD_RANGE
        if not low <= float(value) <= high:
            raise GuidanceError(f"value must be from {low:g} to {high:g}")
        if scope != "*":
            raise GuidanceError("a threshold override covers every fight (scope '*')")
        pick, value = "", float(value)
    else:
        if bool(pick) == bool(lift):
            raise GuidanceError("a choice override gives either pick or lift")
        value = None
    minutes = spec.get("minutes", OVERRIDE_MINUTES)
    limit = ONCE_MAX_MINUTES if once else STANDING_MAX_MINUTES
    if isinstance(minutes, bool) or not isinstance(minutes, (int, float)) or \
            not 0 < minutes <= limit:
        raise GuidanceError(f"minutes must be above 0 and at most {limit:g}: every "
                            "override ends")
    return {"kind": kind, "scope": scope, "pick": pick, "lift": lift, "value": value,
            "once": once, "minutes": float(minutes), "note": _text(spec.get("note"), 200)}


def validate_hint(graph: Any, destination: Any, *, x: Any = None, y: Any = None,
                  hours: Any = None) -> dict[str, Any]:
    """A hint's fields, checked as values (an authored map, tile numbers,
    hours in range), or GuidanceError."""
    destination = str(destination or "").strip()
    if destination not in getattr(graph, "nodes", {}):
        raise GuidanceError(f"{destination or '(empty)'} is not an authored map path; "
                            "use one from get_routes")
    if (x is None) != (y is None):
        raise GuidanceError("give x and y together, or neither")
    for value in (x, y):
        if value is not None and (isinstance(value, bool) or not isinstance(value, int)
                                  or value < 0):
            raise GuidanceError("x and y are tile numbers")
    return {"destination": destination, "x": x, "y": y,
            "hours": _hours(hours, HINT_HOURS, HINT_MAX_HOURS)}


def validate_goal(*, objective: Any = "", hours: Any = None) -> dict[str, Any]:
    from .farm_analyzer import OBJECTIVES
    objective = str(objective or "")
    if objective and objective not in OBJECTIVES:
        raise GuidanceError("objective must be one of " + ", ".join(OBJECTIVES))
    return {"objective": objective, "hours": _hours(hours, GOAL_HOURS, GOAL_MAX_HOURS)}


def validate_fact(graph: Any, *, subject: Any = "", map_path: Any = "",
                  hours: Any = None) -> dict[str, Any]:
    map_path = str(map_path or "").strip()
    if map_path and map_path not in getattr(graph, "nodes", {}):
        raise GuidanceError(f"{map_path} is not an authored map path")
    return {"subject": _text(subject, 80), "map": map_path,
            "hours": _hours(hours, FACT_HOURS, FACT_MAX_HOURS)}


def describe_redirect(tool: str, spec: dict[str, Any]) -> str:
    """What a redirect card changes, exactly: the walk or the objective,
    and for how long."""
    hours = f"for {float(spec['hours']):g} h"
    if tool == "add_hint":
        where = spec["destination"]
        if spec.get("x") is not None:
            where += f" ({spec['x']}, {spec['y']})"
        return f"Walk: check out {where} when an optional trip is safe, {hours}"
    if tool == "set_goal":
        return f"Farming objective: {spec['objective']}, {hours}"
    return (f"Walk: check out {spec['map']} to verify a told fact, "
            f"{min(float(spec['hours']), HINT_MAX_HOURS):g} h; the fact is kept "
            f"{float(spec['hours']):g} h")


def describe(row: dict[str, Any]) -> str:
    """One line for the guidance list and the model."""
    data = row.get("data") or {}
    kind = row.get("kind")
    if kind == "hint":
        where = data.get("destination", "")
        if data.get("x") is not None:
            where += f" ({data['x']}, {data['y']})"
        return f"Check out {where}" + (f": {data['note']}" if data.get("note") else "")
    if kind == "goal":
        return data.get("text", "") + (f" (farming for {data['objective']})"
                                       if data.get("objective") else "")
    if kind == "fact":
        return f"Told: {data.get('text', '')} (unverified, {data.get('confidence', 0):.0%})"
    if kind == "override":
        o = data.get("override") or {}
        what = (f"{o.get('lift')} at {float(o.get('value') or 0):.0%} HP"
                if o.get("kind") == THRESHOLD else
                f"{o.get('kind')} {o.get('scope')}: " +
                (f"pick {o.get('pick')}" if o.get("pick") else f"lift {o.get('lift')}"))
        return f"Override: {what}" + (" (once)" if o.get("once") else "")
    return kind or ""


class GuidanceStore:
    """Her guidance, in memory, written through to her memory database."""

    def __init__(self, memory: Callable[[], Any], character: Callable[[], str], *,
                 clock: Callable[[], float] = time.time):
        self._memory, self._character, self.clock = memory, character, clock
        # Held for in-memory work only: never across a database call.
        self._lock = threading.RLock()
        self._rows: dict[str, dict[str, Any]] = {}
        self._loaded_for = ""
        self._load_retry_at = 0.0
        # Row snapshots waiting to be written, by id, with their character;
        # _write_lock keeps the writes in order.
        self._pending: dict[str, tuple[str, dict[str, Any]]] = {}
        self._write_lock = threading.Lock()
        self._wake = threading.Event()
        self._writer: threading.Thread | None = None

    # -- loading and writing --------------------------------------------------

    def _ensure(self, timeout: float = LOOP_TIMEOUT) -> str:
        character = str(self._character() or "")
        if not character:
            return ""
        with self._lock:
            if self._loaded_for == character:
                return character
            if time.monotonic() < self._load_retry_at:
                return ""
        # The first read is outside the lock: another caller reads the
        # (empty) rows meanwhile instead of waiting.
        try:
            rows = self._memory().guidance_rows(character, timeout=timeout)
        except (OSError, sqlite3.Error) as error:
            with self._lock:
                self._load_retry_at = time.monotonic() + 5.0
            log.warning("owner guidance unreadable (retrying): %s", error)
            return ""
        with self._lock:
            if self._loaded_for != character:
                self._rows = {row["id"]: row for row in rows}
                self._loaded_for = character
            return character

    def _queue(self, row: dict[str, Any]) -> None:
        """Queue ``row``'s snapshot for writing (call with the lock held)."""
        self._pending[row["id"]] = (self._loaded_for, copy.deepcopy(row))

    def _kick(self) -> None:
        """Have the writer thread write what is queued: never waits."""
        with self._lock:
            if not self._pending:
                return
            if self._writer is None or not self._writer.is_alive():
                self._writer = threading.Thread(target=self._write_loop,
                                                name="guidance-writer", daemon=True)
                self._writer.start()
        self._wake.set()

    def _write_loop(self) -> None:
        while True:
            self._wake.wait(30.0)
            self._wake.clear()
            try:
                self.flush(THREAD_TIMEOUT)
            except Exception:   # the writer never dies; flush keeps the rows
                log.exception("owner guidance writer failed; retrying")
            with self._lock:
                if not self._pending:
                    # Idle: the next change starts a new writer.
                    self._writer = None
                    return

    def flush(self, timeout: float = THREAD_TIMEOUT) -> bool:
        """Write every queued snapshot, in order, outside the store lock;
        whether all were written. Waits for another flush in progress. A
        failed write keeps that snapshot and every one after it queued
        (unless a newer snapshot of the row is queued meanwhile): retried
        with the next change, or by the writer thread."""
        with self._write_lock:
            while True:
                with self._lock:
                    batch, self._pending = self._pending, {}
                if not batch:
                    return True
                items = list(batch.items())
                for index, (item_id, (character, row)) in enumerate(items):
                    try:
                        self._memory().save_guidance(character, row, timeout=timeout)
                    except Exception as error:
                        log.warning("owner guidance %s not saved: %s", item_id, error)
                        with self._lock:
                            for key, value in items[index:]:
                                self._pending.setdefault(key, value)
                        return False

    def _expire(self, now: float) -> None:
        """Mark ended items expired (call with the lock held)."""
        for row in list(self._rows.values()):
            if (row["status"] == ACTIVE and row.get("expires_at") is not None
                    and now >= float(row["expires_at"])):
                row.update(status=EXPIRED, updated_at=now)
                self._queue(row)

    def _add(self, kind: str, data: dict[str, Any], hours: float, *, owner_turn: int,
             owner_words: str, timeout: float) -> dict[str, Any]:
        if not self._ensure(timeout):
            raise GuidanceError("no character is loaded yet")
        now = self.clock()
        with self._lock:
            self._expire(now)
            if sum(row["status"] == ACTIVE for row in self._rows.values()) >= ACTIVE_LIMIT:
                raise GuidanceError(f"at most {ACTIVE_LIMIT} guidance items at once: "
                                    "remove one first")
            row = {"id": f"{kind[0]}-{secrets.token_hex(5)}", "kind": kind,
                   "created_at": now, "updated_at": now, "expires_at": now + hours * 3600,
                   "status": ACTIVE,
                   "data": {**data, "owner_turn": int(owner_turn),
                            "owner_words": _text(owner_words, WORDS_LIMIT)}}
            self._rows[row["id"]] = row
            self._queue(row)
            made = copy.deepcopy(row)
        self._settle(timeout)
        return made

    def _settle(self, timeout: float) -> None:
        """Write now from a thread that may wait (the chat's, a request's
        worker); the tick loop's changes go to the writer thread."""
        if timeout > LOOP_TIMEOUT:
            self.flush(timeout)
        else:
            self._kick()

    # -- the chat's side --------------------------------------------------------

    def add_hint(self, graph: Any, destination: Any, *, x: Any = None, y: Any = None,
                 note: Any = "", hours: Any = None, owner_turn: int, owner_words: str,
                 because: str = "", timeout: float = THREAD_TIMEOUT) -> dict[str, Any]:
        spec = validate_hint(graph, destination, x=x, y=y, hours=hours)
        data = {"destination": spec["destination"], "x": spec["x"], "y": spec["y"],
                "note": _text(note), "tries": 0, "outcome": ""}
        if because:
            data["because"] = because
        return self._add("hint", data, spec["hours"],
                         owner_turn=owner_turn, owner_words=owner_words, timeout=timeout)

    def add_goal(self, text: Any, *, objective: Any = "", hours: Any = None,
                 owner_turn: int, owner_words: str,
                 timeout: float = THREAD_TIMEOUT) -> dict[str, Any]:
        text = _text(text)
        if not text:
            raise GuidanceError("a goal needs its text")
        spec = validate_goal(objective=objective, hours=hours)
        return self._add("goal", {"text": text, "objective": spec["objective"]},
                         spec["hours"],
                         owner_turn=owner_turn, owner_words=owner_words, timeout=timeout)

    def add_fact(self, graph: Any, text: Any, *, subject: Any = "", map_path: Any = "",
                 confidence: Any = TOLD_CONFIDENCE, hours: Any = None, owner_turn: int,
                 owner_words: str, timeout: float = THREAD_TIMEOUT) -> dict[str, Any]:
        text = _text(text)
        if not text:
            raise GuidanceError("a told fact needs its text")
        spec = validate_fact(graph, subject=subject, map_path=map_path, hours=hours)
        map_path = spec["map"]
        try:
            sure = float(confidence)
        except (TypeError, ValueError):
            sure = TOLD_CONFIDENCE
        if sure != sure:
            sure = 0.0
        sure = max(0.0, min(TOLD_CONFIDENCE, sure))
        hours = spec["hours"]
        row = self._add("fact", {"text": text, "subject": spec["subject"].casefold(),
                                 "map": map_path, "confidence": sure, "seen": ""},
                        hours, owner_turn=owner_turn, owner_words=owner_words,
                        timeout=timeout)
        if map_path:
            # Verify it: go and look, when it is safe to.
            try:
                self.add_hint(graph, map_path, note=f"verify: {text}",
                              hours=min(hours, HINT_MAX_HOURS), owner_turn=owner_turn,
                              owner_words=owner_words, because=row["id"], timeout=timeout)
            except GuidanceError as error:
                log.info("told fact %s gets no hint: %s", row["id"], error)
        return row

    def add_override(self, spec: dict[str, Any], *, owner_turn: int, owner_words: str,
                     confirmed_by: str = "dashboard",
                     timeout: float = LOOP_TIMEOUT) -> dict[str, Any]:
        """Store a confirmed override (only the Confirm route calls this)."""
        clean = validate_override(spec)
        override = {key: clean[key] for key in
                    ("kind", "scope", "pick", "lift", "value", "once", "note")}
        return self._add("override", {"override": override, "confirmed_by": confirmed_by},
                         clean["minutes"] / 60.0, owner_turn=owner_turn,
                         owner_words=owner_words, timeout=timeout)

    def _removable(self, row: dict[str, Any], now: float) -> bool:
        """Active, or a used one-shot override before its expiry: the farm
        spot it picked may still hold (navigation.routed_farm_choice), and
        removing it ends that hold."""
        if row["status"] == ACTIVE:
            return True
        return (row["kind"] == "override" and row["status"] == USED and
                (row.get("expires_at") is None or now < float(row["expires_at"])))

    def remove(self, item_id: Any, *, timeout: float = LOOP_TIMEOUT) -> dict[str, Any]:
        if not self._ensure(timeout):
            raise GuidanceError("no character is loaded yet")
        with self._lock:
            self._expire(self.clock())
            row = self._rows.get(str(item_id or ""))
            if row is None or not self._removable(row, self.clock()):
                raise GuidanceError("no active guidance item has that id")
            row.update(status=REMOVED, updated_at=self.clock())
            self._queue(row)
            made = copy.deepcopy(row)
        self._settle(timeout)
        return made

    def items(self, *, ended: int = 10, timeout: float = LOOP_TIMEOUT
              ) -> list[dict[str, Any]]:
        """Active items (oldest first) and the newest ``ended`` ended ones."""
        if not self._ensure(timeout):
            return []
        now = self.clock()
        with self._lock:
            self._expire(now)
            rows = sorted(self._rows.values(), key=lambda row: row["created_at"])
            active = [row for row in rows if row["status"] == ACTIVE]
            done = sorted((row for row in rows if row["status"] != ACTIVE),
                          key=lambda row: row["updated_at"], reverse=True)[:ended]
            made = [{**copy.deepcopy(row), "text": describe(row),
                     "removable": self._removable(row, now)}
                    for row in (*active, *done)]
        self._kick()
        return made

    def _active(self, kind: str, now: float) -> list[dict[str, Any]]:
        if not self._ensure():
            return []
        with self._lock:
            return [copy.deepcopy(row) for row in self._rows.values()
                    if row["kind"] == kind and row["status"] == ACTIVE and
                    (row.get("expires_at") is None or now < float(row["expires_at"]))]

    # -- goals (PR E's choices read ``client.owner_goals``) -----------------------

    def goal_texts(self) -> tuple[str, ...]:
        rows = sorted(self._active("goal", self.clock()), key=lambda row: row["created_at"],
                      reverse=True)
        return tuple(row["data"]["text"] for row in rows[:GOALS_LIMIT])

    def goal_objective(self) -> str:
        rows = sorted((row for row in self._active("goal", self.clock())
                       if row["data"].get("objective")),
                      key=lambda row: row["created_at"], reverse=True)
        return rows[0]["data"]["objective"] if rows else ""

    # -- hints (autoplay) ----------------------------------------------------------

    def next_hint(self, usable: Callable[[dict[str, Any]], bool] = lambda row: True
                  ) -> dict[str, Any] | None:
        """The oldest active hint due now that ``usable`` accepts."""
        now = self.clock()
        for row in sorted(self._active("hint", now), key=lambda row: row["created_at"]):
            data = row["data"]
            if now < float(data.get("retry_at", 0.0) or 0.0):
                continue
            if usable(row):
                return row
        return None

    def hint_started(self, item_id: str) -> None:
        with self._lock:
            row = self._rows.get(item_id)
            if row is None:
                return
            row["data"]["tries"] = int(row["data"].get("tries", 0)) + 1
            row["updated_at"] = self.clock()
            self._queue(row)
        self._kick()

    def hint_finished(self, item_id: str, ok: bool, detail: str = "") -> None:
        """How a hint trip went: done, or failed after HINT_TRIES tries."""
        now = self.clock()
        with self._lock:
            row = self._rows.get(item_id)
            if row is None or row["status"] != ACTIVE:
                return
            data = row["data"]
            data["outcome"] = _text(detail or ("arrived" if ok else "failed"), 200)
            if ok:
                row["status"] = DONE
            elif int(data.get("tries", 0)) >= HINT_TRIES:
                row["status"] = FAILED
            else:
                data["retry_at"] = now + HINT_RETRY_SECONDS
            row["updated_at"] = now
            self._queue(row)
        self._kick()

    def hint_waits(self, item_id: str, detail: str) -> None:
        """A hint refused as dangerous (no try spent): it waits
        HINT_RETRY_SECONDS, then twice that, and the HINT_WAITS-th refusal
        ends it, with the reason."""
        now = self.clock()
        with self._lock:
            row = self._rows.get(item_id)
            if row is None or row["status"] != ACTIVE:
                return
            data = row["data"]
            waits = int(data.get("waits", 0)) + 1
            data["waits"] = waits
            if waits >= HINT_WAITS:
                row["status"] = FAILED
                data["outcome"] = _text(f"given up after {waits} waits: {detail}", 200)
            else:
                data["outcome"] = _text(detail, 200)
                data["retry_at"] = now + HINT_RETRY_SECONDS * 2 ** (waits - 1)
            row["updated_at"] = now
            self._queue(row)
        self._kick()

    # -- told facts -------------------------------------------------------------

    def told_facts(self) -> list[dict[str, Any]]:
        """Active told facts, for the chat and the dashboard only."""
        return self._active("fact", self.clock())

    def verify(self, own_facts: Iterable[dict[str, Any]],
               timeout: float = THREAD_TIMEOUT) -> int:
        """Mark told facts whose subject a fact of her own names as seen:
        ``own_facts`` are her deterministic facts (``BotMemory.facts``,
        which leaves the interpreter's hypotheses out). How many changed."""
        values = {}
        for fact in own_facts:
            for key in ("value", "subject"):
                text = " ".join(str(fact.get(key) or "").casefold().split())
                if text:
                    values.setdefault(text, fact)
        changed = 0
        for told in self._active("fact", self.clock()):
            subject = told["data"].get("subject") or ""
            if len(subject) < 3:
                continue
            pattern = re.compile(rf"(?<!\w){re.escape(subject)}(?!\w)")
            found = next((fact for text, fact in values.items()
                          if pattern.search(text)), None)
            if found is None:
                continue
            with self._lock:
                row = self._rows.get(told["id"])
                if row is None or row["status"] != ACTIVE:
                    continue
                row["status"] = SEEN
                row["data"]["seen"] = _text(
                    f"{found.get('kind', '')}: {found.get('value', '')}", 120)
                row["updated_at"] = self.clock()
                self._queue(row)
            changed += 1
        self._settle(timeout)
        return changed

    # -- overrides (PR E's choices.OwnerOverrides protocol) ------------------------

    def overrides(self, now: float | None = None) -> list[Override]:
        now = self.clock() if now is None else now
        rows = sorted(self._active("override", now), key=lambda row: row["created_at"])
        out = []
        for row in rows:
            o = row["data"].get("override") or {}
            out.append(Override(
                kind=str(o.get("kind", "")), scope=str(o.get("scope", "*")),
                pick=str(o.get("pick", "")), lift=str(o.get("lift", "")),
                value=o.get("value"), once=bool(o.get("once")),
                expires_at=row.get("expires_at"), note=str(o.get("note", "")),
                id=row["id"]))
        return out

    def active(self, kind: str, key: str, now: float) -> list[Override]:
        """Live overrides covering this decision, newest first."""
        return [item for item in reversed(self.overrides(now)) if item.covers(kind, key)]

    def list(self, now: float) -> list[Override]:
        """Live overrides, oldest first (PR E's ``OverrideStore.list``, which
        its broker's status counts)."""
        return self.overrides(now)

    def revoked(self, override_id: str) -> bool:
        """Whether the owner removed this override, active or used up (not
        expired): a farm pick it made holds no longer
        (navigation.routed_farm_choice)."""
        with self._lock:
            row = self._rows.get(str(override_id or ""))
            return row is not None and row["status"] == REMOVED

    def consume(self, override_id: str) -> None:
        """A ``once`` override was used: it ends."""
        with self._lock:
            row = self._rows.get(override_id)
            if row is not None and row["status"] == ACTIVE:
                row.update(status=USED, updated_at=self.clock())
                self._queue(row)
        self._kick()


_STORE_LOCK = threading.Lock()
CLOSE_SECONDS = 5.0


async def close(client: Any, seconds: float = CLOSE_SECONDS) -> bool:
    """Write the client's queued guidance before the bot stops, waiting at
    most ``seconds`` (the write runs on a thread; a stuck database never
    holds the shutdown). Whether everything was written."""
    import asyncio
    found = getattr(client, "_guidance_store", None)
    if not isinstance(found, GuidanceStore):
        return True
    try:
        return await asyncio.wait_for(asyncio.to_thread(found.flush, 2.0), seconds)
    except asyncio.TimeoutError:
        log.warning("owner guidance not all saved before the stop")
        return False


def store(client: Any) -> GuidanceStore | None:
    """The client's guidance store (made once, on first use, under a module
    lock: the chat thread and the tick loop get the same one), or None for
    a client without memory (tests, tools). Sets ``client.owner_goals`` for
    PR E."""
    found = getattr(client, "_guidance_store", None)
    if isinstance(found, GuidanceStore):
        return found
    if not callable(getattr(client, "_memory_store", None)):
        return None
    with _STORE_LOCK:
        found = getattr(client, "_guidance_store", None)
        if isinstance(found, GuidanceStore):
            return found
        made = GuidanceStore(client._memory_store,
                             lambda: getattr(client, "_memory_character", "") or "")
        try:
            client._guidance_store = made
            client.owner_goals = made.goal_texts
        except AttributeError:
            return None
        return made


# -- The engine's per-step hook ------------------------------------------------

def apply(engine: Any) -> None:
    """The engine's step hook: the farming objective her owner goals ask
    for. Threshold overrides are not applied here: the store is the choice
    broker's ``overrides`` (cli.start_choices), and the engine's one
    threshold applier, TaskEngine._apply_owner_thresholds
    (choices.apply_threshold_overrides), reads them from there. Never
    raises."""
    try:
        client = engine.client
        found = getattr(client, "_guidance_store", None)
        if not isinstance(found, GuidanceStore):
            found = store(client) if getattr(client, "_memory_character", "") else None
        state = getattr(client, "state", None)
        if state is not None and hasattr(state, "owner_goal_objective"):
            state.owner_goal_objective = found.goal_objective() if found is not None else ""
    except Exception:
        log.exception("owner guidance not applied")
