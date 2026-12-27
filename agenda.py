"""What she does next on her own: one ordered chooser (docs/AUTOPLAY.md).

``Agenda.choose`` returns her next quest step or exploring trip, with the
reason for it, or None: then she farms, and ``Agenda.why`` says why no trip
is due. ``Agenda.postponed`` keeps, per open quest, why it is not tried now.
``Agenda.finish`` keeps how a trip ended: a death or a failure makes that
quest or map wait, longer each time, danger on an exploring trip the whole
place it was in, and never holds up another
(``GameState.outing_tries``, kept across restarts).

Autoplay owns the trips themselves (AutoplayTask._start_outing): this module
only reads her state and the world graph.
"""

from __future__ import annotations

import re
import sqlite3
import time
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Iterable

from . import (constants as c, feedback_producers, hunts, navigation, planner, quest_keys, route_events,
               unlocks)
from .catalog_quest_tasks import (POLICIES, RECOMMENDED_QUEST_ORDER, active_part,
                                  quest_level, quest_transit_level, trip_danger)
from .route_blocks import active_subjects, map_subject

QUEST = "quest"
KEY = "key"
EXPLORE = "explore"
HUNT = "hunt"

# How far above her combat level a quest step or an unseen map may be.
NEAR_LEVELS = 5
# She farms this long between exploring trips.
FARM_STRETCH_SECONDS = 45 * 60.0
# A wait after a failure doubles from the first to the last value. After a
# death or an emergency recall it ends early once her combat level rose by
# STRONGER_LEVELS for each of them; any other failure (a way that is shut, a
# time-out) is not a matter of strength.
DANGER_WAIT_SECONDS = (6 * 3600.0, 7 * 24 * 3600.0)
FAILURE_WAIT_SECONDS = (3600.0, 24 * 3600.0)
STRONGER_LEVELS = 2
# A way that was shut on this many tries stays shut: she waits this long, or
# until her keys, her quests or the world she plans with changed or she is
# BLOCKED_LEVELS stronger, but no less than the usual wait. Live, from
# 2026-12-24 to 27, she stood before the same doorway nine times.
BLOCKED_TRIES = 3
BLOCKED_WAIT_SECONDS = 7 * 24 * 3600.0
BLOCKED_LEVELS = 5
# A record this long past its wait is forgotten, and its count with it.
FORGET_SECONDS = 14 * 24 * 3600.0
MAX_TRIES = 200
# After a death she starts again only with this much health and mana.
RESTED_SHARE = 0.95
# An explored map counts as seen this long; her route records say so too,
# except for a map she recalled out of.
SEEN_SECONDS = 30 * 24 * 3600.0
EXPLORE_MAPS = 3

# How a postponement by a locked door starts (Agenda._key).
NO_WAY = "no way to"

# How a trip ended (Agenda.finish).
DONE, FAILED, DANGER = "done", "failed", "danger"


@dataclass(frozen=True, slots=True)
class Choice:
    """One trip: ``key`` names its record in her tries."""

    kind: str
    key: str
    label: str
    why: str
    quest: str = ""
    # The quest's part she set out for: a wait holds for that part only.
    part: str = ""
    maps: tuple[str, ...] = ()
    # For a key: the monster that carries it, and the lock it opens. For a
    # hunt: its door (hunts.Door).
    carrier: Any = None
    lock_id: str = ""
    # She cannot walk home from there: a quest is done in one go.
    one_way: bool = False


def round_trip_maps(graph: Any, home: tuple[str, tuple[int, int]],
                 access: Any) -> frozenset[str]:
    """The maps she can walk to from ``home`` and back: one whole-world
    search, for the planner worker (planner.Answers)."""
    rooms, _, offsets, targets, *_ = graph._component_states(
        *home, None, allow_locked=access)
    entered_from: dict[int, list[int]] = defaultdict(list)
    for room in range(len(rooms)):
        for target in targets[offsets[room]:offsets[room + 1]]:
            entered_from[target].append(room)
    back, queue = {0}, [0]
    while queue:
        for room in entered_from[queue.pop()]:
            if room not in back:
                back.add(room)
                queue.append(room)
    return frozenset(rooms[room][0] for room in back)


