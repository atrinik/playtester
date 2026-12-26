"""Gates a switch elsewhere opens for a while (gate_passages.py), and the
peaceful key carriers the owner named (docs/ROUTING.md 1.8, 4.12)."""
import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from . import gate_passages, navigation, tasks
from .client import AtrinikClient, ClientConfig, MapObject
from .navigation import MapEdge, MapNode, NavigateTask, WorldGraph
from .tasks import FarmTask, TaskStatus
from .test_crossings import _authored

HALL = "/fen/hall"


def built_graph():
    from .test_bot import built_graph
    return built_graph()


# The switch, the square before the gate at (2, 0) and the one behind it.
WAY = ((0, 4), (1, 0), (3, 0))


def _object(arch, x, y, **attrs):
    return "".join([f"arch {arch}\nx {x}\ny {y}\n",
                    *(f"{key} {value}\n" for key, value in attrs.items()), "end\n"])


def _built(*objects, passages=(WAY,), closed=()):
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        _authored(root, HALL, *(_object("wall_dungeon_3", 2, y, no_pass=1)
                                for y in range(1, 5)), *objects)
        content = sys.modules[navigation.parse_blocks.__module__]

        def parse(paths):
            with patch.object(content, "ROOT", root):
                return [navigation.parse_blocks(path) for path in paths]

        with patch.object(navigation, "map_files", return_value=[root / HALL[1:]]), \
                patch.object(navigation, "_parse_map_files", parse), \
                patch.object(gate_passages, "PASSAGES", {HALL: tuple(passages)}), \
                patch.object(gate_passages, "CLOSED_COLUMNS", dict(closed)):
            return WorldGraph(root).build()


SWITCH = _object("switch_wall", 0, 4, connected=7, exp=80)
GATE = _object("celestial_grate_closed", 2, 0, connected=7)


class GateGraphTests(unittest.TestCase):
    def gates(self, *objects, **kwargs):
        graph = _built(*objects, **kwargs)
        return [edge for edge in graph.nodes[HALL].edges if edge.gate]

    def test_a_named_passage_leads_from_its_switch_to_behind_the_gate(self):
        graph = _built(SWITCH, GATE)
        route = graph.route_points(HALL, (0, 0), HALL, [(4, 4)])
        self.assertEqual([(edge.x, edge.y, edge.destination_x, edge.destination_y,
                           edge.gate) for edge in route],
                         [(0, 4, 3, 0, gate_passages.GateSwitch("switch", (1, 0), 10.0))])

    def test_only_named_passages_the_content_bears_out(self):
        self.assertEqual(len(self.gates(SWITCH, GATE)), 1)
        self.assertEqual(self.gates(SWITCH, GATE, passages=()), [])
        self.assertEqual(self.gates(GATE), [])
        for switch in (_object("switch_wall", 0, 4, connected=8, exp=80),
                       _object("switch_wall", 0, 4, connected=7),
                       _object("switch_wall", 0, 4, exp=80)):
            self.assertEqual(self.gates(switch, GATE), [], switch)

    def test_closed_columns_part_a_map_in_two(self):
        across = (HALL, (0, 0), HALL, [(4, 0)])
        self.assertIsNotNone(_built().route_points(*across))
        graph = _built(closed={HALL: range(2, 4)})
        self.assertFalse(any(graph.nodes[HALL].walkable(x, y)
                             for x in (2, 3) for y in range(5)))
        with self.assertRaises(ValueError):
            graph.route_points(*across)

    def test_the_real_way_down_stays_off_the_trap(self):
        """The first map past the stairs is reached; the far bank is not."""
        graph = built_graph()
        (path, columns), = gate_passages.CLOSED_COLUMNS.items()
        stairs, beyond = (17, 3), path.replace("2_3_-2", "3_3_-2")
        self.assertTrue(graph.route_points(path, stairs, beyond, [(8, 12)]))
        with self.assertRaises(ValueError):
            graph.route_points(path, stairs, path, [(columns[0] - 3, 12)])

    def test_the_real_gate_needs_its_key_and_leads_both_ways(self):
        graph = built_graph()
        (path, passages), = gate_passages.PASSAGES.items()
        (switch, near, far), (back, _, _) = passages
        edges = {(edge.x, edge.y) for edge in graph.nodes[path].edges if edge.gate}
        self.assertEqual(edges, {switch, back})
        start = path.replace("2_3_-1", "3_3_-1"), (12, 11)
        with self.assertRaises(ValueError):
            graph.route_points(*start, path, [far])
        key = frozenset({"underground_city_key2"})
        self.assertTrue(graph.route_points(*start, path, [far], allow_locked=key)[-1].gate)
        self.assertTrue(graph.route_points(path, far, *start[:1], [start[1]],
                                           allow_locked=key)[0].gate)


