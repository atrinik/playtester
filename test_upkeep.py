"""Inventory upkeep: identify at a smith whose level covers the item, drop
ordinary provisions where food is obsolete, sell read lore books.

test_bot imports these cases, so the parallel runner (which loads only
test_bot) runs them too.
"""

from __future__ import annotations

import asyncio
import re
import time
import unittest
from unittest.mock import patch

from . import constants as c
from .model import GameState, InterfaceState, Item
from .navigation import (CONTENT_ROOT, IDENTIFY_SMITH_LEVELS, IDENTIFY_SMITHS,
                         FarmCircuitTask, MapNode, WorldGraph, identifiable,
                         identify_floors, identify_level_needed, identify_smith,
                         note_too_powerful, smith_fee, smith_unreachable,
                         unidentified_gear)
from .tasks import (InventoryPolicy, JunkPolicy, MassIdentifyTask, TaskStatus,
                    obsolete_food)


class _Client:
    """A bare client: her state, talks and recorded actions."""

    def __init__(self, bank: int = 20_000):
        self.state = GameState(phase="playing", player_tag=7)
        self.state.bank_balance = bank
        self.state.bank_balance_known = True
        self.talks: list[tuple[str, str]] = []
        self.actions: list[tuple[str, str]] = []

    async def talk(self, message, npc):
        self.talks.append((message, npc))

    def record_action(self, action, detail=""):
        self.actions.append((action, detail))


