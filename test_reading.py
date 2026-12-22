"""Reading trips (reading.py): the owner sends her to a town or library to
talk to NPCs, read signs and read the random books in library bookcases.

test_bot imports these cases, so the parallel runner (which loads only
test_bot) runs them too.
"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from . import constants as c
from .model import InterfaceState, Item
from .tasks import BotTask, SafetyPolicy, TaskStatus
from .test_knowledge import INTERFACE_XML, _Graph, _KnowledgeClient

BESTIARY = (b"[book]paper tome[/book][title]Bestiary[/title]\nHerein are detailed creatures "
            b"found in the world around.\n\n[title]ogre[/title]\nA big brute that hits hard.")

SIGN_TEXT = "Mind the mill race after dark."

SHELF_ARC = """Object shelf3.111
name bookcase
type 122
no_pick 1
end
Object shelf1.111
name cabinet
type 122
no_pick 1
end
Object locker3
name locker
type 122
no_pick 1
end
Object random_treasure
name random treasure
type 4
end
"""

LIBRARY_MAP = """arch map
name Library
width 10
height 10
end
arch shelf3.111
arch random_treasure
randomitems random_read
end
x 2
y 3
end
arch shelf1.111
arch random_treasure
randomitems random_misc
end
x 4
y 3
end
arch shelf3.111
x 6
y 3
end
arch locker3
arch random_treasure
randomitems random_read
end
x 8
y 3
end
"""


class _SafeAlways:
    """Her safety policy, always safe (the trip's own logic under test)."""

    def __init__(self):
        self.calls = 0
        self.safe = True

    async def enforce(self, client, **kwargs):
        self.calls += 1
        return self.safe


class LibraryIndexTests(unittest.TestCase):
    def test_only_bookcases_filled_with_random_books_are_libraries(self):
        from .observations import AuthoredContent
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "arch").mkdir()
            (root / "arch" / "shelf.arc").write_text(SHELF_ARC)
            (root / "maps" / "town").mkdir(parents=True)
            (root / "maps" / "town" / "library").write_text(LIBRARY_MAP.replace(
                "x 2\n", "name Magic Items\nx 2\n"))
            content = AuthoredContent.scan(root)
        # The cabinet holds other treasure and the last bookcase none.
        # A renamed bookcase keeps the map's name, a locker its archetype's.
        self.assertEqual(content.libraries, {"/town/library": [(2, 3), (8, 3)]})
        self.assertEqual(content.library_names, {("/town/library", 2, 3): "Magic Items",
                                                 ("/town/library", 8, 3): "locker"})
        # Her stops carry those names: the ground item she will open.
        client = SimpleNamespace(authored_content=content, _memory_character="")
        from . import reading
        stops, _ = reading.plan(client, SimpleNamespace(dialogue_npcs=(), nodes={}),
                                "/town/library", talked=set(), read=set())
        self.assertEqual({(stop.x, stop.name) for stop in stops},
                         {(2, "Magic Items"), (8, "locker")})
        # Bookcases are no message sources (doors, levers, signs).
        self.assertEqual(content.sources, {})

    def test_the_underground_city_library_and_every_spot_are_real(self):
        """Every reading spot's maps are in her world graph; each library
        has a bookcase she can stand on and each town an NPC whose greeting
        is a plain page. The deep library is named by its map path only."""
        from . import curiosity, reading
        from .navigation import CONTENT_ROOT
        from .observations import AuthoredContent
        from .test_bot import built_graph
        graph = built_graph()
        deep = "/shattered_islands/strakewood_island/underground_city/underground_city_3_3_-1"
        spot = next(found for found in reading.READING_SPOTS if deep in found.maps)
        self.assertEqual((spot.name, spot.category), (deep, "library"))
        root = Path(graph.map_root)
        for found in reading.READING_SPOTS:
            with self.subTest(found.id):
                for path in found.maps:
                    self.assertIn(path, graph.nodes)
                    self.assertTrue(graph.nodes[path].difficulty)
                maps = [Path(CONTENT_ROOT) / "maps" / path.lstrip("/") for path in found.maps]
                content = AuthoredContent.scan(Path(CONTENT_ROOT), maps=maps)
                if found.category == "library":
                    standable = [(path, x, y) for path in found.maps
                                 for x, y in content.libraries.get(path, ())
                                 if graph.nodes[path].walkable(x, y)]
                    self.assertTrue(standable)
                else:
                    plain = [name for source, x, y, name, resource in graph.dialogue_npcs
                             if source in found.maps and "hello" in curiosity.plain_dialogs(
                                 str(root / resource.lstrip("/")), name)]
                    self.assertTrue(plain)


