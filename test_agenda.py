"""Autoplay's chooser (agenda.py) and the trips it starts.

test_bot imports these cases, so the parallel runner (which loads only
test_bot) runs them too.
"""

from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from concurrent.futures import Future
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from . import (agenda, ailments, autoplay as autoplay_module, constants as c, curiosity,
               hunts, lock_trials, navigation, planner, quest_keys, reading, requirements)
from .autoplay import AutoplayTask
from .catalog_quest_tasks import (NPC, POLICIES, RECOMMENDED_QUEST_ORDER,
                                  SUGGESTED_LEVELS, Action, CatalogQuestTask,
                                  PartPolicy, Place, QuestPolicy, QuestStepTask,
                                  active_part, defended_walk, quest_level,
                                  trip_failure)
from .client import AtrinikClient, ClientConfig
from .quests import QuestObjective
from .model import Item, MapObject, QuestPartProgress, QuestProgress
from .navigation import FRIEND_CLOSED, FarmCircuitTask, MapEdge, MapNode, WorldGraph
from .tasks import BotTask, ManaCrystal, TaskStatus
from .web_server import DashboardState

HOME = "/town/square"
CRYSTAL = "Gandyld's Mana Crystal"
GALANN = "Galann's Revenge"
MUSHROOM = "The Mushroom Demon"
TELESCOPE = "Construction of Telescope"
PORTAL = "Portal of Llwyfen"
ROD = SimpleNamespace(item_type=c.TYPE_ROD)
WAND = SimpleNamespace(item_type=c.TYPE_WAND)


def node(path, *to, region="valley", difficulty=1, pvp=False, name=""):
    return SimpleNamespace(path=path, name=name or path.rsplit("/", 1)[-1], region=region,
                           difficulty=difficulty, pvp=pvp,
                           edges=[SimpleNamespace(source=path, destination=other)
                                  for other in to])


class FakeGraph:
    """Invented maps; every quest's own maps are reachable."""

    def __init__(self, *nodes):
        self.map_monster_levels, self.peaceful_monster_identities = {}, set()
        self.nodes = {item.path: item for item in nodes}
        for policy in POLICIES.values():
            places = [policy.start.place] + [
                place for part in policy.parts.values()
                for place in (part.action.place, part.turnin_place)]
            for place in places:
                if place is not None:
                    self.nodes.setdefault(place.map_path, node(place.map_path, difficulty=300))
        self.named_spawns = {}
        self.dialogue_npcs = []

    def monster_level(self, *identities, map_path=""):
        return max(self.map_monster_levels.get(map_path, {}).get(name, 0)
                   for name in identities)


