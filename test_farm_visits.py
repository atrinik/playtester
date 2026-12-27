"""Pulling a row in turn, and the visits, state and prediction of a farm map
that waits for respawns (COMBAT.md, "Pulling a row in turn", "Visits while a
farm map respawns"). test_bot imports these cases, so the parallel runner
runs them."""
from __future__ import annotations

import asyncio
import math
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from . import constants as c
from . import farm_visits, navigation
from .client import AtrinikClient, ClientConfig
from .farm_analyzer import CombatProfile, risky_approach
from .metrics import BotMetrics
from .model import GameState, Item, MapObject
from .navigation import (FarmCircuitTask, MapEdge, MapNode, NamedSpawn,
                         WorldGraph, farm_spawn_plan, spawn_point_seconds)
from .requirements import Item as LockItem
from .requirements import Requirement
from .tasks import FarmTask, TaskStatus

HOME, EAST = "/test/home", "/test/east"
KIND = "skeleton"


def resident(path, x, y=1, *, ranged=False, respawn=315.0):
    kind = f"{KIND} archer" if ranged else KIND
    return NamedSpawn(path, x, y, kind, (kind,), aggro_radius=3,
                      respawn_seconds=respawn)


def corridor(graph, path, width, spawns):
    """A three-square-wide corridor, no pull square clear of a neighbour
    four squares on."""
    node = MapNode(path, width=width, height=3)
    node.terrain = {(x, y): 1 for x in range(width) for y in range(3)}
    graph.nodes[path] = node
    graph.named_spawns[path] = list(spawns)
    return node


def two_maps(east=(6,)):
    """Her corridor, one lone resident, and the one tiled to its east."""
    graph = WorldGraph()
    corridor(graph, HOME, 12, [resident(HOME, 2)])
    corridor(graph, EAST, 12, [resident(EAST, x) for x in east])
    for y in range(3):
        graph.nodes[HOME].edges.append(
            MapEdge(HOME, EAST, 12, y, 0, y, kind="tile"))
        graph.nodes[EAST].edges.append(
            MapEdge(EAST, HOME, -1, y, 11, y, kind="tile"))
    return graph


def rated(path=EAST, **changes):
    return {"path": "maps" + path, "name": path, "map_paths": ["maps" + path],
            "monsters": [f"{KIND} L40×1"], "danger": 10.0, "xp_hour": 1e6,
            "aggressive_spawns": 1.0, "max_aggro_pack": 1.0,
            "avg_kill_seconds": 10.0, "kills_hour": 200.0, "encounter_applied": True,
            "encounter_safety": 0.95, "worst_pack": 1.0,
            "analyzer_schema_version": 2, **changes}


class Analyzer:
    def __init__(self, *spots):
        self.spots = {spot["path"]: spot for spot in spots}
        self.profile = CombatProfile(
            skill="slash weapons", skill_level=50, attack="slash", damage=60,
            weapon_class=50, weapon_speed=2.25, character_level=60,
            max_health=600, speed=0.87, armour_class=100,
            protections=(),
            max_aggro_pack=2)

    def ranking(self, objective):
        return []

    def spot_ratings(self, spot):
        return {"melee": self.spots.get(spot["path"])}


class Client:
    def __init__(self, *spots, at=(5, 1), where=HOME):
        self.state = GameState(phase="playing", player_tag=7)
        self.state.stats.update(hp=600, maxhp=600, level=60, food=900)
        self.state.map.path = where
        self.state.map.world_x, self.state.map.world_y = at
        self.state.place_item(
            Item(990, name="staple food", quantity=10), self.state.player_tag)
        self.farm_analyzer = Analyzer(*spots)
        self.decision_history = []
        self.recorded = []

    def record_action(self, action, detail=""):
        self.recorded.append((action, detail))

    def set_farm_adaptation(self, key, record):
        self.state.farm_adaptations[key] = record

    def note_farm_holds_release(self, release):
        self.state.farm_holds_release = release

    def note_farm_locks(self, locks):
        self.state.farm_locks_seen |= frozenset(locks)

    def details(self, action):
        return [detail for name, detail in self.recorded if name == action]

    async def clear_actions(self):
        pass

    async def set_combat(self, enabled, force=False):
        pass

    def show(self, *targets):
        self.state.map.tiles.clear()
        for number, (x, y) in enumerate(targets):
            view = self.state.map
            view.tile(x - view.world_x + view.width // 2,
                      y - view.world_y + view.height // 2).objects[3] = MapObject(
                3, 1, 0, 0, name=KIND, target_id=100 + number, target_hp=100)


