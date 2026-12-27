"""What her reports used to miss (2026-12-27): cones settled late, the live
server's version, places she keeps failing to reach and long stalls; and the
wait on a way that stays shut. Every place and creature here is invented."""

from __future__ import annotations

import time
import unittest
from collections import deque
from types import SimpleNamespace
from unittest import mock

from . import agenda, feedback, feedback_producers as fp, test_agenda
from .activity import LONG_STALL_MINUTES, Doing
from .navigation import FRIEND_CLOSED, NamedSpawn, closing_friend
from .tasks import (ACTION_TIMER_LOG_SIZE, CONE_TIMER_TICKS, SERVER_TICK_SECONDS, FarmTask)
from .test_activity import Fixture as ActivityFixture

# Its module deletes the name, so that it is not collected on its own.
AgendaFixture = test_agenda.TriesTests.__base__
SHUT = (f"reached none of its maps: could not reach /valley/hall: no step towards "
        f"/valley/hall for 90s at /valley/gate 22,23: {FRIEND_CLOSED}, at 23,23")
SOMEONE = SHUT.removesuffix(", at 23,23")
NO_ROUTE = "could not reach /valley/hall: no component route from /valley/gate (1, 2) to /valley/hall []"
AT = 1_798_390_000.0


def day(back: int) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(AT - back * 86400))


class LateConeTests(unittest.TestCase):
    """A cone is settled by its own answer, however late it is asked."""

    CONE, SWING = CONE_TIMER_TICKS * SERVER_TICK_SECONDS, 3.0

    def settle(self, updates, *, sent_ago=10.0):
        now = time.monotonic()
        sent = now - sent_ago
        log = deque(((sent + after, timer) for after, timer in updates),
                    maxlen=ACTION_TIMER_LOG_SIZE)
        client = SimpleNamespace(
            _action_timer_log=log, record_action=mock.Mock(),
            note_silent_refusal=mock.Mock(), fire_told=None,
            state=SimpleNamespace(stats={"weapon_speed": self.SWING,
                                         "action_time": log[-1][1] if log else 0},
                                  stat_observed_at={"action_time": log[-1][0] if log else 0}))
        task = FarmTask()
        task._cone_cast_sent = (sent, 13, 7)
        task.cast_timer_ready(client, now)
        self.assertIsNone(task._cone_cast_sent)
        return ([call.args[0] for call in client.record_action.call_args_list],
                [call.args[0] for call in client.note_silent_refusal.call_args_list])

    def test_a_swing_after_the_answer_is_no_drop(self):
        self.assertEqual(self.settle([(0.1, self.CONE), (3.0, self.SWING)]), ([], []))

    def test_its_own_timer_held_up_by_a_stall_is_its_answer(self):
        self.assertEqual(self.settle([(0.8, self.CONE)]), ([], []))
        self.assertEqual(self.settle([(0.8, self.SWING)]), (["cast-dropped"], ["unanswered"]))

    def test_a_true_drop_still_counts(self):
        self.assertEqual(self.settle([(0.1, self.SWING)]), (["cast-dropped"], ["timer"]))
        # The swing seconds later is no answer: nothing answered.
        self.assertEqual(self.settle([(3.0, self.SWING)]), (["cast-dropped"], ["unanswered"]))

    def test_an_answer_no_longer_kept_is_no_verdict(self):
        later = [(3.0 + n * 0.1, self.SWING) for n in range(ACTION_TIMER_LOG_SIZE)]
        self.assertEqual(self.settle(later), ([], []))


