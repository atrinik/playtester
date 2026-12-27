"""Dragon hunts: shooting one from a doorway (hunts.py)."""

import asyncio
import dataclasses
import time
import types
import unittest
from unittest import mock

from . import agenda, constants as c, hunts
from .hunts import HuntTask
from .model import GameState, Item, MapObject, MapState
from .navigation import MapEdge, MapNode, NamedSpawn, WorldGraph
from .tasks import TaskStatus

CAVE, ISLE = "/cave", "/isle"
BODY = ((1, 0), (0, 1), (1, 1))
SHAPE = 3 << 4                  # MAP2's 2x2 shape


def wyrm(x, y, level=60, name="red wyrm", **more):
    return NamedSpawn(ISLE, x, y, name, (name,), level=level, max_hp=600, aggro_radius=3,
                      race="dragon", body=BODY, **more)


def world(*spawns, walls=()):
    """A cave with a walk-on exit at 3,3 to the isle's 5,10, whose exit back
    is beside it at 4,10."""
    graph = WorldGraph()
    for path in (CAVE, ISLE):
        node = graph.nodes[path] = MapNode(path, width=24, height=24)
        node.terrain = {(x, y): 1 for x in range(24) for y in range(24)}
    graph.nodes[ISLE].blocked = set(walls)
    for source, x, y, to, tx, ty in ((CAVE, 3, 3, ISLE, 5, 10), (ISLE, 4, 10, CAVE, 4, 3)):
        graph.nodes[source].edges.append(
            MapEdge(source, to, x, y, tx, ty, "exit", automatic=True))
        graph.nodes[source].automatic_exits.add((x, y))
    for spawn in spawns:
        graph.named_spawns[spawn.map_path].append(spawn)
    return graph


class DoorTests(unittest.TestCase):
    def test_she_shoots_from_out_of_its_breath_with_a_clear_line(self):
        door, = hunts.doors(world(wyrm(12, 10)))
        self.assertEqual((door.outside, door.wait, door.entrance), (CAVE, (4, 3), (3, 3)))
        self.assertEqual((door.arrival, door.exit), ((5, 10), (4, 10)))
        gap = min(max(abs(door.square[0] - x), abs(door.square[1] - y))
                  for x in (12, 13) for y in (10, 11))
        self.assertIn(gap, (6, 7))
        self.assertEqual(door.key, "hunt:/isle:12,10")

    def test_a_wall_a_neighbour_or_someone_outside_closes_a_door(self):
        wall = {(9, y) for y in range(24)}
        self.assertEqual(hunts.doors(world(wyrm(12, 10), walls=wall)), ())
        # Another dragon that would notice her as she lands.
        doors = hunts.doors(world(wyrm(12, 10), wyrm(6, 12)))
        self.assertEqual(doors, ())
        guard = NamedSpawn(CAVE, 9, 9, "guard", ("guard",), level=60, max_hp=9)
        self.assertEqual(hunts.doors(world(wyrm(12, 10), guard)), ())
        # One whose level is rolled again is no known fight.
        self.assertEqual(hunts.doors(world(wyrm(12, 10, rerolled=True))), ())

    def test_no_bolt_crosses_another_ones_body(self):
        # Alone, the target is shot from 6,10; the second one's body lies there.
        alone, = hunts.doors(world(wyrm(13, 10)))
        door = next(door for door in hunts.doors(world(wyrm(13, 10), wyrm(10, 11)))
                    if door.spawn[1] == 13)
        self.assertNotEqual(door.square, alone.square)
        other = {(10, 11), (11, 11), (10, 12), (11, 12)}
        from .tasks import FarmTask, ray_split
        for x, y in ((13, 10), (14, 10), (13, 11), (14, 11)):
            before, _ = ray_split(x - door.square[0], y - door.square[1], FarmTask.BULLET_RANGE)
            self.assertFalse(other & {(door.square[0] + dx, door.square[1] + dy)
                                      for dx, dy in before})

    def test_the_real_island(self):
        from .test_bot import built_graph
        found = {door.named: door for door in hunts.doors(built_graph())}
        self.assertEqual({name: (door.inside, door.square, door.steps)
                          for name, door in found.items()},
                         {"black dragon": ("/shattered_islands/world_4_73", (22, 15), 3),
                          "blue dragon": ("/shattered_islands/world_4_73", (23, 13), 4)})


