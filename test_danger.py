"""Graded danger (danger.py): the outlook, learned kinds, lessons between
fights and real-danger repulses.

Every time here is a fixed number, never the wall clock. test_bot imports
these cases, so the parallel runner (which loads only test_bot) runs them.
"""

from __future__ import annotations

import json
import unittest

from . import danger, self_improvement
from .local_model import RetryableError

NOW = 1_000_000.0


def hit(at: float, who: str, amount: int, kind: str = "fire") -> tuple:
    return (at, 2, "ff0000", f"{who} hit you for {amount} (-{amount}) {kind} damage.")


def heal(at: float, amount: int) -> tuple:
    return (at, 2, "ffffff", f"The spell heals you for {amount} hp!")


# The live recall of 2026-12-21 (Underground City II): 393 of 582 health,
# 205 SP, one fire burst of about 190, a little melee besides.
LIVE = [hit(NOW - 3.0, "fire", 95), hit(NOW - 2.6, "fire", 95),
        hit(NOW - 6.0, "drow guard", 12, "slash"), hit(NOW - 1.0, "drow guard", 11, "slash")]


def live_outlook(**changes) -> danger.Outlook:
    values = dict(now=NOW, hp=393, maxhp=582, floor=0.35, window=8.0, horizon=12.0,
                  sp=205, heal_cost=4, heal_amount=40.0, heal_delay=1.47, potions=())
    values.update(changes)
    messages = values.pop("messages", LIVE)
    return danger.outlook(messages, **values)


