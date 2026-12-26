"""Her knowledge of the world: the gear examine that waits behind slow
commands, and (knowledge.py) what she learns from what she reads, hears and
looks at.

test_bot imports these cases, so the parallel runner (which loads only
test_bot) runs them too.
"""

from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import unittest
from unittest import mock
from pathlib import Path
from types import SimpleNamespace

from . import constants as c
from .model import GameState, Item
from .tasks import TaskStatus


class _ExamineClient:
    """Her inventory, the examines she sends and her clear count."""

    def __init__(self):
        self.state = GameState(player_tag=1)
        self.state.stats["level"] = 60
        self.faces = {}
        self.recorded = []
        self.sent = []
        self.clears_sent = 0
        for tag, name, item_type, worn in (
                (11, "meteoric steel chausses +2", c.TYPE_PANTS, True),
                (12, "steel scimitar +4", c.TYPE_WEAPON, True)):
            self.state.place_item(Item(tag, item_type=item_type, name=name, quality=80,
                                       condition=100,
                                       flags=c.ITEM_APPLIED if worn else 0), 1)

    async def examine(self, tag):
        self.sent.append(tag)

    def record_action(self, kind, detail):
        self.recorded.append((kind, detail))

    def say(self, text):
        self.state.add_message(c.CHAT_TYPE_GAME, "ffffff", text)


class SlowExamineTests(unittest.TestCase):
    """At her 0.10 speed floor the server runs one buffered command every
    1.25 s (socket/server.c), so an examine sent behind a loot answers late;
    a clear drops it (live: 193 "got no answer" in two days)."""

    def setUp(self):
        from .equipment import GearExaminer
        from .tasks import InventoryPolicy, carried_gear_score
        self.client = _ExamineClient()
        self.now = [100.0]
        self.examiner = GearExaminer(clock=lambda: self.now[0])
        self.policy = InventoryPolicy()
        self.score = carried_gear_score(self.client, self.policy)

    def tick(self):
        return asyncio.run(self.examiner.tick(self.client, self.policy, self.score))

    def test_a_late_answer_is_still_read(self):
        from .equipment import GearExaminer, item_effective_stats
        self.assertTrue(self.tick())
        first = self.client.sent[0]
        item = self.client.state.items[first]
        self.now[0] += GearExaminer.ANSWER_TIMEOUT + 1
        self.assertTrue(self.examiner.read_answer(self.client))
        self.assertEqual(item.extra["gear_examine_attempts"], 1)
        self.assertIn(first, self.examiner.late)
        # The next item is asked meanwhile, never the late one again.
        self.now[0] += GearExaminer.SPACING
        self.assertTrue(self.tick())
        self.assertNotEqual(self.client.sent[-1], first)
        second = self.client.sent[-1]
        # The first answer comes 11 s after it was sent: it is read.
        self.now[0] += 3
        self.client.say(f"That is {item.name} (worn) (ac+5) (Protections: slash +10%)")
        self.tick()
        self.assertIn("gear_examine", item.extra)
        self.assertNotIn("gear_examine_attempts", item.extra)
        self.assertEqual(item_effective_stats(self.client, item).source, "examine")
        self.assertNotIn(first, self.examiner.late)
        # The pending examine of the second item still waits for its own.
        self.assertEqual(self.examiner.pending[0], second)

    def test_a_late_answer_is_no_longer_read_after_the_window(self):
        from .equipment import GearExaminer
        self.tick()
        first = self.client.sent[0]
        self.now[0] += GearExaminer.ANSWER_TIMEOUT + 1
        self.examiner.read_answer(self.client)
        self.now[0] += GearExaminer.LATE_WINDOW + 1
        self.examiner.read_late(self.client)
        self.assertNotIn(first, self.examiner.late)

    def test_an_examine_a_clear_dropped_costs_no_attempt(self):
        from .equipment import GearExaminer
        self.tick()
        first = self.client.sent[0]
        item = self.client.state.items[first]
        # A walk preempted by a loot: S_CLEAR empties her command buffer.
        self.client.clears_sent += 1
        self.now[0] += GearExaminer.ANSWER_TIMEOUT + 1
        self.examiner.read_answer(self.client)
        self.assertNotIn("gear_examine_attempts", item.extra)
        self.assertNotIn(first, self.examiner.late)
        # Asked again, but not at once: clears come often in a fight.
        self.assertEqual(item.extra["gear_examine_retry_at"],
                         self.now[0] + GearExaminer.CLEARED_RETRY)
        self.assertTrue(GearExaminer.wanted(item, self.policy))

    def test_clear_drops_in_a_row_count_as_one_attempt(self):
        from .equipment import GearExaminer
        self.tick()
        first = self.client.sent[0]
        item = self.client.state.items[first]
        for drop in range(GearExaminer.MAX_CLEARED):
            self.examiner.pending = (first, item.name, len(self.client.state.messages),
                                     self.now[0])
            self.examiner.pending_clears = self.client.clears_sent
            self.client.clears_sent += 1
            self.now[0] += GearExaminer.ANSWER_TIMEOUT + 1
            self.examiner.read_answer(self.client)
        self.assertEqual(item.extra["gear_examine_attempts"], 1)
        self.assertNotIn("gear_examine_cleared", item.extra)

    def test_a_late_entry_that_never_settles_is_dropped(self):
        from .equipment import GearExaminer
        self.tick()
        first = self.client.sent[0]
        self.now[0] += GearExaminer.ANSWER_TIMEOUT + 1
        self.examiner.read_answer(self.client)
        # A container whose "It contains" line never comes: no verdict.
        self.examiner._find_answer = lambda *args, **kwargs: None
        self.examiner.read_late(self.client)
        self.assertIn(first, self.examiner.late)
        self.now[0] += GearExaminer.LATE_WINDOW + 1
        self.examiner.read_late(self.client)
        self.assertNotIn(first, self.examiner.late)

    def test_the_client_counts_its_clears(self):
        from .client import AtrinikClient, ClientConfig

        class Writer:
            def __init__(self):
                self.data = []

            def write(self, data):
                self.data.append(data)

            async def drain(self):
                return None

        client = AtrinikClient(ClientConfig())
        client.writer = Writer()
        asyncio.run(client.clear_actions())
        self.assertEqual(client.clears_sent, 1)


class _KnowledgeClient:
    """Her state, her memory and her private terms."""

    def __init__(self, directory: str, terms=("secret-account",)):
        from .memory import BotMemory
        from .observations import AuthoredContent
        self.state = GameState(player_tag=1)
        self.state.player_name = "Sera"
        self.state.map.path = "/town/square"
        self.state.map.world_x, self.state.map.world_y = 4, 5
        self._memory_character = "Sera"
        self.memory = BotMemory(Path(directory) / "memory.sqlite3", server="s", account="a")
        self.terms = list(terms)
        self.observations = None
        self.authored_content = AuthoredContent()
        self.learned = []

    def _memory_store(self):
        return self.memory

    def feedback_private_terms(self):
        return self.terms

    def knowledge_learned(self, entry, row_id):
        self.learned.append((entry.kind, row_id))