class RatingTests(unittest.TestCase):
    def client(self, hp=742, speed=0.6, **kept):
        return types.SimpleNamespace(state=types.SimpleNamespace(
            stats={"maxhp": hp, "speed": speed},
            protections={c.ATTACK_NAMES.index(name): value for name, value in kept.items()}))

    def door(self, level):
        return hunts.doors(world(wyrm(12, 10, level)))[0]

    def test_the_owners_limit_holds(self):
        her = self.client()
        self.assertAlmostEqual(hunts.safety(her, self.door(60)), 0.807, places=3)
        self.assertEqual(hunts.refusal(her, self.door(60), 82), "")
        self.assertIn("rated 0.799, under 0.80", hunts.refusal(her, self.door(63), 82))
        # Both elements count: a black one breathes either.
        self.assertIn("under", hunts.refusal(self.client(fire=50), self.door(63), 82))
        self.assertEqual(hunts.refusal(self.client(fire=20, cold=20), self.door(63), 82), "")

    def test_a_visit_costs_no_more_than_it_is_rated(self):
        # The simulated visits (real map, both dragons, a quarter harder hits)
        # cost at most 171.
        self.assertGreater(2 * hunts.cast_damage(self.client(), 60), 171)

    def test_slow_or_outlevelled_she_stays_away(self):
        self.assertIn("too slow", hunts.refusal(self.client(speed=0.15), self.door(60), 82))
        self.assertIn("above her", hunts.refusal(self.client(), self.door(60), 50))