class RowInTurnTests(unittest.TestCase):
    ROW = (0, 4, 8, 12, 17)

    def plan(self, spawns=None, *, in_turn=True, **arguments):
        graph = WorldGraph()
        corridor(graph, HOME, 24, spawns or [
            resident(HOME, x, ranged=not x) for x in self.ROW])
        return graph, farm_spawn_plan(
            graph, HOME, KIND, radius_pulls=True, spot_aggressive=True,
            in_turn=in_turn, **arguments)

    def test_a_row_is_pulled_from_its_open_end(self):
        """Live, on 2026-12-22, she stood at the one clear square of such a
        row while its other four were up."""
        _, before = self.plan(in_turn=False)
        self.assertEqual(set(before.pull_squares), {(17, 1)})
        self.assertEqual(before.turn_squares, {})
        _, plan = self.plan()
        self.assertEqual(set(plan.pull_squares), {(x, 1) for x in self.ROW})
        self.assertEqual(plan.patrol[0], before.patrol[0])
        self.assertEqual([goal[0] for goal in plan.patrol[1:]], [15, 11, 7, 3])
        # Each lies in the reach of the one pulled before it, and of no other.
        self.assertEqual(list(plan.turn_squares.values()),
                         [(17, 1), (12, 1), (8, 1), (4, 1)])
        # The way to it goes over the ground of those pulled before it, not
        # over that of those still to come.
        second = plan.pull_avoidance[plan.patrol[1]]
        self.assertNotIn((18, 1), second)
        self.assertIn((10, 1), second)

    def test_never_from_the_reach_of_one_that_shoots(self):
        # The archer is pulled (its own square is clear); nothing is pulled
        # from within its reach.
        _, plan = self.plan([resident(HOME, 17, ranged=True),
                             resident(HOME, 12), resident(HOME, 8)])
        for goal, near in plan.turn_squares.items():
            self.assertNotEqual(near, (17, 1), goal)

    def test_where_the_row_branches_every_square_gets_its_turn(self):
        """A square is taken from its neighbour's own, wherever the plan
        found it: in discovery order some were out of view on every lap."""
        graph = WorldGraph()
        node = MapNode(HOME, width=24, height=24)
        # A cross of corridors three wide; the arms' ends are out of view of
        # one another.
        node.terrain = {(x, y): 1 for x in range(24) for y in range(24)
                        if 10 <= x <= 12 or 10 <= y <= 12}
        graph.nodes[HOME] = node
        graph.named_spawns[HOME] = [
            resident(HOME, x, y) for x, y in (
                (11, 3), (11, 7), (11, 11), (7, 11), (3, 11), (15, 11),
                (19, 11), (11, 15), (11, 19))]
        plan = farm_spawn_plan(graph, HOME, KIND, radius_pulls=True,
                               spot_aggressive=True, in_turn=True)
        self.assertTrue(plan.turn_squares)
        for goal, near in plan.turn_squares.items():
            if near is not None:
                self.assertEqual(plan.patrol[plan.patrol.index(goal) - 1],
                                 plan.pull_squares[near])

    def test_a_square_with_no_way_holds_up_no_sweep(self):
        farm = FarmTask(zone=HOME, target=KIND, patrol=[(20, 1), (3, 1)],
                        turn_squares={(3, 1): (4, 1)})
        farm.patrol_seen.add((20, 1))
        farm._patrol_index = 3
        self.assertFalse(farm.patrol_swept())
        farm._patrol_index = 4
        self.assertTrue(farm.patrol_swept())
        # A square new to the sweep may open others: two more rounds.
        farm.patrol = [(20, 1), (3, 1), (9, 1)]
        farm._patrol_index = 6
        self.assertTrue(farm.patrol_swept())
        farm.note_patrol_square((9, 1))
        self.assertFalse(farm.patrol_swept())
        farm._patrol_index = 12
        farm.note_patrol_square((9, 1))
        self.assertTrue(farm.patrol_swept())
        farm.restart_sweep()
        self.assertFalse(farm.patrol_swept())

    def test_only_the_melee_build_pulls_a_row_in_turn(self):
        _, plan = self.plan(build_spell="firestorm")
        self.assertEqual(plan.turn_squares, {})
        graph, _ = self.plan()

        def squares(build="melee", **fields):
            circuit = FarmCircuitTask(graph, [(HOME, KIND)],
                                      spot=rated(HOME), **fields)
            circuit._build_name = build
            return len(circuit._new_child().task.turn_squares)

        self.assertEqual(squares(), 4)
        self.assertEqual(squares("bow"), 0)
        self.assertEqual(squares(combat_skill="bow archery"), 0)
        self.assertEqual(squares(combat_skill="wizardry spells",
                                 combat_spell="magic bullet"), 0)

    def test_a_turn_square_waits_for_its_neighbour(self):
        client = Client(at=(20, 1))
        farm = FarmTask(zone=HOME, target=KIND,
                        turn_squares={(15, 1): (17, 1), (3, 1): (4, 1)})
        client.show((12, 1))
        self.assertFalse(farm.turn_patrol_skip(client, (15, 1)))
        # The neighbour is back up: two would come at once.
        client.show((12, 1), (17, 1))
        self.assertTrue(farm.turn_patrol_skip(client, (15, 1)))
        # Out of view, nothing shows whether it is down.
        client.show()
        self.assertTrue(farm.turn_patrol_skip(client, (3, 1)))
        # Any other square is no business of its.
        self.assertFalse(farm.turn_patrol_skip(client, (20, 1)))

    def test_she_sweeps_the_row_one_at_a_time(self):
        graph, plan = self.plan()
        client = Client(at=(20, 1))
        farm = FarmTask(zone=HOME, target=KIND, patrol=plan.patrol,
                        **plan.farm_kwargs())
        farm.map_node, farm.map_bounds = graph.nodes[HOME], (24, 3)
        view, up, order = client.state.map, [(x, 1) for x in self.ROW], []

        async def move(direction, run=False):
            dx, dy = c.DIRECTION_DELTAS[direction]
            view.world_x, view.world_y = view.world_x + dx, view.world_y + dy

        client.move = move
        now = [1000.0]

        async def sweep():
            for _ in range(200):
                now[0] += 0.5
                near = [spawn for spawn in up if max(
                    abs(spawn[0] - view.world_x),
                    abs(spawn[1] - view.world_y)) <= 3]
                self.assertLessEqual(len(near), 1)
                if near:
                    # It comes to her, and dies.
                    up.remove(near[0])
                    order.append(near[0][0])
                    farm.restart_sweep()
                    continue
                client.show(*up)
                farm._last_action = 0
                await farm.tick(client)
                if farm.patrol_swept():
                    return

        with patch("time.monotonic", lambda: now[0]):
            asyncio.run(sweep())
        self.assertEqual(order, [17, 12, 8, 4, 0])