class OutlookTests(unittest.TestCase):
    def test_bursts_are_grouped_and_steady_leaves_the_burst_out(self):
        events = danger.damage_events(LIVE, NOW, 30.0)
        self.assertEqual(danger.worst_burst(events)[0], 190)
        self.assertAlmostEqual(danger.steady_rate(events, NOW, 8.0), 23 / 8.0)

    def test_the_live_burst_no_longer_recalls_with_heals_paid(self):
        view = live_outlook()
        self.assertEqual(view.burst, 190)
        # 8 casts fit 12 s at 1.47 s, and her SP pays 51: 320 back.
        self.assertEqual(view.credit, 320)
        self.assertTrue(view.survives)
        # But the next burst would land her at the floor before a heal:
        # she tops up first (heal_first), then rejoins.
        self.assertFalse(view.burst_headroom)

    def test_bursts_that_keep_coming_are_counted_at_their_pace(self):
        # Live on 2026-12-26, at 62% health: a fire burst of 108 to 123 came
        # every 5 to 11 s, and the recall was held as if only one more could.
        fires = [hit(NOW - 10.3, "fire", 114), hit(NOW - 4.4, "fire", 108)]
        values = dict(hp=450, maxhp=726, sp=0, potions=(28.0, 28.0))
        view = live_outlook(messages=fires, **values)
        self.assertEqual((view.burst, view.steady), (114, 0.0))
        # 5.9 s apart: two more within the 12 s horizon.
        self.assertAlmostEqual(view.repeated, 222)
        self.assertFalse(view.survives)
        self.assertIn("repeated=222", view.detail())
        # One burst alone, or a scratch besides it, adds none.
        self.assertEqual(live_outlook().repeated, 0.0)
        self.assertEqual(live_outlook(messages=fires[:1] + [
            hit(NOW - 5.0, "fire", 20)]).repeated, 0.0)
        # They stopped: the pace slows until none is expected.
        stopped = [hit(NOW - 29.0, "fire", 114), hit(NOW - 23.0, "fire", 108)]
        self.assertEqual(live_outlook(messages=stopped, **values).repeated, 0.0)
        # Two in the steady window: never less than that rate's reading.
        both = [hit(NOW - 6.0, "fire", 114), hit(NOW, "fire", 108)]
        view = live_outlook(messages=both, **values)
        self.assertAlmostEqual(view.steady, 108 / 8.0)
        self.assertAlmostEqual(view.repeated + view.steady * view.horizon, 222)
        # One burst drawn out by lag is one, and two casters firing close
        # together once are not expected every second or two.
        long = [hit(NOW - back, "fire", 63) for back in (3.0, 2.2, 1.4)]
        self.assertEqual(live_outlook(messages=long).repeated, 0.0)
        pair = [hit(NOW - 3.0, "fire", 50), hit(NOW - 1.0, "ice", 50)]
        self.assertAlmostEqual(live_outlook(messages=pair, window=0.5).repeated, 100)
        # Small hits between them (a guard just killed) do not chain them
        # into one: more damage never makes her outlook better.
        guard = [hit(NOW - 9.6 + 1.2 * i, "guard", 10) for i in range(7)]
        view = live_outlook(messages=sorted(fires + guard), **values)
        self.assertGreater(view.repeated, 0)
        self.assertFalse(view.survives)
        # Nor do scratches just before one burst cut it into two.
        single = [hit(NOW - 3.5, "rat", 5), hit(NOW - 2.1, "rat", 5),
                  hit(NOW - 0.7, "fire", 60), hit(NOW - 0.4, "fire", 60)]
        self.assertEqual(live_outlook(messages=single).repeated, 0.0)
        # Heals that keep up still hold her there.
        self.assertTrue(live_outlook(messages=fires, hp=450, maxhp=726, sp=155,
                                     heal_amount=43.0).survives)

    def test_without_heals_the_same_burst_is_real_danger(self):
        view = live_outlook(sp=0, hp=300)
        self.assertEqual(view.credit, 0)
        self.assertFalse(view.survives)
        self.assertIn("projected=", view.detail())

    def test_a_burst_that_kills_her_is_never_outlasted_by_heals(self):
        # 36% of 582 with the live 190 burst: the horizon's heals would
        # pay, but the burst itself leaves her about 20 hp.
        view = live_outlook(hp=210)
        self.assertGreater(view.projected, view.floor_hp)
        self.assertLess(view.after_burst, danger.BURST_MARGIN * view.maxhp)
        self.assertFalse(view.survives)
        self.assertFalse(live_outlook(hp=150, sp=10_000).survives)

    def test_a_heavy_hitter_in_view_is_still_a_burst(self):
        # A creature in view lands half her health every 4 s: its blows are
        # steady, but its single blow is a burst, so at 45% she is in real
        # danger.
        ogre = [hit(NOW - 4.5, "ogre", 291, "slash"), hit(NOW - 0.5, "ogre", 291, "slash")]
        view = live_outlook(messages=ogre, hp=262, sp=205, sustained=("Ogre",))
        self.assertEqual(view.burst, 291)
        self.assertFalse(view.survives)
        # Two of a pack hitting in one tick are not summed into a burst.
        pack = [hit(NOW - 1.0, "kobold", 40, "slash"), hit(NOW - 1.0, "kobold", 40, "slash")]
        self.assertEqual(live_outlook(messages=pack, sustained=("kobold",)).burst, 40)

    def test_one_hitters_worst_burst_is_never_a_pack_summed(self):
        events = danger.damage_events(
            LIVE + [hit(NOW - 2.8, "kobold", 60, "slash"),
                    hit(NOW - 2.8, "goblin", 60, "slash")], NOW, 30.0)
        # Nor one of a kind's pack: blows in one tick are one blow each.
        kobolds = danger.damage_events(
            [hit(NOW - 1.0 + 1e-4 * i, "kobold", 60, "slash") for i in range(4)], NOW, 30.0)
        self.assertEqual(danger.worst_single_hitter_burst(kobolds), 60)
        # Within half a tick merges; a tick apart does not; groups never chain.
        def grouped(*offsets):
            return [amount for _, amount, _ in danger.one_hitter(
                [(NOW + offset, 10 + i, "kobold") for i, offset in enumerate(offsets)])]
        self.assertEqual(grouped(0.0, 0.05), [11])
        self.assertEqual(grouped(0.0, 0.125), [10, 11])
        self.assertEqual(grouped(0.0, 0.05, 0.1), [11, 12])
        # One spell's lines 0.4 s apart are one caster's burst, still summed.
        self.assertEqual(danger.worst_single_hitter_burst(
            danger.damage_events(LIVE, NOW, 30.0)), 190)
        self.assertEqual(danger.worst_burst(events)[0], 310)
        self.assertEqual(danger.worst_single_hitter_burst(events), 190)
        self.assertEqual(danger.worst_single_hitter_burst([]), 0)

    def test_a_map_keeps_its_spell_bursts(self):
        self.assertEqual(danger.map_key("/a/B_1"), "@/a/b_1")
        self.assertEqual(len(danger.map_key("/x" * 100)), danger.KIND_CHARACTERS)
        self.assertEqual(danger.recent_hitters(LIVE, NOW), {"fire", "drow guard"})

    def test_heals_are_capped_by_time_sp_and_potions(self):
        self.assertEqual(danger.heal_credit(sp=8, heal_cost=4, heal_amount=40, heal_delay=1.5,
                                            potions=(), horizon=12.0), 80)
        self.assertEqual(danger.heal_credit(sp=999, heal_cost=4, heal_amount=40,
                                            heal_delay=6.0, potions=(), horizon=12.0), 80)
        # While a recall holds her timer no spell fits in.
        self.assertEqual(danger.heal_credit(sp=999, heal_cost=4, heal_amount=40,
                                            heal_delay=1.5, potions=(), horizon=12,
                                            busy=7), 120)
        self.assertEqual(danger.heal_credit(sp=0, heal_cost=4, heal_amount=40, heal_delay=1.5,
                                            potions=(10, 50, 30), horizon=12.0), 80)
        # No spell where magic is blocked; potions still count.
        self.assertEqual(danger.heal_credit(sp=99, heal_cost=4, heal_amount=40,
                                            heal_delay=1.5, potions=(25,), horizon=12.0,
                                            spells=False), 25)

    def test_a_learned_kind_counts_before_it_hits(self):
        view = live_outlook(messages=[], known_burst=250, hp=420)
        self.assertEqual(view.burst, 250)
        self.assertFalse(view.burst_headroom)

    def test_old_hits_and_player_channels_are_left_out(self):
        messages = [hit(NOW - 40.0, "fire", 300),
                    (NOW - 1.0, 4, "ffffff", "fire hit you for 300 (-300) fire damage.")]
        self.assertEqual(live_outlook(messages=messages).burst, 0)

    def test_observed_heal_amount_is_the_median(self):
        messages = [heal(NOW - 5, 30), heal(NOW - 4, 50), heal(NOW - 3, 40),
                    heal(NOW - 700, 999)]
        self.assertEqual(danger.observed_heal_amount(messages, NOW), 40.0)
        self.assertEqual(danger.observed_heal_amount([], NOW), 0.0)


