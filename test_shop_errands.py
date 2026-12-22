"""What she buys and sells on an errand: a quest's shop stock.

test_bot imports these cases, so the parallel runner (which loads only
test_bot) runs them too.
"""

from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

from . import catalog_quest_tasks as quests, constants as c
from .catalog_quest_tasks import BuyItemTask, CatalogQuestTask, Place
from .model import GameState, Item
from .navigation import WorldGraph
from .quests import QuestObjective
from .tasks import TaskStatus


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


if __name__ == "__main__":
    unittest.main()