class _ReadingBase(unittest.TestCase):
    def setUp(self):
        from . import curiosity
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "interfaces").mkdir()
        (self.root / "interfaces" / "old_tom.xml").write_text(INTERFACE_XML)
        (self.root / "interfaces" / "busy.xml").write_text(INTERFACE_XML.replace(
            'npc="Old Tom">', 'npc="Busy"><code>x = 1</code>'))
        curiosity.plain_dialogs.cache_clear()
        self.client = client = _KnowledgeClient(directory.name)
        client.state.map.world_x, client.state.map.world_y = 5, 5
        client.state.map.player_x, client.state.map.player_y = 8, 8
        client.state.player_tag = 1
        client.config = type("Config", (), {"curiosity": True})()
        self.now = [5000.0]
        client.curiosity = curiosity.Curiosity(clock=lambda: self.now[0])
        client.calls = []
        client.actions = []

        async def talk(message, npc=None):
            client.calls.append(("talk", message, npc))

        async def send_talk_close():
            client.calls.append(("close",))
            client.state.interface = None

        async def move(direction, run=False):
            client.calls.append(("move", direction))

        async def apply(tag, action=0):
            client.calls.append(("apply", tag))

        async def move_item(*args, **kwargs):
            client.calls.append(("move_item", args))

        client.talk, client.send_talk_close, client.move, client.apply = (
            talk, send_talk_close, move, apply)
        client.move_item = move_item
        client.record_action = lambda action, detail="": client.actions.append((action, detail))
        self.graph = _Graph(str(self.root), [
            ("/town/square", 6, 5, "Old Tom", "/interfaces/old_tom.xml"),
            ("/town/square", 7, 7, "Busy", "/interfaces/busy.xml")])

    def tick(self, task, times=1):
        for _ in range(times):
            asyncio.run(task.tick(self.client))

    def tick_until(self, task, done, limit=12):
        for _ in range(limit):
            if done():
                return
            asyncio.run(task.tick(self.client))
        self.fail("the task never got there")

    def case_underfoot(self, tag=900):
        # As the server sends it: the items on her square come without
        # their type (esrv_draw_look).
        self.client.state.place_item(Item(tag, name="bookcase"), 0)
        return tag

    def books_in(self, case, *tags):
        for tag in tags:
            self.client.state.place_item(Item(tag, item_type=c.TYPE_BOOK, name="tome"), case)


