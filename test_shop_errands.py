"""What she buys and sells on an errand: a quest's shop stock, armour no
better than her own, and wands that are empty for good.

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

from . import catalog_quest_tasks as quests, constants as c, equipment
from .catalog_quest_tasks import BuyItemTask, CatalogQuestTask, Place
from .client import AtrinikClient, ClientConfig
from .model import GameState, Item
from .navigation import FarmCircuitTask, WorldGraph
from .quests import QuestObjective
from .tasks import BuyShopUpgradeTask, TaskStatus, empty_wands, note_empty_wands


class QuestPurchaseTests(unittest.TestCase):
    """Live, 2026-12-22: a quest's purchase asked a harbour master for an
    item that lies on a shop's floor below him."""

    def client(self, price="5 silver coins"):
        state = GameState(phase="playing", player_tag=7)
        state.place_item(Item(1, item_type=c.TYPE_MONEY, name="silver coin", quantity=9), 7)
        state.place_item(Item(2, flags=c.ITEM_UNPAID, name="blue pebble"), 0)

        async def examine(tag):
            state.add_message(c.CHAT_TYPE_GAME, "ffffff", f"It would cost you {price}.")

        async def move_item(destination, tag, quantity=0):
            # Shop stock is copied: the copy she takes is unpaid.
            state.place_item(Item(20, flags=c.ITEM_UNPAID, name="blue pebble"), destination)

        return SimpleNamespace(state=state, examine=examine, move_item=mock.AsyncMock(
            side_effect=move_item))

    def task(self, there=True):
        task = BuyItemTask(WorldGraph(), Place("/town/shop", 3, 4), "blue pebble")
        self.assertEqual((task.navigation.destination, task.navigation.destination_xy,
                          task.navigation.tolerance), ("/town/shop", (3, 4), 0))
        if there:
            task.navigation.status = TaskStatus.COMPLETE
        return task

    def test_it_takes_the_stock_and_pays_at_the_mat(self):
        client, task = self.client(), self.task()
        crossed = []

        async def cross(sweep, client):
            crossed.append(sweep.waypoints)
            client.state.items[20].flags &= ~c.ITEM_UNPAID
            sweep.complete()

        with mock.patch.object(quests.ShopUpgradeSweepTask, "tick", cross):
            for _ in range(5):
                asyncio.run(task.tick(client))
        self.assertEqual(client.move_item.await_count, 1)
        self.assertEqual(crossed, [[]])
        self.assertEqual(task.status, TaskStatus.COMPLETE)

    def test_a_price_she_cannot_pay_is_the_reason(self):
        client, task = self.client("4 gold coins"), self.task()
        for _ in range(3):
            asyncio.run(task.tick(client))
        self.assertEqual(task.status, TaskStatus.FAILED)
        self.assertIn("could not buy blue pebble: shop item costs", task.error)
        client.move_item.assert_not_awaited()

    def test_a_restart_with_unpaid_stock_goes_on_to_the_mat(self):
        client, task = self.client(), self.task(there=False)
        client.state.place_item(Item(20, flags=c.ITEM_UNPAID, name="blue pebble"), 7)
        tick = mock.AsyncMock()
        with mock.patch.object(quests.ShopUpgradeSweepTask, "tick", tick):
            asyncio.run(task.tick(client))
        tick.assert_awaited_once()

    def test_stock_lost_before_the_mat_fails_the_step(self):
        client, task = self.client(), self.task()

        async def lose(sweep, client):
            client.state.items.pop(20, None)
            sweep.complete()

        with mock.patch.object(quests.ShopUpgradeSweepTask, "tick", lose):
            for _ in range(5):
                asyncio.run(task.tick(client))
        self.assertEqual(task.status, TaskStatus.FAILED)
        self.assertIn("gone before she paid", task.error)

    def test_unpaid_stock_is_not_the_quests_item_yet(self):
        client = self.client()
        client.faces = {}
        client.state.place_item(Item(20, flags=c.ITEM_UNPAID, name="blue pebble"), 7)
        wanted = QuestObjective("item", name="blue pebble")
        self.assertFalse(CatalogQuestTask._has_objective(client, wanted))
        client.state.items[20].flags = 0
        self.assertTrue(CatalogQuestTask._has_objective(client, wanted))

    def test_every_purchase_lies_in_a_shop_she_can_pay_in(self):
        """Each authored purchase, against the content."""
        from .navigation import ShopUpgradeSweepTask
        from .test_bot import built_graph
        graph = built_graph()
        purchases = [part.action for policy in quests.POLICIES.values()
                     for part in policy.parts.values() if part.action.kind == "buy"]
        self.assertTrue(purchases)
        for action in purchases:
            place = action.place
            with self.subTest(action.item):
                self.assertIn((place.x, place.y), graph.shop_stocks[place.map_path])
                inside = SimpleNamespace(state=SimpleNamespace(map=SimpleNamespace(
                    path=place.map_path, world_x=place.x, world_y=place.y)))
                self.assertTrue(ShopUpgradeSweepTask(graph, ())._checkout_goals(inside))


