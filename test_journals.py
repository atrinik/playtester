"""Her journal (journals.py): what its pages are made from, who writes them,
when they are written again, and what the dashboard and the chat read.

Every place, person and creature here is invented. test_bot imports these
cases, so the parallel runner (which loads only test_bot) runs them too.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from unittest import mock
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

from . import journals, knowledge
from .knowledge_links import Atlas, Region
from .local_model import BackgroundGate, LargeSlot
from .memory import BotMemory
from .observations import AuthoredContent

REGIONS = {"isle": Region("isle", "Moss Isle"),
           "fen": Region("fen", "The Fen", "isle"),
           "fenton": Region("fenton", "Fenton", "fen")}
NODES = {path: SimpleNamespace(name=name, region=region) for path, name, region in (
    ("/moss/town", "Fenton", "fenton"), ("/moss/inn", "Reed Inn", "fenton"),
    ("/moss/bog", "Black Bog", "fen"), ("/moss/hill", "Bare Hill", "fen"))}
SMALL, LARGE = "http://small.invalid", "http://large.invalid"


def spawn(name: str, level: int, peaceful: bool = False):
    return SimpleNamespace(named=name, candidates=(name,), level=level, peaceful=peaceful)


def graph():
    made = SimpleNamespace(nodes=NODES, named_spawns={
        "/moss/bog": [spawn("bog toad", 9), spawn("heron", 3, True)]})
    made._mind_atlas = (len(NODES), Atlas(NODES, REGIONS))
    return made


def row(kind: str, name: str, path: str, text: str) -> dict:
    return {"kind": kind, "name": name, "map": path, "text": text}


def memories(**more) -> journals.Memories:
    return journals.Memories(**{
        "rows": [row("npc", "Odo", "/moss/town", "Welcome to Fenton, stranger. " * 8),
                 row("sign", "", "/moss/inn", "Rooms to let."),
                 row("sign", "", "/moss/bog", "Mind the toads."),
                 row("sign", "", "/moss/hill", "No digging.")],
        "fights": {"/moss/bog": {"fights": 60, "won": 57, "retreated": 3}}, **more})


def answer(text: str, view: str = "fond", summary: str = "Odo greets me."):
    return json.dumps({"text": text, "view": view, "summary": summary})


class JournalPageTests(unittest.TestCase):
    def found(self, **more) -> dict[str, journals.Subject]:
        return {one.key: one for one in journals.subjects(graph(), memories(**more))}

    def test_the_pages_are_a_tree_written_from_the_bottom_up(self):
        found = self.found()
        self.assertEqual({key: one.kind for key, one in found.items()}, {
            "person:odo": "person", "creature:bog toad": "creature",
            "place:fen|Black Bog": "place", "region:fenton": "region",
            "region:fen": "region", "region:isle": "island", "world:": "world"})
        for key, one in found.items():
            self.assertEqual(bool(one.parent), key != "world:")
            if one.parent:
                self.assertLess(one.level, found[one.parent].level)
        self.assertEqual(found["region:isle"].parent, "world:")

    def test_a_town_and_its_region_of_the_same_name_are_one_page(self):
        found = self.found()
        self.assertNotIn("place:fenton|Fenton", found)
        self.assertEqual(found["person:odo"].parent, "region:fenton")
        # What she read in the inn, too small for a page, is on it too.
        self.assertIn("Rooms to let", found["region:fenton"].notes)

    def test_a_page_above_is_made_from_the_summaries_below(self):
        before = self.found()["region:fen"]
        page = {"key": "place:fen|Black Bog", "kind": "place", "name": "Black Bog",
                "view": "safe", "summary": "A wet place full of toads."}
        after = self.found(pages={page["key"]: page})["region:fen"]
        self.assertIn("- Black Bog (safe): A wet place full of toads.", after.notes)
        self.assertNotEqual(before.digest, after.digest)

    def test_one_more_fight_changes_no_page(self):
        def digests(fights):
            return {k: one.digest for k, one in self.found(
                fights={"/moss/bog": {"fights": fights, "won": fights}}).items()}
        self.assertEqual(digests(60), digests(61))
        self.assertNotEqual(digests(60), digests(600))

    def test_hearing_a_text_again_changes_no_page(self):
        rows = [{**one, "id": index, "first_at": float(index)} for index, one in enumerate(
            memories().rows + [row("npc", "Odo", "/moss/town", "The bog is deep. " * 8)])]
        def digests(order):
            return {key: one.digest for key, one in self.found(rows=order).items()}
        self.assertEqual(digests(rows), digests(rows[::-1]))

    def test_a_region_of_one_short_talk_claims_no_fights(self):
        found = self.found(rows=[row("npc", "Odo", "/moss/town", "Hello.")])
        self.assertIsNone(found["region:fenton"].page)

    def test_counts_are_never_rounded_up(self):
        self.assertEqual([journals.roughly(n) for n in (0, 4, 5, 9, 45, 50, 199, 9000)],
                         ["0", "4", "5", "over 5", "over 20", "50", "over 100", "over 5000"])

    def test_a_creature_is_judged_by_her_fights_and_leaves_out_the_peaceful(self):
        found = self.found()
        self.assertNotIn("creature:heron", found)
        toad = found["creature:bog toad"].page
        self.assertEqual(toad["view"], "easy")
        self.assertIn("I won nearly all", toad["text"])
        deaths = [{"map": "/moss/bog", "attackers": {"Bog toad": 40}, "detail": "slain"}] * 2
        self.assertEqual(self.found(deaths=deaths)["creature:bog toad"].page["view"], "deadly")

    def test_a_creature_far_below_her_is_easy_whatever_lives_beside_it(self):
        fights = {"/moss/bog": {"fights": 60, "won": 20, "recalled": 40}}
        def view(**more):
            return self.found(fights=fights, **more)["creature:bog toad"].page["view"]
        self.assertEqual(view(), "deadly")
        self.assertEqual(view(level=66), "easy")
        self.assertEqual(view(level=15), "deadly")
        killed = [{"map": "/moss/bog", "attackers": {"Bog toad": 40}}] * 2
        self.assertEqual(view(level=66, deaths=killed), "deadly")

    def test_a_place_she_only_fought_in_has_no_model(self):
        rows = memories().rows
        self.assertIsNone(self.found()["place:fen|Black Bog"].page)
        page = self.found(rows=[r for r in rows if r["map"] != "/moss/bog"])[
            "place:fen|Black Bog"].page
        self.assertEqual(page["view"], "safe")
        self.assertIn("I won nearly all", page["text"])
        self.assertIn("bog toad", page["text"])

    def test_no_page_may_be_longer_than_its_notes(self):
        def limit(one):
            system = journals.build_request("m", one)["messages"][0]["content"]
            return int(system.split("at most ")[1].split(" words")[0])
        one = journals.Subject("place:x", "place", "Black Bog", lines=["Mind the toads."])
        self.assertEqual(limit(one), journals.MIN_WORDS)
        one.lines = ["Mind the toads."] * 20
        self.assertEqual(limit(one), 60)
        one.lines = ["Mind the toads."] * 200
        self.assertEqual(limit(one), journals.WORDS["place"])

    def test_a_sentence_that_names_the_unknown_is_dropped(self):
        one = self.found()["person:odo"]
        good = "I met Odo in Fenton and was greeted warmly there, as a stranger. " * 2
        page, dropped = journals.validate(
            answer(good + "He serves the Duke of Brell. I liked that."), one)
        self.assertEqual(dropped, 1)
        self.assertNotIn("Brell", page["text"])
        self.assertIn("I liked that.", page["text"])
        self.assertEqual(page["view"], "fond")

    def test_no_usable_answer_is_no_page_and_an_odd_view_is_unsure(self):
        one = self.found()["person:odo"]
        for bad in ("not json", "[]", answer("Too short."), "{}"):
            with self.subTest(bad):
                self.assertIsNone(journals.validate(bad, one)[0])
        page, _ = journals.validate(answer("I met Odo in Fenton. " * 12, "purple"), one)
        self.assertEqual(page["view"], "unsure")

    def test_select_finds_by_name_and_else_gives_the_big_picture(self):
        pages = [{"key": f"{kind}:{name}", "kind": kind, "name": name, "view": "", "summary": "",
                  "text": name, "updated_at": 1.0}
                 for kind, name in (("world", "Atrinik"), ("island", "Moss Isle"),
                                    ("person", "Odo"), ("person", "Odo the Elder"))]
        found = journals.select(pages, "odo")
        self.assertEqual([p["name"] for p in found["pages"]], ["Odo", "Odo the Elder"])
        self.assertEqual(found["other_pages"], {"world": ["Atrinik"], "island": ["Moss Isle"]})
        self.assertEqual([p["name"] for p in journals.select(pages)["pages"]],
                         ["Atrinik", "Moss Isle"])
        self.assertEqual(len(journals.select(pages, "odo", 1)["pages"]), 1)


class JournalWriterTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.memory = BotMemory(Path(directory) / "memory.sqlite3", server="s", account="a")
        self.now = 1000.0
        self.asked: list[tuple[str, str]] = []
        self.down: set[str] = set()
        self.useless = False
        self.fail_on = ""
        self.found = memories()

    def transport(self, url, headers, body, timeout):
        host = url.split("/v1")[0]
        request = json.loads(body)
        self.asked.append((host, request["model"]))
        asked_for = request["messages"][-1]["content"].split("\n")[0]
        if host in self.down or self.fail_on and self.fail_on in asked_for:
            return 503, b"{}"
        text = answer("I know this place and its people well enough by now. " * 4, "unsure",
                      "I know it well.")
        if self.useless:
            text = "{}"
        return 200, json.dumps({"choices": [{
            "finish_reason": "stop", "message": {"content": text}}]}).encode()

    def writer(self, **more) -> journals.JournalWriter:
        made = journals.JournalWriter(SMALL, **{
            "model": "small", "graph": graph(), "store": lambda: self.memory,
            "character": lambda: "Sera", "big_url": LARGE, "big_model": "large",
            "transport": self.transport, "clock": lambda: self.now, "pace": 60.0,
            "gate": BackgroundGate(clock=lambda: 0.0), **more})
        made.memories = lambda memory, character: journals.Memories(**{
            **vars(self.found), "pages": {p["key"]: p for p in memory.journals(character)}})
        return made

    def run_for(self, writer, turns: int = 30):
        for _ in range(turns):
            self.now += max(1.0, min(60.0, writer.step()))

    def found_keys(self):
        return [one.key for one in journals.subjects(graph(), self.found)]

    def pages(self) -> dict[str, dict]:
        return {p["key"]: p for p in self.memory.journals("Sera")}

    def test_each_page_is_written_once_by_the_large_model(self):
        writer = self.writer()
        self.run_for(writer)
        by = {key: page["model"] for key, page in self.pages().items()}
        self.assertEqual(by.pop("creature:bog toad"), journals.BY_RULE)
        self.assertEqual(len(by), 6)
        self.assertTrue(all("/large/" in model for model in by.values()), by)
        # The world last, and nothing again while her notes stay the same.
        self.assertEqual(self.asked[-1][0], LARGE)
        self.assertLessEqual(len(self.asked), 6)
        asked = len(self.asked)
        self.now += 10 * journals.BIG_REWRITE_SECONDS
        self.run_for(writer)
        self.assertEqual(len(self.asked), asked)
        self.assertEqual(writer.status()["waiting"], 0)

    def test_requests_are_paced(self):
        writer = self.writer()
        self.assertEqual(writer.step(), 0.0)  # the pages no model writes
        self.assertEqual(self.asked, [])
        self.assertGreaterEqual(writer.step(), 60.0)
        for later, asked in ((0, 1), (59, 1), (2, 2)):
            self.now += later
            writer.step()
            self.assertEqual(len(self.asked), asked)

    def test_new_notes_rewrite_a_page_after_its_rest(self):
        writer = self.writer()
        self.run_for(writer)
        first = self.pages()["person:odo"]
        self.found.rows[0]["text"] = "The bog is no place for you, stranger. " * 8
        self.run_for(writer, 5)
        self.assertEqual(self.pages()["person:odo"]["revision"], 1)
        self.now += journals.REWRITE_SECONDS
        self.run_for(writer, 5)
        again = self.pages()["person:odo"]
        self.assertEqual((again["revision"], again["created_at"]), (2, first["created_at"]))
        self.assertGreater(again["updated_at"], first["updated_at"])

    def test_nothing_is_lost_while_the_large_model_is_away(self):
        self.down.add(LARGE)
        writer = self.writer()
        self.run_for(writer)
        self.assertEqual(set(self.pages()), {"creature:bog toad"})
        status = writer.status()
        self.assertGreater(status["errors"], 0)
        self.assertTrue(status["last_error"])
        # Asked less and less often, and the small one never in its place.
        self.assertLess(len(self.asked), 10)
        self.assertEqual({host for host, _ in self.asked}, {LARGE})
        self.down.clear()
        self.now += journals.RETRY_SECONDS
        self.run_for(writer)
        self.assertEqual(len(self.pages()), 7)

    def test_a_page_that_always_fails_holds_up_no_other(self):
        self.fail_on = "Black Bog"
        self.run_for(self.writer(), 40)
        self.assertEqual(set(self.found_keys()) - set(self.pages()),
                         {"place:fen|Black Bog"})

    def test_a_long_outage_leaves_no_long_waits(self):
        self.down.update((SMALL, LARGE))
        writer = self.writer()
        end = self.now + 8 * 3600
        while self.now < end:
            self.run_for(writer, 1)
        self.down.clear()
        self.now += journals.RETRY_SECONDS
        self.run_for(writer)
        self.assertEqual(set(self.found_keys()) - set(self.pages()), set())

    def test_a_page_of_no_use_is_asked_for_ever_less_often(self):
        self.useless = True
        writer = self.writer(big_url="", big_model="")
        self.run_for(writer, 40)
        asked = len(self.asked)
        self.assertEqual(asked, 6)
        self.now += journals.RETRY_SECONDS
        self.run_for(writer, 40)
        self.assertEqual(len(self.asked), 2 * asked)
        self.now += journals.RETRY_SECONDS
        self.run_for(writer, 10)
        self.assertEqual(len(self.asked), 2 * asked)

    def test_a_busy_gate_costs_no_second_look_at_her_memory(self):
        gate = BackgroundGate(clock=lambda: 0.0)
        writer = self.writer(gate=gate, big_url="", big_model="")
        looks = []
        look = writer.memories
        writer.memories = lambda *args: looks.append(1) or look(*args)
        writer.step()
        gate.acquire()
        for _ in range(5):
            self.assertGreater(writer.step(), 0.0)
        self.assertEqual((len(looks), self.asked), (2, []))
        gate.release()
        writer.step()
        self.assertEqual(self.asked, [(SMALL, "small")])

    def test_a_page_goes_with_its_subject_and_moves_with_its_place(self):
        writer = self.writer()
        self.run_for(writer)
        self.assertEqual(self.pages()["person:odo"]["parent"], "region:fenton")
        self.found.rows[0]["map"] = "/moss/bog"
        self.found.fights.clear()
        self.found.rows.append(row("sign", "", "/moss/bog", "Deep water."))
        self.run_for(writer, 3)
        self.assertEqual(self.pages()["person:odo"]["parent"], "place:fen|Black Bog")
        self.assertIn("creature:bog toad", self.pages())
        self.now += journals.GONE_SECONDS
        self.run_for(writer, 3)
        self.assertNotIn("creature:bog toad", self.pages())

    def test_the_configured_writer_knows_her_level(self):
        writer = journals.build(SMALL, model="small", key_file=None, graph=graph(),
                                store=lambda: self.memory, character=lambda: "Sera",
                                level=lambda: 66)
        self.assertEqual(writer.memories(self.memory, "Sera").level, 66)

    def test_the_bot_starts_it_with_the_interpreter_only(self):
        from .cli import start_journals
        args = SimpleNamespace(interpreter_url=SMALL, interpreter_model="small",
                               interpreter_key_file=None, chat_url=LARGE,
                               chat_model="large", chat_key_file=None)
        for active in (False, True):
            client = SimpleNamespace(
                interpreter=SimpleNamespace(active=active), _memory_store=lambda: self.memory,
                state=SimpleNamespace(stats={"level": 66}))
            start_journals(client, args, SimpleNamespace(nodes={}))
            self.assertEqual(hasattr(client, "journals"), active)
        self.addCleanup(client.journals.stop)
        self.assertFalse(client.journals.slot.chatting())  # the chat is built later
        client.owner_chat = SimpleNamespace(in_use=lambda: True)
        self.assertTrue(client.journals.slot.chatting())
        self.assertEqual((client.journals.model, client.journals.large, client.journals.level()),
                         ("large", True, 66))

    def test_large_pages_wait_while_the_owner_chats(self):
        chatting = [True]
        writer = self.writer(slot=LargeSlot(lambda: chatting[0]))
        self.run_for(writer)
        self.assertEqual(self.asked, [])
        self.assertLessEqual(writer.step(), journals.CHAT_WAIT_SECONDS)
        chatting[0] = False
        self.run_for(writer)
        self.assertEqual(len(self.pages()), 7)

    def test_a_large_page_waits_for_other_work_on_the_slot(self):
        slot = LargeSlot()
        self.assertTrue(slot.take())
        writer = self.writer(slot=slot)
        self.run_for(writer)
        self.assertEqual(self.asked, [])
        slot.release()
        # Taken between her look and the request: no page waits for that one.
        with mock.patch.object(slot, "free", return_value=True):
            slot.take()
            self.now += journals.CHAT_WAIT_SECONDS
            self.assertEqual(writer.step(), 1.0)
            self.assertIsNone(writer._chosen)
        slot.release()
        self.run_for(writer)
        self.assertIn(LARGE, {host for host, _ in self.asked})

    def test_a_large_page_under_way_shows(self):
        seen = []

        def transport(url, *rest):
            seen.append(("large" in url, writer.slot.running))
            return self.transport(url, *rest)

        writer = self.writer(transport=transport)
        self.run_for(writer)
        self.assertTrue(all(large == running for large, running in seen), seen)
        self.assertEqual({large for large, _ in seen}, {True})
        self.assertFalse(writer.slot.running)

    def test_her_view_and_opinion_are_kept_when_they_change(self):
        replies = [("wary", "I do not trust Odo."), ("wary", "Odo still talks too much."),
                   ("fond", "Odo grew on me.")]
        requests = []

        def transport(url, headers, body, timeout):
            request = json.loads(body)
            words = request["messages"][-1]["content"]
            view, opinion = "unsure", ""
            if "Subject: Odo" in words:
                requests.append(words)
                view, opinion = replies[len(requests) - 1]
            return 200, json.dumps({"choices": [{"finish_reason": "stop", "message": {
                "content": json.dumps({"text": "I know this place and its people well. " * 3,
                                       "summary": "I know it.", "opinion": opinion,
                                       "view": view})}}]}).encode()

        writer = self.writer(transport=transport)
        for turn in range(3):
            self.found.rows[0]["text"] = f"Welcome to Fenton, stranger {turn}. " * 8
            self.now += journals.REWRITE_SECONDS
            self.run_for(writer, 12)
        page = self.pages()["person:odo"]
        self.assertEqual((page["view"], page["opinion"]), replies[2])
        # The same feeling in new words is no change of mind.
        self.assertEqual([(w["view"], w["opinion"]) for w in page["was"]], [replies[1]])
        self.assertNotIn("before", requests[0])
        self.assertIn(replies[0][1], requests[1])

    def test_a_known_name_is_known_however_it_is_quoted(self):
        for known in ("Odo sells Reeds. O'Malley fishes.", "Odo sells Reeds. O’Malley fishes."):
            for text in ("I met ‘Odo’ there.", "I met 'Odo' there.", "I think Odo’ll come.",
                         "I like the Reeds’ songs.", "I like old O’Malley.", "I like Odo's hat.",
                         "Honestly, I'm glad.", "I'm glad Odo came."):
                with self.subTest(text, known=known):
                    self.assertEqual(journals.grounded(text, known), (text, 0))
        self.assertEqual(journals.grounded("I'm no Mirabel.", "Odo"), ("", 1))

    def test_an_opinion_lost_to_the_check_leaves_the_one_before(self):
        texts = iter(["Odo is a bore, but I'm fond of him.", "He is no Mirabel."])

        def transport(url, headers, body, timeout):
            of_him = "Subject: Odo" in json.loads(body)["messages"][-1]["content"]
            return 200, json.dumps({"choices": [{"finish_reason": "stop", "message": {
                "content": json.dumps({"text": "I know this place and its people well. " * 3,
                                       "summary": "I know it.", "view": "fond",
                                       "opinion": next(texts) if of_him else ""})}}]}).encode()

        writer = self.writer(transport=transport)
        self.run_for(writer, 12)
        self.found.rows[0]["text"] = "Welcome to Fenton, stranger. " * 8
        self.now += journals.REWRITE_SECONDS
        self.run_for(writer, 12)
        self.assertEqual(self.pages()["person:odo"]["opinion"], "Odo is a bore, but I'm fond of him.")

    def test_the_slot_is_given_back_whatever_goes_wrong(self):
        writer = self.writer()
        with mock.patch("atrinik_bot.journals.build_request", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.run_for(writer, 12)
        self.assertFalse(writer.slot.running)

    def test_a_memory_from_before_opinions_is_kept(self):
        with sqlite3.connect(self.memory.path) as db:
            db.execute("DROP TABLE journals")
            db.execute("DROP TABLE diary")
            db.execute("""CREATE TABLE journals (
                server TEXT NOT NULL, account TEXT NOT NULL, character TEXT NOT NULL,
                key TEXT NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL, parent TEXT NOT NULL,
                view TEXT NOT NULL, summary TEXT NOT NULL, text TEXT NOT NULL,
                notes_hash TEXT NOT NULL, model TEXT NOT NULL, created_at REAL NOT NULL,
                updated_at REAL NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
                PRIMARY KEY (server, account, character, key))""")
            db.execute("INSERT INTO journals VALUES ('s','a','sera','person:odo','person','Odo','',"
                       "'kind','He sells.','He sells reeds.','h','m',1,2,1)")
        db.close()
        memory = BotMemory(self.memory.path, server="s", account="a")
        page, = memory.journals("Sera")
        self.assertEqual((page["text"], page["opinion"], page["was"]), ("He sells reeds.", "", []))
        self.assertEqual(memory.diary("Sera"), [])

    def test_an_opinion_names_nobody_she_does_not_know(self):
        one = journals.Subject("person:odo", "person", "Odo", lines=["Odo sells reeds."])
        page, _ = journals.validate(json.dumps({
            "text": "Odo sells reeds, and he sells them all day long.", "summary": "Odo.",
            "opinion": "I like him. He is no Mirabel, though.", "view": "fond"}), one)
        self.assertEqual((page["opinion"], page["view"]), ("I like him.", "fond"))

    def test_without_a_chat_model_the_interpreters_writes_every_page(self):
        self.run_for(self.writer(big_url="", big_model=""))
        self.assertEqual(len(self.pages()), 7)
        self.assertEqual({host for host, _ in self.asked}, {SMALL})

    def test_off_without_an_address_and_idle_without_a_character(self):
        off = journals.build("", model="", key_file=None, graph=graph(),
                             store=lambda: self.memory, character=lambda: "Sera")
        self.assertFalse(off.status()["active"])
        idle = self.writer(character=lambda: "")
        self.assertEqual(idle.step(), journals.IDLE_SECONDS)
        self.assertEqual(self.asked, [])

    def test_it_reads_her_real_memory(self):
        writer = self.writer()
        del writer.memories
        self.memory.record_knowledge("Sera", {
            "kind": knowledge.NPC, "source_key": "npc:/moss/town:Odo", "name": "Odo",
            "origin": "", "map": "/moss/town", "x": 1, "y": 1, "at": 5.0,
            "text_hash": "h", "text": "Welcome to Fenton, stranger. " * 8}, caps={})
        self.run_for(writer, 8)
        self.assertIn("person:odo", self.pages())
        self.assertIn("world:", self.pages())
        self.assertEqual(self.memory.journals("Someone"), [])

    def test_a_window_with_its_own_title_is_no_person(self):
        self.memory.record_knowledge("Sera", {
            "kind": knowledge.NPC, "source_key": "npc:/moss/bog:mending the raft",
            "name": "Mending the Raft", "origin": "live", "map": "/moss/bog", "x": 1, "y": 1,
            "at": 1.0, "text_hash": "h",
            "text": "You hand over the saw and mend the raft together. " * 4}, caps={})
        writer = self.writer(content=lambda: AuthoredContent(
            window_titles={"mending the raft"}))
        del writer.memories
        found = {one.key: one for one in journals.subjects(
            graph(), writer.memories(self.memory, "Sera"))}
        self.assertNotIn("person:mending the raft", found)
        self.assertTrue(any("scene at Black Bog (Mending the Raft)" in line
                            for one in found.values() for line in one.lines))

    def test_fights_are_counted_by_map_and_outcome(self):
        self.assertEqual(self.memory.fights_by_map("Sera"), {})
        self.assertIn("won", journals._fought(Counter({"fights": 4, "won": 4})))


if __name__ == "__main__":
    unittest.main()