class BookcaseTests(_ReadingBase):
    def test_she_opens_the_case_and_reads_each_book_where_it_lies(self):
        from . import curiosity, reading
        case = self.case_underfoot()
        target = curiosity.Target("bookcase", "bookcase:/town/square:5,5", "bookcase",
                                  "/town/square", 5, 5)
        task = reading.BookcaseTask(self.graph, target, clock=lambda: self.now[0])
        self.tick(task, 2)                          # on its square: open it
        self.assertEqual(self.client.calls, [("apply", case)])
        self.books_in(case, 901, 902, 903)
        self.tick(task, 2)                          # opened; first book
        self.assertEqual(self.client.calls[-1], ("apply", 901))
        self.client.state.books.append(BESTIARY)    # the server sends its text
        self.tick(task)
        self.assertEqual(self.client.calls[-1], ("apply", 902))
        self.client.state.add_message(0, "ffffff",
                                      "This book is beyond your comprehension.")
        self.tick(task)
        self.assertEqual(self.client.calls[-1], ("apply", 903))
        self.now[0] += reading.BOOK_WAIT_SECONDS    # no answer at all
        self.tick(task)
        # All read: the case is closed again (applied a second time).
        self.assertEqual(self.client.calls[-1], ("apply", case))
        self.assertEqual(task.status, TaskStatus.COMPLETE)
        self.assertEqual(task.outcomes, {"read": 1, "beyond": 1, "empty": 0,
                                         "unreadable": 0, "no_answer": 1})
        # She took nothing: no item moved, no talk.
        self.assertFalse([call for call in self.client.calls if call[0] != "apply"])

    def test_an_empty_case_and_a_missing_case(self):
        from . import curiosity, reading
        target = curiosity.Target("bookcase", "k", "bookcase", "/town/square", 5, 5)
        task = reading.BookcaseTask(self.graph, target, clock=lambda: self.now[0])
        self.tick(task, 2)
        self.assertEqual((task.status, task.error),
                         (TaskStatus.FAILED, "no bookcase underfoot"))
        # A corpse or a key on the square: never applied.
        self.client.state.place_item(Item(800, name="corpse of ogre"), 0)
        self.client.state.place_item(Item(801, name="cabinet key"), 0)
        task = reading.BookcaseTask(self.graph, target, clock=lambda: self.now[0])
        self.tick(task, 2)
        self.assertEqual(task.error, "no bookcase underfoot")
        self.assertEqual(self.client.calls, [])
        case = self.case_underfoot()
        task = reading.BookcaseTask(self.graph, target, clock=lambda: self.now[0])
        self.tick(task, 2)
        self.now[0] += reading.OPEN_WAIT_SECONDS
        self.tick(task, 2)
        # Nothing inside: done, and nothing to close.
        self.assertEqual(task.status, TaskStatus.COMPLETE)
        self.assertEqual(self.client.calls, [("apply", case)])

    def test_a_renamed_library_bookcase_is_found_by_its_authored_name(self):
        from . import curiosity, reading
        self.client.state.place_item(Item(905, name="Magic Items - NF"), 0)
        target = curiosity.Target("bookcase", "k", "Magic Items - NF", "/town/square", 5, 5)
        task = reading.BookcaseTask(self.graph, target, clock=lambda: self.now[0])
        self.tick(task, 2)
        self.assertEqual(self.client.calls, [("apply", 905)])

    def test_a_walk_to_a_case_may_cross_the_next_map_and_back(self):
        from . import curiosity, reading

        class Walking(BotTask):
            async def tick(self, client):
                pass

        target = curiosity.Target("bookcase", "bookcase:/town/square:9,9", "bookcase",
                                  "/town/square", 9, 9)
        task = reading.BookcaseTask(self.graph, target, clock=lambda: self.now[0])
        task.child = Walking("walk")
        for leave in range(1, reading.MAP_LEAVES + 2):
            self.client.state.map.path = "/town/beyond"
            self.tick(task)
            self.client.state.map.path = "/town/square"
            self.tick(task)
            if leave <= reading.MAP_LEAVES:
                self.assertEqual(task.status, TaskStatus.RUNNING)
        self.assertEqual(task.error, f"she left the map {reading.MAP_LEAVES + 1} times")

    def test_an_attack_while_reading_closes_the_case(self):
        from . import curiosity, reading
        case = self.case_underfoot()
        self.books_in(case, 901)
        target = curiosity.Target("bookcase", "k", "bookcase", "/town/square", 5, 5)
        task = reading.BookcaseTask(self.graph, target, clock=lambda: self.now[0])
        self.tick(task, 2)
        with mock.patch.object(curiosity, "_attacked", return_value=True):
            self.tick(task)
        self.assertEqual((task.status, task.error), (TaskStatus.FAILED, "attacked while reading"))
        self.assertEqual(self.client.calls[-1], ("apply", case))


