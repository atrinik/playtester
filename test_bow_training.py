"""Bow training: whole kills with a short bow for archery experience, and the
recall it must never get in the way of (docs/AUTOPLAY.md, "Bow training")."""

import asyncio
import dataclasses
import functools
import time
import types
import unittest
from unittest import mock

from . import builds, constants as c, farm_analyzer
from .model import GameState, Item, MapObject, MapState
from .navigation import FarmCircuitTask, MapNode, NavigateThenTask, WorldGraph
from .tasks import (DepositItemsTask, FarmTask, RetrieveItemsTask, TaskStatus,
                    caster_combat_hold, recall_open)

ME = 7
BOW, ARROWS, ROD, SKILL = 21, 22, 23, 24
BUILDING = "You feel a force starting to build up inside you."
NOT_HERS = "You don't have that spell or skill."


def skill(level, tag=SKILL):
    return Item(tag, item_type=c.TYPE_SKILL, name="bow archery", extra={"level": level})


def short_bow(tag=BOW, name="short bow +4", **more):
    return Item(tag, item_type=c.TYPE_BOW, name=name,
                **{"quality": 90, "condition": 90, "weight": 1.3, **more})


def arrows(quantity=100, tag=ARROWS, name="arrow", **more):
    return Item(tag, item_type=c.TYPE_ARROW, name=name, quantity=quantity,
                **{"quality": 90, "condition": 90, "weight": 0.05, **more})


def recall_rod(tag=ROD, **more):
    return Item(tag, item_type=c.TYPE_ROD, name="iron rod of word of recall (lvl 17)",
                **{"quality": 80, "condition": 80, **more})


class Server:
    """Her client before a server that applies and fires as the game does:
    an apply toggles, one ranged item is readied at a time, and a FIRE with a
    tag fires only that readied item. ``deaf``: tags whose apply it does not
    answer yet (``answer`` does); ``refuses``: tags it will not ready."""

    def __init__(self, *items, level=70, hp=700):
        self.state = state = GameState(phase="playing")
        state.player_tag = ME
        state.map = MapState(path="/farm", width=17, height=17, world_x=20, world_y=20)
        state.stats.update(level=level, hp=hp, maxhp=700, sp=0, maxsp=0, food=900,
                           weight_limit=100.0, str=14, dex=14, exp=0)
        for item in items:
            state.place_item(item, ME)
        self.applied, self.fired, self.sent, self.records = [], [], [], []
        self.deaf, self.refuses, self.waiting = set(), set(), []
        self.ranged = 0
        self.faces = {}
        self.decision_history = []

    def see(self, dx, dy, target_id=100, hp=100, name="old wolf"):
        self.state.map.tile(8 + dx, 8 + dy).objects[3] = MapObject(
            3, 1, 0, 0, name=name, target_id=target_id, target_hp=hp)

    def unsee(self, dx, dy):
        self.state.map.tile(8 + dx, 8 + dy).objects.pop(3, None)

    def _show(self, tag, on):
        item = self.state.items[tag]
        item.flags = item.flags | c.ITEM_APPLIED if on else item.flags & ~c.ITEM_APPLIED

    def answer(self):
        waiting, self.waiting = self.waiting, []
        for tag, on in waiting:
            self._show(tag, on)

    async def apply(self, tag, apply_action=0):
        self.applied.append(tag)
        self.sent.append(("apply", tag))
        if tag in self.refuses:
            return
        item = self.state.items[tag]
        changes = []
        if item.item_type == c.TYPE_ARROW:
            changes.append((tag, not item.flags & c.ITEM_APPLIED))
        elif self.ranged == tag:
            self.ranged = 0
            changes.append((tag, False))
        else:
            if self.ranged:
                changes.append((self.ranged, False))
            self.ranged = tag
            changes.append((tag, True))
        if tag in self.deaf:
            self.waiting += changes
        else:
            for change in changes:
                self._show(*change)

    use_up = False

    async def fire(self, direction, tag=0):
        self.sent.append(("fire", tag))
        if tag and tag != self.ranged:
            self.state.add_message(0, "ffffff", NOT_HERS)
            return
        self.fired.append((direction, self.ranged))
        if self.use_up and self.ranged == BOW:
            self.state.items[ARROWS].quantity -= 1
        if self.ranged == ROD:
            self.state.add_message(0, "ffffff", BUILDING)

    async def target(self, x, y, target_id=0, depth=0):
        self.state.target_id = target_id

    async def set_combat(self, enabled, force=False):
        self.state.combat = enabled
        self.sent.append(("combat", enabled))

    async def clear_actions(self):
        pass

    async def move(self, direction, run=False):
        self.sent.append(("move", direction))

    async def move_to_view(self, x, y):
        self.sent.append(("move", (x, y)))

    async def move_item(self, destination, tag, quantity=0):
        self.sent.append(("take", tag, quantity))

    async def examine(self, tag):
        pass

    async def clear_target(self):
        self.state.target_id = 0

    def record_action(self, action, detail="", **_):
        self.records.append((action, detail))

    def said(self, action):
        return [detail for name, detail in self.records if name == action]


class Clocked(unittest.TestCase):
    def setUp(self):
        self.now = time.monotonic()
        patcher = mock.patch("time.monotonic", lambda: self.now)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def run_(coroutine):
        return asyncio.run(coroutine)


class RecallWithABowTests(Clocked):
    """A recall by rod never fires an arrow and never puts the rod away."""

    def recall(self, client, farm):
        return self.run_(farm.emergency_recall(client, ratio=0.1, nearby_count=1,
                                               hostile_contact=True))

    def server(self, **more):
        client = Server(short_bow(), arrows(), recall_rod(), skill(5), hp=70, **more)
        self.run_(client.apply(ARROWS))
        self.run_(client.apply(BOW))
        client.applied.clear()
        return client

    def test_with_the_bow_readied_the_rod_fires_by_its_own_tag(self):
        client, farm = self.server(), FarmTask()
        self.assertTrue(self.recall(client, farm))
        self.assertTrue(self.recall(client, farm))
        self.assertEqual((client.applied, client.fired), ([ROD], [(0, ROD)]))
        self.recall(client, farm)
        self.assertEqual(len(client.said("emergency-recall")), 1)

    def test_an_unanswered_apply_of_the_rod_is_never_sent_twice(self):
        client, farm = self.server(), FarmTask(allow_launchers=False)
        client.deaf = {ROD}
        self.recall(client, farm)
        # The bow still shows as readied: its put-away would ready it again.
        self.assertFalse(self.run_(farm.restore_combat_loadout(client)))
        self.now += farm.RECALL_APPLY_WINDOW_SECONDS + 0.1
        self.recall(client, farm)
        self.assertEqual((client.applied, client.fired), ([ROD], [(0, ROD)]))

    def test_an_unanswered_apply_of_the_bow_does_not_turn_the_recall_into_a_shot(self):
        client, farm = Server(short_bow(), arrows(), recall_rod(), skill(5), hp=70), FarmTask()
        client.deaf = {BOW}
        self.run_(client.apply(BOW))
        self.recall(client, farm)
        client.answer()
        self.recall(client, farm)
        self.recall(client, farm)
        self.assertNotIn((0, BOW), client.fired)
        self.assertEqual(client.fired, [(0, ROD)])

    def test_a_refused_apply_of_the_rod_is_a_refusal_and_another_source_goes_first(self):
        wand = Item(30, item_type=c.TYPE_WAND, name="wand of word of recall (lvl 12)",
                    quality=80, condition=80)
        client, farm = self.server(), FarmTask()
        client.state.place_item(wand, ME)
        client.refuses = {ROD}
        self.recall(client, farm)
        self.now += farm.RECALL_APPLY_WINDOW_SECONDS + 0.1
        self.recall(client, farm)
        self.assertEqual(client.sent[-1], ("fire", ROD))
        # Read as its answer at once, not after RECALL_CONFIRM_SECONDS.
        self.recall(client, farm)
        self.assertIn(NOT_HERS, client.said("emergency-recall-dropped")[0])
        self.assertEqual(client.applied, [ROD, 30])

    def test_a_trip_home_does_not_apply_the_rod_again_either(self):
        client, farm = self.server(), FarmTask()
        client.state.stats["hp"] = 700
        client.deaf = {ROD}
        self.assertEqual(self.run_(farm.start_recall_home(client)), "")
        self.now += farm.RECALL_APPLY_WINDOW_SECONDS + 0.1
        self.assertEqual(self.run_(farm.recall_home_step(client)), "walk")
        self.assertEqual(self.run_(FarmTask().start_recall_home(client)), "")
        self.assertEqual((client.applied, client.fired), ([ROD], [(0, ROD)]))


    def test_other_devices_fire_by_their_own_tag_too(self):
        from .tasks import InventoryCapabilityTask
        rod = Item(31, item_type=c.TYPE_ROD, name="rod of cure poison (lvl 5)",
                   quality=80, condition=80)
        for readied in (False, True):
            client = Server(rod)
            rod.flags = c.ITEM_APPLIED if readied else 0
            client.ranged = 31 if readied else 0
            task = InventoryCapabilityTask(InventoryCapabilityTask.PURPOSE_POISON)
            for _ in range(3):
                self.run_(task.tick(client))
                self.now += 0.5
            self.assertIn(("fire", 31), client.sent)