class StarterArmourTests(unittest.TestCase):
    """Live, 2026-12-22: in +3 mail nobody had examined yet, she bought a
    plain leather armour because its examine had just been read."""

    # face -> what the archetype gives.
    BASES = {"mail.101": equipment.BaseStats(source="archetype", ac=7,
                                         protections=(("slash", 30.0),)),
             "hide.101": equipment.BaseStats(source="archetype", ac=3,
                                         protections=(("slash", 15.0),))}

    def client(self, name="reed mail +3"):
        state = GameState(phase="playing", player_tag=7)
        state.stats.update(level=60, str=13, dex=13, con=13, weight_limit=200)
        state.place_item(Item(1, flags=c.ITEM_APPLIED, face=1, item_type=c.TYPE_ARMOUR,
                              quality=90, condition=90, name=name), 7)
        state.equipment[c.EQUIP_ARMOUR] = 1
        state.place_item(Item(2, flags=c.ITEM_UNPAID, face=2, item_type=c.TYPE_ARMOUR,
                              name="reed hide"), 0)
        return SimpleNamespace(state=state, faces={1: "mail.101", 2: "hide.101"})

    def score(self, client, answer, bases=None):
        bases = self.BASES if bases is None else bases

        def base(client, item):
            examined = item.extra.get("gear_examine")
            if examined:
                return "examine", equipment.base_from_json(examined["base"])
            known = bases.get(client.faces.get(item.face))
            return ("archetype", known) if known is not None else None

        task = BuyShopUpgradeTask()
        with mock.patch.object(equipment, "item_base", base):
            self.assertTrue(task._apply_examine_metadata(client, client.state.items[2], answer))
            return task._upgrade_score(client, client.state.items[2])

    LEATHER = ("That is reed hide (ac+3) (Protections: impact +10%, slash +15%, "
               "cleave +15%, pierce +10%). Qua: 80 Con: 80.")

    def test_plain_armour_never_beats_better_known_mail(self):
        self.assertLess(self.score(self.client(), self.LEATHER), 0)

    def test_better_armour_is_still_bought(self):
        better = self.LEATHER.replace("ac+3", "ac+14").replace("+15%", "+40%")
        self.assertGreater(self.score(self.client(), better), 0)

    def test_unknown_gear_still_goes_by_its_name(self):
        self.assertGreater(self.score(self.client(), self.LEATHER, bases={}), 0)


class EmptyWandTests(unittest.TestCase):
    """Live, 2026-12-22: after each restart she fired the same two empty
    wands of identify again, and carried them for good."""

    WAND = "reed wand of identify (lvl 14)"

    def client(self, folder):
        client = AtrinikClient(ClientConfig(
            character="Sera", runtime_state_path=str(Path(folder) / "state.json")))
        client.state.player_name, client.state.player_tag = "Sera", 7
        client.load_character_memory("Sera")
        return client

    def carry(self, client, tag, name=WAND, flags=0):
        client.state.place_item(Item(tag, name=name, item_type=c.TYPE_WAND, quality=80,
                                     flags=flags), 7)

    def test_a_restart_remembers_them(self):
        with tempfile.TemporaryDirectory() as folder:
            client = self.client(folder)
            self.carry(client, 1)
            note_empty_wands(client, self.WAND, 1)
            again = self.client(folder)
            # Her items come after the login: nothing is forgotten before.
            self.assertEqual(empty_wands(again), set())
            self.carry(again, 5)
            self.assertEqual(empty_wands(again), {5})
            # A second one of the name may be full, also once the empty one
            # is sold and the count fits again.
            self.carry(again, 6)
            self.assertEqual(empty_wands(again), set())
            del again.state.items[5]
            self.assertEqual(empty_wands(again), set())

    def test_a_wand_with_charges_is_never_empty_by_its_name(self):
        with tempfile.TemporaryDirectory() as folder:
            client = self.client(folder)
            self.carry(client, 1)
            note_empty_wands(client, self.WAND, 1)
            client.wand_charges = {1: 9}
            self.assertEqual(empty_wands(client), set())

    def test_one_she_no_longer_has_is_forgotten(self):
        with tempfile.TemporaryDirectory() as folder:
            client = self.client(folder)
            self.carry(client, 1, "reed wand of frost (lvl 3)")
            note_empty_wands(client, self.WAND, 1)
            empty_wands(client)
            self.carry(client, 2)
            self.assertEqual(empty_wands(client), set())
            self.assertEqual(self.client(folder).state.empty_wands, {})

    def test_an_empty_wand_is_sold_but_not_a_kept_one(self):
        client = SimpleNamespace(state=GameState(phase="playing", player_tag=7), faces={})
        self.carry(client, 1)
        self.carry(client, 2, "reed wand of frost (lvl 3)")
        self.carry(client, 3, "reed wand of word of recall (lvl 9)")
        self.carry(client, 4, "reed wand of light (lvl 2)", c.ITEM_LOCKED)
        client.wand_charges = {1: 0, 3: 0, 4: 0}
        circuit = FarmCircuitTask(WorldGraph(), [("/farm", "rat")])
        self.assertEqual(circuit._sell_tags(client), {1})


if __name__ == "__main__":
    unittest.main()
