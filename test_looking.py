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
            "something out of sight attacked her": lambda: setattr(self, "attacked", True),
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

    def test_a_weak_creature_that_hits_her_ends_nothing(self):
        beast = self.show(5, 5, 1, "Bog Beast", target=7)
        self.hostiles, self.weak, self.attacked = [(1, 9, 9, beast)], {7}, True
        self.assertEqual(self.task.danger(self.client), "")
        # Killed or walked past: its last hits still count as an attack.
        self.hostiles = []
        self.now[0] += 14.0
        self.assertEqual((self.task.danger(self.client), self.task.fled), ("", False))
        self.now[0] += 2.0
        self.assertIn("out of sight", self.task.danger(self.client))
        self.task.fled, self.hostiles = False, [(1, 9, 9, beast)]
        self.weak = set()
        self.assertEqual(self.task.danger(self.client), "bog beast was near")
        self.assertTrue(self.task.fled)

    def test_pushed_over_the_edge_her_walk_brings_her_back(self):
        back = SimpleNamespace(status=TaskStatus.RUNNING, tick=mock.AsyncMock())
        self.task._walk = lambda spot: back
        for _ in range(4):
            asyncio.run(self.task.tick(self.client))
            self.now[0] += 1.0
        self.client.state.map.path = "/moor/next"
        self.show(2, 2, 2)
        asyncio.run(self.task.tick(self.client))
        self.assertIs(self.task.child, back)
        self.assertEqual(self.task.scenery, {})
        self.task.child = None
        asyncio.run(self.task.tick(self.client))
        self.assertEqual(self.task.cut_short, "she left the map")

    def test_hurt_on_a_trip_she_is_not_held_without_a_walk(self):
        """Her real safety policy holds her below its heal line; only a walk
        would fight back or run."""
        with mock.patch.object(reading, "plan", return_value=([], {})):
            trip = reading.ExploreTask(self.graph, (RUIN, "/moor/next"),
                                       clock=lambda: self.now[0])
            asyncio.run(trip.tick(self.client))
            self.client.state.stats.update(hp=50)
            self.show(2, 2, 2)
            asyncio.run(trip.tick(self.client))
        self.assertEqual((trip.status, trip.reached), (TaskStatus.COMPLETE, {RUIN}))
        self.assertEqual(trip.counts["looks"], 1)
        self.assertIn("old well", self.notes()[0]["text"])

    def test_a_trip_autoplay_ends_keeps_what_she_saw_once(self):
        trip = reading.ExploreTask(self.graph, (RUIN,), clock=lambda: self.now[0])
        trip.child = self.task
        self.show(2, 2, 2)
        asyncio.run(self.task.tick(self.client))
        trip.keep_sight(self.client)
        self.assertEqual(trip.counts["looks"], 1)
        trip.keep_sight(self.client)
        note, = self.notes()
        self.assertEqual((note["seen"], "old well" in note["text"]), (1, True))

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
        from .activity import _Trip
        self.assertEqual(_Trip.stops(SimpleNamespace(kind="explore", task=trip)), 1)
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


class RealGraphTests(unittest.TestCase):
    """The real walk and the real threat list, on the game's own maps."""

    HERE = "/shattered_islands/strakewood_island/underground_city/underground_city_2_3_-2"

    def setUp(self):
        from .test_bot import built_graph
        self.graph = built_graph()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.client = client = _KnowledgeClient(directory.name)
        client.faces, client.animations = {}, {}
        client.state.stats.update(hp=100, maxhp=100, level=100)
        client.state.map.path = self.HERE
        client.state.map.world_x, client.state.map.world_y = 12, 12
        self.task = looking.LookAroundTask(self.graph, self.HERE)
        self.task.began_at = time.time()

    def test_every_spot_is_on_foot_and_her_walk_goes_there(self):
        here, spots = (12, 12), []
        while (spot := self.task._next_spot(here)) is not None:
            self.assertTrue(self.graph.local_path(self.HERE, here, spot))
            walk = self.task._walk(spot)
            self.assertEqual((walk.navigation.destination, walk.navigation.destination_xy),
                             (self.HERE, spot))
            self.task.stood.append(here)
            self.task.went.append(spot)
            spots.append(spot)
            here = spot
        self.assertGreater(len(spots), 1)

    def test_what_she_outclasses_does_not_stop_her(self):
        levels = self.graph.map_monster_levels[self.HERE]
        from .navigation import area_caster_identities, tiled_neighbours
        node = self.graph.nodes[self.HERE]
        # A caster counts at any level.
        casters = area_caster_identities(node, tiled_neighbours(self.graph, node))
        name = min(sorted(set(levels) - casters - node.peaceful_identities), key=levels.get)
        obj = MapObject(5, 0, 0, 0, name=name, target_id=7, target_hp=100)
        m = self.client.state.map
        m.tiles[(m.width // 2 + 2, m.height // 2)] = tile = Tile()
        tile.objects[0] = obj
        self.client.state.stats["level"] = levels[name]
        self.assertEqual(self.task.danger(self.client), f"{name} was near")
        self.client.state.stats["level"] = 115
        self.assertEqual(self.task.danger(self.client), "")
        self.task.see(self.client)
        self.assertEqual(self.task.creatures, {7: name})


class SceneryNameTests(unittest.TestCase):
    def test_the_graph_names_what_tells_a_place(self):
        from .test_bot import built_graph
        names = built_graph().scenery_names
        self.assertEqual(names["fountain"], "fountain")
        self.assertEqual(names["stairs stone up"], "stairs going up")
        # A creature, a floor and a corpse are none of it.
        self.assertFalse({"skeleton", "floor stone", "corpse kobold"} & set(names))
        self.assertGreater(len(names), 300)