class BowFarmTests(Clocked):
    """When she shoots, and when the bow goes away."""

    def farm(self, *items, safe=True, **more):
        client = Server(*(items or (short_bow(), arrows(), recall_rod(), skill(5))), **more)
        farm = FarmTask(zone="/farm", patrol=[], allow_launchers=False)
        farm.map_node = node = MapNode("/farm", width=48, height=48)
        node.terrain = {(x, y): 1 for x in range(48) for y in range(48)}
        farm.outclassed_ids = lambda client, threats, futile=None, packs=True, gap=10: {
            entry[3].target_id for entry in threats if entry[3].name == "old wolf"}
        farm.passers_by = lambda client, threats: ({}, None)
        farm.bow_spot_safe = lambda client: safe
        client.see(5, 2)
        farm.remember_engagement(client, 13, 10, 100)
        return client, farm

    def ticks(self, client, farm, count, step=0.5):
        for _ in range(count):
            self.now += step
            self.run_(farm.tick(client))

    def shots(self, client):
        return [shot for shot in client.fired if shot[1] == BOW]

    def test_she_readies_the_bow_once_and_shoots_until_the_kill(self):
        client, farm = self.farm()
        self.ticks(client, farm, 12)
        self.assertEqual(client.applied, [ARROWS, BOW])
        self.assertGreaterEqual(len(self.shots(client)), 3)
        self.assertNotIn(("combat", True), client.sent)
        # Nor does a throttled tick let a hit turn her sword on.
        self.now += 0.1
        farm._last_action = self.now
        self.run_(farm.tick(client))
        self.assertTrue(caster_combat_hold(client))
        self.assertEqual([entry for entry in client.sent if entry[0] == "move"], [])
        # The kill: one record, and the bow goes away.
        client.state.stats["hp"] -= 20
        self.ticks(client, farm, 1)
        client.unsee(5, 2)
        client.state.add_message(0, "ffffff", "You killed old wolf with arrow.")
        self.ticks(client, farm, 1)
        self.assertEqual(client.ranged, 0)
        record, = client.said("bow-training")
        self.assertRegex(record, r"^killed: target=old wolf archery=5 shots=\d+ seconds=\d+ "
                                 r"health-lost=20 distance=5 ")

    def corpse(self, client, dx, dy):
        client.state.map.tile(8 + dx, 8 + dy).objects[2] = MapObject(
            2, 1, 0, 0, name="corpse of old wolf")

    def kill(self, client, farm, dx=5, dy=2):
        client.unsee(dx, dy)
        client.state.add_message(0, "ffffff", "You killed old wolf with arrow.")

    def test_a_kill_s_corpse_is_queued_again_on_a_square_given_up_before(self):
        # Live on 2026-12-27 at 23:24:43: the corpse with 62 arrows was not.
        client, farm = self.farm()
        key = ("/farm", 25, 22)
        farm._ignored_corpse_tiles.add(key)
        self.ticks(client, farm, 6)
        # Four of five tries spent on an older corpse there are no tries less.
        farm._suspected_corpse_tiles[key] = (0.0, 4)
        self.kill(client, farm)
        farm.observe_engaged_target(client, [])
        self.assertEqual(farm._suspected_corpse_tiles[key][1], 0)
        self.assertNotIn(key, farm._ignored_corpse_tiles)

    def test_no_other_target_before_the_arrows_are_back(self):
        client, farm = self.farm()
        client.use_up = True
        self.ticks(client, farm, 8)
        shot = len(self.shots(client))
        self.assertGreaterEqual(shot, 3)
        client.state.items[SKILL].extra["experience"] = 250
        self.kill(client, farm)
        farm.observe_engaged_target(client, [])
        client.see(3, 0, target_id=101)
        entry = lambda: farm.bow_training_shot(client, 1.0)
        self.assertIsNone(entry())
        farm._track_arrows(client, self.now)
        self.assertEqual(client.said("bow-arrows"), [])
        client.state.items[ARROWS].quantity += shot
        farm._track_arrows(client, self.now)
        self.assertEqual(client.said("bow-arrows"), [
            "collected: target=old wolf lost=0 of 100 archery-xp=250"])
        self.assertIsNotNone(entry())

    def test_arrows_that_do_not_come_back_are_counted(self):
        for emptied, wait, result in ((True, 4.0, "corpse done"),
                                      (False, 61.0, "not collected in time")):
            client, farm = self.farm()
            client.use_up = True
            self.ticks(client, farm, 8)
            shot = len(self.shots(client))
            self.kill(client, farm)
            farm.observe_engaged_target(client, [])
            if emptied:
                farm._suspected_corpse_tiles.clear()
            farm._track_arrows(client, self.now)
            self.now += wait
            farm._track_arrows(client, self.now)
            self.assertRegex(client.said("bow-arrows")[-1],
                             rf"^{result}: target=old wolf lost={shot} of 100 .* load=\d+%$")
            self.assertIsNone(farm._arrows_out)

    def test_a_target_killed_while_she_fights_another_is_looted_too(self):
        client, farm = self.farm()
        self.ticks(client, farm, 6)
        farm._engaged_target = None
        farm._track_arrows(client, self.now)
        client.unsee(5, 2)
        self.corpse(client, 5, 2)
        farm._track_arrows(client, self.now)
        self.assertFalse(farm._arrows_out.died_at)      # out of view a moment
        self.now += 2.0
        farm._track_arrows(client, self.now)
        self.assertIn(("/farm", 25, 22), farm._suspected_corpse_tiles)
        self.assertTrue(farm._arrows_out.died_at)
        # Farther than other corpses, for her arrows.
        self.assertEqual(farm._corpse_probe_range(("/farm", 25, 22)), 15)
        self.assertEqual(farm._corpse_probe_range(("/farm", 1, 1)), 7)

    def test_the_wait_for_arrows_ends_by_itself(self):
        # Through the farm's own ticks: the next target is shot in the end.
        client, farm = self.farm()
        self.ticks(client, farm, 6)
        client.state.items[ARROWS].quantity = 97
        self.kill(client, farm)
        farm.observe_engaged_target(client, [])
        client.see(3, 0, target_id=101)
        farm.remember_engagement(client, 11, 8, 101)
        before, start = len(self.shots(client)), self.now
        while len(self.shots(client)) == before and self.now - start < 90.0:
            self.ticks(client, farm, 1)
        self.assertGreater(self.now - start, 2.0)
        self.assertLessEqual(self.now - start, 65.0)
        self.assertGreater(len(self.shots(client)), before)
        self.assertIn("lost=3 of 100", client.said("bow-arrows")[0])

    def test_a_target_seen_again_beside_an_old_corpse_is_alive(self):
        client, farm = self.farm()
        self.ticks(client, farm, 6)
        farm._track_arrows(client, self.now)
        client.unsee(5, 2)
        self.corpse(client, 5, 2)
        self.now += 2.0
        farm._track_arrows(client, self.now)
        self.assertTrue(farm._arrows_out.died_at)
        client.see(4, 1)
        farm._track_arrows(client, self.now)
        self.assertEqual((farm._arrows_out.died_at, farm._arrows_out.key),
                         (0.0, ("/farm", 24, 21)))
        self.now += 10.0
        farm._track_arrows(client, self.now)
        self.assertEqual(client.said("bow-arrows"), [])
        # Its real death counts, and where.
        farm._arrows_out.died_at, farm._arrows_out.key = 1.0, ("/farm", 1, 1)
        farm.remember_engagement(client, 12, 9, 100)
        self.kill(client, farm, 4, 1)
        farm.observe_engaged_target(client, [])
        self.assertEqual((farm._arrows_out.died_at, farm._arrows_out.key),
                         (self.now, ("/farm", 24, 21)))

    def test_she_walks_farther_for_a_corpse_with_her_arrows(self):
        for hers in (True, False):
            client, farm = self.farm()
            self.ticks(client, farm, 6)
            self.kill(client, farm)
            farm.observe_engaged_target(client, [])
            key = ("/farm", 32, 20)
            farm._suspected_corpse_tiles = {key: (self.now, 0)}
            farm._arrows_out.key = key if hers else ("/farm", 1, 1)
            client.sent.clear()
            self.now += 1.0
            self.assertEqual(farm.corpse_probe_pending(client), hers)
            with mock.patch.object(farm, "under_hostile_contact", return_value=False), \
                    mock.patch.object(farm, "patrol_step_direction", return_value=3):
                self.assertEqual(self.run_(farm.loot_nearby(client)), hers)
            self.assertEqual(client.sent, [("move", 3)] if hers else [])

    def test_a_target_that_gets_away_holds_nothing(self):
        client, farm = self.farm()
        self.ticks(client, farm, 6)
        client.unsee(5, 2)
        client.see(3, 0, target_id=101)
        self.assertIsNotNone(farm.bow_training_shot(client, 1.0))
        self.now += 121.0
        farm._track_arrows(client, self.now)
        self.assertRegex(client.said("bow-arrows")[0], "^target not killed: ")

    def test_the_next_arrow_goes_when_the_timer_ends(self):
        client, farm = self.farm()
        self.ticks(client, farm, 6)
        client.state.stats["action_time"] = 1.5
        client.state.stat_observed_at["action_time"] = self.now
        farm._bow_fight.shot_at = self.now
        self.now += 0.1
        self.run_(farm.tick(client))
        self.assertAlmostEqual(client.engine_wake_at, self.now - 0.1 + 1.5 + 0.125)
        before = len(self.shots(client))
        self.now = client.engine_wake_at + 0.001
        self.run_(farm.tick(client))
        self.assertEqual(len(self.shots(client)), before + 1)

    def test_she_says_what_is_missing_from_the_kit(self):
        for items, why in (((arrows(),), "no short bow with her"),
                           ((short_bow(), arrows(19)), "fewer than 20 arrows with her")):
            client, farm = self.farm(*items, recall_rod(), skill(5))
            self.refuses(client, farm)
            self.assertEqual(client.said("bow-training-no"), [why])
        client, farm = self.farm(arrows(), recall_rod(), skill(40))
        self.refuses(client, farm)
        self.assertEqual(client.said("bow-training-no"), [])

    def refuses(self, client, farm, count=6):
        """She fights without the bow."""
        self.ticks(client, farm, count)
        self.assertEqual((self.shots(client), client.ranged), ([], 0))

    def test_no_bow_without_every_condition(self):
        kit = (short_bow(), arrows(), recall_rod(), skill(5))

        def with_(index, item):
            return tuple(item if n == index else dataclasses.replace(other)
                         for n, other in enumerate(kit))
        cases = {
            "cursed bow": with_(0, short_bow(flags=c.ITEM_CURSED)),
            "damned bow": with_(0, short_bow(flags=c.ITEM_DAMNED)),
            "unpaid bow": with_(0, short_bow(flags=c.ITEM_UNPAID)),
            "unidentified bow": with_(0, short_bow(quality=255)),
            "bow above her archery": with_(0, short_bow(required_level=6)),
            "long bow": with_(0, short_bow(name="long bow +4")),
            "cursed arrows": with_(1, arrows(flags=c.ITEM_CURSED)),
            "19 arrows": with_(1, arrows(19)),
            "no rod": with_(2, Item(40, name="rock")),
            "an empty rod's stand-in, a wand": with_(2, Item(
                41, item_type=c.TYPE_WAND, name="wand of word of recall (lvl 12)",
                quality=80, condition=80)),
            "archery 40": with_(3, skill(40)),
        }
        for name, items in cases.items():
            with self.subTest(name):
                self.refuses(*self.farm(*items))
        with self.subTest("the spot's bow rating fails"):
            self.refuses(*self.farm(safe=False))
        with self.subTest("no rating is asked for: a visited or hunted place"):
            client, farm = self.farm()
            farm.bow_spot_safe = None
            self.refuses(client, farm)
        with self.subTest("a second monster in view"):
            client, farm = self.farm()
            client.see(-7, 0, 200)
            self.refuses(client, farm)
        with self.subTest("a strong monster"):
            client, farm = self.farm()
            client.see(5, 2, name="young drake")
            self.refuses(client, farm)
        with self.subTest("a wall in the flight path"):
            client, farm = self.farm()
            farm.map_node.blocked = {(23, 21), (23, 22), (22, 21), (22, 20), (22, 22)}
            self.refuses(client, farm)
        with self.subTest("a fielded caster"):
            client, farm = self.farm()
            farm.fielded_caster = True
            self.assertIsNone(farm.bow_training_shot(client, 1.0))
        with self.subTest("at her heal line"):
            client, farm = self.farm()
            self.assertIsNone(farm.bow_training_shot(client, farm.safety.heal_below))
            self.assertIsNotNone(farm.bow_training_shot(client, farm.safety.heal_below + 0.09))

    def test_she_shoots_what_cannot_be_above_her_level(self):
        # Live: every farm's spawns could roll more than ten levels below
        # her or higher, so she carried the bow and never shot.
        for name, difficulty, level, shoots in (
                ("the highest roll is her level", 53, 70, True),
                ("the highest roll is one above", 54, 70, False),
                ("as authored", 0, 70, True), ("authored above her", 0, 59, False)):
            with self.subTest(name):
                client, farm = self.farm(level=level)
                graph = WorldGraph()
                graph.nodes["/farm"] = node = farm.map_node
                node.difficulty = difficulty
                graph.monster_levels = {"old wolf": 60}
                if difficulty:
                    graph.map_rerolled_monsters = {"/farm": {"old wolf"}}
                farm.outclassed_ids = functools.partial(
                    NavigateThenTask.outclassed_in, graph=graph)
                self.assertEqual(farm.bow_training_shot(client, 1.0) is not None, shoots)
                # What counts as weak elsewhere is as before.
                entry = next((5, x, y, obj) for x, y, obj in
                             client.state.map.targets(friendly=False))
                self.assertEqual(farm.weak_threat_count(client, [entry]), 0)
        with self.subTest("she says why, once in half an hour"):
            for reason, more, change in (
                    ("old wolf casts, or may be above her level", {},
                     lambda farm: setattr(farm, "outclassed_ids", lambda *a, **k: set())),
                    ("no recall by rod here", {"items": (
                        short_bow(), arrows(), skill(5))}, lambda farm: None),
                    ("her spot is not rated safe with the bow", {"safe": False},
                     lambda farm: None)):
                client, farm = self.farm(*more.pop("items", ()), **more)
                change(farm)
                for wait in (0, 10, 1800):
                    self.now += wait
                    self.assertIsNone(farm.bow_training_shot(client, 1.0))
                self.assertEqual(client.said("bow-training-no"), [reason] * 2)
        with self.subTest("a caster of the map"):
            client, farm = self.farm(level=90)
            graph = WorldGraph()
            graph.nodes["/farm"] = farm.map_node
            graph.monster_levels = {"old wolf": 60}
            farm.outclassed_ids = functools.partial(
                NavigateThenTask.outclassed_in, graph=graph)
            self.assertIsNotNone(farm.bow_training_shot(client, 1.0))
            with mock.patch("%s.area_caster_identities" % NavigateThenTask.__module__,
                            lambda node, near: {"old wolf"}):
                self.assertIsNone(farm.bow_training_shot(client, 1.0))

    def test_a_shot_needs_the_target_within_nine_squares(self):
        client, farm = self.farm()
        client.state.map.width = client.state.map.height = 25
        client.unsee(5, 2)
        for distance, allowed in ((9, True), (10, False)):
            client.state.map.tile(12 + distance, 12).objects[3] = MapObject(
                3, 1, 0, 0, name="old wolf", target_id=100, target_hp=100)
            self.assertEqual(farm.bow_training_shot(client, 1.0) is not None, allowed)
            client.state.map.tile(12 + distance, 12).objects.clear()

    def test_a_second_monster_puts_the_bow_away_at_once_and_once(self):
        client, farm = self.farm()
        self.ticks(client, farm, 6)
        self.assertEqual(client.ranged, BOW)
        client.see(-7, 0, 200)
        client.deaf = {BOW}
        self.ticks(client, farm, 3)
        self.assertEqual(client.applied.count(BOW), 2)
        self.assertEqual(client.ranged, 0)

    def test_the_bow_goes_away_before_she_heals_or_flees(self):
        client, farm = self.farm()
        self.ticks(client, farm, 6)
        client.state.stats["hp"] = int(700 * farm.safety.flee_below) - 1
        self.ticks(client, farm, 1)
        self.assertEqual(client.ranged, 0)

    def test_the_bow_waits_for_an_open_recall_and_a_readied_rod(self):
        client, farm = self.farm()
        client.recall_unanswered_until = self.now + 2.0
        self.assertTrue(recall_open(client))
        self.assertIsNone(farm.bow_training_shot(client, 1.0))
        client.recall_unanswered_until = 0.0
        client.decision_history = [{"time": time.time(), "action": "emergency-recall"}]
        self.assertIsNone(farm.bow_training_shot(client, 1.0))
        client.decision_history = []
        # Her rod is readied, and its put-away not answered yet.
        self.run_(client.apply(ROD))
        client.applied.clear()
        shot = farm.bow_training_shot(client, 1.0)
        self.assertFalse(self.run_(farm.bow_training_step(client, shot)))
        self.assertEqual(client.applied, [])

    def test_a_refused_bow_is_applied_once_and_left_alone(self):
        client, farm = self.farm()
        client.refuses = {BOW}
        self.ticks(client, farm, 20)
        self.assertEqual(client.applied.count(BOW), 1)
        self.assertEqual(client.fired, [])
        record, = client.said("bow-training")
        self.assertTrue(record.startswith("refused short bow +4"))
        self.assertIn(("combat", True), client.sent)

    def test_a_very_slow_kill_goes_on_while_its_health_falls(self):
        client, farm = self.farm()
        client.use_up = True
        for _ in range(1000):
            if client.state.items[ARROWS].quantity <= 3:
                break
            client.see(5, 2, hp=client.state.items[ARROWS].quantity)
            self.ticks(client, farm, 1)
        # Minutes, one kill, still shooting below the twenty arrows a new
        # one needs, and nothing recorded yet.
        self.assertEqual((client.ranged, client.said("bow-training")), (BOW, []))
        self.assertEqual(len(self.shots(client)), 97)
        client.unsee(5, 2)
        client.see(5, 2, 200)
        self.assertIsNone(farm.bow_training_shot(client, 1.0))

    def test_a_monster_that_comes_and_goes_puts_the_bow_away_each_time(self):
        client, farm = self.farm()
        self.ticks(client, farm, 6)
        client.see(-7, 0, 200)
        self.ticks(client, farm, 1, step=0.35)
        self.assertEqual(client.ranged, 0)
        client.unsee(-7, 0)
        for _ in range(6):
            self.ticks(client, farm, 1, step=0.35)
            if client.ranged == BOW:
                break
        self.assertEqual(client.ranged, BOW)
        client.see(-1, 0, 200)
        self.ticks(client, farm, 1, step=0.35)
        self.assertEqual(client.ranged, 0)

    def test_a_kill_with_her_sword_is_not_recorded_as_the_bow_s(self):
        client, farm = self.farm()
        self.ticks(client, farm, 6)
        client.see(-7, 0, 200)
        self.ticks(client, farm, 2)
        client.unsee(5, 2)
        client.state.add_message(0, "ffffff", "You killed old wolf.")
        self.ticks(client, farm, 1)
        record, = client.said("bow-training")
        self.assertTrue(record.startswith("finished without the bow: "), record)

    def test_a_target_her_arrows_do_not_hurt_is_left_to_her_weapon(self):
        client, farm = self.farm()
        self.ticks(client, farm, int(farm.BOW_NO_PROGRESS_SECONDS * 2) + 20)
        record, = client.said("bow-training")
        self.assertTrue(record.startswith("gave up"))
        self.assertEqual(client.ranged, 0)
        self.assertIn(("combat", True), client.sent)

    def test_health_about_her_heal_line_does_not_swap_the_bow_in_and_out(self):
        client, farm = self.farm()
        line = farm.safety.heal_below
        self.assertIsNone(farm.bow_training_shot(client, line + 0.05))
        self.ticks(client, farm, 6)
        self.assertEqual(client.ranged, BOW)
        # In hand it stays down to the line.
        self.assertIsNotNone(farm.bow_training_shot(client, line + 0.01))
        for tick in range(40):
            client.state.stats["hp"] = int(700 * (line + (0.02 if tick % 4 < 2 else -0.02)))
            self.ticks(client, farm, 1)
        self.assertEqual(client.applied.count(BOW), 2)  # out once, away once
        self.assertEqual(client.ranged, 0)

    def test_no_bow_below_what_the_next_burst_needs(self):
        client, farm = self.farm()
        with mock.patch.object(farm, "heal_first", lambda *args, **more: 0.97):
            self.assertIsNone(farm.bow_training_shot(client, 0.96))
            self.assertIsNotNone(farm.bow_training_shot(client, 0.97))

    def test_another_player_is_no_target_and_never_named(self):
        client, farm = self.farm(safe=False)
        client.see(5, 2, name="Some Player")
        with mock.patch("%s.other_player" % FarmTask.__module__, lambda client, obj: True):
            self.assertIsNone(farm.bow_training_shot(client, 1.0))
        self.assertEqual(client.said("bow-training-no"), [])

    def test_a_kill_her_weapon_ends_is_no_measure_of_the_spot(self):
        client, farm = self.farm()
        self.ticks(client, farm, 40)
        self.assertTrue(farm.bow_training_now(client))
        client.state.stats["hp"] = int(700 * (farm.safety.heal_below - 0.05))
        # The fight goes on for BOW_FIGHT_GAP_SECONDS without a shot, then
        # is over as a training kill, but its target is worn down.
        self.ticks(client, farm, 16)
        self.assertEqual(client.said("bow-training"), [])
        self.ticks(client, farm, 10)
        self.assertEqual(len(client.said("bow-training")), 1)
        self.assertTrue(farm.bow_training_now(client))
        client.unsee(5, 2)
        farm._engaged_target = None
        self.assertTrue(farm.bow_training_now(client))
        self.now += farm.BOW_IDLE_SECONDS + 0.1
        self.assertFalse(farm.bow_training_now(client))
        # One she let go of, still in view, does not stop the measure for good.
        client.see(5, 2)
        farm._bow_worn = (100, 0.0, self.now)
        for seconds, worn in ((30, True), (29, True), (10, False)):
            self.now += seconds
            self.assertIs(farm.bow_training_now(client), worn)

    def test_a_kill_s_time_is_no_measure_of_the_spot(self):
        circuit = FarmCircuitTask(WorldGraph(), [("/farm", "wolf")])
        circuit.analyzer_driven, circuit._objective = True, "xp"
        circuit.clock = lambda: self.now
        circuit.child = types.SimpleNamespace(
            navigation=types.SimpleNamespace(destination="/farm"))
        circuit.spot = {"path": "/farm", "name": "Farm"}
        client, farm = self.farm()
        for fight, worn, seconds in ((None, 0, 5.0), (object(), 0, 0.0), (None, 100, 0.0)):
            client.state.farm_xp_yield = {}
            circuit._yield_at = None
            farm._bow_fight, farm._bow_worn = fight, (worn, 0.0, self.now)
            for _ in range(2):
                circuit._observe_underperforming_spot(client, farm)
                self.now += 5.0
            entry = client.state.farm_xp_yield.get("/farm", {})
            self.assertAlmostEqual(entry.get("seconds", 0.0), seconds)


