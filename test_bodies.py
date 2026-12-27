"""Creatures that stand on several squares (model.body_squares)."""

import asyncio
import time
import types
import unittest
from unittest.mock import AsyncMock, patch

from . import constants as c
from .model import GameState, MapObject, MapState, body_squares
from .navigation import MapNode, NavigateTask, WorldGraph
from .tasks import FarmTask, movement_ack_timeout

SQUARE = 3 << 4                 # the 2x2 shape


def dragon(part, target_id=99):
    return MapObject(5, 1, 0, 0, name="wyrm", target_id=target_id, quick_pos=SQUARE | part)


class BodyTests(unittest.TestCase):
    def client(self, *seen, at=(8, 8)):
        client = types.SimpleNamespace(state=GameState(phase="playing", player_tag=7))
        client.state.map = MapState(path="/m", width=17, height=17, world_x=at[0], world_y=at[1])
        for x, y, obj in seen:
            client.state.map.tile(x, y).objects[5] = obj
        return client

    def test_every_part_tells_the_same_body(self):
        body = {(5, 5), (6, 5), (5, 6), (6, 6)}
        for part, (x, y) in enumerate(((5, 5), (6, 5), (5, 6), (6, 6))):
            self.assertEqual(set(body_squares(x, y, dragon(part))), body)
        # One square: an ordinary creature, and a shape or part unknown here.
        for quick_pos in (0, 15 << 4 | 2, SQUARE | 9):
            obj = MapObject(5, 1, 0, 0, target_id=1, quick_pos=quick_pos)
            self.assertEqual(body_squares(4, 4, obj), [(4, 4)])
        self.assertEqual(body_squares(4, 4, None), [(4, 4)])

    def test_the_shapes_match_the_authored_creatures(self):
        from .damage_sources import authored_kinds
        authored_kinds()        # skips nothing: only finds the content's tools
        try:
            from tools.world_content_audit import load_archetypes
        except ImportError:
            from world_content_audit import load_archetypes
        records = load_archetypes()
        checked = 0
        for record in records.values():
            attrs = record.get("attrs", {})
            shape = int(attrs.get("mpart_id", 0) or 0)
            if str(attrs.get("monster", "0")) != "1" or not shape:
                continue
            self.assertIn(shape, c.MULTIPART_SHAPES, attrs.get("name"))
            checked += 1
        self.assertGreater(checked, 5)

    def test_a_walk_goes_round_the_whole_body_and_it_leaves_no_trace(self):
        graph = WorldGraph()
        graph.nodes["/m"] = MapNode("/m", width=17, height=17)
        client = self.client((6, 6, dragon(3)))
        task = NavigateTask(graph, "/m", (1, 1))
        # View 6,6 is world 6,6 here: its other squares lie north and west.
        self.assertEqual(task._movement_blockers(client), {(5, 5), (6, 5), (5, 6), (6, 6)})
        client.state.map.tiles.clear()
        client.state.map.tile(12, 12).objects[5] = dragon(0)
        self.assertEqual(task._movement_blockers(client),
                         {(12, 12), (13, 12), (12, 13), (13, 13)})

    def test_a_retreat_never_steps_into_a_body(self):
        node = MapNode("/m", width=17, height=17)
        node.terrain = {(x, y): 1 for x in range(17) for y in range(17)}
        for part, (x, y) in enumerate(((9, 7), (10, 7), (9, 8), (10, 8))):
            client = self.client((x, y, dragon(part)))
            client.state.stats.update(hp=50, maxhp=100, speed=1.0)
            sent = []

            async def move(direction, run=False):
                sent.append(c.DIRECTION_DELTAS[direction])

            async def nothing(*_args, **_kwargs):
                return True
            client.move = move
            client.clear_actions = client.set_combat = nothing
            client.record_action = lambda *_args, **_kwargs: None
            task = FarmTask(zone="/m")
            task.map_node = node
            self.assertTrue(asyncio.run(task.low_health_retreat(client)))
            self.assertEqual(len(sent), 1)
            # It stands on 9-10, 7-8, whichever square it is seen on: away is west.
            self.assertEqual(sent[0][0], -1)

    def retreating(self, client, node, hp=90):
        client.state.stats.update(hp=hp, maxhp=100, speed=1.0, sp=50, maxsp=50)
        sent = []

        async def move(direction, run=False):
            sent.append(direction)

        async def combat(on, force=False):
            sent.append("fight" if on else "calm")

        async def nothing(*_args, **_kwargs):
            return True
        client.move, client.set_combat, client.clear_actions = move, combat, nothing
        client.target_at = client.target = nothing
        client.record_action = lambda *_args, **_kwargs: None
        task = FarmTask(zone="/m")
        task.map_node = node
        return task, sent

    def test_one_big_attacker_is_still_one_attacker(self):
        node = MapNode("/m", width=17, height=17)
        node.terrain = {(x, y): 1 for x in range(17) for y in range(17)}
        client = self.client((9, 8, dragon(0)))
        task, sent = self.retreating(client, node)
        task._engaged_target = (99, "/m", 9, 8, time.monotonic())
        with patch("atrinik_bot.tasks.select_target", AsyncMock(return_value=True)):
            self.assertTrue(asyncio.run(task.low_health_retreat(client)))
        self.assertIn("fight", sent)

    def test_cornered_by_the_near_side_of_a_big_one_she_fights(self):
        # It stands on 9-10, 9-10 but is seen on its far corner; the square
        # it covers is her only way out.
        node = MapNode("/m", width=17, height=17)
        node.terrain = {(8, 8): 1, (9, 9): 1}
        node.blocked = {(x, y) for x in range(17) for y in range(17)} - set(node.terrain)
        client = self.client((10, 10, dragon(3)))
        task, sent = self.retreating(client, node)
        with patch("atrinik_bot.tasks.select_target", AsyncMock(return_value=True)):
            for _ in range(2):
                self.assertTrue(asyncio.run(task.low_health_retreat(client)))
        self.assertEqual(sent[-1], "fight")

    def test_a_fight_out_of_a_corner_goes_on_beside_its_near_side(self):
        # Begun already, it goes on though she could step away again.
        node = MapNode("/m", width=17, height=17)
        node.terrain = {(x, y): 1 for x in range(17) for y in range(17)}
        client = self.client((10, 10, dragon(3)))
        task, sent = self.retreating(client, node)
        task._cornered_breakout_target = 99
        with patch("atrinik_bot.tasks.select_target", AsyncMock(return_value=True)):
            self.assertTrue(asyncio.run(task.low_health_retreat(client)))
        self.assertEqual(sent, ["fight"])

    def test_a_retreat_square_is_no_obstacle_while_she_cannot_move(self):
        client = self.client()
        client.state.stats["speed"] = 1.0
        task = FarmTask(zone="/m")
        task._retreat_attempt = ("/m", 8, 8, 9, 8, 100.0)
        with patch("atrinik_bot.tasks.ailments.active", return_value=[object()]):
            self.assertTrue(task.retreat_ack_pending(client, 100.5))
            # The wait keeps its start (a heal goes first after a while) and
            # ends as any other, with nothing learned.
            self.assertEqual(task._retreat_attempt[5], 100.0)
            self.assertFalse(task.retreat_ack_pending(client, 110.0))
        self.assertEqual(task._retreat_blocked, set())
        task._retreat_attempt = ("/m", 8, 8, 9, 8, 110.0)
        self.assertFalse(task.retreat_ack_pending(client, 120.0))
        self.assertEqual(task._retreat_blocked, {("/m", 9, 8)})
        # And a square that was one is tried again later.
        task.retreat_ack_pending(client, 151.0)
        self.assertEqual(task._retreat_blocked, set())

    def test_a_bullet_would_hit_any_square_of_a_bystander(self):
        node = MapNode("/m", width=17, height=17)
        node.terrain = {(x, y): 1 for x in range(17) for y in range(17)}
        client = self.client((8, 2, dragon(3, target_id=1)), (9, 5, dragon(3, target_id=2)))
        task = FarmTask(zone="/m")
        task.map_node = node
        # Seen at 9,5 it also stands on 8,5, in the line north.
        self.assertFalse(task.bullet_ray_clear(client, 8, 2, 1))
        client.state.map.tiles.clear()
        client.state.map.tile(8, 2).objects[5] = dragon(3, target_id=1)
        client.state.map.tile(10, 5).objects[5] = dragon(3, target_id=2)
        self.assertTrue(task.bullet_ray_clear(client, 8, 2, 1))

    def test_a_step_is_waited_for_by_server_ticks(self):
        client = self.client()
        for speed, seconds in ((0.05, 3.0), (0.1, 1.75), (0.231, 1.5), (1.0, 1.5)):
            client.state.stats["speed"] = speed
            self.assertAlmostEqual(movement_ack_timeout(client), seconds)
