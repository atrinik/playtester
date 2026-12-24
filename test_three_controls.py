"""The dashboard's three controls (Start, Stop and Go here): what they do in
web_server.py and client.py, and the page's own text for them
(web_static/app.js), run in node.

test_bot imports these cases, so the parallel runner (which loads only
test_bot) runs them too.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from . import builds, lock_trials
from .autoplay import AutoplayTask
from .client import AtrinikClient, ClientConfig
from .navigation import MapEdge, MapNode, WorldGraph
from .protocol import Cursor, Packet
from .tasks import BotTask, TaskEngine, TaskStatus

STATIC = Path(__file__).with_name("web_static")
OPEN = {(x, y): 1 for x in range(24) for y in range(24)}


def node(path: str, name: str, **more) -> MapNode:
    return MapNode(path, name, width=24, height=24, difficulty=1, terrain=dict(OPEN), **more)


def small_world() -> WorldGraph:
    """Two maps side by side; the west one has a wall at (5, 5)."""
    graph = WorldGraph()
    west, east = node("/west", "West Field"), node("/east", "East Field")
    west.terrain[(5, 5)] = 0
    west.edges = [MapEdge("/west", "/east", 24, 12, 0, 12, "tile")]
    graph.nodes.update({"/west": west, "/east": east})
    return graph


class ThreeControlsFixture(unittest.TestCase):
    def setUp(self):
        from .web_server import WebControlServer

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = str(Path(directory.name) / "memory.sqlite3")
        self.client = self.new_client()
        self.engine = TaskEngine(self.client)
        self.graph = small_world()
        self.server = WebControlServer(self.client, self.engine, self.graph)

    def new_client(self) -> AtrinikClient:
        client = AtrinikClient(ClientConfig(character="Mossy", runtime_state_path=self.path))
        client.state.map.path = "/west"
        return client

    def post(self, **data):
        return asyncio.run(self.server._set_task(data))

    def go(self, **more):
        self.post(type="navigate", destination="/east", **more)
        return self.engine.task

    def end(self, **patches):
        """One engine tick of the walk, whose own tick is patched."""
        task = self.engine.task
        from .navigation import NavigateThenTask

        async def tick(walk, client):
            for name, value in patches.items():
                getattr(walk, name)(*value)

        with mock.patch.object(NavigateThenTask, "tick", tick):
            asyncio.run(self.engine._tick_task(task))
        return task


class GoHereTests(ThreeControlsFixture):
    def test_autoplay_goes_on_when_she_arrives_with_the_level_it_had(self):
        self.engine.set_task(AutoplayTask(self.graph, target_level=80))
        walk = self.go()
        self.assertEqual(walk.name, "go-here:/east")
        self.assertEqual(walk.detail(),
                         "Going to East Field: you asked her to, then back to autoplay")
        self.end(complete=())
        self.assertIsInstance(self.engine.task, AutoplayTask)
        self.assertEqual(self.engine.task.target_level, 80)

    def test_from_idle_or_another_task_she_ends_on_autoplay_too(self):
        for before in (None, BotTask("quest:x")):
            with self.subTest(before):
                self.engine.set_task(before)
                self.go()
                self.end(complete=())
                self.assertIsInstance(self.engine.task, AutoplayTask)
                self.assertEqual(self.engine.task.target_level, 115)

    def test_a_second_go_here_still_goes_back_to_autoplay(self):
        self.engine.set_task(AutoplayTask(self.graph, target_level=80))
        self.go()
        walk = self.go(x=3, y=4)
        self.assertEqual(walk.label, "East Field (3, 4)")
        self.end(complete=())
        self.assertEqual(self.engine.task.target_level, 80)

    def test_no_lever_is_tried_on_the_way(self):
        walk = self.go()
        lock_trials.offers(self.client).quest_trip_at = float("-inf")
        with mock.patch("atrinik_bot.navigation.NavigateThenTask.tick", mock.AsyncMock()):
            asyncio.run(walk.tick(self.client))
        self.assertGreater(lock_trials.offers(self.client).quest_trip_at, 0)

    def test_a_walk_that_fails_goes_back_to_autoplay(self):
        self.go()
        walk = self.end(fail=("no route",))
        self.assertEqual(walk.status, TaskStatus.FAILED)
        self.assertIsInstance(self.engine.task, AutoplayTask)

    def test_a_death_or_too_long_a_walk_ends_it(self):
        from .web_server import GoHereTask

        self.client.clear_actions = mock.AsyncMock()
        for how in ("death", "time"):
            with self.subTest(how):
                walk = self.go()
                walk.status = TaskStatus.RUNNING
                walk._since = (time.monotonic(), time.time() - 1)
                if how == "death":
                    self.client.record_action("death", "")
                else:
                    self.client.decision_history.clear()
                    walk._since = (time.monotonic() - GoHereTask.TRIP_SECONDS - 1, time.time())
                self.end()
                self.assertEqual(walk.status, TaskStatus.FAILED)
                self.assertIn("death during the trip" if how == "death" else "90 minutes",
                              walk.error)
                self.assertIsInstance(self.engine.task, AutoplayTask)

    def test_stop_ends_the_walk_for_good(self):
        walk = self.go()
        self.post(type="stop")
        self.assertIsNone(self.engine.task)
        self.assertEqual(walk.status, TaskStatus.FAILED)
        asyncio.run(self.engine._follow_up(walk))
        self.assertIsNone(self.engine.task)
        self.assertTrue(self.client.operator_stopped())

    def test_go_here_ends_an_earlier_stop_and_a_restart_plays_on(self):
        from .cli import autoplay_hold_reason

        self.post(type="stop")
        self.assertTrue(autoplay_hold_reason(self.new_client()))
        self.go()
        self.assertEqual(autoplay_hold_reason(self.new_client()), "")

    def test_without_the_return_she_idles_after_it_and_the_stop_holds(self):
        self.post(type="stop")
        walk = self.go(return_after=False)
        self.assertTrue(self.client.operator_stopped())
        self.assertEqual(walk.detail(), "Going to East Field: you asked her to")
        self.end(complete=())
        self.assertIsNone(self.engine.task)

    def test_a_connection_lost_at_the_end_does_not_lose_the_return(self):
        self.go()
        self.client.state.phase = "playing"
        self.client.clear_actions = mock.AsyncMock(side_effect=ConnectionError("closed"))
        self.end(complete=())
        self.assertIsInstance(self.engine.task, AutoplayTask)

    def test_a_connection_lost_as_she_is_sent_keeps_the_new_task(self):
        self.client.state.phase = "playing"
        self.client.clear_actions = mock.AsyncMock(side_effect=ConnectionError("closed"))
        self.engine.set_task(AutoplayTask(self.graph, target_level=80))
        self.assertEqual(self.go().name, "go-here:/east")
        self.post(type="autoplay")
        self.assertIsInstance(self.engine.task, AutoplayTask)

    def test_a_way_out_leads_to_the_map_beyond_it(self):
        west = self.graph.nodes["/west"]
        west.edges += [MapEdge("/west", "/east", 9, 9, 1, 1, automatic=True),
                       MapEdge("/west", "/unknown", 8, 8, 1, 1, automatic=True)]
        west.automatic_exits = {(9, 9), (8, 8)}
        self.assertEqual(self.server._place("/west", (9, 9)), ("/east", None, "East Field"))
        with self.assertRaisesRegex(ValueError, "moves her elsewhere"):
            self.server._place("/west", (8, 8))

    def test_beside_an_occupied_square_is_near_enough(self):
        walk = self.go(x=5, y=6)
        here = self.client.state.map
        here.path, here.world_x, here.world_y = "/east", 5, 8
        with mock.patch("atrinik_bot.web_server.time.monotonic") as clock:
            for at, y, tolerance in ((100, 8, 0), (120, 8, 0), (121, 7, 0), (130, 7, 0),
                                     (131, 7, 1)):
                clock.return_value, here.world_y = at, y
                walk._settle_beside(self.client)
                self.assertEqual(walk.navigation.tolerance, tolerance, at)

    def test_a_square_someone_stands_on_ends_next_to_them(self):
        """Live, 2026-12-22: sent to a smith's square, she stopped two short
        of him and never arrived."""
        from .model import MapObject
        from .test_crossings import CrossingLoopTests

        ring = [(x, y) for x in range(8, 11) for y in range(5, 8)]
        # The last: others leave one square next to him free, behind them.
        for people in ([(9, 6)], ring, [(x, y) for x in range(5, 14) for y in range(3, 10)],
                       [point for point in ring if point != (10, 6)] +
                       [(11, 5), (11, 6), (11, 7)]):
            with self.subTest(people=people):
                client, walk = self.client, self.go(x=9, y=6)
                here = client.state.map
                here.path, here.world_x, here.world_y = "/east", 3, 6
                client.state.phase = "playing"
                client.state.stats.update({"level": 9, "hp": 9, "maxhp": 9, "speed": 1})
                smith = MapObject(0, 0, 0, 0, target_id=7, name="Smith", is_friend=True)
                seen = lambda view, friendly=None: [] if friendly is False else [
                    (here.width // 2 + x - here.world_x,
                     here.height // 2 + y - here.world_y, smith) for x, y in people]
                client.clear_actions = client.set_combat = mock.AsyncMock()
                clock, click = [1000.0], walk.navigation._click_path

                async def step(client, x, y):
                    """The real walk decides; a path she has takes a step."""
                    walk.navigation._movement_blockers(client)
                    path = self.graph.local_path(
                        "/east", (here.world_x, here.world_y), (x, y),
                        excluded=walk.navigation._temporary_blocked)
                    if not path:
                        return await click(client, x, y)
                    if len(path) > 1:
                        here.world_x, here.world_y = path[1]
                    return True

                walk.navigation._click_path = step
                with mock.patch("atrinik_bot.web_server.time.monotonic",
                                lambda: clock[0]), \
                        mock.patch.object(type(here), "targets", seen):
                    for _ in range(60):
                        clock[0] += 0.5
                        asyncio.run(walk.tick(client))
                        CrossingLoopTests.planned(walk.navigation)
                        if walk.status in (TaskStatus.COMPLETE, TaskStatus.FAILED):
                            break
                if len(people) > 20:
                    self.assertIn("nothing near it is free", walk.error)
                else:
                    self.assertEqual(walk.status, TaskStatus.COMPLETE, walk.error)
                    self.assertEqual(max(abs(here.world_x - 9), abs(here.world_y - 6)),
                                     1 if len(people) == 1 else 2)

    def test_someone_on_the_square_seen_from_outside_its_room(self):
        """The way into the room leads through another map: she goes on."""
        walk = self.go(x=9, y=6)
        here, navigation = self.client.state.map, walk.navigation
        here.path, here.world_x, here.world_y = "/east", 6, 6
        navigation._temporary_blocked = {(9, 6)}
        with mock.patch("atrinik_bot.web_server.time.monotonic") as clock:
            navigation.route = [MapEdge("/east", "/west", 6, 9, 1, 1)]
            for clock.return_value in (100, 110):
                walk._go_near_taken(self.client)
            self.assertEqual(navigation.tolerance, 0)
            navigation.route = []
            for clock.return_value in (111, 115):
                walk._go_near_taken(self.client)
            self.assertEqual(navigation.tolerance, 1)

    def test_where_it_leads(self):
        place = self.server._place
        self.assertEqual(place("/east", None), ("/east", None, "East Field"))
        self.assertEqual(place("/west", (3, 4)), ("/west", (3, 4), "West Field (3, 4)"))
        # The live map shows the next map too: a square past the edge is there.
        self.assertEqual(place("/west", (26, 4)), ("/east", (2, 4), "East Field (2, 4)"))
        for xy, why in (((5, 5), "cannot stand"), ((-1, 4), "off the map"),
                        ((3, 24), "off the map"), ((60, 4), "off the map")):
            with self.subTest(xy), self.assertRaisesRegex(ValueError, why):
                place("/west", xy)
        # A refused place leaves what she is doing alone.
        autoplay = AutoplayTask(self.graph, target_level=80)
        self.engine.set_task(autoplay)
        with self.assertRaises(ValueError):
            self.post(type="navigate", destination="/west", x=5, y=5)
        self.assertIs(self.engine.task, autoplay)

    def test_every_listed_place_is_accepted(self):
        from .test_bot import built_graph
        from .web_server import WebControlServer, navigation_spot_catalog

        graph = built_graph()
        server = WebControlServer(self.client, self.engine, graph)
        spots = navigation_spot_catalog(graph)
        self.assertGreater(len(spots), 5)
        for spot in spots:
            with self.subTest(spot["name"]):
                xy = None if spot["x"] is None else (spot["x"], spot["y"])
                self.assertEqual(server._place(spot["destination"], xy)[:2],
                                 (spot["destination"], xy))


class StartTests(ThreeControlsFixture):
    def pin(self, client):
        client.load_character_memory("Mossy")
        client.set_farm_objective("money")
        client.set_build_choice("/bog", builds.CHOICES[-1])

    def test_start_puts_everything_on_auto(self):
        self.pin(self.client)
        self.client.learn_errand_failed = {"spark": "no route"}
        self.post(type="autoplay", until_level=115)
        self.assertIsInstance(self.engine.task, AutoplayTask)
        self.assertEqual((self.client.state.farm_objective, self.client.state.build_choices),
                         ("xp", {}))
        self.assertEqual(self.client.learn_errand_failed, {})
        self.assertIn("spark", self.client.learn_errand_retry)
        # And it stays so after a restart.
        again = self.new_client()
        again.load_character_memory("Mossy")
        self.assertEqual((again.state.farm_objective, again.state.build_choices),
                         ("xp", {}))

    def test_start_before_her_login_counts_once_she_is_in(self):
        self.pin(self.client)
        client = self.new_client()
        client.request_quests = client.request_server_release = mock.AsyncMock()
        client.play_on_auto()
        self.assertTrue(client._auto_on_load)
        player = bytes(Packet(0).u32(7).u32(0).u32(0).string("Mossy").data)
        asyncio.run(client._handle_player(Cursor(player), player))
        self.assertEqual(client.state.farm_objective, "xp")
        self.assertFalse(client._auto_on_load)

    def test_a_return_to_autoplay_keeps_what_is_pinned(self):
        self.pin(self.client)
        self.go()
        self.end(complete=())
        self.assertIsInstance(self.engine.task, AutoplayTask)
        self.assertEqual(self.client.state.farm_objective, "money")

    def test_a_restart_never_brings_back_a_fixed_farm(self):
        from .cli import autoplay_hold_reason

        self.engine.set_task(BotTask("farm-circuit:/west"))
        client = self.new_client()
        # Nothing of the task is kept: the service starts autoplay.
        self.assertEqual(autoplay_hold_reason(client), "")
        self.assertIsNone(TaskEngine(client).task)
        source = Path(__file__).with_name("cli.py").read_text()
        self.assertIn("AutoplayTask(", source)
        self.assertNotIn("FarmCircuitTask", source)


class AutoplayDetailTests(unittest.TestCase):
    def test_every_phase_has_words(self):
        task = AutoplayTask(WorldGraph(), target_level=115)
        self.assertEqual(task.detail(), "Choosing what to do next")
        task.child = BotTask("child")
        # Every phase autoplay.py starts a child with, but for her own trips.
        source = Path(__file__).with_name("autoplay.py").read_text()
        phases = set(re.findall(r'_set_child\(\s*client, "([a-z-]+)"', source))
        self.assertIn("intro-quest", phases)
        self.assertLessEqual(phases - {"adaptive-farming"}, set(task.PHASE_WORDS))
        for phase, words in task.PHASE_WORDS.items():
            task.phase = phase
            self.assertEqual(task.detail(), words)
        task.phase = "adaptive-farming"
        task.agenda.why = "no quest is within her strength"
        self.assertEqual(task.detail(), "Farming: no quest is within her strength")
        task.child.spot = {"name": "Reed Bog"}
        self.assertEqual(task.detail(), "Farming at Reed Bog: no quest is within her strength")


HARNESS = """
const { args, path } = JSON.parse(require("fs").readFileSync(0, "utf8"));
const script = require("fs").readFileSync(path, "utf8");
const pure = script.slice(script.indexOf("function doingNow("), script.indexOf("let lastDoingSig")) +
  script.slice(script.indexOf("function findPlace("), script.indexOf("let goSquare"));