class SmithLevelTests(unittest.TestCase):
    def test_smith_table_matches_the_content_maps(self):
        # Every smith she uses is where the table says, at its level, and
        # runs the generic smith script (fee 200 + 50 x level).
        for name, path, (x, y), cost in IDENTIFY_SMITHS:
            with self.subTest(name):
                text = (CONTENT_ROOT / "maps" / path.lstrip("/")).read_text()
                block = re.search(
                    rf"x {x}\ny {y}\narch smith\n(?:type \d+\n)?name {re.escape(name)}\n"
                    rf"(?P<body>(?:(?!\narch ).)*\n)arch event_obj\nsub_type 6\n"
                    rf"race /python/generic/smith\.py\n", text, re.S)
                self.assertIsNotNone(block, f"{name} not at {path} {x},{y}")
                level = re.search(r"^level (\d+)$", block["body"], re.M)
                self.assertEqual(int(level[1]), IDENTIFY_SMITH_LEVELS[name])
                self.assertEqual(cost, smith_fee(IDENTIFY_SMITH_LEVELS[name]))
                self.assertEqual(cost, 200 + 50 * IDENTIFY_SMITH_LEVELS[name])
        # Cheapest first, so the cheapest covering smith comes first.
        self.assertEqual([smith[3] for smith in IDENTIFY_SMITHS],
                         sorted(smith[3] for smith in IDENTIFY_SMITHS))

    def test_the_smith_covers_what_an_earlier_smith_left_unknown(self):
        client = _Client()
        wand = Item(30, item_type=c.TYPE_WAND, quality=255, name="wand")
        client.state.place_item(wand, 7)
        # Nothing learned: the cheapest smith.
        self.assertEqual(identify_level_needed(client), 0)
        self.assertEqual(identify_smith(client)[0], "Kulgar")
        # Kulgar (25) left the wand: the next is John Markor (40) ...
        note_too_powerful(client, [(c.TYPE_WAND, "wand")], 25)
        self.assertEqual(identify_level_needed(client), 26)
        self.assertEqual(identify_smith(client)[0], "John Markor")
        # ... or, out of reach, the next one who covers it.
        smith_unreachable(client)["John Markor"] = time.time() + 3600
        self.assertEqual(identify_smith(client)[0], "Conbran Strongfist")
        smith_unreachable(client).clear()
        # A stored wand of that name needs it too, while none is carried.
        client.state.remove_item(30)
        self.assertEqual(identify_smith(client)[0], "Kulgar")
        client.state.apartment_storage = [
            {"name": "wand", "type": c.TYPE_WAND, "quantity": 1, "weight": 0.45,
             "identified": False, "cursed": False}]
        self.assertEqual(identify_smith(client)[0], "John Markor")

    def test_items_beyond_every_reachable_smith_send_her_nowhere(self):
        client = _Client()
        wand = Item(30, item_type=c.TYPE_WAND, quality=255, name="wand")
        ring = Item(31, item_type=c.TYPE_RING, quality=255, name="ring")
        client.state.place_item(wand, 7)
        client.state.place_item(ring, 7)
        # The best smiths (115) left the wand: no smith may identify it.
        note_too_powerful(client, [(c.TYPE_WAND, "wand")], 115)
        self.assertFalse(identifiable(client, wand))
        self.assertTrue(identifiable(client, ring))
        self.assertEqual([item.tag for item in unidentified_gear(client)], [31])
        # The ring still goes to the cheapest smith.
        self.assertEqual(identify_smith(client)[0], "Kulgar")
        # Beyond Farah (80) with both 115 smiths out of reach: the same.
        identify_floors(client).clear()
        note_too_powerful(client, [(c.TYPE_WAND, "wand")], 80)
        self.assertTrue(identifiable(client, wand))
        self.assertEqual(identify_smith(client)[0], "Falwynn")
        for name in ("Falwynn", "Egiten Gauza"):
            smith_unreachable(client)[name] = time.time() + 3600
        self.assertFalse(identifiable(client, wand))
        self.assertEqual(identify_smith(client)[0], "Kulgar")

    def test_the_circuit_stops_the_kulgar_loop(self):
        # Live 2026-12-20: stored unknown wands too powerful for Kulgar kept
        # the six-hour wait rule true, so every retry fetched them and paid
        # him again. Learned, the trip goes to a smith above his level; once
        # no smith covers them, none is due for them.
        client = _Client()
        client.state.stats["weight_limit"] = 100
        graph = WorldGraph()
        for _, path, _, _ in IDENTIFY_SMITHS:
            graph.nodes[path] = MapNode(path, width=24, height=24)
        circuit = FarmCircuitTask(graph, [("/farm", "rat")])
        client.state.place_item(Item(30, item_type=c.TYPE_WAND, quality=255,
                                     name="wand", weight=0.45), 7)
        client.unknown_gear_since = time.time() - circuit.IDENTIFY_WAIT_SECONDS - 1
        self.assertTrue(circuit._needs_mass_identification(client))
        note_too_powerful(client, [(c.TYPE_WAND, "wand")], 25)
        trip = circuit._new_mass_identification(client, fetch=False)
        self.assertEqual(trip.navigation.destination, "/shattered_islands/world_5_58")
        self.assertEqual(trip.task.smith, "John Markor")
        self.assertEqual(trip.task.smith_level, 40)
        self.assertEqual(trip.task.cost, 2_200)
        note_too_powerful(client, [(c.TYPE_WAND, "wand")], 115)
        self.assertFalse(circuit._needs_mass_identification(client))
        self.assertIsNone(getattr(client, "unknown_gear_since"))
        # The live case: the wands waited in her chest, as stored rows.
        client.state.remove_item(30)
        client.state.apartment_storage = [
            {"name": "wands", "type": c.TYPE_WAND, "quantity": 1, "weight": 0.45,
             "identified": False, "cursed": False, "spot": [1, 1]}]
        self.assertFalse(circuit._needs_mass_identification(client))
        identify_floors(client).clear()
        note_too_powerful(client, [(c.TYPE_WAND, "wand")], 25)
        client.unknown_gear_since = time.time() - circuit.IDENTIFY_WAIT_SECONDS - 1
        self.assertTrue(circuit._needs_mass_identification(client))
        self.assertEqual(identify_smith(client)[0], "John Markor")

    def test_a_completed_trip_records_what_the_smith_left(self):
        client = _Client()
        circuit = FarmCircuitTask(WorldGraph(), [("/farm", "rat")])
        served = MassIdentifyTask("Kulgar", 1_450, smith_level=25)
        served.status = TaskStatus.COMPLETE
        served.too_powerful = [(c.TYPE_WAND, "wand")]

        class Trip:
            status = TaskStatus.COMPLETE
            error = ""
            task = served

            async def tick(self, client):
                return None

        circuit._identification = Trip()
        asyncio.run(circuit._tick_running_service(client))
        self.assertIsNone(circuit._identification)
        self.assertEqual(identify_floors(client), {(c.TYPE_WAND, "wand"): 26})

    def test_no_urgent_or_cure_trip_for_what_no_smith_covers(self):
        client = _Client()
        client.state.stats["level"] = 30
        circuit = FarmCircuitTask(WorldGraph(), [("/farm", "rat")])
        circuit._known_recall_spell = lambda client: False
        circuit._owned_recall_device = lambda client: None
        client.state.place_item(Item(30, item_type=c.TYPE_WAND, quality=255,
                                     name="wand", weight=0.45), 7)
        self.assertEqual(circuit._identify_due_reason(client), "urgent")
        note_too_powerful(client, [(c.TYPE_WAND, "wand")], 115)
        self.assertNotEqual(circuit._identify_due_reason(client), "urgent")
        self.assertEqual(circuit._unidentified_items(client), [])
        self.assertFalse(circuit._cure_funding_wants(client)(
            client.state.items[30]))

    def test_an_unknown_item_no_smith_covers_goes_home(self):
        client = _Client()
        client.state.stats["weight_limit"] = 100
        circuit = FarmCircuitTask(WorldGraph(), [("/farm", "rat")])
        circuit._cash_short = lambda client: False
        client.state.place_item(Item(30, item_type=c.TYPE_WAND, quality=255,
                                     name="wand", weight=0.45), 7)
        # Kept for the smith while one may identify it ...
        self.assertEqual(circuit._storable_items(client, keep_unknown=True), [])
        # ... stored once none she can reach does.
        note_too_powerful(client, [(c.TYPE_WAND, "wand")], 115)
        self.assertEqual([item.tag for item in
                          circuit._storable_items(client, keep_unknown=True)], [30])


