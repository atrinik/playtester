"""Tests of pictures.py: what is drawn, when, and where the files go."""

from __future__ import annotations

import base64
import json
import sqlite3
import tempfile
import unittest
from unittest import mock
from pathlib import Path
from types import SimpleNamespace

from . import cli, diary, pictures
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
        self.assertTrue(all(one["prompt"].startswith(pictures.STYLE + WORDS) and one["n"] == 1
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
        self.assertEqual(self.maker.step(), pictures.IDLE_SECONDS)
        self.now += pictures.BUSY_SECONDS - 1
        self.assertEqual(self.maker.step(), 1.0)   # not before then
        self.assertEqual((len(self.asked), self.maker.busy, self.maker.errors), (1, 1, 0))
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

    def test_other_failures_are_told_and_do_not_block_the_rest(self):
        self.memory.save_journals("Sera", [page("person", "Odo"), page("person", "Ada")])
        self.run_for(1)
        draw, ada = self.maker.transport, []

        def picky(url, headers, body, timeout):
            ada.append(json.loads(body)["prompt"])
            return (500, b"") if len(ada) == 1 else draw(url, headers, body, timeout)
        self.maker.transport = picky
        start = self.now
        while len(self.drawn()) < 2:
            self.run_for(1)
            self.assertLess(self.now, start + 5 * pictures.BATCH_SECONDS)
        self.assertEqual((self.maker.errors, self.maker.busy, self.maker.last_error), (1, 0, "HTTP 500"))
        first = [key for key, p in sorted(self.memory.pictures("Sera").items(),
                                          key=lambda p: p[1]["drawn_at"])]
        self.assertEqual(first, ["person:ada", "person:odo"])   # the one that failed came last

    def test_a_wrong_key_or_a_full_disk_waits_an_hour(self):
        self.memory.save_journals("Sera", [page("person", "Odo")])
        for change in ({"status": 401}, {"status": 200}):
            self.status, self.asked = change["status"], []
            self.maker.next_batch = 0.0
            full = mock.patch.object(self.maker, "_keep", side_effect=OSError("disk full"))
            with full, self.subTest(change):
                began, errors = self.now, self.maker.errors
                while self.now < began + 3 * pictures.RETRY_SECONDS:
                    self.run_for(1)
                self.assertLessEqual(len(self.asked), 4)
                self.assertEqual(self.maker.errors - errors, len(self.asked))
        self.assertEqual(self.maker.last_error, "disk full")
        self.maker.next_batch = 0.0
        self.run_for(1)
        self.assertEqual(self.drawn(), ["person:odo"])

    def test_a_lost_file_is_drawn_again(self):
        self.memory.save_journals("Sera", [page("person", "Odo")])
        self.run_for(3)
        name, = pictures.kept(self.maker.folder)
        (self.maker.folder / name).unlink()
        self.now += pictures.BATCH_SECONDS
        self.run_for(2)
        self.assertEqual((pictures.kept(self.maker.folder), len(self.asked)), ({name}, 2))

    def shown(self) -> dict[str, str]:
        files = pictures.kept(self.maker.folder)
        return {key: name for key, p in self.memory.pictures("Sera").items()
                if (name := pictures.shown(p, files))}

    def test_a_new_recipe_draws_everything_once_more_the_undrawn_first(self):
        self.memory.save_journals("Sera", [page("person", "Odo"), page("person", "Ada")])
        with mock.patch.object(pictures, "RECIPE", pictures.RECIPE - 1):
            self.run_for(4)
            self.memory.save_journals("Sera", [page("region", "The Fen"),
                                               page("region", "The Moor")])
            self.run_for(1)   # words for one of the lands, not drawn yet
            before = self.shown()
        self.assertEqual(len(before), 2)
        self.now += pictures.PACE_SECONDS
        self.words = "A woman in a grey robe leans on a mossy wall and laughs at the rain."
        self.status = 503
        self.run_for(8)
        rows = list(self.memory.pictures("Sera").values())   # by the time of their words
        self.assertEqual([p["kind"] for p in rows], ["region", "region", "person", "person"])
        self.assertEqual({p["words"] for p in rows}, {self.words})
        # The old picture is shown until there is a new one, under a new name.
        self.assertEqual(self.shown(), before)
        self.status, asked = 200, len(self.asked)
        self.now += pictures.BATCH_SECONDS
        self.run_for(2)
        after = self.shown()
        self.assertEqual((len(after), len(self.asked) - asked), (4, 4))
        self.assertFalse(set(after.values()) & set(before.values()))
        self.assertEqual(pictures.kept(self.maker.folder), set(after.values()))
        self.now += 2 * pictures.BATCH_SECONDS
        self.run_for(4)
        self.assertEqual(len(self.asked) - asked, 4)

    def test_the_old_picture_goes_with_its_page(self):
        self.memory.save_journals("Sera", [page("person", "Odo"), page("person", "Ada")])
        with mock.patch.object(pictures, "RECIPE", pictures.RECIPE - 1):
            self.run_for(4)
        self.status = 503
        self.now += pictures.PACE_SECONDS
        self.run_for(4)
        self.assertEqual(len(self.shown()), 2)
        self.memory.tidy_journals("Sera", ["person:odo"], {})
        self.run_for(1)
        self.assertEqual(pictures.kept(self.maker.folder), {self.shown()["person:ada"]})

    def test_old_words_are_not_drawn_while_new_ones_are_due(self):
        self.memory.save_journals("Sera", [page("person", "Odo")])
        self.memory.save_picture("Sera", {"key": "person:odo", "kind": "person", "at": 1,
                                          "words": "old", "file": "f", "recipe": 1})
        self.run_for(3)
        self.assertEqual([WORDS in one["prompt"] for one in self.asked], [True])
        # No usable new words: the old ones serve.
        self.memory.save_picture("Sera", {"key": "person:odo", "kind": "person", "at": 1,
                                          "words": "old", "file": "f", "recipe": 1})
        self.words = ""
        self.now += pictures.BATCH_SECONDS
        self.run_for(pictures.TRIES + 2)
        self.assertIn("old", self.asked[-1]["prompt"])

    def test_she_and_the_clothes_are_told_the_painter(self):
        self.memory.save_journals("Sera", [page("person", "Odo"), page("region", "The Fen")])
        self.memory.add_diary("Sera", {"at": self.now, "since": 0, "kind": diary.DAY,
                                       "title": "t", "mood": "", "text": "x", "model": "m"})
        self.run_for(8)
        prompts = {one["size"] + str("half-elf" in one["prompt"]): one["prompt"]
                   for one in self.asked}
        self.assertEqual(len(self.asked), 3)
        self.assertIn(pictures.HERSELF + " Everyone wears " + pictures.CLOTHES,
                      prompts["896x512True"])
        self.assertIn(pictures.CLOTHES, prompts["512x512False"])
        # A portrait is of one: "everyone" drew guards behind them.
        self.assertIn("One person alone", prompts["512x512False"])
        self.assertNotIn("veryone", prompts["512x512False"])
        self.assertNotIn(pictures.CLOTHES, prompts["896x512False"])   # a land has no people

    def test_a_memory_from_before_gets_the_column(self):
        with sqlite3.connect(self.memory.path) as db:
            for column in ("recipe", "old_file"):
                db.execute(f"ALTER TABLE pictures DROP COLUMN {column}")
            db.execute("""INSERT INTO pictures (server, account, character, key, kind, at,
                                                words, file)
                          VALUES ('s', 'a', 'sera', 'k', 'person', 1, 'w', 'f')""")
        again = BotMemory(self.memory.path, server="s", account="a")
        row = again.pictures("Sera")["k"]
        self.assertEqual((row["recipe"], row["old_file"]), (1, ""))

    def test_new_entries_come_before_many_lost_files(self):
        self.memory.save_journals("Sera", [page("person", f"Odo{n}") for n in range(20)])
        while len(self.drawn()) < 20:
            self.run_for(1)
        for name in pictures.kept(self.maker.folder):
            (self.maker.folder / name).unlink()
        self.memory.add_diary("Sera", {"at": self.now, "since": 0, "kind": diary.DAY, "title": "t",
                                       "mood": "", "text": "Rain.", "model": "m"})
        end = self.now + 2 * pictures.BATCH_SECONDS
        while self.now < end:
            self.run_for(1)
        self.assertIn("diary:1", self.drawn())

    def test_one_that_never_works_is_given_up_once_others_do(self):
        self.memory.save_journals("Sera", [page("person", "Odo"), page("person", "Ada")])
        self.run_for(1)
        self.memory.save_picture("Sera", {"key": "person:odo", "kind": "person", "at": 1,
                                          "words": "never", "file": "f",
                                          "recipe": pictures.RECIPE})
        draw, never = self.maker.transport, []

        def picky(url, headers, body, timeout):
            if "never" not in json.loads(body)["prompt"]:
                return draw(url, headers, body, timeout)
            never.append(1)
            return 500, b""
        self.maker.transport = picky
        for n in range(6):
            self.memory.save_journals("Sera", [page("person", f"Ida{n}")])
            end = self.now + 1.5 * pictures.BATCH_SECONDS
            while self.now < end:
                self.run_for(1)
        self.assertEqual(self.memory.pictures("Sera")["person:odo"]["tries"], pictures.TRIES)
        count = len(never)
        self.run_for(50)
        self.assertEqual(len(never), count)

    def test_a_broken_memory_is_told_and_waits_an_hour(self):
        waits = []

        def wait(seconds):
            waits.append(seconds)
            self.maker.stop()
        with mock.patch.object(self.maker, "step", side_effect=sqlite3.OperationalError("disk")), \
                mock.patch.object(self.maker._stop, "wait", wait), self.assertLogs(level="ERROR"):
            self.maker._run()
        self.assertEqual((waits, self.maker.last_error),
                         ([pictures.RETRY_SECONDS], "OperationalError: disk"))

    def test_words_are_drawn_though_no_more_come(self):
        self.memory.save_journals("Sera", [page("person", "Odo"), page("person", "Ada")])
        self.run_for(1)

        def down(url, headers, body, timeout):
            raise OSError("down")
        self.maker.words_transport = down
        end = self.now + 1.2 * pictures.BATCH_SECONDS
        while self.now < end:
            self.run_for(1)
        self.assertEqual(len(self.drawn()), 1)

    def test_the_words_hold_no_name(self):
        taken = pictures.names([page("person", "Odo Reed the Elder"), page("place", "Black Bog"),
                                page("region", "The Fen"), page("creature", "Bog Toad")])

        def words(text):
            return pictures.validate(json.dumps({"picture": text}), taken)
        self.assertEqual(words("Odo Reed’s face is lined, and Odo, in a straw hat, holds a reed pipe."),
                         "face is lined, and, in a straw hat, holds a reed pipe.")
        self.assertEqual(words("She stands in a wet corridor of the Black Bog, her torch lit."),
                         "She stands in a wet corridor, her torch lit.")
        self.assertEqual(words("In the Black Bog, a girl puts a grey feather in Odo's hat."),
                         "a girl puts a grey feather in hat.")
        self.assertEqual(words("The mist hangs over Black Bog, where a Bog Toad sits on old wood."),
                         "The mist hangs over, where a Bog Toad sits on old wood.")
        for bad in ("Hm.", 3, None):
            self.assertEqual(words(bad), "")
        self.assertEqual(pictures.validate("no json", taken), "")
        self.assertLessEqual(len(words("moss " * 400)), pictures.WORDS_CHARACTERS)

    def test_pictures_of_gone_pages_and_old_entries_are_deleted(self):
        self.memory.save_journals("Sera", [page("person", "Odo", opinion="")])
        folder = self.maker.folder
        folder.mkdir()
        for key, kind, at, drawn in (
                ("person:odo", "person", 0, True), ("person:ada", "person", 0, True),
                ("diary:1", "diary", 1, True), ("diary:2", "diary", 2, True),
                ("diary:3", "diary", 3, True), ("diary:4", "diary", 4, False),
                ("diary:5", "diary", self.now, False)):
            name = pictures.file_name("Sera", key)
            self.memory.save_picture("Sera", {"key": key, "kind": kind, "at": at, "words": "w",
                                              "file": name, "recipe": pictures.RECIPE})
            if drawn:
                (folder / name).write_bytes(PNG)
                self.memory.picture_drawn("Sera", key, 9.0, "m")
        self.maker.next_batch = self.now + 1
        with mock.patch.object(pictures, "DIARY_PICTURES", 2):
            self.maker.step()
        self.assertEqual(sorted(self.memory.pictures("Sera")),
                         ["diary:2", "diary:3", "diary:5", "person:odo"])
        self.assertEqual(pictures.kept(folder), {pictures.file_name("Sera", key) for key in (
            "diary:2", "diary:3", "person:odo")})

    def test_only_a_pictures_name_reads_a_file(self):
        folder = self.maker.folder
        folder.mkdir()
        (folder.parent / "secret.png").write_bytes(PNG)
        for name in ("../secret.png", "%2e%2e/secret.png", "", "a" * 32, "a" * 32 + ".png\n",
                     "A" * 32 + ".png", "a" * 32 + ".png"):
            self.assertIsNone(pictures.read(folder, name), name)

    def test_it_starts_only_with_her_journal_and_a_usable_key(self):
        client = SimpleNamespace(journals=SimpleNamespace(active=False), pictures=None,
                                 _memory_store=lambda: self.memory, _memory_character="")
        key = self.maker.folder.parent / "key"
        args = SimpleNamespace(pictures_url=URL, pictures_model="", pictures_key_file=key,
                               chat_url=URL, chat_model="", chat_key_file=None)
        cli.start_pictures(client, args)
        self.assertIsNone(client.pictures)
        client.journals.active = True
        with self.assertLogs(level="ERROR"):
            cli.start_pictures(client, args)   # no such file: the game goes on
        self.assertIsNone(client.pictures)
        key.write_text("k" * 40)
        key.chmod(0o600)
        cli.start_pictures(client, args)
        self.addCleanup(client.pictures.stop)
        self.assertEqual(client.pictures.status()["model"], pictures.DEFAULT_MODEL)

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
