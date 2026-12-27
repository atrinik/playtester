"""Dragon hunts: one strong creature shot from a doorway (docs/AUTOPLAY.md).

Owner request, 2026-12-27: dragons are far below her level, and she can kill
them from range. A dragon breathes five squares far, rests about five seconds
after every spell and never heals. So she goes in by a walk-on exit beside
which one stands, shoots from six or seven squares away, steps back out before
it has come close, recovers outside and goes in again.

- ``doors`` finds, for the planner worker, every dragon that can be shot this
  way: a clear line to all of its body, every other creature's notice radius
  kept, a few steps from the exit, and nothing hostile outside.
- ``safety`` rates one for her as the farm analyzer rates a pull; under
  SAFETY she does not go.
- ``HuntTask`` is the trip. Her emergency recall watches it as any trip.

She takes no loot yet: the corpse lies among the others.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from . import builds, constants as c
from .model import MapObject, body_gap, body_squares
from .navigation import (NavigateThenTask, _ArriveTask, optional_trip)
from .tasks import (SERVER_TICK_SECONDS, BotTask, ConeShot, FarmTask, SafetyPolicy,
                    TaskStatus, ray_split, tiled_neighbours,
                    area_caster_identities)

log = logging.getLogger(__name__)

RACE = "dragon"
SPELL = "magic bullet"
# Five bullets for one cast, once she knows it. Its timer holds her other
# spells and her rod for eleven seconds, so she leaves at once. The five start
# within 0.6 s, each aimed only if she still sees the dragon then: the last
# may miss when a rock hides it on her way out. Waiting in its sight would cost
# more. Those in the air fly on without her.
SWARM, SWARM_WIZARDRY = "bullet swarm", 65
# All but the last start beside her: a step this many eighths of a turn off
# the FIRE direction, and one step back (types/swarm_spell.c).
SWARM_STARTS = {1: (-3, -2, -1, 0, 0, 0, 1, 2, 3), 0: (-3, -2, -2, -1, 0, 0, 1, 2, 2, 3)}
# The squares she shoots from: outside a cone's reach (5), within sight.
NEAR, FAR = 6, 7
STEPS = 8
# A farm pull is refused below this too (encounter safety, owner limits).
SAFETY = 0.80
BAD_PULL = 6
LEVELS_ABOVE = 3
# A monster rests this long after a spell; the way out must take less.
CAST_REST_SECONDS = 5.0
REACTION_SECONDS = 1.6          # noticing it, and her own cast's timer
SPEED_LEAST = 0.5
# After a kill, or finding nobody there, that dragon waits this long.
AGAIN_SECONDS = 24 * 3600.0


@dataclass(frozen=True, slots=True)
class Door:
    """A dragon and the doorway she shoots it from. All squares but
    ``entrance`` and ``wait`` are in ``inside``'s coordinates."""

    named: str
    level: int
    max_hp: int
    spawn: tuple[str, int, int]
    outside: str
    wait: tuple[int, int]           # where she lands outside
    entrance: tuple[int, int]       # the walk-on exit there
    inside: str
    arrival: tuple[int, int]
    exit: tuple[int, int]
    square: tuple[int, int]
    target: tuple[int, int]         # its body's first square
    steps: int                      # from the firing square to the exit
    others: int                     # of its kind within BAD_PULL of the square

    @property
    def key(self) -> str:
        path, x, y = self.spawn
        return f"hunt:{path}:{x},{y}"


def _gap(square: tuple[int, int], body: Iterable[tuple[int, int]]) -> int:
    return min(max(abs(square[0] - x), abs(square[1] - y)) for x, y in body)


def _around(point: tuple[int, int]) -> list[tuple[int, int]]:
    return [(point[0] + dx, point[1] + dy) for dx, dy in c.DIRECTION_DELTAS.values()]


