"""Graded danger: survive the next burst, learn kinds, and lessons between
fights (COMBAT.md, "Graded danger"; owner decisions, 2026-12-21).

Live (v1.187.0, 2026-12-21) she recalled from the Underground City's
second level at 68% and 78% health with 125 to 219 SP: one fire burst of
about 190 damage, counted over 8 s and projected over 12 s as if it went
on, read as fast damage. Monsters cast in discrete bursts: a cast is a
random chance on the monster's move, then waits its casting delay
(``op->magic`` plus the spell's ``last_grace`` move turns) and costs its own
mana (atrinik/classic ``types/monster.c``, ``monster_cast_spell``). So a
burst is judged as one more burst, not as a rate.

The rules here are pure, given her messages and stats; ``tasks.FarmTask``
reads them:

- **Outlook** (``outlook``; owner decision "Survive-next-burst"). Above the
  hard floor she recalls only when one more of the worst burst of the last
  ``BURST_MEMORY_SECONDS``, plus the steady damage (the window's hits less
  that burst) until the recall lands, would take her to the floor even
  after the heals her SP and potions still pay for within that time, or
  the burst alone, before her first heal, would leave her under
  ``BURST_MARGIN``. Blows of the creatures in view count as steady damage
  rather than summed into a burst, but each one's single biggest blow is
  still a burst.
- **Kinds she learned** (``learn_bursts``, ``known_burst``). The worst
  burst each attacker name did to her, from her own hit lines, kept
  ``KIND_MEMORY_SECONDS``. With such a kind near, she tops up before she
  fights on (``tasks.FarmTask.heal_first``) rather than meet its burst
  low. A spell's hit line names the spell, so one hitter's worst burst is
  also kept for the map (``map_key``).
- **Lessons** (``LessonReader``; owner decision "Tactics auto, lines
  suggest"). Every ``LESSON_SECONDS``, on its own thread, the interpreter's
  endpoint and model read her recent fights and answer strict JSON:
  per-kind tactics from ``TACTICS`` (validated, at most ``MAX_TACTICS``,
  each expiring after ``TACTIC_SECONDS``) that apply on their own, and
  flee or heal line changes that are only suggestions for the owner to
  confirm as an override (``guidance.py``). A tactic never lifts a safety
  rule: ``engage`` still needs the outlook to hold and SP for the casts,
  ``split`` and ``heal_first`` are more careful, not less.
"""

from __future__ import annotations

import json
import logging
import math
import re
import statistics
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Sequence

from . import damage_sources, self_improvement
from .local_model import (BACKGROUND_GATE, BACKGROUND_MAX_TOKENS,
                          BACKGROUND_TEMPERATURE, BACKGROUND_TIMEOUT,
                          BackgroundGate, NoAnswer, Refused, RetryableError,
                          Transport, background_wait, endpoint_url, public_host,
                          read_key_file, send, urllib_transport)

log = logging.getLogger(__name__)

# Hits within this many seconds of each other are one burst: a monster's
# spell lands as several lines in a tick or two (a cone's rings, a storm).
BURST_SECONDS = 1.5
# Blows of one name this close together are one server tick's: a kind's
# pack landing together, not one creature's burst (one_hitter). Half the
# classic server's 125 ms tick (config.h MAX_TIME), so consecutive ticks
# stay apart. After a lag stall several ticks can arrive at once and
# collapse: a learned burst may then be low, but it only ever adds to the
# live burst in the outlook, never lowers it.
SAME_TICK_SECONDS = 0.06
# The worst burst is remembered this long: the caster that threw it is
# still there between its casts.
BURST_MEMORY_SECONDS = 30.0
# Bursts that keep coming are never expected faster than this: the pace may
# rest on a single gap, and two casters can fire close together once.
BURST_PACE_LEAST = 5.0
# At most this many healing potions or scrolls count toward the heals she
# can still pay for within the horizon.
POTIONS_COUNTED = 2
# A healing spell's delay when nothing better is known (her timer, s).
HEAL_DELAY_DEFAULT = 1.5
# One more burst, with the steady damage until her first heal lands, must
# leave her at least this share of her maximum health: no heal follows a
# burst that kills her, whatever the horizon's credit.
BURST_MARGIN = 0.10
# Heal amounts are read from her own heal lines this far back.
HEAL_SAMPLE_SECONDS = 600.0
HEALED = re.compile(r"^The spell heals you for (\d{1,9}) hp", re.I)

# A kind's worst burst is kept this long, and at most this many kinds.
KIND_MEMORY_SECONDS = 24 * 3600.0
MAX_KINDS = 200
KIND_CHARACTERS = 64