def way_shut(why: str) -> bool:
    """Whether a trip failed at a way that is shut, not at time or danger:
    a friend stands in it, or the world she knows has none. Not a route the
    owner blocked, or one closed only by hazards or for now
    (NavigateTask._for_now): those open again by themselves."""
    return navigation.FRIEND_CLOSED in why or (
        "no component route" in why and not any(
            text in why for text in ("route for now", "known hazard", "owner block")))


def clock_text(at: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(at))


def map_level(graph: Any, path: str) -> int:
    """How strong a map is: its difficulty, or its strongest resident."""
    node = graph.nodes[path]
    return max([int(node.difficulty or 0)] +
               [int(spawn.level or 0) for spawn in graph.named_spawns.get(path, ())
                if not spawn.peaceful])


def rested(client: Any) -> bool:
    stats = client.state.stats
    return all(int(stats.get(now, 0) or 0) >=
               RESTED_SHARE * int(stats.get(most, 0) or 0)
               for now, most in (("hp", "maxhp"), ("sp", "maxsp")))


def ready_rod(client: Any) -> bool:
    """A rod of recall that can fire: her walk home uses it, but never a
    wand or the spell (navigation.recall_home_walk)."""
    return any(item.item_type == c.TYPE_ROD
               for item in navigation.FarmTask.emergency_recall_candidates(client))