class LearnedKindsTests(unittest.TestCase):
    def test_a_kind_learns_its_worst_burst_only_past_the_share(self):
        kinds = danger.learn_bursts({}, LIVE, now=NOW, seconds=10.0, maxhp=582, share=0.2)
        self.assertEqual(set(kinds), {"fire"})
        self.assertEqual(kinds["fire"]["burst"], 190)
        # Four of a kind in one tick are a pack, not one kobold's burst.
        pack = [hit(NOW - 1.0 + 1e-4 * i, "kobold", 40, "slash") for i in range(4)]
        self.assertNotIn("kobold", danger.learn_bursts(
            {}, pack, now=NOW, seconds=10.0, maxhp=582, share=0.2))
        self.assertEqual(danger.known_burst(kinds, ["Fire", "drow guard"]), 190)
        # A smaller burst later keeps the worst.
        later = danger.learn_bursts(kinds, [hit(NOW + 5, "fire", 130)], now=NOW + 6,
                                    seconds=5.0, maxhp=582, share=0.2)
        self.assertEqual(later["fire"]["burst"], 190)

    def test_kinds_expire_and_are_bounded(self):
        kinds = {"fire": {"burst": 190, "at": NOW - danger.KIND_MEMORY_SECONDS - 1},
                 "ice": {"burst": "x", "at": NOW}, 7: {}, "ok": {"burst": 50, "at": NOW}}
        self.assertEqual(danger.load_kinds(kinds, NOW), {"ok": {"burst": 50, "at": NOW}})
        many = {f"k{i}": {"burst": 10, "at": NOW - i} for i in range(danger.MAX_KINDS + 5)}
        self.assertEqual(len(danger.load_kinds(many, NOW)), danger.MAX_KINDS)


NOTES = [{"ended": NOW, "place": "uc", "outcome": "recalled", "seconds": 30.0,
          "peak_attackers": 3, "damage": 225,
          "kinds": {"drow captain": {"hits": 2, "damage": 30, "burst": 20},
                    "drake": {"hits": 5, "damage": 190, "burst": 190}}}]


