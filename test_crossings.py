"""Crossings that lead somewhere else than the map border says, and the
guard against walking the same ones for ever (docs/ROUTING.md 1.6, 1.8)."""
import asyncio
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from . import constants as c
from . import internals, navigation
from .client import AtrinikClient, ClientConfig
from .navigation import MapEdge, MapNode, NavigateTask, WorldGraph
from .tasks import TaskStatus

CAVE, HALL = "/fen/den_0_0_-1", "/fen/den_1_0_-1"
MOOR, HILL = "/fen/den_0_0", "/fen/den_1_0"


def _floor(size):
    return "".join(f"arch floor_sblack1\nx {x}\ny {y}\nend\n"
                   for x in range(size) for y in range(size))


def _authored(root: Path, path: str, *objects: str, size=5) -> None:
    file = root / path.lstrip("/")
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(f"arch map\nname Fen\nwidth {size}\nheight {size}\nend\n" +
                    _floor(size) + "".join(objects))


def _stair(arch, x, y, direction):
    return f"arch {arch}\ndirection {direction}\nx {x}\ny {y}\nend\n"


class CrossingGraphTests(unittest.TestCase):
    """A cave whose stairs stand on both sides of a map border: stepping
    across it beside them leads up, not into the next cave map."""

    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            _authored(root, CAVE, _stair("stairs_stone_up", 4, 2, 7))
            _authored(root, HALL, _stair("stairs_stone_up2", 0, 2, 7))
            _authored(root, MOOR, _stair("stairs_down", 4, 2, 7),
                      _stair("stairs_stone_down", 1, 1, 3))
            _authored(root, HILL, _stair("stairs_stone_down", 0, 2, 7))
            # Its stair faces off the moor's north edge, where no map is.
            _authored(root, "/fen/loft_0_0", _stair("stairs_stone_down", 2, 0, 1))
            _authored(root, "/fen/loft_0_0_-1")
            files = sorted(path for path in root.rglob("*") if path.is_file())
            content = sys.modules[navigation.parse_blocks.__module__]

            def parse(paths):
                # The content reader names files relative to its own root.
                with patch.object(content, "ROOT", root):
                    return [navigation.parse_blocks(path) for path in paths]

            with patch.object(navigation, "map_files", return_value=files), \
                    patch.object(navigation, "_parse_map_files", parse):
                cls.graph = WorldGraph(root).build()

    def exits(self, path):
        return {(edge.x, edge.y): (edge.destination, edge.destination_x,
                                  edge.destination_y)
                for edge in self.graph.nodes[path].edges if edge.kind == "exit"}

    def test_stairs_lead_one_square_the_way_they_face(self):
        # exit.c insert_map_func(): down with the direction, up against it,
        # across the border when that is off the map; stairs without xrays
        # lead straight up or down.
        self.assertEqual(self.exits(CAVE), {(4, 2): (HILL, 0, 2)})
        self.assertEqual(self.exits(HILL), {(0, 2): (CAVE, 4, 2)})
        self.assertEqual(self.exits(MOOR), {(4, 2): (CAVE, 4, 2),
                                            (1, 1): (CAVE, 2, 1)})
        self.assertEqual(self.exits(HALL), {(0, 2): (HILL, 0, 2)})

    def test_a_stair_off_the_world_leads_to_the_maps_entry(self):
        self.assertEqual(self.exits("/fen/loft_0_0"),
                         {(2, 0): ("/fen/loft_0_0_-1", -1, -1)})

    def test_a_seam_is_not_crossed_onto_a_walk_on_exit(self):
        # From beside the walk-on stairs the nearest crossing is onto them.
        route = self.graph.route_points(CAVE, (4, 2), HALL, [(3, 3)])
        self.assertEqual([edge.kind for edge in route], ["tile"])
        self.assertEqual(route[0].x, 5)
        self.assertNotEqual(route[0].y, 2)

    def test_a_seam_only_onto_walk_on_exits_is_no_way_in(self):
        graph = WorldGraph()
        for path in ("/a", "/b"):
            graph.nodes[path] = MapNode(path, width=3, height=1)
            graph.nodes[path].terrain = {(x, 0): 1 for x in range(3)}
        graph.nodes["/a"].edges = [MapEdge("/a", "/b", 3, 0, kind="tile")]
        self.assertTrue(graph.route_points("/a", (0, 0), "/b", []))
        graph._component_cache.clear()
        graph.nodes["/b"].automatic_exits = {(0, 0)}
        with self.assertRaises(ValueError):
            graph.route_points("/a", (0, 0), "/b", [])


