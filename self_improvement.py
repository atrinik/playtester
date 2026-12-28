"""Learn from deaths and emergency recalls instead of abandoning a farm spot.

The farming analyzer chooses where to farm. When something it could not model
goes wrong there, the bot reviews the combat leading up to the failure,
classifies why it happened, and adapts how it farms that spot rather than
excluding it:

* ``pack``: two or more creatures were attacking at once;
* ``resources``: healing ran out (not enough spell points for the next heal);
* ``damage-type``: one non-physical damage type did most of the damage;
* ``starvation``: she starved to death (no food);
* ``route``: the failure happened on the way to the spot, not on it;
* ``out-damaged``: a single creature out-damaged the character.

Each failure raises that spot's adaptation level, which tightens the recovery
margins used there. A clean stretch lowers it again: one level for every
DECAY_SECONDS since the spot's last lesson (effective_level), so the
margins do not ratchet up for good. An emergency recall that only the
raised margins called (FarmTask.emergency_recall's ``margin`` trigger)
is no lesson: the level stays as it is.

Each failure also records longer-term goals that equipment and spell
choices can act on (protection against a damage type, more offence, area
spells for packs). Only when every tactic is already at its maximum and the
character still fails repeatedly does the spot get a short pause.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

# Physical attacks are covered by armour; others need specific protection.
PHYSICAL = frozenset({"impact", "slash", "cleave", "pierce"})
REVIEW_WINDOW_SECONDS = 60.0
PACK_WINDOW_SECONDS = 8.0
# Adaptation level at which recovery margins stop tightening.
MAX_LEVEL = 4
# Each spot lesson raises the lines by a step, but all of them together by
# at most the drift, and never above the caps: the base lines included
# (margins). Live, on 2026-12-21, an aggressive spot's base heal line of
# 95% and lesson-raised lines of 0.83/0.97 had her heal at 64-82% health
# instead of killing a pack she was winning.
FLEE_STEP, FLEE_DRIFT, FLEE_CAP = 0.03, 0.06, 0.80
HEAL_STEP, HEAL_DRIFT, HEAL_CAP = 0.02, 0.04, 0.88
# A spot's adaptation level drops by one for every this many seconds since
# its last lesson (effective_level). Live, on 2026-12-18, each emergency
# recall at a spot raised its margins, and the raised margins called the
# next recall sooner: at level 4 she recalled at 87% health from creatures
# well below her level in the Underground City. Nothing lowered them again.
DECAY_SECONDS = 1800.0
# The last resort: this many failures within the window at the maximum level.
PAUSE_FAILURES, PAUSE_WINDOW_SECONDS = 3, 3600.0
PAUSE_SECONDS = 3600.0
KEEP_REVIEWS = 10
# An area where this many pack or out-damaged failures, deaths on the way
# to it, or pack recalls on the way to it (ROUTE_PACK_ATTACKERS or more
# attackers at once), happened with one combat kit, within the window, is hazardous
# for that kit: the analyzer ranks it, but her kit cannot hold it. Tighter
# margins did not help: live, ten deaths in about 90 minutes on the treant
# and underground-city maps. The analyzer ranks several overlapping circuits
# for one area, so failures count for every spot sharing a map or an area
# (kit_hazard): an area is the analyzer's region and map name, such as the
# Burnt Forest, and each record keeps its spot's areas.
KIT_HAZARD_FAILURES = 3
KIT_HAZARD_WINDOW_SECONDS = 24 * 3600.0
KIT_HAZARD_CAUSES = frozenset({"pack", "out-damaged"})
# An emergency recall on the way to a spot counts toward its kit hazard
# when this many attackers hit her at once (peak_individuals: three orc
# warriors count three, though one name): an approach pack that large is
# the area's own pack, not a stray. Live, on 2026-11-23, three orcs forced
# a recall at the Underground City entrance at 02:43 on the way to the
# circuit whose casters and orcs killed her at 19:13; counted, the two
# failures were one short of the hazard.
ROUTE_PACK_ATTACKERS = 3
# An emergency recall called by real danger (its trigger, recorded since
# 2026-12-21: the hard floor, an outlook that failed, tasks.FarmTask.
# danger_outlook, or a crowd around her, CROWD_LIMIT) is a repulse, on the spot or on the way. This many in an
# area within KIT_HAZARD_WINDOW_SECONDS, with her kit the same, make it
# hazardous for that kit until she is stronger (owner request, 2026-12-21:
# not the same trip again). Live, on 2026-12-21, she walked back into the
# Underground City's second level three minutes after a recall, to the
# same casters.
REPULSE_TRIGGERS = frozenset({"floor", "damage", "crowd"})
REPULSE_FAILURES = 2
# A map she died on while travelling to a farm spot stays a farm-selection
# hazard this long (route_death_maps): every spot routed through it is
# skipped, as long as navigation avoids a map where a route death took
# damage (FarmCircuitTask.ROUTE_HAZARD_SECONDS).
ROUTE_DEATH_HAZARD_SECONDS = 6 * 3600.0

# Bounded digits: a server line with an oversized amount never reaches
# int()'s digit limit; it is not a hit we count.
_HIT = re.compile(
    r"^(?P<who>.+?) hit you for (?P<amount>\d{1,9})(?: \((?P<cut>-?\d{1,9})\))?"
    r"(?: (?:(?P<type>[a-z][a-z ]*?) )?damage)?[.!]?$", re.I)
# Bounded digits: a stored detail with an oversized number never reaches
# int()'s digit limit; it just does not match.
_DISENGAGE = re.compile(r"sp=(?P<sp>\d{1,9}) next-heal=(?P<heal>\d{1,9})(?!\d)")


@dataclass
class FailureReview:
    """What happened in the minute before a death or emergency recall."""

    time: float
    kind: str
    map: str
    cause: str
    detail: str
    attackers: dict[str, int] = field(default_factory=dict)
    peak_attackers: int = 0
    damage_by_type: dict[str, int] = field(default_factory=dict)
    damage_taken: int = 0
    # Estimated individual attackers at once (peak_individuals): three
    # orc warriors are one name but three attackers.
    peak_individuals: int = 0

    def summary(self) -> dict[str, Any]:
        return {
            "time": self.time, "kind": self.kind, "map": self.map,
            "cause": self.cause, "detail": self.detail,
            "attackers": dict(self.attackers), "peak_attackers": self.peak_attackers,
            "peak_individuals": self.peak_individuals,
            "damage_by_type": dict(self.damage_by_type),
            "damage_taken": self.damage_taken,
        }


# Player channels (libatrinik/socket.h CHAT_TYPE_CHAT..CHAT_TYPE_OPERATOR):
# anyone can type "<monster> hit you for N" or a death notice there.
PLAYER_CHANNELS = frozenset({3, 4, 5, 6, 7, 8})


def from_server(entry: tuple) -> bool:
    """Whether a (time, type, color, text) message is the server's own.

    Only server lines may teach the bot: a chat line, or one naming a player
    with the [a=#charname] link markup, is someone typing.
    """
    if len(entry) >= 3 and entry[1] in PLAYER_CHANNELS:
        return False
    return "[a=#charname]" not in str(entry[-1])


def parse_hit(text: str) -> tuple[str, int, str] | None:
    """(attacker, amount, damage type) of a "<who> hit you for N" line."""
    match = _HIT.match(str(text).strip())
    if match is None:
        return None
    return (match.group("who").strip(), int(match.group("amount")),
            (match.group("type") or "physical").strip().casefold())


def peak_attackers(hits: Iterable[tuple[float, str]]) -> int:
    """The most distinct attackers within any PACK_WINDOW_SECONDS of
    (time, attacker) hits: one sliding window over them in time order
    (linear, however busy the fight). The failure review and the fight
    records (terrain.py) both count packs with it."""
    peak, present, end = 0, {}, 0
    ordered = sorted(hits, key=lambda hit: hit[0])
    for stamp, who in ordered:
        while end < len(ordered) and ordered[end][0] - stamp <= PACK_WINDOW_SECONDS:
            present[ordered[end][1]] = present.get(ordered[end][1], 0) + 1
            end += 1
        peak = max(peak, len(present))
        present[who] -= 1
        if not present[who]:
            del present[who]
    return peak


# Hits of one name this close together are from different attackers. The
# hit text names no individual, and one monster swings far less often: an
# orc's weapon_speed of 0.035 per tick at 8 ticks a second is a swing about
# every 3.6 seconds (server/src/types/monster.c, weapon_speed_left).
BURST_SECONDS = 1.0
# One swing sends one "<who> hit you for N <type> damage" line per attack
# type it has (server/src/server/attack.c, the NROFATTACKS loop), all in
# one server tick (8 a second): lines of one name this close together are
# one swing, unless two name the same type.
SWING_SECONDS = 0.125
def _swings(hits: list[tuple[float, str]]) -> list[tuple[float, int]]:
    """(time, attackers) of one name's swings from its (time, type) hits:
    lines within SWING_SECONDS of a swing's first are that swing; as many
    attackers as the most lines of one type in it."""
    swings: list[tuple[float, int]] = []
    group: list[tuple[float, str]] = []
    for stamp, kind in sorted(hits):
        if group and stamp - group[0][0] > SWING_SECONDS:
            kinds = [entry[1] for entry in group]
            swings.append((group[0][0], max(kinds.count(each) for each in kinds)))
            group = []
        group.append((stamp, kind))
    if group:
        kinds = [entry[1] for entry in group]
        swings.append((group[0][0], max(kinds.count(each) for each in kinds)))
    return swings


def _burst(swings: list[tuple[float, int]]) -> int:
    """The most attackers among swings starting less than BURST_SECONDS
    apart, at least one."""
    best = 1
    for index, (start, _) in enumerate(swings):
        best = max(best, sum(count for stamp, count in swings[index:]
                             if stamp - start < BURST_SECONDS))
    return best


def peak_individuals(hits: Iterable[tuple],
                     monster: Callable[[str], bool] | None = None) -> int:
    """Estimated individual attackers at once among (time, attacker[,
    damage type]) hits.

    Only names ``monster`` accepts count (an authored monster kind,
    navigation's world graph): a hit named for a spell projectile ("magic
    bullet", "fire"), an effect or a trap is its caster's or nobody's, and
    one cone caster sends a "fire" line every tick its cone lives. Without
    ``monster`` every name counts. Within any PACK_WINDOW_SECONDS, one
    name's lines within SWING_SECONDS are one swing (one line per attack
    type), and the name counts as many attackers as its most swings less
    than BURST_SECONDS apart, at least one. The names are summed. An
    estimate: same-named attackers that never hit within a second of each
    other, or that swing in the same tick with the same attack types,
    count as one.
    """
    ordered = sorted(((float(hit[0]), str(hit[1]),
                       str(hit[2]) if len(hit) > 2 else "") for hit in hits
                      if monster is None or monster(str(hit[1]))),
                     key=lambda hit: hit[0])
    peak = 0
    for index, (start, _, _) in enumerate(ordered):
        window: dict[str, list[tuple[float, str]]] = {}
        for stamp, who, kind in ordered[index:]:
            if stamp - start > PACK_WINDOW_SECONDS:
                break
            window.setdefault(who, []).append((stamp, kind))
        peak = max(peak, sum(_burst(_swings(lines)) for lines in window.values()))
    return peak


def _teller(graph: Any, map_path: str, names: set[str],
            messages: Iterable[tuple]) -> Callable[[str], str]:
    """What a review calls each hit's name: itself without a ``graph``.
    ``messages``: the server's lines of its window, for who was there."""
    if graph is None:
        return lambda name: name
    from . import damage_sources
    trace = damage_sources.tracer(
        graph, map_path, names | damage_sources.present_names(messages))
    told: dict[str, str] = {}
    # A caster is told as its own hits name it.
    written = {damage_sources.plain(name): name for name in names}
    for name in names:
        source = trace(name)
        if len(source.casters) == 1:
            told[name] = written.get(source.casters[0], source.casters[0])
        elif source.what in ("", damage_sources.CREATURE):
            told[name] = name
        else:
            told[name] = f"{name} ({source.what})"
    return told.__getitem__


def review_failure(messages: Iterable[tuple], decisions: Iterable[dict],
                   failure: dict, spot_paths: Iterable[str], *,
                   monster: Callable[[str], bool] | None = None,
                   graph: Any = None) -> FailureReview:
    """Classify a failure from the combat messages and decisions before it.

    ``monster`` says which hit names are authored monster kinds, for
    peak_individuals. With the world ``graph``, a spell or missile is told
    under the creature that can have sent it, and a trap or an illness as
    what it is (damage_sources.py); the cause is judged as without it."""
    when = float(failure.get("time", 0.0) or 0.0)
    start = when - REVIEW_WINDOW_SECONDS
    # Scanned twice (hits, then starvation): a one-shot iterable must not
    # be exhausted by the first pass. Player chat never counts.
    messages = [entry for entry in messages if from_server(entry)]
    hits: list[tuple[float, str, int, str]] = []
    for entry in messages:
        stamp, text = float(entry[0]), str(entry[-1])
        if not start <= stamp <= when + 2.0:
            continue
        hit = parse_hit(text)
        if hit:
            hits.append((stamp, *hit))
    tell = _teller(graph, str(failure.get("map", "")), {who for _, who, _, _ in hits}, [
        entry for entry in messages if start <= float(entry[0]) <= when + 2.0])
    attackers: dict[str, int] = {}
    damage_by_type: dict[str, int] = {}
    for _, who, amount, kind in hits:
        attackers[tell(who)] = attackers.get(tell(who), 0) + 1
        damage_by_type[kind] = damage_by_type.get(kind, 0) + amount
    peak = peak_attackers((stamp, who) for stamp, who, _, _ in hits)
    individuals = peak_individuals(
        ((stamp, who, kind) for stamp, who, _, kind in hits), monster)
    damage = sum(damage_by_type.values())
    starved = any(
        record.get("action") == "emergency-disengage" and
        start <= float(record.get("time", 0.0) or 0.0) <= when + 2.0 and
        (match := _DISENGAGE.search(str(record.get("detail", "")))) is not None and
        int(match.group("heal")) > 0 and int(match.group("sp")) < int(match.group("heal"))
        for record in decisions)
    elemental = {kind: amount for kind, amount in damage_by_type.items()
                 if kind not in PHYSICAL and kind != "physical"}
    top_elemental = max(elemental.items(), key=lambda item: item[1], default=None)
    failure_map = str(failure.get("map", ""))
    starved_to_death = any(
        start <= float(entry[0]) <= when + 2.0 and
        "starved to death" in str(entry[-1]).casefold()
        for entry in messages)
    if starved_to_death:
        cause, detail = "starvation", "ran out of food"
    elif failure_map and failure_map not in set(spot_paths):
        cause, detail = "route", f"failed on {failure_map}, on the way to the spot"
    elif peak >= 2:
        cause = "pack"
        if len(attackers) >= 2:
            detail = (f"{min(peak, len(attackers))} attackers at once: " +
                      ", ".join(sorted(attackers)))
        else:
            # One caster under several names: its own and its spells'.
            only = next(iter(attackers))
            detail = f"{only}, with " + ", ".join(sorted(
                {who for _, who, _, _ in hits if who != only}))
    elif starved:
        cause, detail = "resources", "not enough spell points left for the next heal"
    elif top_elemental and damage and top_elemental[1] >= 0.4 * damage:
        cause = f"damage-type:{top_elemental[0]}"
        detail = f"{top_elemental[0]} did {top_elemental[1]} of {damage} damage"
    else:
        who = max(attackers.items(), key=lambda item: item[1])[0] if attackers else "unknown"
        cause, detail = "out-damaged", f"{who} out-damaged the character"
    return FailureReview(
        time=when, kind=str(failure.get("action", "")), map=failure_map,
        cause=cause, detail=detail, attackers=attackers, peak_attackers=peak,
        peak_individuals=individuals,
        damage_by_type=damage_by_type, damage_taken=damage)


def hits_between(messages: Iterable[tuple], start: float, end: float) -> dict[str, int]:
    """Damage per attacker from "<who> hit you for N" messages within [start, end]."""
    hits: dict[str, int] = {}
    for entry in messages:
        if from_server(entry) and start <= float(entry[0]) <= end:
            hit = parse_hit(str(entry[-1]))
            if hit:
                hits[hit[0]] = hits.get(hit[0], 0) + hit[1]
    return hits


def damage_between(messages: Iterable[tuple], start: float, end: float) -> int:
    """Damage from "<who> hit you for N" messages stamped within [start, end]."""
    return sum(hits_between(messages, start, end).values())


def spot_key(spot: dict | None, legs: Iterable[tuple[str, str]]) -> str:
    """A stable identity for a farm spot across rankings and restarts."""
    if spot and spot.get("path"):
        return str(spot["path"])
    return "|".join(path for path, _ in legs)


def effective_level(record: dict | None, now: float | None = None) -> int:
    """A spot's adaptation level now: its stored level, less one for every
    DECAY_SECONDS since its last lesson (``updated_at``, which only
    ``learn`` sets). A record without that time keeps its level."""
    record = record or {}
    try:
        level = int(record.get("level", 0) or 0)
        updated = float(record.get("updated_at", 0.0) or 0.0)
    except (TypeError, ValueError):
        return 0
    if updated <= 0.0:
        return max(0, min(MAX_LEVEL, level))
    now = time.time() if now is None else now
    decayed = int(max(0.0, now - updated) // DECAY_SECONDS)
    return max(0, min(MAX_LEVEL, level - decayed))


def margins(level: int, flee: float, heal: float) -> tuple[float, float]:
    """Recovery margins after ``level`` adaptations of a spot: each level
    a step above the base lines, at most FLEE_DRIFT and HEAL_DRIFT above
    them in all, and never above FLEE_CAP and HEAL_CAP (a base line above
    its cap is lowered to it). A stored level from before these bounds
    is clamped the same way, so old lessons cannot keep the lines high."""
    level = max(0, min(MAX_LEVEL, int(level)))
    return (min(FLEE_CAP, flee + min(FLEE_DRIFT, FLEE_STEP * level)),
            min(HEAL_CAP, heal + min(HEAL_DRIFT, HEAL_STEP * level)))


def remedies(review: FailureReview) -> tuple[str, ...]:
    """What the character should improve, beyond tighter margins at the spot."""
    if review.cause == "pack":
        return ("isolated pulls", "area spells for packs")
    if review.cause == "resources":
        return ("heal earlier", "more spell points and healing")
    if review.cause.startswith("damage-type:"):
        return (f"protection against {review.cause.split(':', 1)[1]}",)
    if review.cause == "out-damaged":
        return ("better weapon and armour",)
    if review.cause == "starvation":
        return ("keep food stocked",)
    return ("cautious route",)


def learn(record: dict, review: FailureReview, *, now: float | None = None,
          kit: dict | None = None, maps: Iterable[str] = (),
          map_damage: int | None = None,
          areas: Iterable[str] = (), trigger: str = "",
          left: Iterable[str] = ()) -> tuple[dict, bool]:
    """Fold a review into a spot's adaptation record; return (record, pause).

    ``kit`` describes the combat profile she failed with (the analyzer's),
    kept with the failure for ``kit_hazard``; ``maps`` are the spot's maps,
    kept so that its failures also count for overlapping spots, and
    ``areas`` the failure's area (the analyzer's region and map name),
    added to those kept, so that they count for every spot of the same
    area, sharing a map or not.
    ``map_damage`` is the damage she took on the failure map itself, kept
    so that route_death_maps blames only a map that actually hurt her.
    ``left`` names the areas of the farm she was still leaving: the failure
    counts for them (kit_hazard) and teaches this spot nothing: its level
    and the level's age stay.
    """
    now = time.time() if now is None else now
    record = dict(record or {})
    left = sorted(set(left))
    # A lesson builds on the level that still applies (effective_level).
    level = effective_level(record, now)
    # Only failures that happen with every tactic already at its maximum count
    # toward the last-resort pause; failures on the way up do not.
    failures = [stamp for stamp in record.get("failures", ())
                if now - float(stamp) <= PAUSE_WINDOW_SECONDS]
    if level >= MAX_LEVEL:
        failures.append(review.time)
    causes = dict(record.get("causes", {}))
    causes[review.cause] = int(causes.get(review.cause, 0)) + 1
    reviews = list(record.get("reviews", ()))[-(KEEP_REVIEWS - 1):]
    entry = review.summary()
    entry["remedies"] = list(remedies(review))
    reviews.append(entry)
    pause = level >= MAX_LEVEL and len(failures) >= PAUSE_FAILURES
    kit_failures = [entry for entry in record.get("kit_failures", ())
                    if isinstance(entry, dict) and
                    now - float(entry.get("time", 0.0) or 0.0) <=
                    KIT_HAZARD_WINDOW_SECONDS]
    failure = {"time": review.time, "cause": review.cause,
               "kind": review.kind, "map": review.map,
               "peak_individuals": int(review.peak_individuals),
               "kit": dict(kit or {})}
    if map_damage is not None:
        failure["map_damage"] = int(map_damage)
    if trigger:
        # What called an emergency recall (repulse).
        failure["trigger"] = str(trigger)[:16]
    areas = sorted(set(areas))
    if areas:
        # Each failure counts for its own area (kit_hazard), not for every
        # area its record has collected.
        failure["areas"] = areas
    if left:
        failure["left"] = left
    kit_failures.append(failure)
    maps = sorted(set(maps))
    if maps:
        record["maps"] = maps
    # Merged, for the record's spot: a circuit across two areas holds both.
    areas = sorted(set(areas) | record_areas(record))
    if areas:
        record["areas"] = areas
    if left:
        record.update(causes=causes, reviews=reviews,
                      kit_failures=kit_failures[-KEEP_REVIEWS:])
        record.setdefault("level", 0)
        record.setdefault("updated_at", now)
        return record, False
    record.update(level=min(MAX_LEVEL, level + 1), failures=failures[-PAUSE_FAILURES:],
                  causes=causes, reviews=reviews, updated_at=now,
                  kit_failures=kit_failures[-KEEP_REVIEWS:])
    return record, pause


def hazard_failure(entry: dict, record: dict | None = None) -> bool:
    """Whether a kit failure counts toward a kit hazard.

    Pack and out-damaged failures on the spot count, and so does a death on
    the way to it ("route"). An emergency recall on the way counts only
    with ROUTE_PACK_ATTACKERS or more individual attackers at once
    (peak_individuals). A failure stored before that was kept takes it
    from the review of the same time and kind in its ``record``.
    """
    cause = entry.get("cause")
    if cause in KIT_HAZARD_CAUSES:
        return True
    if cause != "route":
        return False
    if entry.get("kind") == "death":
        return True
    return (entry.get("kind") == "emergency-recall" and
            _peak_individuals(entry, record) >= ROUTE_PACK_ATTACKERS)


def repulse(entry: dict) -> bool:
    """Whether a kit failure is an emergency recall real danger called
    (REPULSE_TRIGGERS)."""
    return (entry.get("kind") == "emergency-recall" and
            entry.get("trigger") in REPULSE_TRIGGERS)


def _peak_individuals(entry: dict, record: dict | None) -> int:
    """A kit failure's estimated individual attackers at once
    (peak_individuals), from its own entry, else from the review of the
    same time and kind: its peak_individuals, or for a review stored
    before that, its distinct names (peak_attackers, a lower bound)."""
    def number(value) -> int:
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    if "peak_individuals" in entry:
        return number(entry.get("peak_individuals"))
    for review in (record or {}).get("reviews", ()) or ():
        if (isinstance(review, dict) and review.get("time") == entry.get("time") and
                review.get("kind") == entry.get("kind")):
            return number(review.get("peak_individuals",
                                     review.get("peak_attackers")))
    return 0


def route_death_times(adaptations: dict | None,
                      applies: Callable[[dict], bool], *,
                      now: float | None = None) -> dict[str, float]:
    """Maps she recently died on, or fled by recall from, on the way to a
    farm, each with the time of its newest such failure.

    Each route death (a kit failure of kind "death", cause "route") keeps
    the map she actually died on, the transit map, in its kit failure. That map is a
    farm-selection hazard for ROUTE_DEATH_HAZARD_SECONDS, for every spot
    whose route enters it, whichever spot she was heading to. ``applies``
    judges the kit the death happened with (a genuinely improved kit clears
    it). A route emergency recall counts the same way when that map hurt
    her (map_damage above 0): live, three recalls on the underground city
    entrance did not stop the circuit routing through it, and then she
    died there. Only pack recalls count toward kit hazards
    (hazard_failure). Neither counts on a map that did not hurt her
    (map_damage 0: she died of earlier hits after crossing onto it), as for
    the navigation's learned route hazards; a death stored before
    map_damage was kept counts, a recall stored without it does not.
    """
    now = time.time() if now is None else now
    maps: dict[str, float] = {}
    for record in (adaptations or {}).values():
        if not isinstance(record, dict):
            continue
        for entry in record.get("kit_failures", ()):
            if not (isinstance(entry, dict) and entry.get("cause") == "route" and
                    entry.get("map")):
                continue
            if entry.get("kind") == "death":
                hurt = int(entry.get("map_damage", 1) or 0) > 0
            elif entry.get("kind") == "emergency-recall":
                hurt = int(entry.get("map_damage", 0) or 0) > 0
            else:
                continue
            if (hurt and now - float(entry.get("time", 0.0) or 0.0) <=
                    ROUTE_DEATH_HAZARD_SECONDS and
                    applies(entry.get("kit") or {})):
                path = str(entry["map"])
                maps[path] = max(maps.get(path, 0.0),
                                 float(entry.get("time", 0.0) or 0.0))
    return maps


def route_death_maps(adaptations: dict | None,
                     applies: Callable[[dict], bool], *,
                     now: float | None = None) -> set[str]:
    """The maps of route_death_times."""
    return set(route_death_times(adaptations, applies, now=now))


def record_maps(key: str, record: dict) -> set[str]:
    """The maps of the spot an adaptation record belongs to.

    Records stored before the maps were kept have only their key: a
    single-map spot's analyzer path ("maps/..." under the content root)
    names its map; a circuit's ("circuit[a + b]") holds base names only and
    yields none, so such a record still counts for its own spot
    (kit_hazard matches the key) but not for its siblings.
    """
    maps = record.get("maps")
    if isinstance(maps, (list, tuple)):
        return {str(path) for path in maps}
    key = str(key)
    if key.startswith("maps/"):
        return {"/" + key.removeprefix("maps/")}
    return set()


def _shares_map(key: str, record: dict, maps: set[str]) -> bool:
    """Whether record_maps shares a map with ``maps``, without building the
    set: kit_hazard asks it of every record for every ranked spot."""
    recorded = record.get("maps")
    if isinstance(recorded, (list, tuple)):
        return not maps.isdisjoint(map(str, recorded))
    return not maps.isdisjoint(record_maps(key, record))


def _shares_area(record: dict, areas: set[str]) -> bool:
    """The same for record_areas and ``areas``."""
    recorded = record.get("areas")
    return (isinstance(recorded, (list, tuple)) and
            not areas.isdisjoint(map(str, filter(None, recorded))))


def record_areas(record: dict) -> set[str]:
    """The areas (the analyzer's region and map name) of the spot an
    adaptation record belongs to; none for a record stored before areas
    were kept, which then counts by its maps alone."""
    areas = record.get("areas") if isinstance(record, dict) else None
    if isinstance(areas, (list, tuple)):
        return {str(area) for area in areas if area}
    return set()


def kit_hazard(adaptations: dict | None, key: str, maps: Iterable[str],
               same_kit: Callable[[dict], bool], *,
               now: float | None = None, areas: Iterable[str] = ()) -> bool:
    """Whether the area of spot ``key`` on ``maps`` is hazardous for a kit.

    True after KIT_HAZARD_FAILURES qualifying failures (hazard_failure:
    pack recalls on the way included), or REPULSE_FAILURES real-danger
    recalls (repulse)
    within the window, each with a kit ``same_kit`` judges the same as hers
    now, summed over the spot's own record and every record whose spot
    shares a map with ``maps`` or an area with ``areas``. The analyzer
    ranks overlapping circuits for one area; each must not need its own
    deaths, and neither must a circuit or single map of the same area with
    no map in common (live, on 2026-11-25, moving from the world_17_72
    circuits to world_16_74 restarted the count, and she died twice more
    in the Burnt Forest). A death on the way counts for the spot she was
    travelling to, not for spots on the road map; an emergency recall while
    she was still leaving another farm (``left``, learn) counts for that
    farm's area alone. A materially different
    kit (the analyzer's own test) clears it, and so does time.
    """
    now = time.time() if now is None else now
    maps = set(maps)
    areas = set(areas)
    count = repulses = 0
    for record_key, record in (adaptations or {}).items():
        # A record without a kit failure never counts.
        if not isinstance(record, dict) or not record.get("kit_failures", ()):
            continue
        spot = record_key == key or _shares_map(record_key, record, maps)
        if not spot and not areas:
            continue
        shared = spot or _shares_area(record, areas)

        def counts(entry: dict) -> bool:
            left = entry.get("left")
            if left:
                return bool(set(left) & areas)
            if not shared:
                return False
            # Same spot or a shared map: every failure. Area alone: only a
            # failure of that area; one stored before failures kept their
            # area takes its record's.
            if spot:
                return True
            own = entry.get("areas")
            own = ({str(area) for area in own} if isinstance(own, (list, tuple))
                   else record_areas(record))
            return bool(own & areas)

        for entry in record.get("kit_failures", ()):
            if not (isinstance(entry, dict) and counts(entry) and
                    now - float(entry.get("time", 0.0) or 0.0) <=
                    KIT_HAZARD_WINDOW_SECONDS and
                    same_kit(entry.get("kit") or {})):
                continue
            count += hazard_failure(entry, record)
            repulses += repulse(entry)
    return count >= KIT_HAZARD_FAILURES or repulses >= REPULSE_FAILURES


def improvement_goals(adaptations: dict) -> dict[str, Any]:
    """Aggregate longer-term goals across spots for gear and spell choices."""
    goals: dict[str, Any] = {"area_spells": False, "protection": {},
                             "offence": 0, "healing": 0}
    for record in (adaptations or {}).values():
        for cause, count in (record.get("causes") or {}).items():
            if cause == "pack":
                goals["area_spells"] = True
            elif cause == "resources":
                goals["healing"] += int(count)
            elif cause == "out-damaged":
                goals["offence"] += int(count)
            elif cause.startswith("damage-type:"):
                kind = cause.split(":", 1)[1]
                goals["protection"][kind] = goals["protection"].get(kind, 0) + int(count)
    return goals