class LessonValidationTests(unittest.TestCase):
    def answer(self, tactics=(), lines=()) -> str:
        return json.dumps({"tactics": list(tactics), "lines": list(lines)})

    def test_only_known_kinds_listed_tactics_and_small_deltas_pass(self):
        answer = self.answer(
            tactics=[{"kind": "Drake", "tactic": "heal_first", "reason": "burst"},
                     {"kind": "drake", "tactic": "split", "reason": "dup"},
                     {"kind": "dragon", "tactic": "split", "reason": "not seen"},
                     {"kind": "drow captain", "tactic": "recall", "reason": "no"},
                     {"kind": "drow captain", "tactic": "engage", "reason": "cone"}],
            lines=[{"line": "flee", "delta": -0.03, "reason": "held well"},
                   {"line": "heal", "delta": 0.2, "reason": "too much"}])
        tactics, lines, rejected = danger.validate(answer, NOTES, NOW)
        self.assertEqual([(entry["kind"], entry["tactic"]) for entry in tactics],
                         [("drake", "heal_first"), ("drow captain", "engage")])
        self.assertEqual(tactics[0]["until"], NOW + danger.TACTIC_SECONDS)
        self.assertEqual([(entry["line"], entry["delta"]) for entry in lines], [("flee", -0.03)])
        self.assertEqual(rejected, 4)

    def test_a_harmless_kind_gets_no_cautious_tactic(self):
        def tactics(share, outcome="won", tactic="split", attackers=3):
            notes = [{"outcome": outcome, "peak_attackers": attackers, "kinds": {"sapling": {
                "hits": 3, "damage": 40, "burst": 27, "burst_share": share}}}]
            return danger.validate(json.dumps({"tactics": [
                {"kind": "sapling", "tactic": tactic, "reason": "27 damage"}],
                "lines": []}), notes, NOW)[0]

        # 27 of her 614 health, however often she stepped back.
        self.assertEqual(tactics(0.04), [])
        self.assertEqual(tactics(0.04, "retreated", "heal_first"), [])
        self.assertEqual(len(tactics(0.04, tactic="engage")), 1)
        self.assertEqual(len(tactics(0.2)), 1)
        self.assertEqual(len(tactics(0.04, "recalled")), 1)
        # Eight at once are not harmless.
        self.assertEqual(len(tactics(0.04, attackers=8)), 1)

    def test_garbage_is_rejected(self):
        self.assertEqual(danger.validate("not json", NOTES, NOW), ([], [], 1))
        self.assertEqual(danger.validate("[]", NOTES, NOW), ([], [], 1))

    def test_stored_lessons_expire_and_keep_the_newest_per_kind(self):
        stored = {"tactics": [
            {"kind": "drake", "tactic": "split", "at": NOW - 10, "until": NOW + 10},
            {"kind": "drake", "tactic": "engage", "at": NOW - 5, "until": NOW + 20},
            {"kind": "ice", "tactic": "engage", "at": NOW - 100, "until": NOW - 1},
            {"kind": "orc", "tactic": "engage", "at": NOW, "until": NOW + 10 ** 7}],
            "lines": [{"line": "flee", "delta": 0.5}, {"line": "heal", "delta": 0.01}]}
        lessons = danger.load_lessons(stored, NOW)
        self.assertEqual([(e["kind"], e["tactic"]) for e in lessons["tactics"]],
                         [("drake", "engage")])
        self.assertEqual([e["line"] for e in lessons["lines"]], ["heal"])

    def test_the_request_is_bounded_and_strict(self):
        notes = [dict(NOTES[0], place=f"p{i}") for i in range(200)]
        request = danger.build_request("medium", notes)
        self.assertLessEqual(len(request["messages"][1]["content"]),
                             danger.INPUT_CHARACTERS + 40)
        self.assertTrue(request["response_format"]["json_schema"]["strict"])
        self.assertNotIn("think", request)
        # The newest notes are the ones kept.
        self.assertIn('"place":"p199"', request["messages"][1]["content"])


class _Memory:
    def __init__(self):
        self.saved = {}

    def load(self, character, kind, default, *, timeout=10.0):
        return self.saved.get((character, kind), default)

    def save(self, character, kind, value, *, timeout=10.0):
        self.saved[(character, kind)] = json.loads(json.dumps(value))