class GateWalkTests(unittest.TestCase):
    """The switch at (0, 0) of /hall, in a room of its own; the walk to the
    gate at (7, 0) leads through /annex; the goal is behind it, at (10, 0)."""

    DOORS = {("/hall", 2): ("/annex", 1), ("/annex", 0): ("/hall", 1),
             ("/annex", 4): ("/hall", 5), ("/hall", 4): ("/annex", 3)}

    def walk(self, *, step_seconds=0.4, open_seconds=8.0, hp=100, held=0.0, works=True,
             healed_at=None, start=1, beside=False, taken_away=False, essential="",
             crossing_held=False, sp=100, rested_at=None, follower=None):
        graph = WorldGraph()
        for path, width in (("/hall", 11), ("/annex", 5)):
            node = graph.nodes[path] = MapNode(path, width=width, height=1)
            node.terrain = {(x, 0): 1 for x in range(width)}
        hall = graph.nodes["/hall"]
        hall.blocked.update({(3, 0), (7, 0)})
        hall.gates.add((7, 0))
        for (path, x), (there, tx) in self.DOORS.items():
            graph.nodes[path].edges.append(
                MapEdge(path, there, x, 0, tx, 0, "exit", "door", True))
        lever, near, far, goal = (8, 8, 6, 5) if beside else (0, 6, 8, 10)
        hall.edges.append(MapEdge(
            "/hall", "/hall", lever, 0, far, 0, "exit", "switch",
            gate=gate_passages.GateSwitch("switch", (near, 0), open_seconds)))
        client = AtrinikClient(ClientConfig())
        client.state.phase = "playing"
        client.state.stats.update({"level": 60, "hp": hp, "maxhp": 100, "sp": sp,
                                   "maxsp": 100, "speed": 10})
        m = client.state.map
        m.path, m.world_x, m.world_y = "/hall", start, 0
        self.now, self.pulls, self.stepped, self.offers = 1000.0, [], 0.0, []
        gate, arriving = {"until": float("-inf")}, []
        task = NavigateTask(graph, "/hall", (goal, 0))
        task.essential = essential

        async def nothing(*args, **kwargs):
            return None

        async def apply(tag):
            self.assertEqual((tag, m.path, m.world_x), (5, "/hall", lever))
            # A switch that has not reset itself will not move.
            self.assertGreaterEqual(self.now, gate["until"])
            self.pulls.append(self.now)
            if works:
                gate["until"] = self.now + open_seconds

        async def move_to_view(x, y):
            goal_x = m.world_x + x - m.width // 2
            if self.now < gate["until"] and m.world_x in (near, 7):
                m.world_x = goal_x

        async def click(walker, task_client, x, y):
            # Every step is the trip's own, so its avoidance applies.
            self.assertIs(walker, task)
            ahead = m.world_x + (x > m.world_x) - (x < m.world_x)
            if (ahead, 0) in graph.nodes[m.path].blocked:
                return False
            if self.now - self.stepped >= step_seconds and x != m.world_x:
                self.stepped = self.now
                m.world_x = ahead
                door = self.DOORS.get((m.path, m.world_x))
                if door is not None and (x, m.path) == (m.world_x, task.route[0].source):
                    # The new map comes with the next update, not in the tick.
                    arriving.append(door)
            return True

        def offer(task_client, kind):
            passage = task._gate_passage
            self.offers.append(passage is not None and passage.running)

        client.clear_actions = client.set_combat = client.clear_target = nothing
        client.apply, client.move_to_view = apply, move_to_view
        switch = SimpleNamespace(tag=5, name="switch", item_type=0)
        with patch.object(type(client.state), "ground", [switch]), \
                patch.object(NavigateTask, "_click_path", click), \
                patch.object(navigation.time, "monotonic", lambda: self.now), \
                patch.object(navigation.lock_trials, "offer", offer), \
                patch.object(NavigateTask, "_plan_off_loop",
                             lambda walk, c, *, live=False, vary=False:
                             walk._plan_here(c, live=live)):
            for tick in range(4000):
                self.now += 0.1
                if arriving:
                    m.path, m.world_x = arriving.pop()
                if tick == healed_at:
                    client.state.stats["hp"] = 100
                if tick == rested_at:
                    client.state.stats["sp"] = 100
                m.tiles.clear()
                if (follower and self.now < 1000.0 + follower and
                        (m.path, m.world_x) == ("/hall", 0)):
                    # One that followed her stands beside the switch.
                    m.tile(m.width // 2 + 1, m.height // 2).objects[3] = MapObject(
                        3, 1, 0, 0, name="ghoul", target_id=77, target_hp=100)
                # A fight has the trip: the walk is not ticked.
                if len(self.pulls) == 1 and 1 < self.now - self.pulls[0] < 1 + held:
                    continue
                if (taken_away and len(self.pulls) == 1 and
                        (m.path, m.world_x) == ("/annex", 3)):
                    # A recall, or a death: back in the switch's room.
                    m.path, m.world_x, taken_away = "/hall", 1, False
                if crossing_held and self.pulls:
                    # A creature stands in the only crossing on the way.
                    crossing_held = False
                    task._exclude_edge(hall.edges[0])
                    task._replan(client)
                asyncio.run(task.tick(client))
                if task.status in (TaskStatus.COMPLETE, TaskStatus.FAILED):
                    break
        self.assertNotIn(True, self.offers)
        return client, task

    @staticmethod
    def actions(client):
        return [record["action"] for record in client.decision_history
                if record["action"].startswith(("navigation-gate", "navigation-exit"))]

    THROUGH = ["navigation-gate-switch", "navigation-gate-passed"]
    MISSED = ["navigation-gate-switch", "navigation-gate-missed"]

    def test_she_pulls_the_switch_and_walks_through_in_time(self):
        client, task = self.walk()
        self.assertEqual(task.status, TaskStatus.COMPLETE, task.error)
        self.assertEqual(client.state.map.world_x, 10)
        self.assertEqual(self.actions(client), self.THROUGH)

    def test_a_fight_or_a_recall_on_the_way_costs_a_try(self):
        for kwargs in ({"held": 9.0}, {"taken_away": True}):
            client, task = self.walk(**kwargs)
            self.assertEqual(task.status, TaskStatus.COMPLETE, (kwargs, task.error))
            self.assertEqual(self.actions(client), self.MISSED + self.THROUGH, kwargs)

    def test_a_crossing_held_for_a_while_is_waited_for(self):
        client, task = self.walk(crossing_held=True)
        self.assertEqual(task.status, TaskStatus.COMPLETE, task.error)
        self.assertEqual(self.actions(client), self.MISSED + self.THROUGH)
        self.assertGreaterEqual(self.pulls[1] - self.pulls[0],
                                NavigateTask.EDGE_EXCLUSION_SECONDS)

    def test_a_gate_she_cannot_reach_in_time_is_given_up(self):
        for kwargs in ({"step_seconds": 2.0}, {"works": False}):
            client, task = self.walk(**kwargs)
            self.assertEqual(task.status, TaskStatus.FAILED, kwargs)
            self.assertEqual(len(self.pulls), gate_passages.GatePassage.TRIES)
            self.assertEqual(self.actions(client)[-1], "navigation-exit-dead")

    def test_she_waits_at_the_switch_for_her_health(self):
        client, task = self.walk(hp=50, healed_at=200)
        self.assertEqual(task.status, TaskStatus.COMPLETE, task.error)
        self.assertGreaterEqual(self.pulls[0], 1020.0)
        client, task = self.walk(hp=50)
        self.assertEqual((task.status, self.pulls), (TaskStatus.FAILED, []))
        # Not on an urgent trip, nor for a gate beside its switch: that is
        # her way out.
        client, task = self.walk(hp=50, essential="food")
        self.assertEqual(self.actions(client), self.THROUGH)
        client, task = self.walk(hp=50, beside=True, start=9, open_seconds=5.0)
        self.assertEqual(task.status, TaskStatus.COMPLETE, task.error)
        self.assertEqual(self.actions(client), self.THROUGH)

    def test_she_waits_at_the_switch_for_her_sp(self):
        client, task = self.walk(sp=50, rested_at=200)
        self.assertEqual(task.status, TaskStatus.COMPLETE, task.error)
        self.assertGreaterEqual(self.pulls[0], 1020.0)

    def test_she_pulls_only_with_the_way_off_the_switch_free(self):
        client, task = self.walk(follower=30.0)
        self.assertEqual(task.status, TaskStatus.COMPLETE, task.error)
        self.assertEqual(self.actions(client), self.THROUGH)
        self.assertGreaterEqual(self.pulls[0], 1030.0)

    def test_a_creature_on_the_gate_square_beside_the_switch_is_seen(self):
        graph = WorldGraph()
        node = graph.nodes["/hall"] = MapNode("/hall", width=5, height=1)
        node.terrain = {(x, 0): 1 for x in range(5)}
        client = AtrinikClient(ClientConfig())
        m = client.state.map
        m.path, m.world_x, m.world_y = "/hall", 1, 0
        m.tile(m.width // 2 + 1, m.height // 2).objects[3] = MapObject(
            3, 1, 0, 0, name="ghoul", target_id=77, target_hp=100)
        task = NavigateTask(graph, "/hall", (4, 0))
        passage = task._gate_passage = gate_passages.GatePassage(MapEdge(
            "/hall", "/hall", 1, 0, 4, 0, "exit", "switch",
            gate=gate_passages.GateSwitch("switch", (2, 0), 5.0)))
        self.assertEqual(task.gate_held_by(client), 0)  # not planned yet
        passage.walk = []
        self.assertEqual(task.gate_held_by(client), 77)

    def test_a_wait_starts_afresh_after_a_fight(self):
        passage = gate_passages.GatePassage(MapEdge(
            "/hall", "/hall", 0, 0, 8, 0, "exit", "switch",
            gate=gate_passages.GateSwitch("switch", (6, 0), 8.0)))
        clock = [1000.0]
        with patch.object(gate_passages.time, "monotonic", lambda: clock[0]):
            self.assertFalse(passage.waited_out())
            clock[0] += 300
            self.assertFalse(passage.waited_out())
            for _ in range(int(passage.WAIT_SECONDS)):
                clock[0] += 1
                self.assertFalse(passage.waited_out())
            clock[0] += 1
            self.assertTrue(passage.waited_out())

    def test_another_trip_waits_until_the_gate_has_shut(self):
        """A pull on either side while it is open shuts it."""
        client = SimpleNamespace()
        way = lambda x, near: gate_passages.GatePassage(MapEdge(
            "/hall", "/hall", x, 0, 0, 0, "exit", "switch",
            gate=gate_passages.GateSwitch("switch", (near, 0), 8.0)))
        clock = [1000.0]
        with patch.object(gate_passages.time, "monotonic", lambda: clock[0]):
            way(0, 6).note_pull(client)
            back = way(8, 8)
            self.assertTrue(back.resetting(client))
            clock[0] += 11.5
            self.assertFalse(back.resetting(client))

    def test_nobody_loots_while_the_gate_is_open(self):
        client = AtrinikClient(ClientConfig())
        trip = navigation.NavigateThenTask(WorldGraph(), "/hall", FarmTask(zone="/hall"))
        with patch.object(FarmTask, "_bind_looter"):
            self.assertIs(trip._transit_loot_host(client), trip.task)
            trip.navigation._gate_passage = SimpleNamespace(running=True)
            self.assertIsNone(trip._transit_loot_host(client))