class ReportTests(AgendaFixture):
    def test_the_servers_word_a_moment_later_ends_the_silence(self):
        client = self.client
        client.note_silent_refusal("timer", "a cone spell")
        client._refusal_was_told()
        client._count_silent_refusals(force=True)
        self.assertEqual(client._feedback_patterns, {})
        client.note_silent_refusal("timer", "a cone spell")
        client._silent_refusals[0] = (time.monotonic() - 5, *client._silent_refusals[0][1:])
        client._refusal_was_told()
        self.assertIn(fp.refusal_key("timer"), client._feedback_patterns)

    def test_an_issue_fixed_in_the_locked_release_can_come_back(self):
        client, locked = self.client, fp.versions()["server"]
        self.assertEqual(client._pattern_version("refusal"), locked)
        client.state.server_release = (99, 1, 2)
        self.assertEqual(client._pattern_version("refusal"), "v99.1.2")
        self.assertTrue(feedback.newer(client._pattern_version("refusal"), locked))
        self.assertEqual(fp.versions()["server"], locked)
        found = fp.typo({"source_kind": "sign", "authored": True, "at": AT,
                         "source_key": "sign:/valley/gate:1,2", "text": "Teh gate"}, stats={})
        with mock.patch.object(feedback, "note", return_value=(1, True)) as note:
            client._note_feedback([found])
        self.assertEqual(note.call_args.args[2].evidence["versions"]["server"], "v99.1.2")

    def spawn(self, **changes):
        return NamedSpawn(**{"map_path": "/valley/gate", "x": 23, "y": 23,
                             "named": "Old Tom", "candidates": (), "peaceful": True, **changes})

    def test_only_the_authored_friend_at_the_square_is_named(self):
        def found(*spawns, why=SHUT):
            return closing_friend(SimpleNamespace(named_spawns={"/valley/gate": spawns}), why)

        tom = self.spawn()
        self.assertIs(found(self.spawn(x=22, named="Ann"), tom), tom)
        self.assertIsNone(found(self.spawn(peaceful=False)))
        self.assertIsNone(found(self.spawn(x=22)))
        self.assertIsNone(found(tom, why=SOMEONE))
        self.assertIsNone(found(tom, why=NO_ROUTE))

    def tally(self, why, days, blocker=None):
        patterns = {}
        for back in days:
            key, pattern, info = fp.trip_pattern(why, blocker)
            fp.tally(patterns, key, pattern, day(back), version="v1.2.3", info=info)
        return patterns

    def test_a_friend_in_the_only_way_is_the_contents_report(self):
        self.assertIsNone(fp.blocked_ways(self.tally(SHUT, (0, 0, 0), self.spawn()),
                                          stats={}, at=AT))
        patterns = self.tally(SHUT, (0, 1, 1), self.spawn())
        found = fp.blocked_ways(patterns, stats={}, at=AT)
        self.assertEqual((found.repo, found.kind), ("atrinik/content", "clarity"))
        text = str(found.evidence["items"])
        for part in ("Old Tom", "/valley/gate", "(23,23)", "/valley/hall", "3 trips"):
            self.assertIn(part, text)
        self.assertEqual(fp.self_bugs(patterns, stats={}, at=AT), [])
        self.assertIsNone(fp.blocked_ways(patterns, stats={}, at=AT, since="v1.2.3"))

    def test_a_place_never_reached_is_her_own_report(self):
        found, = fp.self_bugs(self.tally(NO_ROUTE, (0, 1, 2)), stats={}, at=AT)
        self.assertEqual((found.repo, found.subject), ("atrinik/playtester", "self:trip-failed"))
        self.assertIn("/valley/hall", str(found.evidence["items"]))
        # An unknown friend (perhaps a player) is nobody's name.
        found, = fp.self_bugs(self.tally(SOMEONE, (0, 1, 2)), stats={}, at=AT)
        self.assertNotIn("Tom", str(found.evidence))

    def test_long_map_names_do_not_cut_the_blocker_off(self):
        from . import agenda
        from .reading import ExploreTask
        goal, gate = "/valley/" + "h" * 70, "/valley/" + "g" * 70
        trip = SimpleNamespace(failures={})
        ExploreTask._note_failure(trip, (
            f"could not reach {goal}: no step towards {goal} for 90s at {gate} 22,23: "
            f"{FRIEND_CLOSED}, at 23,23"))
        (why,) = trip.failures
        tom = self.spawn(map_path=gate)
        self.assertIs(closing_friend(SimpleNamespace(named_spawns={gate: (tom,)}), why), tom)
        self.assertTrue(agenda.way_shut(why))

    def test_only_a_walk_that_never_got_there_counts(self):
        for why in (NO_ROUTE.replace("/valley/hall", "/players/x"),
                    "no key after 25 minutes (15 minutes on its map)",
                    "attacked 3 times while reading", "the trip ran over 45 minutes",
                    "could not reach /valley/hall: attacked on the way",
                    "she never got to /valley/hall",
                    "could not reach /valley/hall: owner block: every route to /valley/hall "
                    "crosses map:/valley/gate (no component route from /a (1, 2) to /b [])"):
            self.assertIsNone(fp.trip_pattern(why), why)
        # A quest's walk names its map itself.
        for why, reason in (
                ("no component route from /valley/gate (1, 2) to /valley/hall [(3, 4), (5, 6)]",
                 "no component route"),
                ("no step towards /valley/hall for 1200s at /valley/gate 3,4",
                 "no step for #s")):
            self.assertEqual(fp.trip_pattern(why)[2], {"map": "/valley/hall", "reason": reason})

    def test_a_long_stall_is_reported_and_a_short_one_not(self):
        def found(*minutes):
            patterns = {}
            for count in minutes:
                key, pattern, info = fp.self_pattern(
                    "long-stall", f"held for {count} min on /valley/gate", map_path="/town")
                fp.tally(patterns, key, pattern, day(0), version="v1.2.3", info=info,
                         n=1, minutes=info["minutes"])
            return fp.self_bugs(patterns, stats={}, at=AT)

        self.assertEqual(found(LONG_STALL_MINUTES), [])
        self.assertIn("64 minutes on 1 day", str(found(64)[0].evidence["items"]))
        self.assertEqual(len(found(12, 20)), 1)

    def test_the_client_counts_both(self):
        client = self.client
        client.note_trip_failure(SHUT, self.spawn())
        client.note_trip_failure(NO_ROUTE)
        client.record_action("long-stall", "idle for 31 min on /valley/gate")
        kinds = {entry["pattern"]: entry for entry in client._feedback_patterns.values()}
        self.assertEqual(set(kinds), {fp.BLOCKED_PATTERN, "trip-failed", "long-stall"})
        self.assertEqual(sum(amounts["minutes"] for amounts in
                             kinds["long-stall"]["days"].values()), 31)
        # What is stored loads again.
        self.assertEqual(fp.load_patterns(client._feedback_patterns), client._feedback_patterns)


