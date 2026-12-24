"""Her half-day reviews (review.py, docs/REVIEW.md): the figures, the
findings, what became of the last ones, and when a report is written.

test_bot imports these cases, so the parallel runner runs them too. Every
place, farm and figure here is invented.
"""

from __future__ import annotations

import json
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from . import activity, memory, review
from .memory import BotMemory
from .review import Reviewer, build

SOURCE = Path(review.__file__).parent
HOUR = 3600.0
SINCE = 1000 * review.WINDOW_SECONDS
UNTIL = SINCE + review.WINDOW_SECONDS
MILL, PIT = "/valley/mill", "/valley/pit"


class Record:
    """Rows of an activity record, one stretch after the other."""

    def __init__(self, at=SINCE, run=1.0, version="v1", exp=1_000_000):
        self.at, self.run, self.version, self.exp = at, run, version, exp
        self.samples, self.events, self.scenes = [], [], []

    def spend(self, minutes, activity="farm", subject="Old Mill", path=MILL, xp=0):
        rows = max(1, round(minutes * 2))
        for index in range(rows):
            self.at += minutes * 60 / rows
            self.exp += xp // rows
            self.samples.append({
                "id": len(self.samples) + 1, "at": self.at, "seconds": minutes * 60 / rows,
                "run": self.run, "version": self.version, "activity": activity,
                "subject": subject, "map": path, "exp": self.exp})
        return self

    def gap(self, minutes, run=None):
        self.at += minutes * 60
        self.run = run or self.run
        return self

    def event(self, event, at=None, **data):
        self.events.append({"id": len(self.events) + 1, "at": at or self.at, "kind": event,
                            "run": self.run, "version": self.version, "data": data})
        return self

    def scene(self, rule, begun, minutes, path=MILL, count=1, ended=True, span=None, **more):
        """``begun`` minutes after the window began."""
        at = SINCE + begun * 60
        self.scenes.append({
            "id": len(self.scenes) + 1, "at": at, "rule": rule, "map": path, "x": 1, "y": 2,
            "ended": at + (span or minutes) * 60 if ended else None, "seconds": minutes * 60.0,
            "count": count, "reason": "", "activity": "farm", "subject": "Old Mill",
            "run": self.run, "version": self.version, **more})
        return self

    def build(self, previous=(), **more):
        return build(self.samples, self.events, self.scenes, SINCE, UNTIL, previous, **more)


def found(report, code):
    return [finding for finding in report["findings"] if finding["code"] == code]


def before(per_hour, findings=(), until=SINCE):
    """An earlier report, as far as a later one reads it."""
    return {"since": until - review.WINDOW_SECONDS, "until": until,
            "time": {"played_hours": 10.0, "offline_minutes": 0.0},
            "xp": {"per_hour": per_hour}, "stalls": {"minutes": 5.0}, "totals": {"deaths": 0, "recalls": 0},
            "findings": list(findings)}