class BowQuestTests(Clocked):
    def test_a_quest_farm_never_pulls_with_the_training_bow(self):
        client = Server(short_bow(), arrows(), recall_rod(), skill(5))
        for allowed in (False, True):
            farm = FarmTask(zone="/farm", target="wolf", item="fang", quantity=3,
                            patrol=[], allow_launchers=allowed)
            client.applied.clear()
            client.see(5, 0)
            for _ in range(8):
                self.now += 0.5
                self.run_(farm.tick(client))
            self.assertEqual(BOW in client.applied, allowed)


class BowBuildTests(unittest.TestCase):
    LEVELS = {"firestorm": 15}

    def state(self, *items):
        return Server(Item(1, item_type=c.TYPE_WEAPON, name="sword"),
                      Item(2, item_type=c.TYPE_SKILL, name="slash weapons",
                           extra={"level": 60}), *items).state

    def test_carrying_the_bow_does_not_change_her_build(self):
        state = self.state(short_bow(), arrows(), skill(5))
        ratings = {"melee": {"xp_hour": 100, "encounter_safety": 0.9},
                   "bow": {"xp_hour": 900, "encounter_safety": 0.99}}
        self.assertIn("bow", builds.fieldable(state, self.LEVELS))   # it is rated
        for current in ("melee", "bow"):
            choice = builds.choose(state, "/farm", ratings, {}, self.LEVELS, current=current)
            self.assertEqual(choice.build, "melee")
            bounds = {name: bound for name, bound, _ in
                      builds.choice_options(ratings, choice, current=current)}
            self.assertEqual(bounds["bow"], "unfinished-build")
        owner = builds.choose(state, "/farm", ratings, {"/farm": "bow"}, self.LEVELS)
        self.assertEqual(owner.build, "bow")

    def test_the_bow_is_rated_at_her_archery_and_without_her_shield(self):
        def examined(item, **base):
            item.extra["gear_examine"] = {"name": item.name, "base": base}
            return item
        shield = examined(Item(5, item_type=c.TYPE_SHIELD, name="tower shield", quality=90,
                               condition=100, flags=c.ITEM_APPLIED),
                          ac=9, block=20, protections=[["slash", 10]])
        base = farm_analyzer.CombatProfile(
            skill="slash weapons", skill_level=60, attack="slash", damage=140,
            weapon_class=80, weapon_speed=2.0, character_level=70, max_health=700,
            speed=1.0, armour_class=100, protections=(("slash", 40),),
            max_aggro_pack=2, combat_style="melee", healing_per_second=9.0)

        def profile(level, *more):
            client = Server(
                examined(short_bow(condition=80), wc=4, dam=0, delay=0.625),
                examined(arrows(condition=100), wc=1, dam=2), skill(level), *more)
            client.state.equipment[c.EQUIP_SHIELD] = 5
            return farm_analyzer.build_profile(client, "bow", "", base, {}, {}, {})
        first, later = profile(1, shield), profile(20, shield)
        self.assertEqual((first.damage, later.damage), (6, 34))     # 6 x (0.75 + level / 4)
        self.assertEqual((first.armour_class, first.protections), (91, (("slash", 30),)))
        self.assertAlmostEqual(first.weapon_speed, 1.5)
        self.assertEqual((first.combat_style, first.max_aggro_pack, first.skill_level),
                         ("melee", farm_analyzer.SINGLE_TARGET_MAX_AGGRO_PACK, 1))
        # The server rolls no to-hit for an arrow.
        self.assertGreaterEqual(first.weapon_class, 1000)
        # A shield whose numbers are unknown: not rated, so no bow.
        with mock.patch.object(farm_analyzer, "shield_stats", return_value=None):
            self.assertIsNone(profile(1, shield))

    def test_only_a_known_passing_rating_clears_the_spot(self):
        circuit = FarmCircuitTask(WorldGraph(), [("/farm", "wolf")])
        good = {"analyzer_schema_version": farm_analyzer.ENCOUNTER_SCHEMA,
                "encounter_applied": True, "encounter_safety": 0.80, "worst_pack": 6}
        for rating, safe in ((good, True), (dict(good, encounter_safety=0.79), False),
                             (dict(good, worst_pack=6.1), False),
                             (dict(good, worst_pack=None), False),
                             (dict(good, encounter_applied=False), False), (None, False)):
            client = types.SimpleNamespace(farm_analyzer=types.SimpleNamespace(
                spot_ratings=lambda spot, rating=rating: {"melee": good, "bow": rating}))
            self.assertEqual(circuit._bow_spot_safe(client), safe, rating)
        self.assertFalse(circuit._bow_spot_safe(types.SimpleNamespace()))


    def test_only_her_own_spot_s_farm_trains(self):
        graph = WorldGraph()
        graph.nodes["/farm"] = MapNode("/farm", width=24, height=24)

        def rule(build="melee", spell="", **trip):
            circuit = FarmCircuitTask(graph, [("/farm", "wolf")])
            circuit._auto_combat_build, circuit._build_name = True, build
            circuit.combat_spell = spell
            return circuit._farm_trip("/farm", "wolf", **trip).task.bow_spot_safe
        self.assertIsNotNone(rule())
        self.assertIsNone(rule(rating={"path": "/farm"}))
        self.assertIsNone(rule(build="bow"))
        self.assertIsNone(rule(spell="magic bullet"))