class Agenda:
    def __init__(self, graph: Any):
        self.graph = graph
        self.answers = planner.Answers(graph)
        self.why = ""
        self.undecided = False
        self.postponed: dict[str, str] = {}
        # Quest places in a part of their map she cannot get to.
        self.shut: frozenset[tuple] = frozenset()
        self._readable: frozenset[str] | None = None
        self._content: Any = None

    # Her tries.

    @staticmethod
    def tries(client: Any) -> dict[str, dict[str, Any]]:
        return getattr(client.state, "outing_tries", None) or {}

    def waits(self, client: Any, key: str, now: float) -> str:
        """Why ``key`` waits, or "" when it may be tried."""
        row = self.tries(client).get(key)
        if not row:
            return ""
        why = str(row.get("why") or "failed")
        until = float(row.get("until") or 0.0)
        level = row.get("level") if row.get("deaths") else None
        # Each death or recall asks for more: live, on 2026-12-24, two levels after her
        # third she went again, two hours early, and died the same way.
        gain = STRONGER_LEVELS * max(1, int(row.get("deaths") or 0))
        stronger = (level is not None and
                    quest_transit_level(client) >= int(level) + gain)
        if now < until and not stronger and not self._past_part(client, key, row) and not (
                self._way_changed(client, row, now)):
            return f"tries again after {clock_text(until)}: {why}"
        if row.get("deaths") and not rested(client):
            return f"rests to full health and mana before another try: {why}"
        return ""

    def _world_now(self, client: Any) -> str:
        """What can open a shut way: her keys and quests, and the content
        her world graph is made of."""
        return (f"{unlocks.unlock_state(client, self.graph).fingerprint}|"
                f"{feedback_producers.versions().get('content', '')}")

    def _way_changed(self, client: Any, row: dict[str, Any], now: float) -> bool:
        """Whether a way kept shut (BLOCKED_TRIES) may be open by now."""
        if not row.get("world") or now < float(row.get("retry") or 0.0):
            return False
        return (row["world"] != self._world_now(client) or
                quest_transit_level(client) >=
                int(row.get("shut_level") or 0) + BLOCKED_LEVELS)

    def _area(self, path: str) -> frozenset[str]:
        """The maps of the place ``path`` is on, itself included
        (navigation.area_maps: a name that covers a whole island is none)."""
        areas = navigation.area_maps(self.graph)
        return frozenset({path}).union(*(
            areas[area] for area in navigation.map_areas(self.graph, (path,))))

    def _dangers(self, client: Any, now: float) -> dict[str, str]:
        """The records of danger at a place, each with a map of that place.
        Up to v1.252.0 such a danger was kept with the map she was going to."""
        return {key: key.partition(":")[2] for key, row in self.tries(client).items()
                if row.get("deaths") and
                float(row.get("until") or 0.0) + FORGET_SECONDS > now and (
                    key.startswith("place:") or
                    key.startswith("map:") and not row.get("on_the_way"))}

    def _danger_place(self, choice: Choice, where: str) -> str:
        """The map of a trip's place in which she met danger at ``where``
        (unknown: her goal's), or "" when it was on the way."""
        if not where:
            return choice.maps[0]
        return where if any(where in self._area(path) for path in choice.maps) else ""

    @staticmethod
    def _past_part(client: Any, key: str, row: dict[str, Any]) -> bool:
        """Whether the quest has moved on from the part ``row`` failed at.
        Live, on 2026-12-23, she handed in a letter on a trip that then ran
        out of time, and the next part, a talk one map from home, waited 16
        hours for it."""
        kind, _, name = key.partition(":")
        return (kind == QUEST and name in POLICIES and
                isinstance(row.get("part"), str) and
                row["part"] != active_part(client, POLICIES[name]))

    def _keep(self, client: Any, key: str, row: dict[str, Any] | None,
              now: float) -> None:
        kept = {other: value for other, value in self.tries(client).items()
                if other != key and
                float(value.get("until") or 0.0) + FORGET_SECONDS > now}
        if row is not None:
            kept[key] = row
        # Too many: maps she has merely seen go first, never a wait.
        newest = sorted(kept.items(), key=lambda pair: (
            pair[1].get("why") == "seen", -float(pair[1]["until"])))
        client.set_outing_tries(dict(newest[:MAX_TRIES]))

    def finish(self, client: Any, choice: Choice, ended: str, why: str = "",
               *, since: float = 0.0, now: float | None = None) -> str:
        """Keep how ``choice``, started at ``since``, ended; how long it
        waits, as text."""
        now = time.time() if now is None else now
        if choice.kind in (EXPLORE, HUNT):
            self._keep(client, EXPLORE, {
                "until": now + FARM_STRETCH_SECONDS, "level": None, "last": choice.kind,
                "why": "she farms for a while between trips"}, now)
        if ended == DONE and choice.kind == HUNT:
            self._keep(client, choice.key, {
                "until": now + hunts.AGAIN_SECONDS, "level": None,
                "why": why or "hunted lately"}, now)
            return f"again after {clock_text(now + hunts.AGAIN_SECONDS)}"
        if ended == DONE:
            self._keep(client, choice.key, None, now)
            for path in choice.maps if choice.kind == EXPLORE else ():
                self._keep(client, f"map:{path}", {
                    "until": now + SEEN_SECONDS, "level": None, "why": "seen"}, now)
            return ""
        key = choice.key
        where = self._danger_map(client, since) if ended == DANGER else ""
        row = dict(self.tries(client).get(key) or {})
        if choice.kind == QUEST:
            # A time-out is the trip's; a death is the part's she had come to.
            part = (active_part(client, POLICIES[choice.quest])
                    if ended == DANGER and choice.quest in POLICIES else choice.part)
            if row.get("part", part) != part:
                row = {}
            row["part"] = part
        elif choice.kind == EXPLORE and ended == DANGER:
            place = self._danger_place(choice, where)
            if place:
                # The place is dangerous, not that one map: one record for
                # all of it. Live, on 2026-12-25 and 26, she went to one
                # island four times, each time to another map of it.
                area, rows = self._area(place), self.tries(client)
                past = [other for other, path in self._dangers(client, now).items()
                        if path in area]
                row = {"deaths": sum(int(rows[other]["deaths"]) for other in past)}
                for other in past:
                    self._keep(client, other, None, now)
                key = f"place:{place}"
            else:
                row["on_the_way"] = True
        kind = "deaths" if ended == DANGER else "fails"
        shut = ended == FAILED and way_shut(why)
        if shut:
            # Up to v1.260.0 only the last reason was kept, with every failure.
            before = row.get("shut", row.get("fails") if way_shut(
                str(row.get("why") or "")) else 0)
            row["shut"] = int(before or 0) + 1
        row[kind] = times = int(row.get(kind) or 0) + 1
        first, most = DANGER_WAIT_SECONDS if ended == DANGER else FAILURE_WAIT_SECONDS
        until = now + min(most, first * 2 ** min(20, times - 1))
        for name in ("world", "retry", "shut_level"):
            row.pop(name, None)
        if shut and row["shut"] >= BLOCKED_TRIES:
            row.update(world=self._world_now(client), retry=until,
                       shut_level=quest_transit_level(client))
            until = now + BLOCKED_WAIT_SECONDS
        row.update(until=until, why=why[:300],
                   level=quest_transit_level(client) if ended == DANGER else None)
        self._keep(client, key, row, now)
        if row.get("world") and choice.kind == EXPLORE and navigation.FRIEND_CLOSED in why:
            # He closes the way to the trip's other maps too.
            for path in choice.maps[1:]:
                self._keep(client, f"map:{path}", dict(row), now)
        if ended == DANGER:
            self._avoid_danger_map(client, choice, where, until)
        if self._past_part(client, key, row):
            return "she got a step further, so it may go on at once"
        return f"tries again after {clock_text(until)}" + (
            ", or once her keys, her quests, the world or her strength changed"
            if row.get("world") else "")

    @staticmethod
    def _danger_map(client: Any, since: float) -> str:
        """The map she last died on or recalled from since ``since``, or ""."""
        return next((str(record.get("map") or "")
                     for record in reversed(getattr(client, "decision_history", ()))
                     if trip_danger(record) and
                     float(record.get("time") or 0.0) >= since), "")

    @staticmethod
    def _avoid_danger_map(client: Any, choice: Choice, path: str,
                          until: float) -> None:
        """The next try goes round ``path``, the map she died on or recalled
        from, when there is a way round (navigation relaxes a hazard only
        without one)."""
        goals = set(choice.maps)
        if choice.quest:
            goals.update(quest_maps(client, choice.quest))
        if path and path not in goals:
            client.remember_route_hazard(path, until)

    # Choosing.

    def choose(self, client: Any, *, farming: bool = True, quests_only: bool = False,
               now: float | None = None) -> Choice | None:
        """Her next trip, or None. A key is fetched only while ``farming``:
        its fight uses the farm circuit's build and margins. ``undecided``
        says that None only means not yet."""
        now = time.time() if now is None else now
        self.why, self.undecided = "", True
        if not getattr(client.state, "quests_loaded", False):
            self.why = "waiting for her quest list"
            return None
        origin = navigation.route_death_origin(client, self.graph)
        access = unlocks.unlock_state(client, self.graph).access
        reach = origin and navigation._reachable_from(
            client, self.graph, origin, frozenset(), access, True)
        if reach is None:
            self.why = "working out where she can go"
            return None
        # Where she cannot walk home from she goes only with a ready rod.
        # Asked by the room she starts from, not her square, so it is asked once.
        home = origin[0], origin[2]
        answered, round_trip = self.answers.ask(round_trip_maps, home, access)
        if not answered or round_trip is None:
            self.why = "working out where she can come back from"
            return None
        # Reaching a place's map is not reaching its room.
        answered, shut = self.answers.ask(
            quest_keys.shut_places, home, access, ALL_PLACES)
        if not answered:
            self.why = "working out which quest places are shut off"
            return None
        self.shut = shut or frozenset()
        one_way = frozenset(reach) - round_trip
        self.undecided = False
        quest = self._quest(client, reach, one_way, now)
        if quest is not None or quests_only:
            return quest
        if farming:
            decided, key = self._key(client, reach, one_way, home, access, now)
            if key is not None or not decided:
                return key
        # Hunts and exploring trips share her time off the farm, in turns.
        turns = [self._explore]
        if farming and not self.waits(client, EXPLORE, now):
            last = self.tries(client).get(EXPLORE, {}).get("last")
            turns.insert(1 if last == HUNT else 0, self._hunt)
        for turn in turns:
            choice = turn(client, reach, one_way, now)
            if choice is not None or self.undecided:
                return choice
        return None

    def _hunt(self, client: Any, reach: Iterable[str], one_way: Iterable[str],
              now: float) -> Choice | None:
        """A dragon she can shoot from a doorway (hunts.py): one she has not
        hunted yet first, then the best rated, then the nearest."""
        answered, found = self.answers.ask(hunts.doors)
        if not answered:
            self.undecided = True
            self.why = "working out which dragons she can shoot from a doorway"
            return None
        level = quest_transit_level(client)
        quarantine = getattr(client.state, "farm_zone_quarantine", {}) or {}
        marked = navigation.out_of_league_marks(client)
        ready, why = [], ""
        for door in found or ():
            waits = self.waits(client, door.key, now)
            closed = next((path for path in (door.outside, door.inside)
                           if float(quarantine.get(path, 0.0) or 0.0) > now), "")
            refused = (
                f"no way to {door.outside}" if door.outside not in reach else
                "no ready rod of recall" if not ready_rod(client) else
                f"stays off {closed} for now" if closed else
                "out of her league" if navigation.FarmTask._kind_key(door.named) in marked else
                next((f"{path} is blocked by the owner"
                      for path in (door.outside, door.inside)
                      if map_subject(path) in active_subjects(client)), "") or
                waits or hunts.refusal(client, door, level))
            if refused:
                why = why or f"{door.named}: {refused}"
            else:
                ready.append(door)
        if not ready:
            if why:
                self.why += f"; no dragon to hunt ({why})"
            return None
        hops = navigation.map_hops(self.graph, client.state.map.path)
        door = min(ready, key=lambda door: (
            door.key in self.tries(client), -round(hunts.safety(client, door), 2),
            hops.get(door.outside, len(self.graph.nodes)), door.key))
        return Choice(HUNT, door.key, f"Hunting a {door.named} (level {door.level})",
                      f"she can shoot it from a doorway; rated {hunts.safety(client, door):.2f}",
                      maps=(door.outside, door.inside), carrier=door)

    def _quest(self, client: Any, reach: Iterable[str], one_way: Iterable[str],
               now: float) -> Choice | None:
        """The first open quest nothing postpones; started ones first."""
        quests = client.state.quests
        names = [name for name in RECOMMENDED_QUEST_ORDER if name in POLICIES and
                 (name not in quests or quests[name].status != "completed")]
        postponed = {name: self.quest_refusal(client, name, reach, now) for name in names}
        stranded = {name for name in names if not postponed[name] and
                    not set(one_way).isdisjoint(quest_maps(client, name))}
        if not ready_rod(client):
            postponed.update(dict.fromkeys(
                stranded, "no way to walk home, and no ready rod of recall"))
        ready = sorted((name for name in names if not postponed[name]),
                       key=lambda name: name not in quests)
        self._note_postponed(client, {name: why for name, why in postponed.items() if why})
        if not ready:
            self.why = ("every open quest waits" if names else "every quest is done")
            return None
        name = ready[0]
        part = active_part(client, POLICIES[name])
        why = ("she has started it" if name in quests else
               "the next open quest within her strength")
        return Choice(QUEST, f"quest:{name}", f"Quest: {name}" + (f" ({part})" if part else ""),
                      why, quest=name, part=part, one_way=name in stranded)

    def quest_refusal(self, client: Any, name: str, reach: Iterable[str],
                      now: float) -> str:
        """Why the quest's next step is not tried now, or ""."""
        policy = POLICIES[name]
        part = policy.parts.get(active_part(client, policy))
        level, wanted = quest_transit_level(client), quest_level(name, part)
        if level + NEAR_LEVELS < wanted:
            return f"wants about level {wanted}; she fights at {level}"
        waits = self.waits(client, f"quest:{name}", now)
        if waits:
            return waits
        if part is not None and part.action.kind == "dependency":
            other = part.action.item
            if not any(re.search(part.action.target, item.name, re.I)
                       for item in client.state.inventory):
                done = client.state.quests.get(other)
                return (f"the item {other} gives is not in her bags"
                        if done is not None and done.status == "completed" else
                        f"needs {other} first")
        for path, x, y in quest_places(client, name):
            if path not in reach or (path, x, y) in self.shut:
                return f"{NO_WAY} {path} with the keys she has"
            refused = self._map_refusal(client, path)
            if refused:
                return refused
        return ""

    def _key(self, client: Any, reach: Iterable[str], one_way: Iterable[str],
             home: tuple, access: Any, now: float) -> tuple[bool, Choice | None]:
        """(decided, the key to fetch for the first quest a locked door
        holds up)."""
        if access is True:
            return True, None
        quarantine = getattr(client.state, "farm_zone_quarantine", {}) or {}
        level = quest_transit_level(client)
        for name, why in list(self.postponed.items()):
            goals = tuple(place for place in quest_places(client, name)
                          if place[0] not in reach or place in self.shut)
            if not goals or not why.startswith(NO_WAY):
                continue
            answered, found = self.answers.ask(
                quest_keys.next_key, home, frozenset(access), goals, level)
            if not answered:
                self.why = f"working out which keys {name} needs"
                return False, None
            if found is None:
                continue
            carrier, lock_id = found
            if carrier.map_path in one_way and not ready_rod(client):
                self.why = f"{carrier.key_name}: no way to walk home, and no ready rod of recall"
                continue
            key = f"key:{lock_id}"
            hunted = navigation.key_hunt_retry_at(client, lock_id, failures_only=True)
            closed = float(quarantine.get(carrier.map_path, 0.0) or 0.0)
            waits = (self.waits(client, key, now) or
                     (f"hunted lately, tries again after {clock_text(hunted)}"
                      if hunted > now else "") or
                     (f"stays off {carrier.map_path} until {clock_text(closed)}"
                      if closed > now else "") or
                     self._map_refusal(client, carrier.map_path) or
                     (f"{carrier.map_path} holds creatures she steps away from"
                      if navigation.dangerous_residents(
                          self.graph, carrier.map_path,
                          int(client.state.stats.get("level", 0) or 0)) else ""))
            if waits:
                self.why = f"{carrier.key_name}: {waits}"
                continue
            return True, Choice(KEY, key, f"Fetching {carrier.key_name}",
                                f"{carrier.monster_name} carries it, and {name} needs it",
                                maps=(carrier.map_path,), carrier=carrier,
                                lock_id=lock_id)
        return True, None

    def _map_refusal(self, client: Any, path: str) -> str:
        if map_subject(path) in active_subjects(client):
            return f"{path} is blocked by the owner"
        kinds = navigation.residents_out_of_league(
            self.graph, (path,), navigation.out_of_league_marks(client))
        return f"out of her league on {path}: {', '.join(kinds)}" if kinds else ""

    def _note_postponed(self, client: Any, postponed: dict[str, str]) -> None:
        for name, why in postponed.items():
            if self.postponed.get(name) != why:
                client.record_action("quest-postponed", f"{name}: {why}")
        self.postponed = postponed

    def _explore(self, client: Any, reach: Iterable[str], one_way: Iterable[str],
                 now: float) -> Choice | None:
        """An unseen map near her strength: a new region first, then one with
        something to hear or read, then the nearest."""
        waits = self.waits(client, EXPLORE, now)
        if waits:
            self.why += f"; explores after {clock_text(self.tries(client)[EXPLORE]['until'])}"
            return None
        seen = self._seen(client)
        limit = quest_transit_level(client) + NEAR_LEVELS
        quarantine = getattr(client.state, "farm_zone_quarantine", {}) or {}
        nodes = self.graph.nodes
        if ready_rod(client):
            one_way = ()
        unseen = {path for path in reach
                  if path not in seen and path not in one_way and not nodes[path].pvp and
                  "/apartments/" not in path and
                  float(quarantine.get(path, 0.0) or 0.0) <= now and
                  map_level(self.graph, path) <= limit and
                  not self.waits(client, f"map:{path}", now) and
                  not self._map_refusal(client, path)}
        # A place that nearly killed her waits as a whole, and after that she
        # goes only to its maps that are not above her.
        level = quest_transit_level(client)
        for key, path in self._dangers(client, now).items():
            waits = self.waits(client, key, now)
            unseen -= {other for other in self._area(path) & unseen
                       if waits or map_level(self.graph, other) > level}
        if not unseen:
            self.why += "; no unseen map near her strength is in reach"
            return None
        regions = {nodes[path].region for path in seen if path in nodes}
        readable = self._still_to_read(client, unseen)
        hops = navigation.map_hops(self.graph, client.state.map.path)
        path = min(unseen, key=lambda path: (
            nodes[path].region in regions, path not in readable,
            hops.get(path, len(nodes)), path))
        beside = sorted({edge.destination for edge in nodes[path].edges} & unseen - {path},
                        key=lambda other: (other not in readable, other))
        maps = (path, *beside[:EXPLORE_MAPS - 1])
        name = nodes[path].name or path
        why = ("a region she has never been to" if nodes[path].region not in regions else
               "someone to talk to or something to read there" if path in readable else
               "the nearest map she has not seen")
        return Choice(EXPLORE, f"map:{path}", f"Exploring {name}", why, maps=maps)

    def _seen(self, client: Any) -> set[str]:
        """Maps she has walked, from her route records (kept a month)."""
        seen = {client.state.map.path, *(getattr(client.state, "route_map_visits", {}) or {})}
        character = getattr(client, "_memory_character", "")
        if character:
            try:
                subjects = client._memory_store().route_traversals(
                    character, timeout=route_events.WRITE_TIMEOUT)
            except (sqlite3.Error, OSError, ValueError):
                subjects = {}
            prefix = map_subject("")
            seen.update(subject[len(prefix):] for subject in subjects
                        if subject.startswith(prefix))
        return seen

    def _still_to_read(self, client: Any, paths: Iterable[str]) -> set[str]:
        """Those of ``paths`` with a stop left for her (reading.plan): an
        NPC she has not heard this week, an unread sign or a bookcase.
        Live, on 2026-12-23, seven of nine trips went to maps whose only
        NPCs she had heard or cannot talk to, or whose text is no sign:
        "something to read there", and 0 stops."""
        from . import curiosity, knowledge, reading
        paths = set(paths) & self._places_to_read(client)
        if not paths:
            return set()
        talked = curiosity._known(client, knowledge.NPC,
                                  since=time.time() - curiosity.NPC_AGAIN_SECONDS)
        read = curiosity._known(client, knowledge.SIGN)
        return {path for path in paths
                if reading.plan(client, self.graph, path, talked=talked, read=read)[0]}

    def _places_to_read(self, client: Any) -> frozenset[str]:
        """Maps with an NPC to talk to, a sign or a library bookcase."""
        content = getattr(client, "authored_content", None)
        if self._readable is None or content is not self._content:
            self._content = content
            self._readable = frozenset(
                {source for source, *_ in getattr(self.graph, "dialogue_npcs", ())} |
                {key[0] for key in getattr(content, "sources", {})} |
                set(getattr(content, "libraries", {})))
        return self._readable


