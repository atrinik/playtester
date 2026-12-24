"""Lock, lever and sign trials (lock_trials.py; docs/LEARNING_AND_FEEDBACK.md
4.4 and 4.13, phase F7). test_bot imports these cases, so the parallel
runner and ``runk.py`` run them with the rest of the suite."""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from . import constants as c
from . import lock_clarity
from . import lock_trials as lt
from .client import AtrinikClient, ClientConfig
from .model import Item, MapObject, Tile
from .navigation import NavigateTask, WorldGraph

MAP = "/test/vault"
LOKI = "/shattered_islands/berri_lur/temple_loki/tol_0101"


def gate(x, y, **kw):
    return lt.Target(lt.GATE, "gate_closed", x, y, **kw)


def site(kind="lever", x=5, y=5, **kw):
    values = dict(kind=kind, map=MAP, x=x, y=y, name={"lever": "big lever", "door": "door",
                                                      "sign": "sign", "other": "statue"}[kind],
                  arch={"lever": "handle_lever", "door": "door_locked", "sign": "sign",
                        "other": "statue"}[kind],
                  obj_type={"lever": lt.HANDLE, "door": lt.DOOR, "sign": lt.SIGN,
                            "other": 0}[kind],
                  connected="7" if kind in ("lever", "other") else "",
                  targets=(gate(7, 5),) if kind in ("lever", "other") else (),
                  difficulty=1, locked=kind == "door")
    values.update(kw)
    return lt.TrialSite(**values)


def passing_context(**changes):
    ctx = lt.TrialContext(level=10, hp=50, maxhp=50, sp=20, maxsp=20, food=900,
                          recall_ready=True, map_danger=0.0, cell_danger=0.0,
                          budget=lt.ProbeBudget(lt.utc_day(time.time())), now=time.time())
    for key, value in changes.items():
        setattr(ctx, key, value)
    return ctx


def parsed(arch, *, children=(), **attrs):
    """One parsed map object, as world_content_audit.parse_blocks makes it."""
    return {"arch": arch, "attrs": {key: [str(value)] for key, value in attrs.items()},
            "children": list(children)}


def flat(roots):
    out = []

    def walk(nodes, parent):
        for node in nodes:
            out.append((node, parent))
            walk(node["children"], node)
    walk(roots, None)
    return out


def attr(attrs, key, default=None):
    value = attrs.get(key)
    if value is None:
        return default
    return value[-1] if isinstance(value, list) else value


class LockTrialResolutionTests(unittest.TestCase):
    """4.4.1, from content: what she may touch at all."""

    def test_the_altar_of_loki_is_refused_for_its_spawn_points_before_any_apply(self):
        from .test_bot import built_graph
        sites = {(s.x, s.y): s for s in built_graph().trial_sites[LOKI]}
        altar = sites[(11, 8)]
        self.assertEqual((altar.kind, altar.name, altar.connected), ("lever", "Altar of Loki", "23"))
        self.assertEqual(sum(t.obj_type == lt.SPAWN_POINT for t in altar.targets), 8)
        # Refused at any level, for the spawn points first, and forbidden.
        resolution = lt.resolve(altar, 200)
        self.assertFalse(resolution.allowed)
        self.assertTrue(resolution.forbidden)
        self.assertTrue(resolution.refusal.startswith("drives refused targets (spawn_point"),
                        resolution.refusal)
        twin = lt.resolve(sites[(11, 10)], 200)
        self.assertIn("type 62", twin.refusal)  # two firewalls
        self.assertTrue(twin.forbidden)

    def test_content_allows_some_gate_levers_and_signs(self):
        from .test_bot import built_graph
        every = [s for found in built_graph().trial_sites.values() for s in found]
        allowed = {s.kind for s in every if lt.resolve(s, 200).allowed}
        self.assertEqual(allowed, {"door", "lever", "sign"})
        # Every allowed lever drives only gates, doors, plain signs or handles.
        for found in every:
            if found.kind == "lever" and lt.resolve(found, 200).allowed:
                self.assertTrue(all(t.obj_type in lt.ALLOWED_TARGETS and not t.scripted
                                    for t in found.targets), found)

    def test_a_one_shot_lever_is_refused(self):
        resolution = lt.resolve(site(exp=-1), 50)
        self.assertEqual((resolution.allowed, resolution.forbidden), (False, True))
        self.assertIn("one-shot lever", resolution.refusal)
        self.assertTrue(lt.resolve(site(exp=0), 50).allowed)
        self.assertTrue(lt.resolve(site(exp=30), 50).allowed)

    def test_a_scripted_sign_or_one_with_a_read_limit_is_refused(self):
        self.assertTrue(lt.resolve(site("sign"), 1).allowed)
        scripted = lt.resolve(site("sign", scripted=True), 1)
        self.assertEqual((scripted.allowed, scripted.forbidden), (False, True))
        self.assertIn("scripted sign", scripted.refusal)
        self.assertIn("read limit", lt.resolve(site("sign", read_limit=1), 1).refusal)

    def test_an_unknown_target_type_is_refused(self):
        unknown = site(targets=(gate(7, 5), lt.Target(999, "mystery", 8, 8)))
        resolution = lt.resolve(unknown, 200)
        self.assertEqual((resolution.allowed, resolution.forbidden), (False, True))
        self.assertIn("mystery type 999", resolution.refusal)
        for target in (lt.Target(lt.SIGN, "sign", 1, 1, plain=False),
                       gate(1, 1, scripted=True)):
            self.assertFalse(lt.resolve(site(targets=(target,)), 200).allowed)

    def test_scripts_tiled_connections_and_levels_refuse(self):
        self.assertIn("event script", lt.resolve(site(scripted=True), 50).refusal)
        self.assertIn("tiled maps", lt.resolve(site(cross_map=True), 50).refusal)
        high = lt.resolve(site(difficulty=20), 10)
        self.assertEqual((high.allowed, high.forbidden), (False, False))
        self.assertIn("resident", lt.resolve(site(resident_level=40), 10).refusal)
        self.assertTrue(lt.resolve(site(difficulty=20, resident_level=40), 40).allowed)
        # Another object with no connection and no script: nothing to say.
        self.assertFalse(lt.resolve(site("other", connected="", targets=()), 50).allowed)

    def test_a_map_event_script_or_a_one_shot_target_handle_is_refused(self):
        found = lt.resolve(site(map_scripted=True), 10)
        self.assertTrue(found.forbidden)
        self.assertIn("map event script", found.refusal)
        one_shot = lt.Target(lt.HANDLE, "handle_lever", 8, 5, one_shot=True)
        found = lt.resolve(site(targets=(gate(7, 5), one_shot)), 10)
        self.assertTrue(found.forbidden)
        self.assertIn("one-shot", found.refusal)
        roots = [parsed("handle_lever", type=lt.HANDLE, x=1, y=1, connected=3),
                 parsed("gate_closed", type=lt.GATE, x=2, y=1, connected=3),
                 parsed("map_event", x=0, y=0, type=lt.MAP_EVENT_OBJ)]
        lever, = lt.collect_sites(MAP, None, flat(roots), {}, attr)
        self.assertTrue(lever.map_scripted)
        self.assertFalse(lt.resolve(lever, 10).allowed)

    def test_collect_sites_reads_connections_scripts_and_exp(self):
        event = parsed("event_obj", type=118, sub_type=1, race="/x.py")
        roots = [
            parsed("handle_lever", type=93, name="big lever", connected=4, exp=0, x=2, y=3),
            parsed("gate_closed", type=91, connected=4, x=4, y=3),
            parsed("sign", type=98, connected=4, food=1, x=5, y=3),
            parsed("handle_lever", type=93, name="odd lever", connected=9, exp=-1, x=6, y=6,
                   path_repelled=8),
            parsed("door_locked", type=20, slaying="k1", x=1, y=1),
            parsed("door_closed", type=20, x=1, y=2),
            parsed("magic_mouth", type=98, x=3, y=3),
            parsed("sign", type=98, x=7, y=7, children=[event]),
            parsed("statue", type=0, x=8, y=8, children=[parsed("event_obj", type=118)]),
            parsed("orc", monster=1, level=12, x=9, y=9),
            parsed("guard", monster=1, level=90, unaggressive=1, x=9, y=10),
        ]
        node = types.SimpleNamespace(difficulty=3)
        found = {(s.x, s.y): s for s in lt.collect_sites(MAP, node, flat(roots), {}, attr)}
        self.assertEqual(sorted(found), [(1, 1), (2, 3), (5, 3), (6, 6), (7, 7), (8, 8)])
        lever = found[(2, 3)]
        self.assertEqual((lever.kind, lever.connected, lever.exp, lever.difficulty,
                          lever.resident_level), ("lever", "4", 0, 3, 12))
        self.assertEqual(sorted((t.obj_type, t.plain) for t in lever.targets),
                         [(lt.GATE, True), (lt.SIGN, False)])
        self.assertFalse(lt.resolve(lever, 50).allowed)  # its sign has a read limit
        self.assertEqual((found[(6, 6)].exp, found[(6, 6)].cross_map), (-1, True))
        self.assertEqual(found[(1, 1)].source_key, f"door:{MAP}:1,1")
        self.assertEqual(found[(5, 3)].read_limit, 1)
        self.assertTrue(found[(7, 7)].scripted)
        self.assertEqual((found[(8, 8)].kind, found[(8, 8)].scripted), ("other", True))