def doors(graph: Any) -> tuple[Door, ...]:
    """The best door of every dragon that has one, for planner.Answers."""
    nodes, spawns = graph.nodes, graph.named_spawns
    homes = {path for path, rows in spawns.items()
             if any(row.race == RACE and row.body for row in rows)}
    around = homes | {other for path in homes
                      for other, _, _ in graph._seam_neighbours(path)}
    best: dict[tuple, tuple[tuple, Door]] = {}
    for inside in sorted(around):
        exits = [edge for edge in nodes[inside].edges
                 if edge.kind == "exit" and edge.automatic and edge.destination in nodes and
                 edge.destination != inside and
                 all(row.peaceful for row in spawns.get(edge.destination, ()))]
        if not exits:
            continue
        frame = [(inside, 0, 0), *graph._seam_neighbours(inside)]
        walls = {(x + dx, y + dy) for path, dx, dy in frame
                 for x, y in nodes[path].blocked | nodes[path].doors}
        bodies = [(row, [(row.x + dx + px, row.y + dy + py)
                         for px, py in ((0, 0), *row.body)])
                  for path, dx, dy in frame for row in spawns.get(path, ())
                  if not row.peaceful]
        for back in exits:
            for into in nodes[back.destination].edges:
                if (into.destination != inside or into.kind != "exit" or
                        not into.automatic or
                        _gap((into.destination_x, into.destination_y),
                             [(back.x, back.y)]) > 1):
                    continue
                for found in _from_door(graph, inside, back, into, walls, bodies):
                    rank = found.steps, found.square
                    if found.spawn not in best or rank < best[found.spawn][0]:
                        best[found.spawn] = rank, found
    return tuple(door for _, door in sorted(best.values(), key=lambda pair: pair[1].key))


def _from_door(graph: Any, inside: str, back: Any, into: Any,
               walls: set, bodies: list) -> Iterable[Door]:
    node = graph.nodes[inside]
    arrival = into.destination_x, into.destination_y
    # Never inside anyone's notice radius, on the way either.
    noticed = [(body, max(1, row.aggro_radius)) for row, body in bodies]

    def quiet(square: tuple[int, int]) -> bool:
        return (node.walkable(*square) and square not in node.automatic_exits and
                all(_gap(square, body) > radius for body, radius in noticed))

    if not quiet(arrival):
        return
    away, ring = {arrival: _gap(arrival, [(back.x, back.y)])}, [arrival]
    while ring:
        ring = [point for square in ring for point in _around(square)
                if point not in away and away[square] < STEPS and quiet(point) and
                away.setdefault(point, away[square] + 1)]
    for row, body in bodies:
        if (row.race != RACE or not row.body or row.rerolled or not row.max_hp or
                not row.level or not row.aggro_radius):
            continue
        closed = walls | {square for other, squares in bodies if other is not row
                          for square in squares}
        for square in sorted(away, key=lambda point: (away[point], point)):
            if not NEAR <= _gap(square, body) <= FAR or any(
                    (square[0] + dx, square[1] + dy) in closed
                    for x, y in body
                    for dx, dy in ray_split(x - square[0], y - square[1],
                                            FarmTask.BULLET_RANGE)[0]):
                continue
            yield Door(row.named, row.level, row.max_hp, (row.map_path, row.x, row.y),
                       back.destination, (back.destination_x, back.destination_y),
                       (into.x, into.y), inside, arrival, (back.x, back.y), square,
                       body[0], away[square], sum(
                           _gap(square, squares) <= BAD_PULL
                           for other, squares in bodies
                           if other is not row and other.race == RACE))
            break


def cast_damage(client: Any, level: int) -> float:
    """What one breath of a dragon of this level does to her: three hits of
    its cone (90% land) against her lower protection of fire and cold."""
    kept = getattr(client.state, "protections", None) or {}
    lowest = min(float(kept.get(c.ATTACK_NAMES.index(name), 0) or 0)
                 for name in ("fire", "cold"))
    return 3 * 0.9 * 3 * (0.75 + level / 4) * (100 - lowest) / 100


def safety(client: Any, door: Door) -> float:
    """As the analyzer rates a pull: one breath a visit, two when a second
    dragon wakes (the simulated visits cost less)."""
    most = max(1.0, float(client.state.stats.get("maxhp", 0) or 0))
    cast = cast_damage(client, door.level)
    return 0.75 * (1 - cast / most) + 0.25 / (1 + 2 * cast / most)