class KnowledgeCaptureTests(unittest.TestCase):
    """What she reads, hears and looks at is kept privately (knowledge.py)."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.client = _KnowledgeClient(directory.name)

    def rows(self, kind=""):
        return self.client.memory.knowledge("Sera", kinds=(kind,) if kind else ())

    def test_dialogue_is_kept_once_with_place_and_count(self):
        from . import knowledge
        text = "[b]Welcome[/b], Sera! The old mill to the north hides a [a=:x]cellar[/a]."
        self.assertIsNotNone(knowledge.capture_dialogue(self.client, "Miller Tom", text))
        self.assertIsNone(knowledge.capture_dialogue(self.client, "Miller Tom", text))
        (row,) = self.rows("npc")
        self.assertEqual((row["name"], row["map"], row["x"], row["y"], row["seen"]),
                         ("Miller Tom", "/town/square", 4, 5, 2))
        self.assertEqual(row["text"], "Welcome, {activator.name}! The old mill to the "
                                      "north hides a cellar.")
        self.assertEqual(self.client.learned, [("npc", row["id"])])

    def test_a_private_term_is_never_kept(self):
        from . import knowledge
        from .controls import PLACEHOLDER
        knowledge.capture_dialogue(
            self.client, "Banker", "Account secret-account holds 200 gold coins.")
        (row,) = self.rows("npc")
        self.assertNotIn("secret-account", row["text"])
        self.assertIn(PLACEHOLDER, row["text"])

    def test_another_players_name_keeps_nothing(self):
        from . import knowledge
        from .observations import ObservationRecorder
        recorder = ObservationRecorder(lambda: self.client.authored_content)
        recorder.player_names["kitty"] = 0.0
        self.client.observations = recorder
        self.assertIsNone(knowledge.capture_dialogue(
            self.client, "Herald", "Kitty was the last to slay the dragon here."))
        self.assertIsNotNone(knowledge.capture_dialogue(
            self.client, "Herald", "Nobody has slain the dragon of the hills yet."))

    def test_books_kept_by_origin(self):
        from . import knowledge
        from .observations import text_hash
        authored = "The river spirit guards the ford by night and sleeps by day."
        self.client.authored_content.texts.add(text_hash(authored))
        self.client.authored_content.book_titles[text_hash(authored)] = {"River Lore"}
        knowledge.capture_book(self.client, b"[book]Retitled[/book]" + authored.encode() + b"\0")
        bestiary = ("[title]Bestiary[/title]\nHerein are detailed creatures found in the "
                    "world around.\n\n[title]ogre[/title]\nA big brute.")
        knowledge.capture_book(self.client, b"[book]paper tome[/book]" + bestiary.encode())
        # A player's unsigned writing, and a signed book: never kept.
        knowledge.capture_book(self.client, b"[book]note[/book]Meet me at the docks later.")
        knowledge.capture_book(self.client, b"[book]River Lore[/book]" + authored.encode()
                               + b"\0Kitty\0" + b"2026")
        rows = {row["origin"]: row for row in self.rows("book")}
        self.assertEqual(set(rows), {"authored", "generated"})
        self.assertEqual(rows["authored"]["name"], "River Lore")
        self.assertTrue(rows["generated"]["text"].startswith("Bestiary\nHerein are detailed"))

    def test_a_painting_is_kept_once_identified(self):
        from . import knowledge
        knowledge.capture_painting(self.client, b"paintings/wolf.jpg\0painting\0[i][b]<You "
                                   b"are unable to decipher the strange runes inscribed upon "
                                   b"the frame of the painting...>[/b][/i]\0")
        self.assertEqual(self.rows(), [])
        knowledge.capture_painting(self.client, b"paintings/wolf.jpg\0painting of the Wolf\0"
                                   b"The white wolf roams the far reaches of the cold North."
                                   b"\n[font=pecita]A. Painter[/font]\0")
        (row,) = self.rows("painting")
        self.assertEqual((row["source_key"], row["name"]),
                         ("painting:paintings/wolf.jpg", "painting of the Wolf"))
        self.assertIn("cold North", row["text"])

    def test_signs_and_item_stories_come_from_kept_observations(self):
        from . import knowledge
        knowledge.capture_observation(self.client, {
            "source_kind": "sign", "source_key": "sign:/town/square:3,3",
            "source_name": "sign", "text": "Beware: the bridge east is out.",
            "map": "/town/square", "x": 3, "y": 3, "at": 1.0})
        knowledge.capture_observation(self.client, {
            "source_kind": "examine", "source_key": "examine:old sword",
            "source_name": "old sword",
            "text": "That is old sword\nThe object has a story:\nForged for the first "
                    "king of the valley.", "map": "/town/square", "x": 4, "y": 5, "at": 2.0})
        # An examine without a story teaches nothing new.
        knowledge.capture_observation(self.client, {
            "source_kind": "examine", "source_key": "examine:rope", "source_name": "rope",
            "text": "That is rope\nIt weighs 1.0 kg.", "map": "", "at": 3.0})
        self.assertEqual({row["kind"]: row["text"] for row in self.rows()},
                         {"sign": "Beware: the bridge east is out.",
                          "item": "Forged for the first king of the valley."})

    def test_only_what_stands_there_belongs_to_the_map_she_met_it_on(self):
        from . import knowledge
        content = self.client.authored_content
        content.item_maps = {"moss gate key": {"/moss/vault"}, "tin key": {"/moss/a", "/moss/b"},
                             "ring": {"/moss/vault"}}
        content.stock = {"ring"}
        for kind in ("npc", "sign", "magic_mouth", "door", "gate", "lever", "system"):
            self.assertEqual(knowledge.home(kind, "x", "/town/square", content), "/town/square", kind)
        for kind in ("book", "scroll", "painting", "item", "examine", "quest", "", "place"):
            self.assertEqual(knowledge.home(kind, "x", "/town/square", content), "", kind)
        # Only a key or special drop the content puts on one map has a home,
        # wherever she examined it; a stock name or two maps give none.
        for kind in ("item", "examine"):
            self.assertEqual(knowledge.home(kind, "Moss Gate Key", "/town/square", content),
                             "/moss/vault")
            self.assertEqual(knowledge.home(kind, "tin key", "/town/square", content), "")
            self.assertEqual(knowledge.home(kind, "ring", "/town/square", content), "")
            self.assertEqual(knowledge.home(kind, "moss gate key", "/town/square", None), "")
        read = {"kind": "book", "name": "Moss Lore", "map": "/town/square", "x": 4, "y": 5}
        self.assertEqual(knowledge.placed([read], content),
                         [{**read, "map": "", "x": None, "y": None,
                           "read_on": {"map": "/town/square", "x": 4, "y": 5}}])
        # Examined where it comes from, or never on a map: as it is.
        for row in ({**read, "kind": "item", "name": "moss gate key", "map": "/moss/vault"},
                    {"kind": "digest", "name": "Journal", "map": ""}):
            self.assertEqual(knowledge.placed([row], content), [row])

    def test_a_lead_and_a_fact_belong_where_their_source_does(self):
        from . import knowledge
        memory, content = self.client.memory, self.client.authored_content
        for kind, name, text in (("npc", "Miller Tom", "Seek the old mill by the river."),
                                 ("book", "Moss Lore", "Seek the moss vault under the hill.")):
            row_id = knowledge.store(self.client, knowledge.Entry(
                kind, f"{kind}:1", name, "live", text, map="/town/square", x=4, y=5, at=1.0))
            memory.record_lead("Sera", {"kind": "place", "subject": name, "map": "/town/square",
                                        "knowledge_id": row_id, "at": 1.0}, cap=10)
        # A lead whose text is no longer kept: nothing says where it belongs.
        memory.record_lead("Sera", {"kind": "item", "subject": "orphan", "map": "/town/square",
                                    "knowledge_id": 999, "at": 1.0}, cap=10)
        raw = memory.leads("Sera")
        # What is stored stays: a row kept before this rule follows it too.
        self.assertEqual({lead["map"] for lead in raw}, {"/town/square"})
        leads = {lead["subject"]: lead for lead in knowledge.placed(raw, content)}
        self.assertEqual({name: (lead["map"], (lead.get("read_on") or {}).get("map"))
                          for name, lead in leads.items()},
                         {"Miller Tom": ("/town/square", None), "Moss Lore": ("", "/town/square"),
                          "orphan": ("", "/town/square")})
        self.assertEqual([lead["subject"] for lead in memory.leads("Sera", status="open", limit=1)],
                         [raw[0]["subject"]])
        self.assertEqual(memory.leads("Sera", status="visited"), [])
        facts = [{"kind": "tile-property", "map": "/town/square", "source_kind": kind,
                  "source_name": ""} for kind in ("system", "book", None)]
        self.assertEqual([fact["map"] for fact in knowledge.placed(facts, content)],
                         ["/town/square", "", ""])

    def test_the_content_says_which_keys_and_special_drops_have_a_home(self):
        from .observations import AuthoredContent
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "arch").mkdir()
            (root / "maps" / "moss").mkdir(parents=True)
            (root / "arch" / "all.arc").write_text(
                "Object key\ntype 21\nname key\nend\nObject ring\ntype 70\nname ring\nend\n"
                "Object ogre\ntype 80\nname ogre\nend\nObject book\ntype 8\nname book\nend\n"
                "Object vault_key\ntype 21\nname Vault Key\nend\nObject staff\ntype 79\nend\n"
                "Object pouch\ntype 122\nend\n"
                "Object quest_container\ntype 120\nend\nObject event_obj\ntype 118\nend\n"
                "Object worn_key\ntype 21\nname worn key\nend\n")
            (root / "arch" / "all.trs").write_text(
                "treasure ogre_drops\n  arch worn_key\n  chance 5\nend\n")
            head = "arch map\nname Moss\nend\n"
            (root / "maps" / "moss" / "vault").write_text(
                head + "arch ogre\nx 1\ny 1\narch ring\nname ring of Moss\nend\nend\n"
                "arch key\nname Moss Gate Key\nx 2\ny 2\nend\narch key\nx 3\ny 3\nend\n"
                "arch ring\nname ogre\nx 3\ny 3\nend\n"
                "arch key\nname tin key\nx 4\ny 4\nend\n"
                # A key and a quest's item under their archetypes' names.
                "arch vault_key\nx 5\ny 5\nend\narch ogre\nx 6\ny 6\narch quest_container\n"
                "arch pouch\narch staff\nend\nend\nend\nend\n"
                # What a script sells, and a key a treasure list drops too.
                "arch ogre\nx 7\ny 7\narch event_obj\narch ring\nname moss charm\nend\nend\nend\n"
                "arch worn_key\nx 8\ny 8\nend\narch book\nname Moss Lore\nx 5\ny 5\nend\n")
            (root / "maps" / "moss" / "hut").write_text(
                head + "arch key\nname tin key\nx 1\ny 1\nend\narch key\nx 2\ny 2\nend\n")
            content = AuthoredContent.scan(root)
        for name in ("moss gate key", "ring of moss", "vault key", "staff"):
            self.assertEqual(content.item_home(name), "/moss/vault", name)
        for name in ("key", "ring", "ogre", "tin key", "moss lore", "moss charm",
                     "worn key", "unheard of", ""):
            self.assertEqual(content.item_home(name), "", name)

    def test_the_content_says_which_windows_show_no_speaker(self):
        from . import knowledge
        from .observations import AuthoredContent
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "arch").mkdir()
            (root / "arch" / "all.arc").write_text("")
            (root / "maps").mkdir()
            (root / "maps" / "raft.xml").write_text(
                '<interfaces><interface npc="Odo"><dialog name="hello"/>\n'
                '<dialog icon="player" name="go" title="Mending &amp; Rowing"/></interface>\n'
                '<interface npc="Ada"><dialog name="x" title="Odo"/></interface></interfaces>')
            (root / "maps" / "hatch.py").write_text(
                'inf.set_title("Old Hatch")\ninf.set_title(npc.name)\n')
            content = AuthoredContent.scan(root)
        self.assertEqual(content.window_titles, {"mending & rowing", "old hatch"})
        rows = [{"kind": kind, "name": name} for kind, name in (
            ("npc", "Mending & Rowing"), ("npc", "Odo"), ("sign", "Old Hatch"))]
        self.assertEqual([row["kind"] for row in knowledge.told(rows, content)],
                         ["scene", "npc", "sign"])
        self.assertEqual(knowledge.told(rows, None), rows)

    def test_each_kind_is_kept_to_its_cap(self):
        from . import knowledge
        from unittest.mock import patch
        with patch.dict(knowledge.CAPS, {knowledge.SIGN: 3}):
            for number in range(60):
                knowledge.store(self.client, knowledge.Entry(
                    knowledge.SIGN, f"sign:{number}", "sign", "authored",
                    f"Sign number {number} says hello.", at=float(number + 1)))
            knowledge.store(self.client, knowledge.Entry(
                knowledge.NPC, "npc:x", "Tom", "live", "Hello there traveller.", at=99.0))
            # Pruned every 50 new rows: after the 50th, 3 signs; 10 more since.
            self.assertLessEqual(len(self.rows("sign")), 13)
            self.assertEqual(len(self.rows("npc")), 1)
            newest = self.rows("sign")[0]["source_key"]
            self.assertEqual(newest, "sign:59")

    def test_world_knowledge_is_embedded_as_lore_but_not_twice(self):
        from . import knowledge
        from .embeddings import LORE, lore_docs
        knowledge.store(self.client, knowledge.Entry(
            knowledge.BOOK, "book:a", "River Lore", "authored", "An authored book text."))
        knowledge.store(self.client, knowledge.Entry(
            knowledge.BOOK, "book:b", "paper tome", "generated", "Bestiary of the hills."))
        knowledge.store(self.client, knowledge.Entry(
            knowledge.PAINTING, "painting:p", "painting", "live", "A waterfall at sunset."))
        knowledge.store(self.client, knowledge.Entry(
            knowledge.NPC, "npc:t", "Tom", "live", "Hello there traveller."))
        docs = lore_docs(self.client.memory, "Sera")
        self.assertEqual({doc.meta["source"] for doc in docs}, {"book", "painting"})
        self.assertTrue(all(doc.kind == LORE for doc in docs))
        self.assertEqual(len(docs), 2)

    def test_the_client_keeps_paintings_books_and_dialogue(self):
        from unittest.mock import patch
        from .client import AtrinikClient, ClientConfig
        client = AtrinikClient(ClientConfig())
        client.state.phase = "playing"
        calls = []
        with patch("atrinik_bot.knowledge.capture_painting",
                   lambda c_, raw: calls.append(("painting", raw))), \
                patch("atrinik_bot.knowledge.capture_book",
                      lambda c_, raw: calls.append(("book", raw))):
            asyncio.run(client._dispatch(c.C_PAINTING, b"p.jpg\0painting\0Text here.\0"))
            asyncio.run(client._dispatch(c.C_BOOK, b"[book]T[/book]Body"))
        self.assertEqual([kind for kind, _ in calls], ["painting", "book"])

    def test_nothing_that_drafts_or_files_feedback_reads_it(self):
        # Dialogue and books hold quest solutions: the public feedback path
        # must never read her world knowledge.
        import pathlib
        here = pathlib.Path(__file__).parent
        for name in ("feedback.py", "feedback_filer.py", "feedback_producers.py",
                     "lock_clarity.py"):
            source = (here / name).read_text()
            self.assertNotIn("knowledge_leads", source, name)
            self.assertNotIn(".knowledge(", source, name)
            self.assertNotIn("from . import knowledge", source, name)
            self.assertNotIn("journals", source, name)
            self.assertNotIn("diary", source, name)


def _completion(content, finish="stop"):
    import json
    return json.dumps({"choices": [{"finish_reason": finish,
                                    "message": {"role": "assistant",
                                                "content": content}}]}).encode()


class LeadReaderTests(unittest.TestCase):
    """A local model reads each new text once, paced, off the loop (leads.py)."""

    def setUp(self):
        from . import knowledge, leads, local_model
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.client = _KnowledgeClient(directory.name)
        self.now = [1_000_000.0]
        self.sent = []
        self.replies = []

        def transport(url, headers, body, timeout):
            import json
            self.sent.append((url, json.loads(body)))
            return self.replies.pop(0)

        self.reader = leads.LeadReader(
            "http://models.lab:11434/v1", model="medium", store=lambda: self.client.memory,
            character=lambda: "Sera", transport=transport, clock=lambda: self.now[0],
            gate=local_model.BackgroundGate(clock=lambda: self.now[0]))
        knowledge.store(self.client, knowledge.Entry(
            knowledge.NPC, "npc:mill", "Miller Tom", "live",
            "The old mill to the north hides a cellar full of rats. Bring me "
            "a rat tail and I will pay you.", at=self.now[0]))

    def answer(self, data):
        import json
        self.replies.append((200, _completion(json.dumps(data))))

    def test_a_text_is_read_once_into_a_summary_and_checked_leads(self):
        self.answer({"summary": "The miller wants rat tails from his cellar.", "leads": [
            {"kind": "quest", "subject": "rat tail"},
            {"kind": "place", "subject": "old mill"},
            # Not in the text, and not a kind: discarded.
            {"kind": "place", "subject": "Dragon Peak"},
            {"kind": "treasure", "subject": "cellar"}]})
        self.assertEqual(self.reader.step(), self.reader.pace)
        url, request = self.sent[0]
        self.assertTrue(url.endswith("/v1/chat/completions"))
        self.assertEqual(request["model"], "medium")
        self.assertNotIn("think", request)
        self.assertIn("Miller Tom", request["messages"][1]["content"])
        # The detail is the text's own sentence, never the model's words.
        leads = {(lead["kind"], lead["subject"], lead["detail"])
                 for lead in self.client.memory.leads("Sera")}
        self.assertEqual(leads, {
            ("quest", "rat tail", "Bring me a rat tail and I will pay you."),
            ("place", "old mill", "The old mill to the north hides a cellar full of rats.")})
        (row,) = self.client.memory.knowledge("Sera")
        self.assertEqual(row["summary"], "The miller wants rat tails from his cellar.")
        self.assertEqual(self.reader.status()["discarded"], 2)
        # Paced: nothing more is sent before PACE_SECONDS, and the row is
        # never read again.
        self.assertGreater(self.reader.step(), 0)
        self.now[0] += self.reader.pace
        self.reader.step()
        self.assertEqual(len(self.sent), 1)

    def kept(self, text, *subjects, kind="item", name=""):
        """The leads validate keeps of these subjects, subject to detail."""
        import json
        from . import leads
        _, found, _ = leads.validate(json.dumps({"summary": "s", "leads": [
            {"kind": kind, "subject": subject} for subject in subjects]}),
            {"name": name, "text": text})
        return {lead["subject"]: lead["detail"] for lead in found}

    def test_a_lead_names_something_the_text_says_something_about(self):
        text = ("Welcome to Fernhollow, traveller. I need help! The hidden cave "
                "behind the waterfall is full of silver. Fetching a lantern costs "
                "30 silver coins these days. It is this place that I fear.")
        self.assertEqual(self.kept(
            text, "hidden cave", "I need help!", "30 silver coins", "this place", "It",
            "The hidden cave behind the waterfall is full of silver", kind="place"),
            {"hidden cave": "The hidden cave behind the waterfall is full of silver."})
        # A bare name says nothing more; a title borrows the next sentence.
        self.assertEqual(self.kept("In Memoriam Old Fern.", "Old Fern"), {})
        self.assertEqual(
            self.kept('<t t="The Moon Pearl">\nA pearl that\nglows in the dark. More.',
                      "Moon Pearl"),
            {"Moon Pearl": "The Moon Pearl. A pearl that glows in the dark."})
        # A whole short sentence borrows nothing.
        self.assertEqual(self.kept("Thank you. The cave is far from here.",
                                   "Thank you.", "Thank you"), {})
        # Punctuation around a name is no sentence, nor is an abbreviation.
        self.assertEqual(list(self.kept(
            "They say the cave of St. Moss is hidden under the hill.", "cave of St. Moss.")),
            ["cave of St. Moss"])
        # Whole words, and the first sentence that says something.
        self.assertEqual(self.kept(
            "She wore a cloak. Welcome to Fernhollow, friend. The mines of Fernhollow "
            "hold silver ore. An oak guards the door there.", "Fernhollow", "oak"),
            {"Fernhollow": "The mines of Fernhollow hold silver ore.",
             "oak": "An oak guards the door there."})
        # A verse is one long sentence: the part that names the subject.
        (detail,) = self.kept("la la moss and fern " * 40 + "in the hidden grotto it sleeps "
                              + "la la moss and fern " * 40, "hidden grotto").values()
        self.assertIn("hidden grotto", detail)
        self.assertLessEqual(len(detail), 300)
        (detail,) = self.kept("la la moss and fern " * 40 + "in the hidden grotto",
                              "hidden grotto").values()
        self.assertTrue(detail.endswith("hidden grotto"), detail)
        # In the source's name only: the text says nothing of it.
        self.assertEqual(self.kept("Ships leave at dawn for the far isles.", "Fernhollow",
                                   name="To Fernhollow"), {})

    def test_lists_and_shop_lines_hold_no_leads(self):
        for text, subject in (
                ("Bestiary\nHerein are detailed creatures found in the world around.\n"
                 "fern beetle\n(air breathing) (very slow movement) (infravision)", "fern beetle"),
                ("Path of Moss\nHerein are detailed the names of incantations belonging to "
                 "the path of Moss:\ngreen thumb,\nwall of moss", "wall of moss"),
                ("You pay 3 silver coins.\ntwo scrolls of moss (lvl 2)\n"
                 "Pleasure doing business with you!", "scrolls of moss"),
                ("Splendid choice!\nscroll of moss for sale\n"
                 "How many do you want to purchase?", "scroll of moss"),
                ("Welcome, dear customer!\nI can offer you the following.", "dear customer"),
                ("Are you here to buy one of my moss charms? I can offer you the "
                 "following spells.", "moss charms"),
                ("Lift Moss will cost you 30 silver coins. Is that okay?", "Lift Moss"),
                ("I would be interested in the following items.\nmoss cap, fern belt and "
                 "old boots", "moss cap")):
            with self.subTest(text=text[:20]):
                self.assertEqual(self.kept(text, subject), {})
        # An NPC who only mentions a list, or paying, is no shop.
        for text in ("If you pay the ferryman, he shows you the moss cave.",
                     "You pay the ferryman, and he shows you the moss cave.",
                     "The ferryman will cost you dearly, but he knows the moss cave."):
            self.assertEqual(list(self.kept(text, "moss cave", kind="place")), ["moss cave"])

    def test_an_artifact_lead_is_what_wearing_it_raises(self):
        text = ("Magical Cap\nHerein are detailed some artifacts...\n"
                "moss cap of wit\nIt is a rare item with a value of 2 silver coins.\n"
                "Properties of this artifact include: \n(Int+1) (item power+1)\n"
                "moss cap of gloom\nIt is an unusual item with a value of 5 copper coins.\n"
                "Properties of this artifact include: \n(Int-1) (Pow-1) (item power+1)")
        self.assertEqual(self.kept(text, "moss cap of wit", "moss cap of gloom", "Magical Cap"),
                         {"moss cap of wit": "(Int+1) (item power+1)"})
        # The server puts the material first; a good flag counts, hunger
        # and delay do not.
        for properties, worth in (
                ("(lifesaving) (item power+3)", True), ("(Attuned: Moss) (item power+1)", True),
                ("(makes invisible) (item power+5)", True),
                ("(hunger+2) (Int-1)", False), ("(delay+2.0s) (wc-3)", False),
                ("", False)):
            text = ("Herein is detailed an artifact...\nsilver ring of Moss\nIt is a rare "
                    "item with a value of 2 silver coins.\n" + (
                        "Properties of this artifact include:\n" + properties
                        if properties else ""))
            with self.subTest(properties=properties):
                self.assertEqual(self.kept(text, "Moss", "of Moss", "the ring of Moss"),
                                 {"the ring of Moss": properties} if worth else {})

    def test_reading_again_replaces_the_older_prompts_leads(self):
        memory = self.client.memory
        (row,) = memory.knowledge("Sera")
        memory.mark_knowledge_read("Sera", [row["id"]], "leads/medium/l1", summary="Old.")
        for subject, status in (("pay you", "open"), ("Miller Tom", "unresolved"),
                                ("cellar", "visited"), ("old mill", "open")):
            lead, _ = memory.record_lead("Sera", {
                "kind": "place", "subject": subject, "knowledge_id": row["id"],
                "model": "leads/medium/l1"}, cap=10)
            memory.set_lead_status("Sera", lead, status)
        memory.record_lead("Sera", {"kind": "place", "subject": "elsewhere",
                                    "knowledge_id": row["id"] + 1,
                                    "model": "leads/medium/l1"}, cap=10)
        # An answer that cannot be read takes nothing away.
        self.replies.append((200, _completion("no JSON")))
        self.reader.step()
        self.assertEqual(len(memory.leads("Sera")), 5)
        (row,) = memory.knowledge("Sera")
        self.assertEqual((row["summary"], row["read_by"]), ("Old.", self.reader.tag))
        memory.mark_knowledge_read("Sera", [row["id"]], "leads/medium/l1")
        self.now[0] += self.reader.pace
        self.answer({"summary": "New.", "leads": [{"kind": "place", "subject": "old mill"}]})
        self.reader.step()
        self.assertEqual({(lead["subject"], lead["status"]) for lead in memory.leads("Sera")},
                         {("old mill", "open"), ("cellar", "visited"), ("elsewhere", "open")})

    def test_reasoning_only_answers_the_text_with_nothing(self):
        self.replies.append((200, _completion("", finish="length")))
        self.reader.step()
        (row,) = self.client.memory.knowledge("Sera")
        self.assertEqual(row["read_by"], self.reader.tag)
        self.assertEqual(self.reader.status()["no_answer"], 1)

    def test_requests_leave_room_for_long_reasoning(self):
        """The medium model always reasons, often for thousands of tokens
        (local_model.BACKGROUND_MAX_TOKENS): leads and lessons ask with
        that budget, within its 16k context, and not greedily."""
        from . import danger, leads, local_model
        self.answer({"summary": "A miller.", "leads": []})
        self.reader.step()
        request = self.sent[0][1]
        self.assertEqual(request["max_tokens"], local_model.BACKGROUND_MAX_TOKENS)
        self.assertEqual(request["temperature"], local_model.BACKGROUND_TEMPERATURE)
        self.assertGreater(request["temperature"], 0)
        self.assertEqual(self.reader.timeout, local_model.BACKGROUND_TIMEOUT)
        # Room in the 16k context for the longest input (digit-dense notes
        # run about two characters a token) and the system prompt.
        for module in (leads, danger):
            self.assertLess(module.MAX_TOKENS + (module.INPUT_CHARACTERS
                                                 + len(module.SYSTEM_PROMPT)) // 2, 16384)
        lesson = danger.build_request("medium", [{"kind": "wolf", "hp": 50}])
        self.assertEqual(lesson["max_tokens"], local_model.BACKGROUND_MAX_TOKENS)
        self.assertEqual(lesson["temperature"], local_model.BACKGROUND_TEMPERATURE)
        self.assertNotIn("think", lesson)

    def test_a_slow_answer_spaces_the_next_request(self):
        """After a request that took long the next waits twice as long, so
        the reader holds the model's node at most about a third of the time."""
        from . import knowledge, local_model
        import json

        def slow(url, headers, body, timeout):
            self.sent.append((url, json.loads(body)))
            self.now[0] += 90.0
            return 200, _completion(json.dumps({"summary": "A miller.", "leads": []}))

        self.reader.transport = slow
        knowledge.store(self.client, knowledge.Entry(
            knowledge.SIGN, "sign:mill", "a sign", "live",
            "The mill is closed until the rats are gone from its cellar.", at=self.now[0]))
        wait = self.reader.step()
        self.assertEqual(wait, local_model.background_wait(self.reader.pace, 90.0))
        self.assertEqual(wait, 180.0)
        self.now[0] += 179.0
        self.reader.step()
        self.assertEqual(len(self.sent), 1)
        self.now[0] += 1.0
        self.reader.step()
        self.assertEqual(len(self.sent), 2)

    def test_the_lead_reader_takes_the_shared_gate(self):
        """While the lesson reader's request holds the medium node, no lead
        request goes; after it, twice its length passes first; an
        unexpected failure still frees the node."""
        from . import local_model
        gate = self.reader.gate
        self.assertEqual(gate.acquire(), 0.0)              # the lessons'
        self.assertEqual(self.reader.step(), local_model.BACKGROUND_BUSY_SECONDS)
        self.assertEqual(self.sent, [])
        self.now[0] += 60.0
        gate.release()
        self.assertEqual(self.reader.step(), 120.0)
        self.assertEqual(self.sent, [])
        self.now[0] += 120.0

        def broken(url, headers, body, timeout):
            self.sent.append(url)
            raise RuntimeError("bug")

        self.reader.transport = broken
        with self.assertRaises(RuntimeError):
            self.reader.step()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(gate.acquire(), 0.0)
        gate.release()

    def test_the_node_is_free_before_any_write(self):
        """The gate is released when the request is answered, before the
        database writes (on an answer and on no answer)."""
        from . import knowledge
        memory, gate, free = self.client.memory, self.reader.gate, []

        def checked(name):
            write = getattr(memory, name)

            def wrapper(*args, **kwargs):
                free.append(gate._busy_since is None)
                return write(*args, **kwargs)
            return wrapper

        for name in ("mark_knowledge_read", "record_lead", "drop_stale_leads"):
            setattr(memory, name, checked(name))
        self.answer({"summary": "A miller.", "leads": [
            {"kind": "quest", "subject": "rat tail", "detail": ""}]})
        self.reader.step()
        knowledge.store(self.client, knowledge.Entry(
            knowledge.SIGN, "sign:mill", "a sign", "live",
            "The mill is closed until the rats are gone from its cellar.", at=self.now[0]))
        self.now[0] += self.reader.pace
        self.replies.append((200, _completion("", finish="length")))
        self.reader.step()
        self.assertEqual(self.reader.status()["no_answer"], 1)
        self.assertEqual(free, [True] * 4)

    def test_an_endpoint_error_backs_off_and_keeps_the_text_unread(self):
        from . import leads
        self.replies.append((503, b"busy"))
        self.assertEqual(self.reader.step(), self.reader.pace)
        self.assertEqual(self.reader.backoff_until, self.now[0] + leads.BACKOFF_START)
        (row,) = self.client.memory.knowledge("Sera")
        self.assertEqual(row["read_by"], "")

    def test_offer_is_only_a_wake(self):
        self.reader.offer(1)
        self.assertEqual(self.sent, [])


