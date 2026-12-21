"""Her knowledge of the world: the gear examine that waits behind slow
commands, and (knowledge.py) what she learns from what she reads, hears and
looks at.

test_bot imports these cases, so the parallel runner (which loads only
test_bot) runs them too.
"""

from __future__ import annotations

import asyncio
import unittest

from . import constants as c
from .model import GameState, Item


class _ExamineClient:
    """Her inventory, the examines she sends and her clear count."""

    def __init__(self):
        self.state = GameState(player_tag=1)
        self.state.stats["level"] = 60
        self.faces = {}
        self.recorded = []
        self.sent = []
        self.clears_sent = 0
        for tag, name, item_type, worn in (
                (11, "meteoric steel chausses +2", c.TYPE_PANTS, True),
                (12, "steel scimitar +4", c.TYPE_WEAPON, True)):
            self.state.place_item(Item(tag, item_type=item_type, name=name, quality=80,
                                       condition=100,
                                       flags=c.ITEM_APPLIED if worn else 0), 1)

    async def examine(self, tag):
        self.sent.append(tag)

    def record_action(self, kind, detail):
        self.recorded.append((kind, detail))

    def say(self, text):
        self.state.add_message(c.CHAT_TYPE_GAME, "ffffff", text)


class SlowExamineTests(unittest.TestCase):
    """At her 0.10 speed floor the server runs one buffered command every
    1.25 s (socket/server.c), so an examine sent behind a loot answers late;
    a clear drops it (live: 193 "got no answer" in two days)."""

    def setUp(self):
        from .equipment import GearExaminer
        from .tasks import InventoryPolicy, carried_gear_score
        self.client = _ExamineClient()
        self.now = [100.0]
        self.examiner = GearExaminer(clock=lambda: self.now[0])
        self.policy = InventoryPolicy()
        self.score = carried_gear_score(self.client, self.policy)

    def tick(self):
        return asyncio.run(self.examiner.tick(self.client, self.policy, self.score))

    def test_a_late_answer_is_still_read(self):
        from .equipment import GearExaminer, item_effective_stats
        self.assertTrue(self.tick())
        first = self.client.sent[0]
        item = self.client.state.items[first]
        self.now[0] += GearExaminer.ANSWER_TIMEOUT + 1
        self.assertTrue(self.examiner.read_answer(self.client))
        self.assertEqual(item.extra["gear_examine_attempts"], 1)
        self.assertIn(first, self.examiner.late)
        # The next item is asked meanwhile, never the late one again.
        self.now[0] += GearExaminer.SPACING
        self.assertTrue(self.tick())
        self.assertNotEqual(self.client.sent[-1], first)
        second = self.client.sent[-1]
        # The first answer comes 11 s after it was sent: it is read.
        self.now[0] += 3
        self.client.say(f"That is {item.name} (worn) (ac+5) (Protections: slash +10%)")
        self.tick()
        self.assertIn("gear_examine", item.extra)
        self.assertNotIn("gear_examine_attempts", item.extra)
        self.assertEqual(item_effective_stats(self.client, item).source, "examine")
        self.assertNotIn(first, self.examiner.late)
        # The pending examine of the second item still waits for its own.
        self.assertEqual(self.examiner.pending[0], second)

    def test_a_late_answer_is_no_longer_read_after_the_window(self):
        from .equipment import GearExaminer
        self.tick()
        first = self.client.sent[0]
        self.now[0] += GearExaminer.ANSWER_TIMEOUT + 1
        self.examiner.read_answer(self.client)
        self.now[0] += GearExaminer.LATE_WINDOW + 1
        self.examiner.read_late(self.client)
        self.assertNotIn(first, self.examiner.late)

    def test_an_examine_a_clear_dropped_costs_no_attempt(self):
        from .equipment import GearExaminer
        self.tick()
        first = self.client.sent[0]
        item = self.client.state.items[first]
        # A walk preempted by a loot: S_CLEAR empties her command buffer.
        self.client.clears_sent += 1
        self.now[0] += GearExaminer.ANSWER_TIMEOUT + 1
        self.examiner.read_answer(self.client)
        self.assertNotIn("gear_examine_attempts", item.extra)
        self.assertNotIn(first, self.examiner.late)
        # Asked again, but not at once: clears come often in a fight.
        self.assertEqual(item.extra["gear_examine_retry_at"],
                         self.now[0] + GearExaminer.CLEARED_RETRY)
        self.assertTrue(GearExaminer.wanted(item, self.policy))

    def test_the_client_counts_its_clears(self):
        from .client import AtrinikClient, ClientConfig

        class Writer:
            def __init__(self):
                self.data = []

            def write(self, data):
                self.data.append(data)

            async def drain(self):
                return None

        client = AtrinikClient(ClientConfig())
        client.writer = Writer()
        asyncio.run(client.clear_actions())
        self.assertEqual(client.clears_sent, 1)


if __name__ == "__main__":
    unittest.main()
