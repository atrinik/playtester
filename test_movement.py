"""Her walking pace, door steps and the dashboard's live pulse.

The walk queue (AtrinikClient.walk), NavigateTask's walk-ahead and door
re-step, and GET /api/live. test_bot imports these cases, so the parallel
runner runs them.

WalkSimulationTests drive her real NavigateTask._click_path and
AtrinikClient against a server model on a virtual clock. The model follows
classic: speed credit each 1/8 s tick, players capped at their speed
(server/main.c); buffered commands run while speed_left >= 0
(socket/server.c socket_server_handle_client); a move costs 1 before
move_object (socket/request.c socket_command_move); a closed door opens on
the step and she stays; S_CLEAR drops the buffer.
"""
from __future__ import annotations

import asyncio
import json
import time
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from . import constants as c
from . import client as client_module
from . import navigation
from .client import AtrinikClient, ClientConfig
from .navigation import MapNode, NavigateTask, WorldGraph
from .protocol import Packet
from .tasks import TaskEngine


class FakeTime:
    """The navigation module's clock, turned by hand; the event loop keeps
    the real one."""

    def __init__(self, start=1000.0):
        self.t = start

    def monotonic(self):
        return self.t

    def time(self):
        return 1_800_000_000.0 + self.t

    def __getattr__(self, name):
        return getattr(time, name)


def _corridor(width=30, height=5, doors=(), walls=()):
    node = MapNode(path="/sim", width=width, height=height)
    node.terrain = {(x, y): 1 for x in range(width) for y in range(height)
                    if (x, y) not in set(walls)}
    node.doors = set(doors)
    graph = WorldGraph()
    graph.nodes = {"/sim": node}
    return graph


class FakeWriter:
    """A transport that hands each sent packet (type, payload) on."""

    def __init__(self, deliver):
        self.deliver = deliver

    def write(self, data):
        while data:
            size = int.from_bytes(data[:2], "big")
            body, data = data[2:2 + size], data[2 + size:]
            self.deliver(body[0], bytes(body[1:]))

    async def drain(self):
        return None


class WireClient(AtrinikClient):
    """Her client with the wire captured: (packet type, payload). Sends go
    through the real AtrinikClient.send."""

    def __init__(self, directory, speed=0.85):
        super().__init__(ClientConfig(
            host="game", account="acct",
            runtime_state_path=str(Path(directory) / "memory.sqlite3")))
        state = self.state
        state.phase, state.player_name, state.player_tag = "playing", "Sera", 100
        state.inventories[100] = []
        state.stats.update(hp=300, maxhp=300, food=900, level=20,
                           speed=speed, action_time=1.125)
        state.map.path = "/sim"
        state.map.width = state.map.height = 17
        state.map.world_x, state.map.world_y = 1, 2
        self.sent: list[tuple[int, bytes]] = []
        self.writer = FakeWriter(lambda kind, data: self.sent.append((kind, data)))

    async def land(self, x, y):
        """A map update that puts her on (x, y), as the map handler applies
        it."""
        m = self.state.map
        m.world_x, m.world_y = x, y
        self._note_position(m)
        await self._settle_walk()

    def kinds(self):
        return [kind for kind, _ in self.sent]


class WalkQueueClientTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = self.enterContext(tempfile.TemporaryDirectory())

    async def test_a_walk_queues_every_step_and_landing_drops_the_taken_ones(self):
        client = WireClient(self.directory)
        await client.walk([(3, ("/sim", 2, 2)), (3, ("/sim", 3, 2)),
                           (3, ("/sim", 4, 2))])
        self.assertEqual(client.kinds(), [c.S_MOVE] * 3)
        self.assertEqual([data[0] for _, data in client.sent], [3, 3, 3])
        await client.land(2, 2)
        self.assertEqual(client.walk_queue, [("/sim", 3, 2), ("/sim", 4, 2)])
        # One map update can carry two steps.
        await client.land(4, 2)
        self.assertEqual(client.walk_queue, [])
        self.assertFalse(client.walk_diverged)

    async def test_a_walk_dropped_while_it_sends_sends_no_more(self):
        client = WireClient(self.directory)
        sends = []
        original = client.send

        async def send(packet):
            await original(packet)
            if packet.packet_type == c.S_MOVE:
                sends.append(packet)
                if len(sends) == 2:
                    # A late map update off the new walk arrives while
                    # walk() waits on its second send.
                    await client.land(1, 3)

        client.send = send
        await client.walk([(3, ("/sim", 2, 2)), (3, ("/sim", 3, 2)),
                           (3, ("/sim", 4, 2))])
        self.assertEqual(client.kinds(), [c.S_MOVE, c.S_MOVE, c.S_CLEAR])
        self.assertEqual(client.walk_queue, [])
        self.assertTrue(client.walk_dropped)

    async def test_landing_off_the_walk_clears_it_at_once(self):
        client = WireClient(self.directory)
        await client.walk([(3, ("/sim", 2, 2)), (3, ("/sim", 3, 2))])
        client.sent.clear()
        # A teleport (or a step from the wrong square): the map update
        # itself clears the rest, before any engine tick.
        await client.land(9, 9)
        self.assertEqual(client.kinds(), [c.S_CLEAR])
        self.assertEqual(client.walk_queue, [])
        self.assertFalse(client.walk_diverged)
        self.assertTrue(client.walk_dropped)

    async def test_the_end_of_her_walk_is_known_until_she_does_anything_else(self):
        client = WireClient(self.directory)
        await client.walk([(3, ("/sim", 2, 2)), (3, ("/sim", 3, 2))])
        await client.land(3, 2)
        self.assertEqual(client.walk_finished, ("/sim", 3, 2))
        await client.move(3)
        self.assertIsNone(client.walk_finished)

    async def test_any_buffered_action_clears_her_walk_first(self):
        for name, act in (
                ("fire", lambda cl: cl.fire(1)),
                ("target", lambda cl: cl.target(8, 8, 1)),
                ("combat", lambda cl: cl.set_combat(True)),
                ("step", lambda cl: cl.move(5)),
                ("apply", lambda cl: cl.apply(7)),
                ("command", lambda cl: cl.command("/rest"))):
            with self.subTest(name):
                client = WireClient(self.directory)
                await client.walk([(3, ("/sim", 2, 2)), (3, ("/sim", 3, 2))])
                client.sent.clear()
                await act(client)
                self.assertEqual(client.kinds()[0], c.S_CLEAR)
                self.assertEqual(len(client.kinds()), 2)
                self.assertEqual(client.walk_queue, [])
                # Her walk learns that its step in flight is gone.
                self.assertTrue(client.walk_dropped)

    async def test_a_clear_that_drops_her_walk_tells_the_walker(self):
        # Another task's clear_actions (a corpse step, a retreat) drops
        # whatever of her walk is left; her walk must learn of it.
        async def queued(cl):
            await cl.walk([(3, ("/sim", 2, 2)), (3, ("/sim", 3, 2))])

        async def one_step(cl):
            # A slow walker's single step, still in the server's buffer.
            await cl.move(3)

        async def finished(cl):
            # She walked it all; her walk has yet to read where it ended.
            await queued(cl)
            await cl.land(3, 2)

        for name, before in (("queued", queued), ("one step", one_step),
                             ("finished", finished)):
            with self.subTest(name):
                client = WireClient(self.directory)
                await before(client)
                self.assertFalse(client.walk_dropped)
                await client.clear_actions()
                self.assertTrue(client.walk_dropped)
                self.assertEqual(client.walk_queue, [])
                self.assertIsNone(client.walk_finished)

    async def test_a_clear_with_nothing_of_her_walk_left_drops_nothing(self):
        client = WireClient(self.directory)
        await client.clear_actions()
        self.assertFalse(client.walk_dropped)
        # A step she has taken is no step in flight.
        await client.move(3)
        await client.land(2, 2)
        await client.clear_actions()
        self.assertFalse(client.walk_dropped)

    async def test_a_read_only_request_leaves_her_walk(self):
        client = WireClient(self.directory)
        await client.walk([(3, ("/sim", 2, 2))])
        client.sent.clear()
        await client.send(Packet(c.S_ASK_RESOURCE).u32(1))
        self.assertEqual(client.kinds(), [c.S_ASK_RESOURCE])
        self.assertEqual(client.walk_queue, [("/sim", 2, 2)])


class WalkAheadTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = self.enterContext(tempfile.TemporaryDirectory())

    def test_the_queue_holds_half_a_second_of_her_pace(self):
        task = NavigateTask(_corridor(), "/elsewhere")
        for speed, depth in ((0, 1), (0.1, 1), (0.25, 1), (0.5, 2),
                             (0.85, 4), (3.0, 4)):
            with self.subTest(speed):
                client = WireClient(self.directory, speed=speed)
                self.assertEqual(task._walk_depth(client), depth)

    async def test_she_queues_steps_up_to_a_door_and_never_past_it(self):
        graph = _corridor(doors={(4, 2)},
                          walls={(4, y) for y in range(5) if y != 2})
        client = WireClient(self.directory)
        task = NavigateTask(graph, "/elsewhere")
        self.assertTrue(await task._click_path(client, 20, 2))
        # (2,2) and (3,2); the door (4,2) only from beside it, alone.
        self.assertEqual(client.walk_queue, [("/sim", 2, 2), ("/sim", 3, 2)])
        await client.land(3, 2)
        task._record_progress(client)
        task._last_action = 0.0
        client.sent.clear()
        self.assertTrue(await task._click_path(client, 20, 2))
        # One plain step into the door, as she always stepped.
        self.assertEqual(client.kinds(), [c.S_MOVE])
        self.assertEqual(client.walk_queue, [])
        self.assertEqual(task._issued_click, ("/sim", 4, 2))

    async def test_a_walk_dropped_while_she_sends_it_is_planned_again(self):
        # A late map update off her new walk arrives while it is sent: the
        # drop must reach the next tick, or she waits on a step that never
        # comes and learns a free square as blocked.
        client = WireClient(self.directory)
        task = NavigateTask(_corridor(), "/elsewhere")
        original, moves = client.send, []

        async def send(packet):
            await original(packet)
            if packet.packet_type == c.S_MOVE:
                moves.append(packet)
                if len(moves) == 2:
                    await client.land(1, 3)

        client.send = send
        self.assertTrue(await task._click_path(client, 20, 2))
        self.assertTrue(client.walk_dropped)
        self.assertEqual(client.walk_queue, [])
        task._record_progress(client)
        task._last_action = 0.0
        client.sent.clear()
        self.assertTrue(await task._click_path(client, 20, 2))
        # Planned again from (1,3), where she stands: a fresh step.
        self.assertFalse(client.walk_dropped)
        self.assertEqual(client.kinds()[:1], [c.S_MOVE])
        x, y = task._issued_click[1:]
        self.assertEqual((x - 1, abs(y - 3) <= 1), (1, True))
        self.assertEqual(task._runtime_blocked, set())

    async def test_she_tops_up_her_walk_while_she_walks_it(self):
        client = WireClient(self.directory)
        task = NavigateTask(_corridor(), "/elsewhere")
        self.assertTrue(await task._click_path(client, 20, 2))
        self.assertEqual(len(client.walk_queue), 4)
        await client.land(3, 2)
        task._record_progress(client)
        self.assertTrue(await task._click_path(client, 20, 2))
        self.assertEqual([square[1] for square in client.walk_queue],
                         [4, 5, 6, 7])
        self.assertNotIn(c.S_CLEAR, client.kinds())

    async def test_a_queued_square_that_becomes_blocked_drops_the_walk(self):
        client = WireClient(self.directory)
        task = NavigateTask(_corridor(), "/elsewhere")
        await task._click_path(client, 20, 2)
        await client.land(2, 2)
        task._record_progress(client)
        task._threat_blocked.add((4, 2))
        await task._click_path(client, 20, 2)
        self.assertIn(c.S_CLEAR, client.kinds())
        self.assertNotIn(("/sim", 4, 2), client.walk_queue)

    async def test_a_diverged_walk_is_cleared_and_planned_again(self):
        client = WireClient(self.directory)
        task = NavigateTask(_corridor(), "/elsewhere")
        await task._click_path(client, 20, 2)
        await client.land(1, 1)
        self.assertEqual(client.kinds()[-1], c.S_CLEAR)
        task._record_progress(client)
        client.sent.clear()
        task._last_action = 0.0
        await task._click_path(client, 20, 2)
        # Planned again at once from (1,1), where she is: no stall wait.
        self.assertEqual(client.kinds()[0], c.S_MOVE)
        self.assertEqual(task._runtime_blocked, set())

    async def test_a_command_mid_walk_never_reads_as_a_stall(self):
        # Food or a heal on the way (NavigateThenTask's safety) drops the
        # walk; she walks on from where she stands, learns no blocker and
        # queues no walk behind the command.
        client = WireClient(self.directory)
        task = NavigateTask(_corridor(), "/elsewhere")
        await task._click_path(client, 20, 2)
        await client.land(2, 2)
        task._record_progress(client)
        # A tick of her walk: its step in flight is now (3,2).
        await task._click_path(client, 20, 2)
        self.assertEqual(task._issued_click, ("/sim", 3, 2))
        await client.apply(7)
        client.sent.clear()
        task._last_action = 0.0
        await task._click_path(client, 20, 2)
        self.assertEqual(client.kinds(), [c.S_MOVE])
        self.assertEqual(client.sent[0][1][0], 3)   # east, from (2,2)
        self.assertEqual(client.walk_queue, [])
        self.assertEqual(task._runtime_blocked, set())

    async def test_her_own_clear_is_no_drop(self):
        # A new goal: her walk clears the old walk itself and walks on;
        # the next tick must not read its own clear as another's.
        client = WireClient(self.directory)
        task = NavigateTask(_corridor(), "/elsewhere")
        await task._click_path(client, 20, 2)
        task._last_action = 0.0
        await task._click_path(client, 20, 3)
        self.assertIn(c.S_CLEAR, client.kinds())
        self.assertFalse(client.walk_dropped)
        self.assertEqual(task._issued_goal, ("/sim", 20, 3))

    async def test_a_clear_after_her_walk_ended_never_reads_as_a_stall(self):
        # She walked all of a queued walk; a corpse step's clear_actions
        # comes before her walk's next tick. Before, the clear forgot
        # where the walk ended and her walk waited on a step long taken.
        client = WireClient(self.directory)
        task = NavigateTask(_corridor(), "/elsewhere")
        await task._click_path(client, 20, 2)
        end = client.walk_queue[-1]
        self.assertGreater(len(client.walk_queue), 1)
        await client.land(*end[1:])
        task._record_progress(client)
        await client.clear_actions()
        client.sent.clear()
        task._last_action = 0.0
        await task._click_path(client, 20, 2)
        # A new walk east from where she is, at once.
        self.assertEqual(set(client.kinds()), {c.S_MOVE})
        self.assertEqual(client.walk_queue[0], ("/sim", end[1] + 1, 2))
        self.assertEqual(task._runtime_blocked, set())

    async def test_a_queue_is_one_straight_run(self):
        # East then north-east: a refused east step must never let the
        # north-east one run from her own square, onto a square nobody
        # checked. The turn waits for the run to end.
        node_walls = {(x, y) for x in range(30) for y in range(5)
                      if y != 2 and not (x >= 4 and y == 1)}
        client = WireClient(self.directory)
        task = NavigateTask(_corridor(walls=node_walls), "/elsewhere")
        await task._click_path(client, 6, 1)
        directions = {data[0] for kind, data in client.sent if kind == c.S_MOVE}
        self.assertEqual(len(directions), 1)

    async def test_a_slow_walker_keeps_one_step_in_flight(self):
        client = WireClient(self.directory, speed=0.1)
        task = NavigateTask(_corridor(), "/elsewhere")
        client.sent.clear()
        await task._click_path(client, 20, 2)
        self.assertEqual(client.kinds(), [c.S_MOVE])
        self.assertEqual(client.walk_queue, [])


class DoorStepTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = self.enterContext(tempfile.TemporaryDirectory())
        self.clock = FakeTime()
        self.enterContext(patch.object(navigation, "time", self.clock))

    async def test_she_steps_again_once_the_door_had_its_step(self):
        graph = _corridor(doors={(4, 2)},
                          walls={(4, y) for y in range(5) if y != 2})
        client = WireClient(self.directory)
        client.state.map.world_x = 3
        task = NavigateTask(graph, "/elsewhere")
        task._record_progress(client)
        await task._click_path(client, 20, 2)
        self.assertEqual(task._issued_click, ("/sim", 4, 2))
        retry = task._door_retry_seconds(client)
        # Well under the stall wait (6 s at most) that held her before.
        self.assertLess(retry, 1.0)
        self.assertLess(retry, task._stall_seconds(client))
        client.sent.clear()
        self.clock.t += retry / 2
        await task._click_path(client, 20, 2)
        self.assertEqual(client.kinds(), [])
        self.clock.t += retry
        await task._click_path(client, 20, 2)
        self.assertEqual(client.kinds(), [c.S_CLEAR, c.S_MOVE])
        self.assertEqual(client.sent[-1][1][0], 3)   # east, into the door
        # At most DOOR_REBUMPS times; then the stall handling decides.
        for _ in range(5):
            self.clock.t += retry
            await task._click_path(client, 20, 2)
        self.assertEqual(task._door_bumps, task.DOOR_REBUMPS)

    async def test_a_square_that_is_no_door_is_never_stepped_again(self):
        client = WireClient(self.directory)
        task = NavigateTask(_corridor(), "/elsewhere")
        await task._click_path(client, 20, 2)
        client.sent.clear()
        self.clock.t += 1.0
        self.assertFalse(await task._rebump_door(client, self.clock.t))
        self.assertEqual(client.kinds(), [])


