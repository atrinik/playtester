"""Her activity record (activity.py, docs/REVIEW.md): samples, events, stall
scenes, and that recording never touches or delays play.

test_bot imports these cases, so the parallel runner (which loads only
test_bot) runs them too. Every place and creature here is invented.
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from . import activity, agenda, memory
from .activity import ActivityRecorder, Doing, doing, fit
from .autoplay import AutoplayTask
from .cli import stop_activity
from .client import AtrinikClient, ClientConfig
from .model import MapObject, Tile
from .navigation import FarmCircuitTask, NavigateThenTask, RecoveryTask
from .tasks import BotTask, FarmTask, TaskEngine, TaskStatus

SOURCE = Path(activity.__file__).parent
FIELD, CAVE = "/valley/field", "/valley/cave"


def status(value):
    return SimpleNamespace(value=value)


def circuit(name="Old Mill", *, arrived=True, resting=False, waiting=False, **services):
    """A farm circuit in one state, without its world graph."""
    task = FarmCircuitTask.__new__(FarmCircuitTask)
    BotTask.__init__(task, "farm-circuit:mill")
    task.status = TaskStatus.RUNNING
    for attribute in (*FarmCircuitTask.SERVICE_ATTRIBUTES, "_expedition_return", "_curious"):
        setattr(task, attribute, services.get(attribute))
    farm = FarmTask.__new__(FarmTask)
    BotTask.__init__(farm, "farm:rat")
    # Only these may be asked: pull_rest_due, for one, changes her rest.
    farm.pull_rest_active = lambda: resting
    farm.training_rest_active = farm.unprepared_resting = lambda: False
    farm.pull_rest_due = mock.Mock(side_effect=AssertionError("asked"))
    farm.rest_for_departure = False
    task.child = SimpleNamespace(
        navigation=SimpleNamespace(status=status("complete" if arrived else "running")),
        task=farm)
    task.spot = {"name": name, "path": FIELD, "xp_hour": 1000}
    task.waiting_for_respawns = waiting
    return task


def autoplay(phase, child=None, outing=None):
    task = AutoplayTask.__new__(AutoplayTask)
    BotTask.__init__(task, "autoplay:level-50")
    task.status = TaskStatus.RUNNING
    task.phase, task.child, task._outing = phase, child, outing
    return task


def outing(kind=agenda.EXPLORE, label="Exploring the Valley"):
    return agenda.Choice(kind, "key", label, "why")


def service(state="running", error=""):
    return SimpleNamespace(status=status(state), error=error)


class Fixture(unittest.TestCase):
    maxDiff = 2000

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.client = AtrinikClient(ClientConfig(
            account="secretaccount", character="Tester",
            runtime_state_path=str(Path(folder.name) / "state.sqlite3")))
        state = self.client.state
        state.phase, state.player_name = "playing", "Tester"
        state.map.path, state.map.world_x, state.map.world_y = FIELD, 10, 10
        state.stats.update(exp=1000, level=5, hp=50, sp=20, maxhp=50)
        self.now, self.wall = 1000.0, 1_800_000_000.0
        self.record = ActivityRecorder(self.client, clock=lambda: self.wall,
                                       monotonic=lambda: self.now, version="v1")
        self.client.activity_record = self.record
        self.record.active, self.record.run = True, self.wall
        self.record._terms = lambda: ["secretaccount", "Mallory"]
        self.record._forget()
        self.engine = SimpleNamespace(task=None, idle_survival=None, step_error_count=0)
        # Which names are authored monsters'; a projectile's is not.
        self.client.world_graph = SimpleNamespace(
            is_monster=lambda name: name in ("ghoul", "rat", "archer"))
        self.what = Doing("farm", "Old Mill")
        self.goal = FIELD
        for name, value in (("doing", lambda *_: self.what), ("_goal", lambda _: self.goal)):
            patcher = mock.patch.object(activity, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def tick(self, seconds=0.25):
        self.now += seconds
        self.wall += seconds
        self.record.observe(self.engine)

    def play(self, seconds, step=1.0):
        for _ in range(round(seconds / step)):
            self.tick(step)

    def go(self, x, y, path=None):
        m = self.client.state.map
        m.path, m.world_x, m.world_y = path or m.path, x, y
        self.record.moved((m.path, x, y))

    def say(self, text, kind=0):
        self.client.state.add_message(kind, "", text)
        self.record.heard(self.client.state.messages[-1])

    def show(self, name, *, friend=False, x=9, y=8, color=""):
        self.client.state.map.tiles.setdefault((x, y), Tile()).objects[6] = MapObject(
            6, 1, 0, 0, name=name, target_id=77, is_friend=friend, name_color=color)

    def gain(self, amount=10):
        self.client.state.stats["exp"] += amount

    def rows(self, table="activity"):
        self.assertTrue(self.record.flush())
        self.assertEqual(self.record.failures, 0)
        return self.client._memory_store().activity_rows("Tester", table)

    def events(self, kind):
        return [row["data"] for row in self.rows("activity_events") if row["kind"] == kind]


class ActivityDoingTests(unittest.TestCase):
    """What she is doing, told from her tasks."""

    def told(self, task, **engine):
        return doing(SimpleNamespace(
            task=task, idle_survival=engine.get("idle_survival")))

    def test_every_autoplay_phase_is_known(self):
        source = (SOURCE / "autoplay.py").read_text()
        phases = set(re.findall(r'_set_child\(\s*client, "([a-z-]+)"', source))
        phases |= {"bootstrap", *AutoplayTask.OUTINGS, *AutoplayTask.PHASE_WORDS}
        self.assertIn("adaptive-farming", phases)
        self.assertGreater(len(phases), 8)
        for phase in phases - {"adaptive-farming"}:
            with self.subTest(phase):
                self.assertIn(phase, activity.PHASES)
                child = BotTask("walk")
                self.assertIn(self.told(autoplay(phase, child)).activity,
                              set(activity.ACTIVITIES) - {"other"})

    def test_a_failed_farm_waits_whatever_the_phase_says(self):
        self.assertEqual(self.told(autoplay("adaptive-farming")).activity, "waiting")

    def test_the_defence_after_an_emergency_recall_is_recovery(self):
        task = autoplay("agenda-quest")
        guard = FarmTask.__new__(FarmTask)
        task._recaller = SimpleNamespace(guard=guard)
        now = time.monotonic()
        for sent, home, expected in ((0.0, 0.0, "waiting"), (now, 0.0, "recovery"),
                                     (now, now, "waiting"), (now - 60, 0.0, "waiting")):
            guard._emergency_recall_sent_at, guard._home_recall_at = sent, home
            guard._emergency_recall_cast_at = 0.0
            self.assertEqual(self.told(task).activity, expected)

    def test_a_circuits_states(self):
        for expected, task in (
                ("farm", circuit()), ("travel", circuit(arrived=False)),
                ("rest", circuit(resting=True)), ("respawn-wait", circuit(waiting=True)),
                ("town", circuit(_selling=service())), ("town", circuit(_resupply=service())),
                ("errand", circuit(_key_hunt=service())),
                ("travel", circuit(_expedition_return=service())),
                ("farm", circuit(_capability=service()))):
            with self.subTest(expected):
                told = self.told(autoplay("adaptive-farming", task))
                self.assertEqual((told.activity, told.subject), (expected, "Old Mill"))
                self.assertEqual(told.explained, expected in ("rest", "respawn-wait"))

    def test_no_task_is_stopped_and_only_a_stop_explains_it(self):
        def told(hold):
            return doing(SimpleNamespace(task=None, idle_survival=None, owner_stop_hold=hold))
        self.assertEqual(told(True), Doing("stopped", "", True))
        # A task that failed or ended leaves her standing with no reason.
        self.assertEqual(told(False), Doing("stopped", "", False))
        fed = SimpleNamespace(child=service())
        self.assertEqual(self.told(None, idle_survival=fed).activity, "errand")

    def test_the_owners_tasks(self):
        farm = FarmTask.__new__(FarmTask)
        BotTask.__init__(farm, "farm:rat")
        walk = NavigateThenTask.__new__(NavigateThenTask)
        BotTask.__init__(walk, "navigate-then:farm:rat")
        walk.task, walk.navigation = farm, SimpleNamespace(status=status("running"))
        self.assertEqual(self.told(farm).activity, "farm")
        self.assertEqual(self.told(walk).activity, "travel")
        self.assertEqual(self.told(BotTask("go-here:/valley/inn")),
                         Doing("go-here", "/valley/inn"))
        self.assertEqual(self.told(BotTask("quest:Lost Hen")).activity, "quest")
        self.assertEqual(self.told(BotTask("bank:Teller")).activity, "other")

    def test_a_recovery(self):
        task = RecoveryTask.__new__(RecoveryTask)
        BotTask.__init__(task, "recovery")
        self.assertEqual(self.told(autoplay("recovery", task)).activity, "recovery")
        self.assertEqual(self.told(task).activity, "recovery")


class ActivitySampleTests(Fixture):
    def test_a_row_every_thirty_seconds(self):
        self.play(61)
        self.go(11, 10)
        self.record.acted("step", "")
        self.record.acted("step", "")
        self.gain(50)
        self.play(31)
        rows = self.rows()
        self.assertEqual([row["seconds"] for row in rows], [30.0] * 3)
        last = rows[-1]
        self.assertEqual((last["activity"], last["subject"], last["map"], last["exp"]),
                         ("farm", "Old Mill", FIELD, 1050))
        self.assertEqual((last["x"], last["y"]), (11, 10))
        self.assertEqual((last["moved"], last["squares"], last["actions"]),
                         (1, 1, {"step": 2}))
        self.assertEqual((last["version"], last["run"]), ("v1", self.record.run))

    def test_a_change_ends_the_row_but_flapping_writes_few(self):
        self.play(10)
        self.what = Doing("rest", "Old Mill", True)
        self.play(6)
        self.assertEqual([(row["activity"], row["seconds"]) for row in self.rows()],
                         [("farm", 10.0)])
        for index in range(60):
            self.what = Doing("farm" if index % 2 else "rest", "Old Mill")
            self.play(1)
        self.assertLessEqual(len(self.rows()), 15)

    def test_all_play_time_is_counted_once(self):
        for index in range(200):
            self.what = Doing(("farm", "town", "travel")[index % 3], "Old Mill")
            self.play(1 + index % 9)
        self.record._close("end")
        # The first look starts the count.
        self.assertAlmostEqual(sum(row["seconds"] for row in self.rows()),
                               sum(1 + index % 9 for index in range(200)) - 1, delta=0.1)

    def test_disconnected_time_has_no_rows(self):
        self.play(10)
        self.client.state.phase = "disconnected"
        self.play(600)
        self.client.state.phase = "playing"
        self.play(31)
        self.assertEqual([row["seconds"] for row in self.rows()], [9.0, 30.0])

    def test_a_gap_is_no_time_of_hers(self):
        self.play(10)
        self.tick(500)
        self.play(30)
        self.assertEqual([row["seconds"] for row in self.rows()], [9.0, 30.0])

    def test_what_happens_in_a_hold_is_not_counted(self):
        self.play(10)
        for index in range(50):
            self.go(index, 10)
            self.record.acted("step", "")
            self.say("ghoul hit you for 5 (0) weapon damage.")
        self.tick(300)
        self.play(31)
        self.assertEqual([(row["moved"], row["actions"]) for row in self.rows()],
                         [(0, {}), (0, {})])
        self.assertEqual(len(self.record._hits), 0)

    def test_the_wait_after_a_failed_step_is_her_time(self):
        self.engine.step_error_count = 3
        for _ in range(10):
            self.tick(60)
        self.assertAlmostEqual(sum(row["seconds"] for row in self.rows()), 540, delta=61)
        self.assertEqual([row["rule"] for row in self.rows("stall_scenes")], ["idle"])

    def test_a_clock_that_jumps_leaves_durations_alone(self):
        self.play(31)
        self.wall -= 7200
        self.play(30)
        self.assertEqual([row["seconds"] for row in self.rows()], [30.0, 30.0])

    def test_another_character_gets_its_own_rows(self):
        self.play(10)
        self.client.state.player_name = "Other"
        self.play(31)
        self.assertEqual([row["seconds"] for row in self.rows()], [9.0])
        self.assertEqual(len(self.client._memory_store().activity_rows("Other")), 1)

    def test_nothing_before_she_is_known(self):
        self.client.state.player_name = ""
        self.play(100)
        self.assertEqual(self.record._pending, [])


class ActivityEventTests(Fixture):
    def trip(self):
        (found,) = self.events("trip")
        return found

    def test_each_way_a_trip_ends(self):
        for record, expected in (
                (("autoplay-trip-done", "Exploring"), ("done", "Exploring")),
                (("autoplay-trip-failed", "no road"), ("failed", "no road")),
                (("autoplay-trip-danger", "a death"), ("failed", "a death")),
                (("autoplay-trip-interrupted", "food"), ("interrupted", "food")),
                (None, ("interrupted", ""))):
            with self.subTest(expected):
                child = SimpleNamespace(counts={"npcs": 2, "signs": 1, "bookcases": 0,
                                                "failed": 4})
                self.engine.task = autoplay("explore", child, outing())
                self.play(60)
                if record is not None:
                    self.record.acted(*record)
                self.engine.task = None   # a Stop, or the next phase
                self.tick()
                found = self.events("trip")[-1]
                self.assertEqual((found["result"], found["why"]), expected)
                self.assertEqual((found["kind"], found["stops"]), ("explore", 3))
                self.assertAlmostEqual(found["seconds"], 59, delta=0.1)

    def test_the_next_trip_at_once_is_another(self):
        self.engine.task = autoplay("explore", None, outing(label="One"))
        self.play(5)
        self.engine.task._outing = outing(label="Two")
        self.play(5)
        self.engine.task._outing = None
        self.tick()
        self.assertEqual([row["label"] for row in self.events("trip")], ["One", "Two"])

    def test_a_disconnect_that_drops_the_trip_ends_it(self):
        self.engine.task = autoplay("quest", None, outing(agenda.QUEST))
        self.play(5)
        self.client.state.phase = "disconnected"
        self.play(3)
        self.assertEqual(self.events("trip"), [])
        self.engine.task._outing = None
        self.play(1)
        self.assertEqual(self.trip()["result"], "interrupted")

    def test_a_trip_that_outlives_a_reconnect_is_one(self):
        self.engine.task = autoplay("quest", None, outing(agenda.QUEST))
        self.play(5)
        self.client.state.phase = "disconnected"
        self.play(20)
        self.client.state.phase = "playing"
        self.play(5)
        self.record.acted("autoplay-trip-done", "")
        self.engine.task._outing = None
        self.tick()
        self.assertEqual(self.trip()["result"], "done")

    def test_town_errands_in_one_stretch(self):
        state = self.client.state
        state.bank_balance, state.bank_balance_known = 100, True
        selling, banking = service(), service()
        task = circuit(_selling=selling)
        self.engine.task = autoplay("adaptive-farming", task)
        self.play(30)
        selling.status, state.bank_balance = status("complete"), 350
        task._selling, task._banking = None, banking
        self.play(30)
        banking.status, banking.error = status("failed"), "no road"
        task._banking = None
        self.play(32)
        found = self.trip()
        self.assertEqual((found["kind"], found["label"], found["errands"]),
                         ("town", "Old Mill", ["banking", "selling"]))
        self.assertEqual((found["result"], found["why"], found["stops"], found["money"]),
                         ("failed", "banking: no road", 1, 250))

    def test_the_next_errand_a_moment_later_is_the_same_stretch(self):
        task = circuit(_selling=service())
        self.engine.task = autoplay("adaptive-farming", task)
        self.play(30)
        task._selling.status, task._selling = status("complete"), None
        self.play(5)
        task._banking = service()
        self.play(30)
        task._banking.status, task._banking = status("complete"), None
        self.play(25)
        self.assertEqual(self.events("trip"), [])
        self.play(10)
        found = self.trip()
        self.assertEqual((found["errands"], found["stops"], found["result"]),
                         (["banking", "selling"], 2, "done"))
        self.assertAlmostEqual(found["seconds"], 64, delta=2)
        task._selling = service()
        self.play(5)
        task._selling = None
        self.play(40)
        self.assertEqual(len(self.events("trip")), 2)

    def test_a_stretch_ends_with_its_last_errand(self):
        state = self.client.state
        state.bank_balance, state.bank_balance_known = 100, True
        task = circuit(_selling=service())
        self.engine.task = autoplay("adaptive-farming", task)
        self.play(30)
        state.bank_balance = 350
        task._selling = None
        self.play(5)
        ended, state.bank_balance = self.wall - 4, 900   # coins of a kill since
        self.play(40)
        self.assertEqual(self.trip()["money"], 250)
        row = self.rows("activity_events")[-1]
        self.assertAlmostEqual(row["at"], ended, delta=1.5)

    def test_another_characters_coins_and_steps_are_not_hers(self):
        state = self.client.state
        state.bank_balance, state.bank_balance_known = 100, True
        self.engine.task = autoplay("explore", None, outing())
        self.play(10)
        state.player_name, state.bank_balance = "Other", 9999
        self.go(50, 50)
        self.tick()
        self.assertIsNone(self.trip()["money"])
        self.assertEqual(self.rows()[0]["moved"], 0)

    def test_a_quests_reward_counts_after_its_reconnect(self):
        state = self.client.state
        state.bank_balance, state.bank_balance_known = 100, True
        self.engine.task = autoplay("quest", None, outing(agenda.QUEST))
        self.play(60)
        self.record.acted("autoplay-trip-done", "")
        self.engine.task._outing = None
        state.phase = "disconnected"
        self.play(5)
        state.phase, state.inventory_replay_complete = "playing", False
        state.bank_balance = 0
        self.play(5)
        self.assertEqual(self.events("trip"), [])
        state.inventory_replay_complete, state.bank_balance = True, 5100
        self.play(2)
        found = self.trip()
        self.assertEqual((found["result"], found["money"]), ("done", 5000))
        self.assertAlmostEqual(found["seconds"], 59, delta=1)

    def test_a_trip_does_not_wait_for_her_coins_for_ever(self):
        state = self.client.state
        state.bank_balance, state.bank_balance_known = 100, True
        self.engine.task = autoplay("quest", None, outing(agenda.QUEST))
        self.play(10)
        self.engine.task._outing = None
        state.phase = "disconnected"
        self.play(130)
        self.assertIsNone(self.trip()["money"])

    def test_offline_time_is_no_trip_time(self):
        self.engine.task = autoplay("explore", None, outing())
        self.play(10)
        self.client.state.phase = "disconnected"
        self.play(3600)
        self.client.state.phase = "playing"
        self.play(10)
        self.engine.task._outing = None
        self.tick()
        self.assertAlmostEqual(self.trip()["seconds"], 19, delta=2)

    def test_a_disconnect_sends_a_death_that_waits(self):
        self.play(5)
        self.record.died({"time": self.wall, "map": CAVE, "x": 3, "y": 4, "cause": "pack"})
        self.client.state.phase = "disconnected"
        self.tick()
        self.assertIsNone(self.events("death")[0]["exp_after"])

    def test_a_death_with_its_loss(self):
        self.play(5)
        self.record.died({"time": self.wall, "map": CAVE, "x": 3, "y": 4, "cause": "pack"})
        self.tick()
        self.assertEqual(self.events("death"), [])
        self.gain(-300)
        self.tick()
        (found,) = self.events("death")
        self.assertEqual((found["cause"], found["map"], found["exp_before"],
                          found["exp_after"], found["activity"]),
                         ("pack", CAVE, 1000, 700, "farm"))

    def test_a_death_without_loss_is_kept_too(self):
        self.play(5)
        self.record.died({"time": self.wall, "map": CAVE, "x": 3, "y": 4, "cause": "pack"})
        self.play(11)
        self.assertEqual(self.events("death")[0]["exp_after"], 1000)

    def test_a_recall(self):
        self.play(1)
        self.client.record_action("emergency-recall", "via rod trigger=margin")
        self.client.record_action("emergency-recall", "via rod trigger=damage")
        self.assertEqual([(row["raised_margins"], row["map"]) for row in self.events("recall")],
                         [(True, FIELD), (False, FIELD)])

    def test_a_farm_choice_and_what_was_held_back(self):
        self.client.state.farm_zone_quarantine = {CAVE: self.wall + 600, FIELD: self.wall - 5}
        self.client.out_of_league_kinds = {"ogre": self.now + 60}
        task = circuit()
        self.engine.task = autoplay("adaptive-farming", task)
        self.play(20)
        task.spot = {"name": "New Pit", "path": CAVE}
        self.play(20)
        first, second = self.events("farm-choice")
        self.assertEqual((first["farm"], first["before"], first["xp_hour"]),
                         ("Old Mill", "", 1000))
        self.assertEqual([row[:2] for row in first["held_back"]],
                         [[CAVE, "quarantine"], ["ogre", "out of league"]])
        self.assertEqual((second["farm"], second["before"]), ("New Pit", "Old Mill"))

    def test_the_model_users_counters_in_one_row(self):
        self.play(1)
        self.client.journals = SimpleNamespace(status=lambda: {
            "active": True, "model": "m", "sent": 9, "errors": 2, "no_answer": 1,
            "last_error": "http://private.example"})
        self.client.leads = SimpleNamespace(status=lambda: {"active": False, "sent": 5})
        self.record._models()
        (found,) = self.events("models")
        self.assertEqual(found["users"]["journals"],
                         {"model": "m", "sent": 9, "errors": 2, "no_answer": 1})
        self.assertNotIn("leads", found["users"])


class ActivitySceneTests(Fixture):
    def scenes(self):
        return self.rows("stall_scenes")

    def test_farming_a_wait_and_a_rest_are_no_stall(self):
        for index in range(1200):
            self.go(10 + index % 9, 10)
            if index % 60 == 0:
                self.gain()
            self.tick(1)
        for name in ("respawn-wait", "rest", "stopped"):
            self.what = Doing(name, "Old Mill", True)
            self.play(900)
        self.assertEqual(self.scenes(), [])

    def test_idle(self):
        self.play(170)
        self.assertEqual(self.scenes(), [])
        self.play(130)
        (scene,) = self.scenes()
        self.assertEqual((scene["rule"], scene["map"], scene["x"], scene["ended"]),
                         ("idle", FIELD, 10, None))
        self.go(20, 10)
        self.play(20)
        (scene,) = self.scenes()
        self.assertEqual((scene["reason"], scene["count"]), ("moved on", 1))
        self.assertAlmostEqual(scene["seconds"], 299, delta=2)
        self.assertAlmostEqual(scene["ended"] - scene["at"], scene["seconds"], delta=2)

    def test_idle_only_counts_time_no_wait_explains(self):
        self.what = Doing("respawn-wait", "Old Mill", True)
        self.play(600)
        self.what = Doing("farm", "Old Mill")
        self.play(170)
        self.assertEqual(self.scenes(), [])
        self.play(20)
        self.assertEqual(len(self.scenes()), 1)

    def test_a_reported_blocker_at_her_savebed_is_a_wait(self):
        task = RecoveryTask.__new__(RecoveryTask)
        BotTask.__init__(task, "recovery")
        self.engine.task = task
        with mock.patch.object(RecoveryTask, "waiting", lambda *_: True), \
                mock.patch.object(RecoveryTask, "alerts", lambda *_: [{"id": "x"}]):
            self.play(900)
            self.assertEqual(self.scenes(), [])
        with mock.patch.object(RecoveryTask, "waiting", lambda *_: True), \
                mock.patch.object(RecoveryTask, "alerts", lambda *_: []):
            self.play(200)
            self.assertEqual(len(self.scenes()), 1)

    def test_held_by_something_not_in_view(self):
        self.what = Doing("respawn-wait", "Old Mill", True)   # a wait does not excuse it
        self.show("Rat")
        for index in range(130):
            if index % 30 == 5:
                self.say("ghoul hit you for 5 (0) weapon damage.")
            self.tick(1)
        (scene,) = self.scenes()
        self.assertEqual(scene["rule"], "held")
        self.assertGreaterEqual(scene["data"]["unseen_blows"], 3)
        self.assertEqual([row[0] for row in scene["data"]["creatures"]], ["Rat"])

    def test_a_long_fight_in_view_and_ailments_do_not_hold_her(self):
        self.what = Doing("rest", "Old Mill", True)
        self.show("Ghoul")
        for index in range(400):
            if index % 10 == 0:
                self.say("ghoul hit you for 5 (0) weapon damage.")
                self.say("ghoul misses you.")
                self.say("You block ghoul!")
                self.say("arrow hit you for 5 (0) pierce damage.")
                self.say("poison hit you for 3 (0) poison damage.")
                self.say("lava hit you for 3 (0) internal damage.")
                self.say("[a=#charname]Mallory[/a] says: ghoul hit you for 5", kind=3)
            self.tick(1)
        self.assertEqual(self.scenes(), [])

    def test_pacing_between_two_squares(self):
        for index in range(190):
            self.go(10 + index % 2, 10)
            self.record.acted("step", "")
            self.tick(1)
        (scene,) = self.scenes()
        self.assertEqual((scene["rule"], scene["data"]["squares"]), ("pacing", 2))
        self.assertGreaterEqual(scene["data"]["steps"], 40)
        self.assertGreaterEqual(scene["data"]["actions"]["step"], 170)

    def test_pacing_over_a_map_seam_is_one_quiet_scene(self):
        self.play(1)
        self.record._event("death", {"map": CAVE}, keep=3)
        for index in range(2400):
            self.go(0 if index % 2 else 23, 10, FIELD if index % 2 else CAVE)
            self.tick(0.5)
        self.assertEqual([entry["kind"] for entry in self.record._pending
                          if entry["keep"]], ["event", "scene"])
        (scene,) = self.scenes()
        self.assertEqual((scene["rule"], scene["count"], scene["ended"]), ("pacing", 1, None))
        self.assertEqual(len(self.events("death")), 1)
        for step in range(8):
            self.go(30 + step, 10, CAVE)
            self.tick(1)
        (scene,) = self.scenes()
        self.assertEqual(scene["reason"], "moved on")
        self.assertAlmostEqual(scene["seconds"], 1200, delta=15)

    def test_a_waiting_scene_has_one_update_queued(self):
        self.play(200)
        for index in range(20):
            self.record._update_scene(self.record._scene, None, str(index))
        self.assertEqual([entry["row"]["reason"] for entry in self.record._pending
                          if entry["kind"] == "scene-update"], ["19"])

    def test_a_fight_along_a_maps_edge_is_no_circling(self):
        for index in range(1200):
            self.go((index % 7) + (17 if index // 5 % 2 else 0), index % 5,
                    FIELD if index // 5 % 2 else CAVE)
            if index % 150 == 149:
                self.gain()
            self.tick(1)
        self.assertEqual(self.scenes(), [])

    def test_quick_crossings_before_a_long_walk_are_no_circling(self):
        self.goal = "/valley/vault"
        for index in range(8):
            self.go(index, 1, CAVE if index % 2 else FIELD)
            self.play(3)
        for step in range(400):
            self.go(1 + step % 20, 1)
            self.tick(1)
        self.assertEqual(self.scenes(), [])

    def test_slow_pacing_near_the_limit_does_not_flap(self):
        for index in range(720):
            self.go(10 + index % 2, 10)
            self.tick(3 + index // 45 % 2 * 2.5)
        paced = [row for row in self.scenes() if row["rule"] == "pacing"]
        self.assertEqual([row["count"] for row in paced], [1])

    def test_moving_a_little_round_one_spot_is_one_stall(self):
        self.play(200)
        for index in range(60):
            self.go(7 if index % 2 else 13, 10)
            self.play(10)
        (scene,) = self.scenes()
        self.assertEqual((scene["count"], scene["ended"]), (1, None))

    def test_a_step_out_of_reach_ends_it(self):
        self.play(200)
        self.go(14, 10)
        self.tick()
        self.assertEqual(self.scenes()[0]["reason"], "moved on")

    def test_a_blocker_reported_later_ends_it(self):
        self.engine.task = RecoveryTask.__new__(RecoveryTask)
        BotTask.__init__(self.engine.task, "recovery")
        found = []
        with mock.patch.object(RecoveryTask, "waiting", lambda *_: True), \
                mock.patch.object(RecoveryTask, "alerts", lambda *_: found):
            self.play(200)
            found.append({"id": "x"})
            self.play(900)
        (scene,) = self.scenes()
        self.assertEqual((scene["reason"], scene["count"]), ("waiting", 1))
        self.assertLess(scene["seconds"], 220)

    def test_an_archer_in_view_shoots_the_arrows(self):
        self.what = Doing("rest", "Old Mill", True)
        self.show("Archer")
        for index in range(130):
            if index % 20 == 0:
                self.say("arrow hit you for 5 (0) pierce damage.")
            self.tick(1)
        self.assertEqual(self.scenes(), [])
        # With nobody in view it came from someone she cannot see.
        self.client.state.map.tiles.clear()
        for index in range(130):
            if index % 20 == 0:
                self.say("arrow hit you for 5 (0) pierce damage.")
            self.tick(1)
        self.assertEqual([row["rule"] for row in self.scenes()], ["held"])

    def test_a_blocked_blow_of_one_not_in_view_counts(self):
        self.what = Doing("rest", "Old Mill", True)
        self.show("Rat")
        for index in range(130):
            if index % 30 == 5:
                self.say("You block ghoul!")
            self.tick(1)
        self.assertEqual([row["rule"] for row in self.scenes()], ["held"])

    def test_blows_long_apart_do_not_hold_her(self):
        self.what = Doing("rest", "Old Mill", True)
        for index in range(900):
            if index % 100 == 5:
                self.say("ghoul hit you for 5 (0) weapon damage.")
            self.tick(1)
        self.assertEqual(self.scenes(), [])

    def test_entries_long_apart_are_no_circling(self):
        self.goal = "/valley/vault"
        for index in range(16):
            self.go(1, 1, CAVE if index % 2 else FIELD)
            for step in range(170):
                self.go(1 + step % 20, 1)
                self.tick(1)
        self.assertEqual(self.scenes(), [])

    def test_a_scene_holds_its_own_window_only(self):
        self.client.state.add_message(0, "", "long before")
        self.client.state.messages[-1] = (self.wall - 900, *self.client.state.messages[-1][1:])
        self.go(9, 10)
        self.play(400)
        self.what = Doing("rest", "Old Mill", True)
        self.play(10)
        self.what = Doing("farm", "Old Mill")
        self.go(30, 10)
        self.play(200)
        data = self.scenes()[-1]["data"]
        self.assertEqual((data["messages"], data["steps"]), ([], 0))

    def test_circling_before_a_map(self):
        self.goal = "/valley/vault"
        for index in range(8):
            self.go(1, 1, CAVE if index % 2 else FIELD)
            for step in range(60):
                self.go(1 + step % 20, 1)
                self.tick(1)
        scene = self.scenes()[0]
        self.assertEqual((scene["rule"], scene["data"]["goal"]), ("circling", "/valley/vault"))
        self.goal = "/valley/inn"
        self.go(1, 1, "/valley/road")
        self.play(2)
        self.assertEqual(self.scenes()[0]["reason"], "other goal")

    def test_a_hunt_goes_in_and_out_on_purpose(self):
        def in_and_out():
            for index in range(20):
                self.go(1, 1, CAVE if index % 2 else FIELD)
                for step in range(24):
                    self.go(1 + step % 2, 1)
                    self.tick(1)
        self.what, self.goal = activity.Doing("hunt", "Hunting a red wyrm"), "farm:/isle"
        in_and_out()
        self.assertEqual(self.scenes(), [])
        # The walk to its door is judged as any.
        self.goal = "/valley/vault"
        in_and_out()
        self.assertTrue(self.scenes())

    def test_a_hunt_counts_no_stops(self):
        # Its tally is no exploring trip's: 0 stops would read as a trip that
        # did nothing (review._empty).
        from . import hunts
        from .test_hunts import world, wyrm
        graph = world(wyrm(12, 10))
        task = hunts.HuntTask(graph, *hunts.doors(graph))
        self.assertIsNone(getattr(task, "counts", None))

    def test_the_same_map_for_other_goals_is_no_circling(self):
        for index in range(24):
            self.goal = f"/valley/shop{index}"
            self.go(1, 1, CAVE if index % 2 else FIELD)
            for step in range(40):
                self.go(1 + step % 20, 1)
                self.tick(1)
        self.assertEqual(self.scenes(), [])

    def test_rounds_with_other_goals_or_xp_are_no_circling(self):
        for index in range(40):
            self.goal = CAVE if index % 2 else FIELD
            self.go(1, 1, self.goal)
            if index % 5 == 0:
                self.gain()
            for step in range(60):
                self.go(1 + step % 20, 1)
                self.tick(1)
        self.assertEqual(self.scenes(), [])

    def test_the_same_stall_again_counts_in_the_first_scene(self):
        for _ in range(3):
            self.play(240)
            self.go(self.client.state.map.world_x + 10, 10)
            self.gain()
            self.play(30)
        (scene,) = self.scenes()
        self.assertEqual(scene["count"], 3)
        self.assertAlmostEqual(scene["seconds"], 3 * 240, delta=60)
        self.what = Doing("rest", "", True)
        self.play(2000)
        self.what = Doing("farm", "Old Mill")
        self.play(300)
        self.assertEqual(len(self.scenes()), 2)

    def test_a_held_stall_replaces_an_idle_one(self):
        self.play(200)
        for index in range(60):
            if index % 10 == 0:
                self.say("ghoul hit you for 5 (0) weapon damage.")
            self.tick(1)
        self.assertEqual([(row["rule"], row["reason"]) for row in self.scenes()],
                         [("idle", "held"), ("held", "")])

    def test_at_most_twelve_scenes_an_hour(self):
        for index in range(18):
            self.go(1, 1, f"/valley/room{index}")
            self.play(190)
        self.assertEqual(len(self.scenes()), 12)

    def test_a_disconnect_ends_it(self):
        self.play(200)
        self.client.state.phase = "disconnected"
        self.play(50)
        (scene,) = self.scenes()
        self.assertEqual(scene["reason"], "disconnected")

    def test_what_a_scene_shows_and_hides(self):
        self.show("Mallory", x=4, y=4, color="ffffff")
        self.show("Rat", x=5, y=5)
        self.client.state.add_message(0, "", "Mallory entered the secretaccount game.")
        self.client.state.add_message(3, "", "Bob says: hello there")
        self.play(170)
        self.client.state.messages[:] = [
            (self.wall, *entry[1:]) for entry in self.client.state.messages]
        self.play(20)
        (scene,) = self.scenes()
        data = scene["data"]
        self.assertEqual((data["players_in_view"], [row[0] for row in data["creatures"]]),
                         (1, ["Rat"]))
        text = json.dumps(scene)
        self.assertNotIn("Mallory", text)
        self.assertNotIn("secretaccount", text)
        self.assertNotIn("hello there", text)
        self.assertEqual(len(data["messages"]), 1)

    def test_a_scene_fits_its_size(self):
        data = {"trail": [[1.5, "/valley/" + "x" * 300, 1, 2]] * 900,
                "messages": [[1.0, "é" * 300]] * 40, "steps": 900}
        cut = fit(data)
        self.assertLessEqual(len(json.dumps(cut, ensure_ascii=False).encode()),
                             activity.SCENE_BYTES)
        self.assertEqual((cut["steps"], cut["trimmed"]), (900, True))
        self.assertTrue(cut["trail"] and cut["messages"])
        self.assertEqual(len(data["trail"]), 900)


class ActivityWritingTests(Fixture):
    def test_a_locked_database_waits_and_loses_nothing(self):
        self.play(31)
        store = self.client._memory_store()
        with sqlite3.connect(store.path) as other, \
                mock.patch.object(activity, "WRITE_TIMEOUT", 0.01), \
                self.assertLogs(activity.log, "WARNING"):
            other.execute("BEGIN IMMEDIATE")
            self.assertFalse(self.record.flush())
            self.assertFalse(self.record.flush())
            other.rollback()
        self.assertEqual(len(self.rows()), 1)

    def test_a_long_outage_keeps_deaths_and_scenes(self):
        self.play(1)
        self.record.died({"time": self.wall, "map": CAVE, "x": 3, "y": 4, "cause": "pack"})
        self.record._send_death(None)
        self.record._event("models", {}, keep=1)
        for _ in range(500):
            self.record._put("sample", {"at": 1.0})
        with mock.patch.object(self.client, "_memory_store",
                               side_effect=sqlite3.OperationalError("disk is full")), \
                self.assertLogs(activity.log, "WARNING"):
            self.assertFalse(self.record.flush())
        kinds = [entry["row"].get("kind") for entry in self.record._pending]
        self.assertEqual((len(kinds), kinds[:2]), (activity.PENDING_LIMIT, ["death", "models"]))

    def test_nothing_is_written_while_her_private_terms_are_unknown(self):
        def refuse():
            raise TimeoutError("the loop did not answer")
        self.record._terms = refuse
        self.play(31)
        with self.assertLogs(activity.log, "WARNING"):
            self.assertFalse(self.record.flush())
        self.assertEqual(self.client._memory_store().activity_rows("Tester"), [])
        self.assertEqual(len(self.record._pending), 1)

    def test_a_row_that_can_never_be_written_goes_alone(self):
        self.play(31)
        self.record._put("event", {"at": self.wall, "kind": "models", "run": object(),
                                   "version": "v1", "data": {}})
        self.record._event("death", {"map": CAVE}, keep=3)
        with self.assertLogs(activity.log, "ERROR"):
            self.assertFalse(self.record.flush())
        self.assertEqual((self.record._pending, self.record.dropped), ([], 1))
        self.record.failures = 0
        self.assertEqual((len(self.rows()), len(self.events("death"))), (1, 1))

    def test_a_lock_while_rows_go_one_by_one_stops_there(self):
        self.play(1)
        for index in range(5):
            self.record._event("models", {"number": index})
        tries = []

        def refuse(character, *, events, **_):
            tries.append(len(events))
            if len(events) > 1:
                raise ValueError("bad row")
            raise sqlite3.OperationalError("database is locked")
        with mock.patch.object(self.client._memory_store(), "record_activity", refuse), \
                self.assertLogs(activity.log, "WARNING"):
            self.assertFalse(self.record.flush())
        self.assertEqual(tries, [5, 1])
        self.assertEqual([entry["row"]["data"]["number"] for entry in self.record._pending],
                         list(range(5)))

    def test_a_name_learned_during_a_write_is_screened(self):
        known = ["Mallory"]

        def terms():
            found = list(known)
            known.append("Trudy")
            self.record._event("models", {"who": "Trudy"})
            return found
        self.play(1)
        self.record._event("models", {"who": "Mallory"})
        self.record._terms = terms
        self.record.flush()
        self.record._terms = lambda: known
        text = json.dumps(self.events("models"))
        self.assertEqual(len(self.events("models")), 2)
        self.assertNotIn("Trudy", text)
        self.assertNotIn("Mallory", text)

    def test_every_table_is_screened(self):
        self.what = Doing("quest", "Mallory and the hen")
        self.engine.task = autoplay("explore", None, outing(label="With Mallory"))
        self.play(200)
        self.record.acted("autoplay-trip-failed", "Mallory stood there")
        self.engine.task._outing = None
        self.record.died({"time": self.wall, "map": CAVE, "x": 3, "y": 4, "cause": "Mallory"})
        self.play(15)
        for table in memory.ACTIVITY_LIMITS:
            rows = self.rows(table)
            self.assertTrue(rows, table)
            self.assertNotIn("Mallory", json.dumps(rows), table)

    def test_the_thread_writes_by_itself(self):
        self.play(31)
        self.record.active = False
        with mock.patch.object(activity, "FLUSH_SECONDS", 0.01):
            terms, self.record._thread = self.record._terms, None
            pending = list(self.record._pending)
            self.record.start(terms)
            self.record._pending = pending
            self.addCleanup(self.record._stop.set)
            for _ in range(500):
                if self.record.written:
                    break
                time.sleep(0.01)
        self.assertEqual(self.record.written, 1)

    def test_a_stop_without_her_terms_does_not_wait_for_itself(self):
        asked = mock.Mock(side_effect=TimeoutError("the loop is busy stopping"))
        self.record.start(asked)
        self.play(31)
        self.client.feedback_private_terms = mock.Mock(
            side_effect=sqlite3.OperationalError("database is locked"))
        with self.assertLogs("atrinik_bot.cli", "WARNING"):
            stop_activity(self.client)
        asked.assert_not_called()
        self.assertEqual(self.client._memory_store().activity_rows("Tester"), [])

    def test_a_stop_does_not_wait_for_a_thread_that_asks_the_loop(self):
        asked, answer = threading.Event(), threading.Event()

        def terms():
            asked.set()
            answer.wait(10)
            raise TimeoutError
        self.play(31)
        self.record._terms = terms
        thread = threading.Thread(target=self.record.flush, daemon=True)
        thread.start()
        self.assertTrue(asked.wait(5))
        self.record._thread = thread
        self.record.stop(["Tester"])
        self.assertTrue(thread.is_alive())
        self.assertEqual(len(self.client._memory_store().activity_rows("Tester")), 1)
        answer.set()
        thread.join(5)

    def test_old_and_surplus_rows_go(self):
        store = self.client._memory_store()
        row = {"kind": "models", "run": 0.0, "version": "v1", "data": {}}
        with mock.patch.dict(memory.ACTIVITY_LIMITS, {"activity_events": (1000.0, 5)}):
            store.record_activity("Tester", events=[
                {"at": float(at), **row} for at in range(0, 2000, 100)], now=2000.0)
            self.assertEqual([found["at"] for found in store.activity_rows(
                "Tester", "activity_events")], [1500.0, 1600.0, 1700.0, 1800.0, 1900.0])
        store.record_activity("Other", events=[{"at": 5000.0, **row}], now=5000.0)
        self.assertEqual(len(store.activity_rows("Tester", "activity_events")), 5)

    def test_huge_figures_are_kept_in_range(self):
        self.client.state.stats["exp"] = 2 ** 64
        self.play(31)
        self.assertEqual(self.rows()[0]["exp"], 2 ** 63 - 1)

    def test_a_clean_stop_writes_the_rest(self):
        self.record.active = False
        asked = threading.Event()

        def terms():
            asked.set()
            raise TimeoutError("the loop has ended")
        self.record.start(terms)
        self.engine.task = autoplay("explore", None, outing())
        self.play(10)
        self.client.feedback_private_terms = lambda: ["Tester"]
        stop_activity(self.client)
        self.record._thread.join(5)
        self.assertFalse(self.record._thread.is_alive())
        self.assertFalse(asked.is_set())
        self.assertEqual(len(self.client._memory_store().activity_rows("Tester")), 1)
        self.assertEqual(self.events("trip")[0]["result"], "interrupted")
        self.play(60)
        self.assertEqual(self.record._pending, [])


class ActivityPlayTests(Fixture):
    """Recording never changes or fails play."""

    def test_off_until_started(self):
        client = AtrinikClient(ClientConfig())
        client.state.phase, client.state.player_name = "playing", "Tester"
        client.state.map.path = FIELD
        client.activity_record.observe(self.engine)
        client.activity_record.acted("step", "")
        self.assertEqual((client.activity_record._pending, client.activity_record._looked),
                         ([], None))

    def test_a_broken_recorder_does_not_fail_a_step(self):
        engine = TaskEngine(self.client)
        engine.owner_stop_hold = True
        with mock.patch.object(activity, "doing", side_effect=RuntimeError("boom")), \
                self.assertLogs(activity.log, "ERROR") as logs:
            for _ in range(5):
                asyncio.run(engine._step())
        self.assertEqual((self.record.failures, len(logs.records)), (5, 1))

    def test_the_operator_hold_is_a_gap_the_record_does_not_read(self):
        engine = TaskEngine(self.client)
        engine.operator_hold = "held"
        with mock.patch.object(self.record, "observe") as observe:
            asyncio.run(engine._step())
            observe.assert_not_called()
            engine.operator_hold = ""
            asyncio.run(engine._step())
            observe.assert_called_once_with(engine)
        self.assertNotIn("operator", (SOURCE / "activity.py").read_text())

    def test_the_clients_hooks(self):
        self.play(1)
        state = self.client.state
        state.map.world_x = 30
        self.client._note_position(state.map)
        self.client._note_position(state.map)
        self.client.record_action("step", "")
        self.assertEqual([entry[1:] for entry in self.record._fresh], [
            ("moved", (FIELD, 30, state.map.world_y)), ("acted", "step")])
        with mock.patch.object(self.record, "died") as died:
            self.client._record_post_mortem()
        died.assert_called_once_with(self.client.post_mortems[-1])

    def test_nothing_that_plays_reads_the_record(self):
        allowed = {
            "client.py": 6, "tasks.py": 1, "cli.py": 3, "memory.py": None, "activity.py": None,
            # Her owner's review of it (test_review.py).
            "review.py": None}
        # Her diary (diary.py) and thoughts (thoughts.py) are for the owner
        # too: only their writers import the one, and the other is only
        # started by cli.py and read by the dashboard.
        readers = ("memory.py", "activity.py", "review.py", "diary.py", "thoughts.py")
        for path in SOURCE.glob("*.py"):
            if path.name.startswith("test_"):
                continue
            source = path.read_text()
            uses = len(re.findall(r"activity_record\b", source))
            if path.name in allowed:
                if allowed[path.name] is not None:
                    self.assertLessEqual(uses, allowed[path.name], path.name)
            else:
                self.assertEqual(uses, 0, path.name)
            if path.name not in ("journals.py", "diary.py", "pictures.py", "thoughts.py"):
                self.assertIsNone(re.search(r"import (?:.*\W)?diary\b", source), path.name)
            if path.name not in ("cli.py", "memory.py", "web_server.py"):
                self.assertIsNone(re.search(r"import (?:.*\W)?thoughts\b|\.thoughts\(", source)
                                  if path.name != "thoughts.py" else None, path.name)
            if path.name not in readers:
                for table in ("activity_rows", "activity_events", "stall_scenes"):
                    self.assertNotIn(table, source, path.name)


if __name__ == "__main__":
    unittest.main()