def refusal(client: Any, door: Door, level: int) -> str:
    """Why she does not hunt this dragon now, or ""."""
    if door.level > level + LEVELS_ABOVE:
        return f"level {door.level} is above her {level}"
    speed = float(client.state.stats.get("speed", 0) or 0)
    if speed < SPEED_LEAST:
        return f"she is too slow ({speed:.2f}): her load comes first"
    out = REACTION_SECONDS + (door.steps + 1) * SERVER_TICK_SECONDS / speed
    if out > CAST_REST_SECONDS:
        return f"the way out takes {out:.1f} s"
    if 1 + door.others > BAD_PULL:
        return "too many dragons near that door"
    rated = safety(client, door)
    if rated < SAFETY:
        return f"rated {rated:.3f}, under {SAFETY:.2f}"
    return ""


class HuntTask(BotTask):
    """Walk to a door, shoot its dragon from it, step out to recover, until
    it is dead (class docs: this module's)."""

    TOTAL_SECONDS = 30 * 60.0
    DOOR_SECONDS = 15 * 60.0
    # Outside she waits out the chase, then until she is well.
    OUTSIDE_SECONDS = 12.0
    HEALTHY = 0.95
    CASTS = 2                       # with mana for at least so many
    FRUITLESS = 3
    NO_SHOT_SECONDS = 60.0
    LANDED_SECONDS = 3.0            # a swarm's last bullet has hit by then
    EMPTY_SECONDS = 3.0
    # A step not taken is sent again after this; her timer holds no step.
    STEP_SECONDS = 1.5
    # On the way out she moves this often, or gives the hunt up.
    STUCK_SECONDS = 6.0
    # A stranger this near ends the visit, awake or not.
    CLOSE = 3

    def __init__(self, graph: Any, door: Door, *,
                 margins: tuple[float, float] = (0.80, 0.86),
                 clock: Callable[[], float] = time.monotonic):
        super().__init__(f"hunt:{door.named}")
        self.graph, self.door, self.clock = graph, door, clock
        flee, heal = margins
        # Her fighter: its casts, and the books her emergency recall keeps
        # (AutoplayTask._trip_recall).
        self.task = FarmTask(zone=door.inside, combat_spell=SPELL, safety=SafetyPolicy(
            heal_below=heal, flee_below=flee))
        self.walk = optional_trip(NavigateThenTask(
            graph, door.outside, _ArriveTask("hunt-door"), destination_xy=door.wait,
            combat_approach=True, safety=self.task.safety))
        self.resting = False
        self.leaving = ""
        self.result = ""            # what she tells the agenda when done
        self.trouble = ""           # why it failed, told once outside
        self.tally = {"bolts": 0, "visits": 0, "hurt": 0, "lost": 0, "most": 0}
        self.lowest = 1.0
        self._began = self._at_door = None
        self._out_since = float("-inf")
        self._inside_since: float | None = None
        self._entered: tuple[float, int] = (0.0, 0)     # wall clock, HP
        self._least = 0
        self._fruitless = 0
        self._shot_at = 0.0
        self._empty_since: float | None = None
        self._swarmed = False       # her swarm of this visit is away
        self._first: dict[int, tuple] = {}
        self._sent: tuple[tuple, float] | None = None
        self._stood: tuple[tuple, float] | None = None
        self._terrain: Any = None
        self._kin = {row.named.casefold() for rows in graph.named_spawns.values()
                     for row in rows if row.race == RACE and row.named}

    # What she sees.

    def _creatures(self, client: Any) -> list[tuple[int, int, MapObject, int]]:
        m = client.state.map
        cx, cy = m.width // 2, m.height // 2
        return [(x, y, obj, body_gap(x, y, obj, cx, cy))
                for x, y, obj in m.targets(friendly=False) if (x, y) != (cx, cy)]

    def _far_below(self, client: Any, seen: list) -> set[int]:
        """Those too weak to mind; never another of its kind, whatever she
        has grown to."""
        kin = {obj.target_id for _, _, obj, _ in seen
               if any(name in (obj.name or "").casefold() for name in self._kin)}
        return NavigateThenTask.outclassed_in(
            client, [(gap, x, y, obj) for x, y, obj, gap in seen], graph=self.graph) - kin

    def _anchor(self, client: Any, x: int, y: int, obj: MapObject) -> tuple[int, int]:
        m = client.state.map
        ax, ay = body_squares(x, y, obj)[0]
        return m.world_x + ax - m.width // 2, m.world_y + ay - m.height // 2

    def _awake(self, client: Any, x: int, y: int, obj: MapObject) -> bool:
        """It moves, strikes, or has moved or turned since she came in."""
        now = self._anchor(client, x, y, obj), obj.direction
        return bool(obj.anim_flags & (c.ANIM_MOVING | c.ANIM_ATTACKING)) or (
            self._first.setdefault(obj.target_id, now) != now)

    def _target(self, client: Any, seen: list) -> tuple | None:
        """Her dragon: of its name, the nearest to where it lives."""
        names = [entry for entry in seen
                 if self.door.named.casefold() in (entry[2].name or "").casefold()]
        return min(names, default=None, key=lambda entry: _gap(
            self._anchor(client, *entry[:3]), [self.door.target]))

    # Steps.

    def _here(self, client: Any) -> tuple[str, int, int]:
        m = client.state.map
        return m.path, m.world_x, m.world_y

    async def _step(self, client: Any, goal: tuple[int, int], now: float) -> bool:
        """One step towards ``goal`` on this map; False with no way."""
        path, *here = place = self._here(client)
        if self._sent is not None and self._sent[0] == place and (
                now - self._sent[1] < self.STEP_SECONDS):
            return True
        m = client.state.map
        taken = {(m.world_x + bx - m.width // 2, m.world_y + by - m.height // 2)
                 for x, y, obj in m.targets()
                 if (x, y) != (m.width // 2, m.height // 2)
                 for bx, by in body_squares(x, y, obj)} - {tuple(here)}
        way = [point for point in self.graph.local_path(
            path, tuple(here), goal, excluded=taken) if point != tuple(here)]
        if not way:
            return False
        delta = way[0][0] - here[0], way[0][1] - here[1]
        direction = next((number for number, step in c.DIRECTION_DELTAS.items()
                          if step == delta), 0)
        if not direction:
            return False
        self._sent = place, now
        await client.move(direction)
        return True

    # The trip.

    async def tick(self, client: Any) -> None:
        if self.status == TaskStatus.READY:
            await self.start(client)
        if self.status != TaskStatus.RUNNING:
            return
        now = self.clock()
        if self._began is None:
            self._began = now
        if self._at_door is None:
            if now - self._began > self.TOTAL_SECONDS:
                self._end(client, "it took over half an hour to get there")
                return
            await self.walk.tick(client)
            if self.walk.status == TaskStatus.FAILED:
                self._end(client, self.walk.error or "the walk failed")
            elif self.walk.status == TaskStatus.COMPLETE:
                self._at_door = now
            return
        self.task.walk_terrain_lent = self._lend(client)
        await self.task.hold_caster_combat_off(client, now)
        self.resting = False
        if client.state.map.path == self.door.outside:
            await self._outside(client, now)
        elif client.state.map.path == self.door.inside:
            await self._inside(client, now)
        else:
            self._end(client, f"she came to {client.state.map.path}")

    def _lend(self, client: Any) -> Any:
        node = self.graph.nodes.get(client.state.map.path)
        if node is None:
            return None
        if self._terrain is None or self._terrain[0] is not node:
            around = tiled_neighbours(self.graph, node)
            self._terrain = node, around, area_caster_identities(node, around)
        return self._terrain

    def _end(self, client: Any, trouble: str = "") -> None:
        self.task.walk_terrain_lent = None
        door, tally = self.door, self.tally
        client.record_action("hunt-end", (
            f"{door.named} level {door.level}: {trouble or self.result}; "
            f"{tally['bolts']} bolts in {tally['visits']} visits, {tally['lost']} HP lost, "
            f"at most {tally['most']} in one, lowest {self.lowest:.0%}, "
            f"rated {safety(client, door):.2f}"))
        if trouble:
            self.fail(trouble)
        else:
            self.complete()

    def _killed(self, client: Any) -> bool:
        since = self._entered[0]
        for entry in reversed(client.state.messages):
            if float(entry[0]) < since:
                return False
            if str(entry[-1]).casefold().startswith(
                    f"you killed {self.door.named.casefold()}"):
                return True
        return False

    def _hurt_it(self, client: Any) -> bool:
        since, start = self._entered[0], f"you hit {self.door.named.casefold()} for "
        for entry in reversed(client.state.messages):
            if float(entry[0]) < since:
                return False
            text = str(entry[-1]).casefold()
            if text.startswith(start) and not text.startswith(start + "0 "):
                return True
        return False

    def _settle_visit(self, client: Any) -> None:
        """She was outside for a while, her last bullets landed: what that
        visit brought and cost."""
        self._inside_since = None
        lost = max(0, self._entered[1] - self._least)
        self.tally["lost"] += lost
        self.tally["most"] = max(self.tally["most"], lost)
        hurt = self._hurt_it(client)
        self.tally["hurt"] += hurt
        self._fruitless = 0 if hurt else self._fruitless + 1
        if self._killed(client):
            self.result, self.trouble = "killed it", ""
        bad = 2 * cast_damage(client, self.door.level)
        if not (self.result or self.trouble):
            if lost > bad:
                self.trouble = f"one visit cost her {lost} HP, over the {bad:.0f} it was rated"
            elif self._fruitless >= self.FRUITLESS:
                self.trouble = f"{self.FRUITLESS} visits in a row did not hurt it"

    async def _outside(self, client: Any, now: float) -> None:
        seen = self._creatures(client)
        weak = self._far_below(client, seen)
        company = any(gap <= self.CLOSE and obj.target_id not in weak
                      for _, _, obj, gap in seen)
        if self._inside_since is not None:
            if self._out_since < self._inside_since:
                self._out_since, self.leaving, self._sent = now, "", None
            if (company or not self._swarmed or self._killed(client) or
                    now - self._out_since >= self.LANDED_SECONDS):
                self._settle_visit(client)
        if self._inside_since is None and (self.result or self.trouble):
            self._end(client, self.trouble)
            return
        if company:
            # The walk home defends her; standing here nothing would.
            self._end(client, "something hostile was at the door")
            return
        if self._inside_since is None and now - self._at_door > self.DOOR_SECONDS:
            self._end(client, "a quarter of an hour at its door was not enough")
            return
        # She stands still: the cave outside is full of other exits.
        self.resting = True
        if not await self.task.safety.enforce(client, heal_to=self.HEALTHY):
            return
        if now - self._out_since < self.OUTSIDE_SECONDS or not self._well(client):
            return
        from .agenda import ready_rod
        if not ready_rod(client):
            self._end(client, "no ready rod of recall")
            return
        refused = refusal(client, self.door, self.door.level)
        if refused:
            self._end(client, refused)
            return
        self.resting = False
        if not await self._step(client, self.door.entrance, now):
            self._end(client, "no way through the door")

    def _well(self, client: Any) -> bool:
        stats, spell = client.state.stats, self._spell(client)
        if spell is None:
            return True             # the shot says so
        wanted = self.task.healing_mana_reserve(client) + self.CASTS * int(
            spell.extra.get("cost", 0) or 0)
        return (int(stats.get("hp", 0) or 0) >= self.HEALTHY * int(stats.get("maxhp", 0) or 0) and
                int(stats.get("sp", 0) or 0) >= min(
                    wanted, self.HEALTHY * int(stats.get("maxsp", 0) or 0)))

    def _spell(self, client: Any) -> Any:
        known = {item.name.casefold(): item for item in client.state.inventory
                 if item.item_type == c.TYPE_SPELL}
        if (SWARM in known and
                builds.skill_level(client.state, "wizardry spells") >= SWARM_WIZARDRY):
            return known[SWARM]
        return known.get(SPELL)

    def _leave_reason(self, client: Any, now: float, seen: list,
                      target: tuple | None) -> str:
        stats = client.state.stats
        share = int(stats.get("hp", 0) or 0) / max(1, int(stats.get("maxhp", 1) or 1))
        if self._killed(client):
            self.result = "killed it"
            return self.result
        if share <= self.task.safety.flee_below:
            return "she was hurt"
        if self._swarmed:
            return "her swarm is away"
        at_square = self._here(client)[1:] == self.door.square
        for x, y, obj, gap in seen:
            awake = self._awake(client, x, y, obj)
            if target is not None and obj is target[2]:
                if gap < NEAR and (awake or at_square):
                    return "it came close"
            elif obj.target_id in self._weak:
                if gap <= 1:
                    return "something is beside her"
            elif awake or gap <= self.CLOSE:
                return f"{obj.name or 'another'} woke"
        spell = self._spell(client)
        if spell is None:
            self.trouble = f"she does not know {SPELL}"
            return self.trouble
        if not self.task.offensive_spell_affordable(client, spell):
            return "out of mana"
        if at_square and now - self._shot_at > self.NO_SHOT_SECONDS:
            self.trouble = "no clear shot for a minute"
            return self.trouble
        return ""

    async def _inside(self, client: Any, now: float) -> None:
        seen = self._creatures(client)
        if self._inside_since is None:
            self._inside_since = self._shot_at = now
            self._entered = time.time(), int(client.state.stats.get("hp", 0) or 0)
            self._least = self._entered[1]
            self._first, self._sent, self._stood = {}, None, None
            self._empty_since, self._swarmed = None, False
            self.tally["visits"] += 1
        self._weak = self._far_below(client, seen)
        target = self._target(client, seen)
        stats = client.state.stats
        self._least = min(self._least, int(stats.get("hp", 0) or 0))
        self.lowest = min(self.lowest, int(stats.get("hp", 0) or 0) /
                          max(1, int(stats.get("maxhp", 1) or 1)))
        if not self.leaving:
            self.leaving = self._leave_reason(client, now, seen, target)
            if self.leaving:
                self._sent = None
                client.record_action("hunt-leave", self.leaving)
        if self.leaving:
            # A heal clears the server's queue, her step in it: only with no
            # way to step.
            place = self._here(client)
            if self._stood is None or self._stood[0] != place:
                self._stood = place, now
            elif now - self._stood[1] > self.STUCK_SECONDS:
                # Autoplay's own walks fight their way out, or recall.
                self._end(client, "" if self.result else
                          f"the way out was blocked ({self.leaving})")
                return
            if not await self._step(client, self.door.exit, now):
                await self.task.safety.enforce(client, top_up=False)
            return
        if self._here(client)[1:] != self.door.square:
            if not await self._step(client, self.door.square, now):
                self.leaving = "the way to her square is blocked"
            return
        if target is None:
            self._empty_since = self._empty_since or now
            if now - self._empty_since >= self.EMPTY_SECONDS:
                self.result = self.leaving = "it was not there"
            return
        self._empty_since = None
        if await self.task.safety.enforce(client, top_up=False):
            await self._shoot(client, target, now)

    def _swarm_direction(self, client: Any, target: tuple, direction: int) -> int:
        """The FIRE direction that lets most of a swarm through: it decides
        only where the bullets start, and one that starts in a rock is lost.
        ``direction``, towards the target, wins a tie."""
        x, y, obj, _ = target
        m, fighter = client.state.map, self.task
        here = m.width // 2, m.height // 2

        def share(way: int) -> float:
            back, starts = c.DIRECTION_DELTAS[way], SWARM_STARTS[way & 1]
            clear = 0
            for turn in starts:
                step = c.DIRECTION_DELTAS[(way + turn - 1) % 8 + 1]
                offset = step[0] - back[0], step[1] - back[1]
                clear += (not fighter._ray_blocked_by_terrain(client, here, offset) and
                          fighter.bullet_ray_clear(client, x, y, obj.target_id, origin=(
                              here[0] + offset[0], here[1] + offset[1])))
            return clear / len(starts)

        return max(c.DIRECTION_DELTAS, key=lambda way: (share(way), way == direction))

    async def _shoot(self, client: Any, target: tuple, now: float) -> None:
        x, y, obj, gap = target
        spell, fighter = self._spell(client), self.task
        if not fighter.cast_timer_ready(client, now):
            return
        m, swarm = client.state.map, spell.name.casefold() == SWARM
        if not fighter.bullet_ray_clear(client, x, y, obj.target_id):
            return
        direction = fighter._attack_direction(m.width // 2, m.height // 2, x, y)
        if swarm:
            direction = self._swarm_direction(client, target, direction)
        if await fighter.send_cone_cast(client, spell, ConeShot(
                target_id=obj.target_id, x=x, y=y, direction=direction, distance=gap,
                ring=gap, aligned=False, covered=(obj.target_id,), hits=1, bystanders=0)):
            # Judged by the visit (_hurt_it), not as a cone.
            fighter._cone_effect = None
            self._shot_at = now
            self.tally["bolts"] += 1
            self._swarmed = swarm
            client.record_action("lone-bolt", (
                f"{self.door.named} at {gap}" + (", a swarm" if swarm else "")))
