"""Tests of thoughts.py: what she thinks about, when, and what is kept.

Every place, person and creature here is invented. test_bot imports these
cases, so the parallel runner (which loads only test_bot) runs them too.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from . import cli, knowledge, thoughts
from .local_model import BackgroundGate
from .memory import BotMemory
from .observations import AuthoredContent

URL = "http://small.invalid"
PLACES = {"/moss/bog": "Black Bog, The Fen", "/moss/inn": "Reed Inn, Fenton"}


class ThoughtTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.memory = BotMemory(Path(folder.name) / "memory.sqlite3", server="s", account="a")
        self.now = 1_000_000.0
        self.notes: list[str] = []
        self.status = 200
        self.said = {"mood": "frustrated", "thought": "That was a waste of good boots."}
        self.thinker = self.new()

    def new(self) -> thoughts.Thinker:
        return thoughts.Thinker(
            URL, model="small", key="k", store=lambda: self.memory, character=lambda: "Sera",
            place=lambda path: PLACES.get(path, ""), transport=self.answer,
            clock=lambda: self.now, gate=BackgroundGate(lambda: self.now))

    def answer(self, url, headers, body, timeout):
        self.notes.append(json.loads(body)["messages"][1]["content"])
        return self.status, json.dumps({"choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps(self.said)}}]}).encode()

    def event(self, kind: str, /, **data) -> None:
        self.memory.record_activity("Sera", events=[
            {"at": self.now, "kind": kind, "run": 1.0, "version": "v",
             "data": data}], now=self.now)

    def trip(self, label: str, result: str = "failed", kind: str = "explore", **data) -> None:
        self.event("trip", kind=kind, label=label, result=result, **data)

    def heard(self, name: str, text: str, kind: str = knowledge.NPC) -> None:
        self.memory.record_knowledge("Sera", {
            "kind": kind, "source_key": f"{kind}:{name}", "name": name, "origin": "",
            "map": "/moss/inn", "x": 1, "y": 1, "at": self.now, "text_hash": name,
            "text": text}, caps={})

    def run_for(self, seconds: float) -> None:
        until = self.now + seconds
        while self.now < until:
            self.now = min(until, self.now + max(1.0, self.thinker.step()))

    def kept(self) -> list[str]:
        return [one["about"] for one in self.memory.thoughts("Sera")]

    def test_the_weightiest_moment_comes_first_and_one_at_a_time(self):
        self.heard("Odo", "Buy my reeds, stranger, they are the best reeds in all the fen.")
        self.trip("Exploring Bare Hill", why="could not reach /moss/inn: no component route "
                                             "from /moss/bog (1, 2) to /moss/inn []")
        self.event("recall", map="/moss/bog")
        self.run_for(300)
        self.assertEqual(self.kept(), [
            "You nearly died at Black Bog, The Fen and got away with a spell or rod that took "
            "you home."])
        self.run_for(600)
        self.assertEqual(self.kept()[0], 'Your trip "Exploring Bare Hill" came to nothing: '
                                         "could not reach Reed Inn, Fenton.")
        self.heard("Ada", "I came to Fenton for the quiet, and look what I found instead.")
        self.run_for(600)
        self.assertIn("You spoke to Ada at Reed Inn, Fenton, who said: I came", self.kept()[0])
        # By now the talk with Odo no longer just happened.
        self.run_for(1800)
        self.assertEqual(self.thinker.status()["answered"], 3)

    def test_the_pace_and_what_was_told_hold_over_a_restart(self):
        self.trip("Exploring Bare Hill")
        self.run_for(60)
        self.trip("Exploring Bare Hill")
        self.trip("The Lost Reeds", "done", kind="quest")
        self.thinker = self.new()
        self.run_for(300)
        self.assertEqual(len(self.kept()), 1)
        self.run_for(600)
        self.assertEqual(self.kept()[0], 'Your quest trip "The Lost Reeds" worked out.')
        self.run_for(300)
        self.assertEqual(len(self.kept()), 2)
        self.now += thoughts.AGAIN_SECONDS
        self.trip("Exploring Bare Hill")
        self.run_for(60)
        self.assertEqual(len(self.kept()), 3)

    def test_deaths_levels_and_books_count_and_routine_does_not(self):
        self.trip("Black Bog circuit", "done", kind="town")
        self.trip("Exploring Bare Hill", "interrupted")
        self.trip("Exploring Bare Hill", "done")
        self.heard("Scrawl", "*undecipherable text*", knowledge.BOOK)
        self.heard("Fen road", "North: Reed Inn. South: Black Bog. Mind the toads there.",
                   knowledge.SIGN)
        self.heard("Odo", "Hello.")
        self.memory.record_activity("Sera", samples=[
            {"at": self.now - 9000 + n * 60, "seconds": 60.0, "moved": 5, "squares": 3, "actions": {}, "activity": "farm",
             "subject": "Black Bog", "map": "/moss/bog", "level": level, "run": 1.0,
             "version": "v"} for n, level in enumerate((7, 8))], now=self.now)
        since = self.now - thoughts.WINDOW
        found = thoughts.moments(self.memory, "Sera", since, lambda path: PLACES.get(path, ""))
        self.assertEqual(found, [])
        self.trip("Black Bog circuit", kind="town", why="uncurse: he kept my silver")
        self.heard("Toads", "All about toads, their nightly songs and the old ways of the bog.",
                   knowledge.BOOK)
        self.memory.record_activity("Sera", samples=[
            {"at": self.now, "seconds": 60.0, "moved": 5, "squares": 3, "actions": {}, "activity": "farm", "subject": "Black Bog",
             "map": "/moss/bog", "level": level, "run": 1.0, "version": "v"}
            for level in (8, 9)], now=self.now)
        self.memory.save("Sera", "post_mortems", [
            {"time": self.now, "map": "/moss/bog", "detail": "2 attackers: bog toad"},
            {"time": 5.0, "map": "/moss/bog", "detail": "long ago"}])
        found = thoughts.moments(self.memory, "Sera", since + thoughts.ERRAND_SETTLES_SECONDS,
                                 lambda path: PLACES.get(path, ""))
        self.assertEqual([one.note for one in sorted(found, reverse=True)], [
            "You were killed at Black Bog, The Fen and came back to life: 2 attackers: bog toad",
            "You just reached level 9.",
            "Your errand in town went wrong: uncurse: he kept my silver.",
            "You read a book at Reed Inn, Fenton: All about toads, their nightly songs and the old ways "
            "of the bog."])

    def test_an_errand_is_only_lost_once_nothing_made_up_for_it(self):
        def lost():
            self.trip("Black Bog circuit", kind="town", errands=["storage"],
                      why="storage: no way")

        lost()
        self.run_for(600)
        self.assertEqual(self.kept(), [])       # she may still do it
        self.trip("Black Bog circuit", "done", kind="town", errands=["banking", "storage"])
        self.run_for(3600)
        self.assertEqual(self.kept(), [])
        lost()
        self.run_for(thoughts.ERRAND_SETTLES_SECONDS + 120)
        self.assertEqual(self.kept(), ["Your errand in town went wrong: storage: no way."])

    def test_a_window_with_its_own_title_is_nobody_she_spoke_to(self):
        self.heard("Mending the Raft", "You hand over the saw and mend the "
                                       "raft together until the evening.")
        client = SimpleNamespace(
            _memory_store=lambda: self.memory, _memory_character="Sera",
            interpreter=SimpleNamespace(active=True),
            authored_content=AuthoredContent(window_titles={"mending the raft"}))
        with mock.patch.object(thoughts.Thinker, "start"):
            cli.start_thoughts(client, SimpleNamespace(interpreter_url=URL), None)
        self.thinker.content = client.thoughts.content
        self.run_for(60)
        self.assertEqual(self.kept(), [
            "This happened at Reed Inn, Fenton: You hand over the saw and mend the raft together "
            "until the evening."])

    def test_what_the_note_does_not_say_is_dropped(self):
        note = 'Your trip "Exploring Bare Hill" worked out.'
        for said, kept in (
                ("Well, that hill was dull. Old Bertram would have hated it.",
                 "That hill was dull."),
                ("Oh well, a hill is a hill.", "A hill is a hill."),
                ("I walked 40 miles. My feet hurt, and I am proud of them.",
                 "My feet hurt, and I am proud of them."),
                ("Wellington boots are no good on a hill.", "Wellington boots are no good on a hill.")):
            with self.subTest(said):
                answer = json.dumps({"mood": "proud", "thought": said})
                self.assertEqual(thoughts.validate(answer, note), ("proud", kept))
        for bad in ("", "[]", "{}", '{"thought": 3}', '{"mood": "sad", "thought": "Well."}'):
            self.assertIsNone(thoughts.validate(bad, note))
        self.assertEqual(thoughts.validate(
            '{"mood": "odd", "thought": "That hill was dull."}', note), ("", "That hill was dull."))

    def test_an_unusable_answer_is_not_asked_for_again(self):
        self.said = {"mood": "sad", "thought": "Bertram!"}
        self.trip("Exploring Bare Hill")
        self.run_for(900)
        self.assertEqual((len(self.notes), self.kept()), (1, []))

    def test_errors_wait_and_give_the_gate_back(self):
        self.trip("Exploring Bare Hill")
        self.status = 503
        self.assertEqual(self.thinker.step(), thoughts.RETRY_SECONDS)
        status = self.thinker.status()
        self.assertEqual((status["errors"], status["answered"]), (1, 0))
        self.assertEqual(self.thinker.gate.acquire(), 0.0)
        self.assertGreater(self.new_with(self.thinker.gate).step(), 0.0)   # its turn is taken
        self.assertEqual(len(self.notes), 1)
        self.thinker.gate.release()
        self.status = 200
        self.now += thoughts.RETRY_SECONDS
        self.thinker.step()
        self.assertEqual(len(self.kept()), 1)

    def new_with(self, gate: BackgroundGate) -> thoughts.Thinker:
        other = self.new()
        other.gate = gate
        return other

    def test_a_broken_memory_is_told_and_the_thread_goes_on(self):
        waits = []

        def rest(seconds: float) -> None:
            waits.append(seconds)
            self.thinker.stop()

        with mock.patch.object(self.memory, "thoughts", side_effect=sqlite3.OperationalError("x")), \
                mock.patch.object(self.thinker._stop, "wait", rest), \
                self.assertLogs("atrinik_bot.thoughts", "ERROR"):
            self.thinker._run()
        self.assertEqual(waits, [thoughts.RETRY_SECONDS])
        self.assertEqual(self.thinker.status()["errors"], 1)

    def test_only_the_newest_stay(self):
        with mock.patch("atrinik_bot.memory.THOUGHT_ROWS", 3):
            for n in range(5):
                self.memory.add_thought("Sera", {"at": n, "about": f"n{n}", "mood": "", "text": "t",
                                                 "model": "m"})
            self.assertEqual(self.kept(), ["n4", "n3", "n2"])

    def test_it_starts_only_with_the_interpreter(self):
        args = SimpleNamespace(interpreter_url=URL, interpreter_model="small",
                               interpreter_key_file=None)
        client = SimpleNamespace(_memory_store=lambda: self.memory)
        cli.start_thoughts(client, args, None)
        self.assertFalse(hasattr(client, "thoughts"))
        client.interpreter = SimpleNamespace(active=True)
        with mock.patch.object(thoughts.Thinker, "start") as start:
            cli.start_thoughts(client, args, None)
            start.assert_called_once()
            self.assertEqual(client.thoughts.status()["model"], "small")
            del client.thoughts
            args.interpreter_key_file = Path("/nowhere/key")
            with self.assertLogs(level="ERROR"):
                cli.start_thoughts(client, args, None)
        self.assertFalse(hasattr(client, "thoughts"))


if __name__ == "__main__":
    unittest.main()
