"""Inventory upkeep: identify at a smith whose level covers the item, drop
ordinary provisions where food is obsolete, sell read lore books; buy a
shop upgrade or drop obsolete food once, not again and again (issue 235).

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
from .tasks import (BuyShopUpgradeTask, FarmTask, InventoryPolicy, JunkPolicy,
                    MassIdentifyTask, TaskStatus, obsolete_food)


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


class _ShopClient:
    """Her at a weapon shop: a shortsword worn, a longsword for sale."""

    def __init__(self, purchases=None, stock_tag=2):
        skill = Item(99, item_type=c.TYPE_SKILL, name="slash weapons")
        current = Item(1, flags=c.ITEM_APPLIED, face=1, item_type=c.TYPE_WEAPON,
                       quality=80, condition=80, required_skill_tag=skill.tag,
                       name="iron shortsword")
        coins = Item(3, item_type=c.TYPE_MONEY, name="silver coin", quantity=20)
        self.faces = {1: "shortsword.101", 2: "longsword.101"}
        self.state = GameState(phase="playing", player_tag=7)
        for item in (skill, current, coins):
            self.state.place_item(item, 7)
        self.stock = Item(stock_tag, flags=c.ITEM_UNPAID, face=2, item_type=0,
                          quality=255, name="steel longsword")
        self.state.place_item(self.stock, 0)
        self.state.stats["level"] = 9
        self.state.equipment[c.EQUIP_WEAPON] = current.tag
        self.state.upgrade_purchases = dict(purchases or {})
        self.examined, self.moved, self.decisions = [], [], []

    def record_action(self, action, detail=""):
        self.decisions.append((action, detail))

    def note_upgrade_purchase(self, identity):
        self.state.upgrade_purchases[identity] = time.time()

    async def examine(self, tag):
        self.examined.append(tag)

    async def move_item(self, destination, tag, quantity=0):
        self.moved.append((destination, tag, quantity))

    def buy(self, task):
        """Examine the stock and pick it up (a shop clone, new tag, unpaid
        until she crosses the shop mat)."""
        asyncio.run(task.tick(self))
        self.state.messages.extend((
            (0, 0, 0, "It needs a level of 7 in slash weapons to use."),
            (0, 0, 0, "Qua: 80 Con: 80."),
            (0, 0, 0, "It would cost you 2 silver coins."),
        ))
        asyncio.run(task.tick(self))
        self.state.remove_item(self.stock.tag)
        self.state.place_item(Item(20, face=2, item_type=c.TYPE_WEAPON, quality=80,
                                   condition=80, name="steel longsword",
                                   flags=c.ITEM_UNPAID), 7)
        asyncio.run(task.tick(self))


class RepeatedItemTests(unittest.TestCase):
    """Issue 235: she bought the same shop stock, or dropped the same
    obsolete food, again and again: work that undid itself."""

    def test_she_never_buys_the_same_upgrade_again(self):
        client = _ShopClient()
        task = BuyShopUpgradeTask()
        client.buy(task)
        self.assertEqual(task.status, TaskStatus.COMPLETE)
        self.assertEqual(client.moved, [(7, 2, 1)])
        identity = "longsword.101|steel longsword"
        self.assertEqual(task.purchase_identity_sent, identity)
        # Picked up, not yet paid: not hers yet.
        BuyShopUpgradeTask.note_paid(client)
        self.assertEqual(client.state.unpaid_stock, {20: (identity, 0)})
        self.assertEqual(client.state.upgrade_purchases, {})
        # She crosses the shop mat.
        client.state.items[20].flags &= ~c.ITEM_UNPAID
        BuyShopUpgradeTask.note_paid(client)
        self.assertEqual(client.state.unpaid_stock, {})
        self.assertIn(identity, client.state.upgrade_purchases)
        # Live: the sale or storage shed it, and the next sweep found the
        # same stock (restocked, a new tag) an upgrade again.
        later = _ShopClient(client.state.upgrade_purchases, stock_tag=40)
        again = BuyShopUpgradeTask()
        asyncio.run(again.tick(later))
        self.assertEqual(later.examined, [])
        self.assertEqual(later.moved, [])
        self.assertEqual(again.status, TaskStatus.COMPLETE)
        self.assertIn(("shop-upgrade-skip", "steel longsword reason=bought-before"),
                      later.decisions)
        # Other stock is still weighed as before.
        other = _ShopClient({"longsword.101|steel longsword +1": time.time()})
        asyncio.run(BuyShopUpgradeTask().tick(other))
        self.assertEqual(other.examined, [2])

    def test_a_purchase_is_remembered_only_once_it_is_paid(self):
        identity = "longsword.101|steel longsword"

        def unpaid_stock(client, tag):
            item = Item(tag, face=2, item_type=c.TYPE_WEAPON, quality=80,
                        name="steel longsword", flags=c.ITEM_UNPAID)
            client.state.place_item(item, 7)
            return item

        # Unpaid stock taken back to the shop is never hers.
        client = _ShopClient()
        unpaid_stock(client, 20)
        BuyShopUpgradeTask.note_paid(client)
        client.state.remove_item(20)
        BuyShopUpgradeTask.note_paid(client)
        self.assertEqual((client.state.unpaid_stock, client.state.upgrade_purchases),
                         ({}, {}))
        # ... even while she carries a paid copy of it.
        client.state.place_item(Item(24, face=2, item_type=c.TYPE_WEAPON, quality=80,
                                     name="steel longsword"), 7)
        unpaid_stock(client, 25)
        BuyShopUpgradeTask.note_paid(client)
        client.state.remove_item(25)
        BuyShopUpgradeTask.note_paid(client)
        self.assertEqual(client.state.upgrade_purchases, {})
        # A login renumbers every tag: the unpaid stock and her paid copy
        # come back under new ones, nothing paid.
        unpaid_stock(client, 26)
        BuyShopUpgradeTask.note_paid(client)
        copy = client.state.items[24]
        client.state.remove_item(24)
        client.state.remove_item(26)
        copy.tag = 27
        client.state.place_item(copy, 7)
        unpaid_stock(client, 28)
        BuyShopUpgradeTask.note_paid(client)
        self.assertEqual(client.state.upgrade_purchases, {})
        client.state.remove_item(27)
        client.state.remove_item(28)
        BuyShopUpgradeTask.note_paid(client)
        # Paid with no buyer of this process watching: an inherited
        # checkout after a restart, or a pickup slower than the buyer's
        # 2.5 s wait (live: "shop upgrade did not enter inventory").
        stock = unpaid_stock(client, 21)
        BuyShopUpgradeTask.note_paid(client)
        stock.flags &= ~c.ITEM_UNPAID
        BuyShopUpgradeTask.note_paid(client)
        self.assertIn(identity, client.state.upgrade_purchases)
        # Paid and merged under a new tag.
        client = _ShopClient()
        unpaid_stock(client, 22)
        BuyShopUpgradeTask.note_paid(client)
        client.state.remove_item(22)
        client.state.place_item(Item(23, face=2, item_type=c.TYPE_WEAPON, quality=80,
                                     name="steel longsword"), 7)
        BuyShopUpgradeTask.note_paid(client)
        self.assertIn(identity, client.state.upgrade_purchases)

    def test_the_sweep_remembers_an_inherited_checkout_once_paid(self):
        from types import SimpleNamespace
        from .navigation import ShopUpgradeSweepTask
        client = _ShopClient()
        client.state.remove_item(client.stock.tag)
        stock = Item(30, face=2, item_type=c.TYPE_WEAPON, quality=80,
                     name="steel longsword", flags=c.ITEM_UNPAID)
        client.state.place_item(stock, 7)
        sweep = ShopUpgradeSweepTask(SimpleNamespace(shop_stocks={}, nodes={}), [])

        class Checkout:
            status = TaskStatus.COMPLETE

            async def tick(self, client):
                pass

        def begin(client, inherited):
            sweep.settlement, sweep._settlement_inherited = Checkout(), inherited
            return True

        sweep._begin_settlement = begin
        asyncio.run(sweep.tick(client))
        self.assertEqual(sweep.status, TaskStatus.RUNNING)
        self.assertEqual(client.state.upgrade_purchases, {})
        stock.flags &= ~c.ITEM_UNPAID            # across the shop mat
        asyncio.run(sweep.tick(client))
        self.assertEqual(sweep.status, TaskStatus.COMPLETE)
        self.assertIn("longsword.101|steel longsword", client.state.upgrade_purchases)

    def sweep(self):
        from types import SimpleNamespace
        from .navigation import ShopUpgradeSweepTask
        return ShopUpgradeSweepTask(SimpleNamespace(shop_stocks={}, nodes={}), [])

    def test_a_purchase_paid_in_the_sweeps_last_checkout_tick_is_remembered(self):
        # The flag clears while the checkout walk is awaited; the sweep
        # completes in that same tick and never ticks again.
        client = _ShopClient()
        stock = Item(30, face=2, item_type=c.TYPE_WEAPON, quality=80,
                     name="steel longsword", flags=c.ITEM_UNPAID)
        client.state.place_item(stock, 7)
        sweep = self.sweep()

        class Checkout:
            status = TaskStatus.RUNNING

            async def tick(self, client):
                stock.flags &= ~c.ITEM_UNPAID
                self.status = TaskStatus.COMPLETE

        def begin(client, inherited):
            sweep.settlement, sweep._settlement_inherited = Checkout(), False
            return True

        sweep._begin_settlement = begin
        asyncio.run(sweep.tick(client))
        self.assertTrue(sweep.purchased)
        self.assertIn("longsword.101|steel longsword", client.state.upgrade_purchases)

    def test_stock_left_unpaid_by_a_failed_sweep_is_remembered_by_the_next(self):
        client = _ShopClient()
        stock = Item(30, face=2, item_type=c.TYPE_WEAPON, quality=80,
                     name="steel longsword", flags=c.ITEM_UNPAID)
        client.state.place_item(stock, 7)
        asyncio.run(self.sweep().tick(client))   # no reachable mat: fails
        self.assertEqual(client.state.upgrade_purchases, {})
        stock.flags &= ~c.ITEM_UNPAID            # paid on her way out, later
        asyncio.run(self.sweep().tick(client))
        self.assertIn("longsword.101|steel longsword", client.state.upgrade_purchases)

    def test_known_upgrades_bought_before_are_set_aside_too(self):
        client = _ShopClient({"longsword.101|steel longsword": time.time()})
        stock = client.stock
        stock.item_type, stock.quality = c.TYPE_WEAPON, 80
        task = BuyShopUpgradeTask()
        self.assertGreaterEqual(task._upgrade_score(client, stock), 0)
        asyncio.run(task.tick(client))
        self.assertEqual((client.examined, client.moved), ([], []))
        self.assertIn(("shop-upgrade-scan", "stock=0 meaningful=0 budget-rejected=0 "
                       "bought-before=1 result=no-upgrade"), client.decisions)

    def test_an_old_purchase_is_forgotten(self):
        stale = time.time() - BuyShopUpgradeTask.PURCHASE_MEMORY_SECONDS - 1
        client = _ShopClient({"longsword.101|steel longsword": stale})
        asyncio.run(BuyShopUpgradeTask().tick(client))
        self.assertEqual(client.examined, [2])

    def test_the_purchase_ledger_survives_a_restart(self):
        import tempfile
        from pathlib import Path
        from .client import AtrinikClient, ClientConfig
        with tempfile.TemporaryDirectory() as directory:
            config = ClientConfig(host="zoey", account="account-a", character="Sera",
                                  runtime_state_path=str(Path(directory) / "memory.sqlite3"))
            client = AtrinikClient(config)
            client.state.player_name = "Sera"
            client.load_character_memory("Sera")
            for index in range(5):
                client.note_upgrade_purchase(f"face|item {index}", keep=3)
            client.note_upgrade_purchase("face|item 2", keep=3)
            self.assertEqual(list(client.state.upgrade_purchases),
                             ["face|item 3", "face|item 4", "face|item 2"])
            restored = AtrinikClient(config)
            restored.load_character_memory("Sera")
            self.assertEqual(set(restored.state.upgrade_purchases),
                             {"face|item 2", "face|item 3", "face|item 4"})
            self.assertEqual(list(restored.state.upgrade_purchases)[-1], "face|item 2")

    def corpse_client(self, *contents):
        class Client:
            def __init__(self):
                self.state = GameState(phase="playing", player_tag=7)
                self.state.stats.update(hp=32, maxhp=32, food=999, level=1)
                self.state.food_obsolete = "on"
                self.state.place_item(Item(80, item_type=c.TYPE_CONTAINER,
                                           name="kobold corpse"), 0)
                self.applied, self.moved, self.commands = [], [], []

            async def apply(self, tag):
                self.applied.append(tag)
                for item in contents:
                    self.state.place_item(item, 80)

            async def move_item(self, destination, tag, quantity=0):
                self.moved.append((destination, tag, quantity))
                item = self.state.items[tag]
                self.state.remove_item(tag)
                self.state.place_item(item, destination)

            async def execute_client_command(self, command):
                self.commands.append(command)

        return Client()

    def loot(self, client):
        task = FarmTask(zone="/test")
        asyncio.run(task.loot_nearby(client))
        self.assertEqual(client.applied, [80])
        task._corpse_take_all[80] = (0, 0)
        for _ in range(4):
            task._last_action = 0
            asyncio.run(task.loot_nearby(client))
        return task

    def test_where_food_is_obsolete_she_leaves_it_in_the_corpse(self):
        # Live: every corpse's /take all brought food back for the next
        # obsolete-food drop.
        client = self.corpse_client(
            Item(81, item_type=c.TYPE_FOOD, quality=100, name="white grapes"),
            Item(82, item_type=c.TYPE_GEM, quality=255, name="gem"),
            Item(83, item_type=c.TYPE_DRINK, quality=100, name="staple beer"))
        task = self.loot(client)
        self.assertEqual(client.commands, [])
        self.assertEqual(client.moved, [(7, 82, 1)])
        self.assertIn(("", 0, 0), task._ignored_corpse_tiles)
        self.assertNotIn(80, task._corpse_take_all)

    def test_food_left_in_a_corpse_holds_no_given_up_patrol(self):
        # Live: up to ten minutes on a corpse in a walled-off corner, 20
        # times in three days, for food she does not take.
        for gem, leaves in ((False, True), (True, False)):
            with self.subTest(gem=gem):
                client = self.corpse_client(
                    Item(81, item_type=c.TYPE_FOOD, quality=100, name="white grapes"))
                client.records = []
                now = [1000.0]

                async def nothing(*args, **kwargs):
                    pass
                client.clear_actions = client.set_combat = nothing
                client.record_action = (
                    lambda action, detail="", **_: client.records.append((action, detail)))
                client.state.map.path = "/a"
                graph = WorldGraph()
                for path in ("/a", "/b"):
                    graph.nodes[path] = MapNode(path, width=20, height=20)
                circuit = FarmCircuitTask(graph, [("/a", "rat"), ("/b", "rat")],
                                          clock=lambda: now[0])
                asyncio.run(circuit.start(client))
                circuit.child.navigation.complete()
                circuit.child.status = TaskStatus.RUNNING
                circuit.child.tick = nothing
                farm = circuit.child.task
                asyncio.run(farm.loot_nearby(client))
                self.assertIn("corpse with contents on the ground",
                              circuit._busy_reasons(client, farm))
                farm._corpse_take_all[80] = (0, 0)
                farm._last_action = 0
                asyncio.run(farm.loot_nearby(client))
                self.assertEqual((client.commands, client.moved), ([], []))
                asyncio.run(circuit.tick(client))
                self.assertEqual(circuit.leg_index, 0)
                if gem:
                    client.state.place_item(Item(82, item_type=c.TYPE_GEM, quality=255,
                                                 name="gem"), 80)
                farm.patrol_stalled = True
                asyncio.run(circuit.tick(client))
                self.assertEqual(circuit.leg_index, int(leaves))
                if gem:
                    # What holds her is said once a minute.
                    self.assertIn("patrol-stall-held", dict(client.records))
                    circuit._note_held_patrol(client, farm)
                    now[0] += 60.0
                    circuit._note_held_patrol(client, farm)
                self.assertEqual([detail for action, detail in client.records
                                  if action == "patrol-stall-held"],
                                 [] if leaves else ["corpse with contents on the ground"] * 2)
                self.assertEqual("patrol-stall-leave" in dict(client.records), leaves)

    def test_without_food_or_where_food_matters_she_takes_all(self):
        gem = Item(82, item_type=c.TYPE_GEM, quality=255, name="gem")
        client = self.corpse_client(gem)
        self.loot(client)
        self.assertEqual(client.commands, ["/take all"])
        grapes = Item(81, item_type=c.TYPE_FOOD, quality=100, name="white grapes")
        client = self.corpse_client(grapes)
        client.state.food_obsolete = "off"
        self.loot(client)
        self.assertEqual(client.commands, ["/take all"])


if __name__ == "__main__":
    unittest.main()