class PeacefulKeyCarrierTests(unittest.TestCase):
    """Owner decision, 2026-12-26: one peaceful creature by name."""

    def test_only_the_named_one_is_a_carrier(self):
        from .navigation import _monster_key_carriers, load_archetypes

        def monster(name):
            text = "\n".join(["arch map", "width 6", "height 6", "end",
                              "arch spawn_point", "x 2", "y 3",
                              "arch lost_soul", f"name {name}", "level 40", "unaggressive 1",
                              "arch quest_container", "sub_type 3",
                              "arch key2", "name Vault Key", "slaying vault_key", "end",
                              "end", "end", "end", ""])
            audit = sys.modules[navigation.parse_blocks.__module__]
            with tempfile.TemporaryDirectory() as root, \
                    patch.object(audit, "ROOT", Path(root)):
                path = Path(root) / "den"
                path.write_text(text, encoding="utf-8")
                return navigation.parse_blocks(path)["objects"]

        archetypes = load_archetypes()
        with patch.object(navigation, "PEACEFUL_KEY_CARRIERS", {("/den", "Keeper")}):
            for source, name, found in (("/den", "Keeper", 1), ("/den", "Other", 0),
                                        ("/hut", "Keeper", 0)):
                self.assertEqual(len(_monster_key_carriers(
                    source, monster(name), archetypes)), found, (source, name))

    def test_the_owner_named_one(self):
        self.assertEqual(len(navigation.PEACEFUL_KEY_CARRIERS), 1)
        graph = built_graph()
        (path, name), = navigation.PEACEFUL_KEY_CARRIERS
        peaceful = [carrier for carriers in graph.key_carriers.values()
                    for carrier in carriers
                    if any(spawn.peaceful and spawn.named == carrier.monster_name
                           for spawn in graph.named_spawns.get(carrier.map_path, ()))]
        self.assertEqual({(carrier.map_path, carrier.monster_name)
                          for carrier in peaceful}, {(path, name)})

    def test_her_hunt_attacks_it_and_no_other_peaceful_creature(self):
        client = AtrinikClient(ClientConfig())
        node = MapNode("/den", width=9, height=9)
        node.peaceful_identities = {"keeper", "barmaid", "lost soul"}
        hunt = FarmTask(zone="/den", target="Keeper")
        hunt.map_node = node
        creature = lambda name: SimpleNamespace(
            name=name, target_id=7, animation=0, face=0, level=40, player=False)
        with patch(tasks.__name__ + ".other_player", return_value=False), \
                patch(tasks.__name__ + ".map_object_semantic",
                      side_effect=lambda c, obj: obj.name), \
                patch(tasks.__name__ + ".map_object_visual_name",
                      side_effect=lambda c, obj: ""):
            self.assertFalse(hunt.ignore_unrequested_peaceful(client, creature("Keeper")))
            self.assertTrue(hunt.ignore_unrequested_peaceful(client, creature("Barmaid")))
            farm = FarmTask(zone="/den", target="rat")
            farm.map_node = node
            self.assertTrue(farm.ignore_unrequested_peaceful(client, creature("Keeper")))

    def test_her_hunt_walks_up_to_it(self):
        """It pulls nobody, so the plan has no pull square for it: without
        one the walk ended at the map's edge, 47 squares away."""
        graph = built_graph()
        (path, name), = navigation.PEACEFUL_KEY_CARRIERS
        carrier = next(carrier for carriers in graph.key_carriers.values()
                       for carrier in carriers if carrier.peaceful)
        circuit = navigation.FarmCircuitTask(graph, [(path, name)])
        hunt = circuit._farm_trip(path, name, hunt=(carrier, "vault_key"))
        x, y = hunt.navigation.destination_xy
        self.assertLessEqual(max(abs(x - carrier.x), abs(y - carrier.y)), 2)
        self.assertTrue(graph.nodes[path].walkable(x, y))