class ReadingTripTests(_ReadingBase):
    def setUp(self):
        super().setUp()
        from .observations import AuthoredSource, text_hash
        self.sign = AuthoredSource("sign", "sign", "/town/square", 5, 6,
                                   text_hash(SIGN_TEXT))
        self.client.authored_content.sources[("/town/square", 5, 6)] = [self.sign]
        self.client.authored_content.libraries["/town/square"] = [(5, 5)]

    def trip(self, **kwargs):
        from . import reading
        self.safety = _SafeAlways()
        return reading.ReadingTripTask(self.graph, ("/town/square",), label="Town",
                                       clock=lambda: self.now[0], safety=self.safety,
                                       **kwargs)

    def test_a_trip_reads_npcs_signs_and_books_into_her_knowledge(self):
        from . import knowledge
        task = self.trip()
        case = self.case_underfoot()
        self.tick(task)
        # Planned: the bookcase underfoot (nearest, so first), the sign,
        # Old Tom; not Busy.
        self.assertEqual(task.child.target.kind, "bookcase")
        self.assertEqual(sorted(stop.kind for stop in task.stops["/town/square"]),
                         ["npc", "sign"])
        self.assertEqual(task.skipped["npcs_not_plain"], 1)
        calls = self.client.calls
        self.tick_until(task, lambda: calls and calls[-1] == ("apply", case))
        self.books_in(case, 901)
        self.tick_until(task, lambda: calls[-1] == ("apply", 901))
        # The book packet, kept as the client keeps it.
        self.client.state.books.append(BESTIARY)
        knowledge.capture_book(self.client, BESTIARY)
        # Old Tom next (beside her): hello, then his plain page.
        self.tick_until(task, lambda: calls[-1] == ("talk", "hello", "Old Tom"))
        page = InterfaceState(title="Old Tom", text="Welcome to the mill, traveller.",
                              links=["[a=close:]Goodbye.[/a]"])
        self.client.state.interface = page
        knowledge.capture_dialogue(self.client, page.title, page.text)
        self.tick_until(task, lambda: calls[-1] == ("close",))
        # Then the sign: she stands on it and applies it (an ordinary sign
        # is read only so; the walk there is the navigation's).
        self.client.state.map.world_y = 6
        self.client.state.place_item(Item(950, name="sign"), 0)
        self.tick_until(task, lambda: calls[-1] == ("apply", 950))
        self.client.state.add_message(0, "000080", SIGN_TEXT)
        knowledge.capture_observation(self.client, {
            "source_kind": "sign", "source_key": self.sign.key, "source_name": "sign",
            "text": SIGN_TEXT, "map": "/town/square", "x": 5, "y": 6})
        self.tick_until(task, lambda: task.status != TaskStatus.RUNNING)
        self.assertEqual(task.status, TaskStatus.COMPLETE)
        summary = task.end_summary()
        self.assertEqual((summary["npcs"], summary["pages"], summary["signs"],
                          summary["bookcases"], summary["books"]["read"]), (1, 1, 1, 1, 1))
        self.assertEqual(summary["new_knowledge"], {"book": 1, "npc": 1, "sign": 1})
        self.assertIn("talked to 1 NPCs", summary["text"])
        # New text reaches the readers (the lead reader's wake).
        self.assertEqual(sorted(kind for kind, _ in self.client.learned),
                         ["book", "npc", "sign"])
        self.assertEqual(self.client.actions[-1][0], "reading-trip-done")
        # Her own outings were neither spaced nor counted by the trip.
        self.assertEqual(self.client.curiosity.counts["started"], 0)
        self.assertGreater(self.safety.calls, 0)

    def test_she_holds_while_unsafe_and_skips_npcs_heard_this_week(self):
        from . import knowledge
        knowledge.store(self.client, knowledge.Entry(
            knowledge.NPC, "npc:/town/square:old tom", "Old Tom", "live",
            "Welcome to the mill, friend."))
        task = self.trip()
        self.tick(task)
        self.assertEqual(task.skipped["npcs_heard"], 1)
        self.assertNotIn("npc", [stop.kind for stop in task.stops["/town/square"]])
        self.safety.safe = False
        self.tick(task, 3)
        # Unsafe: no stop starts.
        self.assertIsNone(task.child)
        self.assertEqual(self.client.calls, [])

    def test_attacks_end_the_trip(self):
        from . import curiosity, reading
        task = self.trip()
        self.client.authored_content.libraries["/town/square"] = [(5, 5)] * 4
        self.tick(task)
        for _ in range(reading.ATTACKS_PER_TRIP):
            self.case_underfoot()
            self.tick(task, 2)
            with mock.patch.object(curiosity, "_attacked", return_value=True):
                self.tick(task)
        self.tick(task)
        self.assertEqual(task.status, TaskStatus.FAILED)
        self.assertIn("attacked", task.error)

    def test_destinations_and_her_level(self):
        from . import reading
        nodes = {path: SimpleNamespace(difficulty=10) for path in
                 reading.spot("library_brynknot").maps}
        nodes["/deep"] = SimpleNamespace(difficulty=90)
        graph = SimpleNamespace(nodes=nodes)
        self.assertEqual(reading.resolve(graph, "library_brynknot", 64),
                         ("Brynknot library", reading.spot("library_brynknot").maps))
        with self.assertRaisesRegex(ValueError, "above her level"):
            reading.resolve(graph, "/deep", 64)
        with self.assertRaisesRegex(ValueError, "not a reading spot"):
            reading.resolve(graph, "brynknot", 64)
        with self.assertRaisesRegex(ValueError, "not an authored map"):
            reading.resolve(graph, "/nowhere", 64)
        # Her level not loaded yet (a reconnect): nothing is accepted.
        with self.assertRaisesRegex(ValueError, "level is not known"):
            reading.resolve(graph, "library_brynknot", 0)