class TooPowerfulIdentifyTests(unittest.TestCase):
    def served(self, client, task, lines, at=111.0):
        for line in lines:
            client.state.add_message(c.CHAT_TYPE_GAME, "ffffff", line)
        client.state.interface = InterfaceState(
            title=task.smith,
            text="Identification of all objects\n\nThank you for your business!")
        with patch("atrinik_bot.tasks.time.monotonic", return_value=at):
            asyncio.run(task.tick(client))

    def test_what_the_smith_names_too_powerful_completes_the_service(self):
        client = _Client()
        client.state.place_item(Item(22, item_type=c.TYPE_SCROLL, quality=255,
                                     name="scroll"), 7)
        client.state.place_item(Item(23, item_type=c.TYPE_POTION, quality=255,
                                     name="potion"), 7)
        client.state.place_item(Item(24, item_type=c.TYPE_RING, quality=255,
                                     name="ring"), 7)
        task = MassIdentifyTask("Kulgar", 1_450, smith_level=25)
        with patch("atrinik_bot.tasks.time.monotonic", return_value=100.0):
            asyncio.run(task.tick(client))
        self.assertEqual(client.talks, [("buy identify_all", "Kulgar")])
        client.state.items[24].quality = 80
        self.served(client, task, ["The scroll is too powerful for this identify!",
                                   "The potion is too powerful for this identify!",
                                   "You have a ring of strength."])
        self.assertEqual(task.status, TaskStatus.COMPLETE)
        self.assertEqual(task.too_powerful,
                         [(c.TYPE_POTION, "potion"), (c.TYPE_SCROLL, "scroll")])
        self.assertTrue(any(action == "identify-too-powerful"
                            for action, _ in client.actions))

    def test_nothing_identified_learns_only_what_he_named(self):
        client = _Client()
        client.state.place_item(Item(22, item_type=c.TYPE_WAND, quality=255,
                                     name="wand"), 7)
        client.state.place_item(Item(23, item_type=c.TYPE_SCROLL, quality=255,
                                     name="scrolls", quantity=3), 7)
        task = MassIdentifyTask("Kulgar", 1_450, smith_level=25)
        with patch("atrinik_bot.tasks.time.monotonic", return_value=100.0):
            asyncio.run(task.tick(client))
        self.served(client, task,
                    ["The wand is too powerful for this identify!",
                     "The scroll is too powerful for this identify!",
                     "You can't reach anything unidentified in your inventory."])
        self.assertEqual(task.status, TaskStatus.COMPLETE)
        # A stack's plural is the same kind as the server's singular.
        self.assertEqual(task.too_powerful,
                         [(c.TYPE_WAND, "wand"), (c.TYPE_SCROLL, "scroll")])

    def test_a_marked_sack_proves_no_level(self):
        # With a sack marked the smith identifies its contents instead
        # (Smith.py, cast_identify): nothing in her pack is named, so
        # nothing is learned, and the trip fails and backs off as before.
        client = _Client()
        client.state.place_item(Item(22, item_type=c.TYPE_WAND, quality=255,
                                     name="wand"), 7)
        task = MassIdentifyTask("Kulgar", 1_450, smith_level=25)
        with patch("atrinik_bot.tasks.time.monotonic", return_value=100.0):
            asyncio.run(task.tick(client))
        self.served(client, task,
                    ["You can't reach anything unidentified in your inventory."])
        self.assertEqual(task.status, TaskStatus.RUNNING)
        with patch("atrinik_bot.tasks.time.monotonic", return_value=172.0):
            asyncio.run(task.tick(client))
        self.assertEqual(task.status, TaskStatus.FAILED)
        self.assertEqual(task.too_powerful, [])

    def test_one_named_and_one_not_still_fails(self):
        client = _Client()
        client.state.place_item(Item(22, item_type=c.TYPE_WAND, quality=255,
                                     name="wand"), 7)
        client.state.place_item(Item(23, item_type=c.TYPE_POTION, quality=255,
                                     name="potion"), 7)
        task = MassIdentifyTask("Kulgar", 1_450, smith_level=25)
        with patch("atrinik_bot.tasks.time.monotonic", return_value=100.0):
            asyncio.run(task.tick(client))
        self.served(client, task, ["The wand is too powerful for this identify"])
        self.assertEqual(task.status, TaskStatus.RUNNING)
        with patch("atrinik_bot.tasks.time.monotonic", return_value=172.0):
            asyncio.run(task.tick(client))
        self.assertEqual(task.status, TaskStatus.FAILED)
        self.assertEqual(task.too_powerful, [])

    def test_an_update_on_its_way_is_waited_for(self):
        client = _Client()
        client.state.place_item(Item(22, item_type=c.TYPE_WAND, quality=255,
                                     name="wand"), 7)
        client.state.place_item(Item(23, item_type=c.TYPE_RING, quality=255,
                                     name="ring"), 7)
        task = MassIdentifyTask("Kulgar", 1_450, smith_level=25)
        with patch("atrinik_bot.tasks.time.monotonic", return_value=100.0):
            asyncio.run(task.tick(client))
        # The ring was identified, its update not yet in: it waits ...
        self.served(client, task, ["The wand is too powerful for this identify!",
                                   "You have a ring of strength."])
        self.assertEqual(task.status, TaskStatus.RUNNING)
        # ... and completes once it is, learning only the wand.
        client.state.items[23].quality = 80
        with patch("atrinik_bot.tasks.time.monotonic", return_value=112.0):
            asyncio.run(task.tick(client))
        self.assertEqual(task.status, TaskStatus.COMPLETE)
        self.assertEqual(task.too_powerful, [(c.TYPE_WAND, "wand")])

    def test_no_answer_from_the_smith_still_fails(self):
        client = _Client()
        client.state.place_item(Item(22, item_type=c.TYPE_WAND, quality=255,
                                     name="wand"), 7)
        task = MassIdentifyTask("Kulgar", 1_450, smith_level=25)
        with patch("atrinik_bot.tasks.time.monotonic", return_value=100.0):
            asyncio.run(task.tick(client))
        with patch("atrinik_bot.tasks.time.monotonic", return_value=111.0):
            asyncio.run(task.tick(client))
        self.assertEqual(task.status, TaskStatus.FAILED)
        self.assertIn("left 1 items unknown", task.error)
        self.assertEqual(task.too_powerful, [])


