"""Looking around a map she explores (looking.py)."""

from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from . import diary, knowledge, looking, reading, thoughts
from .model import MapObject, Tile
from .navigation import WorldGraph
from .tasks import TaskStatus
from .test_knowledge import _KnowledgeClient

RUIN = "/moor/ruin"
SAW = ("Creatures: bog beast (3), marsh crow (2). People: Hermit Odo. "
       "Also there: old well, cairn (4).")
FACES = {1: "bog_beast.131", 2: "old_well.101", 3: "floor.101", 4: "cairn.101"}


def _graph(size=24):
    node = SimpleNamespace(path=RUIN, name="Mossy Ruin", region="moor", width=size,
                           height=size, difficulty=5, pvp=False, edges=[],
                           peaceful_identities=set())
    squares = frozenset((x, y) for x in range(size) for y in range(size))
    return SimpleNamespace(
        nodes={RUIN: node}, _component=lambda path, here: squares,
        _semantic_name=WorldGraph._semantic_name, monster_levels={"bog beast": 40},
        scenery_names={"old well": "old well", "cairn": "cairn"},
        dialogue_npcs=[(RUIN, 3, 3, "Hermit Odo", "/i.xml")], named_spawns={})


class LookAroundTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.client = client = _KnowledgeClient(directory.name)
        client.faces, client.animations = FACES, {}
        client.actions = []
        client.record_action = lambda action, detail="": client.actions.append((action, detail))
        client.clear_actions = mock.AsyncMock()
        client.state.stats.update(hp=100, maxhp=100, level=60)
        client.state.map.path = RUIN
        self.stand(4, 4)
        self.now = [0.0]
        self.graph = _graph()
        self.hostiles, self.players, self.weak = [], 0, set()
        self.attacked = False
        for target, call in (
                ("atrinik_bot.internals._hostiles", lambda *_: (self.hostiles, self.players)),
                ("atrinik_bot.curiosity._attacked", lambda *_: self.attacked),
                ("atrinik_bot.navigation.NavigateThenTask.outclassed_in",
                 lambda *_, **__: self.weak)):
            patch = mock.patch(target, call)
            patch.start()
            self.addCleanup(patch.stop)
        self.task = looking.LookAroundTask(
            self.graph, RUIN, clock=lambda: self.now[0],
            safety=SimpleNamespace(enforce=mock.AsyncMock(return_value=True)))
        self.task._walk = self.walk
        self.walks = []

    def stand(self, x, y):
        self.client.state.map.world_x, self.client.state.map.world_y = x, y

    def walk(self, spot):
        """A walk that is there at once."""
        self.walks.append(spot)

        async def tick(_client):
            self.stand(*spot)

        return SimpleNamespace(status=TaskStatus.COMPLETE, tick=tick)

    def show(self, x, y, face, name="", target=0, friend=False, fogged=False):
        """An object on the world square, seen from where she stands."""
        m = self.client.state.map
        view = x - m.world_x + m.width // 2, y - m.world_y + m.height // 2
        tile = m.tiles.setdefault(view, Tile())
        tile.fogged = fogged
        obj = MapObject(5, face, 0, 0, name=name, target_id=target, is_friend=friend)
        tile.objects[len(tile.objects)] = obj
        return obj

    def run_all(self, limit=60):
        for _ in range(limit):
            asyncio.run(self.task.tick(self.client))
            if self.task.status == TaskStatus.COMPLETE:
                return
            self.now[0] += 1.0
        self.fail("she never stopped looking around")

    def notes(self):
        return self.client.memory.knowledge("Sera", kinds=(knowledge.SIGHT,))

    def test_she_walks_the_map_and_notes_what_she_saw(self):
        self.show(5, 5, 1, "Bog Beast", target=7)
        self.show(6, 5, 1, "Bog Beast", target=8)
        self.show(3, 3, 9, "Hermit Odo", target=9, friend=True)
        self.show(2, 2, 2)
        self.show(2, 3, 3)
        self.weak = {7, 8}
        self.run_all()
        self.assertTrue(1 < len(self.walks) <= looking.SPOTS)
        for one, spot in enumerate(self.walks):
            for other in ((4, 4), *self.walks[:one]):
                self.assertGreater(looking._apart(spot, other), looking.SIGHT)
        note, = self.notes()
        self.assertEqual((note["map"], note["name"]), (RUIN, "Mossy Ruin"))
        for part in ("bog beast", "People: Hermit Odo.", "old well"):
            self.assertIn(part, note["text"])
        self.assertNotIn("floor", note["text"])
        self.assertEqual(knowledge.placed([note], None)[0]["map"], RUIN)

    def test_she_goes_no_further_once_it_is_dangerous(self):
        beast = self.show(5, 5, 1, "Bog Beast", target=7)
        cases = {
            "bog beast was near": lambda: self.hostiles.append((1, 9, 9, beast)),
            "a hostile player was near": lambda: setattr(self, "players", 1),
            "something attacked her": lambda: setattr(self, "attacked", True),
            "she was hurt": lambda: self.client.state.stats.update(hp=69),
        }
        for reason, happens in cases.items():
            with self.subTest(reason):
                self.setUp()
                beast = self.show(5, 5, 1, "Bog Beast", target=7)
                happens()
                self.run_all(limit=1)
                self.assertEqual((self.walks, self.task.cut_short), ([], reason))
                self.assertIn("Creatures: bog beast.", self.notes()[0]["text"])
                self.assertIn(reason, self.notes()[0]["text"])

    def test_a_danger_on_the_way_ends_the_walk(self):
        stuck = SimpleNamespace(status=TaskStatus.RUNNING, tick=mock.AsyncMock())
        self.task._walk = lambda spot: stuck
        for _ in range(4):
            asyncio.run(self.task.tick(self.client))
            self.now[0] += 1.0
        self.assertIs(self.task.child, stuck)
        self.players = 1
        asyncio.run(self.task.tick(self.client))
        self.client.clear_actions.assert_awaited()
        self.assertEqual((self.task.status, self.task.child), (TaskStatus.COMPLETE, None))

    def test_a_walk_that_never_ends_is_given_up(self):
        self.task._walk = lambda spot: SimpleNamespace(
            status=TaskStatus.RUNNING, tick=mock.AsyncMock())
        self.run_all(limit=int(looking.LOOK_SECONDS) + 3)
        self.assertEqual(self.task.cut_short, "it took too long")

    def test_a_name_the_game_does_not_know_is_never_noted(self):
        self.show(5, 5, 9, "Someplayer", target=7, friend=True)
        self.show(6, 6, 9, "Someplayer's rat", target=8)
        self.show(7, 7, 4)
        # Out of sight now, or on the next map.
        self.show(8, 8, 2, fogged=True)
        self.show(-1, 4, 2)
        self.task._next_spot = lambda here: None
        self.run_all()
        self.assertEqual(self.notes()[0]["text"], "Also there: cairn.")

    def test_nothing_to_note_keeps_nothing(self):
        self.run_all()
        self.assertEqual(self.notes(), [])
        self.assertIn("nothing to note", self.client.actions[-1][1])

    def test_an_exploring_trip_looks_around_each_map_once(self):
        with mock.patch.object(reading, "plan", return_value=([], {})):
            trip = reading.ExploreTask(self.graph, (RUIN,), clock=lambda: self.now[0],
                                       safety=self.task.safety)
            asyncio.run(trip.tick(self.client))
            self.assertIsInstance(trip.child, looking.LookAroundTask)
            trip.child._walk = self.walk
            self.show(2, 2, 2)
            for _ in range(60):
                self.now[0] += 1.0
                asyncio.run(trip.tick(self.client))
                if trip.status == TaskStatus.COMPLETE:
                    break
        self.assertEqual(trip.status, TaskStatus.COMPLETE)
        self.assertIn("new knowledge: 1 sight", trip.summary_text())
        self.assertIn("looked around 1 maps", trip.summary_text())
        # An owner's reading trip does not.
        self.assertIsNone(reading.ReadingTripTask(self.graph, (RUIN,))._look(RUIN))

    def test_a_trip_that_runs_out_keeps_what_she_saw(self):
        with mock.patch.object(reading, "plan", return_value=([], {})):
            trip = reading.ExploreTask(self.graph, (RUIN,), clock=lambda: self.now[0],
                                       safety=self.task.safety)
            self.show(2, 2, 2)
            for _ in range(2):
                asyncio.run(trip.tick(self.client))
            self.now[0] += reading.TRIP_SECONDS + 1
            asyncio.run(trip.tick(self.client))
        self.assertIn("old well", self.notes()[0]["text"])

    def test_her_diary_and_thoughts_tell_of_it_and_no_lead_is_read_from_it(self):
        knowledge.capture_sight(self.client, RUIN, "Mossy Ruin", SAW)
        rows = self.notes()
        now = time.time()
        records = diary.Records(now - 60, now, learned=rows, place=lambda path: "Mossy Ruin")
        self.assertIn(f"- Mossy Ruin: {SAW}", diary.day_notes(records))
        moment, = thoughts.moments(self.client.memory, "Sera", now - 60,
                                   lambda path: "Mossy Ruin")
        self.assertIn(f"at Mossy Ruin and saw: {SAW}", moment.note)
        self.assertNotIn(knowledge.SIGHT, knowledge.TEXTS)


class SceneryNameTests(unittest.TestCase):
    def test_the_graph_names_what_tells_a_place(self):
        from .test_bot import built_graph
        names = built_graph().scenery_names
        self.assertEqual(names["fountain"], "fountain")
        self.assertEqual(names["stairs stone up"], "stairs going up")
        # A creature, a floor and a corpse are none of it.
        self.assertFalse({"skeleton", "floor stone", "corpse kobold"} & set(names))
        self.assertGreater(len(names), 300)
