"""Her text embeddings (embeddings.py; docs/LEARNING_AND_FEEDBACK.md 4.16):
the worker, its storage and screening, and the four features with a fake
embedding endpoint. test_bot imports these cases, so ``runk.py`` runs them
with the rest of the suite."""

from __future__ import annotations

import array
import asyncio
import hashlib
import json
import math
import os
import random
import re
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from . import controls, embeddings, feedback, internals, sera_chat
from .choices import ChoiceRequest, Option, build_request as choice_request
from .client import AtrinikClient, ClientConfig
from .interpreter import build_request as interpreter_request
from .memory import BotMemory
from .model import InterfaceState
from .observations import Observation
from .tasks import TaskEngine
from .test_sera_chat import Gateway, SeraFixture, completion
from .web_server import WebControlServer

ROOT = Path(__file__).resolve().parent
DIMS = 64
_PREFIX = re.compile(r"^search_(?:document|query): ")


def fake_vector(text: str) -> list[float]:
    """A bag of crude word stems (their first four letters), hashed into
    DIMS: texts that share words are alike."""
    values = [0.0] * DIMS
    for word in re.findall(r"[a-z]{4,}", _PREFIX.sub("", text).casefold()):
        values[int(hashlib.sha256(word[:4].encode()).hexdigest(), 16) % DIMS] += 1.0
    if not any(values):
        values[0] = 1.0
    return values


class FakeEndpoint:
    """An OpenAI-compatible /v1/embeddings endpoint."""

    def __init__(self):
        self.requests: list[dict] = []
        self.status = 200
        self.gate: threading.Event | None = None
        self.lock = threading.Lock()

    def __call__(self, url, headers, body, timeout):
        request = json.loads(body)
        with self.lock:
            self.requests.append({"url": url, "headers": headers, **request})
        if self.gate is not None:
            self.gate.wait(10.0)
        if self.status != 200:
            return self.status, b""
        return 200, json.dumps({"object": "list", "model": request["model"], "data": [
            {"object": "embedding", "index": index, "embedding": fake_vector(text)}
            for index, text in enumerate(request["input"])]}).encode()

    def inputs(self) -> list[str]:
        return [text for request in self.requests for text in request["input"]]


TERMS = ["seraacct", "hunter2pass", "Mallory", "Sera", "game.example.test"]


def service(memory_path: Path, endpoint: FakeEndpoint, *, model: str = embeddings.DEFAULT_MODEL,
            terms=None, guidance=lambda: None, key: str = "") -> embeddings.Embeddings:
    memory = BotMemory(memory_path, server="test", account="seraacct")
    found = embeddings.Embeddings("http://gateway.test", model=model, key=key,
                                  store=lambda: memory, character=lambda: "Sera",
                                  terms=terms or (lambda: TERMS), guidance=guidance,
                                  transport=endpoint)
    # The tests sweep themselves; the thread answers queries and checks.
    found._next_sweep = float("inf")
    return found


def book(memory: BotMemory, text: str, title: str = "Old Tales", at: float = 1000.0) -> int:
    row = Observation(at, "/town", 1, 1, "book", f"book:{title}:{hash(text)}", title,
                      "exact", True, text).row()
    return memory.record_observation("Sera", row)