INTERFACE_XML = """<?xml version="1.0" encoding="UTF-8"?>
<interfaces>
  <interface npc="Old Tom">
    <dialog name="hello">
      <message>Welcome to the mill, {activator.name}.</message>
      <response message="The mill?" destination="mill"/>
      <response message="Any work?" destination="work"/>
      <response message="Goodbye." action="close"/>
    </dialog>
    <dialog name="mill">
      <message>The old mill grinds the valley's grain.</message>
      <response message="Back" destination="hello"/>
    </dialog>
    <dialog name="work">
      <message>Clear my cellar of rats.</message>
      <action start="rats"/>
    </dialog>
  </interface>
</interfaces>
"""


class _Graph:
    def __init__(self, map_root, npcs, nodes=None):
        self.map_root = map_root
        self.dialogue_npcs = npcs
        self.nodes = nodes or {}


def _place(name, *ways, difficulty=1):
    edges = [type("Edge", (), {"destination": path})() for path in ways]
    return type("Node", (), {"name": name, "difficulty": difficulty, "edges": edges})()


class LeadNameTests(unittest.TestCase):
    """What a lead means: by rule (curiosity.Places), else asked once of the
    model among the closest names (leads.LeadReader)."""

    def setUp(self):
        from . import curiosity, leads, local_model
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.client = _KnowledgeClient(directory.name)
        self.client.config = type("Config", (), {"curiosity": True})()
        self.client.state.stats["level"] = 20
        self.now = [1_000_000.0]
        self.client.curiosity = curiosity.Curiosity(clock=lambda: self.now[0])
        here = self.client.state.map.path
        self.graph = _Graph("", [
            ("/fern", 3, 4, "Mira Holt", "/i.xml"), ("/fern", 9, 9, "Guard", "/i.xml"),
            ("/ashby", 9, 9, "Guard", "/i.xml")], {
            here: _place("Start", "/fern", "/ashby", "/cave", "/moss", "/peak"),
            "/fern": _place("Fern"), "/ashby": _place("The City of Ashby"),
            "/cave": _place("Lantern Cave"), "/sewer": _place("Fern Sewers"),
            "/moss": _place("Moss Island"), "/peak": _place("Dragon Peak", difficulty=90),
            "/w1": _place("World"), "/drain": _place("Sewers"), "/lost": _place("Unreached Vale")})
        self.sent, self.replies, self.near = [], [], []

        def transport(url, headers, body, timeout):
            import json
            self.sent.append(json.loads(body))
            return 200, _completion(json.dumps({"name": self.replies.pop(0)}))

        def nearest(text, names, *, limit):
            self.near.append((text, dict(names)))
            return list(names)[:limit]

        self.reader = leads.LeadReader(
            "http://models.lab:11434/v1", model="fast", store=lambda: self.client.memory,
            character=lambda: "Sera", transport=transport, clock=lambda: self.now[0],
            gate=local_model.BackgroundGate(clock=lambda: self.now[0]),
            graph=lambda: self.graph)
        self.reader.nearest = nearest

    def lead(self, subject, detail="", kind="place", status="unresolved", **more):
        memory = self.client.memory
        lead_id, _ = memory.record_lead("Sera", {
            "kind": kind, "subject": subject, "detail": detail, **more}, cap=50)
        if status != "open":
            memory.set_leads_status("Sera", [(lead_id, status, "names no map")])
        return lead_id

    def row(self, lead_id):
        return next(row for row in self.client.memory.leads("Sera", limit=50)
                    if row["id"] == lead_id)

    def turn(self):
        self.now[0] += self.reader.pace
        return self.reader.step()

    def test_a_longer_subject_names_the_one_name_it_holds(self):
        from . import curiosity
        places = curiosity.Places(self.graph)
        for subject, name in (
                ("Mira Holt the weaver", "Mira Holt"), ("see Mira Holt", "Mira Holt"),
                ("Fern, The City of Ashby", "Fern"), ("The City of Ashby, Fern", "Ashby"),
                ("Fern on Moss Island", "Fern"), ("sail to Fern", "Fern"),
                ("a well below Fern Sewers", ""), ("Fern sewer system", ""),
                ("north of Fern", ""), ("two miles from Fern", ""),
                ("Sewers under the hill", ""), ("Fern's mayor", ""), ("Fernando", ""),
                ("the fern in the pot", ""), ("Guard at the gate", ""),
                ("World of wonders", ""), ("ready to go", "")):
            self.assertEqual(places.name_in(subject), name, subject)
            self.assertEqual(curiosity.read_lead(places, {"subject": subject}), name, subject)
        # A name two people share is refused, whatever a model said.
        self.assertEqual(curiosity.read_lead(
            places, {"subject": "Guard", "read_as": "Fern"}), "")

    def test_the_model_reads_an_unresolved_lead_once(self):
        lead = self.lead("cave with the lanterns",
                         "Beware the cave of Lanterns.", source_name="Guard")
        self.replies = ["Lantern Cave"]
        self.turn()
        (text, names), = self.near
        self.assertEqual(text, "cave with the lanterns. Beware the cave of Lanterns.")
        self.assertEqual(names["Mira Holt"], "person")
        self.assertEqual(names["Lantern Cave"], "place")
        self.assertFalse({"Guard", "World"} & set(names))
        schema = self.sent[0]["response_format"]["json_schema"]
        self.assertTrue(schema["strict"])
        enum = schema["schema"]["properties"]["name"]["enum"]
        self.assertEqual((len(enum), enum[-1]), (6, "none"))
        row = self.row(lead)
        self.assertEqual((row["read_as"], row["status"], row["note"]),
                         ("Lantern Cave", "open", ""))
        self.assertEqual(self.reader.status()["named"], 1)
        # Never asked about again.
        self.turn()
        self.assertEqual(len(self.sent), 1)

    def test_a_phrase_and_a_name_the_text_does_not_hold_end_as_none(self):
        leads = [self.lead("ready to go", "Tell me when you are ready to go.", "quest"),
                 self.lead("the old tower", "The old tower fell long ago.")]
        self.replies = ["none", "Lantern Cave"]
        for _ in range(4):
            self.turn()
        self.assertEqual(len(self.sent), 2)
        for lead in leads:
            row = self.row(lead)
            self.assertEqual((row["read_as"], row["status"]), ("", "unresolved"))

    def test_a_rule_needs_no_model_and_an_item_is_never_asked_about(self):
        ruled = self.lead("Mira Holt the weaver")
        item = self.lead("silver lantern", kind="item")
        self.turn()
        self.turn()
        self.assertEqual((self.sent, self.near), ([], []))
        self.assertEqual((self.row(ruled)["read_as"], self.row(ruled)["status"]),
                         ("Mira Holt", "open"))
        self.assertIsNone(self.row(item)["read_as"])

    def test_it_is_off_without_embeddings_and_asks_later_while_they_are_down(self):
        lead = self.lead("cave with the lanterns", "The cave of Lanterns.")
        nearest, self.reader.nearest = self.reader.nearest, None
        self.turn()
        self.reader.nearest = lambda *_, **__: None
        self.turn()
        self.assertEqual(self.sent, [])
        self.assertIsNone(self.row(lead)["read_as"])
        self.reader.nearest, self.replies = nearest, ["Lantern Cave"]
        self.turn()
        self.assertEqual(self.row(lead)["read_as"], "Lantern Cave")

    def test_a_pick_counts_only_when_the_text_holds_the_name(self):
        from . import leads
        for subject, detail, name, kind, held in (
                ("the weaver", "Ask Mira for thread.", "Mira Holt", "person", True),
                ("the weaver", "Ask the weaver for thread.", "Mira Holt", "person", False),
                ("Moss", "Sail to Moss.", "Moss Island", "place", True),
                ("moss", "Moss grows on it; green moss.", "Lantern Cave", "place", False),
                ("a lantern", "Bring a lantern.", "Lantern Cave", "place", False),
                ("lanterns cave", "Find it.", "Lantern Cave", "place", True)):
            self.assertIs(leads.holds_name({"subject": subject, "detail": detail}, name, kind),
                          held, (subject, detail, name))

    def test_an_errand_to_what_a_lead_means_passes_the_same_checks(self):
        from . import curiosity
        memory = self.client.memory
        peak, cave = self.lead("the high place"), self.lead("the lit hole")
        memory.set_leads_read_as("Sera", [(peak, "Dragon Peak"), (cave, "Lantern Cave")])
        refused = []

        def usable(path):
            refused.append(path)
            return False
        # The peak is above her level: the owner's rules are not even asked.
        self.assertIsNone(curiosity.next_errand(self.client, self.graph, usable))
        self.assertEqual(refused, ["/cave"])
        self.now[0] += curiosity.ERRAND_RECHECK_SECONDS
        lead, path, _ = curiosity.next_errand(self.client, self.graph, lambda path: True)
        self.assertEqual((lead["id"], path), (cave, "/cave"))

    def test_leads_that_mean_one_person_need_one_walk(self):
        from . import curiosity
        first, other, place = (self.lead(s, status="open") for s in (
            "Mira Holt the weaver", "a letter for Mira Holt", "Lantern Cave"))
        lead, path, _ = curiosity.next_errand(self.client, self.graph, lambda path: path == "/fern")
        curiosity.errand_started(self.client, lead, path)
        self.client.state.map.path = "/fern"
        curiosity.errand_ended(self.client, True, "arrived")
        self.assertEqual([self.row(one)["status"] for one in (first, other, place)],
                         ["visited", "visited", "open"])

    def test_an_odd_answer_ends_as_none(self):
        lead = self.lead("the old lantern place", "The Lantern Cave is old.")
        self.replies = [["Lantern Cave"]]
        self.turn()
        self.assertEqual(self.row(lead)["read_as"], "")

    def test_other_words_are_asked_about_again(self):
        lead = self.lead("the old tower", "It is old.")
        self.replies = ["none"]
        self.turn()
        self.assertEqual(self.row(lead)["read_as"], "")
        self.lead("the old tower", "It is old.")
        self.assertEqual(self.row(lead)["read_as"], "")
        self.lead("the old tower", "It is in the Lantern Cave.")
        self.assertIsNone(self.row(lead)["read_as"])

    def test_an_errand_keeps_what_a_rule_read(self):
        from . import curiosity
        lead = self.lead("Mira Holt the weaver", status="open")
        _, path, xy = curiosity.next_errand(self.client, self.graph, lambda path: True)
        self.assertEqual((path, xy), ("/fern", (3, 4)))
        self.assertEqual(self.row(lead)["read_as"], "Mira Holt")

    def test_a_memory_from_before_gets_the_column(self):
        from .memory import BotMemory
        lead = self.lead("Old Mill")
        path = self.client.memory.path
        with sqlite3.connect(path) as db:
            db.execute("ALTER TABLE knowledge_leads DROP COLUMN read_as")
        self.client.memory = BotMemory(path, server=self.client.memory.server,
                                       account=self.client.memory.account)
        self.assertIsNone(self.row(lead)["read_as"])