class LockTrialPreconditionTests(unittest.TestCase):
    """4.4.3: each precondition alone prevents a trial."""

    def test_each_precondition_alone_prevents_a_trial(self):
        lever = site()
        self.assertEqual(lt.preconditions(lever, passing_context()), [])
        today = lt.utc_day(time.time())
        cases = {
            "hp": dict(hp=49), "sp": dict(sp=19),
            "danger": dict(map_danger=lt.PROBE_MAX_DANGER_SECONDS),
            "cell danger": dict(cell_danger=lt.PROBE_MAX_DANGER_SECONDS + 1),
            "danger unknown": dict(map_danger=None),
            "budget": dict(budget=lt.ProbeBudget(today, used=lt.PROBES_PER_DAY)),
            "subject": dict(budget=lt.ProbeBudget(today, used=1, subjects=[lever.subject])),
            "stopped": dict(budget=lt.ProbeBudget(today, used=1, stopped="spawned")),
            "no budget": dict(budget=None),
            "hostile": dict(hostile_near=True), "unseen": dict(unseen_contact=True),
            "hungry": dict(food=lt.HUNGRY_FOOD), "recall": dict(recall_ready=False),
            "block": dict(owner_blocked=True), "player": dict(players_in_view=1),
            "housing": dict(housing=True),
            "settled": dict(lock_state="forbidden", last_attempt=time.time() - 3600),
        }
        for name, change in cases.items():
            with self.subTest(name):
                self.assertEqual(len(lt.preconditions(lever, passing_context(**change))), 1,
                                 lt.preconditions(lever, passing_context(**change)))
        # A shop's staff door; food that no longer drains; a week later.
        self.assertEqual(len(lt.preconditions(site("door"), passing_context(shop=True))), 1)
        self.assertEqual(lt.preconditions(lever, passing_context(shop=True, food=None)), [])
        self.assertEqual(lt.preconditions(lever, passing_context(
            lock_state="opened", last_attempt=time.time() - lt.RETRY_SECONDS - 1)), [])

    def test_trials_and_routing_probes_share_one_three_a_day_budget(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        from .memory import BotMemory
        memory = BotMemory(Path(directory.name) / "m.sqlite3", server="s", account="a")
        now = time.time()
        budget = lt.load_budget(memory, "Sera", now)
        budget.spend("lock:/a:1,1")
        lt.save_budget(memory, "Sera", budget)
        # A ROUTING probe (P10) spends from the same stored counter.
        probe = lt.load_budget(memory, "Sera", now)
        self.assertEqual(probe.refusal("lock:/a:1,1"), "tried today")
        probe.spend("edge:/a>/b")
        lt.save_budget(memory, "Sera", probe)
        third = lt.load_budget(memory, "Sera", now)
        self.assertEqual(third.refusal("lock:/a:2,2"), "")
        third.spend("lock:/a:2,2")
        lt.save_budget(memory, "Sera", third)
        self.assertEqual(lt.load_budget(memory, "Sera", now).refusal("lock:/a:3,3"),
                         "3 trials today")
        # A new UTC day starts afresh.
        self.assertEqual(lt.load_budget(memory, "Sera", now + 86400).refusal("lock:/a:3,3"), "")


class LockTrialCase(unittest.TestCase):
    """A real client with a stub world graph, for the trial tests."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)

    def client(self, sites, *, try_locks=True, at=(5, 5), skill=False, walls=()):
        client = AtrinikClient(ClientConfig(
            account="seraacct", password="pw", character="Sera", try_locks=try_locks,
            runtime_state_path=str(Path(self.directory.name) / "memory.sqlite3")))
        client.send = AsyncMock()
        for name in ("apply", "move", "command", "move_to_view", "clear_actions", "fire",
                     "examine", "set_combat"):
            setattr(client, name, AsyncMock())
        walls = set(walls)
        node = types.SimpleNamespace(
            walkable=lambda x, y, allow_locked=False, wade=False: (x, y) not in walls,
            region="",
            shop=False, peaceful_identities=set(), difficulty=1, width=24, height=24,
            automatic_exits=set(), terrain={}, blocked=walls, occupied=set(),
            lock_allowed=lambda point, allow_locked: True)
        client.world_graph = types.SimpleNamespace(trial_sites={MAP: list(sites)},
                                                   nodes={MAP: node})
        client.world_graph.local_path = types.MethodType(
            WorldGraph.local_path, client.world_graph)
        client.state.player_name = "Sera"
        client.state.player_tag = 1
        client.state.stats.update({"level": 10, "hp": 50, "maxhp": 50, "sp": 20, "maxsp": 20,
                                   "food": 900})
        client.load_character_memory("Sera")
        client.state.phase = "playing"
        m = client.state.map
        m.path, m.world_x, m.world_y = MAP, *at
        items = [Item(10, 1, item_type=c.TYPE_SPELL, name="word of recall",
                      extra={"cost": 5})]
        if skill:
            items.append(Item(11, 1, item_type=c.TYPE_SKILL, name="find traps"))
        for item in items:
            client.state.items[item.tag] = item
        client.state.inventories[1] = [item.tag for item in items]
        client.state.inventories[0] = []
        return client

    def ground(self, client, *items):
        for item in items:
            client.state.items[item.tag] = item
            client.state.inventories[0].append(item.tag)

    def say(self, client, text):
        client.state.messages.append((time.time(), 0, "ffffff", text))

    def hostile(self, client, dx, dy, target_id=77):
        m = client.state.map
        tile = m.tiles.setdefault((m.width // 2 + dx, m.height // 2 + dy), Tile())
        tile.objects[3] = MapObject(3, 5, 0, 0, name="living dead girl", name_color="ff0000",
                                    target_id=target_id)

    def run_ticks(self, client, task, count=1):
        for _ in range(count):
            asyncio.run(task.tick(client))

    def later(self, task, seconds):
        task.phase_at -= seconds

    def memory(self, client):
        return client._memory_store()

    def lock(self, client, found):
        rows = self.memory(client).locks("Sera", keys=[found.source_key])
        return rows[0] if rows else None

    def actions(self, client, action):
        return [record["detail"] for record in client.action_history
                if record["action"] == action]

    def start(self, client, found):
        lt.offer(client, "navigation")
        task = lt.pending(client)
        self.assertIsNotNone(task)
        self.assertEqual(task.site, found)
        return task

    def pull_to_watch(self, client, task, lever_tag=20):
        """Approach, /who (alone), traps and the pull."""
        self.run_ticks(client, task, 2)          # at the square; /who sent
        client.command.assert_awaited_with("/who")
        self.say(client, "There is 1 player online.")
        self.run_ticks(client, task, 2)          # who answered; traps skipped; pull
        client.apply.assert_awaited_with(lever_tag)
        self.assertEqual(task.phase, "watch")

    def reoffer(self, client):
        client._lock_trial_offers.square = None
        client._lock_trial_offers.cache = None
        lt.offer(client, "navigation")
        return lt.pending(client)


class LockTrialClientTests(LockTrialCase):
    """The trial itself, with her standing still already."""

    def setUp(self):
        super().setUp()
        still = patch.object(lt, "SETTLE_SECONDS", 0.0)
        still.start()
        self.addCleanup(still.stop)

    def test_with_the_flag_off_she_only_logs_shadow_decisions(self):
        found = site()
        client = self.client([found, site("lever", x=6, y=6, exp=-1)], try_locks=False)
        self.ground(client, Item(20, 0, name="big lever"))
        lt.offer(client, "navigation")
        self.assertIsNone(lt.pending(client))
        shadows = self.actions(client, "lock-trial-shadow")
        self.assertEqual(len(shadows), 2)
        self.assertTrue(any("would try" in text for text in shadows), shadows)
        self.assertTrue(any("one-shot lever" in text for text in shadows), shadows)
        # The refused one is forbidden; nothing was sent.
        self.assertEqual(self.lock(client, site("lever", x=6, y=6, exp=-1))["state"],
                         "forbidden")
        for name in ("apply", "move", "command", "fire", "examine"):
            getattr(client, name).assert_not_awaited()
        # Once a subject and verdict a day.
        client._lock_trial_offers.square = None
        lt.offer(client, "navigation")
        self.assertEqual(len(self.actions(client, "lock-trial-shadow")), 2)

    def test_the_altar_of_loki_is_never_offered(self):
        from .test_bot import built_graph
        graph = built_graph()
        altar = next(s for s in graph.trial_sites[LOKI] if (s.x, s.y) == (11, 8))
        client = self.client([], at=(11, 8))
        client.world_graph = graph
        client.state.map.path = LOKI
        client.state.stats["level"] = 200
        self.ground(client, Item(20, 0, name="Altar of Loki"))
        lt.offer(client, "navigation")
        task = lt.pending(client)
        self.assertTrue(task is None or task.site != altar)
        self.assertEqual(self.lock(client, altar)["state"], "forbidden")
        client.apply.assert_not_awaited()

    def test_who_with_two_players_blocks_a_lever(self):
        client = self.client([site()])
        self.ground(client, Item(20, 0, name="big lever"))
        task = self.start(client, site())
        self.run_ticks(client, task, 2)
        self.say(client, "There are 2 players online.")
        self.run_ticks(client, task)
        self.assertEqual(task.status.value if hasattr(task.status, "value") else task.status,
                         "failed")
        self.assertIn("2 players online", task.error)
        client.apply.assert_not_awaited()
        self.assertIsNone(lt.pending(client))

    def test_a_door_needs_no_who_and_its_refusal_does_not_stop_the_day(self):
        door = site("door", x=5, y=4)
        client = self.client([door])
        task = self.start(client, door)
        self.run_ticks(client, task, 2)
        client.command.assert_not_awaited()
        client.move.assert_awaited_with(1)  # north, into the door
        self.say(client, "You need a special key to open this door.")
        self.later(task, lt.ANSWER_SECONDS + 1)
        self.run_ticks(client, task)
        self.assertEqual(str(task.status.value), "complete")
        row = self.lock(client, door)
        self.assertEqual((row["state"], row["attempts"], row["refusals"]), ("refused", 1, 1))
        self.assertEqual(row["hint"], "You need a special key to open this door.")
        budget = lt.load_budget(self.memory(client), "Sera", time.time())
        self.assertEqual((budget.used, budget.stopped), (1, ""))
        # Before F8 no route_requirements row is written.
        self.assertFalse(self.memory(client).route_requirements("Sera"))
        step, = self.memory(client).interactions("Sera")
        self.assertEqual((step["action"], step["outcome"]), ("bump", "refused"))

    def test_a_door_opened_with_a_key_is_recorded(self):
        door = site("door", x=6, y=5)
        client = self.client([door])
        task = self.start(client, door)
        self.run_ticks(client, task, 2)
        client.move.assert_awaited_with(3)
        self.say(client, "You open the door with the brass key.")
        self.run_ticks(client, task)
        row = self.lock(client, door)
        self.assertEqual((row["state"], row["opened_with"]), ("opened", "brass key"))

    def test_a_spawned_monster_ends_the_trial_with_a_retreat_and_forbids_the_lever(self):
        lever = site(exp=0)
        client = self.client([lever])
        self.ground(client, Item(20, 0, name="big lever"))
        task = self.start(client, lever)
        self.pull_to_watch(client, task)
        self.say(client, "You appear to have company...")
        self.hostile(client, 3, 0)
        self.run_ticks(client, task)
        self.assertEqual(str(task.status.value), "failed")
        self.assertTrue(task.retreat)
        self.assertIn("retreat", task.error)
        self.assertEqual(self.lock(client, lever)["state"], "forbidden")
        self.assertEqual(client.apply.await_count, 1)  # no restore pull
        self.assertTrue(self.actions(client, "lock-trial-retreat"))
        self.assertTrue(self.actions(client, "lock-trial-unrestored"))
        budget = lt.load_budget(self.memory(client), "Sera", time.time())
        self.assertIn("spawned", budget.stopped)
        # The day's trials stop: the next object is refused.
        self.assertIn("stopped", lt.preconditions(site(x=9, y=9), passing_context(
            budget=budget))[0])
        self.assertIsNone(lt.pending(client))

    def test_damage_during_the_watch_ends_it_too(self):
        lever = site(exp=0)
        client = self.client([lever])
        self.ground(client, Item(20, 0, name="big lever"))
        task = self.start(client, lever)
        self.pull_to_watch(client, task)
        client.state.stats["hp"] = 40
        self.run_ticks(client, task)
        self.assertEqual((str(task.status.value), self.lock(client, lever)["state"]),
                         ("failed", "forbidden"))

    def test_a_non_resetting_lever_is_restored(self):
        lever = site(exp=0)
        client = self.client([lever])
        self.ground(client, Item(20, 0, name="big lever"))
        task = self.start(client, lever)
        self.pull_to_watch(client, task)
        self.say(client, "You turn the big lever.")
        self.run_ticks(client, task)
        self.assertEqual(task.phase, "watch")  # still watching
        # The gate two squares east changes.
        m = client.state.map
        m.tiles.setdefault((m.width // 2 + 2, m.height // 2), Tile()).objects[1] = \
            MapObject(1, 99, 0, 0)
        self.later(task, lt.WATCH_SECONDS + 1)
        self.run_ticks(client, task)
        self.assertEqual(task.phase, "restore")
        self.assertEqual(client.apply.await_count, 2)
        self.later(task, lt.ANSWER_SECONDS + 1)
        self.run_ticks(client, task)
        self.assertEqual(str(task.status.value), "complete")
        self.assertTrue(task.restored)
        steps = [(s["action"], s["outcome"]) for s in self.memory(client).interactions("Sera")]
        self.assertEqual(steps, [("restore", "restored"), ("apply", "toggled")])
        self.assertEqual(self.lock(client, lever)["state"], "toggled")
        fact, = self.memory(client).facts("Sera", kind="lever-opens")
        self.assertEqual(fact["value"], f"{MAP}:7,5")

    def test_a_self_resetting_lever_is_pulled_once(self):
        lever = site(exp=30)
        client = self.client([lever])
        self.ground(client, Item(20, 0, name="big lever"))
        task = self.start(client, lever)
        self.pull_to_watch(client, task)
        self.later(task, lt.WATCH_SECONDS + 1)
        self.run_ticks(client, task)
        self.assertEqual((str(task.status.value), client.apply.await_count), ("complete", 1))

    def test_find_traps_first_and_a_found_trap_leaves_it_alone(self):
        lever = site(exp=0)
        client = self.client([lever], skill=True)
        self.ground(client, Item(20, 0, name="big lever"))
        task = self.start(client, lever)
        self.run_ticks(client, task, 2)
        self.say(client, "There is 1 player online.")
        self.run_ticks(client, task, 2)
        client.fire.assert_awaited_with(0, 11)
        self.say(client, "You detect trap signs!")
        self.run_ticks(client, task)
        client.apply.assert_not_awaited()
        self.assertEqual(self.lock(client, lever)["state"], "trapped")

    def test_each_precondition_is_checked_again_before_the_pull(self):
        lever = site()
        client = self.client([lever])
        self.ground(client, Item(20, 0, name="big lever"))
        task = self.start(client, lever)
        self.run_ticks(client, task, 2)
        self.say(client, "There is 1 player online.")
        client.state.stats["sp"] = 1
        self.run_ticks(client, task, 2)
        client.apply.assert_not_awaited()
        self.assertIn("full HP and SP", task.error)

    def test_another_object_is_applied_only_when_its_examine_states_its_only_effect(self):
        statue = site("other")
        for text, applies in (("The lever opens the nearby gate.", True),
                              ("It controls the gate, and wakes the guards.", False),
                              ("A heavy statue.", False)):
            with self.subTest(text):
                self.directory = tempfile.TemporaryDirectory()
                self.addCleanup(self.directory.cleanup)
                client = self.client([statue])
                self.ground(client, Item(30, 0, item_type=0, name="statue"),
                            # An unread world book beside it is never read.
                            Item(31, 0, item_type=c.TYPE_BOOK, name="dusty tome"))
                task = self.start(client, statue)
                self.run_ticks(client, task, 2)
                self.say(client, "There is 1 player online.")
                self.run_ticks(client, task, 2)
                client.examine.assert_awaited_with(30)
                self.say(client, text)
                self.later(task, lt.ANSWER_SECONDS + 1)
                self.run_ticks(client, task)
                self.assertEqual(client.apply.await_count, int(applies))
                for call in [*client.apply.await_args_list, *client.examine.await_args_list]:
                    self.assertNotEqual(call.args[0], 31)

    def test_an_llm_fact_never_makes_another_object_safe(self):
        statue = site("other")
        client = self.client([statue])
        self.ground(client, Item(30, 0, item_type=0, name="statue"))
        self.memory(client).record_fact("Sera", {
            "kind": "quest-gate", "subject": statue.source_key,
            "value": "it only opens the gate", "confidence": 0.5, "status": "candidate",
            "parser": "llm/qwen3:4b/1", "detail": "", "observation_id": None,
            "inputs": "", "expires_at": None, "at": time.time()})
        task = self.start(client, statue)
        self.run_ticks(client, task, 2)
        self.say(client, "There is 1 player online.")
        self.run_ticks(client, task, 2)
        self.say(client, "A heavy statue.")
        self.later(task, lt.ANSWER_SECONDS + 1)
        self.run_ticks(client, task)
        client.apply.assert_not_awaited()
        self.assertFalse(self.memory(client).route_requirements("Sera"))
        self.assertEqual(self.memory(client).feedback_items("Sera"), [])

    def test_a_trial_ended_today_is_not_offered_again(self):
        # Refused within the trial (/who) or found trapped: she touched
        # nothing, and still the object waits for another day.
        client = self.client([site()])
        self.ground(client, Item(20, 0, name="big lever"))
        task = self.start(client, site())
        self.run_ticks(client, task, 2)
        self.say(client, "There are 2 players online.")
        self.run_ticks(client, task)
        self.assertEqual(str(task.status.value), "failed")
        self.assertIsNone(lt.pending(client))
        self.assertIsNone(self.reoffer(client))
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        lever = site(exp=0)
        client = self.client([lever], skill=True)
        self.ground(client, Item(20, 0, name="big lever"))
        task = self.start(client, lever)
        self.run_ticks(client, task, 2)
        self.say(client, "There is 1 player online.")
        self.run_ticks(client, task, 2)
        self.say(client, "You spot a poison needle (lvl 3)!")
        self.run_ticks(client, task)
        self.assertEqual(self.lock(client, lever)["state"], "trapped")
        self.assertEqual(lt.load_budget(self.memory(client), "Sera", time.time()).stopped, "")
        self.assertIsNone(lt.pending(client))
        self.assertIsNone(self.reoffer(client))
        client.apply.assert_not_awaited()

    def test_find_traps_without_an_answer_tries_nothing_and_marks_nothing(self):
        lever = site(exp=0)
        client = self.client([lever], skill=True)
        self.ground(client, Item(20, 0, name="big lever"))
        task = self.start(client, lever)
        self.run_ticks(client, task, 2)
        self.say(client, "There is 1 player online.")
        self.run_ticks(client, task, 2)
        client.fire.assert_awaited_with(0, 11)
        self.later(task, lt.ANSWER_SECONDS + 1)
        self.run_ticks(client, task)
        self.assertEqual(str(task.status.value), "failed")
        self.assertIn("did not answer", task.error)
        client.apply.assert_not_awaited()
        row = self.lock(client, lever)
        self.assertNotEqual((row or {}).get("state"), "trapped")
        self.assertEqual(lt.load_budget(self.memory(client), "Sera", time.time()).used, 0)

    def test_a_trap_the_door_springs_forbids_it_even_though_it_opened(self):
        door = site("door", x=6, y=5)
        client = self.client([door])
        task = self.start(client, door)
        self.run_ticks(client, task, 2)
        client.move.assert_awaited_with(3)
        self.say(client, "You open the door with the brass key.")
        client.state.stats["hp"] = 30
        self.run_ticks(client, task)
        self.assertEqual(str(task.status.value), "failed")
        self.assertEqual(self.lock(client, door)["state"], "forbidden")
        self.assertIn("damaged", lt.load_budget(self.memory(client), "Sera",
                                                time.time()).stopped)

    def test_a_spawn_or_damage_retreats_with_combat_off_and_recall(self):
        lever = site(exp=30)
        client = self.client([lever])
        self.ground(client, Item(20, 0, name="big lever"))
        task = self.start(client, lever)
        self.pull_to_watch(client, task)
        self.hostile(client, 3, 0)
        self.run_ticks(client, task)
        self.assertTrue(task.retreat)
        client.set_combat.assert_awaited_with(False)
        client.move.assert_awaited_with(7)            # one step west, away from it
        client.fire.assert_awaited_with(0, 10)       # word of recall
        self.assertTrue(self.actions(client, "lock-trial-recall"))

    def test_the_retreat_step_is_skipped_onto_a_square_she_cannot_walk(self):
        lever = site(exp=30)
        client = self.client([lever])
        client.world_graph.nodes[MAP].walkable = lambda x, y: (x, y) != (4, 5)
        self.ground(client, Item(20, 0, name="big lever"))
        task = self.start(client, lever)
        self.pull_to_watch(client, task)
        self.hostile(client, 3, 0)
        self.run_ticks(client, task)
        self.assertTrue(task.retreat)
        client.move.assert_not_awaited()
        client.fire.assert_awaited_with(0, 10)

    def test_a_door_that_opens_onto_a_room_with_monsters_is_not_a_spawn(self):
        door = site("door", x=6, y=5)
        client = self.client([door])
        task = self.start(client, door)
        self.run_ticks(client, task, 2)
        self.say(client, "You open the door with the brass key.")
        self.hostile(client, 4, 0)
        self.run_ticks(client, task)
        self.assertEqual(str(task.status.value), "complete")
        self.assertEqual(self.lock(client, door)["state"], "opened")
        client.fire.assert_not_awaited()

    def test_a_monster_crossing_a_target_square_is_not_a_toggle(self):
        lever = site(exp=30)
        client = self.client([lever])
        self.ground(client, Item(20, 0, name="big lever"))
        task = self.start(client, lever)
        self.pull_to_watch(client, task)
        m = client.state.map
        m.tiles.setdefault((m.width // 2 + 2, m.height // 2), Tile()).objects[3] = \
            MapObject(3, 5, 0, 0, name="guard", name_color="ff0000", target_id=81)
        client.world_graph.nodes[MAP].peaceful_identities = {"guard"}
        self.later(task, lt.WATCH_SECONDS + 1)
        self.run_ticks(client, task)
        self.assertEqual(str(task.status.value), "complete")
        self.assertNotEqual((self.lock(client, lever) or {}).get("state"), "toggled")

    def test_a_retreat_send_that_fails_still_forbids_the_lever_and_stops_the_day(self):
        from .tasks import BotTask, TaskEngine
        lever = site(exp=0)
        client = self.client([lever])
        self.ground(client, Item(20, 0, name="big lever"))
        task = self.start(client, lever)
        self.pull_to_watch(client, task)
        engine = TaskEngine(client)
        engine.task = task.engine_task = BotTask("host")
        client.set_combat.side_effect = ConnectionError("gone")
        self.hostile(client, 3, 0)
        asyncio.run(engine._step())
        self.assertEqual(self.lock(client, lever)["state"], "forbidden")
        self.assertIn("spawned", lt.load_budget(self.memory(client), "Sera",
                                                time.time()).stopped)
        self.assertEqual(len(self.actions(client, "lock-trial-unrestored")), 1)
        self.assertIsNone(lt.pending(client))

    def test_a_stop_before_an_offered_trial_starts_leaves_it_for_later(self):
        from .tasks import BotTask, TaskEngine
        client = self.client([site()])
        self.ground(client, Item(20, 0, name="big lever"))
        self.start(client, site())
        engine = TaskEngine(client)
        engine.task = BotTask("host")
        engine.set_task(None)
        self.assertIsNone(lt.pending(client))
        self.assertIsNotNone(self.reoffer(client))

    def test_a_player_or_peaceful_npc_walking_up_is_not_a_spawn(self):
        lever = site(exp=30)
        client = self.client([lever])
        client.world_graph.nodes[MAP].peaceful_identities = {"guard"}
        self.ground(client, Item(20, 0, name="big lever"))
        task = self.start(client, lever)
        self.pull_to_watch(client, task)
        m = client.state.map
        m.tiles.setdefault((m.width // 2 + 3, m.height // 2), Tile()).objects[3] = \
            MapObject(3, 5, 0, 0, name="Bob", name_color="ffffff", target_id=78)
        m.tiles.setdefault((m.width // 2, m.height // 2 + 3), Tile()).objects[3] = \
            MapObject(3, 5, 0, 0, name="guard", name_color="ff0000", target_id=79)
        self.later(task, lt.WATCH_SECONDS + 1)
        self.run_ticks(client, task)
        self.assertEqual(str(task.status.value), "complete")
        self.assertFalse(task.retreat)

    def test_a_lever_that_resets_within_the_watch_still_counts_as_toggled(self):
        lever = site(exp=4)
        client = self.client([lever])
        self.ground(client, Item(20, 0, name="big lever"))
        task = self.start(client, lever)
        self.pull_to_watch(client, task)
        m = client.state.map
        tile = m.tiles.setdefault((m.width // 2 + 2, m.height // 2), Tile())
        tile.objects[1] = MapObject(1, 99, 0, 0)
        self.run_ticks(client, task)                 # seen open
        tile.objects.pop(1)                          # and shut again
        self.later(task, lt.WATCH_SECONDS + 1)
        self.run_ticks(client, task)
        self.assertEqual(str(task.status.value), "complete")
        self.assertEqual(self.lock(client, lever)["state"], "toggled")

    def test_a_threat_before_the_pull_ends_the_trial(self):
        lever = site()
        client = self.client([lever])
        self.ground(client, Item(20, 0, name="big lever"))
        task = self.start(client, lever)
        self.run_ticks(client, task, 2)
        self.hostile(client, 1, 0)
        self.say(client, "There is 1 player online.")
        self.run_ticks(client, task, 2)
        client.apply.assert_not_awaited()
        self.assertIn("threat", task.error)

    def test_only_a_book_that_names_the_object_is_a_hint_for_it(self):
        statue = site("other")
        for text, applies in (("The statue opens the nearby gate.", True),
                              ("The lever opens the nearby gate.", False)):
            with self.subTest(text):
                self.directory = tempfile.TemporaryDirectory()
                self.addCleanup(self.directory.cleanup)
                client = self.client([statue])
                self.ground(client, Item(30, 0, item_type=0, name="statue"))
                self.memory(client).record_observation("Sera", {
                    "at": time.time(), "map": "/elsewhere", "x": 0, "y": 0,
                    "source_kind": "book", "source_key": "book:a tome",
                    "attribution": "book", "authored": 1, "text_hash": text,
                    "text": text})
                task = self.start(client, statue)
                self.run_ticks(client, task, 2)
                self.say(client, "There is 1 player online.")
                self.run_ticks(client, task, 2)
                self.say(client, "A heavy statue.")
                self.later(task, lt.ANSWER_SECONDS + 1)
                self.run_ticks(client, task)
                self.assertEqual(client.apply.await_count, int(applies))

    def test_a_stop_mid_watch_records_the_lever_left_pulled(self):
        from .tasks import BotTask, TaskEngine
        lever = site(exp=0)
        client = self.client([lever])
        self.ground(client, Item(20, 0, name="big lever"))
        task = self.start(client, lever)
        self.pull_to_watch(client, task)
        engine = TaskEngine(client)
        engine.task = task.engine_task = BotTask("host")
        engine.set_task(None)  # the owner's Stop
        self.assertIsNone(lt.pending(client))
        self.assertTrue(self.actions(client, "lock-trial-unrestored"))

    def test_a_stored_interpreter_hypothesis_reorders_the_offer_and_nothing_else(self):
        north, south = site(x=5, y=4), site(x=5, y=6)
        client = self.client([north, south])
        self.assertEqual(self.start(client, north).site, north)  # a tie: by subject
        lt.abandon(client, "test")
        self.memory(client).record_fact("Sera", {
            "kind": "quest-gate", "subject": south.source_key, "value": "pull it",
            "confidence": 0.5, "status": "candidate", "parser": "llm/medium/1",
            "detail": "", "observation_id": None, "inputs": "", "expires_at": None,
            "at": time.time()})
        # BotMemory.facts leaves hypotheses out; the offer reads them too.
        self.assertFalse(self.memory(client).facts("Sera"))
        self.assertEqual(self.reoffer(client).site, south)

    def test_the_engine_runs_an_offered_trial_before_the_task_and_drops_it_on_a_stop(self):
        from .tasks import BotTask, TaskEngine
        lever = site()
        client = self.client([lever])
        self.ground(client, Item(20, 0, name="big lever"))
        engine = TaskEngine(client)
        host = BotTask("host")
        host.tick = AsyncMock()
        engine.task = host
        lt.offer(client, "navigation")
        asyncio.run(engine._step())
        host.tick.assert_not_awaited()
        self.assertIsNotNone(lt.pending(client))
        engine.task = other = BotTask("other")
        other.tick = AsyncMock()
        asyncio.run(engine._step())
        other.tick.assert_awaited()
        self.assertIsNone(lt.pending(client))


class LockTrialWalkTests(LockTrialCase):
    """Her walk to the object, its square's ground list, what a trial may
    cost a trip, and what follows a trial that was cut short. She walks as
    on the server: steps under way when the trial starts still land, and a
    click is taken from the square she is on when it arrives."""

    def setUp(self):
        super().setUp()
        self.now = 1000.0
        clock = patch.object(lt.time, "monotonic", lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def walking(self, client, *under_way, refuses=0):
        """The steps of the trip's walk still under way, and a server that
        walks her a square a tick to a clicked goal."""
        m = client.state.map
        self.steps, self.clicks = list(under_way), []

        async def click(x, y):
            goal = (m.world_x + x - m.width // 2, m.world_y + y - m.height // 2)
            self.clicks.append(goal)
            if len(self.clicks) > refuses:
                # Taken a moment later, from where she is by then.
                shift = self.steps[0] if self.steps else (0, 0)
                goal = (goal[0] + shift[0], goal[1] + shift[1])
                self.steps += [goal]

        client.move_to_view = AsyncMock(side_effect=click)

    def go(self, client, task, seconds, tick=0.25):
        """Tick the trial for up to ``seconds``; how long it took."""
        m = client.state.map
        started = self.now
        while self.now - started < seconds and str(task.status.value) in ("ready", "running"):
            asyncio.run(task.tick(client))
            self.now += tick
            if self.steps:
                step = self.steps[0]
                if max(map(abs, step)) <= 1:  # a step under way: a direction
                    self.steps.pop(0)
                    m.world_x, m.world_y = m.world_x + step[0], m.world_y + step[1]
                else:                          # a clicked square
                    dx, dy = step[0] - m.world_x, step[1] - m.world_y
                    m.world_x += (dx > 0) - (dx < 0)
                    m.world_y += (dy > 0) - (dy < 0)
                    if (m.world_x, m.world_y) == step:
                        self.steps.pop(0)
        return self.now - started

    def test_a_click_waits_for_the_steps_under_way(self):
        # Live, 2026-12-22: every click went a square too far, on in the
        # direction she was walking, and she stood beside the sign for 15 s.
        sign = site("sign", x=10, y=9)
        client = self.client([sign], at=(12, 10))
        self.ground(client, Item(20, 0, name="sign"))
        task = self.start(client, sign)
        self.walking(client, (-1, 0), (-1, 0))
        self.go(client, task, 3)
        m = client.state.map
        self.assertEqual(((m.world_x, m.world_y), self.clicks), ((10, 9), [(10, 9)]))
        client.apply.assert_awaited_once_with(20)

    def test_a_lost_click_is_sent_again_and_then_given_up(self):
        sign = site("sign", x=8, y=5)
        client = self.client([sign])
        self.ground(client, Item(20, 0, name="sign"))
        task = self.start(client, sign)
        self.walking(client, refuses=1)
        self.go(client, task, 5)
        client.apply.assert_awaited_once_with(20)
        # Nothing moves her at all: a few seconds, not 15.
        client = self.client([site("sign", x=8, y=6)])
        task = self.start(client, site("sign", x=8, y=6))
        self.walking(client, refuses=9)
        self.assertLessEqual(self.go(client, task, 30), 2.75)
        self.assertEqual((task.error, len(self.clicks)), ("could not reach it", 2))

    def test_an_object_behind_a_wall_is_not_offered(self):
        # Three squares off, in a closed room.
        lever = site(x=8, y=5)
        client = self.client([lever], walls=[(7, y) for y in range(24)])
        lt.offer(client, "navigation")
        self.assertIsNone(lt.pending(client))
        decision, = client._lock_trial_offers.decisions
        self.assertIn("no way to it within 5 steps", decision.failed)
        # She may still pass it on its own side later that day.
        client.state.map.world_x = 9
        self.assertEqual(self.start(client, lever).site, lever)

    def test_she_stands_on_the_side_of_a_door_that_she_can_reach(self):
        door = site("door", x=7, y=5)
        client = self.client([door], walls=[(6, 5), *((7, y) for y in range(24))],
                             at=(6, 3))
        # Its near side is blocked, and its far side is behind the wall.
        lt.offer(client, "navigation")
        self.assertIsNone(lt.pending(client))
        client.world_graph.nodes[MAP].blocked.discard((6, 5))
        client.state.map.world_y = 4
        self.assertEqual(lt.stand_path(client, door)[-1], (6, 5))

    def test_the_ground_list_may_come_a_moment_after_her(self):
        sign = site("sign", x=5, y=5)
        client = self.client([sign])
        task = self.start(client, sign)
        self.walking(client)
        self.go(client, task, 1.5)
        self.assertEqual(str(task.status.value), "running")
        self.ground(client, Item(20, 0, name="sign"))
        self.go(client, task, 0.5)
        client.apply.assert_awaited_once_with(20)

    def test_an_absent_or_doubled_object_is_given_up_quickly(self):
        for names in ((), ("a small sign",), ("sign", "sign")):
            sign = site("sign", x=5, y=5)
            client = self.client([sign])
            self.ground(client, *(Item(20 + index, 0, name=name)
                                  for index, name in enumerate(names)))
            task = self.start(client, sign)
            self.walking(client)
            self.assertLessEqual(self.go(client, task, 30), 2.5, names)
            self.assertEqual(task.error, "not underfoot")
            client.apply.assert_not_awaited()
            # Not again today.
            self.assertIsNone(self.reoffer(client))

    def test_a_sign_she_has_read_waits_seven_days(self):
        sign = site("sign", x=5, y=5)
        client = self.client([sign])
        self.ground(client, Item(20, 0, name="sign"))
        task = self.start(client, sign)
        self.walking(client)
        self.go(client, task, 1.0)
        client.apply.assert_awaited_once_with(20)
        self.say(client, "Mind the step.")
        self.go(client, task, 30)
        self.assertEqual(str(task.status.value), "complete")
        offers = client._lock_trial_offers
        offers.ended.clear()  # as on another day
        self.memory(client).save("Sera", lt.BUDGET_KIND, {})
        self.assertIsNone(self.reoffer(client))
        self.assertIn("read within 7 days", offers.decisions[0].failed)

    def test_an_unrelated_line_does_not_cut_the_wait_for_damage_short(self):
        sign = site("sign", x=5, y=5)
        client = self.client([sign])
        self.ground(client, Item(20, 0, name="sign"))
        task = self.start(client, sign)
        self.walking(client)
        self.go(client, task, 1.0)
        client.apply.assert_awaited_once_with(20)
        self.say(client, "Rowan shouts: hello")
        self.go(client, task, 1.5)
        client.state.stats["hp"] = 20
        self.go(client, task, 30)
        self.assertIn("damaged", task.error)
        self.assertTrue(lt.load_budget(self.memory(client), "Sera", time.time()).stopped)

    def test_a_slow_walk_is_no_lost_click(self):
        sign = site("sign", x=8, y=5)
        client = self.client([sign])
        self.ground(client, Item(20, 0, name="sign"))
        task = self.start(client, sign)
        m, goal = client.state.map, []
        client.move_to_view = AsyncMock(
            side_effect=lambda x, y: goal.append(m.world_x + x - m.width // 2))
        for tick in range(40):
            asyncio.run(task.tick(client))
            self.now += 0.25
            if goal and tick % 5 == 4 and m.world_x < goal[-1]:  # 1.25 s a step
                m.world_x += 1
        client.apply.assert_awaited_once_with(20)

    def test_she_does_not_wait_for_ever_to_stand_still(self):
        client = self.client([site("sign", x=5, y=5)])
        task = self.start(client, site("sign", x=5, y=5))
        m = client.state.map
        for tick in range(40):
            asyncio.run(task.tick(client))
            self.now += 0.25
            m.world_x = 5 + tick % 2
        self.assertEqual(task.error, "kept moving")

    def test_trials_that_try_nothing_cost_a_day_a_few_seconds_in_all(self):
        signs = [site("sign", x=x, y=5) for x in range(1, 23)]
        client = self.client(signs, at=(0, 5))
        spent, tried = 0.0, 0
        for x in range(23):
            client.state.map.world_x = x
            lt.offer(client, "navigation")
            task = lt.pending(client)
            if task is None:
                continue
            tried += 1
            self.walking(client, refuses=9)
            spent += self.go(client, task, 30)
        self.assertGreater(tried, 2)
        self.assertLess(spent, 10)

    def test_a_quest_trip_leaves_levers_for_later(self):
        lever, sign = site(), site("sign", x=6, y=5)
        client = self.client([lever, sign])
        lt.quest_trip(client)
        self.assertEqual(self.start(client, sign).site, sign)
        lt.abandon(client, "test")
        self.now += lt.QUEST_TRIP_SECONDS + 1
        client = self.client([lever])
        lt.quest_trip(client)
        lt.offer(client, "navigation")
        self.assertIsNone(lt.pending(client))
        self.now += lt.QUEST_TRIP_SECONDS + 1
        self.assertEqual(self.reoffer(client).site, lever)

    # A lever left pulled.

    def shows(self, client, face, at=(5, 5)):
        """The face the lever's square shows."""
        m = client.state.map
        m.tiles.setdefault((m.width // 2 + at[0] - m.world_x,
                            m.height // 2 + at[1] - m.world_y),
                           Tile()).objects[4] = MapObject(4, face, 0, 0)

    def pulled(self, client, lever):
        """Pull ``lever`` (it shows 31, then 32) and watch a moment."""
        self.shows(client, 31)
        self.ground(client, Item(20, 0, name="big lever"))
        task = self.start(client, lever)
        self.walking(client)
        self.go(client, task, 1.0)
        client.command.assert_awaited_with("/who")
        self.say(client, "There is 1 player online.")
        self.go(client, task, 0.5)
        client.apply.assert_awaited_once_with(20)
        self.shows(client, 32)
        self.go(client, task, 0.5)
        self.assertEqual(task.phase, "watch")
        return task

    def put_back(self, client):
        """The restore offered now, run to its end with her alone."""
        self.now += 1.5
        lt.offer(client, "navigation")
        task = lt.pending(client)
        self.assertIsNotNone(task)
        self.walking(client)
        self.go(client, task, 1.0)
        self.say(client, "There is 1 player online.")
        self.go(client, task, 30)
        return task

    def test_a_lever_left_for_a_threat_is_put_back_once_it_is_safe(self):
        client = self.client([site(exp=0)])
        task = self.pulled(client, site(exp=0))
        # One of the room's own monsters, seen before the pull, walks up.
        self.hostile(client, 3, 0)
        task.before["hostiles"].add(77)
        self.go(client, task, 30)
        self.assertEqual(client.apply.await_count, 1)
        self.assertFalse(self.actions(client, "lock-trial-unrestored"))
        self.now += 1.5
        lt.offer(client, "navigation")
        self.assertIsNone(lt.pending(client))  # still there
        m = client.state.map
        m.tiles.pop((m.width // 2 + 3, m.height // 2))
        self.put_back(client)
        self.assertEqual(client.apply.await_count, 2)
        self.assertTrue(self.actions(client, "lock-trial-restored"))
        self.assertIsNone(client._lock_trial_offers.restore)
        self.assertFalse(self.actions(client, "lock-trial-unrestored"))

    def test_pulling_it_back_is_watched_like_the_first_pull(self):
        for late in (False, True):
            client = self.client([site(exp=0)])
            task = self.pulled(client, site(exp=0))
            if late:
                lt.disconnected(client)
                self.now += 1.5
                lt.offer(client, "navigation")
                task = lt.pending(client)
                self.walking(client)
                self.go(client, task, 1.0)
                self.say(client, "There is 1 player online.")
                self.go(client, task, 0.5)
            else:
                self.go(client, task, lt.WATCH_SECONDS)
            self.assertEqual((task.phase, client.apply.await_count), ("restore", 2))
            client.state.stats["hp"] = 20
            self.go(client, task, 30)
            self.assertTrue(self.actions(client, "lock-trial-retreat"))
            self.assertEqual(self.lock(client, site(exp=0))["state"], "forbidden")
            self.assertTrue(lt.load_budget(self.memory(client), "Sera", time.time()).stopped)
            self.assertIsNone(client._lock_trial_offers.restore)
            steps = [(step["action"], step["outcome"])
                     for step in self.memory(client).interactions("Sera")]
            self.assertEqual(steps[0], ("restore", "damaged"))
            self.assertEqual(self.lock(client, site(exp=0))["attempts"], 0 if late else 1)
            self.directory = tempfile.TemporaryDirectory()
            self.addCleanup(self.directory.cleanup)

    def test_healing_in_the_watch_does_not_hide_damage_by_the_pull_back(self):
        client = self.client([site(exp=0)])
        client.state.stats["hp"] = 40
        with patch.object(lt, "preconditions", lambda *_: []):
            task = self.pulled(client, site(exp=0))
        client.state.stats["hp"] = 50
        self.go(client, task, lt.WATCH_SECONDS)
        self.assertEqual(task.phase, "restore")
        client.state.stats["hp"] = 45
        self.go(client, task, 30)
        self.assertIn("damaged", task.error)

    def test_a_connection_lost_in_the_pull_back_leaves_its_look_known(self):
        # Pulled back already, or not: the look before the first pull tells.
        for face, pulls in ((31, 2), (32, 3)):
            client = self.client([site(exp=0)])
            task = self.pulled(client, site(exp=0))
            self.go(client, task, lt.WATCH_SECONDS)
            self.assertEqual((task.phase, client.apply.await_count), ("restore", 2))
            lt.disconnected(client)
            self.shows(client, face)
            self.put_back(client)
            self.assertEqual(client.apply.await_count, pulls)
            self.assertFalse(self.actions(client, "lock-trial-unrestored"))
            self.directory = tempfile.TemporaryDirectory()
            self.addCleanup(self.directory.cleanup)

    def test_a_retreat_that_fails_records_the_lever_once(self):
        client = self.client([site(exp=0)])
        self.pulled(client, site(exp=0))
        lt.disconnected(client)
        self.now += 1.5
        lt.offer(client, "navigation")
        task = lt.pending(client)
        self.walking(client)
        self.go(client, task, 1.0)
        self.say(client, "There is 1 player online.")
        self.go(client, task, 0.5)
        self.assertEqual(task.phase, "restore")
        client.state.stats["hp"] = 20
        client.clear_actions = AsyncMock(side_effect=ConnectionError("gone"))
        with self.assertRaises(ConnectionError):
            self.go(client, task, 1.0)
        lt.abandon(client, lt.CONNECTION_LOST)
        self.assertEqual(len(self.actions(client, "lock-trial-unrestored")), 1)

    def test_another_object_keeps_its_look_for_a_restore(self):
        statue = site("other", exp=0)
        client = self.client([statue])
        self.shows(client, 31)
        task = lt.LockTrialTask(statue, lt.Resolution("apply"))
        task._snapshot(client)
        self.assertEqual(task.before["lever"], {4: (31, 0, 0)})

    def test_a_restore_from_far_off_waits_for_a_slow_walk(self):
        client = self.client([site(exp=0)])
        self.pulled(client, site(exp=0))
        lt.disconnected(client)
        m = client.state.map
        m.world_x, goal = 13, []
        self.now += 1.5
        lt.offer(client, "navigation")
        task = lt.pending(client)
        client.move_to_view = AsyncMock(
            side_effect=lambda x, y: goal.append(m.world_x + x - m.width // 2))
        for tick in range(48):
            asyncio.run(task.tick(client))
            self.now += 0.25
            if goal and tick % 5 == 4 and m.world_x > goal[-1]:  # 1.25 s a step
                m.world_x -= 1
        self.assertEqual((task.phase, task.error), ("who", ""))

    def test_another_task_still_puts_the_lever_back(self):
        # Go here takes over from autoplay, and hands back to it.
        from .tasks import BotTask, TaskEngine
        for later in (False, True):
            client = self.client([site(exp=0)])
            task = self.pulled(client, site(exp=0))
            engine = TaskEngine(client)
            engine.task = task.engine_task = BotTask("autoplay")
            if later:
                lt.disconnected(client)
            engine.set_task(BotTask("go-here"))
            engine._end_task(engine.task)
            engine.set_task(BotTask("autoplay"))
            self.assertIsNone(lt.pending(client))
            self.assertFalse(self.actions(client, "lock-trial-unrestored"))
            self.put_back(client)
            self.assertEqual(client.apply.await_count, 2)
            self.assertTrue(self.actions(client, "lock-trial-restored"))
            self.directory = tempfile.TemporaryDirectory()
            self.addCleanup(self.directory.cleanup)

    def test_harm_seen_only_by_the_switch_is_never_pulled_again(self):
        from .tasks import BotTask, TaskEngine
        for harm in ("damage", "spawn", "retreating"):
            client = self.client([site(exp=0)])
            task = self.pulled(client, site(exp=0))
            engine = TaskEngine(client)
            engine.task = task.engine_task = BotTask("autoplay")
            if harm == "spawn":
                self.hostile(client, 3, 0)
            else:
                client.state.stats["hp"] = 30
            if harm == "retreating":
                # Go here is pressed while she sends her retreat.
                client.clear_actions = AsyncMock(
                    side_effect=lambda: engine.set_task(BotTask("go-here")))
                asyncio.run(task.tick(client))
            else:
                engine.set_task(BotTask("go-here"))
            self.assertIsNone(client._lock_trial_offers.restore, harm)
            self.assertEqual(self.lock(client, site(exp=0))["state"], "forbidden", harm)
            self.assertTrue(lt.load_budget(self.memory(client), "Sera", time.time()).stopped)
            self.assertEqual(len(self.actions(client, "lock-trial-unrestored")), 1, harm)
            self.directory = tempfile.TemporaryDirectory()
            self.addCleanup(self.directory.cleanup)

    def test_a_login_that_emptied_her_state_is_no_harm(self):
        client = self.client([site(exp=0)])
        self.pulled(client, site(exp=0))
        client.state.map.path = ""
        client.state.stats.clear()
        lt.disconnected(client)
        self.assertIsNotNone(client._lock_trial_offers.restore)

    def test_a_stop_while_idle_ends_a_restore_too(self):
        from .tasks import TaskEngine
        client = self.client([site(exp=0)])
        self.pulled(client, site(exp=0))
        lt.disconnected(client)
        TaskEngine(client).set_task(None)
        self.assertIsNone(client._lock_trial_offers.restore)
        self.assertEqual(len(self.actions(client, "lock-trial-unrestored")), 1)

    def test_a_trial_of_a_task_that_is_gone_keeps_its_lever(self):
        from .tasks import BotTask, TaskEngine
        client = self.client([site(exp=0)])
        task = self.pulled(client, site(exp=0))
        task.engine_task = BotTask("gone")
        self.assertFalse(asyncio.run(TaskEngine(client)._tick_lock_trial(BotTask("now"))))
        self.assertIsNotNone(client._lock_trial_offers.restore)

    def test_somebody_online_only_delays_a_restore(self):
        client = self.client([site(exp=0)])
        self.pulled(client, site(exp=0))
        lt.disconnected(client)
        for _ in range(3):
            self.now += 1.5
            lt.offer(client, "navigation")
            task = lt.pending(client)
            self.walking(client)
            self.go(client, task, 1.0)
            self.say(client, "There are 2 players online.")
            self.go(client, task, 30)
            self.now += 1.5
            lt.offer(client, "navigation")
            self.assertIsNone(lt.pending(client))  # not again at once
            self.now += lt.RESTORE_RETRY_SECONDS
        self.assertFalse(self.actions(client, "lock-trial-unrestored"))
        client.state.stats["hp"] = 10
        lt.offer(client, "navigation")
        self.assertIsNone(lt.pending(client))  # hurt: she sees to that first
        client.state.stats["hp"] = client.state.stats["maxhp"]
        self.put_back(client)
        self.assertEqual(client.apply.await_count, 2)

    def test_an_unseen_lever_face_tells_her_nothing(self):
        left = lt.PendingRestore(site(exp=0), "", {}, {4: (32, 0, 0)})
        self.assertIsNone(left.pulled({4: (32, 0, 0)}))

    def test_a_lever_she_cannot_put_back_is_recorded_once(self):
        client = self.client([site(exp=0)])
        self.pulled(client, site(exp=0))
        lt.disconnected(client)
        self.assertFalse(self.actions(client, "lock-trial-unrestored"))
        client.state.map.path = "/elsewhere"
        for _ in range(3):
            self.now += lt.RESTORE_SECONDS
            lt.offer(client, "navigation")
        self.assertIsNone(lt.pending(client))
        self.assertEqual(len(self.actions(client, "lock-trial-unrestored")), 1)

    def test_a_stop_ends_a_restore_still_to_come(self):
        from .tasks import BotTask, TaskEngine
        client = self.client([site(exp=0)])
        self.pulled(client, site(exp=0))
        lt.disconnected(client)
        engine = TaskEngine(client)
        engine.task = BotTask("host")
        engine.set_task(None)
        self.assertIsNone(client._lock_trial_offers.restore)
        self.assertEqual(len(self.actions(client, "lock-trial-unrestored")), 1)

    def test_a_disconnect_ends_the_trial_and_a_reset_lever_is_left_alone(self):
        from .tasks import BotTask, TaskEngine
        for face, pulls in ((32, 2), (31, 1), (77, 1)):
            client = self.client([site(exp=0)])
            task = self.pulled(client, site(exp=0))
            engine = TaskEngine(client)
            engine.task = task.engine_task = host = BotTask("host")
            host.tick = AsyncMock()
            client.state.phase = "connecting"
            asyncio.run(engine._step())
            self.assertIsNone(client._lock_trial_offers.task)
            client.state.phase = "playing"
            # After the login: still pulled, reset by a restart, or neither.
            self.shows(client, face)
            self.hostile(client, 9, 0, target_id=501)  # renumbered, far off
            self.put_back(client)
            self.assertEqual(client.apply.await_count, pulls, face)
            self.assertNotEqual((self.lock(client, site(exp=0)) or {}).get("state"),
                                "forbidden")
            self.assertEqual(len(self.actions(client, "lock-trial-unrestored")),
                             int(face == 77))
            self.directory = tempfile.TemporaryDirectory()
            self.addCleanup(self.directory.cleanup)

    def test_a_trial_is_no_stall_of_the_walk_it_interrupted(self):
        client = self.client([site()])
        walk = NavigateTask(client.world_graph, MAP, (9, 9))
        walk._resume_after_trial(client)
        walk._last_progress = walk._last_action = self.now
        walk._departure_attempt = ((MAP, (0, 5), (0, 5)), self.now, self.now, self.now)
        walk._issued_click = (MAP, 0, 5)
        self.now += 20
        walk._resume_after_trial(client)
        self.assertEqual(walk._last_progress, self.now - 20)  # a stall of its own
        task = self.start(client, site())
        task.status = lt.TaskStatus.RUNNING
        lt.abandon(client, "test")
        walk._resume_after_trial(client)
        self.assertEqual((walk._last_progress, walk._departure_attempt, walk._issued_click),
                         (self.now, None, None))


class LockTrialRankingTests(unittest.TestCase):
    """rank_candidates, F17's hook: facts order candidates and gate nothing."""

    def fact(self, subject, confidence, parser="key-name/1", status="candidate", value="x"):
        return {"kind": "key-name", "subject": subject, "value": value,
                "confidence": confidence, "status": status, "parser": parser}

    def test_deterministic_facts_weigh_most_and_llm_facts_only_break_ties(self):
        near, far, other = site(x=5, y=5), site(x=9, y=9), site(x=2, y=2)
        origin = (5, 5)
        self.assertEqual(lt.rank_candidates([far, near, other], [], origin=origin),
                         [near, other, far])
        llm = [self.fact(far.source_key, 0.5, "llm/qwen3:4b/1")] * 20
        self.assertEqual(lt.rank_candidates([near, far, other], llm, origin=origin)[0], far)
        # Twenty LLM facts never outweigh one deterministic fact.
        self.assertEqual(lt.site_score(far, llm)[1], lt.LLM_WEIGHT_CAP)
        weakest = [self.fact(other.source_key, 0.3)]
        self.assertEqual(lt.rank_candidates([near, far, other], llm + weakest,
                                            origin=origin)[0], other)
        # Confidence above 0.5 from an LLM is capped; refuted facts count nothing.
        self.assertEqual(lt.site_score(far, [self.fact(far.source_key, 0.9, "llm/m/1")]),
                         (0.0, 0.5 * lt.LLM_WEIGHT_SCALE))
        self.assertEqual(lt.site_score(far, [self.fact(far.source_key, 0.9,
                                                       status="refuted")]), (0.0, 0.0))

    def test_ranking_is_a_permutation_and_an_llm_fact_never_admits_a_refused_site(self):
        refused = site(x=6, y=6, exp=-1)
        allowed = site(x=7, y=7)
        llm = [self.fact(refused.source_key, 0.5, "llm/qwen3:4b/1", value="the safe lever")]
        ranked = lt.rank_candidates([allowed, refused], llm)
        self.assertEqual(sorted(ranked, key=lambda s: s.x), [refused, allowed])
        self.assertEqual(ranked[0], refused)
        self.assertFalse(lt.resolve(refused, 100).allowed)
        # Neither the resolution nor the preconditions nor the effect rule
        # take facts at all.
        self.assertFalse(lt.states_only_safe_effect([]))

    def test_an_llm_key_fact_does_not_count_as_a_clear_hint(self):
        door = lock_clarity.LockSite("/uc/side", ((3, 3),), "uc_key", key_names=("rusty key",),
                                     door_texts=("You need a special key to open this door.",))
        days = ["2026-12-01", "2026-12-02"]
        llm = {"kind": "key-name", "value": "rusty key", "parser": "llm/qwen3:4b/1"}
        self.assertTrue(lock_clarity.generic(door, days=days, rows=[], facts=[llm]))
        parsed_fact = {**llm, "parser": "key-name/1"}
        self.assertFalse(lock_clarity.generic(door, days=days, rows=[], facts=[parsed_fact]))


class LockMemoryTests(unittest.TestCase):
    def test_lock_rows_and_interactions_round_trip(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        from .memory import BotMemory
        memory = BotMemory(Path(directory.name) / "m.sqlite3", server="s", account="a")
        key = f"lever:{MAP}:5,5"
        memory.upsert_lock("Sera", {"source_key": key, "kind": "lever", "at": 10.0,
                                    "attempt": True, "refusal": True, "hint": "locked",
                                    "state": "refused"})
        memory.upsert_lock("Sera", {"source_key": key, "kind": "lever", "at": 20.0,
                                    "attempt": True, "state": None})
        row, = memory.locks("Sera", keys=[key])
        self.assertEqual((row["state"], row["attempts"], row["refusals"], row["hint"],
                          row["first_seen"], row["last_seen"], row["last_attempt"]),
                         ("refused", 2, 1, "locked", 10.0, 20.0, 20.0))
        with self.assertRaises(ValueError):
            memory.upsert_lock("Sera", {"source_key": key, "kind": "lever", "at": 1.0,
                                        "state": "bogus"})
        memory.record_interaction("Sera", {"at": 1.0, "source_key": key, "action": "apply",
                                           "outcome": "toggled",
                                           "resolved_targets_json": json.dumps([])})
        step, = memory.interactions("Sera", source_key=key)
        self.assertEqual((step["action"], step["outcome"]), ("apply", "toggled"))
        self.assertEqual(memory.locks("Other"), [])


if __name__ == "__main__":
    unittest.main()
