"""Her diary (diary.py): what its entries are made from, what of an answer is
kept, and when the journal writer asks for one.

Every place, person and creature here is invented. test_bot imports these
cases, so the parallel runner (which loads only test_bot) runs them too.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from . import diary, journals, knowledge
from .local_model import BackgroundGate, LargeSlot
from .memory import BotMemory
from .observations import AuthoredContent
from .test_journals import LARGE, SMALL, graph

PLACES = {"/moss/bog": "Black Bog, The Fen", "/moss/inn": "Reed Inn, Fenton"}
NOW = 1_000_000.0


def sample(at: float, seconds: float = 1800.0, activity: str = "farm", level: int = 7,
           subject: str = "Black Bog circuit") -> dict:
    return {"at": at, "seconds": seconds, "activity": activity, "subject": subject,
            "level": level, "map": "/moss/bog"}


def trip(kind: str, label: str, result: str, why: str = "", **data) -> dict:
    return {"kind": "trip", "at": NOW, "data": {"kind": kind, "label": label,
                                                "result": result, "why": why, **data}}


def records(**more) -> diary.Records:
    return diary.Records(**{"since": NOW - 6 * 3600, "until": NOW,
                            "place": lambda path: PLACES.get(path, ""), **more})


def answer(**more) -> str:
    return json.dumps({"title": "Toads and more toads", "mood": "bored",
                       "text": "I sat in the bog all day and the toads bored me to tears. " * 3,
                       **more})


class DiaryNotesTests(unittest.TestCase):
    def test_her_time_level_and_trips_are_told_plainly(self):
        found = diary.day_notes(records(
            activity=[sample(1, 3600, level=7), sample(2, 3600, level=8),
                      sample(3, 60, "rest", 8)],
            events=[trip("explore", "Exploring Bare Hill", "done"),
                    trip("town", "Black Bog circuit", "done", errands=["banking", "selling"]),
                    trip("town", "Black Bog circuit", "done", errands=["banking"]),
                    trip("explore", "Exploring Reed Inn", "failed",
                         "Exploring Reed Inn; reached none of its maps: could not reach /moss/inn: "
                         "no component route from /moss/bog (1, 2) to /moss/inn []")]))
        self.assertIn("about 2 hours hunting at Black Bog\n", found)
        self.assertIn("you rose from level 7 to level 8", found)
        self.assertIn("you explored Bare Hill", found)
        self.assertIn("the bank (twice), selling loot (once)", found)
        self.assertIn("Exploring Reed Inn: it came to nothing once (could not reach Reed Inn, Fenton)",
                      found)
        for word in ("circuit", "/moss", "component", "(1, 2)", "resting"):
            self.assertNotIn(word, found)

    def test_a_hunt_that_found_nobody_was_no_kill(self):
        found = diary.day_notes(records(events=[
            trip("hunt", "Hunting a red wyrm (level 60)", "done",
                 "Hunting a red wyrm (level 60); it was not there; again after 14:00")]))
        self.assertIn("- Hunting a red wyrm (level 60): it was not there\n", found + "\n")

    def test_an_errand_done_soon_after_did_not_go_wrong(self):
        # Live, on 2026-12-26: she called three errands broken that she did
        # from home a few minutes later.
        def town(minutes, result, why="", *errands):
            return {**trip("town", "Black Bog circuit", result, why, errands=list(errands)),
                    "at": NOW - 7200 + minutes * 60}

        lost = town(0, "failed", "storage: no way", "banking", "storage")
        for later, wrong in ((town(20, "done", "", "storage", "selling"), False),
                             (town(20, "done", "", "banking"), True),
                             (town(20, "failed", "selling: no way", "storage", "selling"), True),
                             (town(70, "done", "", "storage"), True),
                             (town(-5, "done", "", "storage"), True)):
            with self.subTest(later):
                found = diary.day_notes(records(activity=[sample(1)], events=[lost, later]))
                self.assertEqual("went wrong once: storage" in found, wrong)

    def test_deaths_stalls_and_people_are_told(self):
        found = diary.day_notes(records(
            activity=[sample(1)],
            events=[{"kind": "recall", "at": 1, "data": {"map": "/moss/bog"}}],
            deaths=[{"time": 1, "map": "/moss/bog", "detail": "3 attackers at once: bog toad"}],
            stalls=[{"rule": "circling", "map": "/moss/bog", "seconds": 700},
                    {"rule": "circling", "map": "/moss/bog", "seconds": 500}],
            learned=[{"kind": "npc", "name": "Odo", "map": "/moss/inn", "text": "Buy my reeds."},
                     {"kind": "sign", "name": "", "map": "/moss/inn", "text": "Rooms to let."}],
            before={"title": "A wet day", "text": "x"}))
        self.assertIn("killed at Black Bog, The Fen and came back to life: 3 attackers", found)
        self.assertIn("nearly died at Black Bog", found)
        self.assertIn("for about 20 minutes at Black Bog, The Fen you kept walking in circles", found)
        self.assertIn("- Odo: Buy my reeds.", found)
        self.assertIn("a sign at Reed Inn, Fenton: Rooms to let.", found)
        self.assertIn('"A wet day"; do not tell it again', found)

    def test_nothing_that_happened_makes_no_notes(self):
        self.assertEqual(diary.day_notes(records()), "")
        self.assertEqual(diary.game_notes(records()), "")

    def test_her_view_of_the_game_reads_her_opinions(self):
        found = diary.game_notes(records(activity=[sample(1)], pages=[
            {"kind": "person", "name": "Odo", "opinion": "A bore.", "updated_at": 1},
            {"kind": "person", "name": "Ida", "opinion": "", "updated_at": 2},
            {"kind": "region", "name": "The Fen", "opinion": "Too wet.", "updated_at": 1}],
            before={"title": "Fine", "text": "I liked it."}))
        self.assertIn("- Odo: A bore.", found)
        self.assertIn("- The Fen: Too wet.", found)
        self.assertNotIn("Ida", found)
        self.assertIn("Your last view of the game: I liked it.", found)

    def test_long_records_leave_room_for_what_matters(self):
        trips = [trip("explore", f"Exploring Hill {n}", "failed", f"a wall number {n} stood there")
                 for n in range(120)]
        recalls = [{"kind": "recall", "at": n, "data": {"map": "/moss/bog"}} for n in range(30)]
        found = records(
            activity=[sample(1)], events=recalls + trips,
            deaths=[{"time": 1, "map": "/moss/inn", "detail": "bog toad"}],
            learned=[{"kind": "npc", "name": f"Odo{n}", "map": "/moss/inn", "text": "Reeds. " * 60}
                     for n in range(20)],
            pages=[{"kind": kind, "name": name, "opinion": "A bore. " * 40, "updated_at": n}
                   for n, (kind, name) in enumerate([("person", f"Ida{n}") for n in range(20)]
                                                    + [("region", "The Fen")])],
            before={"title": "A wet day", "text": "I liked it. " * 100})
        day, game = diary.day_notes(found), diary.game_notes(found)
        for text in (day, game):
            self.assertIn("killed at Reed Inn", text)
            self.assertIn("(30 times)", text)
            self.assertLessEqual(len(text), diary.NOTES_CHARACTERS)
        self.assertIn("- Odo0: Reeds.", day)
        self.assertIn('"A wet day"', day)
        self.assertIn("- Ida19: A bore.", game)
        self.assertIn("- The Fen: A bore.", game)
        self.assertIn("Your last view of the game: I liked it.", game)

    def test_her_own_voice_is_no_name(self):
        text = ("Honestly, I'm fond of the toads, and I've grown to like the mud. "
                "If you ask me, I’d stay, but I'll go. I'm no Mirabel. " + "The toads sang on. " * 3)
        entry, dropped = diary.validate(diary.DAY, answer(
            text=text, title="Why I'm Done With Toads, and What I Think"), "- hunting at Black Bog")
        self.assertTrue(entry["text"].startswith("Honestly, I'm fond"))
        self.assertIn("I’d stay", entry["text"])
        self.assertNotIn("Mirabel", entry["text"])
        self.assertEqual((entry["title"], dropped), ("Why I'm done with toads, and what I think", 1))

    def test_notes_fit_the_model(self):
        rows = [{"kind": "npc", "name": f"Person{n}", "text": "word " * 200} for n in range(200)]
        self.assertLessEqual(len(diary.day_notes(records(activity=[sample(1)], learned=rows))),
                             diary.NOTES_CHARACTERS)

    def test_made_up_names_and_figures_are_dropped(self):
        notes = "- about 2 hours hunting at Black Bog"
        entry, dropped = diary.validate(diary.DAY, answer(
            text="I spent 2 hours at Black Bog and hated every one of them, truly I did. "
                 "Then I killed 40 toads. I met Mirabel there. My boots are still wet."), notes)
        self.assertEqual(entry["text"], "I spent 2 hours at Black Bog and hated every one of "
                                        "them, truly I did. My boots are still wet.")
        self.assertEqual(dropped, 2)
        self.assertNotIn("score", entry)

    def test_a_title_in_capitals_is_kept(self):
        entry, _ = diary.validate(diary.DAY, answer(title="Wet Boots At Black Bog"),
                                  "- hunting at Black Bog")
        self.assertEqual(entry["title"], "Wet boots at Black Bog")
        entry, _ = diary.validate(diary.DAY, answer(title="99 Toads"), "x")
        self.assertEqual(entry["title"], "A day in Atrinik")

    def test_an_unusable_answer_is_none(self):
        for bad in ("no json", "[]", "{}", answer(text="Too short.")):
            self.assertIsNone(diary.validate(diary.DAY, bad, "x")[0], bad)
        entry, _ = diary.validate(diary.GAME, answer(
            mood="purple", score=11, loves=["the toads", "how kind Mirabel is"], hates="all"), "x")
        self.assertEqual((entry["mood"], entry["score"], entry["loves"], entry["hates"]),
                         ("", None, ["the toads"], []))

    def test_lengths_of_time(self):
        self.assertEqual([diary.lasting(s) for s in (30, 240, 700, 3000, 5400, 9100)],
                         ["about 1 minute", "about 4 minutes", "about 10 minutes",
                          "about an hour", "about 1.5 hours", "about 2.5 hours"])


class DiaryWriterTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / "memory.sqlite3"
        self.memory = BotMemory(self.path, server="s", account="a")
        self.now = NOW
        self.asked: list[str] = []
        self.status = 200

    def transport(self, url, headers, body, timeout):
        system = json.loads(body)["messages"][0]["content"]
        kind = "day" if "private diary" in system else "game" if "as a game" in system else "page"
        self.asked.append(kind)
        text = answer() if kind == "day" else answer(score=4, loves=["toads"], hates=["mud"])
        return self.status, json.dumps({"choices": [{
            "finish_reason": "stop", "message": {"content": text}}]}).encode()

    def writer(self, **more) -> journals.JournalWriter:
        return journals.JournalWriter(SMALL, **{
            "model": "small", "graph": graph(), "store": lambda: self.memory,
            "character": lambda: "Sera", "big_url": LARGE, "big_model": "large",
            "transport": self.transport, "clock": lambda: self.now, "pace": 60.0,
            "gate": BackgroundGate(clock=lambda: 0.0), **more})

    def play(self, hours: float):
        """Half-hour samples of farming up to now."""
        with sqlite3.connect(self.path) as db:
            for n in range(int(hours * 2)):
                db.execute(
                    """INSERT INTO activity (server, account, character, at, seconds, run, version,
                           activity, subject, map, exp, level, moved, squares, actions_json)
                       VALUES ('s', 'a', 'sera', ?, 1800, 1, 'v', 'farm', 'Black Bog',
                               '/moss/bog', 1, 7, 0, 0, '{}')""", (self.now - 1800 * n,))
        db.close()

    def run_for(self, writer, turns: int = 6):
        for _ in range(turns):
            self.now += max(1.0, min(120.0, writer.step()))

    def test_a_day_and_a_view_are_written_and_kept(self):
        self.play(6)
        writer = self.writer()
        self.run_for(writer)
        self.assertEqual(self.asked, ["day", "game"])
        kinds = {e["kind"]: e for e in self.memory.diary("Sera")}
        self.assertEqual((kinds["game"]["score"], kinds["game"]["loves"]), (4, ["toads"]))
        self.assertEqual(kinds["day"]["model"], "diary/large/d1")
        self.assertEqual(writer.status()["entries"], 2)
        # A new entry never replaces one, and comes only when due.
        self.now += diary.DAY_SECONDS - 3600
        self.run_for(writer)
        self.assertEqual(len(self.asked), 2)
        self.now += 3600
        self.play(5)
        self.run_for(writer)
        self.assertEqual(self.asked, ["day", "game", "day"])
        self.assertEqual(len(self.memory.diary("Sera", kind="day")), 2)
        self.assertEqual(self.memory.diary("Someone"), [])

    def test_too_little_play_gives_no_entry_yet(self):
        writer = self.writer()
        self.run_for(writer)
        self.assertEqual(self.asked, [])
        self.now += diary.RETRY_SECONDS
        self.play(1)
        self.run_for(writer)
        self.assertEqual(self.asked, ["day"])

    def test_a_restart_repeats_no_entry(self):
        self.play(6)
        self.run_for(self.writer())
        self.run_for(self.writer())
        self.assertEqual(self.asked, ["day", "game"])

    def test_a_model_that_is_away_is_asked_again_later(self):
        self.play(6)
        self.status = 503
        writer = self.writer()
        self.run_for(writer)
        self.assertEqual(self.memory.diary("Sera"), [])
        self.assertFalse(writer.slot.running)
        self.status = 200
        self.now += diary.RETRY_SECONDS
        self.run_for(writer)
        self.assertEqual(len(self.memory.diary("Sera")), 2)

    def test_it_waits_for_the_owners_chat_and_needs_the_large_model(self):
        self.play(6)
        chatting = [True]
        writer = self.writer(slot=LargeSlot(lambda: chatting[0]))
        self.run_for(writer)
        self.assertEqual(self.asked, [])
        chatting[0] = False
        self.run_for(writer)
        self.assertEqual(self.asked, ["day", "game"])
        self.asked.clear()
        self.run_for(self.writer(big_url="", big_model=""))
        self.assertEqual(self.asked, [])

    def test_what_she_learned_since_the_last_entry_is_told(self):
        self.memory.record_knowledge("Sera", {
            "kind": knowledge.NPC, "source_key": "npc:/moss/town:Odo", "name": "Odo",
            "origin": "", "map": "/moss/town", "x": 1, "y": 1, "at": self.now - 60,
            "text_hash": "h", "text": "Buy my reeds, stranger."}, caps={})
        self.play(2)
        writer = self.writer()

        def place(path: str) -> str:
            return journals.place_name(writer.graph, path)

        found = diary.records(self.memory, "Sera", diary.DAY, self.now + 1, place=place)
        self.assertIn("- Odo: Buy my reeds", diary.day_notes(found))
        self.assertEqual(place("/moss/bog"), "Black Bog, The Fen")
        # A window under a title of its own was no one's words.
        found = diary.records(self.memory, "Sera", diary.DAY, self.now + 1, place=place,
                              content=AuthoredContent(window_titles={"odo"}))
        did, _, heard = diary.day_notes(found).partition("Whom you spoke to")
        self.assertIn("- Odo at Fenton: Buy my reeds", did)
        self.assertEqual(heard, "")
        self.assertNotIn("What you read", did)
        self.assertEqual(place("/nowhere"), "")

    def test_the_slot_is_given_back_whatever_goes_wrong(self):
        self.play(6)
        writer = self.writer()
        with mock.patch("atrinik_bot.diary.build_request", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.run_for(writer)
        self.assertFalse(writer.slot.running)

    def test_the_oldest_entries_go_first(self):
        with mock.patch("atrinik_bot.memory.DIARY_ROWS", 3):
            for n in range(5):
                self.memory.add_diary("Sera", {"at": n, "since": 0, "kind": "day", "title": str(n),
                                               "mood": "", "text": "t", "model": "m"})
            self.assertEqual([e["title"] for e in self.memory.diary("Sera")], ["4", "3", "2"])
            self.assertEqual(self.memory.diary_count("Sera"), 3)


if __name__ == "__main__":
    unittest.main()