class _Ending(BotTask):
    def __init__(self, follow_up):
        super().__init__("reading-trip:x")
        self.follow_up = follow_up

    async def tick(self, client):
        self.complete()

    def end_summary(self):
        return {"text": "read 3 books"}


class TripReturnTests(unittest.TestCase):
    def engine(self):
        from .client import AtrinikClient, ClientConfig
        from .tasks import TaskEngine
        client = AtrinikClient(ClientConfig())
        return TaskEngine(client)

    def test_the_engine_starts_the_follow_up_once_the_trip_ends(self):
        engine = self.engine()
        followed = []

        async def follow():
            followed.append(True)

        task = _Ending(follow)
        engine.set_task(task)
        asyncio.run(engine._tick_task(task))
        self.assertEqual(followed, [True])
        self.assertEqual(engine.last_task["summary"], {"text": "read 3 books"})
        # The owner's Stop, an operator assist, or a task she already has
        # (the follow-up of another) win over a return.
        engine.owner_stop_hold = True
        task = _Ending(follow)
        engine.set_task(task)
        asyncio.run(engine._tick_task(task))
        engine.owner_stop_hold = False
        engine.operator_hold = "assist"
        task = _Ending(follow)
        engine.set_task(task)
        asyncio.run(engine._tick_task(task))
        engine.operator_hold = ""
        task = _Ending(follow)
        engine.set_task(task)
        engine._end_task(task)
        engine.set_task(BotTask("other"))
        asyncio.run(engine._follow_up(task))
        self.assertEqual(followed, [True])

    def test_the_dashboard_returns_to_the_task_she_had(self):
        from . import reading
        from .autoplay import AutoplayTask
        from .navigation import WorldGraph
        from .web_server import WebControlServer
        engine = self.engine()
        graph = WorldGraph()
        for path in reading.spot("library_incuna").maps:
            graph.nodes[path] = SimpleNamespace(difficulty=1)
        server = WebControlServer(engine.client, engine, graph)
        engine.client.state.stats["level"] = 64
        farm = {"type": "farm_circuit", "legs": [{"zone": "/farm", "target": ""}]}
        previous = BotTask("farm-circuit:x")
        from . import web_server

        async def post_farm():
            # As _set_task does for the request it serves.
            web_server._POSTING.set(farm)
            await server._replace_task(previous)

        asyncio.run(post_farm())
        result = asyncio.run(server._set_task({"type": "reading_trip",
                                               "destination": "library_incuna"}))
        trip = engine.task
        self.assertIsInstance(trip, reading.ReadingTripTask)
        self.assertEqual((result["task"], trip.resume), ("reading-trip:Incuna cellar library",
                                                         farm))
        self.assertEqual(previous.status, TaskStatus.FAILED)
        # The follow-up posts that request again, as the dashboard would.
        posted = []

        async def set_task(data):
            posted.append(data)
            return {"ok": True, "task": "farm-circuit:x"}

        with mock.patch.object(server, "_set_task", side_effect=set_task):
            engine.set_task(None)
            asyncio.run(trip.follow_up())
        self.assertEqual(posted, [farm])
        # Autoplay started at launch returns as autoplay; no return asked:
        # none.
        engine.set_task(AutoplayTask(graph, target_level=80))
        asyncio.run(server._set_task({"type": "reading_trip",
                                      "destination": "library_incuna"}))
        self.assertEqual(engine.task.resume, {"type": "autoplay", "until_level": 80})
        asyncio.run(server._set_task({"type": "reading_trip", "destination": "library_incuna",
                                      "return_after": False}))
        self.assertIsNone(engine.task.follow_up)
        # Selling is never repeated unasked; a walk is.
        selling = BotTask("sell-junk")
        engine.set_task(selling)
        server._posted = (selling, {"type": "sell_junk", "patterns": ["rusty"]})
        self.assertIsNone(server._resume_request())
        server._posted = (selling, {"type": "navigate", "destination": "/farm"})
        self.assertEqual(server._resume_request(), {"type": "navigate", "destination": "/farm"})

    def server(self):
        from . import reading
        from .navigation import WorldGraph
        from .web_server import WebControlServer
        engine = self.engine()
        graph = WorldGraph()
        for path in (*reading.spot("library_incuna").maps, "/farm"):
            graph.nodes[path] = SimpleNamespace(difficulty=1, width=10, height=10,
                                                name="", terrain=())
        engine.client.state.stats["level"] = 64
        actions = []
        engine.client.record_action = lambda action, detail="": actions.append(
            (action, detail))
        return engine, WebControlServer(engine.client, engine, graph), actions

    def test_the_return_reposts_the_request_and_falls_back_to_legs(self):
        engine, server, actions = self.server()
        asyncio.run(server._resume_after_trip({"type": "navigate", "destination": "/farm"}))
        self.assertEqual(engine.task.name, "go-here:/farm")
        self.assertEqual(actions[-1][0], "reading-trip-return")
        # A spot gone from the ranking: its legs instead; both bad: logged.
        engine.set_task(None)
        attempts = []
        original = server._set_task

        async def spy(data):
            attempts.append(dict(data))
            return await original(data)

        with mock.patch.object(server, "_set_task", side_effect=spy):
            asyncio.run(server._resume_after_trip({
                "type": "farm_circuit", "analyzer_spot": "gone",
                "legs": [{"zone": "/nowhere", "target": ""}]}))
        self.assertEqual([("analyzer_spot" in a) for a in attempts], [True, False])
        self.assertIsNone(engine.task)
        self.assertEqual([a for a, _ in actions[-2:]],
                         ["reading-trip-return-failed", "reading-trip-return-failed"])

    def test_a_stop_during_the_return_wins(self):
        engine, server, actions = self.server()
        engine.client.state.phase = "playing"

        async def clear_actions():
            # The owner presses Stop while the return clears her actions.
            engine.owner_stop_hold = True

        async def nothing(*args, **kwargs):
            return None

        engine.client.clear_actions = clear_actions
        engine.client.set_combat = engine.client.clear_target = nothing
        asyncio.run(server._resume_after_trip({"type": "navigate", "destination": "/farm"}))
        self.assertIsNone(engine.task)
        self.assertTrue(engine.owner_stop_hold)
        self.assertEqual([a for a, _ in actions], ["reading-trip-return-skipped"])