class AgendaFixture(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.graph = FakeGraph(node(HOME, "/valley/farm", "/valley/mill"),
                               node("/valley/farm", HOME))
        self.closed: set[str] = set()
        self.doors: tuple[hunts.Door, ...] | None = ()
        # Maps she cannot walk home from.
        self.one_way: set[str] = set()
        patches = ExitStack()
        patches.enter_context(mock.patch.object(
            planner.Answers, "ask",
            lambda answers, fn, *args: (True, None if fn is quest_keys.next_key else
                                        self.doors if fn is hunts.doors else
                                        frozenset(self.graph.nodes) - self.one_way)))
        patches.enter_context(mock.patch.object(
            navigation, "route_death_origin", lambda client, graph: (HOME, None, 0, None)))
        patches.enter_context(mock.patch.object(
            navigation, "_reachable_from",
            lambda *args: frozenset(self.graph.nodes) - self.closed))
        patches.enter_context(mock.patch.object(
            agenda.unlocks, "unlock_state",
            lambda client, graph: SimpleNamespace(access=frozenset())))
        self.addCleanup(patches.close)
        self.client = self.new_client()
        self.agenda = agenda.Agenda(self.graph)

    def new_client(self):
        client = AtrinikClient(ClientConfig(
            character="Sera", runtime_state_path=str(Path(self.folder.name) / "state.json")))
        client.state.player_name = "Sera"
        client.load_character_memory("Sera")
        client.state.phase = "playing"
        client.state.stats.update(level=64, hp=100, maxhp=100, sp=50, maxsp=50, food=900)
        client.state.map.path = HOME
        client.state.route_map_visits["/valley/farm"] = (1.0, time.time())
        client.state.quests_loaded = True
        self.done(client, *RECOMMENDED_QUEST_ORDER)
        patcher = mock.patch.object(agenda, "quest_transit_level",
                                    lambda client: client.state.stats["combat"])
        patcher.start()
        self.addCleanup(patcher.stop)
        client.state.stats["combat"] = 50
        for name in ("clear_actions", "set_combat", "clear_target", "request_quests"):
            setattr(client, name, mock.AsyncMock())
        return client

    @staticmethod
    def done(client, *names):
        for name in names:
            client.state.quests[name] = QuestProgress(name, status="completed")

    def open(self, *names):
        for name in names:
            self.client.state.quests.pop(name, None)

    def begin(self, name, part):
        self.client.state.quests[name] = QuestProgress(
            name, status="incomplete", parts=[QuestPartProgress(part, status="active")])

    def actions(self, name):
        return [row["detail"] for row in self.client.decision_history if row["action"] == name]


class QuestChoiceTests(AgendaFixture):
    def test_started_quests_come_first_then_the_recommended_order(self):
        first, second = RECOMMENDED_QUEST_ORDER[2:4]
        self.open(first, second)
        self.assertEqual(self.agenda.choose(self.client).quest, first)
        part = next(iter(POLICIES[second].parts))
        self.begin(second, part)
        choice = self.agenda.choose(self.client)
        self.assertEqual((choice.kind, choice.quest), (agenda.QUEST, second))
        self.assertIn("started", choice.why)
        self.assertIn(part, choice.label)

    def test_a_quest_above_her_waits_until_she_is_near(self):
        wanted = quest_level(MUSHROOM)
        self.open(MUSHROOM)
        self.client.state.stats["combat"] = wanted - agenda.NEAR_LEVELS - 1
        self.assertNotEqual(getattr(self.agenda.choose(self.client), "quest", ""), MUSHROOM)
        self.assertIn(f"wants about level {wanted}", self.agenda.postponed[MUSHROOM])
        # Said once, not on every look.
        self.agenda.choose(self.client)
        self.assertEqual(len(self.actions("quest-postponed")), 1)
        self.client.state.stats["combat"] += 1
        self.assertEqual(self.agenda.choose(self.client).quest, MUSHROOM)
        self.assertEqual(self.agenda.postponed, {})

    def test_a_harder_step_has_its_own_level(self):
        policy = POLICIES["Portal of Llwyfen"]
        levels = {name: quest_level(policy.name, part) for name, part in policy.parts.items()}
        self.assertGreater(max(levels.values()), quest_level(policy.name))
        self.assertEqual(set(SUGGESTED_LEVELS), set(RECOMMENDED_QUEST_ORDER))

    def test_one_failure_never_holds_up_another_quest(self):
        first, second = RECOMMENDED_QUEST_ORDER[2:4]
        self.open(first, second)
        self.agenda.finish(self.client, self.agenda.choose(self.client), agenda.FAILED, "shop shut")
        self.assertEqual(self.agenda.choose(self.client).quest, second)
        self.assertIn("shop shut", self.agenda.postponed[first])

    def test_an_unreachable_step_says_where_there_is_no_way(self):
        self.open(MUSHROOM)
        path = agenda.quest_maps(self.client, MUSHROOM)[0]
        self.closed.add(path)
        self.assertNotEqual(getattr(self.agenda.choose(self.client), "quest", ""), MUSHROOM)
        self.assertEqual(self.agenda.postponed[MUSHROOM],
                         f"no way to {path} with the keys she has")

    def test_a_step_that_needs_another_quest_waits_for_it(self):
        name, part_name, part = next(
            (policy.name, key, part) for policy in POLICIES.values()
            for key, part in policy.parts.items() if part.action.kind == "dependency")
        other = part.action.item
        self.begin(name, part_name)
        self.open(other)
        self.closed.update(agenda.quest_maps(self.client, other))
        self.agenda.choose(self.client)
        self.assertEqual(self.agenda.postponed[name], f"needs {other} first")
        # The other quest is done and its item gone: said, not tried forever.
        self.done(self.client, other)
        self.agenda.choose(self.client)
        self.assertIn("not in her bags", self.agenda.postponed[name])

    def test_a_place_with_no_way_home_takes_a_ready_rod_and_the_whole_quest(self):
        self.open(MUSHROOM)
        self.assertFalse(self.agenda.choose(self.client).one_way)
        self.one_way.add(agenda.quest_maps(self.client, MUSHROOM)[0])
        for carried, goes in (([], False), ([WAND], False), ([WAND, ROD], True)):
            with mock.patch.object(navigation.FarmTask, "emergency_recall_candidates",
                                   return_value=carried):
                choice = self.agenda.choose(self.client)
            self.assertEqual(bool(choice and choice.quest == MUSHROOM and choice.one_way), goes)
            self.assertEqual("no way to walk home" in self.agenda.postponed.get(MUSHROOM, ""),
                             not goes)

    def test_she_waits_for_the_way_home_to_be_worked_out(self):
        self.open(MUSHROOM)
        with mock.patch.object(planner.Answers, "ask", lambda *args: (False, None)):
            self.assertIsNone(self.agenda.choose(self.client))
        self.assertIn("come back from", self.agenda.why)
        self.agenda.choose(self.client)
        self.assertEqual(self.agenda.why, "")


def lanes():
    """/home leads west to /den and east, past two doors in a row, to
    /vault. The west door's key is on /den, the inner one's in /cell, past
    the west door. A back way needs one key a stronger monster holds."""
    graph = WorldGraph()

    def lane(path, width, *edges, **locks):
        item = navigation.MapNode(path, width=width, height=1)
        item.terrain = {(x, 0): 1 for x in range(width)}
        for x, destination in edges:
            item.edges.append(navigation.MapEdge(path, destination, x, 0, 0, 0))
        for lock, x in locks.items():
            item.locks[(x, 0)] = requirements.requires(requirements.Item(lock))
        graph.nodes[path] = item

    lane("/home", 9, (0, "/den"), (6, "/cell"), (8, "/vault"), outer=5, inner=7)
    lane("/den", 4)
    lane("/cell", 4)
    lane("/vault", 4)
    graph.key_carriers = {
        "outer": [navigation.KeyCarrier("/den", 2, 0, "Den Mother", 20, "outer key")],
        "inner": [navigation.KeyCarrier("/cell", 2, 0, "Jailer", 25, "inner key")],
        "spare": [navigation.KeyCarrier("/den", 3, 0, "Den Rat", 5, "spare key")]}
    return graph


class QuestKeyTests(AgendaFixture):
    START = ("/home", (2, 0))

    def next(self, access=(), level=50):
        graph = lanes()
        return quest_keys.next_key(graph, self.START, frozenset(access),
                                   (("/vault", 2, 0),), level)

    def test_keys_behind_each_other_are_fetched_in_order(self):
        carrier, lock = self.next()
        self.assertEqual((carrier.monster_name, lock), ("Den Mother", "outer"))
        carrier, lock = self.next({"outer"})
        self.assertEqual((carrier.monster_name, lock), ("Jailer", "inner"))

    def test_no_key_is_fetched_when_one_of_them_is_too_strong(self):
        self.assertIsNone(self.next(level=24))

    def test_a_carrier_her_defence_rates_too_strong_is_no_way(self):
        graph = lanes()
        graph.map_monster_levels["/cell"] = {"jailer": 60}
        ask = (graph, self.START, frozenset(), (("/vault", 2, 0),))
        self.assertIsNone(quest_keys.next_key(*ask, 50))
        self.assertIsNotNone(quest_keys.next_key(*ask, 60))

    def test_a_carrier_shut_in_a_room_of_a_reachable_map_waits(self):
        graph = lanes()
        graph.nodes["/den"].locks[(1, 0)] = requirements.requires(
            requirements.Item("never"))
        self.assertIsNone(quest_keys.next_key(
            graph, self.START, frozenset(), (("/vault", 2, 0),), 50))

    def test_a_room_shut_off_on_a_reachable_map_is_no_way_there(self):
        """Live, she chose a quest whose prisoner sat behind a locked door on
        a map she could reach."""
        graph, never = lanes(), requirements.requires(requirements.Item("outer"))
        graph.nodes["/den"] = navigation.MapNode("/den", width=9, height=1)
        graph.nodes["/den"].terrain = {(x, 0): 1 for x in range(9)}
        graph.nodes["/den"].locks[(4, 0)] = never
        near, far = ("/den", 1, 0), ("/den", 8, 0)
        self.assertEqual(quest_keys.shut_places(
            graph, self.START, frozenset(), (near, far, ("/vault", 2, 0))), {far})
        # With its key it is open, so that is the key to fetch.
        self.assertEqual(quest_keys.shut_places(
            graph, self.START, frozenset({"outer"}), (near, far)), frozenset())
        self.assertEqual(quest_keys.next_key(
            graph, self.START, frozenset(), (far,), 50)[1], "outer")

    def test_a_quest_in_a_shut_off_room_waits(self):
        self.open(MUSHROOM)
        place = agenda.quest_places(self.client, MUSHROOM)[0]

        def ask(fn, *args):
            if fn is quest_keys.shut_places:
                self.assertIn(place, args[-1])
                return True, frozenset({place})
            if fn is hunts.doors:
                return True, ()
            return True, (None if fn is quest_keys.next_key else
                          frozenset(self.graph.nodes))

        self.agenda.answers.ask = ask
        choice = self.agenda.choose(self.client)
        self.assertNotEqual(getattr(choice, "quest", ""), MUSHROOM)
        self.assertTrue(self.agenda.postponed[MUSHROOM].startswith(agenda.NO_WAY))

    def test_a_door_that_asks_for_a_name_knows_its_carrier(self):
        """The world graph lists a carrier under its key's name too, and
        only for doors that exist."""
        from .test_bot import built_graph
        carriers = built_graph().key_carriers
        named = [lock for lock in carriers if lock.startswith("name:")]
        self.assertTrue(named)
        for lock in named:
            self.assertTrue(all(lock == f"name:{carrier.key_name}"
                                for carrier in carriers[lock]))

    def shut(self):
        self.open(MUSHROOM)
        self.closed.add(agenda.quest_maps(self.client, MUSHROOM)[0])
        self.graph.nodes["/den"] = node("/den")
        self.client.state.route_map_visits["/den"] = (1.0, time.time())
        carrier = navigation.KeyCarrier("/den", 2, 0, "Den Mother", 20, "outer key")
        self.answer = (True, (carrier, "outer"))
        self.asked = []

        def ask(fn, *args):
            if fn is hunts.doors:
                return True, ()
            if fn is not quest_keys.next_key:
                return True, frozenset(self.graph.nodes) - self.one_way
            self.asked.append(args)
            return self.answer

        self.agenda.answers.ask = ask
        return carrier

    def test_she_fetches_the_key_a_quest_needs_and_says_so(self):
        carrier = self.shut()
        choice = self.agenda.choose(self.client)
        self.assertEqual((choice.kind, choice.carrier, choice.lock_id),
                         (agenda.KEY, carrier, "outer"))
        self.assertIn(MUSHROOM, choice.why)
        self.assertEqual(self.asked[-1][2:], (
            tuple(place for place in agenda.quest_places(self.client, MUSHROOM)
                  if place[0] in self.closed), 50))
        # A failed hunt waits as any trip does, and holds up nothing else.
        self.agenda.finish(self.client, choice, agenda.FAILED, "no key after 30 minutes")
        self.assertIsNone(self.agenda.choose(self.client))
        self.assertIn("no key after 30 minutes", self.agenda.why)
        # Fetched: the map she fetched it on is not a place she explored.
        self.agenda.finish(self.client, choice, agenda.DONE)
        self.assertEqual(self.client.state.outing_tries, {})

    def test_a_carrier_with_no_way_home_takes_a_ready_rod(self):
        self.shut()
        self.one_way.add("/den")
        self.assertIsNone(self.agenda.choose(self.client))
        self.assertIn("ready rod", self.agenda.why)
        with mock.patch.object(navigation.FarmTask, "emergency_recall_candidates",
                               return_value=[ROD]):
            self.assertEqual(self.agenda.choose(self.client).kind, agenda.KEY)

    def test_a_key_among_creatures_she_steps_away_from_waits(self):
        self.shut()
        self.graph.map_monster_levels["/den"] = {"ash brute": 68}
        self.assertIsNone(self.agenda.choose(self.client))
        self.assertIn("steps away from", self.agenda.why)
        self.graph.map_monster_levels["/den"] = {"ash brute": 67}
        self.assertEqual(self.agenda.choose(self.client).kind, agenda.KEY)

    def test_a_farms_failed_hunt_or_a_closed_map_waits(self):
        self.shut()
        # One that food or recovery cut short costs no wait.
        self.client.record_action(
            "key-hunt-start", "outer from Den Mother (level 20) on /den 2,0")
        self.assertEqual(self.agenda.choose(self.client).kind, agenda.KEY)
        self.client.record_action("key-hunt-failed", "outer from Den Mother on /den: no key")
        self.assertIsNone(self.agenda.choose(self.client))
        self.assertIn("hunted lately", self.agenda.why)
        self.client.decision_history.clear()
        self.client.state.farm_zone_quarantine["/den"] = time.time() + 60
        self.assertIsNone(self.agenda.choose(self.client))
        self.assertIn("stays off /den", self.agenda.why)

    def test_no_key_is_chosen_while_she_does_not_farm(self):
        self.shut()
        self.assertIsNone(self.agenda.choose(self.client, farming=False))
        self.assertEqual(self.asked, [])

    def test_a_lock_that_asks_for_a_name_is_told_from_a_longer_one(self):
        self.client.record_action(
            "key-hunt-failed", "name:brass key ring from Jailer on /cell: no key")
        now = time.time()
        self.assertGreater(navigation.key_hunt_retry_at(self.client, "name:brass key ring"), now)
        self.assertLess(navigation.key_hunt_retry_at(self.client, "name:brass key"), now)
        for action, detail in (
                ("key-hunt-start", "name:brass key from Den Mother (level 20) on /den 2,0"),
                ("key-hunt-failed", "name:brass key from Den Mother on /den: no key"),
                ("key-hunt-dropped", "name:brass key from Den Mother on /den: handover"),
                ("key-hunt-done", "name:brass key from Den Mother on /den"),
                # As older versions wrote it.
                ("key-hunt-failed", "outer Den Mother on /den: no key")):
            found = DashboardState.KEY_HUNT_RECORDS[action].match(detail)
            self.assertEqual((found["lock"], found["carrier"], found["map"]),
                             ("outer" if detail[0] == "o" else "name:brass key",
                              "Den Mother", "/den"))

    def test_an_undecided_plan_starts_nothing_else(self):
        self.shut()
        # Not even a due exploring trip.
        self.graph.nodes["/valley/mill"] = node("/valley/mill")
        self.answer = (False, None)
        self.assertIsNone(self.agenda.choose(self.client))
        self.assertIn("working out which keys", self.agenda.why)


class WayHomeTests(unittest.TestCase):
    @staticmethod
    def graph(back):
        """/home drops into /pit; a way ``back`` leads out of it."""
        graph = WorldGraph()
        for path, edges in (("/home", [("/pit", 3)]), ("/pit", [("/home", 3)] if back else [])):
            item = navigation.MapNode(path, width=4, height=1)
            item.terrain = {(x, 0): 1 for x in range(4)}
            item.edges = [navigation.MapEdge(path, to, x, 0, 0, 0) for to, x in edges]
            graph.nodes[path] = item
        return graph

    def test_a_drop_with_no_way_out(self):
        home = ("/home", (1, 0))
        self.assertEqual(agenda.round_trip_maps(self.graph(True), home, frozenset()),
                         {"/home", "/pit"})
        self.assertEqual(agenda.round_trip_maps(self.graph(False), home, frozenset()), {"/home"})

    def test_answers_are_kept_and_a_failed_one_is_asked_again(self):
        jobs = []

        def submit(*args, **kwargs):
            jobs.append(Future())
            return jobs[-1]

        answers = planner.Answers(self.graph(True))
        with mock.patch.object(planner, "submit", submit):
            self.assertEqual(answers.ask(max, 1), (False, None))
            self.assertEqual(answers.ask(max, 1), (False, None))
            jobs[0].set_exception(RuntimeError("worker died"))
            self.assertEqual(answers.ask(max, 1), (True, None))
            self.assertEqual(answers.ask(max, 1), (False, None))
            jobs[1].set_result(7)
            self.assertEqual(answers.ask(max, 1), (True, 7))
            self.assertEqual(answers.ask(max, 1), (True, 7))
            self.assertEqual(len(jobs), 2)
            # One that never answers is given up, and asked again.
            self.assertEqual(answers.ask(max, 2), (False, None))
            answers.MAX_PENDING_SECONDS = -1.0
            with mock.patch.object(planner, "unstick", return_value="") as unstick:
                self.assertEqual(answers.ask(max, 2), (True, None))
            unstick.assert_called_once()
            self.assertTrue(jobs[2].cancelled())
            answers.MAX_PENDING_SECONDS = 300.0
            self.assertEqual(answers.ask(max, 2), (False, None))
        self.assertEqual(len(jobs), 4)

    def test_the_search_is_the_same_wherever_she_stands_in_a_room(self):
        asked = []
        chooser = agenda.Agenda(self.graph(True))
        chooser.answers.ask = lambda fn, *args: asked.append(args) or (False, None)
        client = SimpleNamespace(state=SimpleNamespace(quests_loaded=True))
        for square in ((1, 0), (2, 0)):
            with mock.patch.object(navigation, "route_death_origin",
                                   lambda *args: ("/home", square, (0, 0), False)), \
                    mock.patch.object(navigation, "_reachable_from",
                                      lambda *args: frozenset({"/home"})), \
                    mock.patch.object(agenda.unlocks, "unlock_state",
                                      lambda *args: SimpleNamespace(access=frozenset())):
                self.assertIsNone(chooser.choose(client))
        self.assertEqual(len(set(asked)), 1)


class TriesTests(AgendaFixture):
    def choice(self, name=MUSHROOM):
        self.open(name)
        return agenda.Choice(agenda.QUEST, f"quest:{name}", name, "", quest=name)

    def wait(self, key):
        return self.client.state.outing_tries[key]["until"] - time.time()

    def test_waits_double_to_a_cap(self):
        for ended, (first, most) in ((agenda.DANGER, agenda.DANGER_WAIT_SECONDS),
                                     (agenda.FAILED, agenda.FAILURE_WAIT_SECONDS)):
            choice = self.choice()
            self.client.set_outing_tries({})
            waits = []
            for _ in range(9):
                self.agenda.finish(self.client, choice, ended, "why")
                waits.append(self.wait(choice.key))
            self.assertAlmostEqual(waits[0], first, delta=5)
            self.assertAlmostEqual(waits[1], 2 * first, delta=5)
            self.assertAlmostEqual(waits[-1], most, delta=5)

    def test_a_wait_outlasts_a_restart_and_a_success_clears_it(self):
        choice = self.choice()
        self.agenda.finish(self.client, choice, agenda.DANGER, "death during the trip")
        again = self.new_client()
        self.assertEqual(again.state.outing_tries, self.client.state.outing_tries)
        self.assertIn("death during the trip",
                      agenda.Agenda(self.graph).waits(again, choice.key, time.time()))
        self.agenda.finish(again, choice, agenda.DONE)
        self.assertNotIn(choice.key, again.state.outing_tries)

    def test_a_finished_part_ends_the_wait_of_the_one_before(self):
        """Live, on 2026-12-23, she handed in the letter on a trip that ran
        out of time, and the talk that came next waited 16 hours."""
        key = f"quest:{MUSHROOM}"
        choice = agenda.Choice(agenda.QUEST, key, "", "", quest=MUSHROOM, part="The Search")
        self.begin(MUSHROOM, "The Search")
        for _ in range(3):
            self.agenda.finish(self.client, choice, agenda.FAILED, "it took over 90 minutes")
        self.assertTrue(self.agenda.waits(self.client, key, time.time()))
        self.begin(MUSHROOM, "The Demon")
        self.assertIn("at once", self.agenda.finish(
            self.client, choice, agenda.FAILED, "it took over 90 minutes"))
        self.assertEqual(self.agenda.waits(self.client, key, time.time()), "")
        # The new part counts its own failures.
        choice = agenda.Choice(agenda.QUEST, key, "", "", quest=MUSHROOM, part="The Demon")
        self.agenda.finish(self.client, choice, agenda.FAILED, "no way")
        self.assertEqual(self.client.state.outing_tries[key]["fails"], 1)
        self.assertTrue(self.agenda.waits(self.client, key, time.time()))
        # It is kept across a restart.
        self.assertEqual(self.new_client().state.outing_tries[key]["part"], "The Demon")
        # A death counts for the part she had come to, not the one she set out for.
        self.agenda.finish(self.client, agenda.Choice(
            agenda.QUEST, key, "", "", quest=MUSHROOM, part="The Search"),
            agenda.DANGER, "death")
        self.assertTrue(self.agenda.waits(self.client, key, time.time()))
        # And she still rests first.
        self.begin(MUSHROOM, "The Search")
        self.client.state.stats["hp"] = 60
        self.assertIn("rests", self.agenda.waits(self.client, key, time.time()))

    def test_growing_stronger_ends_a_wait_early(self):
        choice = self.choice()
        self.agenda.finish(self.client, choice, agenda.DANGER, "death")
        self.client.state.stats["combat"] += agenda.STRONGER_LEVELS - 1
        self.assertTrue(self.agenda.waits(self.client, choice.key, time.time()))
        self.client.state.stats["combat"] += 1
        self.assertEqual(self.agenda.waits(self.client, choice.key, time.time()), "")

    def test_growing_stronger_opens_no_way_that_is_shut(self):
        # Live, on 2026-12-25, two levels sent her to a locked laboratory
        # again before its wait was over.
        choice = self.choice()
        self.agenda.finish(self.client, choice, agenda.FAILED, "no component route")
        self.client.state.stats["combat"] += 10
        self.assertTrue(self.agenda.waits(self.client, choice.key, time.time()))
        # A record from before, with her level in it, waits too.
        row = self.client.state.outing_tries[choice.key]
        self.client.set_outing_tries({choice.key: {**row, "level": 50}})
        self.assertTrue(self.agenda.waits(self.client, choice.key, time.time()))
        # Nor does it after a death there: the last end counts.
        self.agenda.finish(self.client, choice, agenda.DANGER, "death")
        self.agenda.finish(self.client, choice, agenda.FAILED, "no component route")
        self.client.state.stats["combat"] += 10
        self.assertTrue(self.agenda.waits(self.client, choice.key, time.time()))

    def test_every_death_asks_for_more_levels_to_end_a_wait_early(self):
        choice = self.choice()
        for _ in range(3):
            self.agenda.finish(self.client, choice, agenda.DANGER, "death")
        self.client.state.stats["combat"] += 3 * agenda.STRONGER_LEVELS - 1
        self.assertIn("tries again after",
                      self.agenda.waits(self.client, choice.key, time.time()))
        self.client.state.stats["combat"] += 1
        self.assertEqual(self.agenda.waits(self.client, choice.key, time.time()), "")

    def test_after_a_death_she_starts_rested(self):
        choice = self.choice()
        self.agenda.finish(self.client, choice, agenda.DANGER, "death")
        later = time.time() + agenda.DANGER_WAIT_SECONDS[0] + 1
        self.client.state.stats["hp"] = 60
        self.assertIn("rests", self.agenda.waits(self.client, choice.key, later))
        self.client.state.stats["hp"] = 100
        self.assertEqual(self.agenda.waits(self.client, choice.key, later), "")

    def test_the_next_try_goes_round_the_map_she_died_on(self):
        choice = self.choice()
        goal = agenda.quest_maps(self.client, MUSHROOM)[0]
        for path, hazard in (("/valley/pass", True), (goal, False)):
            self.client.state.map.path = path
            self.client.record_action("death", "")
            self.agenda.finish(self.client, choice, agenda.DANGER, "death")
            self.assertEqual(path in self.client.state.route_hazards, hazard)

    def test_a_recall_marks_where_it_was_not_an_old_death(self):
        self.client.state.map.path = "/valley/farm"
        self.client.record_action("death", "")
        started = time.time()
        self.client.decision_history[-1]["time"] = started - 5 * 24 * 3600
        self.agenda.finish(self.client, self.choice(), agenda.DANGER, "recall", since=started)
        self.assertEqual(self.client.state.route_hazards, {})
        self.client.state.map.path = "/valley/pass"
        self.client.record_action("emergency-recall", "via rod")
        self.agenda.finish(self.client, self.choice(), agenda.DANGER, "recall", since=started)
        self.assertEqual(set(self.client.state.route_hazards), {"/valley/pass"})

    def test_a_lock_trials_recall_ends_the_trip_too(self):
        started = time.time()
        self.client.state.map.path = "/valley/pass"
        self.client.record_action("lock-trial-recall", "lever: readied rod of recall")
        self.assertEqual(trip_failure(self.client, started), "")
        self.client.record_action("lock-trial-recall", "lever: rod of recall")
        self.assertEqual(trip_failure(self.client, started),
                         "lock-trial-recall during the trip")
        self.agenda.finish(self.client, self.choice(), agenda.DANGER, "recall", since=started)
        self.assertEqual(set(self.client.state.route_hazards), {"/valley/pass"})

    def test_seen_maps_never_push_out_a_wait(self):
        now = time.time()
        choice = self.choice()
        self.agenda.finish(self.client, choice, agenda.DANGER, "death", now=now)
        for number in range(agenda.MAX_TRIES + 20):
            self.agenda.finish(self.client, agenda.Choice(
                agenda.EXPLORE, f"map:/new/{number}", "", "", maps=(f"/new/{number}",)),
                agenda.DONE, now=now)
        self.assertEqual(len(self.client.state.outing_tries), agenda.MAX_TRIES)
        self.assertIn("death", self.agenda.waits(self.client, choice.key, now))
        self.assertTrue(self.agenda.waits(self.client, agenda.EXPLORE, now))

    def test_a_damaged_record_is_dropped_at_login(self):
        rows = {"good": {"until": 1.0, "level": 5, "deaths": 1}, "plain": {"until": 1.0},
                "level": {"until": 1.0, "level": "x"}, "count": {"until": 1.0, "fails": "2"}}
        self.client.set_outing_tries(rows)
        self.assertEqual(set(self.new_client().state.outing_tries), {"good", "plain"})


class ExploreChoiceTests(AgendaFixture):
    def add(self, *nodes):
        for item in nodes:
            self.graph.nodes[item.path] = item

    def test_a_new_region_then_something_to_read_then_the_nearest(self):
        self.add(node("/valley/mill", "/valley/barn"), node("/valley/barn", "/coast/pier"),
                 node("/coast/pier", region="coast"))
        self.assertEqual(self.agenda.choose(self.client).maps[0], "/coast/pier")
        self.client.state.route_map_visits["/coast/pier"] = (1.0, time.time())
        self.graph.dialogue_npcs = [("/valley/barn", 1, 1, "Hob", "/hob.xml")]
        fresh = agenda.Agenda(self.graph)
        with mock.patch.object(curiosity, "plain_dialogs", return_value=frozenset({"hello"})):
            choice = fresh.choose(self.client)
        self.assertEqual((choice.maps[0], choice.why),
                         ("/valley/barn", "someone to talk to or something to read there"))
        self.graph.dialogue_npcs = []
        choice = agenda.Agenda(self.graph).choose(self.client)
        # With its unseen neighbour in the same trip.
        self.assertEqual(choice.maps, ("/valley/mill", "/valley/barn"))
        self.assertEqual(choice.kind, agenda.EXPLORE)

    def isle(self):
        self.add(node("/isle/north", region="isle", name="Ash Isle"),
                 node("/isle/south", region="isle", name="Ash Isle"),
                 node("/isle/west", region="isle", name="Ash Isle"),
                 node("/valley/mill"))
        # A region she has been to.
        self.client.state.route_map_visits["/isle/west"] = (1.0, time.time())

    def end(self, *maps, at="", ended=agenda.DANGER):
        """End a trip to ``maps``, in danger at ``at``; its new wait."""
        started, before = time.time(), dict(self.client.state.outing_tries)
        if at:
            self.client.state.map.path = at
            self.client.record_action("emergency-recall", "via rod")
            self.client.state.map.path = HOME
        self.agenda.finish(self.client, agenda.Choice(
            agenda.EXPLORE, f"map:{maps[0]}", "", "", maps=maps), ended, "why", since=started)
        row, = (row for key, row in self.client.state.outing_tries.items()
                if row != before.get(key) and key != agenda.EXPLORE)
        return row["until"] - time.time()

    def next_maps(self, now):
        choice = agenda.Agenda(self.graph).choose(self.client, now=now)
        return choice.maps if choice else ()

    def test_a_dangerous_place_waits_as_a_whole(self):
        # Live, on 2026-12-25 and 26: an emergency recall on one map of an
        # island, then a death on the next one she chose.
        self.isle()
        first, _ = agenda.DANGER_WAIT_SECONDS
        now = time.time()
        self.assertAlmostEqual(self.end("/isle/north", at="/isle/south"),
                               first, delta=5)
        self.assertEqual(self.next_maps(now + first - 60), ("/valley/mill",))
        self.closed.add("/valley/mill")
        self.assertEqual(self.next_maps(now + first - 60), ())
        self.assertEqual(self.next_maps(now + first + 60), ("/isle/north",))
        # The next danger there, on whichever map, waits twice as long.
        self.assertAlmostEqual(self.end("/isle/south", at="/isle/south"),
                               2 * first, delta=5)
        self.assertEqual(self.next_maps(now + first + 60), ())

    def test_after_danger_she_goes_only_to_maps_not_above_her(self):
        # Live: the island was two levels above her, the day after too.
        self.isle()
        self.closed.add("/valley/mill")
        for path in ("/isle/north", "/isle/south"):
            self.graph.nodes[path].difficulty = 52
        self.assertEqual(self.next_maps(time.time()), ("/isle/north",))
        self.end("/isle/north", at="/isle/north")
        later = time.time() + agenda.DANGER_WAIT_SECONDS[0] + 60
        self.assertEqual(self.next_maps(later), ())
        self.client.state.stats["combat"] = 52
        self.assertEqual(self.next_maps(later), ("/isle/north",))

    def test_every_danger_in_a_place_asks_for_more_levels(self):
        self.isle()
        self.closed.add("/valley/mill")
        for path in ("/isle/north", "/isle/south"):
            self.end(path, at=path)
        later = time.time() + agenda.FARM_STRETCH_SECONDS + 60
        self.client.state.stats["combat"] += 2 * agenda.STRONGER_LEVELS - 1
        self.assertEqual(self.next_maps(later), ())
        self.client.state.stats["combat"] += 1
        self.assertTrue(self.next_maps(later))

    def test_danger_on_the_way_does_not_close_the_place(self):
        self.isle()
        self.closed.add("/valley/mill")
        first, _ = agenda.DANGER_WAIT_SECONDS
        self.end("/isle/north", at="/valley/farm")
        later = time.time() + agenda.FARM_STRETCH_SECONDS + 60
        self.assertEqual(self.next_maps(later), ("/isle/south",))
        # Nor does it count for the next danger in the place itself, on
        # whichever map.
        self.assertAlmostEqual(self.end("/isle/north", at="/isle/north"), first, delta=5)
        self.assertEqual(self.next_maps(later), ())
        # And danger on the way hides none in the place: that still counts.
        self.end("/isle/north", at="/valley/farm")
        self.assertEqual(self.next_maps(later), ())
        self.assertAlmostEqual(self.end("/isle/north", at="/isle/north"), 2 * first, delta=5)

    def test_a_danger_is_forgotten_without_another_trip(self):
        self.isle()
        self.closed.add("/valley/mill")
        for path in ("/isle/north", "/isle/south"):
            self.graph.nodes[path].difficulty = 52
        self.end("/isle/north")     # where in the place is not known
        over = time.time() + agenda.DANGER_WAIT_SECONDS[0] + agenda.FORGET_SECONDS
        self.assertEqual(self.next_maps(over - 60), ())
        self.assertEqual(self.next_maps(over + 60), ("/isle/north",))

    def test_danger_at_a_trips_second_map_closes_that_ones_place(self):
        self.isle()
        self.end("/valley/mill", "/isle/north", at="/isle/north")
        later = time.time() + agenda.FARM_STRETCH_SECONDS + 60
        self.assertEqual(self.next_maps(later), ("/valley/mill",))
        self.closed.add("/valley/mill")
        self.assertEqual(self.next_maps(later), ())

    def test_only_danger_closes_a_place_and_a_success_does_not_open_it(self):
        self.isle()
        self.closed.add("/valley/mill")
        for path in ("/isle/north", "/isle/south"):
            self.graph.nodes[path].difficulty = 52
        self.end("/isle/north", at="/isle/north")
        self.client.state.stats["combat"] = 52
        later = time.time() + agenda.DANGER_WAIT_SECONDS[0] + 60
        self.end("/isle/north", ended=agenda.FAILED)
        self.client.state.outing_tries["map:/isle/north"]["until"] = later + 60
        self.assertEqual(self.next_maps(later), ("/isle/south",))
        self.end("/isle/north", ended=agenda.DONE)
        self.client.state.stats["combat"] = 51
        self.assertEqual(self.next_maps(later), ())

    def test_danger_kept_with_a_map_counts_for_its_place_after_a_restart(self):
        # As v1.252.0 kept it.
        self.isle()
        self.closed.add("/valley/mill")
        first, _ = agenda.DANGER_WAIT_SECONDS
        now = time.time()
        self.client.set_outing_tries({f"map:/isle/{name}": {
            "deaths": 1, "until": now + first, "level": 50, "why": "death"}
            for name in ("north", "west")})
        self.assertEqual(self.next_maps(now), ())
        self.assertAlmostEqual(self.end("/isle/south", at="/isle/south"), 4 * first, delta=5)
        self.client = self.new_client()
        self.assertEqual(self.client.state.outing_tries["place:/isle/south"]["deaths"], 3)
        self.assertFalse([key for key in self.client.state.outing_tries
                          if key.startswith("map:")])

    def test_a_name_that_covers_a_whole_island_is_no_place(self):
        self.isle()
        self.closed.add("/valley/mill")
        with mock.patch.object(navigation, "AREA_HAZARD_MAX_MAPS", 2):
            self.end("/isle/north", at="/isle/north")
            later = time.time() + agenda.FARM_STRETCH_SECONDS + 60
            self.assertEqual(self.next_maps(later), ("/isle/south",))

    def test_a_place_she_has_heard_out_is_nothing_to_read(self):
        # Live, 2026-12-23: "something to read there", then 0 stops.
        self.add(node("/valley/mill", "/valley/barn"), node("/valley/barn"))
        self.graph.dialogue_npcs = [("/valley/barn", 1, 1, "Hob", "/hob.xml")]
        heard: set[str] = set()
        with mock.patch.object(curiosity, "plain_dialogs", return_value=frozenset({"hello"})), \
                mock.patch.object(curiosity, "_known", side_effect=lambda *_, **__: heard):
            choice = agenda.Agenda(self.graph).choose(self.client)
            self.assertEqual((choice.maps[0], choice.why),
                             ("/valley/barn", "someone to talk to or something to read there"))
            heard.add("npc:/valley/barn:hob")
            choice = agenda.Agenda(self.graph).choose(self.client)
        # Still explored, as the nearest she has not seen.
        self.assertEqual((choice.maps[0], choice.why),
                         ("/valley/mill", "the nearest map she has not seen"))

    def test_she_never_explores_what_is_too_strong_or_barred(self):
        strong = 50 + agenda.NEAR_LEVELS + 1
        self.add(node("/valley/peak", difficulty=strong), node("/valley/arena", pvp=True),
                 node("/valley/apartments/nook"), node("/valley/lair"), node("/valley/shut"))
        self.graph.named_spawns["/valley/lair"] = [SimpleNamespace(level=strong, peaceful=False)]
        self.closed.add("/valley/shut")
        self.assertIsNone(self.agenda.choose(self.client))
        self.assertIn("no unseen map", self.agenda.why)
        # Peaceful residents, however strong, keep nobody out.
        self.graph.named_spawns["/valley/lair"][0].peaceful = True
        self.assertEqual(self.agenda.choose(self.client).maps, ("/valley/lair",))

    def test_she_farms_a_stretch_between_trips_and_remembers_what_she_saw(self):
        self.add(node("/valley/mill"))
        now = time.time()
        choice = self.agenda.choose(self.client, now=now)
        self.agenda.finish(self.client, choice, agenda.DONE, now=now)
        self.assertIsNone(self.agenda.choose(self.client, now=now + 60))
        self.assertIn("explores after", self.agenda.why)
        later = now + agenda.FARM_STRETCH_SECONDS + 1
        following = self.agenda.choose(self.client, now=later)
        self.assertTrue(following is None or not set(following.maps) & set(choice.maps))

    def test_she_explores_a_place_with_no_way_home_only_with_a_rod(self):
        self.add(node("/valley/mill"))
        self.one_way.add("/valley/mill")
        self.assertIsNone(self.agenda.choose(self.client))
        with mock.patch.object(navigation.FarmTask, "emergency_recall_candidates",
                               return_value=[ROD]):
            self.assertEqual(self.agenda.choose(self.client).maps, ("/valley/mill",))

    def test_an_open_quest_goes_before_exploring(self):
        self.add(node("/valley/mill"))
        self.open(MUSHROOM)
        self.assertEqual(self.agenda.choose(self.client).kind, agenda.QUEST)


def door(name="red wyrm", x=9, level=52):
    return hunts.Door(name, level, 600, ("/isle/nest", x, 9), "/valley/mill", (4, 3), (3, 3),
                      "/isle/shore", (5, 10), (4, 10), (5, 10), (12, 10), 1, 0)


class HuntChoiceTests(AgendaFixture):
    """A dragon shot from a doorway (hunts.py) takes turns with exploring."""

    def setUp(self):
        super().setUp()
        for name in ("/valley/mill", "/isle/shore"):
            self.graph.nodes[name] = node(name)
        self.client.state.route_map_visits["/isle/shore"] = (1.0, time.time())
        self.client.state.stats.update(speed=0.6, maxhp=900, hp=900)
        self.doors = (door(),)
        rod = mock.patch.object(navigation.FarmTask, "emergency_recall_candidates",
                                return_value=[ROD])
        rod.start()
        self.addCleanup(rod.stop)

    def test_hunts_and_exploring_take_turns(self):
        now, kinds = time.time(), []
        self.doors = (door(), door(x=20), door(x=30))
        for name in ("/valley/barn", "/valley/pond"):
            self.graph.nodes[name] = node(name)
        for _ in range(4):
            choice = self.agenda.choose(self.client, now=now)
            kinds.append(choice.kind)
            self.agenda.finish(self.client, choice, agenda.DONE, now=now)
            self.assertIsNone(self.agenda.choose(self.client, now=now + 60))
            now += agenda.FARM_STRETCH_SECONDS + 1
        self.assertEqual(kinds, [agenda.HUNT, agenda.EXPLORE] * 2)

    def test_one_hunted_waits_a_day_and_another_goes_first(self):
        now = time.time()
        first = self.agenda.choose(self.client, now=now)
        self.assertEqual((first.kind, first.key, first.maps),
                         (agenda.HUNT, "hunt:/isle/nest:9,9", ("/valley/mill", "/isle/shore")))
        self.agenda.finish(self.client, first, agenda.DONE, "killed it", now=now)
        self.assertEqual(self.client.state.outing_tries[first.key]["why"], "killed it")
        reach = frozenset(self.graph.nodes)
        self.assertIsNone(self.agenda._hunt(self.client, reach, (), now + 3600))
        self.assertIn("killed it", self.agenda.why)
        self.doors = (door(), door("blue wyrm", 20))
        later = now + hunts.AGAIN_SECONDS + 1
        self.assertIn("blue", self.agenda._hunt(self.client, reach, (), later).label)

    def test_a_danger_waits_as_any_and_marks_no_other_map(self):
        choice = self.agenda.choose(self.client)
        self.client.decision_history = [{"action": "emergency-recall", "map": "/isle/shore",
                                         "time": time.time(), "detail": "critical health"}]
        self.agenda.finish(self.client, choice, agenda.DANGER, "recall", since=time.time() - 60)
        row = self.client.state.outing_tries[choice.key]
        self.assertEqual(row["deaths"], 1)
        self.assertGreater(row["until"], time.time() + 5 * 3600)
        self.assertEqual(self.client.state.route_hazards, {})

    def test_what_keeps_her_from_a_hunt(self):
        reach = frozenset(self.graph.nodes)

        def why():
            self.agenda.why = ""
            self.assertIsNone(self.agenda._hunt(self.client, reach, (), time.time()))
            return self.agenda.why
        self.client.state.stats["speed"] = 0.15
        self.assertIn("too slow", why())
        self.client.state.stats["speed"] = 0.6
        self.client.state.farm_zone_quarantine["/isle/shore"] = time.time() + 60
        self.assertIn("stays off /isle/shore", why())
        self.client.state.farm_zone_quarantine.clear()
        with mock.patch.object(navigation.FarmTask, "emergency_recall_candidates",
                               return_value=[]):
            self.assertIn("no ready rod", why())
        # The record of the island walked in on keeps no hunt back.
        self.client.set_outing_tries({"place:/isle/nest": {
            "deaths": 5, "until": time.time() + 9e4, "level": 50, "why": "recall"}})
        self.assertIsNotNone(self.agenda._hunt(self.client, reach, (), time.time()))
        # Off the farm (no circuit) she goes on no hunt.
        choice = self.agenda.choose(self.client, farming=False)
        self.assertTrue(choice is None or choice.kind != agenda.HUNT)

    def test_not_worked_out_yet_is_no_no(self):
        ask = planner.Answers.ask
        with mock.patch.object(planner.Answers, "ask", lambda answers, fn, *args: (
                (False, None) if fn is hunts.doors else ask(answers, fn, *args))):
            self.assertIsNone(self.agenda.choose(self.client))
        self.assertTrue(self.agenda.undecided)


class Walk(BotTask):
    """A child whose end the test sets."""

    async def tick(self, client):
        pass


class OutingTests(AgendaFixture):
    def setUp(self):
        super().setUp()
        self.recall = mock.patch.object(
            autoplay_module.FarmTask, "emergency_recall_candidates", return_value=[ROD])
        self.recall.start()
        self.addCleanup(self.recall.stop)
        self.task = AutoplayTask(self.graph, target_level=115)
        self.task.status = TaskStatus.RUNNING
        self.task._intro_complete = True
        self.client.checkpoint_reconnect = mock.AsyncMock(return_value=True)
        self.client.state.stats["exp"] = 1

    def start(self):
        self.task._agenda_at = 0.0
        with mock.patch.object(QuestStepTask, "start", mock.AsyncMock()), \
                mock.patch.object(reading.ExploreTask, "start", mock.AsyncMock()):
            return asyncio.run(self.task._start_outing(self.client))

    def tick(self):
        with mock.patch.object(autoplay_module, "farming_unsafe_reason", return_value=""):
            asyncio.run(self.task.tick(self.client))

    def test_the_dashboard_says_what_and_why(self):
        self.open(MUSHROOM)
        self.assertTrue(self.start())
        self.assertEqual(self.task.phase, agenda.QUEST)
        self.assertIsInstance(self.task.child, QuestStepTask)
        self.assertIn(MUSHROOM, self.task.detail())
        self.assertIn("within her strength", self.task.detail())
        self.assertEqual(self.actions("autoplay-choice"), [self.task.detail()])

    def test_a_death_ends_the_trip_and_the_quest_waits(self):
        self.open(MUSHROOM)
        self.start()
        self.client.record_action("death", "")
        self.tick()
        self.assertIsNone(self.task.child)
        self.assertIsNone(self.task._outing)
        self.assertEqual(self.client.state.outing_tries[f"quest:{MUSHROOM}"]["deaths"], 1)
        self.assertFalse(self.start())
        self.assertEqual(len(self.actions("autoplay-trip-danger")), 1)

    def hurt(self, hp):
        """A readied rod in her pack, and a monster beside her that just hit
        her down to ``hp``."""
        rod = Item(77, item_type=c.TYPE_ROD, quality=80, condition=80, flags=c.ITEM_APPLIED,
                   name="iron rod of word of recall (lvl 17)")
        self.client.state.place_item(rod, self.client.state.player_tag)
        autoplay_module.FarmTask.emergency_recall_candidates.return_value = [rod]
        view = self.client.state.map
        view.path = "/valley/farm"
        view.tile(view.width // 2 + 1, view.height // 2).objects[3] = MapObject(
            3, 1, 0, 0, name="ghoul", target_id=100, target_hp=100)
        self.client.state.stats["hp"] = hp
        self.client.state.add_message(2, "ff0000", "ghoul hit you for 40 (-40) physical damage.")
        self.client.fire, self.client.move = mock.AsyncMock(), mock.AsyncMock()
        self.task.child.tick = mock.AsyncMock()

    def test_critical_health_on_a_trip_recalls_and_ends_it(self):
        # Live, on 2026-12-24, she died on a quest walk with a charged rod:
        # only the farm circuit and the recovery task ever recalled.
        self.open(MUSHROOM)
        self.start()
        self.client.state.savebed_map = HOME
        self.hurt(20)
        self.tick()
        self.client.fire.assert_awaited_once_with(0, 77)
        self.task.child.tick.assert_not_awaited()
        self.client.state.add_message(
            0, "ffffff", "You feel a force starting to build up inside you.")
        child = self.task.child
        with mock.patch.object(navigation.RecoveryTask, "_defend", mock.AsyncMock()) as defend, \
                mock.patch.object(self.task, "_start_recovery", mock.AsyncMock()) as other:
            self.tick()     # reads the server's answer
            self.assertEqual(len(self.actions("emergency-recall")), 1)
            # The trip ends as a danger at once; until she lands only the
            # defence acts, and nothing fires twice.
            self.task._start_temple_food = other
            self.task._needs_temple_food = lambda client: True
            for _ in range(3):
                self.tick()
            self.assertIsNone(self.task._outing)
            self.assertEqual(len(self.actions("autoplay-trip-danger")), 1)
            child.tick.assert_not_awaited()
            other.assert_not_awaited()
            self.assertGreaterEqual(defend.await_count, 3)
            self.client.fire.assert_awaited_once()
            self.client.state.map.path = HOME
            self.tick()
            other.assert_awaited()

    def test_she_has_landed_beside_her_bed_not_on_its_map(self):
        self.task.phase, self.task.child = "temple-food", Walk("food")
        state = self.client.state
        state.savebed_map, state.savebed_xy = HOME, (30, 30)
        self.hurt(20)
        self.tick()
        self.client.fire.assert_awaited_once()
        with mock.patch.object(navigation.RecoveryTask, "_defend", mock.AsyncMock()) as defend:
            # Over the seam onto the bed's map, far from the bed: still building.
            state.map.path, state.map.world_x, state.map.world_y = HOME, 2, 2
            self.tick()
            self.assertEqual(defend.await_count, 1)
            self.client.fire.assert_awaited_once()
            # Beside the bed, even with the fire never answered.
            state.map.world_x = state.map.world_y = 28
            self.tick()
            self.assertEqual(defend.await_count, 1)
            self.task.child.tick.assert_awaited_once()
            self.client.fire.assert_awaited_once()

    def test_a_key_hunts_fighter_and_the_guard_share_their_books(self):
        self.task.phase, self.task.child = "key", Walk("key")
        self.task.child.task = autoplay_module.FarmTask()
        state = self.client.state
        state.savebed_map, state.savebed_xy = "/valley/farm", (30, 30)
        self.hurt(90)
        # Hit beside her bed first, with no recall under way.
        state.map.world_x = state.map.world_y = 29
        self.tick()
        self.assertIs(self.task._recaller.guard, self.task.child.task)
        state.map.world_x = state.map.world_y = 2
        self.tick()
        self.assertIs(self.task._recaller.guard, self.task.child.task)

    def test_a_recall_left_from_an_older_trip_never_fires_on_the_next(self):
        self.open(MUSHROOM)
        self.start()
        self.hurt(20)
        self.client.state.stats["action_time"] = 5.0
        self.tick()     # waits for her action timer
        self.assertTrue(self.task._recaller.guard._emergency_recall_apply_at)
        self.client.record_action("death", "")
        self.tick()
        self.client.state.outing_tries.clear()
        self.client.state.stats.update(hp=100, action_time=0)
        self.client.state.messages.clear()
        self.assertTrue(self.start())
        self.task.child.tick = mock.AsyncMock()
        self.tick()
        self.client.fire.assert_not_awaited()
        self.task.child.tick.assert_awaited_once()

    def test_a_walk_homes_recall_and_the_guard_share_their_books(self):
        self.task.phase, self.task.child = "errand-home", Walk("home")
        self.task.child.recall_home = autoplay_module.FarmTask()
        self.hurt(90)
        self.tick()
        self.assertIs(self.task._recaller.guard, self.task.child.recall_home)

    def test_a_scratch_on_a_trip_recalls_nothing(self):
        self.open(MUSHROOM)
        self.start()
        self.hurt(90)
        self.tick()
        self.client.fire.assert_not_awaited()
        self.task.child.tick.assert_awaited_once()

    def test_a_death_counts_when_hunger_or_a_lost_connection_ends_the_trip(self):
        self.open(MUSHROOM)
        self.start()
        self.client.record_action("death", "")
        self.task._needs_temple_food = lambda client: True
        self.task._start_temple_food = mock.AsyncMock(return_value=True)
        self.tick()
        tries = self.client.state.outing_tries
        self.assertEqual(tries[f"quest:{MUSHROOM}"]["deaths"], 1)
        self.client.set_outing_tries({})
        self.assertTrue(self.start())

        async def dies(task, client):
            client.record_action("death", "")
            raise ConnectionError

        self.task._needs_temple_food = lambda client: False
        with mock.patch.object(QuestStepTask, "tick", dies):
            with self.assertRaises(ConnectionError):
                self.tick()
        self.assertEqual(self.client.state.outing_tries[f"quest:{MUSHROOM}"]["deaths"], 1)

    def test_a_stop_leaves_no_wait_and_her_errands_say_so(self):
        """Live, 2026-12-22: after a Stop and Start she went shopping first,
        and nothing said why the quest she was doing had to wait."""
        self.open(MUSHROOM)
        self.assertTrue(self.start())
        self.task.fail("stopped by operator")
        self.assertEqual(self.client.state.outing_tries, {})
        self.task = again = AutoplayTask(self.graph, target_level=115)
        again.phase, again.child = "adaptive-farming", FarmCircuitTask(
            WorldGraph(), [("/valley/farm", "rat")])
        self.assertFalse(self.start())
        self.assertIn("her errands come first", again.detail())
        again._circuit_since -= again.CIRCUIT_FIRST_SECONDS + 1
        self.assertTrue(self.start())
        self.assertEqual(again._outing.quest, MUSHROOM)

    def test_a_carried_cure_is_used_on_the_way(self):
        """The farm circuit cures her otherwise, and does not run now."""
        self.open(MUSHROOM)
        self.assertTrue(self.start())
        state = self.client.state
        state.place_item(Item(60, item_type=c.TYPE_POTION, quality=80,
                              name="potion of cure sickness (lvl 15)"), state.player_tag)
        state.statuses_known = True
        state.statuses = {"poison:1": ailments.Status("poison:1", "poison", 90, time.time())}
        walked, applied = [], []

        async def walk(task, client):
            walked.append(1)

        async def apply(tag):
            applied.append(tag)
            state.statuses = {}

        self.client.apply = apply
        self.client.clear_actions = self.client.set_combat = mock.AsyncMock()
        with mock.patch.object(QuestStepTask, "tick", walk):
            # Not in a fight.
            state.add_message(c.CHAT_TYPE_GAME, "ffffff",
                              "giant rat hit you for 5 (-1) impact damage.")
            self.tick()
            self.assertEqual((walked, applied), ([1], []))
            stamp, *rest = state.messages[-1]
            state.messages[-1] = (stamp - 60.0, *rest)
            self.tick()
            self.tick()
            self.assertEqual((walked, applied), ([1], [60]))
            self.tick()
        self.assertEqual((walked, applied), ([1, 1], [60]))
        self.assertEqual(self.actions("trip-cure"),
                         ["poison via=potion of cure sickness (lvl 15)"])

    def test_a_fight_breaks_a_cure_off(self):
        """The trip's own task fights, flees and recalls: it goes on at once."""
        self.open(MUSHROOM)
        self.assertTrue(self.start())
        state, walked = self.client.state, []
        state.place_item(Item(60, item_type=c.TYPE_POTION, quality=80,
                              name="potion of cure sickness (lvl 15)"), state.player_tag)
        state.statuses_known = True
        state.statuses = {"poison:1": ailments.Status("poison:1", "poison", 90, time.time())}

        async def walk(task, client):
            walked.append(1)

        # A potion that never answers.
        self.client.apply = self.client.clear_actions = mock.AsyncMock()
        self.client.set_combat = mock.AsyncMock()
        with mock.patch.object(QuestStepTask, "tick", walk):
            self.tick()
            self.tick()
            self.assertEqual(walked, [])
            state.add_message(c.CHAT_TYPE_GAME, "ffffff",
                              "giant rat hit you for 5 (-1) impact damage.")
            self.tick()
            self.tick()
        self.assertEqual(walked, [1, 1])
        self.assertIsNone(self.task._trip_cures.task)

    def test_a_hunt_is_a_trip_of_its_own(self):
        self.graph.nodes["/valley/mill"] = node("/valley/mill")
        self.doors = (door(),)
        self.client.state.stats.update(speed=0.6, maxhp=900, hp=900)
        choice = agenda.Choice(agenda.HUNT, "hunt:/isle/nest:9,9", "Hunting a red wyrm", "why",
                               maps=("/valley/mill", "/isle/shore"), carrier=door())
        with mock.patch.object(self.task.agenda, "choose", return_value=choice), \
                mock.patch.object(hunts.HuntTask, "tick", mock.AsyncMock()):
            self.tick()
            hunt = self.task.child
            self.assertIsInstance(hunt, hunts.HuntTask)
            self.assertEqual((self.task.phase, hunt.task.safety.flee_below), (agenda.HUNT, 0.80))
            hunt.result = "killed it"
            hunt.complete()
            self.tick()
        self.assertEqual(self.client.state.outing_tries[choice.key]["why"], "killed it")

    def test_exploring_that_never_got_there_fails(self):
        self.graph.nodes["/valley/mill"] = node("/valley/mill", "/valley/barn")
        self.graph.nodes["/valley/barn"] = node("/valley/barn")
        self.start()
        self.task.child.reached = {"/valley/barn"}
        self.task.child.complete()
        with mock.patch.object(reading.ExploreTask, "tick", mock.AsyncMock()):
            self.tick()
        row = self.client.state.outing_tries["map:/valley/mill"]
        self.assertEqual(row["fails"], 1)
        self.assertIn("never got to /valley/mill", row["why"])

    def test_exploring_that_reached_another_map_keeps_the_walks_reason(self):
        self.graph.nodes["/valley/mill"] = node("/valley/mill", "/valley/barn")
        self.graph.nodes["/valley/barn"] = node("/valley/barn")
        self.start()
        why = "could not reach /valley/mill: no component route from /a (1, 2) to /b []"
        self.task.child.reached = {"/valley/barn"}
        self.task.child.failures = {"a sign was empty": 1, why: 1}
        self.task.child.complete()
        with mock.patch.object(reading.ExploreTask, "tick", mock.AsyncMock()):
            self.tick()
        self.assertEqual(self.client.state.outing_tries["map:/valley/mill"]["why"], why)

    def test_a_trip_that_runs_too_long_fails(self):
        self.open(MUSHROOM)
        self.start()
        self.task._outing_since -= self.task.TRIP_SECONDS + 1
        self.tick()
        self.assertEqual(self.client.state.outing_tries[f"quest:{MUSHROOM}"]["fails"], 1)

    def test_a_finished_step_reconnects_for_its_reward(self):
        self.open(MUSHROOM)
        self.start()
        self.task.child.complete()
        self.tick()
        self.client.checkpoint_reconnect.assert_awaited_once()
        self.assertEqual(self.client.state.outing_tries, {})
        self.assertIsNone(self.task.child)

    def test_a_route_error_ends_the_trip_not_autoplay(self):
        self.open(MUSHROOM)
        self.start()
        with mock.patch.object(QuestStepTask, "tick",
                               mock.AsyncMock(side_effect=ValueError("no route"))):
            self.tick()
        self.assertEqual(self.task.status, TaskStatus.RUNNING)
        self.assertIn("no route", self.client.state.outing_tries[f"quest:{MUSHROOM}"]["why"])

    def test_an_interruption_costs_no_wait(self):
        self.open(MUSHROOM)
        self.start()
        asyncio.run(self.task._set_child(self.client, "temple-food", Walk("food")))
        self.assertIsNone(self.task._outing)
        self.assertEqual(self.client.state.outing_tries, {})
        self.assertTrue(self.start())
        with mock.patch.object(QuestStepTask, "tick",
                               mock.AsyncMock(side_effect=ConnectionError)):
            with self.assertRaises(ConnectionError):
                self.tick()
        self.assertEqual((self.task.child, self.task._outing), (None, None))
        self.assertEqual(self.client.state.outing_tries, {})

    def test_unsafe_farming_ends_a_trip_for_recovery(self):
        self.open(MUSHROOM)
        self.start()
        self.task._start_recovery = mock.AsyncMock()
        with mock.patch.object(autoplay_module, "farming_unsafe_reason",
                               return_value="depleted"):
            asyncio.run(self.task.tick(self.client))
        self.task._start_recovery.assert_awaited_once()

    def test_no_trip_without_a_ready_recall_or_while_unprepared(self):
        self.open(MUSHROOM)
        with mock.patch.object(autoplay_module.FarmTask, "emergency_recall_candidates",
                               return_value=[]):
            with mock.patch.object(autoplay_module, "unprepared_for_trips", return_value=False):
                self.assertFalse(self.start())
                self.assertFalse(self.start())
                self.assertEqual(self.actions("autoplay-trips-wait"),
                                 ["she waits for a ready recall"])
                # Below the level the game sells her one, a heal is enough.
                self.client.state.stats["level"] = 17
                self.assertTrue(self.start())
        self.task.child = self.task._outing = None
        with mock.patch.object(autoplay_module, "unprepared_for_trips", return_value=True):
            self.assertFalse(self.start())

    def test_the_circuit_runs_its_town_trips_first(self):
        self.open(MUSHROOM)
        circuit = FarmCircuitTask(WorldGraph(), [("/valley/farm", "rat")])
        self.task.phase, self.task.child = "adaptive-farming", circuit
        self.assertFalse(self.start())
        self.task._circuit_since -= self.task.CIRCUIT_FIRST_SECONDS + 1
        circuit._selling = Walk("sell")
        self.assertFalse(self.start())
        circuit._selling = None
        self.assertTrue(self.start())

    def after_a_trip(self, *, ended=agenda.DONE, errands=60.0, near=True):
        """She ended a trip deep in a cave, /deep/1, with her savebed and the
        farm far away; the quest's next place is beside her or not."""
        self.open(MUSHROOM)
        self.start()
        goal = agenda.quest_maps(self.client, MUSHROOM)[0]
        for path in [f"/deep/{step}" for step in range(1, 6)]:
            self.graph.nodes[path] = node(path)
        link = lambda source, target: self.graph.nodes[source].edges.append(
            navigation.MapEdge(source, target, 0, 0))
        for step in range(1, 5):
            link(f"/deep/{step}", f"/deep/{step + 1}")
        link("/deep/5", HOME)
        link("/deep/1" if near else HOME, goal)
        state = self.client.state
        state.map.path, state.savebed_map, state.savebed_xy = "/deep/1", HOME, (1, 1)
        self.task._circuit_since = time.monotonic() - errands
        asyncio.run(self.task._end_outing(self.client, ended, "why"))
        if ended != agenda.DONE:
            self.client.set_outing_tries({})

    def go_on(self):
        with mock.patch.object(autoplay_module, "analyzer_farm_selection",
                               return_value=([("/valley/farm", "rat")], {"name": "farm"})), \
                mock.patch.object(autoplay_module, "farm_home_walk",
                                  lambda *args: Walk("home")), \
                mock.patch.object(QuestStepTask, "start", mock.AsyncMock()):
            self.tick()
        return self.task.phase if self.task.child is not None else ""

    def test_her_next_quest_nearby_comes_before_the_recall_home(self):
        self.after_a_trip()
        self.assertEqual(self.go_on(), agenda.QUEST)

    def test_she_still_goes_home_first(self):
        for why, how in (("the quest is nearer to home", {"near": False}),
                         ("her errands are due", {"errands": 3600.0}),
                         ("the trip failed", {"ended": agenda.FAILED})):
            with self.subTest(why):
                self.setUp()
                self.after_a_trip(**how)
                self.assertEqual(self.go_on(), "farm-home-first")

    def test_with_no_quest_due_she_goes_home_at_once(self):
        self.after_a_trip()
        self.client.state.quests.clear()
        with mock.patch.object(self.task.agenda, "_quest", return_value=None):
            self.assertEqual(self.go_on(), "farm-home-first")

    def test_she_waits_only_a_while_for_the_choice(self):
        self.after_a_trip()
        self.client.state.quests_loaded = False
        self.assertEqual(self.go_on(), "")
        self.client.state.quests_loaded = True
        # It is asked again within a second.
        self.assertLess(self.task._agenda_at - time.monotonic(), 1.1)
        self.task._agenda_at = 0.0
        self.assertEqual(self.go_on(), agenda.QUEST)
        self.setUp()
        self.after_a_trip()
        self.client.state.quests_loaded = False
        self.assertEqual(self.go_on(), "")
        self.task._next_choice_until = time.monotonic()
        self.assertEqual(self.go_on(), "farm-home-first")

    def test_she_never_waits_for_the_choice_in_a_fight(self):
        self.after_a_trip()
        self.client.state.quests_loaded = False
        self.client.state.add_message(c.CHAT_TYPE_GAME, "ffffff",
                                      "giant rat hit you for 5 (-1) impact damage.")
        self.assertEqual(self.go_on(), "farm-home-first")

    def test_without_a_ready_recall_she_goes_home_once_her_bags_are_known(self):
        self.after_a_trip()
        self.client.state.inventory_replay_complete = False
        with mock.patch.object(autoplay_module.FarmTask, "emergency_recall_candidates",
                               return_value=[]):
            self.assertEqual(self.go_on(), "")
            self.assertEqual(self.actions("autoplay-trips-wait"), [])
            self.client.state.inventory_replay_complete = True
            self.assertEqual(self.go_on(), "farm-home-first")

    def test_an_owner_hint_comes_before_her_next_quest(self):
        self.after_a_trip()

        async def hint(client):
            self.task.phase, self.task.child = "owner-hint", Walk("hint")
            return True

        self.task._start_owner_hint = hint
        self.assertEqual(self.go_on(), "owner-hint")

    def test_a_full_counter_makes_the_turn_in_her_next_map(self):
        name, part = next(
            (name, part) for name, policy in POLICIES.items() for part, row in policy.parts.items()
            if row.action.place and row.turnin_place and
            row.action.place.map_path != row.turnin_place.map_path)
        self.begin(name, part)
        maps = agenda.quest_maps(self.client, name)
        self.assertEqual(agenda.next_map(self.client, name), maps[0])
        live = self.client.state.quests[name].parts[0]
        live.current, live.required = 1, 1
        self.assertEqual(agenda.next_map(self.client, name), maps[-1])

    def test_with_nowhere_to_farm_she_still_goes(self):
        self.open(MUSHROOM)
        with mock.patch.object(autoplay_module, "analyzer_farm_selection", return_value=None), \
                mock.patch.object(QuestStepTask, "start", mock.AsyncMock()):
            self.tick()
        self.assertEqual(self.task.phase, agenda.QUEST)

    def test_a_key_trip_fights_as_the_circuit_does(self):
        carrier = navigation.KeyCarrier("/den", 2, 0, "Den Mother", 20, "outer key")
        choice = agenda.Choice(agenda.KEY, "key:outer", "Fetching outer key", "why",
                               maps=("/den",), carrier=carrier, lock_id="outer")
        circuit = FarmCircuitTask(lanes(), [("/valley/farm", "rat")])
        self.task.phase, self.task.child = "adaptive-farming", circuit
        self.task._circuit, self.task._circuit_since = circuit, -1e9
        asked = []
        self.task.agenda.choose = lambda client, farming, **_: asked.append(farming) or choice
        with mock.patch.object(navigation.KeyHuntTask, "start", mock.AsyncMock()):
            self.assertTrue(asyncio.run(self.task._start_outing(self.client)))
        hunt = self.task.child
        self.assertEqual((self.task.phase, asked), (agenda.KEY, [True]))
        self.assertEqual((hunt.carrier, hunt.lock_id), (carrier, "outer"))
        # Packs on the only road stop it no more than a quest's walk.
        self.assertTrue(hunt.navigation.allow_ranged_hazard_fallback)
        # The farm's own hunts see its start and how it ended.
        self.assertEqual(self.actions("key-hunt-start"),
                         ["outer from Den Mother (level 20) on /den 2,0"])
        asyncio.run(self.task._end_outing(self.client, agenda.FAILED, "no key"))
        self.assertEqual(self.actions("key-hunt-failed"),
                         ["outer from Den Mother on /den: no key"])
        asyncio.run(self.task._set_child(self.client, "adaptive-farming", circuit))
        with mock.patch.object(navigation.KeyHuntTask, "start", mock.AsyncMock()):
            self.task._agenda_at = 0.0
            self.task._circuit, self.task._circuit_since = circuit, -1e9
            self.assertTrue(asyncio.run(self.task._start_outing(self.client)))

        async def dies(hunt, client):
            client.record_action("death", "")
            raise ConnectionError

        with mock.patch.object(navigation.KeyHuntTask, "tick", dies):
            with self.assertRaises(ConnectionError):
                self.tick()
        self.assertIn("death", self.actions("key-hunt-failed")[-1])
        self.assertGreater(navigation.key_hunt_retry_at(self.client, "outer"),
                           time.time() + navigation.KEY_HUNT_RESTART_SECONDS)

    def test_with_no_farm_circuit_no_key_is_fetched(self):
        asked = []
        self.task.agenda.choose = lambda client, farming, **_: asked.append(farming)
        self.assertFalse(self.start())
        self.assertEqual(asked, [False])

    def test_a_quest_trip_says_so_to_the_lock_trials(self):
        offers = lock_trials.offers(self.client)
        for kind, says in ((agenda.EXPLORE, False), (agenda.QUEST, True), (agenda.KEY, True)):
            offers.quest_trip_at = float("-inf")
            self.task._outing = agenda.Choice(kind, "key", "label", "why")
            self.task._outing_since = time.monotonic()
            self.task._outing_epoch = time.time()
            self.tick()
            self.assertEqual(offers.quest_trip_at > 0, says, kind)

    def test_exploring_visits_maps_with_nothing_to_read(self):
        self.graph.nodes["/valley/mill"] = node("/valley/mill", "/valley/barn")
        self.graph.nodes["/valley/barn"] = node("/valley/barn")
        self.assertTrue(self.start())
        trip = self.task.child
        self.assertIsInstance(trip, reading.ExploreTask)
        first, second = trip.maps
        self.assertEqual(trip._next_map(HOME), first)
        self.assertEqual(trip._next_map(first), second)
        self.assertIsNone(trip._next_map(second))
        # An owner's trip still goes only where something is to be read.
        self.assertIsNone(reading.ReadingTripTask._next_map(trip, HOME))

    def test_an_exploring_walk_that_goes_round_and_round_ends(self):
        now = [0.0]

        def trip():
            task = reading.ExploreTask(self.graph, ("/valley/mill", "/valley/barn"),
                                       clock=lambda: now[0])
            task.safety = SimpleNamespace(enforce=mock.AsyncMock(return_value=True))
            for _ in range(3):
                asyncio.run(task.tick(self.client))
            self.assertIsNotNone(task.child)
            return task

        def walk(_task, _client, _path):
            return SimpleNamespace(status=TaskStatus.RUNNING, tick=mock.AsyncMock(),
                                   error="", navigation=SimpleNamespace())

        with mock.patch.object(reading, "plan", return_value=([], {})), \
                mock.patch.object(reading.ReadingTripTask, "_walk", walk), \
                mock.patch("atrinik_bot.catalog_quest_tasks.allow_quest_transit"):
            now[0] += 5_000.0
            task = trip()
            now[0] += reading.EXPLORE_WALK_SECONDS
            asyncio.run(task.tick(self.client))
            self.assertEqual(task.status, TaskStatus.RUNNING)
            now[0] += 1
            asyncio.run(task.tick(self.client))
            # Failed: autoplay then leaves that map alone for a while.
            self.assertEqual(task.status, TaskStatus.FAILED)
            self.assertIn("/valley/mill: the walk took over 10 minutes", task.error)
            self.assertEqual(task.unreached, ["/valley/mill", "/valley/barn"])
            # There, but still fighting on arrival: that map is reached. One
            # given up earlier is not counted twice.
            task = trip()
            task.unreached.append("/valley/barn")
            now[0] += reading.EXPLORE_WALK_SECONDS + 1
            home, self.client.state.map.path = self.client.state.map.path, "/valley/mill"
            asyncio.run(task.tick(self.client))
            self.client.state.map.path = home
            self.assertEqual(task.failures, {})
            self.assertEqual((task.status, task.unreached),
                             (TaskStatus.COMPLETE, ["/valley/barn"]))
            # One map seen, the other not: the trip was good for something.
            task = trip()
            task.reached.add("/valley/mill")
            now[0] += reading.EXPLORE_WALK_SECONDS + 1
            asyncio.run(task.tick(self.client))
            self.assertEqual((task.status, task.unreached),
                             (TaskStatus.COMPLETE, ["/valley/barn"]))

            # A friend in the only way closes it to every map left: the trip
            # ends at once instead of waiting for him once for each.
            task = trip()
            task.child.status = TaskStatus.FAILED
            task.child.error = f"no step towards /valley/mill: {FRIEND_CLOSED}"
            asyncio.run(task.tick(self.client))
            asyncio.run(task.tick(self.client))
            self.assertEqual((task.status, task.unreached),
                             (TaskStatus.FAILED, ["/valley/mill", "/valley/barn"]))
            # Held on one of the trip's own maps, she still reads there.
            task = trip()
            stop = SimpleNamespace(x=1, y=1)
            task.stops["/valley/barn"] = [stop]
            task.child.status = TaskStatus.FAILED
            task.child.error = f"no step towards /valley/mill: {FRIEND_CLOSED}"
            self.client.state.map.path = "/valley/barn"
            asyncio.run(task.tick(self.client))
            self.assertEqual((task.unreached, task.stops["/valley/barn"]),
                             (["/valley/mill"], [stop]))
            self.client.state.map.path = home
        # Her exploring walks are the ones that give up on him.
        with mock.patch("atrinik_bot.catalog_quest_tasks.allow_quest_transit"):
            walk = reading.ExploreTask(self.graph, ("/valley/mill",))._walk(
                self.client, "/valley/mill")
        self.assertTrue(walk.gives_up_on_friends)


class QuestStepTests(AgendaFixture):
    def step(self, name=GALANN):
        return QuestStepTask(self.graph, POLICIES[name])

    def test_a_step_ends_when_the_journal_changes(self):
        self.open(GALANN)
        task = self.step()

        async def noop(task, client):
            task.child = task.child or Walk("talk")

        with mock.patch.object(CatalogQuestTask, "tick", noop):
            asyncio.run(task.tick(self.client))
            self.assertEqual(task.status, TaskStatus.READY)
            task.child = None
            self.begin(GALANN, next(iter(POLICIES[GALANN].parts)))
            asyncio.run(task.tick(self.client))
        self.assertEqual(task.status, TaskStatus.COMPLETE)

    def test_a_step_that_changes_nothing_fails(self):
        self.open(GALANN)
        task = self.step()

        async def talk(task, client):
            task.child = None if task.child is not None else Walk("talk")

        with mock.patch.object(CatalogQuestTask, "tick", talk), \
                mock.patch.object(QuestStepTask, "JOURNAL_WAIT_SECONDS", 0.0):
            for _ in range(2 * task.MAX_CHILDREN + 1):
                asyncio.run(task.tick(self.client))
        self.assertEqual(task.status, TaskStatus.FAILED)
        self.assertIn("changed nothing", task.error)

    def test_a_quest_with_no_way_home_goes_on_past_a_step(self):
        self.open(GALANN)
        task = QuestStepTask(self.graph, POLICIES[GALANN], whole=True)
        with mock.patch.object(CatalogQuestTask, "tick", mock.AsyncMock()):
            asyncio.run(task.tick(self.client))
            self.begin(GALANN, next(iter(POLICIES[GALANN].parts)))
            asyncio.run(task.tick(self.client))
        self.assertNotIn(task.status, (TaskStatus.COMPLETE, TaskStatus.FAILED))

    def test_a_quest_with_nothing_left_to_do_fails_at_once(self):
        self.client.state.quests[GALANN] = QuestProgress(
            GALANN, status="incomplete", parts=[QuestPartProgress("x", status="done")])
        task = self.step()
        with mock.patch.object(QuestStepTask, "JOURNAL_WAIT_SECONDS", 0.0):
            asyncio.run(task.tick(self.client))
            asyncio.run(task.tick(self.client))
        self.assertEqual(task.status, TaskStatus.FAILED)

    def test_a_quest_its_place_starts_ends_the_walk(self):
        self.open(PORTAL)
        task = self.step(PORTAL)
        task.status, task.child = TaskStatus.RUNNING, Walk("walk")
        asyncio.run(task.tick(self.client))
        self.client.request_quests.assert_awaited()
        self.assertEqual(task.status, TaskStatus.RUNNING)
        self.begin(PORTAL, next(iter(POLICIES[PORTAL].parts)))
        asyncio.run(task.tick(self.client))
        self.assertEqual(task.status, TaskStatus.COMPLETE)

    def two_rooms(self, *patrol, tunnel=True):
        """A kill step on /mine, whose rooms (x 0-3 and x 5-8) are joined
        only through /tunnel, for her at the ladder in the west room."""
        graph = WorldGraph()
        for path, wall in (("/mine", 4), ("/tunnel", None)):
            graph.nodes[path] = MapNode(path, width=9, height=5, terrain={
                (x, y): 1 for x in range(9) for y in range(5) if x != wall})
        graph.nodes["/mine"].edges = [MapEdge("/mine", "/tunnel", 0, 0, 1, 1)]
        if tunnel:
            graph.nodes["/tunnel"].edges = [MapEdge("/tunnel", "/mine", 8, 4, 8, 4)]
        self.client.state.map.path = "/mine"
        self.client.state.map.world_x = self.client.state.map.world_y = 2
        action = Action("kill", Place("/mine", *patrol[0]), target="mole king",
                        patrol=patrol)
        task = CatalogQuestTask(graph, QuestPolicy(
            MUSHROOM, action, {"The King": PartPolicy(action)}))
        task.status, task.child = TaskStatus.RUNNING, task._new_action_task(action, "The King")
        self.begin(MUSHROOM, "The King")
        return task

    def walk(self, navigation):
        """Start the walk and tick it until its route is planned."""
        from .test_crossings import CrossingLoopTests

        asyncio.run(navigation.start(self.client))
        while navigation._planning:
            CrossingLoopTests.planned(navigation)
            asyncio.run(navigation.tick(self.client))

    def tick_walk(self, navigation):
        """One tick, and those that only wait for the planner."""
        from .test_crossings import CrossingLoopTests

        asyncio.run(navigation.tick(self.client))
        while navigation._planning:
            CrossingLoopTests.planned(navigation)
            asyncio.run(navigation.tick(self.client))

    def test_a_held_ladder_is_waited_for_not_taken_for_arrival(self):
        navigation_task = self.two_rooms((7, 2)).child.navigation
        self.walk(navigation_task)
        navigation_task._exclude_edge(navigation_task.route[0])
        navigation_task.route = []
        for _ in range(3):
            self.tick_walk(navigation_task)
        self.assertGreater(navigation_task._exclusion_wait_until, time.monotonic())
        self.assertEqual(navigation_task.status, TaskStatus.RUNNING)

    def test_the_walk_to_a_kill_goes_round_to_the_room_it_is_in(self):
        navigation_task = self.two_rooms((7, 2)).child.navigation
        self.walk(navigation_task)
        self.assertEqual([edge.destination for edge in navigation_task.route],
                         ["/tunnel", "/mine"])
        self.assertEqual(navigation_task.status, TaskStatus.RUNNING)
        # A route emptied on the way (a pack avoided) is no arrival.
        navigation_task.route = []
        self.tick_walk(navigation_task)
        self.assertEqual(len(navigation_task.route), 2)
        # Through the tunnel she comes out in the right room: arrived.
        here = self.client.state.map
        navigation_task.route = navigation_task.route[1:]
        here.world_x, here.world_y = 8, 4
        self.tick_walk(navigation_task)
        self.tick_walk(navigation_task)
        self.assertEqual(navigation_task.status, TaskStatus.COMPLETE)
        # In the right room from the start, wherever she stands in it.
        navigation_task = self.two_rooms((7, 2)).child.navigation
        self.client.state.map.world_x = 6
        self.walk(navigation_task)
        asyncio.run(navigation_task.tick(self.client))
        self.assertEqual(navigation_task.status, TaskStatus.COMPLETE)

    def test_a_kill_in_a_room_with_no_way_in_fails_the_walk(self):
        navigation_task = self.two_rooms((7, 2), tunnel=False).child.navigation
        try:
            self.walk(navigation_task)
        except ValueError as exc:
            self.assertIn("no component route", str(exc))
        else:
            self.assertEqual(navigation_task.status, TaskStatus.FAILED)
            self.assertIn("no component route", navigation_task.error)

    def test_she_patrols_the_room_with_most_of_the_squares(self):
        child = self.two_rooms((2, 1), (6, 1), (4, 2), (7, 3)).child
        self.assertEqual(child.task.patrol, [(6, 1), (7, 3)])
        self.assertEqual(child.navigation.room, ((6, 1), (7, 3)))

    def test_every_farm_and_kill_step_walks_to_its_patrol(self):
        steps = [(name, part) for name, policy in POLICIES.items()
                 for part, row in policy.parts.items() if row.action.kind in ("farm", "kill")]
        self.assertTrue(steps)
        for name, part in steps:
            with self.subTest(quest=name, part=part):
                action = POLICIES[name].parts[part].action
                graph = WorldGraph()
                graph.nodes[action.place.map_path] = MapNode(
                    action.place.map_path, width=25, height=25,
                    terrain={(x, y): 1 for x in range(25) for y in range(25)})
                walk = CatalogQuestTask(graph, POLICIES[name])._new_action_task(action, part)
                self.assertTrue(walk.navigation.room)
                self.assertEqual(list(walk.navigation.room), walk.task.patrol)

    def test_a_stalled_patrol_ends_the_step(self):
        task = self.two_rooms((7, 2))
        task.child.tick = mock.AsyncMock()
        farm = task.child.task
        asyncio.run(task.tick(self.client))
        self.assertEqual(task.status, TaskStatus.RUNNING)
        farm.patrol_stalled = True
        # Never in the middle of a fight.
        with mock.patch.object(FarmCircuitTask, "_busy_finishing_fight_or_loot",
                               return_value=True):
            asyncio.run(task.tick(self.client))
        self.assertEqual(task.status, TaskStatus.RUNNING)
        # Nor once she stands on her patrol square after all.
        here = self.client.state.map
        here.world_x, here.world_y = 7, 2
        asyncio.run(task.tick(self.client))
        self.assertEqual(task.status, TaskStatus.RUNNING)
        here.world_x = 6
        # An attacker she cannot see is no fight to finish.
        with mock.patch.object(FarmCircuitTask, "_busy_finishing_fight_or_loot",
                               return_value=True), \
                mock.patch.object(FarmCircuitTask, "_only_the_unseen_fights",
                                  return_value=True):
            asyncio.run(task.tick(self.client))
        self.assertEqual(task.status, TaskStatus.FAILED)
        self.assertIn("patrol stalled on /mine", task.error)

    def test_the_walk_to_shop_stock_ends_on_its_square(self):
        task = QuestStepTask(WorldGraph(), POLICIES[TELESCOPE])
        action = POLICIES[TELESCOPE].parts["A Clear Crystal"].action
        walk = task._new_action_task(action, "A Clear Crystal", client=self.client)
        self.assertEqual(walk.navigation.tolerance, 0)
        self.assertEqual(walk.navigation.destination_xy, (action.place.x, action.place.y))

    def test_the_empty_bottle_is_not_the_filled_one(self):
        part = POLICIES[TELESCOPE].parts["The Thirsty Tree"]
        objective = QuestObjective("item", name="flask")
        self.client.faces = {1: "potion_empty.101", 2: "potion_cyan.101"}
        for face, filled in ((1, False), (2, True)):
            self.carry(Item(71, name="flask", face=face))
            self.assertEqual(CatalogQuestTask._has_objective(
                self.client, objective, "", part.face), filled)

    def crystal(self, capacity=None, name=CRYSTAL):
        extra = {} if capacity is None else {"crystal_capacity": capacity, "crystal_stored": 0}
        return Item(70, item_type=c.TYPE_POWER_CRYSTAL, name=name, extra=extra)

    def carry(self, *items):
        for item in list(self.client.state.inventory):
            self.client.state.remove_item(item.tag)
        for item in items:
            self.client.state.place_item(item, self.client.state.player_tag)

    def test_the_pool_step_goes_by_the_crystals_capacity(self):
        task = self.step(CRYSTAL)
        for item, ready in ((None, False), (self.crystal(50), False), (self.crystal(100), True),
                            (self.crystal(200, name="power crystal"), False)):
            self.carry(*([item] if item else []))
            self.assertEqual(asyncio.run(task._crystal_ready(self.client, 100)), ready)

    def test_a_crystal_she_cannot_read_never_goes_in_the_pool(self):
        task = self.step(CRYSTAL)
        crystal = self.crystal()
        crystal.extra["crystal_examine_retry_at"] = 1e12
        self.carry(crystal)
        with mock.patch.object(ManaCrystal, "learn", mock.AsyncMock(return_value=False)):
            self.assertIsNone(asyncio.run(task._crystal_ready(self.client, 100)))
        self.assertEqual(task.status, TaskStatus.FAILED)
        # A cached failed look is not her last word: she looks once more.
        self.assertNotIn("crystal_examine_retry_at", crystal.extra)

    def test_every_crystal_step_names_its_capacity(self):
        parts = POLICIES[CRYSTAL].parts.values()
        self.assertEqual(sorted(part.capacity for part in parts), [100, 200])

    def test_the_active_part_follows_the_policy(self):
        self.assertEqual(active_part(self.client, POLICIES[GALANN]), "")
        name = next(iter(POLICIES[GALANN].parts))
        self.begin(GALANN, name)
        self.assertEqual(active_part(self.client, POLICIES[GALANN]), name)

    def test_quest_walks_fight_back(self):
        walk = defended_walk(WorldGraph(), NPC["Gandyld"], self.client)
        self.assertTrue(walk.navigation.allow_ranged_hazard_fallback)
        self.assertGreater(walk.safety.heal_below, 0.5)


del AgendaFixture