class CuriosityTests(unittest.TestCase):
    """Short outings to learn the world, within limits (curiosity.py)."""

    def setUp(self):
        from . import curiosity
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "interfaces").mkdir()
        (self.root / "interfaces" / "old_tom.xml").write_text(INTERFACE_XML)
        (self.root / "interfaces" / "busy.xml").write_text(INTERFACE_XML.replace(
            'npc="Old Tom">', 'npc="Busy"><code>x = 1</code>'))
        curiosity.plain_dialogs.cache_clear()
        self.client = _KnowledgeClient(directory.name)
        self.client.talked = []
        self.client.closed = 0
        self.client.moves = []
        self.client.applied = []
        self.client.config = type("Config", (), {"curiosity": True})()
        self.now = [5000.0]
        self.client.curiosity = curiosity.Curiosity(clock=lambda: self.now[0])
        self.graph = _Graph(str(self.root), [
            ("/town/square", 10, 5, "Old Tom", "/interfaces/old_tom.xml"),
            ("/town/square", 40, 40, "Far Away", "/interfaces/old_tom.xml"),
            ("/elsewhere", 4, 5, "Elsewhere Ed", "/interfaces/old_tom.xml")])
        client = self.client

        async def talk(message, npc=None):
            client.talked.append((message, npc))

        async def send_talk_close():
            client.closed += 1
            client.state.interface = None

        async def move(direction, run=False):
            client.moves.append(direction)

        async def apply(tag, action=0):
            client.applied.append(tag)

        client.talk, client.send_talk_close, client.move, client.apply = (
            talk, send_talk_close, move, apply)

    def test_only_plain_pages_count(self):
        from . import curiosity
        plain = curiosity.plain_dialogs(str(self.root / "interfaces" / "old_tom.xml"),
                                        "Old Tom")
        self.assertEqual(plain, {"hello", "mill"})
        # Code in the interface: nothing is plain.
        self.assertEqual(curiosity.plain_dialogs(
            str(self.root / "interfaces" / "busy.xml"), "Busy"), frozenset())

    def test_the_nearest_new_npc_on_her_map(self):
        from . import curiosity
        target = curiosity.next_target(self.client, self.graph)
        self.assertEqual((target.kind, target.name, target.x, target.y),
                         ("npc", "Old Tom", 10, 5))
        # Talked to within the week: nobody new is near.
        from . import knowledge
        knowledge.store(self.client, knowledge.Entry(
            knowledge.NPC, "npc:/town/square:old tom", "Old Tom", "live",
            "Welcome to the mill, friend."))
        self.assertIsNone(curiosity.next_target(self.client, self.graph))

    def test_a_carried_painting_comes_first(self):
        from . import curiosity
        self.client.state.place_item(Item(50, item_type=c.TYPE_PAINTING,
                                          name="painting of the Wolf"), 1)
        target = curiosity.next_target(self.client, self.graph)
        self.assertEqual((target.kind, target.tag), ("painting", 50))
        task = curiosity.CuriosityTask(self.graph, target, clock=lambda: self.now[0])
        asyncio.run(task.tick(self.client))
        self.assertEqual(self.client.applied, [50])
        self.now[0] += curiosity.PAINTING_WAIT_SECONDS
        asyncio.run(task.tick(self.client))
        self.assertEqual(task.status, TaskStatus.COMPLETE)
        # Tried once a process.
        self.assertNotEqual(curiosity.next_target(self.client, self.graph).kind, "painting")

    def test_a_talk_says_hello_and_follows_only_plain_topics(self):
        from . import curiosity
        from .model import InterfaceState
        self.client.state.map.world_x, self.client.state.map.world_y = 9, 5
        target = curiosity.next_target(self.client, self.graph)
        task = curiosity.CuriosityTask(self.graph, target, clock=lambda: self.now[0])
        tick = lambda: asyncio.run(task.tick(self.client))
        tick()                                  # beside it already
        tick()
        self.assertEqual(self.client.talked, [("hello", "Old Tom")])
        self.client.state.interface = InterfaceState(
            title="Old Tom", text="Welcome to the mill.", links=[
                "[a=:mill]The mill?[/a]", "[a=:work]Any work?[/a]",
                "[a=close:]Goodbye.[/a]"])
        tick()
        # "work" starts a quest: never asked.
        self.assertEqual(self.client.talked[-1], ("mill", "Old Tom"))
        self.client.state.interface = InterfaceState(
            title="Old Tom", text="The old mill grinds grain.",
            links=["[a=:hello]Back[/a]"])
        tick()
        self.assertEqual(task.status, TaskStatus.COMPLETE)
        self.assertEqual(self.client.closed, 1)
        self.assertEqual(len(self.client.talked), 2)

    def test_an_unanswered_hello_fails_and_closes_nothing(self):
        from . import curiosity
        self.client.state.map.world_x, self.client.state.map.world_y = 9, 5
        task = curiosity.CuriosityTask(self.graph, curiosity.next_target(
            self.client, self.graph), clock=lambda: self.now[0])
        for _ in range(2):
            asyncio.run(task.tick(self.client))
        self.now[0] += curiosity.PAGE_WAIT_SECONDS + 1
        asyncio.run(task.tick(self.client))
        self.assertEqual(task.status, TaskStatus.FAILED)
        self.assertEqual(self.client.closed, 0)

    def test_an_attack_ends_a_talk_and_closes_the_dialog(self):
        from . import curiosity
        from .model import InterfaceState
        self.client.state.map.world_x, self.client.state.map.world_y = 9, 5
        task = curiosity.CuriosityTask(self.graph, curiosity.next_target(
            self.client, self.graph), clock=lambda: self.now[0])
        asyncio.run(task.tick(self.client))
        asyncio.run(task.tick(self.client))
        # The NPC answers under another title than its map name.
        self.client.state.interface = InterfaceState(title="Tom the Miller",
                                                     text="Welcome.", links=[])
        with mock.patch.object(curiosity, "_attacked", return_value=True):
            asyncio.run(task.tick(self.client))
        self.assertEqual(task.status, TaskStatus.FAILED)
        self.assertEqual(self.client.closed, 1)

    def test_a_dialog_open_before_hello_is_not_her_answer(self):
        from . import curiosity
        from .model import InterfaceState
        self.client.state.map.world_x, self.client.state.map.world_y = 9, 5
        self.client.state.interface = InterfaceState(title="Old Tom", text="Old page.",
                                                     links=[])
        task = curiosity.CuriosityTask(self.graph, curiosity.next_target(
            self.client, self.graph), clock=lambda: self.now[0])
        for _ in range(3):
            asyncio.run(task.tick(self.client))
        self.assertEqual(task.pages, 0)
        self.client.state.interface = InterfaceState(title="Old Tom", text="Old page.",
                                                     links=[])
        asyncio.run(task.tick(self.client))
        self.assertEqual(task.pages, 1)

    def test_an_attacked_target_is_retried_once(self):
        from . import curiosity
        from .model import InterfaceState
        self.client.state.map.world_x, self.client.state.map.world_y = 9, 5
        cur = curiosity.state(self.client)
        for attempt in range(curiosity.ATTACKS_PER_TARGET):
            target = curiosity.next_target(self.client, self.graph)
            self.assertEqual(target.name, "Old Tom")
            cur.last_talk = float("-inf")
            task = curiosity.CuriosityTask(self.graph, target, clock=lambda: self.now[0])
            asyncio.run(task.tick(self.client))
            with mock.patch.object(curiosity, "_attacked", return_value=True):
                asyncio.run(task.tick(self.client))
            self.assertEqual(task.status, TaskStatus.FAILED)
        cur.last_talk = float("-inf")
        self.assertIsNone(curiosity.next_target(self.client, self.graph))

    def test_an_unanswered_hello_leaves_an_older_dialog_open(self):
        from . import curiosity
        from .model import InterfaceState
        self.client.state.map.world_x, self.client.state.map.world_y = 9, 5
        self.client.state.interface = InterfaceState(title="Someone", text="x", links=[])
        task = curiosity.CuriosityTask(self.graph, curiosity.next_target(
            self.client, self.graph), clock=lambda: self.now[0])
        asyncio.run(task.tick(self.client))
        asyncio.run(task.tick(self.client))
        self.now[0] += curiosity.PAGE_WAIT_SECONDS + 1
        asyncio.run(task.tick(self.client))
        self.assertEqual(task.status, TaskStatus.FAILED)
        self.assertEqual(self.client.closed, 0)

    def test_abandon_closes_only_a_dialog_she_opened(self):
        from . import curiosity
        from .model import InterfaceState
        task = curiosity.CuriosityTask(self.graph, curiosity.next_target(
            self.client, self.graph), clock=lambda: self.now[0])
        self.client.state.interface = InterfaceState(title="Someone", text="x", links=[])
        asyncio.run(task.abandon(self.client))
        self.assertEqual(self.client.closed, 0)
        task.asked.append("hello")
        asyncio.run(task.abandon(self.client))
        self.assertEqual(self.client.closed, 1)

    def test_a_lead_look_checks_few_ways_and_writes_once(self):
        from . import curiosity
        node = type("Node", (), {})
        self.graph.nodes = {}
        self.client.state.stats["level"] = 20
        for index in range(curiosity.ERRAND_LOOK_ROUTES + 3):
            place = node()
            place.name, place.difficulty = f"Place {index}", 1
            self.graph.nodes[f"/p{index}"] = place
            self.client.memory.record_lead("Sera", {"kind": "place",
                                                    "subject": f"Place {index}"}, cap=50)
        for index in range(3):
            self.client.memory.record_lead("Sera", {"kind": "place",
                                                    "subject": f"Nowhere {index}"}, cap=50)
        checked = []
        writes = []
        real = self.client.memory.set_leads_status

        def counted(*args, **kwargs):
            writes.append(args)
            return real(*args, **kwargs)

        self.client.memory.set_leads_status = counted
        found = curiosity.next_errand(self.client, self.graph,
                                      lambda path: checked.append(path) and False)
        self.assertIsNone(found)
        self.assertEqual(len(checked), curiosity.ERRAND_LOOK_ROUTES)
        self.assertEqual(len(writes), 1)
        unresolved = [row for row in self.client.memory.leads("Sera", status="unresolved")]
        self.assertEqual(len(unresolved), 3)
        # The next look tries the leads this one left out.
        self.now[0] += curiosity.ERRAND_LOOK_SECONDS
        first = set(checked)
        checked.clear()
        curiosity.next_errand(self.client, self.graph,
                              lambda path: checked.append(path) and False)
        self.assertEqual(len(checked), 3)
        self.assertFalse(first & set(checked))

    def test_an_attack_before_she_acts_does_not_end_the_outing(self):
        from . import curiosity
        import time as clock
        self.client.state.messages = [
            (clock.time() - 8, 2, "cc66ff", "wolf hit you for 5 damage.")]
        self.assertFalse(curiosity._attacked(self.client, clock.time() - 2))
        self.assertTrue(curiosity._attacked(self.client, clock.time() - 10))

    def test_unsafe_farming_ends_a_curious_phase_for_recovery(self):
        from . import autoplay as autoplay_module
        from .autoplay import AutoplayTask
        from .client import AtrinikClient, ClientConfig
        from .navigation import WorldGraph
        from .tasks import BotTask

        class Walk(BotTask):
            ticks = 0

            async def tick(self, client):
                Walk.ticks += 1

        client = AtrinikClient(ClientConfig())
        client.state.phase = "playing"
        task = AutoplayTask(WorldGraph(), target_level=115)
        task.status = TaskStatus.RUNNING
        recovered = []

        async def recovery(client):
            recovered.append(task.phase)

        task._start_recovery = recovery
        task._needs_temple_food = lambda client: False
        for phase in ("curiosity", "lead-errand"):
            task.phase, task.child = phase, Walk("walk")
            with mock.patch.object(autoplay_module, "farming_unsafe_reason",
                                   return_value="depleted"):
                asyncio.run(task.tick(client))
        self.assertEqual(recovered, ["curiosity", "lead-errand"])
        self.assertEqual(Walk.ticks, 0)

    def test_a_walk_after_a_lead_may_recall_home_first(self):
        # Live, on 2026-12-25: from the sewers nearly every one of them
        # found no route, and her rod was never asked.
        from . import curiosity
        from .autoplay import AutoplayTask
        from .navigation import FarmTask
        graph = SimpleNamespace(nodes={"/town": SimpleNamespace(path="/town")})
        client = SimpleNamespace(
            clear_actions=mock.AsyncMock(), set_combat=mock.AsyncMock(),
            clear_target=mock.AsyncMock(), state=self.client.state)
        task = AutoplayTask(graph, target_level=115)
        task._trip_hold = lambda client: ""
        task._set_child = mock.AsyncMock()
        with mock.patch.object(curiosity, "next_errand", return_value=(
                {"id": 1, "kind": "place", "subject": "Town"}, "/town", None)), \
                mock.patch.object(curiosity, "errand_started"):
            self.assertTrue(asyncio.run(task._start_curious(client)))
        _, phase, walk = task._set_child.call_args.args
        self.assertEqual(phase, "lead-errand")
        self.assertIsInstance(walk.recall_first, FarmTask)
        # An emergency recall on the way keeps one set of books with it, so
        # it never fires a second one over the first.
        client.decision_history = ()
        client.state.map.path = "/sewers"
        task.child = walk
        with mock.patch("atrinik_bot.autoplay._contact_this_life", return_value=False):
            self.assertFalse(asyncio.run(task._trip_recall(client)))
        self.assertIs(task._recaller.guard, walk.recall_first)

    def test_an_errand_checks_the_maps_it_would_cross(self):
        from . import autoplay
        graph = SimpleNamespace(nodes={"/town": SimpleNamespace(path="/town")})
        client = SimpleNamespace(state=SimpleNamespace(map=SimpleNamespace(path="/sewers")))
        task = autoplay.AutoplayTask(graph, target_level=115)
        crossed = frozenset({"/sewers", "/tunnel", "/crypt", "/town"})
        with mock.patch.object(autoplay, "active_subjects", return_value=()), \
                mock.patch.object(autoplay, "out_of_league_marks", return_value=()), \
                mock.patch.object(autoplay, "residents_out_of_league", return_value=False):
            # A death where she stands blocks no errand; one on the way or
            # there does.
            for danger, usable in (("/crypt", False), ("/town", False),
                                   ("/sewers", True), ("/elsewhere", True)):
                task._trip_dangers = lambda client, maps: maps & {danger}
                self.assertEqual(
                    task._errand_path_usable(client, "/town", crossed), usable, danger)

    def test_an_errand_waits_for_its_way_and_checks_that_way(self):
        from . import autoplay, curiosity
        from .navigation import PLANNING
        self.graph.nodes = {"/t1": _place("Mistvale", "/t2"), "/t2": _place("Mistvale")}
        self.client.state.stats["level"] = 20
        self.client.memory.record_lead("Sera", {"kind": "place", "subject": "Mistvale"}, cap=10)
        client = self.client
        for name in ("clear_actions", "set_combat", "clear_target"):
            setattr(client, name, mock.AsyncMock())
        task = autoplay.AutoplayTask(self.graph, target_level=115)
        task._trip_hold = lambda client: ""
        task._set_child = mock.AsyncMock()
        judged = []
        task._errand_path_usable = lambda client, path, crossed: (
            judged.append((path, crossed)) or True)
        ways = [PLANNING, ("/t2", frozenset({"/pass", "/t2"}))]
        task._errand_way = lambda client, maps, xy: ways.pop(0)
        with mock.patch.object(autoplay, "cure_funding_farm", return_value=False), \
                mock.patch.object(autoplay, "cure_funding_farm_home", return_value=False), \
                mock.patch.object(curiosity, "outing", mock.AsyncMock(return_value=None)):
            self.assertFalse(asyncio.run(task._start_curious(client)))
            task._set_child.assert_not_awaited()
            self.now[0] += curiosity.ERRAND_WAIT_SECONDS
            self.assertTrue(asyncio.run(task._start_curious(client)))
        self.assertEqual(judged, [("/t2", frozenset({"/pass", "/t2"}))])
        walk = task._set_child.call_args.args[2]
        self.assertEqual(walk.navigation.destination, "/t2")

    def test_a_look_that_waits_checks_no_more_ways_than_one_that_does_not(self):
        from . import curiosity
        from .navigation import PLANNING
        names = [f"Hamlet {chr(65 + i)}" for i in range(8)]
        self.graph.nodes = {f"/{i}": _place(name) for i, name in enumerate(names)}
        self.client.state.stats["level"] = 20
        for name in names:
            self.client.memory.record_lead("Sera", {"kind": "place", "subject": name}, cap=20)
        asked, answered = [], []

        def enters(maps, xy):
            asked.append(maps[0])
            if len(asked) % 2:
                return PLANNING
            answered.append(maps[0])
            return None

        for _ in range(3 * len(names)):
            self.assertIsNone(curiosity.next_errand(
                self.client, self.graph, lambda path: True, enters))
            self.now[0] += curiosity.ERRAND_WAIT_SECONDS
        self.assertEqual(len(answered), curiosity.ERRAND_LOOK_ROUTES)
        # Each answer was for the way the look had asked about.
        self.assertEqual(asked[::2], asked[1::2])
        self.assertEqual({row["status"] for row in self.client.memory.leads("Sera")}, {"open"})

    def test_a_walk_after_a_lead_ends_after_ten_minutes(self):
        # Live, on 2026-12-25: one lasted 102 minutes, until a restart.
        import time
        from . import autoplay as autoplay_module, curiosity
        from .autoplay import AutoplayTask
        from .client import AtrinikClient, ClientConfig
        from .navigation import WorldGraph
        from .tasks import BotTask

        class Walk(BotTask):
            ticks = 0

            async def tick(self, client):
                Walk.ticks += 1

        client = AtrinikClient(ClientConfig())
        client.state.phase = "playing"
        task = AutoplayTask(WorldGraph(), target_level=115)
        task.status = TaskStatus.RUNNING
        task._needs_temple_food = lambda client: False
        client.clear_actions = mock.AsyncMock()
        ended = []
        with mock.patch.object(autoplay_module, "farming_unsafe_reason", return_value=""), \
                mock.patch.object(curiosity, "errand_ended",
                                  lambda client, ok, detail, **_: ended.append((ok, detail))):
            for since, ticks in ((task.ERRAND_WALK_SECONDS - 60, 1),
                                 (task.ERRAND_WALK_SECONDS + 1, 1)):
                task.phase, task.child = "lead-errand", Walk("walk")
                task.child.status = TaskStatus.RUNNING
                task._errand_since = time.monotonic() - since
                asyncio.run(task.tick(client))
                self.assertEqual(Walk.ticks, ticks)
        self.assertEqual(ended, [(False, "the walk took over 10 minutes")])

    def test_counts_say_how_often_she_looked_and_went(self):
        from . import curiosity
        cur = self.client.curiosity
        self.client.state.map.world_x, self.client.state.map.world_y = 70, 70
        self.assertIsNone(asyncio.run(curiosity.outing(self.client, self.graph)))
        self.assertEqual((cur.counts["looked"], cur.counts["nothing_near"]), (1, 1))
        self.now[0] += curiosity.OUTING_SECONDS
        self.client.state.map.world_x, self.client.state.map.world_y = 9, 5
        task = asyncio.run(curiosity.outing(self.client, self.graph))
        for _ in range(2):
            asyncio.run(task.tick(self.client))
        self.now[0] += curiosity.PAGE_WAIT_SECONDS + 1
        asyncio.run(task.tick(self.client))
        self.assertEqual(task.status, TaskStatus.FAILED)
        task.fail("again")                       # counted once
        status = cur.status()
        self.assertEqual((status["looked"], status["started"], status["failed"]), (2, 1, 1))
        self.assertEqual(sum(status["endings"].values()), 1)
        self.assertEqual(status["completed"], 0)

    def test_a_painting_look_keeps_her_guard(self):
        """An attack does not end a look at a carried painting, and autoplay
        neither stops her nor drops her target for one."""
        from . import autoplay as autoplay_module
        from . import curiosity
        from .autoplay import AutoplayTask
        from .navigation import WorldGraph
        self.client.state.place_item(Item(50, item_type=c.TYPE_PAINTING,
                                          name="painting of the Wolf"), 1)
        target = curiosity.next_target(self.client, self.graph)
        task = curiosity.CuriosityTask(self.graph, target, clock=lambda: self.now[0])
        with mock.patch.object(curiosity, "_attacked", return_value=True):
            asyncio.run(task.tick(self.client))
            self.now[0] += curiosity.PAINTING_WAIT_SECONDS
            asyncio.run(task.tick(self.client))
        self.assertEqual(task.status, TaskStatus.COMPLETE)

        auto = AutoplayTask(WorldGraph(), target_level=115)
        client = mock.Mock()
        client.clear_actions = mock.AsyncMock()
        client.set_combat = mock.AsyncMock()
        client.clear_target = mock.AsyncMock()
        auto._set_child = mock.AsyncMock()
        look = curiosity.CuriosityTask(self.graph, target)
        with mock.patch.object(autoplay_module, "cure_funding_farm", return_value=False), \
                mock.patch.object(autoplay_module, "cure_funding_farm_home",
                                  return_value=False), \
                mock.patch.object(autoplay_module, "unprepared_for_trips", return_value=True), \
                mock.patch.object(curiosity, "outing", mock.AsyncMock(return_value=look)):
            self.assertTrue(asyncio.run(auto._start_curious(client)))
        client.set_combat.assert_not_awaited()
        client.clear_target.assert_not_awaited()
        client.clear_actions.assert_not_awaited()
        auto._set_child.assert_awaited_once_with(client, "curiosity", look)

    def _town(self, legs=(("/farm", "rat"),)):
        """A fresh circuit and curiosity, a town trip that just ended on
        /town/square, and her beside Old Tom with nothing hostile near."""
        import time as clock
        from . import curiosity
        from .navigation import FarmCircuitTask
        client = self.client
        client.clear_actions = mock.AsyncMock()
        client.curiosity = curiosity.Curiosity(clock=lambda: self.now[0])
        client.state.map.path = "/town/square"
        client.state.map.world_x, client.state.map.world_y = 9, 5
        client.state.messages = []
        client.state.target_id = 0
        client.town_trip_at, client.town_trip_map = clock.time(), "/town/square"
        return FarmCircuitTask(self.graph, list(legs))

    def _offered(self, circuit):
        return asyncio.run(circuit._tick_town_curiosity(self.client))

    def test_a_town_trip_offers_one_outing_before_the_walk_back(self):
        """Her farm maps seldom hold an NPC: where a town trip ended, off
        the farm, the circuit offers one outing, once per trip."""
        import time as clock
        from . import curiosity
        from .navigation import FarmCircuitTask
        client = self.client
        circuit = self._town()
        client.town_trip_at = None
        self.assertFalse(self._offered(circuit))            # no town trip yet
        circuit = self._town()
        self.assertTrue(self._offered(circuit))
        self.assertIsInstance(circuit._curious, curiosity.CuriosityTask)
        self.assertEqual(circuit._curious.target.name, "Old Tom")
        # Once per town trip: the same trip again offers nothing, even to
        # a fresh curiosity; the next trip does.
        asyncio.run(circuit.end_town_curiosity(client))
        client.curiosity = curiosity.Curiosity(clock=lambda: self.now[0])
        self.assertFalse(self._offered(circuit))
        client.town_trip_at = clock.time()
        self.assertTrue(self._offered(circuit))
        # Each guard, against a fresh setup that offers one.
        guards = {
            "stale": lambda: setattr(client, "town_trip_at", clock.time()
                                     - FarmCircuitTask.TOWN_CURIOSITY_SECONDS - 1),
            "elsewhere": lambda: setattr(client, "town_trip_map", "/elsewhere"),
            "a target": lambda: setattr(client.state, "target_id", 77),
            "hit": lambda: setattr(client.state, "messages", [
                (clock.time(), 2, "cc66ff", "wolf hit you for 5 damage.")]),
        }
        for name, trip in guards.items():
            with self.subTest(name):
                self.assertTrue(self._offered(self._town()))
                circuit = self._town()
                trip()
                self.assertFalse(self._offered(circuit))
        # On a farm map: none there, though an NPC is near.
        self.graph.dialogue_npcs.append(
            ("/farm", 9, 5, "Farm Fred", "/interfaces/old_tom.xml"))
        for legs, offered in ((("/elsewhere", "rat"),), True), ((("/farm", "rat"),), False):
            circuit = self._town(legs)
            client.state.map.path = client.town_trip_map = "/farm"
            self.assertEqual(self._offered(circuit), offered)

    def test_a_town_outing_holds_detours_and_closes_when_taken_over(self):
        from . import autoplay as autoplay_module
        from .autoplay import AutoplayTask
        from .model import InterfaceState
        from .navigation import FarmCircuitTask, WorldGraph
        from .tasks import BotTask, FarmTask
        client = self.client
        circuit = self._town()
        farm = mock.Mock(spec=FarmTask)
        farm.safety = object()
        circuit.child = mock.Mock(task=farm)
        with mock.patch.object(FarmCircuitTask, "_busy_finishing_fight_or_loot",
                               return_value=False):
            self.assertTrue(circuit.safe_for_progression_detour(client))
            self.assertTrue(self._offered(circuit))
            # Its walk uses her farm's safety lines.
            self.assertIs(circuit._curious.safety, farm.safety)
            self.assertFalse(circuit.safe_for_progression_detour(client))
        self._offered(circuit)                       # hello said
        client.state.interface = InterfaceState(title="Old Tom", text="Hi.", links=[])
        outing = circuit._curious

        class Walk(BotTask):
            async def tick(self, client):
                return None

        auto = AutoplayTask(WorldGraph(), target_level=115)
        auto.phase, auto.child = "adaptive-farming", circuit
        asyncio.run(auto._set_child(client, "recovery", Walk("walk")))
        self.assertIsNone(circuit._curious)
        self.assertEqual(client.closed, 1)
        self.assertEqual(outing.error, "taken over")
        self.assertEqual(client.curiosity.status()["endings"], {"taken over": 1})

    def test_an_outing_taken_over_is_counted_though_the_link_drops(self):
        from . import curiosity
        from .model import InterfaceState
        self.client.state.map.world_x, self.client.state.map.world_y = 9, 5
        task = asyncio.run(curiosity.outing(self.client, self.graph))
        for _ in range(2):
            asyncio.run(task.tick(self.client))           # hello said
        self.client.state.interface = InterfaceState(title="Old Tom", text="Hi.", links=[])

        async def dropped():
            raise ConnectionError("gone")

        self.client.send_talk_close = dropped
        with self.assertRaises(ConnectionError):
            asyncio.run(task.abandon(self.client))
        status = self.client.curiosity.status()
        self.assertEqual((status["failed"], status["endings"]), (1, {"taken over": 1}))

    def sign_underfoot(self):
        """A sign on (5, 6) with her on it, its item on her square: (target, sign)."""
        from . import curiosity
        from .model import Item
        from .observations import AuthoredSource, text_hash
        self.graph.dialogue_npcs = []
        sign = AuthoredSource("sign", "sign", "/town/square", 5, 6,
                              text_hash("Mind the mill race."))
        self.client.authored_content.sources[("/town/square", 5, 6)] = [sign]
        target = curiosity.next_target(self.client, self.graph)
        self.assertEqual((target.kind, target.key), ("sign", sign.key))
        self.client.state.map.world_x, self.client.state.map.world_y = 5, 6
        # As the server sends it: the items on her square come without
        # their type (esrv_draw_look).
        self.client.state.place_item(Item(77, name="sign"), 0)
        return target, sign

    def test_a_sign_is_read_by_applying_it_where_it_lies(self):
        # Stepping on an ordinary sign reads nothing (types/sign.c: only a
        # walk-on one, a magic mouth): live, 2026-12-22, a trip counted a
        # sign read and kept no text.
        from . import curiosity
        target, sign = self.sign_underfoot()
        task = curiosity.CuriosityTask(self.graph, target, clock=lambda: self.now[0])
        asyncio.run(task.tick(self.client))
        asyncio.run(task.tick(self.client))
        self.assertEqual((self.client.applied, self.client.moves), ([77], []))
        self.client.state.add_message(0, "000080", "Mind the mill race.")
        asyncio.run(task.tick(self.client))
        self.assertEqual(task.status, curiosity.TaskStatus.COMPLETE)

    def test_a_sign_that_gave_no_text_is_no_read(self):
        from . import curiosity
        target, sign = self.sign_underfoot()
        task = curiosity.CuriosityTask(self.graph, target, clock=lambda: self.now[0])
        asyncio.run(task.tick(self.client))
        asyncio.run(task.tick(self.client))
        # Another line is not its text.
        self.client.state.add_message(0, "ffffff", "You hear a bell.")
        self.now[0] += curiosity.SIGN_WAIT_SECONDS
        asyncio.run(task.tick(self.client))
        self.assertEqual((task.status, task.error),
                         (curiosity.TaskStatus.FAILED, "the sign gave no text"))

    def test_content_without_the_signs_text_takes_no_line_for_it(self):
        from . import curiosity
        target, sign = self.sign_underfoot()
        task = curiosity.CuriosityTask(self.graph, target, clock=lambda: self.now[0])
        asyncio.run(task.tick(self.client))
        # Content reloaded without this sign: a line after her apply is
        # not its text.
        self.client.authored_content.sources.clear()
        asyncio.run(task.tick(self.client))
        self.client.state.add_message(0, "ffffff", "You hear a bell.")
        self.now[0] += curiosity.SIGN_WAIT_SECONDS
        asyncio.run(task.tick(self.client))
        self.assertEqual(task.error, "the sign gave no text")

    def test_outings_are_spaced(self):
        from . import curiosity
        self.client.state.map.world_x = 9
        self.graph.dialogue_npcs.append(
            ("/town/square", 12, 8, "Young Tom", "/interfaces/old_tom.xml"))
        first = asyncio.run(curiosity.outing(self.client, self.graph))
        asyncio.run(first.start(self.client))
        self.assertIsNone(asyncio.run(curiosity.outing(self.client, self.graph)))
        self.now[0] += curiosity.OUTING_SECONDS
        self.assertIsNotNone(asyncio.run(curiosity.outing(self.client, self.graph)))
        self.client.config.curiosity = False
        self.now[0] += curiosity.OUTING_SECONDS
        self.assertIsNone(asyncio.run(curiosity.outing(self.client, self.graph)))

    def test_a_lead_becomes_one_errand_to_a_known_place(self):
        from . import curiosity
        node = type("Node", (), {})
        mill, peak = node(), node()
        mill.name, mill.difficulty = "Old Mill", 5
        peak.name, peak.difficulty = "Dragon Peak", 90
        self.graph.nodes = {"/valley/mill": mill, "/peak": peak}
        self.client.state.stats["level"] = 20
        memory = self.client.memory
        for kind, subject in (("place", "Old Mill"), ("place", "Dragon Peak"),
                              ("place", "Nowhere"), ("item", "Old Mill")):
            memory.record_lead("Sera", {"kind": kind, "subject": subject}, cap=10)
        found = curiosity.next_errand(self.client, self.graph, lambda path: True)
        lead, path, xy = found
        self.assertEqual((lead["subject"], path, xy), ("Old Mill", "/valley/mill", None))
        statuses = {row["subject"]: row["status"] for row in memory.leads("Sera")
                    if row["kind"] == "place"}
        self.assertEqual(statuses, {"Old Mill": "open", "Dragon Peak": "open",
                                    "Nowhere": "unresolved"})
        curiosity.errand_started(self.client, lead, path)
        # One errand an hour.
        self.now[0] += curiosity.ERRAND_LOOK_SECONDS
        self.assertIsNone(curiosity.next_errand(self.client, self.graph, lambda path: True))
        curiosity.errand_ended(self.client, True, "arrived")
        statuses = {row["subject"]: row["status"] for row in memory.leads("Sera")
                    if row["kind"] == "place"}
        self.assertEqual(statuses["Old Mill"], "visited")
        # An NPC's need leads to the NPC.
        memory.record_lead("Sera", {"kind": "npc_need", "subject": "Elsewhere Ed"}, cap=10)
        self.now[0] += curiosity.ERRAND_SECONDS
        self.graph.nodes["/elsewhere"] = mill
        lead, path, xy = curiosity.next_errand(self.client, self.graph, lambda path: True)
        self.assertEqual((path, xy), ("/elsewhere", (4, 5)))

    def test_a_place_is_the_maps_that_share_its_name_and_hang_together(self):
        from . import curiosity
        places = curiosity.Places(_Graph("", [], {
            "/t1": _place("Mistvale", "/t2"), "/t2": _place("Mistvale"),
            # One way only, from the third to the first.
            "/t3": _place("Mistvale", "/t1"),
            "/c1": _place("Caverns", "/t1"), "/c2": _place("Caverns", "/t1"),
            "/g1": _place("The City of Fernhold", "/g2"), "/g2": _place("The City of Fernhold"),
            "/v": _place("The Village of Ashby"),
            "/s1": _place("Sewers", "/s2"), "/s2": _place("Sewers"),
            "/a": _place("The Lost Mine"), "/b": _place("Lost Mine"),
            "/x1": _place("The Gulch"), "/x2": _place("City of Gulch"),
            "/none": _place("")}))
        for subject, maps in (
                ("Mistvale", ("/t1", "/t2", "/t3")),
                ("Caverns", ()),                        # two places apart
                ("Fernhold", ("/g1", "/g2")), ("the City of Fernhold", ("/g1", "/g2")),
                ("Ashby", ("/v",)), ("The Sewers", ("/s1", "/s2")),
                ("sewers", ()), ("ashby", ()),          # no proper name
                ("the lost mine", ("/a",)), ("Lost Mine", ("/b",)),   # one exact map
                ("Gulch", ()),                          # two names it could mean
                ("Nowhere", ()), ("", ())):
            self.assertEqual(places.maps(subject), maps, subject)

    def test_a_town_lead_walks_to_the_map_she_enters_it_by(self):
        from . import curiosity
        self.graph.nodes = {"/t1": _place("Mistvale", "/t2", difficulty=90),
                            "/t2": _place("Mistvale", "/t3"), "/t3": _place("Mistvale")}
        self.client.state.stats["level"] = 20
        asked, enters = [], ["/t3"]

        def nearest(maps, xy):
            asked.append(maps)
            return enters[0]

        def look():
            self.client.curiosity = curiosity.Curiosity(clock=lambda: self.now[0])
            return curiosity.next_errand(self.client, self.graph, lambda path: True, nearest)

        memory = self.client.memory
        memory.record_lead("Sera", {"kind": "place", "subject": "Mistvale"}, cap=10)
        _, path, xy = look()
        self.assertEqual((path, xy), ("/t3", None))
        self.assertEqual(asked, [("/t1", "/t2", "/t3")])
        # Entered by a map above her level, or no way there: the lead waits.
        for enters[0] in ("/t1", None):
            self.assertIsNone(look())
            self.assertEqual(memory.leads("Sera")[0]["status"], "open")
        # Every map above her level: no search.
        asked.clear()
        self.client.state.stats["level"] = 0
        for node in self.graph.nodes.values():
            node.difficulty = 90
        self.assertIsNone(look())
        self.assertEqual(asked, [])
        # Anywhere in the town is a visit.
        self.client.state.map.path = "/t1"
        self.assertIsNone(look())
        self.assertEqual(memory.leads("Sera")[0]["status"], "visited")

    def test_arriving_settles_every_lead_that_names_the_place(self):
        from . import curiosity
        self.graph.nodes = {"/g": _place("The City of Fernhold", "/g2"),
                            "/g2": _place("The City of Fernhold"), "/v": _place("Ashby")}
        self.client.state.stats["level"] = 20
        memory = self.client.memory
        for kind, subject in (("place", "Fernhold"), ("place", "City of Fernhold"),
                              ("quest", "Fernhold"), ("item", "Fernhold"), ("place", "Ashby")):
            memory.record_lead("Sera", {"kind": kind, "subject": subject}, cap=10)

        def look(refused="/v"):
            return curiosity.next_errand(self.client, self.graph,
                                         lambda path: path != refused)

        def left():
            return {(row["kind"], row["subject"]) for row in memory.leads("Sera", status="open")}

        lead, path, _ = look()
        curiosity.errand_started(self.client, lead, path)
        self.client.curiosity.last_outing = self.now[0]
        curiosity.errand_ended(self.client, False, "gave up")
        self.assertTrue(self.client.curiosity.due())   # she looks around where she is
        self.assertEqual(len(left()), 4)            # a failure settles only its own
        self.now[0] += curiosity.ERRAND_SECONDS
        lead, path, _ = look()
        curiosity.errand_started(self.client, lead, path)
        self.client.state.map.path = path
        curiosity.errand_ended(self.client, True, "arrived")
        self.assertEqual(left(), {("item", "Fernhold"), ("place", "Ashby")})

    def test_a_lead_with_no_way_from_here_waits_for_another_place(self):
        # Live, on 2026-12-23: from her farm every way out crossed maps an
        # optional trip avoids, and the lead was given up for good.
        from . import curiosity
        self.graph.nodes = {"/v": _place("Ashby"), "/w": _place("Fernhold")}
        self.client.state.stats["level"] = 20
        memory = self.client.memory
        for subject in ("Fernhold", "Ashby"):
            memory.record_lead("Sera", {"kind": "place", "subject": subject}, cap=10)

        def look():
            self.now[0] += curiosity.ERRAND_LOOK_SECONDS
            return curiosity.next_errand(self.client, self.graph, lambda path: True)

        def status():
            return {row["subject"]: row["status"] for row in memory.leads("Sera")}

        tried = []
        for _ in range(2):          # the other lead gets its turn, without an hour's wait
            lead, path, _ = look()
            tried.append(lead["subject"])
            curiosity.errand_started(self.client, lead, path)
            curiosity.errand_ended(self.client, False, "no component route from /x (1, 2) to "
                                   f"{path} []; excluded edges: []")
        self.assertEqual(sorted(tried), ["Ashby", "Fernhold"])
        self.assertEqual(set(status().values()), {"open"})
        self.assertIsNone(look())
        self.now[0] += curiosity.ERRAND_RECHECK_SECONDS
        lead, path, _ = look()
        curiosity.errand_started(self.client, lead, path)
        curiosity.errand_ended(self.client, False, "gave up")
        self.assertEqual(status()[lead["subject"]], "failed")

    def test_an_errand_whose_recall_was_lost_goes_again_soon(self):
        # Live, on 2026-12-26: a creature near her stopped the recall that
        # both errands to an island needed, and each waited six hours.
        from . import curiosity
        self.graph.nodes = {"/v": _place("Ashby")}
        self.client.state.stats["level"] = 20
        self.client.memory.record_lead("Sera", {"kind": "place", "subject": "Ashby"}, cap=10)
        start = self.client.state.map.path

        def look(wait):
            self.now[0] += wait
            return curiosity.next_errand(self.client, self.graph, lambda path: True)

        def lost(found, at=start):
            lead, path, _ = found
            curiosity.errand_started(self.client, lead, path)
            self.client.state.map.path = at
            curiosity.errand_ended(self.client, False, f"no component route from /x to {path}",
                                   recall_lost=True)
            self.client.state.map.path = start

        soon = curiosity.ERRAND_RETRY_SECONDS
        for _ in range(2):              # after the long wait, as at first
            lost(look(curiosity.ERRAND_RECHECK_SECONDS))
            for _ in range(curiosity.ERRAND_RETRIES):
                self.assertIsNone(look(soon - 1))
                lost(look(1))
            self.assertIsNone(look(curiosity.ERRAND_LOOK_SECONDS))
        # A look that finds no way ends the row of retries.
        lost(look(curiosity.ERRAND_RECHECK_SECONDS))
        self.now[0] += soon
        self.assertIsNone(curiosity.next_errand(
            self.client, self.graph, lambda path: True, lambda maps, xy: None))
        self.assertEqual(self.client.curiosity.errand_retries, {})
        # Lost on another map: she had set out, so it waits as before.
        lost(look(curiosity.ERRAND_RECHECK_SECONDS), at="/on/the/way")
        self.assertIsNone(look(curiosity.ERRAND_SECONDS))
        self.assertEqual(self.client.memory.leads("Sera")[0]["status"], "open")

    def test_autoplay_tells_an_errand_that_its_recall_was_lost(self):
        import time
        from . import autoplay as autoplay_module, curiosity
        from .autoplay import AutoplayTask
        from .client import AtrinikClient, ClientConfig
        from .navigation import WorldGraph
        from .tasks import BotTask

        class Walk(BotTask):
            async def tick(self, client):
                self.fail("no component route from /x to /v")

        client = AtrinikClient(ClientConfig())
        client.state.phase = "playing"
        client.clear_actions = mock.AsyncMock()
        ended = []
        with mock.patch.object(autoplay_module, "farming_unsafe_reason", return_value=""), \
                mock.patch.object(curiosity, "errand_ended",
                                  lambda client, ok, detail, *, recall_lost=False:
                                  ended.append((ok, recall_lost))):
            for lost in (True, False):
                task = AutoplayTask(WorldGraph(), target_level=115)
                task.status = TaskStatus.RUNNING
                task._needs_temple_food = lambda client: False
                task.phase, task.child = "lead-errand", Walk("walk")
                task.child.status = TaskStatus.RUNNING
                task.child.recall_first_lost = lost
                task._errand_since = time.monotonic()
                asyncio.run(task.tick(client))
        self.assertEqual(ended, [(False, True), (False, False)])

    def test_a_way_lost_after_she_set_out_costs_the_hour(self):
        from . import curiosity
        self.graph.nodes = {"/v": _place("Ashby"), "/w": _place("Fernhold")}
        self.client.state.stats["level"] = 20
        memory = self.client.memory
        for subject in ("Fernhold", "Ashby"):
            memory.record_lead("Sera", {"kind": "place", "subject": subject}, cap=10)
        lead, path, _ = curiosity.next_errand(self.client, self.graph, lambda path: True)
        curiosity.errand_started(self.client, lead, path)
        self.client.state.map.path = "/on/the/way"
        curiosity.errand_ended(self.client, False, f"no component route from /x to {path}")
        self.assertEqual(len(memory.leads("Sera", status="open")), 2)
        self.now[0] += curiosity.ERRAND_LOOK_SECONDS
        self.assertIsNone(curiosity.next_errand(self.client, self.graph, lambda path: True))
        self.now[0] += curiosity.ERRAND_SECONDS
        self.assertIsNotNone(curiosity.next_errand(self.client, self.graph, lambda path: True))

    def test_leads_without_a_way_do_not_keep_the_others_waiting(self):
        from . import curiosity
        names = [f"Hamlet {chr(65 + i)}" for i in range(12)]
        self.graph.nodes = {f"/{i}": _place(name) for i, name in enumerate(names)}
        self.client.state.stats["level"] = 20
        memory = self.client.memory
        for name in names:
            memory.record_lead("Sera", {"kind": "place", "subject": name}, cap=20)
        tried = []
        for _ in range(len(names)):
            # Later than the recheck: each lead tried before may go again.
            self.now[0] += curiosity.ERRAND_RECHECK_SECONDS + 1
            lead, path, _ = curiosity.next_errand(self.client, self.graph, lambda path: True)
            tried.append(lead["subject"])
            curiosity.errand_started(self.client, lead, path)
            curiosity.errand_ended(self.client, False, f"no component route from /x to {path}")
        self.assertEqual(sorted(tried), names)

    def test_leads_given_up_for_want_of_a_way_open_again_after_a_start(self):
        from . import curiosity
        self.graph.nodes = {"/v": _place("Ashby"), "/w": _place("Fernhold")}
        self.client.state.stats["level"] = 20
        memory = self.client.memory
        for subject, note in (("Ashby", "no component route from /x (1, 2) to /v []"),
                              ("Fernhold", "gave up")):
            memory.record_lead("Sera", {"kind": "place", "subject": subject}, cap=10)
            memory.set_lead_status("Sera", memory.leads("Sera", status="open")[0]["id"],
                                   "failed", note)
        lead, _, _ = curiosity.next_errand(self.client, self.graph, lambda path: True)
        self.assertEqual(lead["subject"], "Ashby")
        self.assertEqual({row["subject"]: row["status"] for row in memory.leads("Sera")},
                         {"Ashby": "open", "Fernhold": "failed"})

    def test_a_review_whose_write_failed_is_done_again(self):
        from . import curiosity
        self.graph.nodes = {"/v": _place("Ashby")}
        memory = self.client.memory
        memory.record_lead("Sera", {"kind": "place", "subject": "Ashby"}, cap=10)
        memory.set_lead_status("Sera", memory.leads("Sera")[0]["id"], "unresolved")
        real = memory.set_leads_status

        def locked(*args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

        memory.set_leads_status = locked
        curiosity.next_errand(self.client, self.graph, lambda path: False)
        memory.set_leads_status = real
        self.now[0] += curiosity.ERRAND_LOOK_SECONDS
        curiosity.next_errand(self.client, self.graph, lambda path: False)
        self.assertEqual(memory.leads("Sera")[0]["status"], "open")

    def test_unresolved_leads_are_read_again_once_a_start(self):
        from . import curiosity
        self.graph.nodes = {"/t1": _place("Mistvale", "/t2"), "/t2": _place("Mistvale"),
                            "/v": _place("Ashby")}
        memory = self.client.memory
        for subject in ("Mistvale", "Ashby", "the door"):
            memory.record_lead("Sera", {"kind": "place", "subject": subject}, cap=10)
        memory.set_leads_status("Sera", [
            (row["id"], "unresolved", "old note") for row in memory.leads("Sera")])

        def rows():
            return {row["subject"]: (row["status"], row["note"])
                    for row in memory.leads("Sera")}

        self.assertIsNone(curiosity.next_errand(self.client, self.graph, lambda path: False))
        self.assertEqual(rows(), {"Mistvale": ("open", ""), "Ashby": ("open", ""),
                                  "the door": ("unresolved", "old note")})
        # Later looks leave them alone.
        memory.set_leads_status("Sera", [
            (row["id"], "unresolved", "") for row in memory.leads("Sera")])
        self.now[0] += curiosity.ERRAND_LOOK_SECONDS
        self.assertIsNone(curiosity.next_errand(self.client, self.graph, lambda path: True))
        self.assertEqual({status for status, _ in rows().values()}, {"unresolved"})


if __name__ == "__main__":
    unittest.main()
