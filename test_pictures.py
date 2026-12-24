"""Tests of pictures.py: what is drawn, when, and where the files go."""

from __future__ import annotations

import base64
import json
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from . import diary, pictures
from .local_model import ConfigError, LargeSlot
from .memory import BotMemory

PNG = pictures.PNG + b"\0" * 20
URL = "http://draw.invalid"
WORDS = "A broad man with a grey beard and a straw hat stands by a reed boat in the mist."


def page(kind: str, name: str, at: float = 1.0, opinion: str = "I like it.") -> dict:
    return {"key": f"{kind}:{name.casefold()}", "kind": kind, "name": name, "parent": "",
            "view": "fond", "summary": name, "text": f"I know {name}.", "opinion": opinion,
            "model": "m", "notes_hash": "h", "at": at}


class PictureTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.memory = BotMemory(Path(folder.name) / "memory.sqlite3", server="s", account="a")
        self.now = 1_000_000.0
        self.asked: list[dict] = []
        self.status, self.words, self.image = 200, WORDS, PNG
        self.slot = LargeSlot()
        self.maker = pictures.PictureMaker(
            URL, model="brush", key="k", folder=Path(folder.name) / "pictures",
            words_url=URL, words_model="large", words_key="w", slot=self.slot,
            store=lambda: self.memory, character=lambda: "Sera", clock=lambda: self.now,
            transport=self.draw, words_transport=self.describe)

    def describe(self, url, headers, body, timeout):
        self.assertTrue(self.slot.running)
        return 200, json.dumps({"choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps({"picture": self.words})}}]}).encode()

    def draw(self, url, headers, body, timeout):
        self.assertEqual(url, f"{URL}/v1/images/generations")
        self.asked.append(json.loads(body))
        return self.status, json.dumps(
            {"data": [{"b64_json": base64.b64encode(self.image).decode()}]}).encode()

    def run_for(self, steps: int) -> None:
        for _ in range(steps):
            self.now += max(1.0, self.maker.step())

    def drawn(self) -> list[str]:
        return [key for key, p in self.memory.pictures("Sera").items() if p["drawn_at"]]

    def test_people_lands_and_the_newest_day_are_drawn_once(self):
        self.memory.save_journals("Sera", [
            page("person", "Odo"), page("region", "The Fen"), page("island", "Moss Isle"),
            page("person", "Ada", opinion=""), page("creature", "bog toad"), page("world", "Atrinik")])
        for kind, at in ((diary.DAY, self.now), (diary.GAME, self.now),
                         (diary.DAY, self.now - 2 * pictures.ENTRY_SECONDS)):
            self.memory.add_diary("Sera", {"at": at, "since": 0, "kind": kind, "title": "t",
                                           "mood": "", "text": "I met Odo.", "model": "m"})
        self.run_for(5)
        self.assertEqual(self.drawn(), ["diary:1", "person:odo", "region:the fen",
                                        "island:moss isle"])
        self.assertEqual([one["size"] for one in self.asked],
                         ["896x512", "512x512", "896x512", "896x512"])
        self.assertTrue(all(one["prompt"] == pictures.STYLE + WORDS and one["n"] == 1
                            for one in self.asked))
        for one in self.memory.pictures("Sera").values():
            self.assertEqual(pictures.read(self.maker.folder, one["file"]), PNG)
            self.assertEqual((self.maker.folder / one["file"]).stat().st_mode & 0o777, 0o600)
        self.run_for(30)
        self.assertEqual(len(self.asked), 4)
        self.assertEqual(self.maker.status()["waiting"], 0)

    def test_batches_are_small_and_far_apart(self):
        self.memory.save_journals("Sera", [page("person", f"Odo{n}") for n in range(20)])
        start = self.now
        self.run_for(pictures.BATCH)
        self.assertEqual(self.asked, [])   # described, not drawn yet
        self.run_for(1)
        self.assertEqual(len(self.asked), pictures.BATCH)
        first = self.now
        while len(self.asked) == pictures.BATCH:
            self.assertLess(self.now, start + 4 * pictures.BATCH_SECONDS)
            self.run_for(1)
        self.assertGreater(self.now - first, pictures.BATCH_SECONDS - 120)
        self.assertEqual(len(self.drawn()), 20)

    def test_a_busy_painter_ends_the_batch_and_costs_no_try(self):
        self.memory.save_journals("Sera", [page("person", "Odo"), page("person", "Ada")])
        self.status = 503
        self.run_for(2)
        self.assertEqual(self.maker.step(), pictures.BUSY_SECONDS)
        self.now += pictures.BUSY_SECONDS - 1
        self.assertEqual(self.maker.step(), 1.0)   # not before then
        self.assertEqual((len(self.asked), self.maker.yielded, self.maker.errors), (1, 1, 0))
        self.status = 200
        self.now += 1
        self.run_for(1)
        self.assertEqual(len(self.drawn()), 2)

    def test_a_refused_or_broken_picture_is_given_up(self):
        for status, image in ((400, PNG), (200, b"<html>"),
                              (200, pictures.PNG + b"x" * pictures.FILE_BYTES)):
            with self.subTest(status=status, size=len(image)):
                self.memory.save_journals("Sera", [page("person", f"Odo{status}{len(image)}")])
                self.status, self.image, self.asked = status, image, []
                self.now += pictures.BATCH_SECONDS
                self.run_for(120)
                self.assertEqual(len(self.asked), pictures.TRIES)
        self.assertEqual(self.drawn(), [])

    def test_it_gives_way_to_the_chat_and_gives_the_slot_back(self):
        self.memory.save_journals("Sera", [page("person", "Odo")])
        self.slot.chatting = lambda: True
        self.assertEqual(self.maker.step(), pictures.CHAT_WAIT_SECONDS)
        self.assertEqual(self.memory.pictures("Sera"), {})
        self.slot.chatting = lambda: False
        self.words = "Hm."   # nothing to draw
        self.run_for(60)
        self.assertEqual((self.memory.pictures("Sera"), self.slot.running), ({}, False))

    def test_the_words_hold_no_name(self):
        one = {"name": "Odo Reed the Elder", "key": "k", "kind": "person", "text": ""}

        def words(text):
            return pictures.validate(json.dumps({"picture": text}), one)
        self.assertEqual(words("Odo Reed’s face is lined, and Odo, in a straw hat, holds a reed pipe."),
                         "face is lined, and, in a straw hat, holds a reed pipe.")
        for bad in ("Hm.", 3, None):
            self.assertEqual(words(bad), "")
        self.assertEqual(pictures.validate("no json", one), "")
        self.assertLessEqual(len(words("moss " * 400)), pictures.WORDS_CHARACTERS)

    def test_only_the_newest_diary_pictures_are_kept(self):
        for n in range(4):
            self.memory.save_picture("Sera", {"key": f"diary:{n}", "kind": "diary", "at": n,
                                              "words": "w", "file": f"{n}.png"})
        self.memory.save_picture("Sera", {"key": "person:odo", "kind": "person", "at": 0,
                                          "words": "w", "file": "odo.png"})
        with mock.patch("atrinik_bot.memory.DIARY_PICTURES", 2):
            gone = [self.memory.picture_drawn("Sera", key, 9.0, "m")
                    for key in ("person:odo", "diary:0", "diary:1", "diary:2", "diary:3")]
        self.assertEqual(gone, [[], [], [], ["0.png"], ["1.png"]])
        self.assertEqual(self.drawn(), ["person:odo", "diary:2", "diary:3"])

    def test_only_a_pictures_name_reads_a_file(self):
        folder = self.maker.folder
        folder.mkdir()
        (folder.parent / "secret.png").write_bytes(PNG)
        for name in ("../secret.png", "%2e%2e/secret.png", "", "a" * 32, "a" * 32 + ".png\n",
                     "A" * 32 + ".png", "a" * 32 + ".png"):
            self.assertIsNone(pictures.read(folder, name), name)

    def test_off_without_a_painter_or_words(self):
        def build(url, words):
            return pictures.build(url, model="m", key_file=None, folder=self.maker.folder,
                                  words_url=words, words_model="m", words_key_file=None,
                                  slot=self.slot, store=lambda: self.memory,
                                  character=lambda: "Sera")
        self.assertFalse(build("", URL).active)
        self.assertFalse(build(URL, " ").active)
        self.assertTrue(build(URL, URL).active)
        with self.assertRaises(ConfigError):
            build("ftp://draw.invalid", URL)
        self.assertNotIn("k'", repr(self.maker))


if __name__ == "__main__":
    unittest.main()