class HuntTests(unittest.TestCase):
    """Whole hunts in a small world: her steps and bolts carried out."""

    def setUp(self):
        self.graph = world(wyrm(12, 10))
        self.door, = hunts.doors(self.graph)
        self.now = 1000.0
        self.dragon = {"at": [12, 10], "hp": 600, "flags": 0, "id": 50}
        self.others = []
        self.records, self.steps = [], []
        self.client = client = types.SimpleNamespace(
            state=GameState(phase="playing", player_tag=7), faces={}, messages=[],
            world_graph=self.graph, decision_history=[])
        client.state.stats.update(level=82, hp=742, maxhp=742, sp=300, maxsp=300, speed=0.6,
                                  food=900)
        client.state.place_item(Item(1, item_type=c.TYPE_SPELL, name="magic bullet", extra={
            "cost": 35, "flags": c.SPELL_DESC_DIRECTION}), 7)
        client.record_action = lambda name, detail="", **_: self.records.append((name, detail))
        for name in ("clear_actions", "set_combat", "clear_target", "target_at", "apply"):
            setattr(client, name, mock.AsyncMock())
        client.move, client.fire = self.move, self.fire
        self.put(CAVE, 4, 3)
        for patcher in (mock.patch("atrinik_bot.tasks.select_target",
                                   mock.AsyncMock(return_value=True)),
                        mock.patch("atrinik_bot.agenda.ready_rod", lambda client: True),
                        mock.patch("time.monotonic", lambda: self.now)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.arrive()

    def arrive(self):
        self.task = HuntTask(self.graph, self.door, clock=lambda: self.now)
        self.task.walk.tick = mock.AsyncMock()
        self.task.walk.status = TaskStatus.COMPLETE

    def put(self, path, x, y):
        self.at = path, x, y
        m = self.client.state.map = MapState(path=path, width=17, height=17, world_x=x, world_y=y)
        if path == ISLE:
            for one in [self.dragon] * (self.dragon["hp"] > 0) + self.others:
                vx, vy = one["at"][0] - x + 8, one["at"][1] - y + 8
                if 0 <= vx < 17 and 0 <= vy < 17:
                    m.tile(vx, vy).objects[5] = MapObject(
                        5, 1, 0, 0, name=one.get("name", "red wyrm"), target_id=one["id"],
                        quick_pos=SHAPE, anim_flags=one["flags"])

    async def move(self, direction, run=False):
        path, x, y = self.at
        dx, dy = c.DIRECTION_DELTAS[direction]
        self.steps.append((path, x + dx, y + dy))
        for edge in self.graph.nodes[path].edges:
            if (edge.x, edge.y) == (x + dx, y + dy):
                return self.put(edge.destination, edge.destination_x, edge.destination_y)
        self.put(path, x + dx, y + dy)

    async def fire(self, direction, tag):
        self.client.state.stats["sp"] -= 35
        self.dragon["hp"] -= 115
        self.client.state.stat_observed_at["action_time"] = self.now + 0.1
        self.client.state.stats["action_time"] = 1.125
        self.say("You hit red wyrm for 115 (0) with weapon magic.")
        if self.dragon["hp"] <= 0:
            self.say("You killed red wyrm with magic bullet.")
        self.after_bolt()

    def after_bolt(self):
        pass

    def say(self, text):
        self.client.state.messages.append((time.time(), 0, "", text))

    def run_for(self, seconds, each=lambda: None):
        async def play():
            end = self.now + seconds
            while self.now < end and self.task.status in (TaskStatus.READY, TaskStatus.RUNNING):
                each()
                self.put(*self.at)
                await self.task.tick(self.client)
                self.now += 0.25
        asyncio.run(play())

    def did(self, name):
        return [detail for found, detail in self.records if found == name]

    def test_a_dragon_that_stays_is_shot_dead_and_she_comes_out(self):
        self.run_for(120)
        self.assertEqual((self.task.status, self.task.result), (TaskStatus.COMPLETE, "killed it"))
        self.assertEqual(self.at[0], CAVE)
        self.assertEqual(len(self.did("lone-bolt")), 6)
        self.assertEqual(self.did("hunt-leave"), ["killed it"])
        self.assertIn("killed it; 6 bolts in 1 visits, 0 HP lost", self.did("hunt-end")[0])

    def learn_the_swarm(self, wizardry=70):
        self.client.state.place_item(Item(2, item_type=c.TYPE_SPELL, name="bullet swarm", extra={
            "cost": 43, "flags": c.SPELL_DESC_DIRECTION}), 7)
        self.client.state.place_item(Item(3, item_type=c.TYPE_SKILL, name="wizardry spells",
                                          extra={"level": wizardry}), 7)
        self.landing, self.tags = [], []

        async def fire(direction, tag):
            self.tags.append(tag)
            self.client.state.stats["sp"] -= 43
            self.client.state.stat_observed_at["action_time"] = self.now + 0.1
            self.client.state.stats["action_time"] = 87 / 8
            self.landing.append(self.now + 1.5)
        self.client.fire = fire

        def land():
            if self.landing and self.now >= self.landing[0]:
                self.landing.pop(0)
                self.dragon["hp"] -= 575
                self.say("You hit red wyrm for 115 (0) with weapon magic.")
                if self.dragon["hp"] <= 0:
                    self.say("You killed red wyrm with magic bullet.")
        return land

    def test_a_swarm_is_one_cast_a_visit_and_lands_without_her(self):
        land, away = self.learn_the_swarm(), []

        def each():
            land()
            away.append((self.at[0], bool(self.landing)))
        self.run_for(120, each)
        self.assertEqual(self.task.result, "killed it")
        self.assertEqual(self.tags, [2, 2])
        self.assertEqual((self.task.tally["bolts"], self.task.tally["visits"],
                          self.task.tally["hurt"]), (2, 2, 2))
        self.assertEqual(self.did("hunt-leave"), ["her swarm is away"] * 2)
        self.assertEqual(self.did("cast-dropped"), [])          # its long timer is its own
        self.assertIn((CAVE, True), away)                       # she did not wait for it
        self.assertEqual(self.did("lone-bolt")[0], "red wyrm at 7, a swarm")

    def test_a_swarm_that_never_lands_is_a_visit_for_nothing(self):
        self.learn_the_swarm()
        self.run_for(200)
        self.assertEqual(self.task.error, "3 visits in a row did not hurt it")
        self.assertEqual(self.task.tally["visits"], 3)

    def test_company_at_the_door_while_the_swarm_flies(self):
        land = self.learn_the_swarm()
        self.dragon["hp"] = 100
        real = self.put

        def put(path, x, y):
            real(path, x, y)
            if path == ISLE and self.tags:
                self.client.state.stats["hp"] = 700
            if path == CAVE and self.tags:
                self.client.state.map.tile(9, 8).objects[5] = MapObject(
                    5, 1, 0, 0, name="red wyrm", target_id=70, quick_pos=SHAPE)
        self.put = put
        self.run_for(60, land)
        self.assertEqual(self.task.status, TaskStatus.FAILED)
        self.assertEqual(self.task.error, "something hostile was at the door")
        self.assertEqual(self.task.tally["visits"], 1)
        # What the visit cost is still told.
        self.assertIn("42 HP lost", self.did("hunt-end")[0])

    def test_a_lost_step_out_is_sent_again_despite_the_long_timer(self):
        land, real, sent = self.learn_the_swarm(), self.client.move, []

        async def move(direction, run=False):
            if self.tags:
                sent.append(self.now)
                if len(sent) == 1:
                    return              # someone stepped into her way
            await real(direction, run)
        self.client.move = move
        self.run_for(20, land)
        self.assertLessEqual(sent[1] - sent[0], 2.0)

    def test_the_door_limit_waits_for_the_swarm(self):
        land = self.learn_the_swarm()
        self.dragon["hp"] = 100

        def each():
            if self.tags and self.at[0] == CAVE:
                self.task._at_door = float("-inf")
                land()
        real = self.client.fire

        async def fire(direction, tag):
            await real(direction, tag)
            self.landing[-1] = self.now + 3
        self.client.fire = fire
        self.run_for(60, each)
        self.assertEqual((self.task.status, self.task.result),
                         (TaskStatus.COMPLETE, "killed it"))

    def test_a_swarm_starts_where_no_rock_is(self):
        # At one real door most bullets would start in the rocks behind her,
        # were it sent towards the target.
        self.learn_the_swarm()
        self.put(ISLE, 5, 10)
        target = self.task._target(self.client, self.task._creatures(self.client))
        toward = self.task.task._attack_direction(8, 8, *target[:2])
        self.task.task.walk_terrain_lent = self.task._lend(self.client)
        self.assertEqual(self.task._swarm_direction(self.client, target, toward), toward)
        node = self.graph.nodes[ISLE]
        dx, dy = c.DIRECTION_DELTAS[toward]
        rocks = {(5 + sx - dx, 10 + sy - dy) for sx, sy in c.DIRECTION_DELTAS.values()
                 if (sx, sy) != (dx, dy)} - {(5, 10)}
        node.blocked = set(node.blocked) | rocks
        self.task._terrain = None
        self.task.task.walk_terrain_lent = self.task._lend(self.client)
        # The starts alone, whatever flies from them.
        with mock.patch.object(type(self.task.task), "bullet_ray_clear", lambda *_, **__: True):
            chosen = self.task._swarm_direction(self.client, target, toward)
        self.assertNotEqual(chosen, toward)

    def test_the_swarm_goes_the_chosen_way(self):
        land, sent = self.learn_the_swarm(), []
        real = self.client.fire

        async def fire(direction, tag):
            sent.append(direction)
            await real(direction, tag)
        self.client.fire = fire
        with mock.patch.object(HuntTask, "_swarm_direction", lambda *_: 7):
            self.run_for(20, land)
        self.assertEqual(sent[0], 7)

    def test_without_the_wizardry_she_stays_with_her_bullet(self):
        self.learn_the_swarm(wizardry=64)
        self.assertEqual(self.task._spell(self.client).name, "magic bullet")

    def test_past_a_sleeping_one_she_goes_on_to_her_square(self):
        # She may land nearer to it than its breath reaches.
        self.task.door = self.door = dataclasses.replace(self.door, square=(6, 13))
        self.dragon["at"] = [9, 9]
        self.dragon["hp"] = 100
        self.run_for(20)
        self.assertIn((ISLE, 6, 13), self.steps)

    def test_it_comes_close_so_she_leaves_waits_and_finishes_it(self):
        def come():
            self.dragon.update(at=[self.at[1] + 4, 10], flags=c.ANIM_MOVING)
        self.after_bolt = come
        inside = []

        def watch():
            if self.at[0] == CAVE and self.dragon["flags"]:
                self.dragon.update(at=[12, 10], flags=0)        # it goes home
            inside.append((self.now, self.at[0] == ISLE))
        self.run_for(300, watch)
        self.assertEqual(self.task.result, "killed it")
        self.assertEqual(self.task.tally["visits"], 6)
        self.assertEqual(self.did("hunt-leave")[0], "it came close")
        # Each time she stood outside for at least twelve seconds.
        out = [now for (now, on), (_, before) in zip(inside[1:], inside) if before and not on]
        back = [now for (now, on), (_, before) in zip(inside[1:], inside) if on and not before]
        self.assertTrue(all(later - first >= 11.5 for first, later in zip(out, back[1:])))
        # And never moved there but to go in again.
        self.assertEqual({step for step in self.steps if step[0] == CAVE}, {(CAVE, 3, 3)})

    def test_another_waking_or_a_wound_sends_her_out(self):
        for change, why in (
                (lambda: self.others.append({"at": [12, 16], "flags": c.ANIM_ATTACKING,
                                             "id": 60, "name": "blue wyrm"}), "blue wyrm woke"),
                (lambda: self.client.state.stats.update(hp=590), "she was hurt")):
            with self.subTest(why):
                self.setUp()
                self.after_bolt = change
                self.run_for(4)
                self.assertEqual(self.did("hunt-leave"), [why])
                self.run_for(3)
                self.assertEqual(self.at[0], CAVE)

    def test_on_the_way_out_nothing_cancels_her_step(self):
        # A heal clears the server's command queue, and her step with it.
        self.after_bolt = lambda: self.client.state.stats.update(hp=590)
        asked, enforce = [], self.task.task.safety.enforce

        async def watched(client, **more):
            asked.append((self.task.leaving, self.at[0]))
            return await enforce(client, **more)
        with mock.patch.object(type(self.task.task.safety), "enforce",
                               lambda policy, client, **more: watched(client, **more)):
            self.run_for(6)
        self.assertEqual(self.did("hunt-leave"), ["she was hurt"])
        self.assertTrue(asked)
        self.assertEqual([one for one in asked if one[0]], [])

    def test_a_blocked_way_out_ends_the_hunt_for_her_walks_to_fight(self):
        def block():
            self.client.state.stats.update(hp=590)
            self.others.append({"at": [4, 10], "flags": 0, "id": 70, "name": "slime"})
        self.after_bolt = block
        with mock.patch.object(type(self.task.task.safety), "enforce",
                               mock.AsyncMock(return_value=True)) as enforce:
            self.run_for(1.5)
            enforce.reset_mock()
            self.run_for(30)
        # With no step to lose she heals.
        self.assertGreater(enforce.await_count, 10)
        self.assertEqual(self.task.status, TaskStatus.FAILED)
        self.assertIn("the way out was blocked (she was hurt)", self.task.error)
        self.assertEqual(self.at[0], ISLE)
        # Six seconds on one square, no more.
        self.assertLess(self.now, 1000 + 12)

    def test_another_of_its_kind_is_never_too_weak_to_mind(self):
        self.graph.named_spawns["/far"] = [dataclasses.replace(
            wyrm(1, 1, name="green wyrm"), map_path="/far")]
        self.arrive()
        self.others.append({"at": [12, 16], "flags": c.ANIM_MOVING, "id": 61,
                            "name": "green wyrm"})
        with mock.patch.object(hunts.NavigateThenTask, "outclassed_in",
                               lambda client, threats, **_: {one[3].target_id for one in threats}):
            self.run_for(5)
        self.assertEqual(self.did("hunt-leave")[0], "green wyrm woke")

    def test_out_of_mana_she_leaves_and_never_swings(self):
        self.client.state.stats["sp"] = 80
        self.run_for(15)
        self.assertEqual(self.did("hunt-leave"), ["out of mana"])
        self.assertEqual(self.at[0], CAVE)
        for call in self.client.set_combat.await_args_list:
            self.assertFalse(call.args[0])

    def test_visits_that_do_nothing_or_cost_too_much_end_it_outside(self):
        async def miss(direction, tag):
            self.dragon.update(at=[self.at[1] + 4, 10], flags=c.ANIM_MOVING)
        self.client.fire = miss
        self.run_for(120, lambda: self.at[0] == CAVE and self.dragon.update(at=[12, 10], flags=0))
        self.assertEqual(self.task.status, TaskStatus.FAILED)
        self.assertIn("3 visits in a row", self.task.error)
        self.assertEqual(self.at[0], CAVE)

        self.setUp()
        self.after_bolt = lambda: self.client.state.stats.update(hp=742 - 300)
        self.run_for(30)
        self.assertIn("one visit cost her 300 HP", self.task.error)
        self.assertEqual(self.at[0], CAVE)

    def test_a_bolt_that_kills_it_as_she_leaves_counts(self):
        self.after_bolt = lambda: self.dragon.update(at=[self.at[1] + 4, 10],
                                                     flags=c.ANIM_MOVING)

        def last_hit():
            if self.task.leaving and self.dragon["hp"] > 0:
                self.dragon["hp"] = 0
                self.say("You killed red wyrm with magic bullet.")
        self.run_for(20, last_hit)
        self.assertEqual((self.task.result, self.task.tally["visits"]), ("killed it", 1))

    def test_a_minute_without_a_clear_shot_ends_it_outside(self):
        with mock.patch.object(type(self.task.task), "bullet_ray_clear",
                               lambda *_: False):
            self.run_for(59)
            self.assertEqual(self.did("hunt-leave"), [])
            self.run_for(10)
        self.assertEqual((self.task.status, self.task.error),
                         (TaskStatus.FAILED, "no clear shot for a minute"))
        self.assertEqual(self.at[0], CAVE)

    def test_a_kill_counts_with_the_way_out_blocked(self):
        self.dragon["hp"] = 100
        self.after_bolt = lambda: self.others.append(
            {"at": [4, 10], "flags": 0, "id": 70, "name": "slime"})
        self.run_for(30)
        self.assertEqual((self.task.status, self.task.result), (TaskStatus.COMPLETE, "killed it"))

    def test_nobody_there_is_no_failure(self):
        self.dragon["hp"] = 0
        self.run_for(30)
        self.assertEqual((self.task.status, self.task.result),
                         (TaskStatus.COMPLETE, "it was not there"))

    def test_outside_she_waits_to_be_well_and_a_stranger_ends_it(self):
        self.client.state.stats.update(hp=742, sp=40)
        self.run_for(20)
        self.assertEqual((self.at[0], self.steps, self.task.resting), (CAVE, [], True))
        self.client.state.map.tile(9, 8).objects[5] = MapObject(5, 1, 0, 0, name="ogre",
                                                                target_id=9)
        with mock.patch.object(self, "put", lambda *at: None):
            self.run_for(1)
        self.assertEqual(self.task.error, "something hostile was at the door")

    def test_melee_stays_off_for_the_whole_hunt(self):
        with mock.patch.object(type(self.task.task), "hold_caster_combat_off",
                               mock.AsyncMock()) as hold:
            self.run_for(5)
        self.assertGreaterEqual(hold.await_count, 15)

    def test_her_recall_shares_the_fighters_books(self):
        from .tasks import FarmTask
        self.assertIsInstance(self.task.task, FarmTask)
        self.assertEqual((self.task.task.safety.flee_below, self.task.task.safety.heal_below),
                         (0.80, 0.86))


if __name__ == "__main__":
    unittest.main()