class WalkSimulationTests(unittest.IsolatedAsyncioTestCase):
    """Tiles per second and the door crossing against the server model."""

    SERVER_TICK = 0.125
    ENGINE_TICK = 0.25
    LATENCY = 0.03

    def setUp(self):
        self.directory = self.enterContext(tempfile.TemporaryDirectory())

    async def walk(self, speed, door=False, length=30, interrupt_at=None,
                   refuse=(), interrupt=None):
        width, height = length + 4, 5
        start, goal = (1, 2), (1 + length, 2)
        door_x = 1 + length // 2
        walls = ({(door_x, y) for y in range(height) if y != 2}
                 if door else set())
        doors = {(door_x, 2)} if door else set()
        graph = _corridor(width, height, doors, walls)
        clock = FakeTime()
        closed = set(doors)
        # Squares a monster holds for one step: the server spends that
        # step and she stays (move_object fails).
        refusals = set(refuse)
        server = {"pos": start, "credit": speed, "buffer": [], "inbound": [],
                  "outbound": []}
        client = WireClient(self.directory, speed=speed)
        client.writer = FakeWriter(lambda kind, data: server["inbound"].append(
            (clock.t + self.LATENCY, kind, data)))

        def server_tick():
            now = clock.t
            for _, kind, data in [p for p in server["inbound"] if p[0] <= now]:
                if kind == c.S_CLEAR:
                    server["buffer"].clear()
                else:
                    server["buffer"].append((kind, data))
            server["inbound"] = [p for p in server["inbound"] if p[0] > now]
            if server["credit"] <= 0:
                server["credit"] += speed
            server["credit"] = min(server["credit"], speed)
            moved = False
            while server["buffer"] and server["credit"] >= 0:
                kind, data = server["buffer"].pop(0)
                if kind != c.S_MOVE:
                    continue
                server["credit"] -= 1.0
                dx, dy = c.DIRECTION_DELTAS[data[0]]
                x, y = server["pos"][0] + dx, server["pos"][1] + dy
                if (x, y) in refusals:
                    refusals.discard((x, y))
                elif (x, y) in closed:
                    closed.discard((x, y))
                    moved = True
                elif 0 <= x < width and 0 <= y < height and (x, y) not in walls:
                    server["pos"] = (x, y)
                    moved = True
            if moved:
                server["outbound"].append((now + self.LATENCY, server["pos"]))

        arrivals = {start: clock.t}
        interrupted = False
        with patch.object(navigation, "time", clock), \
                patch.object(client_module, "time", clock):
            task = NavigateTask(graph, "/sim-goal")
            t0 = next_server = next_engine = clock.t
            while clock.t - t0 < 120:
                if clock.t >= next_server - 1e-9:
                    server_tick()
                    next_server += self.SERVER_TICK
                for _, pos in [o for o in server["outbound"] if o[0] <= clock.t]:
                    await client.land(*pos)
                server["outbound"] = [o for o in server["outbound"]
                                      if o[0] > clock.t]
                here = (client.state.map.world_x, client.state.map.world_y)
                arrivals.setdefault(here, clock.t)
                if here == goal:
                    break
                if (interrupt_at is not None and not interrupted and
                        here[0] >= interrupt_at):
                    # Another task's command mid-walk: food on the way.
                    interrupted = True
                    if interrupt is None:
                        await client.apply(7)
                    else:
                        await interrupt(client)
                if clock.t >= next_engine - 1e-9:
                    task._record_progress(client)
                    await task._click_path(client, *goal)
                    next_engine += self.ENGINE_TICK
                clock.t += 0.005
        elapsed = arrivals[goal] - t0
        door_seconds = (arrivals[(door_x, 2)] - arrivals[(door_x - 1, 2)]
                        if door else None)
        self.runtime_blocked = set(task._runtime_blocked)
        self.visited = set(arrivals)
        return length / elapsed, door_seconds

    async def test_she_walks_at_her_own_pace(self):
        # Speed 0.85 allows 6.8 steps a second; one step per engine tick
        # held her to 4.
        tiles_per_second, _ = await self.walk(0.85)
        self.assertGreater(tiles_per_second, 6.0)

    async def test_a_slow_walker_still_walks_at_the_server_pace(self):
        tiles_per_second, _ = await self.walk(0.1)
        self.assertGreater(tiles_per_second, 0.75)

    async def test_a_command_mid_walk_costs_her_no_stall_and_no_detour(self):
        # Before, the dropped walk read as a stall: 2.4 s standing, a free
        # square learned as blocked and a detour off her row.
        tiles_per_second, _ = await self.walk(0.85, interrupt_at=11)
        self.assertGreater(tiles_per_second, 5.0)
        self.assertEqual(self.runtime_blocked, set())
        self.assertEqual({y for _, y in self.visited}, {2})

    async def test_a_clear_mid_walk_costs_her_no_stall_and_no_detour(self):
        # Another task's clear_actions (a corpse step, a retreat) at either
        # pace: a queued walk, or a slow walker's single step in flight.
        async def clear(client):
            await client.clear_actions()

        for speed in (0.85, 0.1):
            with self.subTest(speed=speed):
                tiles_per_second, _ = await self.walk(
                    speed, length=16, interrupt_at=6, interrupt=clear)
                self.assertEqual(self.runtime_blocked, set())
                self.assertEqual({y for _, y in self.visited}, {2})

    async def test_a_refused_step_costs_her_a_step_not_a_stall(self):
        # The server spends a refused step; her straight run walks on one
        # square behind the queue. Before, she then stood short of the
        # goal for the stall time (2.5 s here) and learned the goal as
        # blocked. Now: the lost-step wait (a step, two ticks and twice
        # her round trip) and one engine tick, about 1.25 s.
        clean, _ = await self.walk(0.85)
        refused, _ = await self.walk(0.85, refuse={(10, 2)})
        self.assertEqual(self.runtime_blocked, set())
        self.assertLess(30 / refused - 30 / clean, 1.5)
        refused, _ = await self.walk(0.5, refuse={(10, 2)})
        self.assertEqual(self.runtime_blocked, set())
        self.assertGreater(refused, 2.8)

    async def test_a_door_costs_her_its_steps_not_a_stall(self):
        # The step that opens it and the one through: 0.29 s at speed 0.85
        # plus the round trip; the stall wait made it 2.25 s.
        _, door_seconds = await self.walk(0.85, door=True)
        self.assertLess(door_seconds, 1.2)
        # At her floor speed each step takes 1.25 s; it was 6.5 s.
        _, door_seconds = await self.walk(0.1, door=True)
        self.assertLess(door_seconds, 3.2)


class LivePulseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from .web_server import WebControlServer
        self.client = AtrinikClient(ClientConfig())
        self.client.state.phase = "playing"
        self.client.state.map.path = "/sim"
        self.client.state.map.world_x, self.client.state.map.world_y = 5, 6
        self.engine = TaskEngine(self.client)
        self.server = WebControlServer(self.client, self.engine, WorldGraph(),
                                       "127.0.0.1", 0)
        self.serve_task = asyncio.create_task(self.server.serve())
        for _ in range(100):
            if self.server.server is not None:
                break
            await asyncio.sleep(0.01)
        self.port = self.server.server.sockets[0].getsockname()[1]

    async def asyncTearDown(self):
        await self.server.close()
        self.serve_task.cancel()
        try:
            await self.serve_task
        except asyncio.CancelledError:
            pass

    async def get(self, target):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        writer.write(f"GET {target} HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
                     "Connection: close\r\n\r\n".encode())
        await writer.drain()
        raw = await reader.read()
        writer.close()
        head, _, body = raw.partition(b"\r\n\r\n")
        self.assertIn(b" 200 ", head.split(b"\r\n")[0])
        return json.loads(body)

    async def test_the_pulse_sends_the_map_only_when_it_changed(self):
        first = await self.get("/api/live")
        self.assertEqual((first["map"]["x"], first["map"]["y"]), (5, 6))
        self.assertEqual(first["phase"], "playing")
        for key in ("stats", "target", "current_action", "task", "level_progress"):
            self.assertIn(key, first)
        # Never her items, messages or plans.
        for key in ("inventory", "messages", "ground", "decisions", "actions"):
            self.assertNotIn(key, first)
        revision = first["map_revision"]
        same = await self.get(f"/api/live?map_revision={revision}")
        self.assertNotIn("map", same)
        self.client.map_revision += 1
        self.server.dashboard.PULSE_MAP_SECONDS = 0.0
        moved = await self.get(f"/api/live?map_revision={revision}")
        self.assertIn("map", moved)
        self.assertIn("map", await self.get("/api/live?map_revision=junk"))

    async def test_the_pulse_builds_the_map_at_most_every_few_tenths(self):
        dashboard = self.server.dashboard
        # Time moves only when the test says (a slow first build on a busy
        # runner would otherwise use up the window).
        now = [100.0]
        dashboard.clock = lambda: now[0]
        built = []
        original = dashboard.map

        def counting():
            built.append(1)
            return original()

        dashboard.map = counting
        first = dashboard.pulse(None)
        for _ in range(5):
            self.client.map_revision += 1
            later = dashboard.pulse(first["map_revision"])
            # The page already has that map: nothing to send yet.
            self.assertNotIn("map", later)
        self.assertEqual(len(built), 1)
        now[0] += dashboard.PULSE_MAP_SECONDS
        fresh = dashboard.pulse(first["map_revision"])
        self.assertEqual(fresh["map_revision"], self.client.map_revision)
        self.assertIn("map", fresh)
        self.assertEqual(len(built), 2)

    async def test_the_pulse_never_sends_an_older_map_than_the_page_has(self):
        dashboard = self.server.dashboard
        # Time stands still: the pulse's cached map stays fresh however long
        # the request below takes (on a slow runner it outlasted the cache).
        now = [100.0]
        dashboard.clock = lambda: now[0]
        dashboard.pulse(None)
        cached = dashboard._pulse_map[0]
        # The 1 s poll brought a newer map; the pulse's cached one is
        # older and still fresh.
        self.client.map_revision = cached + 2
        state = await self.get("/api/state?include=map,map_revision")
        self.assertEqual(state["map_revision"], cached + 2)
        # Another map update since that poll: the page still must not
        # get the pulse's older cached map.
        self.client.map_revision += 1
        later = dashboard.pulse(state["map_revision"])
        self.assertNotIn("map", later)
        # Once the cache is stale the pulse builds the current map, newer
        # than the page's, and sends it.
        now[0] += dashboard.PULSE_MAP_SECONDS
        fresh = dashboard.pulse(state["map_revision"])
        self.assertEqual(fresh["map_revision"], cached + 3)
        self.assertIn("map", fresh)

    async def test_the_pulse_is_no_controls_route(self):
        from . import controls
        self.assertNotIn(("GET", "/api/live"), controls.ROUTES)