class ReviewFigureTests(unittest.TestCase):
    def test_a_good_half_day_has_figures_and_no_findings(self):
        report = Record().spend(600, xp=6_000_000).spend(
            120, "town", "Old Mill", "/town/square").build()
        self.assertEqual(report["findings"], [])
        self.assertEqual(report["time"]["played_hours"], 12.0)
        self.assertEqual(report["time"]["offline_minutes"], 0.0)
        self.assertEqual([(row["activity"], row["minutes"], row["share"])
                          for row in report["time"]["activities"]],
                         [("farm", 600.0, 0.833), ("town", 120.0, 0.167)])
        (farm,) = report["farms"]
        self.assertEqual((farm["on_minutes"], farm["around_minutes"]), (600.0, 120.0))
        # What it is worth counts the errands around it.
        self.assertAlmostEqual(farm["xp_hour"], 600_000, delta=1000)
        self.assertAlmostEqual(farm["worth"], 500_000, delta=1000)
        self.assertEqual(report["xp"]["per_hour"], farm["worth"])

    def test_xp_is_the_gains_within_a_run_and_a_loss_is_told_apart(self):
        record = Record(at=SINCE - 60).spend(1, xp=500)
        record.spend(180, xp=360_000)
        lost, record.exp = record.exp, record.exp - 50_000
        record.event("death", map=PIT, cause="pack", exp_before=lost, exp_after=record.exp)
        record.spend(180, xp=360_000)
        record.exp += 9_999_999   # another run: nobody saw where this came from
        record.gap(1, run=2.0).spend(180, xp=360_000)
        report = record.build()
        # Each run's first sample only says where her XP stood.
        self.assertAlmostEqual(report["xp"]["gained"], 1_080_000, delta=3000)
        self.assertEqual(report["xp"]["lost"], 50_000)
        (death,) = report["deaths"]
        self.assertEqual((death["map"], death["cause"], death["xp_lost"]), (PIT, "pack", 50_000))
        self.assertAlmostEqual(death["minutes"], 25, delta=1)

    def test_the_sample_before_the_window_says_where_her_xp_stood(self):
        record = Record(at=SINCE - 30).spend(0.5)
        record.spend(150, xp=300_000)
        self.assertEqual(record.build()["xp"]["gained"], 300_000)

    def test_stopped_and_offline_time_are_no_play(self):
        report = Record().spend(180, xp=1800).spend(60, "stopped", "").gap(480).build()
        self.assertEqual(report["time"]["played_hours"], 3.0)
        self.assertEqual(report["time"]["stopped_minutes"], 60.0)
        self.assertEqual(report["time"]["offline_minutes"], 480.0)
        self.assertNotIn("stopped", [row["activity"] for row in report["time"]["activities"]])

    def test_little_play_has_no_rates_but_tells_the_rest(self):
        record = Record().spend(30, xp=100).event(
            "death", map=PIT, cause="pack", exp_before=100, exp_after=50)
        record.event("death", map=PIT, cause="pit", exp_before=50, exp_after=20)
        record.scene("held", 5, 10).spend(60, "town").gap(630)
        report = record.build([before(5000), before(5000)])
        self.assertFalse(report["rates"])
        self.assertIsNone(report["xp"]["per_hour"])
        self.assertIsNone(report["farms"][0]["worth"])
        self.assertEqual({finding["code"] for finding in report["findings"]},
                         {"offline", "stall", "repeat-death"})

    def test_a_record_that_began_in_the_window_is_not_offline_before(self):
        report = Record(at=SINCE + 6 * HOUR).spend(360).build(begun=SINCE + 6 * HOUR)
        self.assertEqual((report["time"]["offline_minutes"], report["from"]),
                         (0.0, SINCE + 6 * HOUR))

    def test_trips_and_which_did_nothing(self):
        record = Record().spend(720)
        for data, empty in (
                ({"kind": "quest", "result": "done", "stops": None, "money": 0}, False),
                ({"kind": "quest", "result": "failed", "stops": None, "money": 90}, True),
                ({"kind": "quest", "result": "interrupted", "stops": None, "money": 0}, True),
                ({"kind": "explore", "result": "done", "stops": 0, "money": 0}, True),
                ({"kind": "explore", "result": "done", "stops": 2, "money": 0}, False),
                # Not known is not nothing.
                ({"kind": "explore", "result": "done", "stops": 0, "money": None}, False),
                ({"kind": "town", "result": "done", "stops": 1, "money": -40}, False)):
            with self.subTest(data):
                self.assertEqual(review._empty(data), empty)
            record.event("trip", at=SINCE + HOUR, label="L", seconds=600, why="", **data)
        rows = {row["kind"]: row for row in record.build()["trips"]}
        self.assertEqual([(kind, rows[kind]["count"], rows[kind]["empty"], rows[kind]["minutes"])
                          for kind in ("quest", "explore", "town")],
                         [("quest", 3, 2, 30.0), ("explore", 3, 1, 30.0), ("town", 1, 0, 10.0)])

    def test_a_trip_over_the_edge_counts_its_part(self):
        record = Record().spend(720)
        record.event("trip", at=SINCE + 600, kind="quest", label="Hen", result="failed",
                     why="", stops=None, money=0, seconds=6000, started=SINCE - 5400)
        (row,) = record.build()["trips"]
        self.assertEqual((row["count"], row["minutes"], row["empty_minutes"]), (1, 10.0, 10.0))

    def test_every_death_and_recall_counts(self):
        record = Record().spend(720)
        for _ in range(35):
            record.event("death", at=SINCE + HOUR, map=PIT, cause="pack",
                         exp_before=2, exp_after=1)
            record.event("recall", at=SINCE + HOUR, map=PIT)
        report = record.build()
        self.assertEqual(report["totals"], {"deaths": 35, "recalls": 35})
        self.assertEqual((len(report["deaths"]), len(report["recalls"])), (20, 20))
        self.assertEqual(found(report, "repeat-death")[0]["figures"],
                         {"map": PIT, "deaths": 35, "xp_lost": 35})

    def test_errands_for_a_farm_never_reached(self):
        record = Record().event("farm-choice", at=SINCE + 1, farm="Pit", path=PIT)
        report = record.spend(300).spend(300, "travel", "Pit", "/road").build()
        self.assertEqual([(farm["farm"], farm["around_minutes"]) for farm in report["farms"]],
                         [("Old Mill", 0.0), ("Pit", 300.0)])
        self.assertEqual(len(found(report, "errand-share")), 1)

    def test_an_xp_not_known_yet_is_no_gain_after_it(self):
        record = Record(exp=0).spend(1)
        record.exp = 5_000_000
        self.assertEqual(record.spend(180, xp=3600).build()["xp"]["gained"], 3590)

    def test_model_counters_start_anew_with_each_run(self):
        record = Record(at=SINCE - 600)

        def count(sent, errors, **more):
            record.event("models", users={"journals": {
                "model": "m", "sent": sent, "errors": errors, "no_answer": 0, **more}})
        count(100, 50)
        record.at = SINCE + 600
        count(110, 51)
        record.at += 600
        count(130, 52)
        record.run = SINCE + 1300
        record.at += 600
        count(7, 1)
        (row,) = record.build()["models"]
        self.assertEqual((row["sent"], row["errors"]), (37, 3))

    def test_an_old_run_with_no_earlier_counters_starts_at_its_first(self):
        record = Record(at=SINCE + 600)
        for sent in (5000, 5020):
            record.event("models", users={"journals": {"sent": sent, "errors": 0}})
        self.assertEqual(record.build()["models"][0]["sent"], 20)

    def test_versions_are_compared_with_enough_play_on_both_sides(self):
        record = Record(version="v1").spend(240, xp=2_400_000)
        record.version = "v2"
        record.gap(0, run=2.0).spend(240, xp=4_800_000)
        record.version = "v3"
        record.gap(0, run=3.0).spend(60, xp=1)
        rows = record.build()["versions"]
        self.assertEqual([(row["version"], row["hours"]) for row in rows],
                         [("v1", 4.0), ("v2", 4.0), ("v3", 1.0)])
        self.assertAlmostEqual(rows[1]["change"], 1.0, delta=0.05)
        self.assertEqual((rows[2]["xp_hour"], rows[2]["change"]), (None, None))
        self.assertEqual(Record().spend(600).build()["versions"], [])

    def test_the_two_reports_before_are_beside_it(self):
        report = Record().spend(600, xp=600_000).build(
            [before(50_000), before(40_000), before(30_000)])
        self.assertEqual([row["per_hour"] for row in report["previous"]], [50_000, 40_000])