def _number(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    value = float(value)
    return value if math.isfinite(value) else default


def damage_events(messages: Iterable[Sequence[Any]], now: float,
                  seconds: float) -> list[tuple[float, int, str]]:
    """The creatures' hits on her of the last ``seconds`` before ``now``:
    (time, amount, attacker folded), oldest first. Only server lines, as
    the failure review reads them (self_improvement.from_server)."""
    events = []
    for entry in messages:
        try:
            stamp = float(entry[0])
        except (TypeError, ValueError, IndexError):
            continue
        if stamp < now - seconds or stamp > now + 1.0:
            continue
        if not self_improvement.from_server(entry):
            continue
        hit = self_improvement.parse_hit(str(entry[-1]))
        if hit:
            events.append((stamp, int(hit[1]), hit[0].strip().casefold()[:KIND_CHARACTERS]))
    events.sort(key=lambda event: event[0])
    return events


def worst_burst(events: Sequence[tuple[float, int, str]],
                seconds: float = BURST_SECONDS) -> tuple[int, float, float]:
    """The most damage within any ``seconds`` of the events, with that
    slice's first and last time ((0, 0, 0) without events)."""
    best = (0, 0.0, 0.0)
    total, start = 0, 0
    for end, (stamp, amount, _) in enumerate(events):
        total += amount
        while events[start][0] < stamp - seconds:
            total -= events[start][1]
            start += 1
        if total > best[0]:
            best = (total, events[start][0], stamp)
    return best


def steady_rate(events: Sequence[tuple[float, int, str]], now: float,
                window: float, sustained: Iterable[str] = ()) -> float:
    """Damage per second over the last ``window``, the worst burst in it
    left out: the steady pressure besides the bursts. Hits of a
    ``sustained`` hitter (a creature in view: its melee or missiles go on
    every round) always count here, never as a burst."""
    inside = [event for event in events if event[0] >= now - window]
    if not inside or window <= 0:
        return 0.0
    keep = set(sustained)
    steady = sum(amount for _, amount, who in inside if who in keep)
    bursty = [event for event in inside if event[2] not in keep]
    rest = sum(amount for _, amount, _ in bursty) - worst_burst(bursty)[0]
    return (steady + max(0, rest)) / window


def repeated_bursts(events: Sequence[tuple[float, int, str]], now: float,
                    horizon: float) -> tuple[float, list]:
    """What the bursts that keep coming add within ``horizon`` beyond the
    next one, and the events of those bursts. The worst burst and each next
    worst of at least half its size count, more than BURST_SECONDS apart,
    so one a little drawn out by lag is one; two or more give a pace, which slows
    once they stop."""
    left, kept, counted = list(events), [], []
    while left:
        size, start, end = worst_burst(left)
        if size <= 0 or kept and 2 * size < kept[0][1]:
            break
        kept.append((start, size))
        counted += [event for event in left if start <= event[0] <= end]
        left = [event for event in left if event[0] < start - BURST_SECONDS or
                event[0] > end + BURST_SECONDS]
    if len(kept) < 2:
        return 0.0, []
    first, last = min(kept)[0], max(kept)[0]
    pace = max((last - first) / (len(kept) - 1), now - last, BURST_PACE_LEAST)
    mean = sum(size for _, size in kept) / len(kept)
    return int(horizon / pace) * mean, counted


def heal_credit(*, sp: int, heal_cost: int, heal_amount: float, heal_delay: float,
                potions: Sequence[float], horizon: float, spells: bool = True,
                busy: float = 0.0) -> int:
    """The health her heals can still restore within ``horizon``: healing
    casts her timer allows and her SP pays for, none in the ``busy`` seconds
    a recall takes her timer, plus at most POTIONS_COUNTED potions or scrolls
    (``potions``: each one's estimate)."""
    credit = 0.0
    if spells and heal_cost > 0 and heal_amount > 0:
        delay = heal_delay if heal_delay > 0 else HEAL_DELAY_DEFAULT
        casts = min(int(max(0.0, horizon - busy) / delay), max(0, sp) // heal_cost)
        credit += casts * heal_amount
    credit += sum(sorted((max(0.0, amount) for amount in potions),
                         reverse=True)[:POTIONS_COUNTED])
    return int(credit)


@dataclass(frozen=True, slots=True)
class Outlook:
    """What one more burst and the steady damage leave her, after heals."""

    hp: int
    maxhp: int
    floor: float
    burst: int
    steady: float
    horizon: float
    credit: int
    window_damage: int
    first_heal: float = HEAL_DELAY_DEFAULT
    # What further bursts add over the horizon beyond ``steady``, when they
    # keep coming (repeated_bursts).
    repeated: float = 0.0

    @property
    def projected(self) -> float:
        return (self.hp - self.burst - self.repeated -
                self.steady * self.horizon + self.credit)

    @property
    def floor_hp(self) -> float:
        return self.floor * self.maxhp

    @property
    def after_burst(self) -> float:
        """Her health right after the next burst, before any heal lands."""
        return self.hp - self.burst - self.steady * self.first_heal

    @property
    def survives(self) -> bool:
        """She stays above the floor over the horizon, heals paid (the
        owner's "survive the next burst"), and the burst itself, before the
        first heal, leaves her BURST_MARGIN of her health."""
        return (self.projected > self.floor_hp and
                self.after_burst > BURST_MARGIN * self.maxhp)

    @property
    def burst_headroom(self) -> bool:
        """She stays above the floor when the next burst lands now, before
        any heal: when false, she tops up before she fights on."""
        return self.hp - self.burst > self.floor_hp

    def detail(self) -> str:
        return (f"hp={self.hp}/{self.maxhp} burst={self.burst} "
                f"repeated={self.repeated:.0f} steady={self.steady:.1f}/s credit={self.credit} "
                f"projected={self.projected:.0f} floor={self.floor_hp:.0f}")


def outlook(messages: Iterable[Sequence[Any]], *, now: float, hp: int, maxhp: int,
            floor: float, window: float, horizon: float, sp: int, heal_cost: int,
            heal_amount: float, heal_delay: float, potions: Sequence[float],
            spells: bool = True, known_burst: int = 0,
            sustained: Iterable[str] = (), busy: float = 0.0) -> Outlook:
    """Her outlook (module docstring): the worst burst of the last
    BURST_MEMORY_SECONDS (or ``known_burst``, a kind near her she learned,
    when larger), the steady rate of the last ``window``, and the heals
    she can pay for within ``horizon`` (heal_credit; ``busy``: a recall's
    share of it). Hits of a ``sustained`` hitter (the
    creatures in view, by plain name: a monster's spell line names the
    spell, never the monster) are steady damage, not summed into a burst;
    the single biggest of them is still a burst. Bursts that keep coming
    (repeated_bursts) count as often as their pace lands them within the
    horizon; that only ever adds to the damage expected."""
    events = damage_events(messages, now, max(window, BURST_MEMORY_SECONDS))
    keep = {str(name).strip().casefold()[:KIND_CHARACTERS] for name in sustained}
    # A sustained hitter's blows are steady, not summed into a burst, but
    # its single biggest blow still is one: a heavy hitter in view is never
    # hidden by spreading its blows over the steady window.
    burst = max(worst_burst([event for event in events if event[2] not in keep])[0],
                max((amount for stamp, amount, name in events
                     if name in keep and stamp >= now - BURST_MEMORY_SECONDS),
                    default=0),
                int(known_burst))
    steady = steady_rate(events, now, window, keep)
    more, counted = repeated_bursts(
        [event for event in events if event[2] not in keep], now, float(horizon))
    # The steady rate already holds a second burst of its window: the
    # larger of the two readings, never both.
    rest = (sum(amount for stamp, amount, _ in events if stamp >= now - window) -
            sum(amount for stamp, amount, _ in counted if stamp >= now - window))
    repeated = max(0.0, more + (rest / window - steady) * horizon) if more else 0.0
    return Outlook(
        hp=int(hp), maxhp=max(1, int(maxhp)), floor=float(floor), burst=burst,
        repeated=repeated, steady=steady, horizon=float(horizon),
        credit=heal_credit(sp=int(sp), heal_cost=int(heal_cost),
                           heal_amount=float(heal_amount), heal_delay=float(heal_delay),
                           potions=potions, horizon=float(horizon), spells=spells,
                           busy=float(busy)),
        window_damage=sum(amount for stamp, amount, _ in events if stamp >= now - window),
        first_heal=float(heal_delay) if heal_delay > 0 else HEAL_DELAY_DEFAULT)


def observed_heal_amount(messages: Iterable[Sequence[Any]], now: float) -> float:
    """The median of her own healing spell's lines of the last
    HEAL_SAMPLE_SECONDS, or 0."""
    amounts = []
    for entry in messages:
        try:
            stamp = float(entry[0])
        except (TypeError, ValueError, IndexError):
            continue
        if stamp < now - HEAL_SAMPLE_SECONDS:
            continue
        match = HEALED.match(str(entry[-1]).strip())
        if match:
            amounts.append(int(match.group(1)))
    return float(statistics.median(amounts)) if amounts else 0.0


# -- Kinds she learned (rules, no model) --------------------------------------


def load_kinds(value: Any, now: float | None = None) -> dict[str, dict[str, float]]:
    """Her learned kinds, validated: name -> {"burst", "at"}, unexpired,
    the newest MAX_KINDS."""
    now = time.time() if now is None else now
    if not isinstance(value, dict):
        return {}
    kept = []
    for name, entry in value.items():
        if not isinstance(name, str) or not name.strip() or not isinstance(entry, dict):
            continue
        burst, at = _number(entry.get("burst")), _number(entry.get("at"))
        if burst <= 0 or now - at > KIND_MEMORY_SECONDS:
            continue
        kept.append((at, name.strip().casefold()[:KIND_CHARACTERS], int(min(burst, 10 ** 6))))
    kept.sort()
    return {name: {"burst": burst, "at": at} for at, name, burst in kept[-MAX_KINDS:]}


def one_hitter(events: Sequence[tuple[float, int, str]]) -> list[tuple[float, int, str]]:
    """``events`` of one name with each server tick's blows as one: blows
    within SAME_TICK_SECONDS of a group's first are a kind's pack landing
    together (each drawinfo line is stamped on arrival), kept as the
    biggest of them."""
    grouped: list[tuple[float, int, str]] = []
    for stamp, amount, name in sorted(events):
        if grouped and stamp - grouped[-1][0] <= SAME_TICK_SECONDS:
            first, biggest, _ = grouped[-1]
            grouped[-1] = (first, max(biggest, amount), name)
        else:
            grouped.append((stamp, amount, name))
    return grouped


def learn_bursts(kinds: dict, messages: Iterable[Sequence[Any]], *, now: float,
                 seconds: float, maxhp: int, share: float) -> dict[str, dict[str, float]]:
    """``kinds`` with each attacker's worst burst of the last ``seconds``
    that reached ``share`` of her maximum health (a burst a kind threw
    alone), raised to it; nothing else changes."""
    events = damage_events(messages, now, seconds)
    by_kind: dict[str, list[tuple[float, int, str]]] = {}
    for event in events:
        by_kind.setdefault(event[2], []).append(event)
    updated = dict(kinds)
    for name, own in by_kind.items():
        burst = worst_burst(one_hitter(own))[0]
        if burst < share * max(1, maxhp):
            continue
        old = updated.get(name) or {}
        updated[name] = {"burst": max(int(burst), int(_number(old.get("burst")))),
                         "at": now}
    return load_kinds(updated, now)


def worst_single_hitter_burst(events: Sequence[tuple[float, int, str]]) -> int:
    """The worst burst (worst_burst) thrown by any one hitter alone: a
    pack's blows landing together are never summed, whether of different
    names or of one kind's pack (one_hitter)."""
    by_name: dict[str, list[tuple[float, int, str]]] = {}
    for event in events:
        by_name.setdefault(event[2], []).append(event)
    return max((worst_burst(one_hitter(own))[0] for own in by_name.values()), default=0)


def map_key(path: str) -> str:
    """The learned-kinds key of a map: a spell's hit line names the spell,
    not its caster (classic send_attack_msg prints the hitter, the spell
    object), so a spell burst is also kept for the map it hit her on."""
    return "@" + str(path)[-(KIND_CHARACTERS - 1):].casefold()


def recent_hitters(messages: Iterable[Sequence[Any]], now: float,
                   seconds: float = BURST_MEMORY_SECONDS) -> set[str]:
    """The folded names of what hit her in the last ``seconds``."""
    return {event[2] for event in damage_events(messages, now, seconds)}


def known_burst(kinds: dict, names: Iterable[str]) -> int:
    """The worst learned burst among ``names`` (folded), or 0."""
    worst = 0
    for name in names:
        entry = kinds.get(str(name).strip().casefold()[:KIND_CHARACTERS])
        if entry:
            worst = max(worst, int(_number(entry.get("burst"))))
    return worst


# -- Lessons between fights (the local model) ---------------------------------

PROMPT_VERSION = "c3"
TACTICS = ("split", "engage", "heal_first")
# A tactic that holds her back needs a kind that took this share of her
# health in one burst, or was in a fight that ended in CLOSE_CALLS.
CAUTIOUS = ("split", "heal_first")
CAUTIOUS_BURST_SHARE = 0.10
CLOSE_CALLS = ("recalled", "died")
# ... or whose pack, each landing that burst, took this share at once.
CAUTIOUS_PACK_SHARE = 0.25
MAX_TACTICS = 40
TACTIC_SECONDS = 6 * 3600.0
LINE_DELTA_MAX = 0.05
LESSON_SECONDS = 300.0
LESSON_RETRY_SECONDS = 60.0
FIGHT_NOTES = 40
NOTE_KINDS = 6
INPUT_CHARACTERS = 6000
# The medium model reasons long (local_model.BACKGROUND_MAX_TOKENS): at
# 3,072 every lesson request live on 2026-12-21 gave no answer.
MAX_TOKENS = BACKGROUND_MAX_TOKENS
REQUEST_TIMEOUT = BACKGROUND_TIMEOUT
BACKOFF_START = 60.0
BACKOFF_MAX = 1800.0
REASON_CHARACTERS = 160
SUGGESTIONS = 20
MEMORY_KIND = "combat_lessons"
ERROR_LIMIT = 160

SYSTEM_PROMPT = (
    "You coach a fantasy role-playing game character between fights. You get her "
    "recent fights as JSON lines: the place, the creature kinds that hit her (kinds) "
    "with their hits, the spells and missiles they used (with), their worst burst and "
    "the share of her full health it took (burst_share), her full health, the outcome "
    "(won, retreated, recalled, held, died), her lowest health, her mana and the tactic she used. other_damage lists "
    "what no single creature is known to be behind: a spell or missile, with the "
    "creatures that may have sent it (from); a trap, sprung on a square, a door or a "
    "container such as a corpse; a hazard of the place; or an illness. Those are not creatures: never give "
    "one a tactic, only a creature that sent it. Judge damage by "
    "burst_share, never by the number alone: under 0.10 is harmless unless many "
    "attack at once (peak_attackers), and a kind she "
    "beats safely needs no tactic or \"engage\". A retreat alone is no danger. "
    "Suggest at most 8 adjustments, or none. Each tactic is for one creature kind copied exactly from the "
    "fights: \"split\" (avoid fighting packs with it), \"engage\" (fight its packs "
    "with area spells while she stays healthy), or \"heal_first\" (top up before "
    "fighting it). You may also suggest a change of her flee or heal health line "
    "between -0.05 and 0.05; it is only shown to her owner. Give a short reason for "
    "each. Answer with JSON only.")

RESPONSE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["tactics", "lines"],
    "properties": {
        "tactics": {"type": "array", "maxItems": 8, "items": {
            "type": "object", "additionalProperties": False,
            "required": ["kind", "tactic", "reason"],
            "properties": {"kind": {"type": "string"},
                           "tactic": {"type": "string", "enum": list(TACTICS)},
                           "reason": {"type": "string"}}}},
        "lines": {"type": "array", "maxItems": 2, "items": {
            "type": "object", "additionalProperties": False,
            "required": ["line", "delta", "reason"],
            "properties": {"line": {"type": "string", "enum": ["flee", "heal"]},
                           "delta": {"type": "number"},
                           "reason": {"type": "string"}}}},
    },
}

_SPACE = re.compile(r"\s+")


def _clean(text: Any, limit: int) -> str:
    return _SPACE.sub(" ", str(text or "")).strip()[:limit]


def fight_note(row: dict[str, Any], messages: Iterable[Sequence[Any]], *,
               area: str = "", tactic: str = "", min_ratio: float | None = None,
               sp_ratio: float | None = None, maxhp: int = 0,
               trace: Callable[[str], damage_sources.Source] | None = None
               ) -> dict[str, Any]:
    """One fight for the lessons: counts and kinds only (no player's name:
    the fight recorder never counts a player as an attacker). With
    ``trace`` (damage_sources.tracer) only creatures are kinds: a spell or
    missile counts for the one creature that can have sent it, and any
    other, a trap and an illness go under ``other_damage``."""
    started, ended = _number(row.get("started")), _number(row.get("ended"))
    events = [event for event in damage_events(messages, ended + 1.0,
                                               max(1.0, ended - started + 2.0))
              if event[0] >= started - 1.0]
    kinds: dict[str, dict[str, Any]] = {}
    others: dict[str, dict[str, Any]] = {}
    for name in sorted({event[2] for event in events}):
        own = [event for event in events if event[2] == name]
        source = trace(name) if trace is not None else damage_sources.Source("")
        part, who = kinds, name
        if source.what in (damage_sources.SPELL, damage_sources.MISSILE) and \
                len(source.casters) == 1:
            who = source.casters[0][:KIND_CHARACTERS]
        elif source.what not in ("", damage_sources.CREATURE):
            part = others
        entry = part.setdefault(who, {"hits": 0, "damage": 0, "burst": 0})
        entry["hits"] += len(own)
        entry["damage"] += sum(e[1] for e in own)
        entry["burst"] = max(entry["burst"], worst_burst(one_hitter(own))[0])
        if maxhp > 0:
            entry["burst_share"] = round(entry["burst"] / maxhp, 2)
        if part is others:
            entry["what"] = source.what
            if source.casters:
                entry["from"] = [caster[:KIND_CHARACTERS] for caster in source.casters]
        elif who != name:
            entry.setdefault("with", []).append(name)

    def top(part: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        return dict(sorted(part.items(), key=lambda item: -item[1]["damage"])[:NOTE_KINDS])

    note = {"ended": ended, "place": _clean(area or row.get("map", ""), 80),
            "outcome": _clean(row.get("outcome", ""), 20),
            "seconds": round(_number(row.get("seconds")), 1),
            "peak_attackers": int(_number(row.get("peak_attackers"))),
            "damage": int(_number(row.get("damage_taken"))),
            "kinds": top(kinds), "other_damage": top(others)}
    if maxhp > 0:
        note["full_health"] = int(maxhp)
    if tactic:
        note["tactic"] = _clean(tactic, 40)
    if min_ratio is not None:
        note["lowest_health"] = round(max(0.0, min(1.0, min_ratio)), 2)
    if sp_ratio is not None:
        note["mana"] = round(max(0.0, min(1.0, sp_ratio)), 2)
    return note


def build_request(model: str, notes: Sequence[dict[str, Any]]) -> dict[str, Any]:
    lines, size = [], 0
    for note in reversed(notes):
        line = json.dumps(note, sort_keys=True, separators=(",", ":"))
        if size + len(line) + 1 > INPUT_CHARACTERS:
            break
        lines.append(line)
        size += len(line) + 1
    lines.reverse()
    return {
        "model": model,
        "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                     {"role": "user", "content": "Recent fights:\n" + "\n".join(lines)}],
        # Not greedy decoding: local_model.BACKGROUND_TEMPERATURE.
        "temperature": BACKGROUND_TEMPERATURE,
        "max_tokens": MAX_TOKENS,
        "stream": False,
        # No "think" field (local_model): the gateway keeps reasoning apart.
        "response_format": {"type": "json_schema", "json_schema": {
            "name": "combat_lessons", "strict": True, "schema": RESPONSE_SCHEMA}},
    }


def _entries(note: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    """What a fight note holds of ``kind``: its own hits, and each spell or
    missile it may have sent."""
    own = (note.get("kinds") or {}).get(kind)
    return ([own] if own is not None else []) + [
        entry for entry in (note.get("other_damage") or {}).values()
        if kind in entry.get("from", ())]


def harmless(kind: str, notes: Iterable[dict[str, Any]]) -> bool:
    """Whether every fight with ``kind`` shows it cannot hurt her: known
    bursts under CAUTIOUS_BURST_SHARE of her health, under
    CAUTIOUS_PACK_SHARE times all who attacked at once, and no close call.

    Live, on 2026-12-23, the model told her every few minutes to avoid or
    heal before two kinds whose worst burst was 29 of her 614 health: it
    was never told how much health she has."""
    fights = [(note, entry) for note in notes for entry in _entries(note, kind)]
    return bool(fights) and all(
        "burst_share" in entry and
        _number(entry["burst_share"]) < CAUTIOUS_BURST_SHARE and
        _number(entry["burst_share"]) * _number(note.get("peak_attackers")) <
        CAUTIOUS_PACK_SHARE and
        note.get("outcome") not in CLOSE_CALLS for note, entry in fights)


def validate(answer: str, notes: Sequence[dict[str, Any]], now: float
             ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """The tactics and line suggestions of an answer that pass, and how
    many items did not. A tactic's kind must be one of the fights' kinds or
    a creature that may have sent a spell or missile, never an effect, a
    trap or an illness, and one that holds her back not on a ``harmless`` one;
    a line change must be within LINE_DELTA_MAX."""
    try:
        data = json.loads(answer)
    except (ValueError, RecursionError):
        return [], [], 1
    if not isinstance(data, dict):
        return [], [], 1
    seen_kinds = {name for note in notes for name in (note.get("kinds") or {})
                  if not damage_sources.no_creature(name)}
    seen_kinds |= {name for note in notes
                   for entry in (note.get("other_damage") or {}).values()
                   for name in entry.get("from", ())}
    tactics, lines, rejected, kinds = [], [], 0, set()
    for item in (data.get("tactics") if isinstance(data.get("tactics"), list) else [])[:16]:
        kind = _clean(item.get("kind") if isinstance(item, dict) else "",
                      KIND_CHARACTERS).casefold()
        tactic = item.get("tactic") if isinstance(item, dict) else None
        if (kind not in seen_kinds or tactic not in TACTICS or kind in kinds or
                tactic in CAUTIOUS and harmless(kind, notes)):
            rejected += 1
            continue
        kinds.add(kind)
        tactics.append({"kind": kind, "tactic": tactic, "at": now,
                        "until": now + TACTIC_SECONDS,
                        "reason": _clean(item.get("reason"), REASON_CHARACTERS)})
    for item in (data.get("lines") if isinstance(data.get("lines"), list) else [])[:4]:
        line = item.get("line") if isinstance(item, dict) else None
        delta = _number(item.get("delta"), float("nan")) if isinstance(item, dict) else float("nan")
        if (line not in ("flee", "heal") or not math.isfinite(delta) or
                abs(delta) > LINE_DELTA_MAX or delta == 0 or
                any(entry["line"] == line for entry in lines)):
            rejected += 1
            continue
        lines.append({"line": line, "delta": round(delta, 3), "at": now,
                      "reason": _clean(item.get("reason"), REASON_CHARACTERS)})
    return tactics, lines, rejected


def load_lessons(value: Any, now: float | None = None) -> dict[str, Any]:
    """Stored lessons, validated: unexpired tactics (the newest per kind,
    at most MAX_TACTICS; none for a spell, a trap or an illness, which older
    versions kept) and the last SUGGESTIONS line suggestions."""
    now = time.time() if now is None else now
    value = value if isinstance(value, dict) else {}
    tactics: dict[str, dict[str, Any]] = {}
    for entry in value.get("tactics") or ():
        if not isinstance(entry, dict):
            continue
        kind = _clean(entry.get("kind"), KIND_CHARACTERS).casefold()
        until, at = _number(entry.get("until")), _number(entry.get("at"))
        if (not kind or damage_sources.no_creature(kind) or
                entry.get("tactic") not in TACTICS or until <= now or
                until - at > TACTIC_SECONDS + 1.0):
            continue
        if kind in tactics and tactics[kind]["at"] > at:
            continue
        tactics[kind] = {"kind": kind, "tactic": entry["tactic"], "at": at, "until": until,
                         "reason": _clean(entry.get("reason"), REASON_CHARACTERS)}
    kept = sorted(tactics.values(), key=lambda entry: entry["at"])[-MAX_TACTICS:]
    lines = []
    for entry in value.get("lines") or ():
        if not isinstance(entry, dict) or entry.get("line") not in ("flee", "heal"):
            continue
        delta = _number(entry.get("delta"), float("nan"))
        if not math.isfinite(delta) or abs(delta) > LINE_DELTA_MAX:
            continue
        lines.append({"line": entry["line"], "delta": delta, "at": _number(entry.get("at")),
                      "reason": _clean(entry.get("reason"), REASON_CHARACTERS)})
    return {"tactics": kept, "lines": lines[-SUGGESTIONS:]}


class NullLessons:
    """Lessons off: no thread, nothing sent, no tactic."""

    active = False

    def offer(self, note: dict[str, Any]) -> None:
        pass

    def tactic(self, kind: str) -> str:
        return ""

    def drain(self) -> list[tuple[str, str]]:
        return []

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def status(self) -> dict[str, Any]:
        return {"active": False}


class LessonReader:
    """Her lessons between fights, on their own daemon thread.

    The game's side is ``offer`` (a fight note into a bounded list, under a
    lock, no I/O) and ``tactic`` (a dict lookup). Every LESSON_SECONDS, when
    a fight ended since the last turn, the thread sends the notes, keeps
    the answer's valid tactics (they apply at once, expiring) and line
    suggestions (shown, never applied), and stores both in her memory.
    """

    active = True

    def __init__(self, url: str, *, model: str, key: str = "",
                 store: Callable[[], Any], character: Callable[[], str],
                 transport: Transport = urllib_transport,
                 clock: Callable[[], float] = time.time,
                 pace: float = LESSON_SECONDS, timeout: float = REQUEST_TIMEOUT,
                 gate: BackgroundGate = BACKGROUND_GATE):
        self.url = endpoint_url(url)
        self.model = model.strip()
        self.tag = f"lessons/{self.model}/{PROMPT_VERSION}"
        self.__key = key
        self.store, self.character = store, character
        self.transport, self.clock = transport, clock
        self.pace, self.timeout = pace, timeout
        # The medium node is shared with the lead reader.
        self.gate = gate
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._notes: list[dict[str, Any]] = []
        self._new = 0
        # Decisions for the game to record on its own loop (drain).
        self._records: list[tuple[str, str]] = []
        self._lessons: dict[str, Any] = {"tactics": [], "lines": []}
        self._tactics: dict[str, str] = {}
        self._loaded_for = ""
        self.next_at = 0.0
        self.backoff = 0.0
        self.sent = self.applied = self.suggested = self.rejected = 0
        self.no_answer = self.errors = 0
        self.last_error, self.last_error_at = "", None
        self.last_lesson_at: float | None = None
        if public_host(self.url):
            log.warning("lessons endpoint is a public address: her fights would "
                        "leave the machine; point it at a local or lab host")

    def __repr__(self) -> str:
        return f"LessonReader(model={self.model!r})"

    # The game's side: no I/O.

    def offer(self, note: dict[str, Any]) -> None:
        # Each note is hers: kept with the character it was offered for.
        note = dict(note, character=self.character())
        with self._lock:
            self._notes.append(note)
            del self._notes[:-FIGHT_NOTES]
            self._new += 1

    def drain(self) -> list[tuple[str, str]]:
        """The lesson decisions to record, taken once (the loop records them:
        her decision log is not this thread's)."""
        with self._lock:
            records, self._records = self._records, []
        return records

    def tactic(self, kind: str) -> str:
        """Her current model-taught tactic for ``kind`` (folded), or ""."""
        name = str(kind).strip().casefold()[:KIND_CHARACTERS]
        with self._lock:
            # Another character's lessons until the thread reloads: none.
            loaded = self._loaded_for
            entry = self._tactics.get(name)
        if not loaded or loaded != self.character():
            return ""
        if not entry:
            return ""
        tactic, until = entry
        return tactic if until > self.clock() else ""

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {"active": True, "model": self.model, "tag": self.tag,
                    "sent": self.sent, "applied": self.applied,
                    "suggested": self.suggested, "rejected": self.rejected,
                    "no_answer": self.no_answer, "errors": self.errors,
                    "last_error": self.last_error, "last_error_at": self.last_error_at,
                    "last_lesson_at": self.last_lesson_at,
                    "next_at": self.next_at, "loaded_for": bool(self._loaded_for),
                    "notes": len(self._notes), "new_notes": self._new,
                    "tactics": [dict(entry) for entry in self._lessons["tactics"]],
                    "line_suggestions": [dict(entry) for entry in self._lessons["lines"]]}

    # The thread.

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="sera-lessons", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                wait = self.step()
            except Exception:
                log.exception("lessons: a step failed")
                wait = LESSON_RETRY_SECONDS
            self._wake.wait(max(0.5, wait))
            self._wake.clear()

    def _install(self, lessons: dict[str, Any], character: str) -> None:
        with self._lock:
            self._lessons = lessons
            self._tactics = {entry["kind"]: (entry["tactic"], entry["until"])
                             for entry in lessons["tactics"]}
            self._loaded_for = character

    def step(self) -> float:
        """One turn; the seconds until the next."""
        now = self.clock()
        character = self.character()
        memory = self.store() if character else None
        if memory is None:
            return LESSON_RETRY_SECONDS
        if self._loaded_for != character:
            if self._loaded_for:
                # Another character: the last one's notes, lessons and
                # records are not this one's (her own notes stay).
                with self._lock:
                    self._notes = [note for note in self._notes
                                   if note.get("character") == character]
                    self._new = min(self._new, len(self._notes))
                    self._records.clear()
                self.next_at = 0.0
            self._install(load_lessons(memory.load(character, MEMORY_KIND, {}, timeout=5.0),
                                       now), character)
        if now < self.next_at:
            return self.next_at - now
        with self._lock:
            notes = [{key: value for key, value in note.items() if key != "character"}
                     for note in self._notes if note.get("character") == character]
            fresh = min(self._new, len(notes))
        if not fresh or not notes:
            return LESSON_RETRY_SECONDS
        began = self.clock()
        wait = self.gate.acquire()
        if wait:
            return wait
        try:
            with self._lock:
                self.sent += 1
                self._new = 0
            answer = send(self.transport, self.url, self.__key,
                          build_request(self.model, notes), self.timeout, label="lessons")
        except NoAnswer:
            with self._lock:
                self.no_answer += 1
            log.info("lessons: no answer (reasoning took the token budget)")
            wait = background_wait(self.pace, self.clock() - began)
            self.next_at = self.clock() + wait
            return wait
        except (Refused, RetryableError) as error:
            self.backoff = min(BACKOFF_MAX, max(BACKOFF_START, self.backoff * 2))
            with self._lock:
                self.errors += 1
                self.last_error = str(error)[:ERROR_LIMIT]
                self.last_error_at = self.clock()
                self._new = max(self._new, fresh)
            # A long failure (a timeout) is spaced like an answer.
            wait = background_wait(self.backoff, self.clock() - began)
            self.next_at = self.clock() + wait
            return wait
        finally:
            self.gate.release()
        self.backoff = 0.0
        if self.character() != character:
            # She switched while the answer was on its way: not this one's.
            self.next_at = 0.0
            return 0.5
        now = self.clock()
        tactics, lines, rejected = validate(answer, notes, now)
        current = load_lessons(self._lessons, now)
        lessons = load_lessons({"tactics": current["tactics"] + tactics,
                                "lines": current["lines"] + lines}, now)
        memory.save(character, MEMORY_KIND, lessons, timeout=5.0)
        self._install(lessons, character)
        with self._lock:
            self.applied += len(tactics)
            self.suggested += len(lines)
            self.rejected += rejected
            self.last_lesson_at = now
        with self._lock:
            for entry in tactics:
                self._records.append((
                    "combat-lesson", f"kind={entry['kind']} tactic={entry['tactic']} "
                    f"hours={TACTIC_SECONDS / 3600:.0f} reason={entry['reason']}"))
            for entry in lines:
                self._records.append((
                    "combat-lesson-suggestion",
                    f"{entry['line']} line {entry['delta']:+.2f} (owner to confirm): "
                    f"{entry['reason']}"))
            del self._records[:-2 * SUGGESTIONS]
        wait = background_wait(self.pace, self.clock() - began)
        self.next_at = self.clock() + wait
        return wait


def build(url: str, *, model: str, key_file: Any, store: Callable[[], Any],
          character: Callable[[], str]) -> "LessonReader | NullLessons":
    """The reader the configuration asks for: NullLessons without a URL.
    Raises local_model.ConfigError for an unusable URL or key file."""
    if not str(url or "").strip():
        return NullLessons()
    key = read_key_file(key_file, label="lessons") if key_file is not None else ""
    return LessonReader(url, model=model, key=key, store=store, character=character)
