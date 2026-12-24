"""The large model's words on a review (review_text.py, docs/REVIEW.md step
3) and the slot its background work shares with the chat.

test_bot imports these cases, so the parallel runner runs them too. Every
place, farm and figure here is invented; no model is asked.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from . import cli, review, review_text
from .local_model import LargeSlot
from .memory import BotMemory
from .review_text import Explainer, build_request, names_in, notes, validate
from .test_review import HOUR, MILL, PIT, SINCE, UNTIL, Record, before

SOURCE = Path(review.__file__).parent


def name(path):
    return {MILL: "Old Mill", PIT: "Rat Pit 7"}.get(path, path)


def report(**more):
    """Findings: f1 a stall at the mill, f2 empty quest trips."""
    record = Record().spend(600, xp=6_000_000).spend(120, "quest", "Hen", "/valley/barn")
    record.scene("idle", 60, 90)
    for _ in range(3):
        record.event("trip", at=SINCE + HOUR, kind="quest", label="Lost Hen", seconds=600,
                     result="failed", why="no road", stops=None, money=0)
    found = record.build(**more)
    assert [row["code"] for row in found["findings"]] == ["stall", "empty-trips"]
    return found


SCENES = {1: {"id": 1, "reason": "moved", "data": {
    "creatures": [["Mill Rat", 1, 2, ""], ["Mill Rat", 2, 2, ""]],
    "actions": {"shoot": 9, "step": 4}, "messages": [[1, "a private line"]],
    "trail": [[0, 1, 2]]}}}


def answer(**more):
    return {"summary": "She did well but stood still at the Old Mill.",
            "readings": [{"finding": "f1", "text": "She may wait for a rat."}],
            "suggestions": [{"findings": ["f1"], "text": "Look at how she waits."}], **more}


def checked(**more):
    found = report()
    text = notes(found, SCENES, name)
    return validate(json.dumps(answer(**more)), found, text, names_in(found, SCENES, name))


class ReviewNotesTests(unittest.TestCase):
    def test_the_notes_tell_the_findings_and_never_a_message(self):
        text = notes(report(previous=[before(700_000, [{
            "code": "stall", "subject": "", "minutes": 9.0, "figures": {
                "rule": "held", "map": PIT, "times": 1, "doing": "farm"}}])]), SCENES, name)
        self.assertIn("f1: stall at Old Mill: standing still", text)
        self.assertIn("in view: Mill Rat; she did mostly: shoot, step; it ended with: moved", text)
        self.assertIn("f2: empty trips: 3 of 3 quest trips did nothing (such as: Lost Hen", text)
        self.assertIn("In the report before: 700,000 XP an hour.", text)
        self.assertIn("- stall at Rat Pit 7: held on the spot", text)
        self.assertNotIn("private", text)
        self.assertNotIn(MILL, text)

    def test_every_kind_of_finding_has_words(self):
        record = Record().event("farm-choice", farm="Old Mill", path=MILL, held_back=[])
        record.spend(200, xp=100_000).spend(200, "town").spend(
            200, subject="Rat Pit 7", path=PIT, xp=3_000_000).scene("pacing", 5, 9)
        for _ in range(3):
            record.event("trip", at=SINCE + 60, kind="quest", label="Hen", seconds=60,
                         result="failed", why="", stops=None, money=0)
        for cause in ("pack", "pack"):
            record.event("death", at=SINCE + 60, map="", cause=cause, exp_before=9, exp_after=1)
        record.run = SINCE + 1
        record.event("models", users={"leads": {"sent": 20, "errors": 9}})
        found = record.build([before(9_000_000), before(9_000_000)])
        self.assertEqual({row["code"] for row in found["findings"]}, set(review_text.MEASURES))
        text = notes(found, {}, name)
        for row in found["findings"]:
            self.assertRegex(text, rf"(?m)^{row['id']}: (?!{row['code']}: )\w")

    def test_the_notes_and_the_request_fit_the_context(self):
        record = Record().spend(720, xp=9)
        for index in range(12):
            record.scene("idle", index * 40, 12, f"/valley/{'long-' * 60}{index}")
        for index in range(40):
            record.event("death", at=SINCE + 9, map=f"/x{index}", cause="c" * 400)
        text = notes(record.build(), {}, str)
        self.assertLessEqual(len(text), review_text.NOTES_CHARACTERS)
        # The costliest findings come first, so the end is what is cut.
        self.assertIn("\nf1: ", text)

    def test_little_play_and_no_findings(self):
        self.assertIn("too little play", notes(Record().spend(30).build(), {}, name))
        found = Record().spend(720, xp=9).build()
        self.assertIn("nothing stood out", notes(found, {}, name))
        schema = build_request("large", found, "")["response_format"]["json_schema"]["schema"]
        self.assertEqual([schema["properties"][part]["maxItems"]
                          for part in ("readings", "suggestions")], [0, 0])

    def test_the_request(self):
        request = build_request("large", report(), "the notes")
        self.assertEqual((request["model"], request["max_tokens"], request["stream"]),
                         ("large", review_text.MAX_TOKENS, False))
        self.assertNotIn("think", request)
        schema = request["response_format"]["json_schema"]["schema"]["properties"]
        self.assertEqual(schema["readings"]["items"]["properties"]["finding"]["enum"],
                         ["f1", "f2"])


class ReviewAnswerTests(unittest.TestCase):
    def test_a_good_answer_is_kept(self):
        self.assertEqual(checked(), ({
            "summary": "She did well but stood still at the Old Mill.",
            "readings": {"f1": "She may wait for a rat."},
            "suggestions": [{"findings": ["f1"], "text": "Look at how she waits.",
                             "measures": ["time stalled"]}]}, 0))

    def test_no_figure_of_the_model(self):
        for said in ("It took 9 minutes.", "It took nine minutes.", "It was Twice as slow.",
                     "She lost ninety minutes.", "It cost a million XP.", "About 5% was lost.",
                     "She lost nearly an hour.", "It took half an hour.",
                     "She lost fourteen minutes.", "She lost forty minutes.",
                     "She lost one hour.", "It took a full hour.", "She lost half her time.",
                     "A third of her time went.", "It took a couple of hours.",
                     "She made zero trips.", "Her XP doubled.",
                     "A tenth of her time went.", "She lost a fifth of it.",
                     "It fell fourfold.", "It cost a twelfth.", "It cost a twentieth.",
                     "It fell sixfold.", "It was a one-hour stall.", "It took a single hour.",
                     "She lost an entire hour.", "She died once.", "It happened once at the mill.",
                     "One death cost her most.",
                     "She lost one level.", "She died a second time.",
                     "She lost another hour.", "It took a good hour.", "It took a week.",
                     "It quadrupled.", "It fell by a sixteenth.", "It cost a trillion.",
                     "She lost \u00bd of it.", "She lost \u2168 minutes."):
            with self.subTest(said):
                found, dropped = checked(summary=f"She did well. {said}")
                self.assertEqual((found["summary"], dropped), ("She did well.", 1))
        for said in ("She made less XP an hour.", "The one farm was poor.",
                     "She made less experience an hour.", "She stepped back and forth.",
                     "She doubled back often.", "Fortunately the fortress was near.",
                     "The half-day went well.", "Her XP per hour fell.",
                     "Her weight was often too much.", "She fled at once.",
                     "She may leave once her bags are full.", "Once there she stood still.",
                     "It was a half-day of farming."):
            with self.subTest(said):
                self.assertEqual(checked(summary=said)[0]["summary"], said)

    def test_a_digit_in_a_name_of_the_report_is_no_figure(self):
        found = Record().spend(300, xp=9).spend(300, subject="Rat Pit 7", path=PIT).build()
        text = notes(found, {}, name)
        for said, kept in (("The Rat Pit 7 was slow.", True), ("The rat pit 7 was slow.", True),
                           ("The Rat Pit 8 was slow.", False),
                           ("The Rat Pit 7 took 7 minutes.", False)):
            with self.subTest(said):
                got, _ = validate(json.dumps({"summary": f"Fine. {said}"}), found, text,
                                  names_in(found, {}, name))
                self.assertEqual(got["summary"], f"Fine. {said}" if kept else "Fine.")

    def test_a_number_word_in_a_name_of_the_report_is_no_figure(self):
        found = Record().spend(720).scene("idle", 9, 9, "/caves/mine/a").build()
        names = names_in(found, {}, lambda path: "Half Moon Inn")
        self.assertIn("Half Moon Inn", names)
        for said, kept in (("She stood at the Half Moon Inn.", True),
                           ("The Half Moon Inn took half her time.", False)):
            with self.subTest(said):
                got, _ = validate(json.dumps({"summary": f"Fine. {said}"}), found,
                                  "Half Moon Inn", names)
                self.assertEqual(got["summary"], f"Fine. {said}" if kept else "Fine.")
        self.assertNotIn("Two", names_in(found, {}, lambda path: "Two"))

    def test_a_bare_number_is_no_name(self):
        found = Record().spend(720).scene("idle", 9, 9, "/caves/mine/1").build()
        self.assertEqual(names_in(found, {}, lambda path: "1"), ["/caves/mine/1"])

    def test_a_digit_in_a_trips_label(self):
        found = Record().spend(720)
        for _ in range(3):
            found.event("trip", at=SINCE + 9, kind="quest", label="Clear Room 12", seconds=60,
                        result="failed", why="no road", stops=None, money=0)
        found = found.build()
        self.assertIn("Clear Room 12", names_in(found, {}, name))

    def test_half_a_character_is_dropped(self):
        found, _ = checked(summary="She \ud800 did well.")
        self.assertEqual(found["summary"], "She  did well.".replace("  ", " "))

    def test_a_name_the_report_does_not_have(self):
        found, dropped = checked(readings=[
            {"finding": "f1", "text": "She may fear Baron Vex. She may wait."}])
        self.assertEqual((found["readings"], dropped), ({"f1": "She may wait."}, 1))

    def test_only_real_findings(self):
        found, _ = checked(
            readings=[{"finding": "f9", "text": "Hm."}, {"finding": ["f1"], "text": "Hm."},
                      {"finding": "f2", "text": "It was 9."}, "f1", None],
            suggestions=[{"findings": ["f1", "f9"], "text": "Look."},
                         {"findings": [], "text": "Look."}, {"findings": "f1", "text": "Look."},
                         {"findings": [["f1"]], "text": "Look."}, {"text": "Look."},
                         {"findings": ["f2", "f1", "f2"], "text": "Look there."}])
        self.assertEqual(found["readings"], {})
        self.assertEqual(found["suggestions"], [{
            "findings": ["f2", "f1"], "text": "Look there.",
            "measures": ["trips that did nothing", "time stalled"]}])

    def test_at_most_so_much(self):
        found, _ = checked(
            summary=" ".join(["She may have been slow at it."] * 60),
            readings=[{"finding": "f1", "text": "She may wait there a while. " * 40}],
            suggestions=[{"findings": ["f1"], "text": f"Look {word}."}
                         for word in ("here", "here", "there", "around", "away", "again")])
        self.assertLessEqual(len(found["summary"].split()), review_text.SUMMARY_WORDS)
        self.assertTrue(found["summary"].endswith("at it."))
        self.assertLessEqual(len(found["readings"]["f1"]), review_text.TEXT_CHARACTERS)
        self.assertEqual([one["text"] for one in found["suggestions"]],
                         ["Look here.", "Look there.", "Look around."])
        # One about everything keeps the first few.
        record = Record().spend(720)
        for index in range(6):
            record.scene("idle", index * 60, 20 - index, f"/valley/room{index}")
        report = record.build()
        found, _ = validate(json.dumps({"summary": "She waited.", "suggestions": [
            {"findings": [row["id"] for row in report["findings"]], "text": "Look."}]}),
            report, "", [])
        self.assertEqual(found["suggestions"][0]["findings"], ["f1", "f2", "f3"])

    def test_no_usable_summary_is_no_answer(self):
        for text in ("", "nonsense", "[]", "null", "{}", '{"summary": 5}',
                     '{"summary": ["Well."]}', '{"summary": true}',
                     '{"summary": "It took 9 minutes."}', "[" * 100_000):
            with self.subTest(text[:40]):
                self.assertIsNone(validate(text, report(), "", [])[0])
        for part in ("readings", "suggestions"):
            for value in (None, 5, "x", {"a": 1}):
                self.assertIsNotNone(checked(**{part: value})[0])


class ExplainerTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.memory = BotMemory(Path(folder.name) / "m.sqlite3", server="s", account="a")
        self.now = UNTIL + HOUR
        self.chatting = False
        self.slot = LargeSlot(lambda: self.chatting)
        self.asked, self.replies = [], []
        self.explainer = Explainer("http://chat.lab:4000", model="large", key="k",
                                   slot=self.slot, name=name, transport=self.transport,
                                   clock=lambda: self.now)
        self.reviewer = review.Reviewer(lambda: self.memory, lambda: "Tester",
                                        clock=lambda: self.now, explainer=self.explainer)
        self.memory.save_review("Tester", SINCE, UNTIL, 0.0, report())

    def transport(self, url, headers, body, timeout):
        self.asked.append((url, headers, json.loads(body), self.slot.running))
        reply = self.replies.pop(0) if self.replies else answer()
        if isinstance(reply, tuple):
            return reply
        return 200, json.dumps({"choices": [{"finish_reason": "stop", "message": {
            "content": reply if isinstance(reply, str) else json.dumps(reply)}}]}).encode()

    def text(self):
        return self.memory.reviews("Tester")[0].get("text")

    def test_it_asks_once_and_adds_the_words(self):
        self.assertTrue(self.reviewer.explain())
        at, self.now = self.now, self.now + 2 * review_text.RETRY_SECONDS
        self.assertFalse(self.reviewer.explain())
        ((url, headers, request, running),) = self.asked
        self.assertEqual((url, headers["Authorization"], request["model"], running),
                         ("http://chat.lab:4000/v1/chat/completions", "Bearer k", "large", True))
        self.assertFalse(self.slot.running)
        text = self.text()
        self.assertEqual((text["readings"], text["model"], text["at"]), (
            {"f1": "She may wait for a rat."}, "review/large/p1", at))
        # The report itself is as it was, and a restart does not ask again.
        kept = self.memory.reviews("Tester")[0]
        self.assertEqual({key: kept[key] for key in report()}, json.loads(json.dumps(report())))
        self.assertFalse(Explainer("http://chat.lab", model="large", slot=self.slot,
                                   transport=self.transport, clock=lambda: self.now).step(
                                       self.memory, "Tester", oldest=UNTIL))
        self.assertEqual(len(self.asked), 1)

    def test_it_leaves_the_slot_to_the_owner_and_to_other_work(self):
        self.chatting = True
        self.assertFalse(self.reviewer.explain())
        self.chatting = False
        self.assertTrue(self.slot.take())
        self.assertFalse(self.reviewer.explain())
        self.assertEqual(self.asked, [])
        self.slot.release()
        self.assertTrue(self.reviewer.explain())   # with no wait for a failure

    def test_a_model_that_is_away_is_asked_each_hour(self):
        self.replies = [(502, b"")] * 5
        for _ in range(5):
            self.assertFalse(self.reviewer.explain())
            self.now += review_text.RETRY_SECONDS - 1
            self.assertFalse(self.reviewer.explain())
            self.now += 1
        self.assertEqual((len(self.asked), self.slot.running), (5, False))
        self.assertTrue(self.reviewer.explain())
        self.assertEqual(self.reviewer.status()["errors"], 5)

    def test_useless_answers_end_after_three(self):
        self.replies = ["nonsense", {"summary": "It took 9 minutes."}, (400, b"")]
        for _ in range(6):
            self.assertFalse(self.reviewer.explain())
            self.now += review_text.RETRY_SECONDS
        self.assertEqual(len(self.asked), 3)
        self.assertIsNone(self.text())

    def test_only_the_latest_report(self):
        self.now += review.WINDOW_SECONDS
        self.assertFalse(self.reviewer.explain())   # a newer one is due
        self.assertEqual(self.asked, [])
        self.memory.save_review("Tester", UNTIL, UNTIL + review.WINDOW_SECONDS, 0.0,
                                {**report(), "until": UNTIL + review.WINDOW_SECONDS})
        self.assertTrue(self.reviewer.explain())
        self.assertIsNone(self.memory.reviews("Tester", limit=2)[1].get("text"))

    def test_nothing_to_say_of_a_time_off(self):
        self.memory.save_review("Other", SINCE, UNTIL, 0.0, review.build([], [], [], SINCE, UNTIL))
        self.reviewer.character = lambda: "Other"
        self.assertFalse(self.reviewer.explain())
        self.assertEqual(self.asked, [])

    def test_words_the_database_did_not_take_are_not_asked_for_again(self):
        with mock.patch.object(self.memory, "save_review_text", side_effect=OSError("locked")):
            with self.assertRaises(OSError):
                self.reviewer.explain()
        self.assertFalse(self.slot.running)
        self.assertTrue(self.reviewer.explain())
        self.assertEqual((len(self.asked), self.text()["readings"]),
                         (1, {"f1": "She may wait for a rat."}))

    def test_words_go_only_to_her_own_review(self):
        (row,) = self.memory.reviews("Tester")
        self.memory.save_review_text("Other", row["id"], {"summary": "x"})
        self.assertIsNone(self.text())

    def test_without_a_chat_model_it_is_off(self):
        self.assertIsNone(review_text.build("", model="large", key_file=None, slot=self.slot))
        with self.assertLogs(review_text.log, "ERROR"):
            self.assertIsNone(review_text.build("ftp://x", model="large", key_file=None,
                                                slot=self.slot))
        off = review.Reviewer(lambda: self.memory, lambda: "Tester", clock=lambda: self.now)
        self.assertEqual((off.explain(), off.status()), (False, {"active": False}))

    def test_nothing_that_plays_imports_it(self):
        for path in SOURCE.glob("*.py"):
            if not path.name.startswith("test_") and path.name not in ("cli.py", "review_text.py"):
                self.assertNotRegex(path.read_text(), r"import[^\n]*\breview_text\b", path.name)


class LargeSlotTests(unittest.TestCase):
    def test_one_at_a_time_and_none_while_the_owner_chats(self):
        chatting = [False]
        slot = LargeSlot(lambda: chatting[0])
        self.assertTrue(slot.free() and slot.take() and slot.running)
        self.assertFalse(slot.free() or slot.take())
        slot.release()
        chatting[0] = True
        self.assertFalse(slot.free() or slot.take() or slot.running)

    def test_the_bots_users_share_one_that_the_chat_can_hold(self):
        client = SimpleNamespace()
        slot = cli.large_slot(client)
        self.assertIs(cli.large_slot(client), slot)
        self.assertTrue(slot.free())      # the chat is built later
        client.owner_chat = SimpleNamespace(in_use=lambda: True)
        self.assertFalse(slot.free())


if __name__ == "__main__":
    unittest.main()