class BowStorageTests(Clocked):
    """The kit from her chest, and back into it."""

    def circuit(self):
        circuit = FarmCircuitTask(WorldGraph(), [("/farm", "wolf")])
        circuit._auto_combat_build = True
        return circuit

    def wants(self, client, *chest, circuit=None):
        circuit = circuit or self.circuit()
        for item in chest:
            client.state.place_item(item, 99)
        wants = circuit._chest_wants(client, list(chest))
        return {tag: circuit._chest_most.get(tag) for tag in wants}

    def test_a_visit_takes_her_best_short_bow_and_two_hundred_arrows(self):
        chest = (short_bow(50, "short bow +1"), short_bow(51), arrows(339, 52),
                 short_bow(53, "short bow +5", flags=c.ITEM_CURSED))
        self.assertEqual(self.wants(Server(skill(1)), *chest), {51: 1, 52: 200})
        # Topped up once twenty are missing, not for a few.
        self.assertEqual(self.wants(Server(skill(1), short_bow(), arrows(170)), *chest),
                         {52: 30})
        self.assertEqual(self.wants(Server(skill(1), short_bow(), arrows(190)), *chest), {})
        # Small stacks stay, but for arrows that return: those come first.
        self.assertEqual(self.wants(
            Server(skill(1)), short_bow(50), arrows(9, 52), arrows(150, 53),
            arrows(3, 54, "elm arrows +1 of returning"),
            arrows(2, 55, "ash arrows of greater returning")), {50: 1, 53: 150, 54: 3})

    def test_she_fetches_the_kit_again_without_a_restart(self):
        # Live on 2026-12-27: out of arrows, she put the bow away, and 255
        # arrows at home stayed there.
        chest = (short_bow(50), arrows(254, 52))
        client = Server(skill(5))
        self.circuit()._bow_spot_safe(client)
        self.assertEqual(self.wants(client, *chest), {50: 1, 52: 200})
        # Put away by an earlier visit, too; what this one put in stays.
        client, circuit = Server(skill(5)), self.circuit()
        circuit._deposited_tags = {50: (70, "short bow +4"), 52: (70, "arrow")}
        self.assertEqual(self.wants(client, *chest, circuit=circuit), {50: 1, 52: 200})
        client, circuit = Server(skill(5)), self.circuit()
        circuit._storage_deposit = types.SimpleNamespace(sent_tags={50, 52})
        self.assertEqual(self.wants(client, *chest, circuit=circuit), {})

    def test_a_looted_spare_bow_does_not_become_her_kit(self):
        chest = (short_bow(50), arrows(254, 52))
        spare = short_bow(name="spruce short bow", quality=80, condition=80)
        client = Server(skill(5), dataclasses.replace(spare))
        self.assertEqual(self.wants(client, *chest), {50: 1, 52: 200})
        # Nor when the better one lies in another container.
        stored = [{
            "name": "short bow +4", "type": c.TYPE_BOW, "quantity": 1, "quality": 90,
            "condition": 90, "weight": 1.3, "identified": True, "cursed": False,
            "magical": True, "required_level": 0, "sets": []}]
        client = Server(skill(5), dataclasses.replace(spare))
        client.state.apartment_storage = stored
        self.assertEqual(self.wants(client, arrows(254, 52)), {})
        # The one she just took out for her kit is hers before its arrows
        # come, in a later batch: another as good stays.
        client, circuit = Server(skill(5)), self.circuit()
        self.assertEqual(self.wants(client, *chest, short_bow(51), circuit=circuit),
                         {50: 1, 52: 200})
        client.state.place_item(client.state.items[50], ME)
        client.state.apartment_storage = stored
        self.assertEqual(self.wants(client, short_bow(51), arrows(254, 52),
                                    circuit=circuit), {52: 200})
        # The kit she is using is topped up, whatever lies at home.
        client = Server(skill(5), dataclasses.replace(spare), arrows(60))
        self.assertEqual(self.wants(client, *chest), {52: 140})

    def test_a_plain_training_bow_is_kept_and_not_sold(self):
        for count in (19, 1):
            client = Server(skill(5), arrows(count, quality=80),
                            short_bow(name="spruce short bow", quality=80, condition=80))
            client.state.apartment_storage = [{
                "name": "spruce long bow", "type": c.TYPE_BOW, "quantity": 1,
                "quality": 95, "condition": 95, "weight": 1.5, "identified": True,
                "cursed": False, "magical": False, "required_level": 0, "sets": []}]
            circuit = self.circuit()
            self.assertNotIn(BOW, {item.tag for item in circuit._identified_junk(client)})
            self.assertEqual({item.tag for item in circuit._find_storable(client, False)},
                             set())
            # Too few to shoot, another build's visit takes both home.
            circuit._build_name = "aoe"
            self.assertEqual({item.tag for item in circuit._find_storable(client, False)},
                             {BOW, ARROWS})
            # With one as good at home, a looted one is a spare, and sold.
            client.state.apartment_storage[0]["name"] = "short bow +4"
            self.assertIn(BOW, {item.tag for item in self.circuit()._identified_junk(client)})

    def test_looted_arrows_beyond_two_hundred_go_home(self):
        client = Server(skill(5), short_bow(), arrows(200), arrows(300, 30), arrows(250, 31))
        self.assertEqual({item.tag for item in self.circuit()._find_storable(client, False)},
                         {ARROWS, 31})
        client.state.items[ARROWS].flags |= c.ITEM_APPLIED
        self.assertEqual(builds.training_tags(client.state), {BOW, ARROWS})

    def test_a_stored_bow_alone_makes_no_build_change_trip(self):
        for before, now in (("melee", "aoe"), ("aoe", "melee")):
            client, circuit = Server(skill(5)), self.circuit()
            client.state.apartment_storage = [{
                "name": "short bow +4", "type": c.TYPE_BOW, "quantity": 1, "quality": 90,
                "condition": 90, "weight": 1.3, "identified": True, "cursed": False,
                "magical": True, "required_level": 0,
                "sets": ["melee:launcher", "caster:launcher"]}]
            circuit._build_name = now
            circuit._plan_swap(client, before,
                               before="caster" if before == "aoe" else "melee")
            self.assertEqual(circuit._swap_build, "", (before, now))

    def test_nothing_is_taken_without_the_whole_kit_the_room_or_the_need(self):
        self.assertEqual(self.wants(Server(skill(1)), short_bow(50)), {})
        self.assertEqual(self.wants(Server(skill(1)), arrows(339, 52)), {})
        self.assertEqual(self.wants(Server(skill(1)), short_bow(50), arrows(19, 52)), {})
        self.assertEqual(self.wants(Server(skill(40)), short_bow(50), arrows(339, 52)), {})
        # 65% of 100 kg: 2.3 kg of room holds the bow and 20 arrows, 2.2 not.
        for load, taken in ((62.69, {50: 1, 52: 20}), (62.8, {})):
            client = Server(skill(1), Item(60, name="rock", weight=load))
            self.assertEqual(self.wants(client, short_bow(50), arrows(339, 52)), taken)

    def test_a_part_of_a_stack_is_asked_for_once(self):
        client = Server(skill(1))
        chest = Item(99, item_type=c.TYPE_CONTAINER, name="chest", weight=1.0)
        client.state.place_item(chest, 0)
        stack = arrows(339, 52)
        client.state.place_item(stack, 99)
        task = RetrieveItemsTask("chest", select=lambda client, contents: {52},
                                 max_weight_ratio=0.8, most={52: 100})
        self.run_(task.tick(client))
        for _ in range(4):
            self.now += 1.0
            self.run_(task.tick(client))
        self.assertEqual(client.sent, [("take", 52, 100)])
        # The rest of the stack stays, under its own tag: done, not stuck.
        stack.quantity = 239
        self.now += 10.0
        self.run_(task.tick(client))
        self.assertEqual(task.status, TaskStatus.COMPLETE)
        self.assertEqual(len(client.sent), 1)

    def test_a_part_the_server_does_not_move_fails_the_visit(self):
        client = Server(skill(1))
        client.state.place_item(Item(99, item_type=c.TYPE_CONTAINER, name="chest"), 0)
        client.state.place_item(arrows(339, 52), 99)
        task = RetrieveItemsTask("chest", select=lambda client, contents: {52},
                                 most={52: 100})
        for _ in range(12):
            self.run_(task.tick(client))
            self.now += 1.0
        self.assertEqual(task.status, TaskStatus.FAILED)

    def test_she_keeps_the_kit_until_it_is_no_use_and_then_stores_it(self):
        for level, count, stored in ((1, 100, set()), (39, 20, set()),
                                     (1, 19, set()), (40, 100, {BOW, ARROWS})):
            with self.subTest(level=level, arrows=count):
                client = Server(skill(level), short_bow(), arrows(count))
                circuit = self.circuit()
                self.assertEqual({item.tag for item in circuit._find_storable(client, False)},
                                 stored)
                self.assertEqual({item.tag for item in circuit._identified_junk(client)} &
                                 {BOW, ARROWS}, set())
        # Never into her bag of holding meanwhile, where she could not use them.
        bag = Item(70, item_type=c.TYPE_CONTAINER, name="bag of holding", quality=80)
        with mock.patch("atrinik_bot.storage.bag_wanted", return_value=True), \
                mock.patch("atrinik_bot.storage.holds", return_value=True):
            for level, count, tag in ((1, 100, None), (1, 19, None), (40, 100, ARROWS)):
                client = Server(skill(level), short_bow(), arrows(count, quality=80), bag)
                found = self.circuit()._bag_fill_item(client, bag)
                self.assertEqual(found and found.tag, tag)

    def test_she_buys_arrows_on_the_way_home_when_she_and_her_chest_have_too_few(self):
        def stored(name, kind, count):
            return {"name": name, "type": kind, "quantity": count, "quality": 90,
                    "condition": 90, "weight": 0.05, "identified": True, "cursed": False,
                    "magical": False, "required_level": 0, "sets": []}
        bow, home = stored("short bow", c.TYPE_BOW, 1), stored("pine arrow", c.TYPE_ARROW, 60)
        small = stored("pine arrow of fire", c.TYPE_ARROW, 9)

        def due(*items, chest=(), wallet=10**9, level=5, build="melee"):
            client, circuit = Server(skill(level), *items), self.circuit()
            circuit._build_name = build
            client.state.apartment_storage = list(chest)
            with mock.patch("atrinik_bot.navigation.BuyShopUpgradeTask.wallet_value",
                            return_value=wallet):
                return circuit._arrows_due(client)
        self.assertEqual(due(short_bow(), arrows(38)), 162)
        self.assertEqual(due(arrows(38), chest=(bow, home, small)), 102)
        self.assertEqual(due(short_bow(), arrows(151)), 0)      # too few missing
        self.assertEqual(due(arrows(38)), 0)                    # no bow for them
        self.assertEqual(due(short_bow(), wallet=0), 0)
        self.assertEqual(due(short_bow(), level=40), 0)
        self.assertEqual(due(short_bow(), build="aoe"), 0)
        self.assertEqual(due(short_bow(), Item(60, name="rock", weight=60.0)), 0)
        # What the visit after it puts away makes room.
        plate = Item(60, item_type=c.TYPE_ARMOUR, name="Old plate mail", quality=90,
                     condition=90, weight=60.0, required_level=99)
        self.assertEqual(due(short_bow(), plate), 200)
        # But the arrows are carried there first.
        plate.weight = 90.0
        self.assertEqual(due(short_bow(), plate), 0)

    def test_she_steps_to_the_container_with_what_her_kit_lacks(self):
        def row(name, kind, count, spot):
            return {"name": name, "type": kind, "quantity": count, "quality": 90,
                    "condition": 90, "weight": 0.05, "identified": True, "cursed": False,
                    "magical": False, "required_level": 0, "sets": [], "spot": list(spot)}
        first, second, third = (1, 3), (3, 3), (5, 3)
        circuit, client = self.circuit(), Server(skill(5), arrows(10))
        circuit.clock = lambda: self.now
        client.state.map.path = "/home"
        client.state.apartment_storage = [row("short bow", c.TYPE_BOW, 1, second),
                                          row("arrow", c.TYPE_ARROW, 255, third)]
        circuit._full_spots[second] = self.now + 9999

        def visit(expected, puts_away):
            """One visit, as the circuit makes and ends it."""
            self.assertTrue(expected is first or circuit._needs_apartment_storage(client))
            task = circuit._new_apartment_storage(client)
            self.assertEqual(task.storage_spot, expected)
            self.assertEqual(task.task.predicate(client.state.items[SKILL]), puts_away)
            circuit._storage, task.tick = task, mock.AsyncMock()
            return task

        def end(task):
            task.status = TaskStatus.COMPLETE
            self.run_(circuit._tick_running_service_now(client))
            self.assertIsNone(circuit._storage)
        with mock.patch.object(circuit, "_spots", return_value=(first, second, third)), \
                mock.patch.object(circuit, "_container_at", return_value="chest"), \
                mock.patch.object(circuit, "_apartment", return_value="/home"), \
                mock.patch.object(circuit, "_sack_due", return_value=None), \
                mock.patch.object(circuit, "_storable_items", return_value=[
                    client.state.items[SKILL]]):
            # Her load goes away first, whatever holds the kit.
            end(visit(first, True))
            # Then the bow, alone: its arrows are in the third.
            task = visit(second, False)
            self.assertEqual(self.wants(client, short_bow(50), circuit=circuit), {50: 1})
            client.state.place_item(client.state.items[50], ME)
            end(task)
            task = visit(third, False)
            self.assertEqual(self.wants(client, arrows(255, 52), circuit=circuit), {52: 190})
            # Nothing came of it: no third step, and no trip for it.
            end(task)
            self.assertIsNone(circuit._kit_visit_spot(client))
            self.assertFalse(circuit._needs_apartment_storage(client))
            # Nor from elsewhere.
            end(visit(first, True))
            self.assertEqual(circuit._kit_visit_spot(client), third)
            client.state.map.path = "/farm"
            self.assertIsNone(circuit._kit_visit_spot(client))
            # Home again, her load goes first again.
            client.state.map.path = "/home"
            self.assertIsNone(circuit._kit_visit_spot(client))
            end(visit(first, True))
            self.assertEqual(circuit._kit_visit_spot(client), third)
            # Two steps at most, whatever the containers turn out to hold.
            client.state.map.path = "/farm"
            circuit._kit_visit_spot(client)
            client.state.map.path = "/home"
            with mock.patch.object(circuit, "_bow_kit_spot", side_effect=lambda client: (
                    third if circuit._storage is None or
                    circuit._storage.storage_spot != third else second)):
                end(visit(first, True))
                steps = 0
                while circuit._needs_apartment_storage(client) and steps < 9:
                    task = circuit._new_apartment_storage(client)
                    self.assertTrue(task.kit_step)
                    circuit._storage, task.tick = task, mock.AsyncMock()
                    retry = circuit._storage_retry_at
                    self.now += 5.0
                    end(task)
                    # The wait is the ordinary visit's.
                    self.assertEqual(circuit._storage_retry_at, retry)
                    steps += 1
                self.assertEqual(steps, 2)
            # A visit that ends at a full chest is followed by the step too.
            client.state.map.path = "/farm"
            circuit._kit_visit_spot(client)
            client.state.map.path = "/home"
            circuit._full_spots.update({second: self.now + 9999, third: self.now + 9999})
            task = visit(first, True)
            task.status, task.error = TaskStatus.FAILED, (
                DepositItemsTask.STORAGE_FULL + ": 1 item(s) not stored")
            self.run_(circuit._tick_running_service_now(client))
            self.assertEqual(circuit._kit_visit_spot(client), third)
            # A step that fails leaves the visit's long wait as it is.
            waits = (self.now + 9000.0, self.now + 9000.0)
            circuit._storage_retry_at, circuit._storage_backoff_until = waits
            task = visit(third, False)
            task.status, task.error = TaskStatus.FAILED, "storage items did not move"
            self.run_(circuit._tick_running_service_now(client))
            self.assertEqual((circuit._storage_retry_at, circuit._storage_backoff_until), waits)
            self.assertIsNone(circuit._kit_visit_spot(client))
            # While the next chest is open her load goes there first, if it is
            # worth a visit.
            for batch, step, swap in ((1, None, ""), (8, third, ""), (8, third, "melee")):
                circuit._full_spots = {second: self.now + 9999}
                circuit._kit_visit_due = False
                with mock.patch.object(circuit, "STORE_BATCH", batch):
                    task = visit(first, True)
                    # A build swap's trip can end the same way.
                    circuit._swap_build = circuit._storage_swap = swap
                    task.status, task.error = TaskStatus.FAILED, (
                        DepositItemsTask.STORAGE_FULL + ": 1 item(s) not stored")
                    self.run_(circuit._tick_running_service_now(client))
                    self.assertEqual(circuit._kit_visit_spot(client), step)
            circuit._full_spots.clear()
            # A build swap's trip is followed by it as well.
            circuit._kit_visits = 0
            circuit._new_swap_trip(client)
            self.assertEqual(circuit._kit_visits, 2)
            # With the kit in her pack, an ordinary visit is all.
            client.state.place_item(arrows(100, 53), ME)
            self.assertIsNone(circuit._kit_visit_spot(client))

    def test_the_kit_step_goes_for_the_better_bow_and_only_for_a_whole_kit(self):
        def row(name, kind, count, spot):
            return {"name": name, "type": kind, "quantity": count, "quality": 90,
                    "condition": 90, "weight": 0.05, "identified": True, "cursed": False,
                    "magical": False, "required_level": 0, "sets": [], "spot": list(spot)}
        bows, stack = (1, 3), (3, 3)
        circuit = self.circuit()
        # A looted spare is not her bow: the better one at home is.
        client = Server(skill(5), short_bow(60, "spruce short bow"))
        client.state.apartment_storage = [row("short bow +4", c.TYPE_BOW, 1, bows),
                                          row("arrow", c.TYPE_ARROW, 255, stack)]
        with mock.patch.object(circuit, "_spots", return_value=(bows, stack)):
            self.assertEqual(circuit._bow_kit_spot(client), bows)
            # With too few arrows for a kit, pack and chest together, none.
            client.state.apartment_storage[1]["quantity"] = 19
            self.assertIsNone(circuit._bow_kit_spot(client))
            client.state.place_item(arrows(1), ME)
            self.assertEqual(circuit._bow_kit_spot(client), bows)

    def test_stock_for_sale_leaves_room_for_a_kit_in_another_container(self):
        def row(name, kind, count, weight):
            return {"name": name, "type": kind, "quantity": count, "quality": 90,
                    "condition": 90, "weight": weight, "identified": True, "cursed": False,
                    "magical": False, "required_level": 0, "sets": [], "spot": [3, 3]}
        books = [Item(tag, item_type=c.TYPE_BOOK, name="old book", weight=4.0)
                 for tag in range(70, 90)]
        def taken(*rows, carried=()):
            circuit = self.circuit()
            client = Server(skill(5), *carried)
            client.state.apartment_storage = list(rows)
            circuit._storage = mock.Mock(storage_spot=(1, 3))
            with mock.patch.object(circuit, "_spots", return_value=((1, 3), (3, 3))), \
                    mock.patch("atrinik_bot.navigation.unused_stock",
                               side_effect=lambda client, here: list(here)):
                return len(self.wants(client, *books, circuit=circuit)), client
        full, client = taken()
        limit = client.state.stats["weight_limit"]
        self.assertEqual(full, int(0.65 * limit // 4))
        bow, stack = row("short bow", c.TYPE_BOW, 1, 2.0), row("arrow", c.TYPE_ARROW, 255, 0.05)
        # The bow and 200 arrows weigh 12: three books fewer.
        self.assertEqual(taken(bow, stack)[0], int((0.65 * limit - 12) // 4))
        # Only what she lacks counts, and nothing for no whole kit.
        self.assertEqual(taken(bow, stack, carried=(arrows(100),))[0],
                         int((0.65 * limit - 2 - 100 * arrows(1).weight) // 4))
        self.assertEqual(taken(bow)[0], full)

    def test_a_kit_step_comes_before_a_purchase(self):
        circuit, client = self.circuit(), Server(skill(5), short_bow())
        circuit._kit_visits = 2
        with mock.patch.object(circuit, "_arrows_due", return_value=100), \
                mock.patch.object(circuit, "_sack_due", return_value=None), \
                mock.patch.object(circuit, "_container_at", return_value="chest"), \
                mock.patch.object(circuit, "_kit_visit_spot", return_value=(3, 3)):
            self.assertEqual(circuit._new_apartment_storage(client).storage_spot, (3, 3))
        self.assertEqual(circuit._kit_visits, 1)

    def test_an_equal_bow_in_the_open_chest_is_left_there(self):
        client = Server(skill(5), short_bow(60), arrows(10))
        self.assertEqual(self.wants(client, short_bow(50), arrows(255, 52)), {52: 190})
        client = Server(skill(5), short_bow(60), arrows(10))
        self.assertEqual(self.wants(client, short_bow(50, "short bow +5"), arrows(255, 52)),
                         {50: 1, 52: 190})

    def test_no_arrows_are_bought_while_an_upgrade_is_put_away(self):
        client, circuit = Server(skill(5), short_bow()), self.circuit()
        with mock.patch("atrinik_bot.navigation.BuyShopUpgradeTask.wallet_value",
                        return_value=10**9):
            self.assertEqual(circuit._arrows_due(client), 200)
            client.state.apartment_restow = True
            self.assertEqual(circuit._arrows_due(client), 0)

    def test_of_two_equal_bows_the_carried_one_stays(self):
        client = Server(skill(5), short_bow(), arrows(10))
        client.state.apartment_storage = [{
            "name": "short bow +4", "type": c.TYPE_BOW, "quantity": 1, "quality": 90,
            "condition": 90, "weight": 1.3, "identified": True, "cursed": False,
            "magical": True, "required_level": 0, "sets": []}]
        circuit = self.circuit()
        self.assertEqual(circuit._bow_kit_tags(client), {BOW, ARROWS})
        self.assertLessEqual({BOW, ARROWS}, circuit._sale_policy(client).keep_tags)

    def test_an_arrow_purchase_is_one_trip_and_then_waits(self):
        client, circuit = Server(skill(5), short_bow()), self.circuit()
        circuit.clock = lambda: self.now
        with mock.patch("atrinik_bot.navigation.BuyShopUpgradeTask.wallet_value",
                        return_value=10**9):
            task = circuit._new_apartment_storage(client)
            self.assertEqual((task.arrow_trip, task.task.quantity), (200, 200))
            self.assertRegex("pine arrows", task.task.pattern)
            self.assertNotRegex("pine arrows +2", task.task.pattern)
            self.assertNotRegex("bow archery", task.task.pattern)
            task.status = TaskStatus.FAILED
            task.error = "shop purchase produced no item or payment feedback"
            # Through the circuit's own service tick, which ends the trip.
            circuit._storage = task
            task.tick = mock.AsyncMock()
            self.run_(circuit._tick_running_service_now(client))
            self.assertIsNone(circuit._storage)
            self.assertEqual(len(client.said("bow-arrows-not-bought")), 1)
            self.assertEqual(circuit._arrows_due(client), 0)
            self.assertIn("_arrow_retry_at", circuit.BACKOFF_ATTRIBUTES)
            self.now += circuit.ARROW_RETRY_SECONDS + 1
            self.assertEqual(circuit._arrows_due(client), 200)

    def test_arrows_that_return_are_shot_first_once_there_are_enough(self):
        name = "elm arrows of returning"
        for back, first in ((2, ARROWS), (3, 30)):
            client = Server(skill(5), short_bow(), arrows(100, flags=c.ITEM_APPLIED),
                            arrows(back, 30, name))
            self.assertEqual(builds.training_kit(client.state)[1][0].tag, first)
        # Readied, they are shot to the last one.
        client = Server(skill(5), short_bow(), arrows(100),
                        arrows(1, 30, name, flags=c.ITEM_APPLIED))
        self.assertEqual(builds.training_kit(client.state)[1][0].tag, 30)


if __name__ == "__main__":
    unittest.main()