class ReadingTripRecallTests(unittest.TestCase):
    """A reading trip from a deep map goes home first by rod (live, v1.197.0,
    2026-12-21: both trips posted while she farmed a deep underground city
    map ended within seconds, "could not reach a map: no component route",
    yet completed)."""

    DEEP = "/shattered_islands/strakewood_island/underground_city/underground_city_4_5_-1"
    TOWN = "/shattered_islands/world_1_67"

    def setUp(self):
        from .test_bot import RouteDeathReachIsolation, UnsafeFarmingTests

        # Her farm tests' client: savebed by the bank, a rod of recall.
        self.farm = UnsafeFarmingTests()
        RouteDeathReachIsolation.setUp(self.farm)
        self.addCleanup(self.farm.doCleanups)

    def trip(self, client, maps):
        from . import curiosity, reading
        from .test_bot import built_graph

        def plan(client, graph, path, **kwargs):
            # One sign on each map.
            return [curiosity.Target("sign", path, "sign", map=path, x=3, y=3)], {}

        with mock.patch.object(reading, "plan", side_effect=plan), \
                mock.patch.object(curiosity, "_known", return_value=set()):
            # Her real policy: the walk's own holds and retreats use it.
            task = reading.ReadingTripTask(built_graph(), maps, label="Brynknot",
                                           safety=SafetyPolicy())
            asyncio.run(task.tick(client))
        return task

    def deep_client(self):
        client, _ = self.farm.client()
        client.record_action = lambda action, detail="": client.decision_history.append(
            {"action": action, "detail": detail, "time": 0.0})
        client.state.map.path = self.DEEP
        client.state.map.world_x, client.state.map.world_y = 10, 10
        return client

    def test_the_walk_to_each_map_may_go_home_first(self):
        client = self.deep_client()
        task = self.trip(client, (self.TOWN,))
        # Her first leg compares the walk from here with one from home.
        self.assertIsNotNone(task.child.recall_first)

    def test_from_a_map_with_no_walking_route_she_recalls_home_first(self):
        import time

        client = self.deep_client()
        rod, applied, fired = self.farm.rod_trip(client)
        task = self.trip(client, (self.TOWN,))
        # Both walks are priced on the planner worker, on the real world
        # graph (under a second here).
        deadline = time.monotonic() + 30
        while not applied and time.monotonic() < deadline:
            asyncio.run(task.tick(client))
            time.sleep(0.05)
        # No walking route out of the deep map; one from her savebed.
        self.assertEqual(applied, [76])
        detail = " ".join(self.farm.details(client, "recall-first"))
        self.assertIn("from here no route, from home", detail)
        self.assertEqual(task.status, TaskStatus.RUNNING)

    def test_a_trip_that_reached_none_of_its_maps_fails_with_the_reason(self):
        client = self.deep_client()
        task = self.trip(client, (self.TOWN,))
        long_error = ("no component route from " + self.DEEP + " to " + self.TOWN +
                      " (every exit blocked)")
        task.child.fail(long_error)
        for _ in range(3):
            asyncio.run(task.tick(client))
        self.assertEqual(task.status, TaskStatus.FAILED)
        self.assertTrue(task.error.startswith("reached none of its maps: could not reach"))
        # The whole reason, the part after the long paths included.
        self.assertIn("(every exit blocked)", task.error)
        self.assertEqual(task.summary()["unreached"], [self.TOWN])
        # No stop ran, so none failed.
        self.assertEqual(task.summary()["failed"], 0)

    def test_a_trip_that_reached_one_of_its_maps_completes(self):
        other = "/shattered_islands/world_1_68"
        client = self.deep_client()
        task = self.trip(client, (self.TOWN, other))
        # She reaches the town and reads there...
        task.child = None
        task.walking_to = ""
        client.state.map.path = self.TOWN
        asyncio.run(task.tick(client))
        self.assertIn(self.TOWN, task.reached)
        task.child.fail("attacked")
        asyncio.run(task.tick(client))
        asyncio.run(task.tick(client))
        # ...but never the next map.
        self.assertEqual(task.walking_to, other)
        task.child.fail("no component route")
        for _ in range(3):
            asyncio.run(task.tick(client))
        self.assertEqual(task.status, TaskStatus.COMPLETE)
        self.assertEqual(task.summary()["unreached"], [other])