class LongStallTests(ActivityFixture):
    def told(self):
        return [row["detail"] for row in self.client.decision_history
                if row["action"] == "long-stall"]

    def test_only_a_long_stall_is_told_once_with_its_minutes(self):
        self.play(LONG_STALL_MINUTES * 60 - 120)
        self.go(20, 10)
        self.play(20)
        self.assertEqual(self.told(), [])
        self.go(30, 10)
        self.play(40 * 60)
        self.go(40, 10, "/valley/elsewhere")
        self.play(20)
        (told,) = self.told()
        # One stall soon after the other on the map is one scene (activity).
        self.assertRegex(told, r"^idle for 4[678] min on /valley/field$")


    def test_a_held_stall_counts_from_the_blows(self):
        self.what = Doing("respawn-wait", "Old Mill", True)
        self.play(45 * 60)
        for minutes in (2, 12):
            for _ in range(minutes * 2):
                self.say("ghoul hit you for 5 (0) weapon damage.")
                self.play(30)
            self.go(self.client.state.map.world_x + 10, 10)
            self.play(20)
        (told,) = self.told()
        self.assertRegex(told, r"^held for 1[0-4] min on ")

    def beaten(self, minutes):
        for _ in range(minutes * 2):
            self.say("ghoul hit you for 5 (0) weapon damage.")
            self.play(30)

    def test_held_stalls_add_up(self):
        for _ in range(2):
            self.beaten(11)
            self.go(self.client.state.map.world_x + 10, 10)
            self.play(20)
        (told,) = self.told()
        self.assertEqual(told, "held for 18 min on /valley/field")

    def test_waiting_on_after_the_blows_is_not_held(self):
        self.what = Doing("respawn-wait", "Old Mill", True)
        self.play(60)
        self.beaten(3)
        self.play(40 * 60)
        self.go(self.client.state.map.world_x + 10, 10)
        self.play(20)
        self.assertEqual(self.told(), [])


class ShutWayTests(AgendaFixture):
    CHOICE = agenda.Choice(agenda.EXPLORE, "map:/valley/hall", "Exploring", "",
                           maps=("/valley/hall", "/valley/attic"))

    def setUp(self):
        super().setUp()
        self.world = "keys"
        patcher = mock.patch.object(
            agenda.unlocks, "unlock_state", lambda client, graph: SimpleNamespace(
                access=frozenset(), fingerprint=self.world))
        patcher.start()
        self.addCleanup(patcher.stop)

    def fail(self, why, times, now=AT):
        for _ in range(times):
            text = self.agenda.finish(self.client, self.CHOICE, agenda.FAILED, why, now=now)
        return text

    def waits(self, days, path="/valley/hall"):
        return bool(self.agenda.waits(self.client, f"map:{path}", AT + days * 86400))

    def test_a_shut_way_waits_a_week_for_all_the_trips_maps(self):
        self.fail(SHUT, agenda.BLOCKED_TRIES - 1)
        self.assertFalse(self.waits(1.1))
        self.assertIn("or once her keys", self.fail(SHUT, 1))
        for path in self.CHOICE.maps:
            self.assertTrue(self.waits(6.9, path))
            self.assertFalse(self.waits(7.1, path))

    def test_a_change_opens_it_after_the_usual_wait(self):
        self.fail(NO_ROUTE, agenda.BLOCKED_TRIES)
        self.world = "a new key"
        self.assertTrue(self.waits(0.1))
        self.assertFalse(self.waits(1.1))
        # Shut still: it waits for the next change at once.
        self.fail(NO_ROUTE, 1, now=AT + 1.1 * 86400)
        self.assertTrue(self.waits(3))
        self.client.state.stats["combat"] += agenda.BLOCKED_LEVELS
        self.assertFalse(self.waits(3))

    def test_no_route_to_one_map_says_nothing_about_the_others(self):
        self.fail(NO_ROUTE, agenda.BLOCKED_TRIES)
        self.assertTrue(self.waits(6.9))
        self.assertFalse(self.waits(0, "/valley/attic"))

    def test_a_timeout_or_a_hazard_waits_as_before(self):
        self.fail("could not reach /valley/hall: the walk took over 10 minutes", 5)
        self.assertFalse(self.waits(1.1))
        for why in ("no route avoiding every known hazard: no component route",
                    "owner block: every route crosses map:/valley (no component route from /a)",
                    NO_ROUTE.replace("route from", "route for now from")):
            self.fail(why, 5)
            self.assertFalse(self.waits(1.1), why)

    def test_failures_kept_by_an_older_version_count(self):
        self.client.set_outing_tries({"map:/valley/hall": {
            "until": AT - 60, "fails": 9, "why": SHUT, "level": None}})
        self.fail(SHUT, 1)
        self.assertTrue(self.waits(6.9))


if __name__ == "__main__":
    unittest.main()