class LessonReaderTests(unittest.TestCase):
    def reader(self, answer=None, error=None):
        self.clock = [NOW]
        self.sent = []

        def transport(url, headers, body, timeout):
            self.sent.append(json.loads(body))
            if error is not None:
                raise error
            reply = {"choices": [{"message": {"content": answer},
                                  "finish_reason": "stop"}]}
            return 200, json.dumps(reply).encode()

        self.memory = _Memory()
        self.who = ["sera"]
        return danger.LessonReader("http://127.0.0.1:9/v1", model="medium",
                                   store=lambda: self.memory, character=lambda: self.who[0],
                                   transport=transport, clock=lambda: self.clock[0],
                                   gate=danger.BackgroundGate(clock=lambda: self.clock[0]))

    def test_no_fight_no_request(self):
        reader = self.reader(answer="{}")
        self.assertEqual(reader.step(), danger.LESSON_RETRY_SECONDS)
        self.assertEqual(self.sent, [])

    def test_a_slow_failure_is_spaced_like_an_answer(self):
        """A timeout after four minutes waits twice that, not just the
        back-off: the node it held is shared."""
        from . import local_model
        reader = self.reader(answer="{}")

        def slow(url, headers, body, timeout):
            self.sent.append(json.loads(body))
            self.clock[0] += 240.0
            raise TimeoutError()

        reader.transport = slow
        reader.offer(NOTES[0])
        self.assertEqual(reader.step(), 480.0)
        self.assertEqual(reader.next_at, self.clock[0] + 480.0)
        self.assertEqual(reader.errors, 1)
        self.assertEqual(reader.step(), 480.0)
        self.assertEqual(len(self.sent), 1)

    def test_one_background_request_at_a_time(self):
        """While the lead reader's request holds the shared node, the
        lessons wait (local_model.BackgroundGate)."""
        from . import local_model
        now = [0.0]
        gate = local_model.BackgroundGate(clock=lambda: now[0])
        reader = self.reader(answer=json.dumps({"tactics": [], "lines": []}))
        reader.gate = gate
        reader.offer(NOTES[0])
        self.assertEqual(gate.acquire(), 0.0)          # the lead reader's
        self.assertEqual(reader.step(), local_model.BACKGROUND_BUSY_SECONDS)
        self.assertEqual(self.sent, [])
        now[0] += 60.0
        gate.release()
        # Twice its 60 s before the next background request.
        self.assertEqual(reader.step(), 120.0)
        now[0] += 120.0
        reader.step()
        self.assertEqual(len(self.sent), 1)
        # A short request leaves no shared wait.
        self.assertEqual(gate.acquire(), 0.0)
        gate.release()
        self.assertEqual(gate.acquire(), 0.0)
        gate.release()

    def test_a_lesson_applies_tactics_and_only_suggests_lines(self):
        answer = json.dumps({
            "tactics": [{"kind": "drake", "tactic": "heal_first", "reason": "burst"}],
            "lines": [{"line": "flee", "delta": 0.04, "reason": "close call"}]})
        reader = self.reader(answer=answer)
        reader.offer(NOTES[0])
        self.assertEqual(reader.step(), danger.LESSON_SECONDS)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(reader.tactic("DRAKE"), "heal_first")
        self.assertEqual(reader.tactic("drow captain"), "")
        stored = self.memory.saved[("sera", danger.MEMORY_KIND)]
        self.assertEqual(stored["lines"][0]["delta"], 0.04)
        records = reader.drain()
        self.assertEqual([action for action, _ in records],
                         ["combat-lesson", "combat-lesson-suggestion"])
        self.assertIn("owner to confirm", records[1][1])
        self.assertEqual(reader.drain(), [])
        # Paced: nothing new is sent before the next turn, and a tactic
        # expires on its own.
        reader.offer(NOTES[0])
        self.assertGreater(reader.step(), 0)
        self.assertEqual(len(self.sent), 1)
        self.clock[0] = NOW + danger.TACTIC_SECONDS + 1
        self.assertEqual(reader.tactic("drake"), "")

    def test_an_endpoint_error_backs_off_and_keeps_the_notes(self):
        reader = self.reader(error=RetryableError("down"))
        reader.offer(NOTES[0])
        self.assertEqual(reader.step(), danger.BACKOFF_START)
        self.assertEqual(reader.status()["errors"], 1)
        self.clock[0] += danger.BACKOFF_START
        reader.step()
        self.assertEqual(len(self.sent), 2)

    def test_stored_lessons_load_for_her(self):
        reader = self.reader(answer="{}")
        self.memory.saved[("sera", danger.MEMORY_KIND)] = {"tactics": [
            {"kind": "drake", "tactic": "split", "at": NOW, "until": NOW + 60}]}
        reader.step()
        self.assertEqual(reader.tactic("drake"), "split")

    def test_another_character_never_gets_her_lessons(self):
        answer = json.dumps({"tactics": [{"kind": "drake", "tactic": "split",
                                          "reason": "burst"}], "lines": []})
        reader = self.reader(answer=answer)
        reader.offer(NOTES[0])
        reader.step()
        self.assertEqual(reader.tactic("drake"), "split")
        # The game switches: at once, before the thread reloads, no tactic.
        reader.offer(dict(NOTES[0], place="sera's"))
        self.who[0] = "other"
        self.assertEqual(reader.tactic("drake"), "")
        reader.offer(dict(NOTES[0], place="other's"))
        reader.step()  # reloads for "other", then sends only its own note
        self.assertEqual(len(self.sent), 2)
        prompt = self.sent[1]["messages"][1]["content"]
        self.assertIn("other's", prompt)
        self.assertNotIn("sera's", prompt)
        self.assertNotIn('"character"', prompt)
        self.assertEqual(reader.tactic("drake"), "split")  # its own lesson
        self.assertEqual(
            self.memory.saved[("sera", danger.MEMORY_KIND)]["tactics"][0]["kind"], "drake")

    def test_an_answer_that_lands_after_a_switch_is_dropped(self):
        answer = json.dumps({"tactics": [{"kind": "drake", "tactic": "split",
                                          "reason": "burst"}], "lines": []})
        reader = self.reader(answer=answer)
        reader.step()
        sent = reader.transport

        def switching(*args):
            self.who[0] = "other"
            return sent(*args)

        reader.transport = switching
        reader.offer(NOTES[0])
        reader.step()
        self.assertEqual(len(self.sent), 1)
        self.assertNotIn(("sera", danger.MEMORY_KIND), self.memory.saved)
        self.assertEqual(reader.drain(), [])
        self.who[0] = "sera"
        self.assertEqual(reader.tactic("drake"), "")

    def test_off_without_an_endpoint(self):
        off = danger.build("", model="medium", key_file=None, store=lambda: None,
                           character=lambda: "")
        self.assertFalse(off.active)
        self.assertEqual((off.tactic("drake"), off.drain()), ("", []))