class CrossingLoopTests(unittest.TestCase):
    """The map graph is wrong about a crossing: the server takes her from it
    to a side map whose stairs lead back beside it."""

    def world(self, *, rows=5, odd_rows=(2,)):
        """/yard and /barn meet along a border. Crossing it on ``odd_rows``
        really lands her on /attic, whose only stairs, for the graph a way
        into /barn, lead back to /yard."""
        graph = WorldGraph()
        for path, height in (("/yard", rows), ("/barn", 5), ("/attic", 1)):
            graph.nodes[path] = MapNode(path, width=3, height=height)
            graph.nodes[path].terrain = {
                (x, y): 1 for x in range(3) for y in range(height)}
        if rows == 5 and len(odd_rows) == 1:
            for y in range(5):
                if y not in (2, 4):
                    del graph.nodes["/yard"].terrain[(2, y)]
        graph.nodes["/yard"].edges = [
            MapEdge("/yard", "/barn", 3, rows // 2, kind="tile")]
        graph.nodes["/attic"].edges = [
            MapEdge("/attic", "/barn", 1, 0, 0, 2, "exit", "stairs")]
        client = AtrinikClient(ClientConfig())
        client.state.phase = "playing"
        client.state.stats.update({"level": 60, "hp": 100, "maxhp": 100, "speed": 10})
        self.place(client, "/yard", 2, odd_rows[0])

        async def nothing(*args, **kwargs):
            return None

        client.clear_actions = client.set_combat = client.clear_target = nothing
        task = NavigateTask(graph, "/barn", (2, 2))
        self.laps = 0

        async def step(task_client, x, y):
            """The server: to (x, y) at once, across a border or not."""
            edge = task.route[0] if task.route else None
            if task_client.state.map.path == "/yard" and x == 3:
                self.laps += y in odd_rows
                self.place(client, *(("/attic", 0, 0) if y in odd_rows
                                     else ("/barn", 0, y)))
            elif edge is not None and edge.source == "/attic":
                self.place(client, "/yard", 2, odd_rows[0])
            else:
                self.place(client, task_client.state.map.path, x, y)
            return True

        task._click_path = step
        return client, task

    @staticmethod
    def place(client, path, x, y):
        client.state.map.path = path
        client.state.map.world_x, client.state.map.world_y = x, y

    @staticmethod
    def run_trip(client, task, ticks=200):
        for _ in range(ticks):
            asyncio.run(task.tick(client))
            if task.status in (TaskStatus.COMPLETE, TaskStatus.FAILED):
                break

    def loops(self, client):
        return [record["detail"] for record in client.decision_history
                if record["action"] == "navigation-loop"]

    def test_a_looping_crossing_is_closed_and_the_trip_goes_round(self):
        client, task = self.world()
        self.run_trip(client, task)
        self.assertEqual(task.status, TaskStatus.COMPLETE, task.error)
        self.assertEqual(self.laps, NavigateTask.LOOP_CROSSINGS)
        self.assertEqual(len(self.loops(client)), 1)
        # Only that square of the border is closed.
        self.assertEqual(task._looped_edges, {("/yard", "/barn", 3, 2)})

    def test_with_no_other_way_the_trip_fails_at_once(self):
        client, task = self.world(rows=1, odd_rows=(0,))
        self.run_trip(client, task)
        self.assertEqual(task.status, TaskStatus.FAILED)
        self.assertEqual(self.laps, NavigateTask.LOOP_CROSSINGS, task.error)
        # No wait for an expiry: the crossing does not mend.
        self.assertFalse(task._exclusion_waited)

    def test_a_border_that_loops_twice_is_closed_whole(self):
        client, task = self.world()
        stairs = task.graph.nodes["/attic"].edges[0]
        for row, closed in ((2, ("/yard", "/barn", 3, 2)), (4, ("/yard", "/barn"))):
            seam = MapEdge("/yard", "/barn", 3, row, kind="tile")
            for lap in range(NavigateTask.LOOP_CROSSINGS):
                self.assertNotIn(closed, task._excluded_edges)
                self.crossed(task, client, seam, "/attic", 0, 0)
                if lap < NavigateTask.LOOP_CROSSINGS - 1:
                    self.crossed(task, client, stairs, "/yard", 2, 2)
            self.assertIn(closed, task._excluded_edges)

    def crossed(self, task, client, edge, path, x, y):
        """She takes ``edge`` and is on ``path`` next."""
        self.place(client, edge.source, min(edge.x, 2), edge.y)
        task._record_progress(client)
        task.route = [edge]
        self.place(client, path, x, y)
        task._record_progress(client)

    def test_being_driven_back_over_a_border_is_no_loop(self):
        client, task = self.world()
        seam = MapEdge("/yard", "/barn", 3, 2, kind="tile")
        for _ in range(6):
            self.crossed(task, client, seam, "/barn", 0, 0)
            # A retreat takes her back; her route led on from /barn.
            task.route = [MapEdge("/barn", "/loft", 2, 4, 0, 0)]
            self.place(client, "/yard", 2, 2)
            task._record_progress(client)
        self.assertEqual(task._looped_edges, set())

    def test_a_recall_beside_a_crossing_is_no_loop(self):
        client, task = self.world()
        nodes = task.graph.nodes
        for path in ("/town", "/lane"):
            nodes[path] = MapNode(path, width=3, height=3)
        road = MapEdge("/town", "/lane", 3, 1, kind="tile")
        gate = MapEdge("/lane", "/yard", 1, 1, 2, 2, "exit", "gate")
        nodes["/town"].edges, nodes["/lane"].edges = [road], [gate]
        seam = MapEdge("/yard", "/barn", 3, 2, kind="tile")
        for _ in range(6):
            # Recalled beside the border, she walks back by her own route.
            self.crossed(task, client, seam, "/town", 1, 1)
            self.crossed(task, client, road, "/lane", 0, 1)
            self.crossed(task, client, gate, "/yard", 2, 2)
        self.assertEqual(task._looped_edges, set())

    def test_a_recall_to_a_bed_next_to_the_crossing_is_no_loop(self):
        # /attic is next to /barn: only her savebed there tells a recall.
        client, task = self.world()
        client.state.savebed_map = "/attic"
        seam = MapEdge("/yard", "/barn", 3, 2, kind="tile")
        stairs = MapEdge("/attic", "/yard", 1, 0, 2, 2, "exit", "stairs")
        for _ in range(6):
            self.crossed(task, client, seam, "/attic", 0, 0)
            self.crossed(task, client, stairs, "/yard", 2, 2)
        self.assertEqual(task._looped_edges, set())

    def test_the_dashboard_shows_a_looped_crossing(self):
        client, task = self.world()
        task._looped_edges = {("/yard", "/barn", 3, 2)}
        shown = internals._navigation(
            task, client, time.time())["excluded_edges"]
        self.assertEqual(shown, [{"edge": "/yard > /barn at 3,2",
                                  "remaining_seconds": None}])

    def test_an_unknown_way_back_every_time_is_a_loop_in_the_end(self):
        client, task = self.world()
        seam = MapEdge("/yard", "/barn", 3, 2, kind="tile")
        for lap in range(NavigateTask.LOOP_DRIVEN_CROSSINGS):
            self.assertEqual(task._looped_edges, set(), lap)
            self.crossed(task, client, seam, "/barn", 0, 0)
            # Thrown back by something the graph does not know.
            task.route = [MapEdge("/barn", "/loft", 2, 4, 0, 0)]
            self.place(client, "/yard", 2, 2)
            task._record_progress(client)
        self.assertEqual(task._looped_edges, {("/yard", "/barn", 3, 2)})

    def test_slow_laps_no_fight_explains_are_a_loop_too(self):
        for hit in (False, True):
            client, task = self.world()
            seam = MapEdge("/yard", "/barn", 3, 2, kind="tile")
            for lap in range(NavigateTask.LOOP_DRIVEN_CROSSINGS):
                self.assertEqual(task._looped_edges, set(), lap)
                # A minute a lap.
                task._crossings = [(goal, key, when - 60.0)
                                   for goal, key, when in task._crossings]
                self.crossed(task, client, seam, "/barn", 0, 0)
                if hit:
                    client.state.add_message(
                        c.CHAT_TYPE_GAME, "ffffff",
                        "giant rat hit you for 5 (-1) impact damage.")
                task.route = [MapEdge("/barn", "/loft", 2, 4, 0, 0)]
                self.place(client, "/yard", 2, 2)
                task._record_progress(client)
            self.assertEqual(
                task._looped_edges,
                set() if hit else {("/yard", "/barn", 3, 2)})

    def test_a_voyage_in_the_lap_does_not_hide_the_loop(self):
        client, task = self.world()
        seam = MapEdge("/yard", "/barn", 3, 2, kind="tile")
        boat = MapEdge("/attic", "/yard", 1, 0, 2, 2, "dialogue", "boat")
        for _ in range(NavigateTask.LOOP_CROSSINGS):
            self.crossed(task, client, seam, "/attic", 0, 0)
            self.crossed(task, client, boat, "/yard", 2, 2)
        self.assertIn(("/yard", "/barn", 3, 2), task._looped_edges)

    def test_a_step_beside_an_occupied_square_avoids_walk_on_exits(self):
        # The planned square (2,1) is held; beside it the border leads onto
        # a walk-on exit, or over a crossing that looped.
        def alternate(client, task):
            moves = []

            async def move(direction, *args, **kwargs):
                moves.append(direction)

            client.move = move
            asyncio.run(task._step_to_open_boundary(client, 3, 1, 0.0, {(2, 1)}))
            return moves

        client, task = self.world(odd_rows=(2, 1, 0, 3, 4))
        self.assertEqual(alternate(client, task), [3])
        task.graph.nodes["/barn"].automatic_exits = {(0, 2)}
        self.assertNotIn(alternate(client, task), ([], [3]))
        task.graph.nodes["/barn"].automatic_exits = set()
        task._looped_edges = {("/yard", "/barn", 3, 2)}
        self.assertNotIn(alternate(client, task), ([], [3]))
        task.graph.nodes["/barn"].automatic_exits = {(0, y) for y in range(5)}
        self.assertEqual(alternate(client, task), [])

    def test_a_new_trip_or_another_goal_counts_anew(self):
        client, task = self.world()
        seam = MapEdge("/yard", "/barn", 3, 2, kind="tile")
        stairs = task.graph.nodes["/attic"].edges[0]
        for lap in range(6):
            task.destination_xy = (2, lap % 3)
            self.crossed(task, client, seam, "/attic", 0, 0)
            self.crossed(task, client, stairs, "/yard", 2, 2)
        self.assertEqual(task._looped_edges, set())
        task.destination_xy = (2, 2)
        for _ in range(3):
            self.crossed(task, client, seam, "/attic", 0, 0)
            self.crossed(task, client, stairs, "/yard", 2, 2)
        self.assertTrue(task._looped_edges)
        asyncio.run(task.start(client))
        self.assertEqual(task._looped_edges, set())
        self.assertFalse(task._loop_replan)

    def test_crossings_long_ago_do_not_count(self):
        client, task = self.world()
        seam = MapEdge("/yard", "/barn", 3, 2, kind="tile")
        for _ in range(5):
            task._note_crossing(client, seam)
            task._crossings = [
                (goal, key, when - NavigateTask.LOOP_WINDOW_SECONDS - 1)
                for goal, key, when in task._crossings]
        self.assertEqual(task._looped_edges, set())


if __name__ == "__main__":
    unittest.main()