def quest_places(client: Any, name: str) -> list[tuple[str, int, int]]:
    """The places, as (map, x, y), the quest's next step goes to."""
    policy = POLICIES[name]
    part = policy.parts.get(active_part(client, policy))
    if part is None:
        places = [policy.start.place]
    elif part.action.kind == "dependency":
        places = [part.turnin_place]
    else:
        places = [part.action.place, part.turnin_place]
    return list(dict.fromkeys(
        (place.map_path, place.x, place.y) for place in places if place is not None))


def quest_maps(client: Any, name: str) -> list[str]:
    """The maps the quest's next step goes to."""
    return list(dict.fromkeys(path for path, _, _ in quest_places(client, name)))


def next_map(client: Any, name: str) -> str:
    """The map the quest's next step goes to first: once her part's counter
    is full, where she hands it in."""
    part = active_part(client, POLICIES[name])
    live = next((row for row in getattr(client.state.quests.get(name), "parts", ())
                 if row.name == part), None)
    full = (live is not None and live.current is not None and
            live.required is not None and live.current >= live.required)
    return quest_maps(client, name)[-1 if full else 0]


# Every quest's places, asked about at once (Agenda.choose).
ALL_PLACES = tuple(sorted({
    (place.map_path, place.x, place.y)
    for policy in POLICIES.values()
    for place in (policy.start.place, *(
        place for part in policy.parts.values()
        for place in (part.action.place, part.turnin_place)))
    if place is not None}))