class ProvisionJunkTests(unittest.TestCase):
    def test_ordinary_capitalised_food_and_plain_drink_are_junk(self):
        client = _Client()
        client.state.food_obsolete = "on"
        items = [
            # Archetype names, capitalised: ordinary food (content arch).
            Item(1, item_type=c.TYPE_FOOD, quality=100, name="Asterian cakes",
                 quantity=23, weight=0.4),
            Item(2, item_type=c.TYPE_FOOD, quality=100, name="Strake carrots",
                 quantity=19, weight=0.15),
            Item(3, item_type=c.TYPE_FOOD, quality=100, name="Baserrian honeycombs",
                 quantity=26, weight=0.1),
            # Plain drinks, poisoned ones too.
            Item(4, item_type=c.TYPE_DRINK, quality=100, name="staple beers",
                 quantity=17, weight=0.4),
            Item(5, item_type=c.TYPE_DRINK, quality=100,
                 name="bottle of booze of poison", weight=0.3),
            # Kept: a named drink (an artifact), a possessive, a capitalised
            # name no archetype has, and a locked drink.
            Item(6, item_type=c.TYPE_DRINK, quality=100, name="Charob beer"),
            Item(7, item_type=c.TYPE_FOOD, quality=100, name="Gimli's lembas"),
            Item(8, item_type=c.TYPE_FOOD, quality=100, name="Royal Feast"),
            Item(9, item_type=c.TYPE_DRINK, quality=100, name="bottle of water",
                 flags=c.ITEM_LOCKED),
        ]
        for item in items:
            client.state.place_item(item, 7)
        self.assertEqual([item.tag for item in obsolete_food(client)], [1, 2, 3, 4, 5])
        # Where food matters, none of it.
        client.state.food_obsolete = "off"
        self.assertEqual(obsolete_food(client), [])

    def test_unreadable_archetypes_keep_capitalised_provisions(self):
        client = _Client()
        client.state.food_obsolete = "on"
        client.state.place_item(Item(1, item_type=c.TYPE_FOOD, quality=100,
                                     name="Asterian cakes"), 7)
        client.state.place_item(Item(2, item_type=c.TYPE_FOOD, quality=100,
                                     name="apple"), 7)
        with patch("atrinik_bot.tasks.ordinary_provision_names", return_value=None):
            self.assertEqual([item.tag for item in obsolete_food(client)], [2])


class BookLockTests(unittest.TestCase):
    def test_a_lore_book_about_artifacts_is_no_artifact(self):
        policy = InventoryPolicy()
        lore = Item(1, item_type=c.TYPE_BOOK, quality=80,
                    name="paper listing of lost artifacts", weight=0.75)
        quest = Item(2, item_type=c.TYPE_BOOK, quality=80, name="quest journal")
        unknown = Item(3, item_type=c.TYPE_BOOK, quality=255, name="book")
        sword = Item(4, item_type=c.TYPE_WEAPON, quality=95, condition=95,
                     name="artifact longsword")
        self.assertFalse(policy.should_lock(lore))
        self.assertTrue(policy.should_lock(quest))
        self.assertTrue(policy.should_lock(unknown))
        self.assertTrue(policy.should_lock(sword))
        # Unlocked, the read book is junk for her sale (sellable_junk).
        sale = JunkPolicy((r"^paper ",), sell_identified_junk=True)
        self.assertTrue(sale.junk(lore))
        lore.flags |= c.ITEM_LOCKED
        self.assertFalse(sale.junk(lore))


if __name__ == "__main__":
    unittest.main()