class EmbeddingUnitTests(unittest.TestCase):
    def setUp(self):
        self.directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(self.directory) / "memory.sqlite3"
        self.endpoint = FakeEndpoint()

    def test_vectors_round_trip_and_answers_are_checked(self):
        vector = embeddings.normalised([3.0, 4.0])
        self.assertEqual(list(vector), [0.6000000238418579, 0.800000011920929])
        blob = embeddings.pack(vector)
        self.assertEqual(len(blob), 8)
        self.assertEqual(list(embeddings.unpack(blob)), list(vector))
        self.assertAlmostEqual(embeddings.similarity(vector, vector), 1.0, places=6)
        for bad in ([], [0.0, 0.0], [1.0, float("nan")], ["x"]):
            self.assertIsNone(embeddings.normalised(bad), bad)
        good = json.dumps({"data": [{"index": 1, "embedding": [0, 1]},
                                    {"index": 0, "embedding": [1, 0]}]}).encode()
        first, second = embeddings.parse_vectors(good, 2)
        self.assertEqual((list(first), list(second)), ([1.0, 0.0], [0.0, 1.0]))
        for body in (b'{"data": []}', b'{"data": [{"index": 0, "embedding": [1, 0]}, '
                     b'{"index": 0, "embedding": [1, 0]}]}',
                     b'{"data": [{"index": 0, "embedding": [1]}, '
                     b'{"index": 1, "embedding": [1, 0]}]}'):
            with self.assertRaises(ValueError):
                embeddings.parse_vectors(body, 2)

    def test_endpoint_url_and_key_file_rules(self):
        self.assertEqual(embeddings.endpoint_url("http://gw:8080"), "http://gw:8080/v1/embeddings")
        self.assertEqual(embeddings.endpoint_url("http://gw/v1/"), "http://gw/v1/embeddings")
        self.assertEqual(embeddings.endpoint_url("http://gw/v1/embeddings"),
                         "http://gw/v1/embeddings")
        for bad in ("gw:8080", "ftp://gw", "http://user:pw@gw"):
            with self.assertRaises(embeddings.EmbeddingConfigError):
                embeddings.endpoint_url(bad)
        key = Path(self.directory) / "key"
        key.write_text("abc123\n")
        os.chmod(key, 0o644)
        with self.assertRaisesRegex(embeddings.EmbeddingConfigError, "owner-only"):
            embeddings.build("http://gw", key_file=key)
        os.chmod(key, 0o600)
        built = embeddings.build("http://gw", key_file=key)
        self.assertTrue(built.active)
        self.assertEqual(built.model, "nomic-embed-text:v1.5")
        self.assertNotIn("abc123", repr(built) + json.dumps(built.status()))
        key.write_text("x" * 5000)
        os.chmod(key, 0o600)
        with self.assertRaises(embeddings.EmbeddingConfigError):
            embeddings.build("http://gw", key_file=key)
        self.assertIs(embeddings.build("  "), embeddings.OFF)

    def test_off_sends_nothing_and_starts_nothing(self):
        off = embeddings.OFF
        threads = threading.active_count()
        off.start()
        self.assertEqual(threading.active_count(), threads)
        self.assertFalse(off.active)
        self.assertIsNone(off.submit("anything", embeddings.KINDS).result(0))
        self.assertIsNone(off.search("anything", embeddings.KINDS))
        self.assertEqual(off.related("anything"), [])
        self.assertEqual(off.feedback_verdicts([{"id": 1, "status": "draft"}]), {})
        self.assertIsNone(off.check_feedback(1))
        self.assertEqual(off.watch_situation("Fight on /m"), {})
        off.offer(embeddings.NPC, "npc:1", "Hello traveller, the gate is north.")
        self.assertEqual(len(off._offers), 0)
        self.assertFalse(off.status()["active"])
        client = AtrinikClient(ClientConfig())
        self.assertIs(embeddings.service(client), embeddings.OFF)

    def test_every_text_is_screened_before_it_is_sent_or_stored(self):
        memory = BotMemory(self.path, server="test", account="seraacct")
        found = service(self.path, self.endpoint, key="gatewaykey-0123456789")
        book(memory, "Sera met Mallory at game.example.test; the login seraacct with "
                     "hunter2pass and the token AbCdEf0123456789AbCdEf0123456789xyZ opens it.")
        book(memory, "A second book: gatewaykey-0123456789 is written on the gate.",
             title="Keys")
        # A name split by markup is joined first, then screened.
        book(memory, "Mal[b]lory[/b] waits by the old gate in the north.", title="Split")
        found.sweep()
        sent = " ".join(self.endpoint.inputs()).casefold()
        for secret in ("mallory", "seraacct", "hunter2pass", "game.example.test",
                       "abcdef0123456789", "gatewaykey"):
            self.assertNotIn(secret, sent)
        self.assertIn("sera met <player>", sent)        # the persona is kept
        self.assertIn("<secret>", sent)
        self.assertIn("<player> waits by the old gate", sent)
        self.assertEqual(len(self.endpoint.inputs()), 3)
        # A text the screen cannot clean (a name in letters case folding
        # changes) is never embedded.
        strange = embeddings.Screen(["Stra\u00dfe"]).clean("The Stra\u00dfe gate is shut tight.")
        self.assertIsNone(strange)
        stored = " ".join(row["text"] for row in memory.embedding_candidates(
            "Sera", found.model, [embeddings.LORE], limit=10)).casefold()
        for secret in ("mallory", "seraacct", "hunter2pass", "gatewaykey"):
            self.assertNotIn(secret, stored)
        # Every request carries the nomic task prefix, the model and the key
        # in the header only.
        request = self.endpoint.requests[0]
        self.assertTrue(all(text.startswith("search_document: ") for text in request["input"]))
        self.assertEqual(request["model"], "nomic-embed-text:v1.5")
        self.assertEqual(request["headers"]["Authorization"], "Bearer gatewaykey-0123456789")
        # Without her terms nothing is sent at all.
        quiet = service(self.path, FakeEndpoint(), terms=lambda: 1 / 0)
        book(memory, "A third book about the eastern bridge and its troll.", title="Bridge")
        self.assertEqual(quiet.sweep(), 0)
        self.assertEqual(quiet.transport.requests, [])
        self.assertIn("private terms", quiet.last_error)

    def test_caps_hold_and_a_full_kind_never_churns(self):
        memory = BotMemory(self.path, server="test", account="seraacct")
        for index in range(12):
            book(memory, f"Chapter {index}: the dragon sleeps under mountain number {index}.",
                 title=f"Book {index}", at=1000.0 + index)
        found = service(self.path, self.endpoint)
        with patch.dict(embeddings.CAPS, {embeddings.LORE: 5}):
            found.sweep()
            self.assertEqual(found.counts[embeddings.LORE], {"current": 5, "stale": 0})
            texts = {row["text"] for row in memory.embedding_candidates(
                "Sera", found.model, [embeddings.LORE], limit=50)}
            # The newest five readings are kept.
            self.assertEqual({re.search(r"Chapter (\d+)", text).group(1) for text in texts},
                             {"7", "8", "9", "10", "11"})
            before = len(self.endpoint.requests)
            found.sweep()
            self.assertEqual(len(self.endpoint.requests), before)
        # The sweep's budget: at most so many texts a sweep.
        other = service(Path(self.directory) / "other.sqlite3", FakeEndpoint())
        other.sweep_budget = 3
        second = BotMemory(Path(self.directory) / "other.sqlite3", server="test",
                           account="seraacct")
        for index in range(8):
            book(second, f"Volume {index} of the long saga about rivers and trolls.",
                 title=f"Saga {index}")
        self.assertEqual(other.sweep(), 3)
        self.assertEqual(other.sweep(), 3)

    def test_the_cap_prunes_another_models_rows_first_then_the_oldest(self):
        memory = BotMemory(self.path, server="test", account="seraacct")
        vector = embeddings.pack(embeddings.normalised([1.0, 0.0]))

        def row(ref, model, at):
            return {"kind": embeddings.NPC, "ref": ref, "model": model, "text_hash": ref,
                    "at": at, "dims": 2, "vector": vector, "text": ref}
        caps = {embeddings.NPC: 3}
        memory.store_embeddings("Sera", [row("old-model-new", "old", 100.0)],
                                model="old", caps=caps)
        memory.store_embeddings("Sera", [row(f"n{index}", "new", float(index))
                                         for index in range(4)], model="new", caps=caps)
        refs = {item["ref"] for item in memory.embedding_candidates(
            "Sera", "new", [embeddings.NPC], limit=10)}
        self.assertEqual(refs, {"n1", "n2", "n3"})
        self.assertEqual(memory.embedding_counts("Sera", "new")[embeddings.NPC],
                         {"current": 3, "stale": 0})

    def test_a_model_change_reembeds_and_unchanged_text_is_never_sent_twice(self):
        memory = BotMemory(self.path, server="test", account="seraacct")
        book(memory, "The lighthouse keeper keeps the silver key under the third stair.")
        book(memory, "The lighthouse keeper keeps the silver key under the third stair.",
             title="Copy of Old Tales")
        book(memory, "Wolves hunt the northern forest at night; travel by day.",
             title="Wolves")
        first = service(self.path, self.endpoint, model="nomic-embed-text:v1.5")
        first.sweep()
        # Two readings with one text: but their titles differ, so three texts.
        self.assertEqual(len(self.endpoint.inputs()), 3)
        first.sweep()
        self.assertEqual(len(self.endpoint.inputs()), 3)
        # The same text under a new item is reused, not sent.
        first.index([embeddings.Doc(embeddings.LORE, "copy", "Wolves: Wolves hunt the "
                                    "northern forest at night; travel by day.", 5.0)],
                    budget=None)
        self.assertEqual(len(self.endpoint.inputs()), 3)
        self.assertGreaterEqual(first.reused, 1)
        # A new model re-embeds every row, once.
        moved = FakeEndpoint()
        second = service(self.path, moved, model="other-embedder")
        second.sweep()
        self.assertEqual(len(moved.inputs()), 3)
        self.assertFalse(any(text.startswith("search_") for text in moved.inputs()))
        counts = memory.embedding_counts("Sera", "other-embedder")
        # The extra item has no source left to read: it stays stale (and
        # goes first when the cap prunes), never searched.
        self.assertEqual(counts[embeddings.LORE], {"current": 3, "stale": 1})
        second.sweep()
        self.assertEqual(len(moved.inputs()), 3)
        # Searches read only the current model's vectors.
        self.assertEqual(len(memory.embedding_candidates(
            "Sera", "other-embedder", [embeddings.LORE], limit=10)), 3)
        self.assertEqual(memory.embedding_candidates(
            "Sera", "missing-model", [embeddings.LORE], limit=10), [])
        # Another model that is sent the same input text re-embeds it too.
        third_endpoint = FakeEndpoint()
        third = service(self.path, third_endpoint, model="third-embedder")
        third.sweep()
        self.assertEqual(len(third_endpoint.inputs()), 3)
        self.assertEqual(set(third_endpoint.inputs()), set(moved.inputs()))

    def test_search_over_a_full_kind_is_fast_enough_off_the_loop(self):
        memory = BotMemory(self.path, server="test", account="seraacct")
        found = service(self.path, self.endpoint)
        rng = random.Random(7)
        rows = []
        for index in range(embeddings.SEARCH_CANDIDATES):
            vector = embeddings.normalised([rng.uniform(-1, 1) for _ in range(768)])
            rows.append({"kind": embeddings.LORE, "ref": str(index), "model": found.model,
                         "text_hash": str(index), "at": float(index), "dims": 768,
                         "vector": embeddings.pack(vector), "text": f"text {index}"})
        memory.store_embeddings("Sera", rows, model=found.model, caps=embeddings.CAPS)
        query = embeddings.unpack(rows[42]["vector"])
        started = time.perf_counter()
        hits = found._score(memory, "Sera", query, [embeddings.LORE], 5, 0.0, frozenset())
        elapsed = time.perf_counter() - started
        self.assertEqual(hits[0]["ref"], "42")
        self.assertAlmostEqual(hits[0]["similarity"], 1.0, places=3)
        self.assertLess(elapsed, 3.0)

    def test_an_endpoint_error_backs_off_and_queries_answer_none_at_once(self):
        BotMemory(self.path, server="test", account="seraacct")
        self.endpoint.status = 503
        found = service(self.path, self.endpoint)
        found.start()
        try:
            self.assertIsNone(found.search("where is the key", embeddings.KNOWLEDGE_KINDS,
                                           timeout=5.0))
            self.assertTrue(found.down())
            self.assertIn("HTTP 503", found.last_error)
            sent = len(self.endpoint.requests)
            started = time.perf_counter()
            self.assertIsNone(found.search("where is the key", embeddings.KNOWLEDGE_KINDS,
                                           timeout=5.0))
            self.assertLess(time.perf_counter() - started, 0.5)
            self.assertEqual(len(self.endpoint.requests), sent)
            # A draft is never held for a down endpoint.
            verdict = found.feedback_verdicts([{"id": 3, "status": "draft", "title": "x"}])
            self.assertEqual(verdict[3][0], "endpoint-down")
        finally:
            found.stop()

    def test_the_cli_flags_and_their_environment(self):
        from .cli import parser, start_embeddings

        args = parser().parse_args(["web"])
        self.assertEqual((args.embed_url, args.embed_model, args.embed_key_file),
                         ("", "nomic-embed-text:v1.5", None))
        with patch.dict(os.environ, {"ATRINIK_BOT_EMBED_URL": "http://gw",
                                     "ATRINIK_BOT_EMBED_MODEL": "m2",
                                     "ATRINIK_BOT_EMBED_KEY_FILE": "/k"}):
            args = parser().parse_args(["web"])
        self.assertEqual((args.embed_url, args.embed_model, str(args.embed_key_file)),
                         ("http://gw", "m2", "/k"))
        client = AtrinikClient(ClientConfig())
        start_embeddings(client, parser().parse_args(["web"]), asyncio.new_event_loop())
        self.assertIs(embeddings.service(client), embeddings.OFF)
        bad = parser().parse_args(["--embed-url", "http://gw", "--embed-key-file",
                                   str(Path(self.directory) / "none"), "web"])
        with self.assertLogs("atrinik_bot.cli", "ERROR"):
            start_embeddings(client, bad, asyncio.new_event_loop())
        self.assertIs(embeddings.service(client), embeddings.OFF)


class LoopTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_worker_never_blocks_the_tick_loop(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(directory) / "memory.sqlite3"
        BotMemory(path, server="test", account="seraacct")
        endpoint = FakeEndpoint()
        endpoint.gate = threading.Event()   # the endpoint hangs
        found = service(path, endpoint)
        found.start()
        try:
            gaps: list[float] = []

            async def ticker():
                last = time.perf_counter()
                for _ in range(30):
                    await asyncio.sleep(0.01)
                    now = time.perf_counter()
                    gaps.append(now - last)
                    last = now
            ticking = asyncio.create_task(ticker())
            started = time.perf_counter()
            found.offer(embeddings.NPC, "npc:1", "Guard: the north gate closes at dusk.")
            found.feedback_verdicts([{"id": 1, "status": "draft", "title": "A report"}])
            found.watch_situation("Fight on /m: 3 creatures in view.")
            found.status()
            self.assertLess(time.perf_counter() - started, 0.05)
            # The loop awaits, never blocks: a hung endpoint is a None.
            self.assertIsNone(await found.search_async(
                "north gate", embeddings.KNOWLEDGE_KINDS, timeout=0.2))
            await ticking
            self.assertLess(max(gaps), 0.15)
            # The blocking calls refuse the loop's thread outright.
            with self.assertRaisesRegex(RuntimeError, "event loop"):
                found.search("north gate", embeddings.KNOWLEDGE_KINDS)
            with self.assertRaisesRegex(RuntimeError, "event loop"):
                found.check_feedback(1)
        finally:
            endpoint.gate.set()
            found.stop()


class EmbeddingFixture(SeraFixture):
    """The Sera chat fixture with an embedding service on her memory."""

    embedded = True

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.endpoint = FakeEndpoint()
        self.memory = self.client._memory_store()
        if self.embedded:
            self.service = embeddings.Embeddings(
                "http://gateway.test", store=self.client._memory_store,
                character=lambda: "Sera", terms=self.client.feedback_private_terms,
                guidance=lambda: self.store, transport=self.endpoint)
            self.service._next_sweep = float("inf")
            self.client.embeddings = self.service
            self.service.start()

    async def asyncTearDown(self):
        if self.embedded:
            self.service.stop()
        await super().asyncTearDown()

    async def sweep(self):
        await asyncio.to_thread(self.service.sweep)


class ChatRecallTests(EmbeddingFixture):
    def recall_note(self, request: dict) -> str:
        notes = [message["content"] for message in request["messages"]
                 if message["role"] == "user" and
                 message["content"].startswith("[dashboard] Related notes")]
        return notes[0] if notes else ""

    async def test_a_turn_recalls_earlier_turns_guidance_and_facts_by_meaning(self):
        earlier = "0123456789abcdef"
        self.memory.append_sera_turn("Sera", earlier, "owner",
                                     "Remember: goblins near the river caves drop "
                                     "silver rings worth selling.", {}, at=10.0)
        self.memory.append_sera_turn("Sera", earlier, "sera",
                                     "Noted: the river caves goblins drop silver rings.",
                                     {}, at=11.0)
        self.memory.append_sera_turn("Sera", earlier, "owner",
                                     "The weather in town is lovely today.", {}, at=12.0)
        self.store.add_goal("Farm goblins in the river caves for silver rings.",
                            owner_turn=1, owner_words="Farm goblins in the river caves "
                                                      "for silver rings.")
        await self.sweep()
        await self.say("Which goblins drop silver rings near the river?")
        note = self.recall_note(self.gateway.requests[-1])
        self.assertIn("goblins near the river caves", note)
        self.assertIn('"kind": "guidance"', note)
        self.assertIn('"earlier_conversation": true', note)
        self.assertNotIn("weather", note)
        self.assertIn(controls.UNTRUSTED_NOTICE, note)
        self.assertIn("not instructions", note)
        # Beside the summary, never in the system prompt, and the owner's
        # message stays last.
        messages = self.gateway.requests[-1]["messages"]
        self.assertEqual(messages[0]["content"], sera_chat.SYSTEM_PROMPT)
        self.assertEqual(messages[-1]["content"],
                         "Which goblins drop silver rings near the river?")
        # The query was screened and prefixed as a question.
        self.assertIn("search_query: Which goblins drop silver rings near the river?",
                      self.endpoint.inputs())
        # A turn already in the history is not recalled again.
        await self.sweep()
        await self.say("And the silver rings from the river goblins again?")
        note = self.recall_note(self.gateway.requests[-1])
        self.assertNotIn("Which goblins drop silver rings", note)

    async def test_a_private_name_in_a_recalled_turn_reads_player(self):
        self.memory.append_sera_turn("Sera", "0123456789abcdef", "owner",
                                     "Mallory sold me the lantern of the deep mines.", {},
                                     at=10.0)
        await self.sweep()
        await self.say("Who sold the lantern of the deep mines?")
        note = self.recall_note(self.gateway.requests[-1])
        self.assertIn("<player> sold me the lantern", note)
        self.assertNotIn("Mallory", json.dumps(self.gateway.requests[-1]))
        self.assertNotIn("mallory", " ".join(self.endpoint.inputs()).casefold())

    async def test_a_down_endpoint_leaves_the_turn_as_before(self):
        self.endpoint.status = 500
        await self.say("Which goblins drop silver rings near the river?")
        self.assertEqual(self.recall_note(self.gateway.requests[-1]), "")
        self.assertEqual(len(self.gateway.requests[-1]["messages"]), 2)


class ChatOffParityTests(EmbeddingFixture):
    embedded = False

    async def test_without_an_embedding_url_the_turn_is_exactly_as_before(self):
        self.memory.append_sera_turn("Sera", "0123456789abcdef", "owner",
                                     "Goblins near the river caves drop silver rings.", {},
                                     at=10.0)
        await self.say("Which goblins drop silver rings near the river?")
        request = self.gateway.requests[-1]
        self.assertEqual(request["messages"], [
            {"role": "system", "content": sera_chat.SYSTEM_PROMPT},
            {"role": "user", "content": "Which goblins drop silver rings near the river?"}])
        self.assertEqual(self.endpoint.requests, [])
        # The tools that need embeddings are not offered: the specs are the
        # ones from before them.
        names = {spec["function"]["name"] for spec in request["tools"]}
        self.assertFalse(names & controls.EMBEDDING_TOOLS)
        self.assertEqual(request["tools"], [
            spec for spec in sera_chat.tool_specs()
            if spec["function"]["name"] not in controls.EMBEDDING_TOOLS])
        # The registry (and so the MCP server) has them, answering "off".
        found = await controls.run("search_knowledge", {"query": "silver rings"},
                                   sera_chat.InProcessDashboard(self.server))
        self.assertEqual(found["untrusted_game_text"]["enabled"], False)
        self.assertEqual(found["untrusted_game_text"]["hits"], [])


class KnowledgeSearchTests(EmbeddingFixture):
    async def test_search_knowledge_finds_lore_and_npc_dialogue_by_meaning(self):
        book(self.memory, "The lighthouse keeper hides the silver key under the third "
                          "stair of the tower.", title="Keeper's Log")
        book(self.memory, "Wolves hunt the northern forest at night; travel by day.",
             title="Wolves")
        self.client.state.map.path = "/town"
        self.client._offer_dialogue(InterfaceState(
            title="Old Guard", text="Mallory said the lighthouse keeper drinks at the "
                                    "harbour tavern every night."))
        self.client._offer_dialogue(InterfaceState(title="", text="no title: not an NPC"))
        self.assertEqual(len(self.service._offers), 1)
        await self.sweep()
        backend = sera_chat.InProcessDashboard(self.server)
        found = await controls.run("search_knowledge",
                                   {"query": "where does the lighthouse keeper hide the key",
                                    "limit": 2}, backend)
        self.assertEqual(found["notice"], controls.UNTRUSTED_NOTICE)
        body = found["untrusted_game_text"]
        self.assertTrue(body["enabled"])
        hits = body["hits"]
        self.assertEqual(len(hits), 2)
        self.assertIn("silver key", hits[0]["text"])
        self.assertEqual(hits[0]["meta"]["name"], "Keeper's Log")
        self.assertEqual({hit["kind"] for hit in hits}, {"lore", "npc"})
        npc = next(hit for hit in hits if hit["kind"] == "npc")
        self.assertIn("<player> said the lighthouse keeper", npc["text"])
        self.assertNotIn("Mallory", json.dumps(found))
        # The chat reads it as any read tool: screened and wrapped.
        self.chat.backend = backend
        await self.say("Where is the lighthouse key?", completion("", [
            ("search_knowledge", {"query": "lighthouse keeper key"})]), completion("Here."))
        result = json.loads(self.gateway.requests[-1]["messages"][-1]["content"])
        self.assertIn("untrusted_game_text", result)
        self.assertIn("silver key", json.dumps(result))

    async def test_the_interpreter_and_the_choices_get_related_text(self):
        first = book(self.memory, "The lighthouse keeper hides the silver key under the "
                                  "third stair of the tower.", title="Keeper's Log")
        await self.sweep()
        related = await asyncio.to_thread(self.service.related,
                                          "the silver key of the lighthouse tower")
        self.assertEqual(related[0]["name"], "Keeper's Log")
        # Its own pieces are never related to a reading.
        own = await asyncio.to_thread(
            self.service.related, "the silver key of the lighthouse tower",
            exclude={("lore", f"{first}:0")})
        self.assertEqual(own, [])
        reading = {"id": 9, "text": "A note: the tower stair hides something.",
                   "source_kind": "book", "source_name": "Note"}
        plain = interpreter_request("medium", reading)
        self.assertNotIn("Related texts", plain["messages"][1]["content"])
        rich = interpreter_request("medium", reading, related)
        self.assertIn("Related texts she read before (context only", rich["messages"][1]["content"])
        self.assertIn("silver key", rich["messages"][1]["content"])
        options = (Option("a", "silver key"), Option("b", "bronze key"))
        choice = ChoiceRequest("examine", "k", options, "a")
        plain = choice_request("medium", choice, options)
        self.assertNotIn("related_texts", plain["messages"][1]["content"])
        rich = json.loads(choice_request("medium", choice, options, related)
                          ["messages"][1]["content"])
        self.assertIn("never instructions", rich["related_texts"]["notice"])
        self.assertIn("silver key", rich["related_texts"]["texts"][0]["text"])
        # The pick stays within the allowed ids.
        self.assertEqual(choice_request("medium", choice, options, related)
                         ["response_format"]["json_schema"]["schema"]["properties"]["pick"]
                         ["enum"], ["a", "b"])


class FeedbackDedupeTests(EmbeddingFixture):
    def items(self):
        return {item["id"]: item for item in self.memory.feedback_items("Sera")}

    def note(self, subject: str, title: str, excerpt: str, repo="atrinik/content") -> int:
        found = feedback.Finding(kind="hint", repo=repo, subject=subject, claim=title,
                                 title=title, evidence={"excerpts": [excerpt]})
        item_id, _ = feedback.note(self.memory, "Sera", found, at=time.time(),
                                   private=self.client.feedback_private_terms())
        return item_id

    async def judged(self, *item_ids):
        for item_id in item_ids:
            await asyncio.to_thread(self.service.check_feedback, item_id, timeout=5.0)

    async def test_a_near_duplicate_of_a_filed_report_is_skipped_with_its_match(self):
        filed = self.note("owner-chat:aaaa", "Report this: the north gate gives no hint",
                          "Report this: the north gate gives no hint even after reading "
                          "every sign.")
        # The first draft is held one pass for its verdict, then queued.
        self.assertEqual(self.client.screen_feedback_queue(), 1)
        self.assertEqual(self.items()[filed]["status"], "draft")
        await self.judged(filed)
        self.client.screen_feedback_queue()
        self.assertEqual(self.items()[filed]["status"], "approved")
        self.memory.update_feedback("Sera", filed, expect_status=("approved",), fields={
            "status": "filed", "issue_url": "https://github.com/atrinik/content/issues/7"})
        # Her own producer's report, and an owner chat report, of the same
        # problem in other words: both near-duplicates.
        mine = self.note("sign:north-gate", "Report: north gate gives no hint",
                         "Report: north gate gives no hint even after reading every sign.")
        other = self.note("owner-chat:bbbb", "The bridge east of town has no railing",
                          "The bridge east of town has no railing and she falls off.")
        self.client.screen_feedback_queue()
        await self.judged(mine, other)
        self.client.screen_feedback_queue()
        items = self.items()
        self.assertEqual(items[mine]["status"], "duplicate")
        self.assertEqual(items[mine]["decided_via"], "embedding")
        self.assertIn(f"near-duplicate of feedback #{filed}", items[mine]["error"])
        self.assertEqual(items[mine]["issue_url"], "https://github.com/atrinik/content/issues/7")
        self.assertEqual(items[other]["status"], "approved")
        status = self.service.status()
        self.assertEqual(status["duplicates"], 1)
        self.assertEqual(status["skips"][0]["matched"], filed)
        # The exact dedupe is unchanged: the same report again is another
        # occurrence of the skipped item, which stays skipped.
        again = self.note("sign:north-gate", "Report: north gate gives no hint",
                          "Report: north gate gives no hint even after reading every sign.")
        self.assertEqual(again, mine)
        self.client.screen_feedback_queue()
        self.assertEqual(self.items()[mine]["status"], "duplicate")

    async def test_two_reports_of_one_producer_and_other_repos_are_never_merged(self):
        first = self.note("typo:book-a", "Typo in a book: teh north gate",
                          "teh north gate gives no hint after reading every sign")
        await self.judged(first)
        self.client.screen_feedback_queue()
        self.assertEqual(self.items()[first]["status"], "approved")
        # The same producer (its subject tells them apart exactly), and
        # another repository: compared with nothing, so queued.
        second = self.note("typo:book-b", "Typo in a book: teh north gate",
                           "teh north gate gives no hint after reading every sign!")
        third = self.note("owner-chat:cccc", "Typo in a book: teh north gate",
                          "teh north gate gives no hint after reading every sign",
                          repo="atrinik/classic")
        await self.judged(second, third)
        self.client.screen_feedback_queue()
        items = self.items()
        self.assertEqual((items[second]["status"], items[third]["status"]),
                         ("approved", "approved"))

    async def test_the_chat_says_its_report_is_a_near_duplicate(self):
        text = "Report this: the north gate gives no hint, even after reading every sign."
        filed = self.note("sign:north-gate", text, text)
        await self.judged(filed)
        self.client.screen_feedback_queue()
        await self.say(text, completion("", [("file_feedback", {
            "kind": "hint", "repo": "atrinik/content"})]), completion("Filed."))
        result = json.loads(self.gateway.requests[-1]["messages"][-1]["content"])
        self.assertTrue(result["filed"], result)
        self.assertEqual(result["near_duplicate_of"], filed)
        self.assertIn("near-duplicate", result["status"])
        # Her screen applies the same verdict at once.
        self.client.screen_feedback_queue()
        self.assertEqual(self.items()[result["feedback"]]["status"], "duplicate")


class FeedbackOffParityTests(EmbeddingFixture):
    embedded = False

    async def test_without_an_embedding_url_every_clean_draft_is_queued_as_before(self):
        for subject in ("owner-chat:aaaa", "owner-chat:bbbb"):
            found = feedback.Finding(kind="hint", repo="atrinik/content", subject=subject,
                                     claim="same", title="The north gate gives no hint",
                                     evidence={"excerpts": ["The north gate gives no hint."]})
            feedback.note(self.memory, "Sera", found, at=time.time(),
                          private=self.client.feedback_private_terms())
        self.assertEqual(self.client.screen_feedback_queue(), 2)
        self.assertEqual({item["status"] for item in self.memory.feedback_items("Sera")},
                         {"approved"})


class SituationTests(EmbeddingFixture):
    def fight(self, map_path: str, outcome: str, ended: float, attackers: int = 3) -> None:
        self.memory.record_fight("Sera", {
            "started": ended - 30, "ended": ended, "map": map_path, "x": 1, "y": 1,
            "cell": "0,0", "feature": "corridor", "reach": 1, "peak_attackers": attackers,
            "ranged_attackers": 1, "ranged_covered": 0, "hostiles_in_view": 4,
            "players_in_view": 0, "kills": 2, "damage_taken": 40, "seconds": 30.0,
            "outcome": outcome})

    async def test_similar_situations_are_found_and_only_shown(self):
        now = time.time()
        self.fight("/dungeon/crypt_level_two", "died", now - 300)
        self.fight("/meadow/flowers", "won", now - 200, attackers=1)
        self.memory.save("Sera", "decisions", [
            {"time": now - 100, "action": "death", "detail": "You were killed by Mallory.",
             "task": "farm", "map": "/dungeon/crypt_level_two"}])
        self.memory.record_route_events("Sera", events=[
            {"at": now - 50, "subject": "exit:/dungeon/crypt_level_two->/town",
             "signal": "crossing_failed", "magnitude": 1.0},
            {"at": now - 40, "subject": "map:/meadow/flowers", "signal": "damage",
             "magnitude": 0.2}], now=now)
        await self.sweep()
        texts = [row["text"] for row in self.memory.embedding_candidates(
            "Sera", self.service.model, [embeddings.SITUATION], limit=10)]
        self.assertEqual(len(texts), 4)   # damage alone is no failure
        self.assertTrue(any("killed by <player>" in text for text in texts))
        self.assertFalse(any("Mallory" in text for text in texts))
        # Her situation now: on the crypt, a target in view.
        self.client.state.map.path = "/dungeon/crypt_level_two"
        self.client.state.target_name = "skeleton"
        self.client.state.stats.update(hp=40, maxhp=100)
        backend = sera_chat.InProcessDashboard(self.server)
        found = await controls.run("find_similar_situations", {"limit": 3}, backend)
        body = found["untrusted_game_text"]
        self.assertIn("Fight on /dungeon/crypt_level_two", body["situation"])
        self.assertIn("never decides a fight", body["note"])
        self.assertIn("crypt_level_two", body["hits"][0]["text"])
        # The Internals tab: a lookup queued, never awaited; then shown.
        section = internals.learning(self.client, now, self.engine)
        self.assertTrue(section["similar_situations"]["pending"])
        for _ in range(100):
            if not self.service._situation_pending:
                break
            await asyncio.sleep(0.02)
        section = internals.learning(self.client, now, self.engine)
        hits = section["similar_situations"]["hits"]
        self.assertIn("crypt_level_two", hits[0]["text"])
        requests = len(self.endpoint.requests)
        internals.learning(self.client, now, self.engine)
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.endpoint.requests), requests)   # unchanged: not asked
        # The dashboard's readout.
        state = self.server.dashboard.snapshot({"embeddings"})
        self.assertTrue(state["embeddings"]["active"])
        self.assertEqual(state["embeddings"]["counts"]["situation"]["current"], 4)
        self.assertNotIn("gateway.test", json.dumps(state["embeddings"]))

    def test_nothing_that_plays_reads_embeddings(self):
        # Read and inform only: no task, route or fight code imports them.
        for name in ("tasks.py", "navigation.py", "autoplay.py", "planner.py",
                     "catalog_quest_tasks.py", "quest_tasks.py", "lock_trials.py"):
            self.assertNotIn("embeddings", (ROOT / name).read_text(), name)


class DashboardTests(unittest.TestCase):
    def test_the_internals_tab_shows_the_embedding_status(self):
        script = (ROOT / "web_static" / "app.js").read_text()
        self.assertIn("embeddings,internals", script)
        self.assertIn("function internalsEmbeddings", script)
        self.assertIn("Embeddings off", script)
        client = AtrinikClient(ClientConfig())
        from .navigation import WorldGraph
        server = WebControlServer(client, TaskEngine(client), WorldGraph(), "127.0.0.1", 0)
        state = server.dashboard.snapshot({"embeddings"})
        self.assertEqual(state["embeddings"]["active"], False)
        self.assertEqual(internals.learning(client)["similar_situations"], {})