class ReviewFindingTests(unittest.TestCase):
    def test_stalls_by_rule_and_map(self):
        record = Record().spend(720)
        record.scene("idle", 10, 4).scene("idle", 100, 9).scene("held", 200, 1.5)
        rows = found(record.build(), "stall")
        self.assertEqual([(row["subject"], row["minutes"], row["scenes"], row["severity"])
                          for row in rows], [(f"idle {MILL}", 13.0, [2, 1], "medium")])
        # Many short ones on one map count together.
        record = Record().spend(720)
        for begun in range(0, 70, 10):
            record.scene("pacing", begun, 1.5)
        self.assertEqual(found(record.build(), "stall")[0]["minutes"], 10.5)

    def test_overlapping_stalls_are_not_added(self):
        record = Record().spend(720).scene("circling", 60, 22).scene("idle", 61, 6)
        report = record.build()
        self.assertEqual(report["stalls"]["minutes"], 22.0)
        self.assertEqual([(row["rule"], row["minutes"]) for row in report["stalls"]["rules"]],
                         [("circling", 22.0), ("idle", 6.0)])

    def test_a_repeated_stall_does_not_count_its_pauses(self):
        report = Record().spend(720).scene("idle", 60, 12, count=3, span=80).build()
        self.assertEqual(report["stalls"]["minutes"], 12.0)

    def test_overlaps_are_joined_beside_a_stall_with_pauses(self):
        report = Record().spend(720).scene("circling", 60, 22).scene("idle", 61, 6).scene(
            "idle", 200, 12, PIT, count=3, span=80).build()
        self.assertEqual(report["stalls"]["minutes"], 34.0)
        # Also where the pauses reach over the others.
        report = Record().spend(720).scene("circling", 60, 22).scene("idle", 61, 6).scene(
            "pacing", 10, 12, count=3, span=200).build()
        self.assertEqual(report["stalls"]["minutes"], 34.0)
        # One inside another adds nothing, whatever stands apart.
        report = Record().spend(720).scene("circling", 60, 60).scene(
            "idle", 65, 40, count=2, span=50).scene(
                "idle", 200, 12, PIT, count=3, span=200).build()
        self.assertEqual(report["stalls"]["minutes"], 72.0)
        # Two repeated ones over each other, and a third that stands apart.
        report = Record().spend(720).scene("circling", 60, 40, count=2, span=50).scene(
            "idle", 60, 40, count=2, span=50).scene(
                "idle", 200, 12, PIT, count=3, span=200).build()
        self.assertEqual(report["stalls"]["minutes"], 62.0)

    def test_a_version_does_not_count_a_stalls_pauses(self):
        record = Record(version="v1").spend(300)
        record.scene("idle", 10, 12, count=3, span=200)
        record.version = "v2"
        rows = record.gap(0, run=2.0).spend(300).build()["versions"]
        self.assertEqual([row["stall_minutes"] for row in rows], [12.0, 0.0])

    def test_a_repeated_stall_that_still_runs_is_a_minimum(self):
        record = Record().spend(720).scene("idle", 60, 12, count=2, ended=False)
        self.assertTrue(found(record.build(), "stall")[0]["figures"]["at_least"])
        record = Record().spend(720).scene("idle", 60, 12, count=2)
        self.assertFalse(found(record.build(), "stall")[0]["figures"]["at_least"])

    def test_a_stall_over_the_edge_counts_its_part(self):
        record = Record(at=SINCE - 600).spend(730)
        record.scene("idle", -5, 15).scene("idle", 700, 40, PIT)
        report = record.build()
        self.assertEqual({row["subject"]: row["minutes"] for row in found(report, "stall")},
                         {f"idle {MILL}": 10.0, f"idle {PIT}": 20.0})

    def test_a_stall_that_still_runs_lasts_until_she_was_last_seen(self):
        record = Record().spend(300).scene("idle", 240, 3, ended=False)
        self.assertEqual(found(record.build(), "stall")[0]["minutes"], 60.0)
        # Another run since: that one crashed with it.
        record.gap(5, run=2.0).spend(300)
        self.assertEqual(found(record.build(), "stall")[0]["minutes"], 60.0)

    def test_errands(self):
        report = Record().spend(300).spend(150, "town").spend(150, "travel").build()
        (row,) = found(report, "errand-share")
        self.assertEqual((row["minutes"], row["figures"]["share"], row["severity"]),
                         (300.0, 0.5, "high"))
        self.assertEqual(found(Record().spend(480).spend(150, "town").build(), "errand-share"), [])
        # Quests are no errands of a farm.
        self.assertEqual(found(Record().spend(300).spend(300, "quest", "Hen").build(),
                               "errand-share"), [])

    def test_empty_trips(self):
        record = Record().spend(720)
        for result in ("failed", "failed", "done"):
            record.event("trip", at=SINCE + HOUR, kind="quest", label="Hen", seconds=900,
                         result=result, why="no road", stops=None, money=0)
        (row,) = found(record.build(), "empty-trips")
        self.assertEqual((row["minutes"], row["events"], row["figures"]["examples"]),
                         (30.0, [1, 2], ["Hen · no road"]))
        record.events.pop()
        self.assertEqual(found(record.build(), "empty-trips"), [])

    def farms(self, **choice):
        record = Record().event("farm-choice", at=SINCE - HOUR, farm="Pit", path=PIT)
        record.event("farm-choice", farm="Old Mill", path=MILL, **choice)
        return record.spend(120, xp=100_000).spend(120, subject="Pit", path=PIT, xp=900_000)

    def test_a_poor_farm(self):
        (row,) = found(self.farms(held_back=[]).build(), "poor-farm")
        self.assertEqual((row["subject"], row["figures"]["better"]), ("Old Mill", "Pit"))
        self.assertAlmostEqual(row["minutes"], 106, delta=2)

    def test_a_farm_hardly_visited_has_no_rate(self):
        record = Record().spend(300, xp=300_000).spend(5, subject="Pit", path=PIT, xp=900_000)
        record.spend(40, "town", "Pit")
        report = record.build()
        self.assertEqual([(farm["farm"], farm["worth"] is None) for farm in report["farms"]],
                         [("Old Mill", False), ("Pit", True)])
        self.assertEqual(found(report, "poor-farm"), [])

    def test_a_farm_taken_while_the_better_one_was_held_back_is_fine(self):
        self.assertEqual(found(self.farms(held_back=[[PIT, "quarantine", 60]]).build(),
                               "poor-farm"), [])

    def test_deaths_on_one_map_or_from_one_cause(self):
        record = Record().spend(720, xp=720_000)
        for path, cause in ((PIT, "pack"), (PIT, "pack"), (MILL, "pack")):
            record.event("death", at=SINCE + HOUR, map=path, cause=cause,
                         exp_before=20_000, exp_after=10_000)
        rows = found(record.build(), "repeat-death")
        self.assertEqual([(row["subject"], row["figures"]["deaths"]) for row in rows],
                         [("cause pack", 3), (f"map {PIT}", 2)])
        record.events.pop()
        # The same two deaths are told once.
        self.assertEqual([row["subject"] for row in found(record.build(), "repeat-death")],
                         [f"map {PIT}"])

    def test_an_xp_drop_is_against_both_reports(self):
        record = Record().spend(600, xp=600_000)
        self.assertEqual(len(found(record.build([before(110_000), before(120_000)]),
                                   "xp-drop")), 1)
        self.assertEqual(found(record.build([before(110_000), before(70_000)]), "xp-drop"), [])
        self.assertEqual(found(record.build([before(110_000)]), "xp-drop"), [])
        self.assertEqual(found(record.build([before(110_000), before(None)]), "xp-drop"), [])

    def test_offline_and_model_errors(self):
        self.assertEqual(found(Record().spend(706).build(), "offline"), [])
        self.assertEqual(found(Record().spend(700).build(), "offline")[0]["minutes"], 20.0)
        record = Record(run=SINCE).spend(720)
        record.event("models", at=SINCE + 60, users={
            "leads": {"sent": 10, "errors": 1, "no_answer": 2}, "journals": {
                "sent": 10, "errors": 2, "no_answer": 0}, "choices": {"sent": 9, "errors": 9}})
        self.assertEqual([row["subject"] for row in found(record.build(), "model-errors")],
                         ["leads"])

    def test_the_ten_that_cost_the_most(self):
        record = Record().spend(720)
        for index in range(13):
            record.scene("idle", index * 40, 3 + index, f"/valley/room{index}")
        report = record.build()
        self.assertEqual([row["minutes"] for row in report["findings"]],
                         [float(15 - index) for index in range(10)])
        self.assertEqual([row["id"] for row in report["findings"]][:2], ["f1", "f2"])
        self.assertEqual(report["more_findings"], 3)

    def test_what_became_of_the_last_findings(self):
        def last(code, subject, **figures):
            return {"code": code, "subject": subject, "minutes": 9.0, "figures": figures}
        findings = [
            last("stall", f"idle {MILL}", rule="idle", map=MILL),
            last("stall", f"held {MILL}", rule="held", map=MILL),
            last("stall", f"held {PIT}", rule="held", map=PIT),
            last("offline", ""), last("errand-share", ""),
            last("empty-trips", "quest", kind="quest"),
            last("poor-farm", "Pit", farm="Pit", better="Old Mill"),
            last("model-errors", "leads", user="leads"),
            last("repeat-death", f"map {MILL}", map=MILL),
            last("xp-drop", "", before=50_000)]
        report = Record().spend(720, xp=720_000).scene("idle", 5, 5).build(
            [before(20_000, findings)])
        self.assertEqual([row["now"] for row in report["better"]], [
            "still there", "gone", "can't tell", "gone", "gone", "can't tell", "can't tell",
            "can't tell", "gone", "gone"])
        # Still low against what she made before it dropped.
        low = Record().spend(720, xp=240_000).build([before(20_000, findings[-1:])])
        self.assertEqual(low["better"][0]["now"], "still there")
        # Too little play says nothing about a rate.
        short = Record().spend(60).build([before(20_000, findings[-1:])])
        self.assertEqual(short["better"][0]["now"], "can't tell")

    def test_a_finding_beyond_the_ten_is_still_there(self):
        record = Record().spend(720)
        for index in range(13):
            record.scene("idle", index * 40, 3 + index, f"/valley/room{index}")
        last = {"code": "stall", "subject": "idle /valley/room0", "minutes": 3.0,
                "figures": {"rule": "idle", "map": "/valley/room0"}}
        self.assertEqual(record.build([before(1, [last])])["better"][0]["now"], "still there")

    def last(self, code, subject, **figures):
        return [before(20_000, [{"code": code, "subject": subject, "minutes": 9.0,
                                 "figures": figures}])]

    def test_a_cause_told_by_its_map_is_still_there(self):
        record = Record().spend(720, xp=720_000)
        for _ in range(2):
            record.event("death", at=SINCE + HOUR, map=PIT, cause="pack")
        report = record.build(self.last("repeat-death", "cause pack", cause="pack"))
        self.assertEqual([row["subject"] for row in found(report, "repeat-death")],
                         [f"map {PIT}"])
        self.assertEqual(report["better"][0]["now"], "still there")

    def test_an_unknown_cause_is_no_shared_one(self):
        record = Record().spend(720)
        for path in (PIT, MILL):
            record.event("death", at=SINCE + HOUR, map=path, cause="unclassified")
        self.assertEqual(found(record.build(), "repeat-death"), [])

    def test_a_poor_farm_without_a_rate_cannot_be_told(self):
        record = Record().spend(300, xp=300_000).spend(5, subject="Pit", path=PIT)
        report = record.spend(60, "town", "Pit").build(
            self.last("poor-farm", "Pit", farm="Pit", better="Old Mill"))
        self.assertEqual(report["better"][0]["now"], "can't tell")

    def test_only_stopped_on_the_map_cannot_be_told(self):
        report = Record().spend(300, subject="Pit", path=PIT).spend(60, "stopped", "").build(
            self.last("stall", f"idle {MILL}", rule="idle", map=MILL))
        self.assertEqual(report["better"][0]["now"], "can't tell")

    def test_an_empty_window(self):
        report = build([], [], [], SINCE, UNTIL)
        self.assertEqual([row["code"] for row in report["findings"]], ["offline"])
        json.dumps(report)


class ReviewerTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.memory = BotMemory(Path(folder.name) / "m.sqlite3", server="s", account="a")
        self.now = UNTIL + review.SETTLE_SECONDS + 1
        self.character = "Tester"
        self.reviewer = Reviewer(lambda: self.memory, lambda: self.character,
                                 clock=lambda: self.now)

    def record(self, record):
        self.memory.record_activity("Tester", samples=[
            {**{key: value for key, value in row.items() if key != "id"}, "x": 1, "y": 1,
             "level": 5, "hp": 1, "sp": 1, "moved": 0, "squares": 0, "actions": {}}
            for row in record.samples], events=[
                {key: value for key, value in row.items() if key != "id"}
                for row in record.events], scenes=[
                    {**{key: value for key, value in row.items() if key != "id"},
                     "key": str(row["id"]), "data": {"steps": 3}} for row in record.scenes],
            now=self.now)

    def test_it_writes_each_report_once_when_it_is_due(self):
        self.record(Record().spend(720, xp=720_000).scene("idle", 5, 5))
        self.now = UNTIL + 60
        self.assertFalse(self.reviewer.step())   # the record may still be writing
        self.now = UNTIL + review.SETTLE_SECONDS + 1
        self.assertTrue(self.reviewer.step())
        self.assertFalse(self.reviewer.step())
        # A restart does not write it again.
        self.assertFalse(Reviewer(lambda: self.memory, lambda: "Tester",
                                  clock=lambda: self.now).step())
        (row,) = self.memory.reviews("Tester")
        self.assertEqual((row["since"], row["until"], len(row["findings"])), (SINCE, UNTIL, 1))
        scene = self.memory.stall_scene("Tester", row["findings"][0]["scenes"][0])
        self.assertEqual((scene["rule"], scene["data"]), ("idle", {"steps": 3}))
        self.assertIsNone(self.memory.stall_scene("Other", scene["id"]))

    def test_after_a_time_off_only_the_latest(self):
        self.record(Record().spend(720))
        self.now = UNTIL + 5 * review.WINDOW_SECONDS + HOUR
        self.assertTrue(self.reviewer.step())
        (row,) = self.memory.reviews("Tester", limit=9)
        self.assertEqual(row["until"], UNTIL + 5 * review.WINDOW_SECONDS)
        self.assertEqual(row["time"]["offline_minutes"], 720.0)

    def test_a_stall_older_than_a_day_is_still_told(self):
        record = Record(at=SINCE - 48 * HOUR).spend(60 * 60)
        self.record(record.scene("idle", -47 * 60, 3, ended=False))
        self.assertTrue(self.reviewer.step())
        (row,) = self.memory.reviews("Tester")
        self.assertEqual(row["stalls"]["minutes"], 720.0)

    def test_a_long_time_off_is_no_new_record(self):
        self.memory.save_review("Tester", 0, SINCE - 9 * 24 * HOUR, 0.0, before(1))
        self.record(Record(at=SINCE + 6 * HOUR).spend(360))
        self.assertTrue(self.reviewer.step())
        self.assertEqual(self.memory.reviews("Tester")[0]["time"]["offline_minutes"], 360.0)

    def test_nothing_without_a_record_or_a_character(self):
        self.assertFalse(self.reviewer.step())
        self.record(Record(at=UNTIL + 10).spend(1))
        self.reviewer._done = None
        self.assertFalse(self.reviewer.step())
        self.character = ""
        self.assertFalse(self.reviewer.step())
        self.assertEqual(self.memory.reviews("Tester"), [])

    def test_a_locked_database_is_tried_again(self):
        self.record(Record().spend(720))
        with mock.patch.object(self.memory, "save_review",
                               side_effect=sqlite3.OperationalError("locked")):
            with self.assertRaises(sqlite3.OperationalError):
                self.reviewer.step()
        self.assertTrue(self.reviewer.step())

    def test_the_thread_outlives_a_failure_and_stops(self):
        self.record(Record().spend(720))
        store, calls = self.memory, []

        def flaky():
            calls.append(1)
            if len(calls) == 1:
                raise sqlite3.OperationalError("locked")
            return store
        self.reviewer.store = flaky
        with mock.patch.object(review, "CHECK_SECONDS", 0.01), \
                self.assertLogs(review.log, "WARNING"):
            self.reviewer.start()
            thread = self.reviewer._thread
            for _ in range(500):
                if self.reviewer.written:
                    break
                thread.join(0.01)
            self.reviewer.stop()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual((self.reviewer.written, self.reviewer.failures), (1, 1))

    def test_the_newest_are_kept_and_paged(self):
        with mock.patch.object(memory, "REVIEW_ROWS", 3):
            for index in range(5):
                self.memory.save_review("Tester", index, index + 1.0, 0.0, {"until": index + 1.0})
            self.memory.save_review("Other", 0, 1.0, 0.0, {})
            rows = self.memory.reviews("Tester", limit=9)
            self.assertEqual([row["until"] for row in rows], [5.0, 4.0, 3.0])
            self.assertEqual([row["until"] for row in self.memory.reviews(
                "Tester", before=rows[0]["id"])], [4.0])

    def test_only_the_owner_reads_a_review(self):
        for path in SOURCE.glob("*.py"):
            if path.name.startswith("test_") or path.name in (
                    "memory.py", "review.py", "review_text.py", "web_server.py", "controls.py", "sera_chat.py"):
                continue
            source = path.read_text()
            for name in (".reviews(", "stall_scene(", "activity_begun", "save_review"):
                self.assertNotIn(name, source, path.name)
            # activity.py keeps the counters of its model, as of every other.
            if path.name not in ("cli.py", "activity.py"):
                self.assertIsNone(re.search(r"\breviewer\b|import review\b", source), path.name)
        # The report knows every activity the record can name.
        self.assertLessEqual(review.ON_FARM | review.AROUND_FARM, set(activity.ACTIVITIES))


if __name__ == "__main__":
    unittest.main()