const run = new Function("args", pure + "return NAME(...args);");
console.log(JSON.stringify(run(args)));
"""


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class CommandBarTextTests(unittest.TestCase):
    def page(self, name, *args):
        done = subprocess.run(["node", "-e", HARNESS.replace("NAME", name)],
                              input=json.dumps({"args": args, "path": str(STATIC / "app.js")}),
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_the_line_says_what_and_why(self):
        def task(name, detail=""):
            return {"name": name, "trace": [{"detail": detail}]}

        now = 10_000
        for args, what, why in (
                ((task("autoplay", "Farming at Reed Bog: no quest is ready: none"), None),
                 "Farming at Reed Bog", "no quest is ready: none"),
                ((task("autoplay"), None), "Starting", ""),
                ((task("go-here:/east", "Going to East Field: you asked her to"), None),
                 "Going to East Field", "you asked her to"),
                ((task("farm-circuit:/west"), None), "Not on autoplay: farm-circuit:/west",
                 "press Start and she plays by herself"),
                ((None, {"name": "autoplay", "status": "failed", "error": "stopped by operator"}),
                 "Stopped", "she only keeps herself alive until you press Start"),
                ((None, None), "Idle", "press Start and she plays by herself")):
            with self.subTest(what):
                said = self.page("doingNow", *args, now)
                self.assertEqual((said["what"], said["why"]), (what, why))
        # Why her last walk ended early shows for ten minutes.
        last = {"name": "go-here:/east", "status": "failed", "error": "no route", "ended_at": now - 60}
        self.assertEqual(self.page("doingNow", task("autoplay"), last, now)["note"],
                         "Go here ended early: no route")
        self.assertEqual(self.page("doingNow", task("autoplay"), last, now + 700)["note"], "")

    def test_the_place_typed(self):
        spots = [{"name": "Fenton", "category": "town", "destination": "/fen"},
                 {"name": "Fenton bank", "category": "service", "destination": "/bank"},
                 {"name": "Reed Bog", "category": "area", "destination": "/bog"},
                 {"name": "Reed Hall", "category": "area", "destination": "/hall"}]
        for typed, destination in (("fenton", "/fen"), ("Fent", "/fen"), (" bog ", "/bog"),
                                   ("FENTON BANK", "/bank"), ("/some/Map", "/some/Map")):
            with self.subTest(typed):
                self.assertEqual(self.page("findPlace", typed, spots)["place"]["destination"],
                                 destination)
        self.assertEqual(self.page("findPlace", "reed", spots)["error"],
                         "Which one: Reed Bog, Reed Hall?")
        self.assertIn("No place called", self.page("findPlace", "moon", spots)["error"])
        self.assertIn("tap a square", self.page("findPlace", " ", spots)["error"])


MIND_TEXTS = """
const { path } = JSON.parse(require("fs").readFileSync(0, "utf8"));
const script = require("fs").readFileSync(path, "utf8");
const pure = script.slice(script.indexOf("const textsOpen"), script.indexOf("function linkChips("));
const node = (tag, className, text) => ({ tag, text });
const wholeTexts = new Function("node", "clean", pure + "return wholeTexts;")(node, t => t);
const long = "word ".repeat(700) + "end";
const v = { id: "npc:1", more: 2, texts: [
  { text: long, summary: "a tale" }, { text: "" }, { text: "second" }, { text: "third" }] };
let redrawn = 0;
const first = wholeTexts(v, 2, () => redrawn++);
first.find(e => e.tag === "button").onclick();
const say = list => list.map(e => e.text === long ? "LONG" : e.text);
console.log(JSON.stringify([say(first), redrawn, say(wholeTexts(v, 2, () => 0))]));
"""


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class MindTextTests(unittest.TestCase):
    def test_an_entry_can_be_read_to_its_end(self):
        done = subprocess.run(["node", "-e", MIND_TEXTS],
                              input=json.dumps({"path": str(STATIC / "app.js")}),
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        rest = "and 2 earlier texts in her memory"
        self.assertEqual(json.loads(done.stdout), [
            ["In short: a tale", "LONG", "second", "Show 1 more", rest], 1,
            ["In short: a tale", "LONG", "second", "third", rest]])