class ReadingStopEdgeTests(unittest.TestCase):
    """A stop whose way runs through the next map (live, v1.199.0,
    2026-12-22: she reached Brynknot's south map on its top row, in a pocket
    walled off from the rest of it; each stop's first step went north onto
    the map above, and the stop failed "she left the map")."""

    SOUTH = "/shattered_islands/world_0_70"
    NORTH = "/shattered_islands/world_0_69"

    def setUp(self):
        from .test_bot import RouteDeathReachIsolation, UnsafeFarmingTests

        self.farm = UnsafeFarmingTests()
        RouteDeathReachIsolation.setUp(self.farm)
        self.addCleanup(self.farm.doCleanups)
        self.client, _ = self.farm.client()
        self.client.record_action = lambda action, detail="", **kwargs: None
        self.place(self.SOUTH, 12, 0)

    def place(self, path, x, y):
        self.client.state.map.path = path
        self.client.state.map.world_x, self.client.state.map.world_y = x, y

    def stop(self):
        from . import curiosity, reading
        from .test_bot import built_graph

        target = curiosity.Target("sign", f"sign:{self.SOUTH}:16,9", "To Eld Woods Island",
                                  self.SOUTH, 16, 9)
        return curiosity.CuriosityTask(built_graph(), target, safety=SafetyPolicy(),
                                       outing=False, map_leaves=reading.MAP_LEAVES)

    def tick(self, task, until, seconds=30):
        import time
        deadline = time.monotonic() + seconds
        while not until() and time.monotonic() < deadline:
            asyncio.run(task.tick(self.client))
            time.sleep(0.05)
        self.assertTrue(until(), "the stop never got there")

    def test_a_stop_from_the_top_row_walks_round_through_the_map_above(self):
        task = self.stop()
        # Planned on the real world graph: from her pocket the sign is
        # reached only through the map above, so her first step is north.
        self.tick(task, lambda: self.farm.moves)
        self.assertEqual(self.farm.moves[0], 1)
        # Over the edge, then back down the road: the same stop walks on.
        self.place(self.NORTH, 12, 23)
        for _ in range(2):
            asyncio.run(task.tick(self.client))
        self.assertEqual(task.status, TaskStatus.RUNNING)
        self.place(self.SOUTH, 9, 0)
        asyncio.run(task.tick(self.client))
        self.assertEqual((task.status, task.leaves), (TaskStatus.RUNNING, 1))

    def test_a_stop_that_keeps_leaving_its_map_ends(self):
        from . import reading
        task = self.stop()
        self.tick(task, lambda: self.farm.moves)
        for _ in range(reading.MAP_LEAVES):
            self.place(self.NORTH, 12, 23)
            asyncio.run(task.tick(self.client))
            self.place(self.SOUTH, 12, 0)
            asyncio.run(task.tick(self.client))
        self.assertEqual(task.status, TaskStatus.RUNNING)
        self.place(self.NORTH, 12, 23)
        asyncio.run(task.tick(self.client))
        self.assertEqual((task.status, task.error),
                         (TaskStatus.FAILED,
                          f"she left the map {reading.MAP_LEAVES + 1} times"))

    def test_an_outing_still_stays_on_her_map(self):
        from . import curiosity
        from .test_bot import built_graph

        target = curiosity.Target("sign", f"sign:{self.SOUTH}:16,9", "To Eld Woods Island",
                                  self.SOUTH, 16, 9)
        task = curiosity.CuriosityTask(built_graph(), target, safety=SafetyPolicy())
        self.tick(task, lambda: self.farm.moves)
        self.place(self.NORTH, 12, 23)
        asyncio.run(task.tick(self.client))
        self.assertEqual((task.status, task.error), (TaskStatus.FAILED, "she left the map"))


if __name__ == "__main__":
    unittest.main()