class KeyedFarmTests(unittest.TestCase):
    """Live, on 2026-12-23, the best farms she can fight lay behind a door,
    and the analyzer, which knows no keys, calls every such one unreachable."""

    LOCK, KEY = "test_gate", "test gate key"

    def setUp(self):
        self.graph = two_maps()
        self.graph.access_item_names = {self.LOCK: (self.KEY,)}
        for y in range(3):
            self.graph.nodes[EAST].locks[(0, y)] = Requirement(
                atoms=frozenset({LockItem(lock_id=self.LOCK)}))
        self.client = Client()
        self.client.state.savebed_map, self.client.state.savebed_xy = HOME, (5, 1)
        for target, value in (("ROUTE_DEATH_SEARCH_INTERVAL_SECONDS", 0.0),
                              ("_reach_cache", {}), ("_reach_search_after", [0.0])):
            patcher = patch.object(navigation, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        # Searched there and then.
        patcher = patch.object(navigation.planner, "on_worker", lambda: True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def give_key(self):
        self.client.state.place_item(
            Item(991, name=self.KEY, item_type=c.TYPE_KEY), self.client.state.player_tag)

    def risky(self, status="unreachable"):
        spot = rated(approach_status=status, approach_unknown=status == "unreachable")
        return risky_approach(navigation.with_own_approach(
            self.client, self.graph, spot, (EAST,),
            navigation.own_approach_inputs(self.client, self.graph), search=True))

    def test_a_farm_behind_a_door_her_key_opens_has_an_approach(self):
        self.assertTrue(self.risky())
        self.give_key()
        self.assertFalse(self.risky())

    def test_a_way_past_her_betters_or_a_death_is_no_safe_one(self):
        self.give_key()
        far = "/test/far"
        corridor(self.graph, far, 12, [resident(far, 6)])
        for y in range(3):
            self.graph.nodes[EAST].edges.append(MapEdge(EAST, far, 12, y, 0, y, kind="tile"))
            self.graph.nodes[far].edges.append(MapEdge(far, EAST, -1, y, 11, y, kind="tile"))

        def risky():
            return risky_approach(navigation.with_own_approach(
                self.client, self.graph,
                rated(far, approach_status="unreachable", approach_unknown=True),
                (far,), navigation.own_approach_inputs(self.client, self.graph),
                search=True))

        self.graph.map_monster_levels[EAST] = {KIND: 59}
        self.assertFalse(risky())
        self.graph.map_monster_levels[EAST] = {KIND: 60}
        self.assertTrue(risky())
        self.graph.map_monster_levels.clear()
        self.client.state.route_hazards = {EAST: time.time() + 60}
        self.assertTrue(risky())
        # The farm's own residents are the encounter model's business.
        self.graph.map_monster_levels[EAST] = {KIND: 70}
        self.assertFalse(self.risky())

    def test_a_rerolled_resident_counts_at_the_maps_difficulty(self):
        self.graph.map_monster_levels[EAST] = {KIND: 1}
        self.graph.nodes[EAST].difficulty = 60
        self.assertEqual(navigation._maps_above_level(self.graph, 60), frozenset())
        self.graph.map_rerolled_monsters[EAST].add(KIND)
        self.assertEqual(navigation._maps_above_level(self.graph, 60), {EAST})

    def test_an_answer_stands_until_the_next_one(self):
        self.give_key()
        self.assertFalse(self.risky())
        self.client.state.route_hazards = {HOME: time.time() + 60, EAST: time.time() + 60}
        with patch.object(navigation, "_reachable_from", lambda *_, **__: None):
            self.assertFalse(self.risky())
        self.client.state.inventory.clear()
        for tag in list(self.client.state.items):
            if self.client.state.items[tag].name == self.KEY:
                del self.client.state.items[tag]
        self.assertTrue(self.risky())

    def test_with_the_key_the_better_farm_is_chosen(self):
        better = rated(xp_hour=6e6, name="Better", approach_status="unreachable",
                       approach_unknown=True, safety_score=1.0)
        usual = rated(HOME, name="Usual", approach_status="path",
                      approach_safety_score=1.0, safety_score=1.0)
        self.client.farm_analyzer.ranking = lambda objective: [better, usual]

        def choice():
            return navigation._analyzer_farm_choice(self.client, self.graph)[2]["name"]

        self.assertEqual(choice(), "Usual")
        self.give_key()
        self.assertEqual(choice(), "Better")

    def test_a_pause_after_deaths_outlasts_a_new_key(self):
        state = self.client.state
        state.farm_quarantine_history = {f"unreachable|{EAST}": [2.0]}
        navigation.lift_key_quarantines(self.client, self.graph)
        FarmCircuitTask(self.graph, [(HOME, KIND)])._quarantine_farm_path(
            self.client, EAST, "repeated failures", seconds=3600)
        lifted = []
        self.client.lift_farm_quarantines = lifted.append
        self.give_key()
        navigation.lift_key_quarantines(self.client, self.graph)
        self.assertEqual(lifted, [])

    def test_a_new_key_ends_the_quarantines_it_opens(self):
        state, later = self.client.state, time.time() + 3600
        state.farm_zone_quarantine = {EAST: later, "/test/off": later}
        state.farm_quarantine_history = {
            f"unreachable|{EAST}": [2.0], "unreachable|/test/off": [2.0]}
        lifted = []
        self.client.lift_farm_quarantines = lifted.append
        navigation.lift_key_quarantines(self.client, self.graph)
        self.assertEqual(lifted, [])
        self.give_key()
        navigation.lift_key_quarantines(self.client, self.graph)
        self.assertEqual(lifted, [[EAST]])
        # Once per key; and only where being shut out was the reason.
        navigation.lift_key_quarantines(self.client, self.graph)
        self.assertEqual(len(lifted), 1)
        state.farm_quarantine_history[f"no character XP for #s|{EAST}"] = [3.0]
        self.client.state.farm_locks_seen = frozenset()
        navigation.lift_key_quarantines(self.client, self.graph)
        self.assertEqual(len(lifted), 1)


    def test_a_new_key_counts_with_one_in_a_shut_ring(self):
        """Two doors: the first one's key is in a ring that is shut."""
        far, state = "/test/far", self.client.state
        corridor(self.graph, far, 12, [resident(far, 6)])
        for y in range(3):
            self.graph.nodes[EAST].edges.append(MapEdge(EAST, far, 12, y, 0, y, kind="tile"))
            self.graph.nodes[far].locks[(0, y)] = Requirement(
                atoms=frozenset({LockItem(lock_id="ringed_gate")}))
        self.graph.access_item_names["ringed_gate"] = ("ringed key",)
        state.farm_locks_seen = frozenset({"ringed_gate"})
        state.farm_zone_quarantine = {far: time.time() + 3600}
        state.farm_quarantine_history = {f"unreachable|{far}": [2.0]}
        lifted = []
        self.client.lift_farm_quarantines = lifted.append
        self.give_key()
        navigation.lift_key_quarantines(self.client, self.graph)
        self.assertEqual(lifted, [[far]])

    def test_a_new_release_tries_the_unreachable_farms_again_once(self):
        with tempfile.TemporaryDirectory() as folder:
            def started(release):
                client = AtrinikClient(ClientConfig(
                    character="Sera", runtime_state_path=Path(folder) / "memory.sqlite3"))
                client.state.player_name = "Sera"
                client.load_character_memory("Sera")
                with patch.object(navigation, "build_info", lambda: {"version": release}):
                    navigation.lift_release_quarantines(client)
                return client

            def hold(client):
                for path in (EAST, "/test/deadly"):
                    client.quarantine_farm_zone(path, time.time() + 3600)

            client = started("v1")
            hold(client)
            client.note_farm_quarantine([
                f"unreachable|{EAST}", "unreachable|/test/deadly",
                "held|/test/deadly"], time.time())
            self.assertIn(EAST, started("v1").state.farm_zone_quarantine)
            # A build without a release says nothing new.
            self.assertIn(EAST, started("").state.farm_zone_quarantine)
            client = started("v2")
            self.assertEqual(set(client.state.farm_zone_quarantine), {"/test/deadly"})
            hold(client)
            self.assertIn(EAST, started("v2").state.farm_zone_quarantine)

    def test_a_key_got_before_a_restart_is_still_new_after_it(self):
        """Live, on 2026-12-23, she got the key minutes before the restart
        that brought the first release to look for new ones."""
        with tempfile.TemporaryDirectory() as folder:
            def restarted():
                client = AtrinikClient(ClientConfig(
                    character="Sera", runtime_state_path=Path(folder) / "memory.sqlite3"))
                client.state.player_name = "Sera"
                client.load_character_memory("Sera")
                client.state.player_tag = 7
                client.state.inventory_replay_complete = True
                client.state.savebed_map, client.state.savebed_xy = HOME, (5, 1)
                return client

            self.client = restarted()
            self.client.quarantine_farm_zone(EAST, time.time() + 3600)
            self.client.note_farm_quarantine([f"unreachable|{EAST}"], time.time())
            self.client = restarted()
            self.give_key()
            navigation.lift_key_quarantines(self.client, self.graph)
            self.assertNotIn(EAST, self.client.state.farm_zone_quarantine)
            # The lift and the lock are both kept: held again, it stays held.
            self.client = restarted()
            self.assertNotIn(EAST, self.client.state.farm_zone_quarantine)
            self.assertIn(self.LOCK, self.client.state.farm_locks_seen)
            self.client.quarantine_farm_zone(EAST, time.time() + 3600)
            self.give_key()
            navigation.lift_key_quarantines(self.client, self.graph)
            self.assertIn(EAST, self.client.state.farm_zone_quarantine)


class RespawnMathTests(unittest.TestCase):
    def test_a_spawn_points_mean_respawn(self):
        # The content's own archetype: once in 1/speed ticks of 125 ms, one
        # chance in eight.
        self.assertAlmostEqual(spawn_point_seconds("0.00317", "8"), 315.46, 1)
        self.assertEqual(spawn_point_seconds("0", "8"), 0.0)
        self.assertEqual(spawn_point_seconds("nan", "8"), 0.0)
        self.assertEqual(spawn_point_seconds("x", None), 0.0)

    def test_expected_ready_counts_spawn_squares(self):
        pair = [resident(HOME, 2), resident(HOME, 2), resident(HOME, 6)]
        self.assertEqual(farm_visits.expected_ready(pair, None), 2.0)
        self.assertEqual(farm_visits.expected_ready(pair, 0.0), 0.0)
        self.assertAlmostEqual(farm_visits.expected_ready(pair, 315.0),
                               2 * (1 - math.exp(-1)))
        unknown = [resident(HOME, 2, respawn=0.0)]
        self.assertAlmostEqual(
            farm_visits.expected_ready(
                unknown, farm_visits.DEFAULT_RESPAWN_SECONDS),
            1 - math.exp(-1))

    def test_the_walk_crosses_only_the_two_maps(self):
        graph = two_maps()
        self.assertEqual(farm_visits.seam_walk_tiles(
            graph, HOME, (5, 1), EAST, [(3, 1), (9, 1)]), 10)
        for y in range(3):
            graph.nodes[EAST].blocked.add((1, y))
        self.assertIsNone(farm_visits.seam_walk_tiles(
            graph, HOME, (5, 1), EAST, [(3, 1)]))
        self.assertIsNone(farm_visits.seam_walk_tiles(
            graph, HOME, (5, 1), "/test/far", [(3, 1)]))


class VisitCase(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0

    def circuit(self, client, graph=None):
        circuit = FarmCircuitTask(
            graph or two_maps(), [(HOME, KIND)], spot=rated(HOME),
            clock=lambda: self.now)
        asyncio.run(circuit.start(client))
        if circuit.child is None:
            circuit.child = circuit._new_child()
        circuit.child.navigation.complete()
        circuit.child.status = TaskStatus.RUNNING
        circuit._failure_epoch = 0.0
        return circuit

    def wait_out(self, client, circuit, seconds=25.0):
        """Ticks of an empty farm map, its patrol square stood on."""
        async def idle(_client):
            return None

        circuit.child.tick = idle
        circuit.child.task._patrol_index = len(circuit.child.task.patrol)

        async def ticks():
            until = self.now + seconds
            while self.now < until and circuit._visit is None:
                self.now += 1.0
                await circuit.tick(client)

        # No errand of hers is due.
        quiet = {name: (lambda *_, **__: False) for name in vars(FarmCircuitTask)
                 if name.startswith("_needs_")}
        with patch.multiple(FarmCircuitTask, **quiet):
            asyncio.run(ticks())


class FarmVisitTests(VisitCase):
    def test_only_an_unseen_attacker_holds_no_visit_whose_patrol_was_given_up(self):
        for unseen in (False, True):
            client = Client(rated())
            circuit = self.circuit(client)
            self.wait_out(client, circuit)
            self.assertIsNotNone(circuit._visit, client.recorded)
            client.state.map.path, client.state.map.world_x = EAST, 3
            circuit.child.task.patrol_stalled = True
            with patch.object(FarmCircuitTask, "_busy_finishing_fight_or_loot",
                                   return_value=True), \
                    patch.object(FarmCircuitTask, "_only_the_unseen_fights",
                                      return_value=unseen):
                circuit._watch_visit(client)
            self.assertEqual(circuit._visit is None, unseen)

    def test_an_empty_map_sends_her_next_door_and_back(self):
        client = Client(rated())
        circuit = self.circuit(client)
        home = circuit.child
        home.task._patrol_blocked.add((HOME, 9, 9))
        self.wait_out(client, circuit)
        self.assertIsNotNone(circuit._visit, client.recorded)
        self.assertEqual(circuit.child.navigation.destination, EAST)
        self.assertFalse(circuit.child.navigation.allow_ranged_hazard_fallback)
        # The visit's margins are her farm's own, and the leg is unchanged.
        self.assertEqual(
            (circuit.child.task.safety.flee_below,
             circuit.child.task.safety.heal_below),
            (home.task.safety.flee_below, home.task.safety.heal_below))
        self.assertEqual(circuit.legs[circuit.leg_index][0], HOME)
        self.assertFalse(circuit.waiting_for_respawns)
        # There: it is fought, then the map is swept and she goes back to
        # the same farm child, what it learned kept.
        away = circuit.child
        client.state.map.path, client.state.map.world_x = EAST, 3
        client.show((6, 1))
        circuit._watch_visit(client)
        self.now += 60.0
        circuit._watch_visit(client)
        self.assertIsNotNone(circuit._visit)
        client.show()
        away.task.patrol_seen.update(away.task.patrol)
        circuit._watch_visit(client)
        self.now += 4.0
        circuit._watch_visit(client)
        self.assertIsNone(circuit._visit)
        self.assertIs(circuit.child, home)
        self.assertIn((HOME, 9, 9), home.task._patrol_blocked)
        self.assertIn("reason=swept", client.details("farm-visit-end")[0])

        # No ping-pong: just cleared, the neighbour is not worth the walk.
        client.state.map.path, client.state.map.world_x = HOME, 5
        self.now += 30.0
        self.assertFalse(circuit._start_visit(client))
        self.assertIn("east=not-worth-it", client.details("farm-visit-none")[-1])
        # Its respawns have caught up: again, with the same child.
        self.now += 900.0
        self.assertTrue(circuit._start_visit(client))
        self.assertIs(circuit.child, away)

    def test_a_poorer_neighbour_must_have_more_up(self):
        """Live, on 2026-12-23, she spent 922 of 1,171 seconds next door,
        where a kill is rated at a seventh of one on her farm."""
        client = Client(rated(xp_hour=6e5))
        circuit = self.circuit(client)
        with patch.object(farm_visits, "expected_ready",
                          lambda spawns, seconds: 1.0 if seconds is None else 0.7):
            self.assertFalse(circuit._start_visit(client))
            self.assertEqual(client.details("farm-visit-none"), ["east=not-worth-it"])
            self.now += 60.0
            client.farm_analyzer = Analyzer(rated(xp_hour=8e5))
            self.assertTrue(circuit._start_visit(client))
        # Farming for money, what a kill pays in experience is no matter.
        client = Client(rated(xp_hour=1e5))
        client.state.farm_objective = "money"
        self.assertTrue(self.circuit(client)._start_visit(client))

    def test_a_visit_whose_kills_pay_next_to_nothing_ends(self):
        # A kill on her own farm is rated at 5,000.
        for kills, gained, over in ((3, 0, True), (3, 3_000, True), (2, 0, False),
                                    (3, 9_000, False), (0, 0, False)):
            with self.subTest(kills=kills, gained=gained):
                client = Client(rated())
                client.state.stats["exp"] = 1_000_000
                circuit = self.circuit(client)
                circuit._current_exp = 1_000_000
                self.assertTrue(circuit._start_visit(client))
                client.state.map.path, client.state.map.world_x = EAST, 3
                client.show((6, 1))
                circuit._watch_visit(client)
                for _ in range(kills):
                    client.state.add_message(1, "ffffff", "You killed a skeleton.")
                circuit._current_exp += gained
                self.now += 30.0
                circuit._watch_visit(client)
                self.assertEqual(circuit._visit is None, over)
                if over:
                    self.assertIn("reason=pays-little", client.details("farm-visit-end")[0])
                    client.state.map.path, client.state.map.world_x = HOME, 5
                    self.now += 60.0
                    self.assertFalse(circuit._start_visit(client))
                    self.assertEqual(client.details("farm-visit-none"), ["east=backoff"])

    def test_a_neighbour_her_rating_refuses_is_never_visited(self):
        def refusal(client, graph=None, prepare=lambda circuit: None):
            circuit = self.circuit(client, graph)
            prepare(circuit)
            self.assertFalse(circuit._start_visit(client))
            self.assertIsNone(circuit._visit)
            self.now += 60.0
            return client.details("farm-visit-none")[0]

        self.assertEqual(refusal(Client()), "east=unrated")
        self.assertEqual(refusal(Client(rated(encounter_applied=False))),
                         "east=unrated")
        self.assertEqual(refusal(Client(rated(encounter_safety=0.2))),
                         "east=danger")
        self.assertEqual(refusal(Client(rated(xp_hour=0.0))), "east=no-xp")
        self.assertEqual(refusal(Client(rated(xp_hour=4e5))), "east=pays-little")
        walled = two_maps()
        walled.nodes[EAST].blocked.update((1, y) for y in range(3))
        self.assertEqual(refusal(Client(rated()), walled), "east=no-way")
        client = Client(rated())
        client.state.farm_zone_quarantine = {EAST: time.time() + 60}
        self.assertEqual(refusal(client), "east=quarantined")
        client = Client(rated())
        client.state.route_hazards = {EAST: time.time() + 60}
        self.assertEqual(refusal(client), "east=route-hazard")
        client = Client(rated())
        client.state.farm_xp_yield = {"spot": {
            "maps": [EAST], "until": time.time() + 60}}
        self.assertEqual(refusal(client), "east=low-xp")
        client = Client(rated())
        client.out_of_league_kinds = {KIND: time.monotonic() + 60}
        self.assertEqual(refusal(client), "east=out-of-league")
        # Three at once across a seam: more than she takes (max_aggro_pack).
        graph = two_maps(east=(6,))
        corridor(graph, "/test/far", 12, [
            resident("/test/far", 0, y) for y in range(3)])
        graph.nodes[EAST].edges.append(
            MapEdge(EAST, "/test/far", 12, 1, 0, 1, kind="tile"))
        graph.named_spawns[EAST] = [resident(EAST, 10)]
        self.assertEqual(refusal(Client(rated()), graph), "east=pack")

    def test_only_an_analyzer_spots_farm_visits(self):
        client = Client(rated())
        circuit = FarmCircuitTask(two_maps(), [(HOME, KIND)],
                                  clock=lambda: self.now)
        circuit.child = circuit._new_child()
        self.assertFalse(circuit._start_visit(client))

    def test_a_visit_ends_when_it_drags_on_or_she_is_taken_elsewhere(self):
        for where, seconds, reason in (
                (EAST, farm_visits.QUIET_SECONDS + 1, "quiet"),
                (HOME, farm_visits.MAX_VISIT_SECONDS + 1, "time"),
                ("/town", 1.0, "left")):
            client = Client(rated())
            circuit = self.circuit(client)
            home = circuit.child
            self.assertTrue(circuit._start_visit(client), client.recorded)
            client.state.map.path = where
            circuit._watch_visit(client)
            self.now += seconds
            circuit._watch_visit(client)
            self.assertIs(circuit.child, home, reason)
            self.assertIn(f"reason={reason}",
                          client.details("farm-visit-end")[0])

    def test_never_mid_fight(self):
        client = Client(rated())
        circuit = self.circuit(client)
        self.assertTrue(circuit._start_visit(client))
        client.state.map.path = EAST
        circuit._watch_visit(client)
        circuit.child.task._engaged_target = (
            100, EAST, 6, 1, time.monotonic())
        self.now += farm_visits.MAX_VISIT_SECONDS + 1
        with patch.object(FarmCircuitTask, "_busy_finishing_fight_or_loot",
                          staticmethod(lambda *_, **__: True)):
            circuit._watch_visit(client)
        self.assertIsNotNone(circuit._visit)

    def test_a_fight_on_the_way_is_finished_before_the_visit_ends(self):
        """Hits on a map between the two: the visit ends once they stop,
        whatever she engaged before (a recall leaves that noted)."""
        client = Client(rated())
        circuit = self.circuit(client)
        self.assertTrue(circuit._start_visit(client))
        client.state.map.path = "/test/pass"
        circuit.child.task._engaged_target = (
            100, EAST, 6, 1, time.monotonic())
        client.state.add_message(
            c.CHAT_TYPE_GAME, "ffffff", "giant rat hit you for 5 (-1) impact damage.")
        circuit._watch_visit(client)
        self.assertIsNotNone(circuit._visit)
        stamp, *rest = client.state.messages[-1]
        client.state.messages[-1] = (stamp - 60.0, *rest)
        circuit._watch_visit(client)
        self.assertIsNone(circuit._visit)

    def test_a_hit_line_keeps_her_on_a_visit_past_its_time(self):
        client = Client(rated())
        circuit = self.circuit(client)
        self.assertTrue(circuit._start_visit(client))
        client.state.map.path = EAST
        circuit._watch_visit(client)
        self.now += farm_visits.MAX_VISIT_SECONDS + 1
        client.state.add_message(
            c.CHAT_TYPE_GAME, "ffffff", "giant rat hit you for 5 (-1) impact damage.")
        circuit._watch_visit(client)
        self.assertIsNotNone(circuit._visit)

    def test_a_resumed_farm_does_not_start_cornered(self):
        client = Client(rated())
        circuit = self.circuit(client)
        home = circuit.child
        home._defending, home._last_moved_at = True, time.monotonic() - 600.0
        self.assertTrue(circuit._start_visit(client))
        circuit._end_visit(client, "swept")
        self.assertIs(circuit.child, home)
        self.assertFalse(home._defending)
        self.assertLess(time.monotonic() - home._last_moved_at,
                        home.TRANSIT_CORNERED_SECONDS)

    def test_a_death_on_a_visit_is_her_farms_lesson(self):
        client = Client(rated())
        circuit = self.circuit(client)
        self.assertTrue(circuit._start_visit(client))
        client.decision_history.append({
            "time": time.time(), "action": "death", "detail": "",
            "task": "", "map": EAST})
        learned = []
        with patch.object(
                FarmCircuitTask, "_learn_from_failure",
                lambda self, client, failure, path, what, *, seam=False:
                learned.append((path, seam)) or False):
            circuit._observe_farm_death(client)
        self.assertEqual(learned, [(HOME, True)])
        self.assertIsNone(circuit._visit)
        self.assertGreater(client.state.farm_zone_quarantine[EAST], time.time())
        self.assertNotIn(HOME, client.state.farm_zone_quarantine)

    def die(self, client, circuit, where, action="death"):
        client.decision_history.append({
            "time": time.time(), "action": action, "detail": "",
            "task": "", "map": where})
        circuit._observe_farm_death(client)

    def test_a_recall_on_a_visit_stays_in_flight(self):
        for detail in ("", "trigger=margin"):
            client = Client(rated())
            circuit = self.circuit(client)
            self.assertTrue(circuit._start_visit(client))
            away = circuit.child.task
            away._emergency_recall_cast_at = time.monotonic()
            self.assertTrue(away._recall_under_way())
            client.decision_history.append({
                "time": time.time(), "action": "emergency-recall",
                "detail": detail, "task": "", "map": EAST})
            circuit._observe_farm_death(client)
            self.assertIsNone(circuit._visit)
            self.assertIsNot(circuit.child.task, away)
            self.assertTrue(circuit.child.task._recall_under_way(), detail)

    def with_far(self):
        graph = two_maps()
        corridor(graph, "/test/far", 12, [])
        graph.nodes[EAST].edges.append(
            MapEdge(EAST, "/test/far", 12, 1, 0, 1, kind="tile"))
        return graph

    def test_a_fight_over_the_neighbours_other_seam_is_finished(self):
        client = Client(rated())
        circuit = self.circuit(client, self.with_far())
        self.assertTrue(circuit._start_visit(client))
        client.state.map.path = EAST
        circuit._watch_visit(client)
        client.state.map.path = "/test/far"
        circuit.child.task._engaged_target = (
            100, "/test/far", 1, 1, time.monotonic())
        circuit._watch_visit(client)
        self.assertIsNotNone(circuit._visit)
        circuit.child.task._engaged_target = None
        circuit._watch_visit(client)
        self.assertIsNone(circuit._visit)
        # A death there just after is still the visit's.
        self.die(client, circuit, "/test/far")
        self.assertIn(EAST, client.state.farm_zone_quarantine)
        self.assertEqual(list(client.state.farm_adaptations),
                         [circuit._spot_key()])

    def test_a_death_on_a_trip_is_not_the_visits(self):
        client = Client(rated())
        circuit = self.circuit(client)
        self.assertTrue(circuit._start_visit(client))
        circuit._banking = object()
        self.die(client, circuit, EAST)
        self.assertNotIn(EAST, client.state.farm_zone_quarantine)
        self.assertEqual(client.state.farm_adaptations, {})

    def test_using_what_she_carries_ends_no_visit(self):
        async def serve(*_):
            return True

        for service, ends in (("_capability", False), ("_banking", True)):
            client = Client(rated())
            circuit = self.circuit(client)
            self.assertTrue(circuit._start_visit(client))
            client.state.map.path, client.state.map.world_x = EAST, 3
            circuit._watch_visit(client)
            setattr(circuit, service, object())
            with patch.object(FarmCircuitTask, "_tick_running_service", serve):
                asyncio.run(circuit.tick(client))
            self.assertEqual(circuit._visit is None, ends, service)
            # Cut short, the neighbour is not taken for cleared.
            self.assertNotIn(EAST, circuit._visit_cleared)

    def test_a_walk_that_left_the_two_maps_is_not_repeated(self):
        client = Client(rated())
        circuit = self.circuit(client)
        self.assertTrue(circuit._start_visit(client))
        client.state.map.path = "/test/far"
        circuit._watch_visit(client)
        client.state.map.path = HOME
        self.now += 60.0
        self.assertFalse(circuit._start_visit(client))

    def test_a_hold_on_new_pulls_goes_with_her(self):
        client = Client(rated())
        circuit = self.circuit(client)
        self.assertTrue(circuit._start_visit(client))
        away = circuit.child
        circuit.hold_new_pulls(True)
        circuit._end_visit(client, "time")
        self.assertTrue(circuit.child.task.hold_new_pulls)
        circuit.hold_new_pulls(False)
        self.now += 2000.0
        self.assertTrue(circuit._start_visit(client))
        self.assertIs(circuit.child, away)
        self.assertFalse(away.task.hold_new_pulls)

    def test_a_whole_visit_through_the_circuits_tick(self):
        client = Client(rated())
        circuit = self.circuit(client)
        home = circuit.child
        self.wait_out(client, circuit)
        away = circuit.child
        client.state.map.path, client.state.map.world_x = EAST, 3
        away.navigation.complete()
        away.status = TaskStatus.RUNNING

        async def ticks(count):
            for _ in range(count):
                self.now += 1.0
                await circuit.tick(client)

        async def patrol(_client):
            away.task.patrol_seen.update(away.task.patrol)

        away.tick = patrol
        quiet = {name: (lambda *_, **__: False)
                 for name in vars(FarmCircuitTask)
                 if name.startswith("_needs_")}
        with patch.multiple(FarmCircuitTask, **quiet):
            client.show((6, 1))
            asyncio.run(ticks(20))
            self.assertIs(circuit.child, away)
            client.show()
            asyncio.run(ticks(6))
        self.assertIsNone(circuit._visit)
        self.assertIs(circuit.child, home)

    def test_a_neighbour_she_cannot_reach_is_left_alone_for_a_while(self):
        client = Client(rated())
        circuit = self.circuit(client)
        self.assertTrue(circuit._start_visit(client))
        circuit._end_visit(client, "no-route", back_off=True)
        self.now += 60.0
        self.assertFalse(circuit._start_visit(client))
        self.assertEqual(client.details("farm-visit-none")[-1], "east=backoff")
        self.now += farm_visits.BACKOFF_SECONDS
        self.assertTrue(circuit._start_visit(client))


class WaitingStateTests(VisitCase):
    """She says so while nothing is up on her farm."""

    def test_waiting_shows_in_the_circuit_and_the_metric(self):
        client = Client()
        client.metrics = BotMetrics(client)
        circuit = self.circuit(client)
        self.wait_out(client, circuit)
        self.assertTrue(circuit.waiting_for_respawns)
        self.assertEqual(client.metrics._state, "waiting")
        client.show((6, 1))
        self.wait_out(client, circuit, 1.0)
        self.assertFalse(circuit.waiting_for_respawns)
        self.assertEqual(client.metrics._state, "busy")

    def test_the_dashboard_says_what_she_waits_for(self):
        from .web_server import DashboardState

        client = Client(rated())
        circuit = self.circuit(client)

        def phase():
            entry = DashboardState.task_trace(circuit)[0]
            self.assertIn(entry["circuit"]["phase"], entry["detail"])
            return entry["circuit"]["phase"]

        circuit._current_map_path = HOME
        self.assertEqual(phase(), "farming")
        circuit._note_waiting(client, True)
        self.assertEqual(phase(), "waiting for respawns")
        circuit._note_waiting(client, False)
        self.assertTrue(circuit._start_visit(client))
        self.assertEqual(phase(), "visiting east while her farm respawns")

    def test_a_rest_stays_a_rest(self):
        metrics = BotMetrics(Client())
        metrics._state = "resting"
        metrics.waiting(True)
        self.assertEqual(metrics._state, "resting")
        metrics._state = "travelling"
        metrics._state_since -= 5
        metrics.waiting(True)
        metrics._state_since -= 30
        metrics.waiting(False)
        seconds = {key[2]: value for key, value in
                   metrics.state_seconds.samples.items()}
        self.assertGreaterEqual(seconds["travelling"], 5)
        self.assertGreaterEqual(seconds["waiting"], 30)


class FarmedSpotTests(unittest.TestCase):
    def test_the_prediction_is_the_farmed_spots(self):
        """Live, on 2026-12-22, the gauge showed the rate of the spot
        autoplay would choose while she farmed one the owner had posted."""
        from .web_server import DashboardState as Dashboard

        spot = rated(HOME, xp_hour=1.6e6)
        client = Client(spot)
        circuit = FarmCircuitTask(two_maps(), [(HOME, KIND)], spot=spot)
        view = types.SimpleNamespace(
            client=client, engine=types.SimpleNamespace(
                task=circuit, idle_survival=None),
            _farm_choice=lambda: ("xp", (), {"xp_hour": 2.2e6}))
        choice = Dashboard._farmed_choice(view)
        self.assertEqual((choice[0], choice[2]["xp_hour"]), ("xp", 1.6e6))
        # A circuit of no analyzer spot has no prediction; with no circuit
        # it is the choice's.
        circuit.spot = None
        self.assertIsNone(Dashboard._farmed_choice(view))
        view.engine.task = None
        self.assertEqual(Dashboard._farmed_choice(view)[2]["xp_hour"], 2.2e6)


if __name__ == "__main__":
    unittest.main()