class FightNoteTests(unittest.TestCase):
    def test_a_note_holds_counts_and_kinds_only(self):
        row = {"started": NOW - 10, "ended": NOW, "map": "/a/b/uc_5_2", "outcome": "recalled",
               "seconds": 10.0, "peak_attackers": 2, "damage_taken": 213}
        note = danger.fight_note(row, LIVE, area="uc_5_2", sp_ratio=0.9)
        self.assertEqual(note["kinds"]["fire"], {"hits": 2, "damage": 190, "burst": 190})
        self.assertEqual(note["outcome"], "recalled")
        self.assertEqual(note["mana"], 0.9)
        # A kind's pack in one tick is one blow in the note's burst.
        pack = [hit(NOW - 1.0, "kobold", 60, "slash"), hit(NOW - 0.997, "kobold", 40, "slash")]
        note = danger.fight_note(row, pack, area="uc_5_2", sp_ratio=None)
        self.assertEqual(note["kinds"]["kobold"]["burst"], 60)


class RepulseTests(unittest.TestCase):
    def failure(self, at, trigger="", cause="route", peak=1):
        entry = {"time": at, "cause": cause, "kind": "emergency-recall", "map": "/m",
                 "peak_individuals": peak, "kit": {}}
        if trigger:
            entry["trigger"] = trigger
        return entry

    def hazard(self, *entries):
        adaptations = {"spot": {"kit_failures": list(entries), "maps": ["/m"]}}
        return self_improvement.kit_hazard(adaptations, "spot", ["/m"], lambda kit: True,
                                           now=NOW)

    def test_two_real_danger_recalls_leave_the_area(self):
        self.assertTrue(self.hazard(self.failure(NOW - 60, "damage"),
                                    self.failure(NOW - 30, "floor")))
        self.assertFalse(self.hazard(self.failure(NOW - 30, "damage")))

    def test_old_and_margin_recalls_are_no_repulse(self):
        self.assertFalse(self.hazard(self.failure(NOW - 60), self.failure(NOW - 30),
                                     self.failure(NOW - 20, "margin")))
        old = NOW - self_improvement.KIT_HAZARD_WINDOW_SECONDS - 1
        self.assertFalse(self.hazard(self.failure(old, "damage"),
                                     self.failure(NOW - 30, "damage")))

    def test_learn_keeps_the_trigger(self):
        review = self_improvement.FailureReview(
            time=NOW, kind="emergency-recall", map="/m", cause="route", detail="")
        record, _ = self_improvement.learn({}, review, now=NOW, trigger="damage")
        self.assertEqual(record["kit_failures"][-1]["trigger"], "damage")
        self.assertTrue(self_improvement.repulse(record["kit_failures"][-1]))


if __name__ == "__main__":
    unittest.main()
