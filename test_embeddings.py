"""Her text embeddings (embeddings.py; docs/LEARNING_AND_FEEDBACK.md 4.16):
the worker, its storage and screening, and the four features with a fake
embedding endpoint. test_bot imports these cases, so ``runk.py`` runs them
with the rest of the suite."""

from __future__ import annotations

import array
import asyncio
import contextlib
import hashlib
import json
import math
import os
import random
import re
import sqlite3
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from . import controls, embeddings, feedback, feedback_producers, internals, sera_chat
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

    LONG_MAP = "/shores/moss_island/fern_hollow_caves/cave_0102_0304"

    def test_only_a_run_of_a_known_map_path_is_no_secret(self):
        known = embeddings.map_runs([self.LONG_MAP, "/town"])
        self.assertEqual(len(known), 1)
        (run,) = known
        text = f"She stands on {self.LONG_MAP}."
        self.assertEqual(embeddings.scrub(text, known), text)
        self.assertIn("<secret>", embeddings.scrub(text))
        # Any other run, also one that only holds or extends a path.
        for other in ("AbCdEf0123456789AbCdEf0123456789xyZ", run + "Zq81", "x9" + run):
            self.assertIn("<secret>", embeddings.scrub(f"token {other} here", known), other)

    def test_texts_that_lost_their_map_are_embedded_again_within_the_budget(self):
        memory = BotMemory(self.path, server="test", account="seraacct")
        for number in range(6):
            book(memory, f"Fight number {number} on {self.LONG_MAP}: won.", title=f"F{number}")
        before = service(self.path, self.endpoint)
        before.sweep()
        self.assertEqual(sum("<secret>" in text for text in self.endpoint.inputs()), 6)
        fresh = FakeEndpoint()
        after = service(self.path, fresh)
        after.maps, after.sweep_budget = lambda: [self.LONG_MAP], 4
        after.sweep()
        self.assertEqual(len(fresh.inputs()), 4)
        after.sweep()
        after.sweep()
        self.assertEqual(len(fresh.inputs()), 6)
        self.assertTrue(all(self.LONG_MAP in text for text in fresh.inputs()))
        stored = memory.embedding_candidates("Sera", after.model, [embeddings.LORE], limit=10)
        self.assertEqual(len(stored), 6)
        self.assertFalse([row for row in stored if "<secret>" in row["text"]])

    def test_nearest_ranks_names_and_sends_each_once(self):
        found = service(self.path, self.endpoint)
        found.start()
        self.addCleanup(found.stop)
        names = ["Fernhold", "Lantern Cave", "Mallory", "Mill Pond"]
        near = found.nearest("The cave of lanterns lies north.", names, limit=2)
        self.assertEqual(near[0], "Lantern Cave")
        self.assertEqual(len(near), 2)
        sent = len(self.endpoint.inputs())
        self.assertFalse([text for text in self.endpoint.inputs() if "Mallory" in text])
        found.nearest("A pond beside the mill.", names, limit=2)
        self.assertEqual(len(self.endpoint.inputs()), sent + 1)
        self.endpoint.status = 503
        self.assertIsNone(found.nearest("Another text about a tower.", names))
        self.assertIsNone(embeddings.OFF.nearest("A pond.", names))

    def test_names_are_kept_batch_by_batch(self):
        found = service(self.path, self.endpoint)
        found.batch = 2
        real, calls = found.embed, []

        def embed(texts):
            calls.append(len(texts))
            if len(calls) == 2:
                raise embeddings.RetryableError("HTTP 503")
            return real(texts)

        vector = real(["a cave"])[0]
        with patch.object(found, "embed", embed), self.assertRaises(embeddings.RetryableError):
            found._closest(vector, ["Fernhold", "Lantern Cave", "Mill Pond"], 2,
                           embeddings.Screen([]))
        self.assertEqual(set(found._name_vectors), {"Fernhold", "Lantern Cave"})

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
        # The extra item has no source to read: the sweep prunes it.
        self.assertEqual(counts[embeddings.LORE], {"current": 3, "stale": 0})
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
            found.stop(timeout=15.0)

    def test_a_full_queue_never_deadlocks_the_service(self):
        # The review's repro: the queue fills (callers that timed out left
        # their queries), the oldest is dropped, and its future's callback
        # (the situation's) takes the service's state.
        BotMemory(self.path, server="test", account="seraacct")
        self.endpoint.gate = threading.Event()
        self.addCleanup(self.endpoint.gate.set)
        found = service(self.path, self.endpoint)
        found.watch_situation("Fight on /m: 3 creatures in view.")
        for index in range(embeddings.QUERY_LIMIT - 1):
            found.submit(f"query number {index}", embeddings.KNOWLEDGE_KINDS)
        last = threading.Thread(target=found.submit, args=(
            "one more query", embeddings.KNOWLEDGE_KINDS), daemon=True)
        last.start()
        last.join(3.0)
        self.assertFalse(last.is_alive(), "submit deadlocked")
        self.assertTrue(found._lock.acquire(timeout=1.0), "the lock is held forever")
        found._lock.release()
        started = time.perf_counter()
        found.offer(embeddings.NPC, "npc:1", "Guard: the north gate closes at dusk.")
        found.feedback_verdicts([{"id": 1, "status": "draft", "title": "A report"}])
        found.watch_situation("Fight on /n: 1 creatures in view.")
        found.status()
        self.assertLess(time.perf_counter() - started, 0.5)
        # The checks' queue drops its oldest the same way.
        for index in range(embeddings.CHECK_LIMIT + 2):
            found.feedback_verdicts([{"id": 100 + index, "status": "draft", "title": "x"}])
        self.assertTrue(found._lock.acquire(timeout=1.0))
        found._lock.release()

    def test_a_query_its_caller_stopped_waiting_for_is_never_sent(self):
        BotMemory(self.path, server="test", account="seraacct")
        self.endpoint.gate = threading.Event()
        self.addCleanup(self.endpoint.gate.set)
        found = service(self.path, self.endpoint)
        found.start()
        self.addCleanup(found.stop, timeout=15.0)
        # The first query hangs the endpoint (a cold model load, no error).
        self.assertIsNone(found.search("the first question of all", embeddings.KINDS,
                                       timeout=0.2))
        for index in range(3):
            self.assertIsNone(found.search(f"a late question {index}", embeddings.KINDS,
                                           timeout=0.05))
        self.endpoint.gate.set()
        for _ in range(100):
            if not found._queries:
                break
            time.sleep(0.02)
        time.sleep(0.1)
        sent = " ".join(self.endpoint.inputs())
        self.assertIn("first question", sent)
        self.assertNotIn("late question", sent)
        self.assertGreaterEqual(found.dropped, 3)

    def test_names_are_screened_when_stored_and_hits_again_when_read(self):
        memory = BotMemory(self.path, server="test", account="seraacct")
        terms = list(TERMS)
        found = service(self.path, self.endpoint, terms=lambda: terms)
        book(memory, "Ondra keeps the brass key of the lighthouse under the third stair.",
             title="Mallory's Diary")
        found.offer(embeddings.NPC, "npc:1", "Mallory said the brass key is under the stair.",
                    {"source": "npc", "name": "Mallory the Guard"})
        found.sweep()
        stored = memory.embedding_candidates("Sera", found.model, embeddings.KNOWLEDGE_KINDS,
                                             limit=10)
        names = sorted(row["meta"]["name"] for row in stored)
        self.assertEqual(names, ["<player> the Guard", "<player>'s Diary"])
        self.assertNotIn("mallory", json.dumps([row["meta"] for row in stored]).casefold())
        # A player seen since: her stored text is screened again on read.
        terms.append("Ondra")
        found._screen = (float("-inf"), None)
        found.start()
        self.addCleanup(found.stop, timeout=15.0)
        hits = found.search("the brass key under the stair", embeddings.KNOWLEDGE_KINDS,
                            timeout=5.0)
        self.assertTrue(hits)
        self.assertNotIn("ondra", json.dumps(hits).casefold())
        self.assertTrue(any("<player> keeps the brass key" in hit["text"] for hit in hits))
        related = found.related("the brass key under the stair")
        self.assertNotIn("ondra", json.dumps(related).casefold())

    def test_a_refused_batch_is_tried_one_text_at_a_time(self):
        memory = BotMemory(self.path, server="test", account="seraacct")
        endpoint = self.endpoint

        def refusing(url, headers, body, timeout):
            if any("poison" in text for text in json.loads(body)["input"]):
                endpoint.requests.append(json.loads(body))
                return 400, b""
            return endpoint(url, headers, body, timeout)
        found = service(self.path, endpoint)
        found.transport = refusing
        for index, word in enumerate(("wolves", "poison", "bridges")):
            book(memory, f"A long chapter about {word} in the northern forest.",
                 title=f"Book {index}")
        found.sweep()
        stored = {row["text"] for row in memory.embedding_candidates(
            "Sera", found.model, [embeddings.LORE], limit=10)}
        self.assertEqual(len(stored), 2)
        self.assertFalse(any("poison" in text for text in stored))
        self.assertEqual(len(found._refused), 1)
        before = len(endpoint.requests)
        found.sweep()
        self.assertEqual(len(endpoint.requests), before)   # the refused one: not again

    def test_live_npc_offers_survive_a_sweep_that_fails(self):
        memory = BotMemory(self.path, server="test", account="seraacct")
        found = service(self.path, self.endpoint)
        found.offer(embeddings.NPC, "npc:1", "Guard: the north gate closes at dusk.")
        with patch.object(BotMemory, "embedding_index",
                          side_effect=sqlite3.OperationalError("database is locked")):
            with self.assertRaises(sqlite3.Error):
                found.sweep()
        self.assertEqual(len(found._offers), 1)
        self.endpoint.status = 503
        found.sweep()
        self.assertEqual(len(found._offers), 1)
        self.endpoint.status = 200
        found.backoff_until = None
        found.sweep()
        self.assertEqual(len(found._offers), 0)
        self.assertEqual(memory.embedding_counts("Sera", found.model)[embeddings.NPC],
                         {"current": 1, "stale": 0})

    def test_open_issues_are_never_pruned_past_the_newest_items(self):
        memory = BotMemory(self.path, server="test", account="seraacct")

        def note(subject, text, at):
            found = feedback.Finding(kind="hint", repo="atrinik/content", subject=subject,
                                     claim=text, title=text, evidence={"excerpts": [text]})
            return feedback.note(memory, "Sera", found, at=at, private=TERMS)[0]
        issues = [note(f"owner-chat:{index}", f"An old open issue about bridge {word}.",
                       1000.0 + index) for index, word in enumerate(("north", "south"))]
        for item in issues:
            memory.update_feedback("Sera", item, expect_status=("draft",), fields={
                "status": "filed", "issue_url": ISSUE_URL})
        for index, word in enumerate(("wolves", "trolls", "goblins", "spiders")):
            note(f"owner-chat:new{index}", f"A newer report about the {word} nearby.",
                 5000.0 + index)
        found = service(self.path, self.endpoint)
        with patch.dict(embeddings.CAPS, {embeddings.FEEDBACK: 3}):
            found.sweep()
            refs = {row["ref"] for row in memory.embedding_candidates(
                "Sera", found.model, [embeddings.FEEDBACK], limit=10)}
            self.assertLessEqual({str(item) for item in issues}, refs)
            self.assertEqual(len(refs), 3)
            before = len(self.endpoint.inputs())
            found.sweep()
            found.sweep()
            self.assertEqual(len(self.endpoint.inputs()), before)   # no churn

    def test_rows_whose_source_is_gone_are_pruned(self):
        memory = BotMemory(self.path, server="test", account="seraacct")
        ids = []
        for index, value in enumerate(("opens with the silver key", "needs a lever pulled")):
            ids.append(memory.record_fact("Sera", {
                "kind": "door-key", "subject": f"door:/town:{index},4", "value": value,
                "confidence": 0.9, "status": "confirmed", "parser": "sign", "detail": "",
                "observation_id": None, "inputs": "", "expires_at": None,
                "at": time.time()})[0])
        found = service(self.path, self.endpoint)
        found.sweep()
        self.assertEqual(memory.embedding_counts("Sera", found.model)[embeddings.FACT],
                         {"current": 2, "stale": 0})
        with memory._connect(5.0) as db:
            db.execute("DELETE FROM facts WHERE id = ?", (ids[0],))
        found.sweep()
        rows = memory.embedding_candidates("Sera", found.model, [embeddings.FACT], limit=10)
        self.assertEqual([row["ref"] for row in rows], [str(ids[1])])

    def test_her_situation_text_holds_still_while_her_health_moves(self):
        client = AtrinikClient(ClientConfig())
        client.state.map.path = "/dungeon/crypt"
        client.state.stats.update(hp=90, maxhp=100)
        client.state.target_name = "skeleton"
        first = embeddings.current_situation(client)
        client.state.stats.update(hp=20)
        client.state.target_name = "zombie"
        self.assertEqual(embeddings.current_situation(client), first)
        self.assertNotIn("HP", first)
        self.assertNotIn("skeleton", first)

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
            found.stop(timeout=15.0)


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
            self.service.stop(timeout=15.0)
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

    async def test_guidance_vectors_survive_a_store_that_is_not_loaded(self):
        from . import guidance

        self.store.add_goal("Farm goblins in the river caves for silver rings.",
                            owner_turn=1, owner_words="Farm goblins in the river caves "
                                                      "for silver rings.")
        await self.sweep()

        def count():
            return self.memory.embedding_counts("Sera", self.service.model).get(
                embeddings.GUIDANCE, {}).get("current", 0)
        self.assertEqual(count(), 1)

        class Unreadable:
            def guidance_rows(self, character, timeout):
                raise sqlite3.OperationalError("database is locked")
        # A load that failed (a retry pending), and no character yet: its
        # items() are [] then, which says nothing about her guidance.
        for store in (guidance.GuidanceStore(lambda: Unreadable(), lambda: "Sera"),
                      guidance.GuidanceStore(self.client._memory_store, lambda: "")):
            with self.assertLogs("atrinik_bot.guidance", "WARNING") if isinstance(
                    store._memory(), Unreadable) else contextlib.nullcontext():
                self.assertEqual(store.items(), [])
            self.service.guidance = lambda store=store: store
            await self.sweep()
            self.assertEqual(count(), 1)
        # Loaded and empty (the goal removed): pruned.
        self.service.guidance = lambda: guidance.GuidanceStore(
            lambda: type("Empty", (), {"guidance_rows": lambda *a, **k: []})(),
            lambda: "Sera")
        await self.sweep()
        self.assertEqual(count(), 0)

    async def test_with_recall_the_history_window_is_shorter(self):
        session = "0123456789abcdef"
        for index in range(12):
            self.memory.append_sera_turn("Sera", session, "owner" if index % 2 == 0 else
                                         "sera", f"turn {index} " + "w" * 900, {},
                                         at=10.0 + index)
        self.session = session
        self.gateway.answers.extend([completion("SUMMARY"), completion("Ok.")])
        await self.say("Anything new?")
        history = [message for message in self.gateway.requests[-1]["messages"][1:-1]
                   if message["content"].startswith("turn ")]
        self.assertTrue(history)
        self.assertLessEqual(sum(len(message["content"]) + 20 for message in history),
                             sera_chat.HISTORY_RECALL_CHARS)
        self.assertIn("turn 11", history[-1]["content"])
        # Backed off, it keeps the long window again.
        self.endpoint.status = 500
        await self.say("Still there?")
        self.assertTrue(self.service.down())
        with patch.object(sera_chat.SeraChat, "history",
                          wraps=self.chat.history) as history_call:
            await self.say("And now?")
        self.assertEqual(history_call.call_args.kwargs["chars"], sera_chat.HISTORY_CHARS)

    async def test_a_failed_recall_gives_the_long_window_and_no_embedding_tools(self):
        session = "0123456789abcdef"
        for index in range(8):
            self.memory.append_sera_turn("Sera", session, "owner" if index % 2 == 0 else
                                         "sera", f"turn {index} " + "w" * 900, {},
                                         at=10.0 + index)
        self.session = session
        # A lookup with no answer in time (None), then an endpoint error
        # (the backoff starts during this very turn).
        for fail in ("late", "error"):
            self.gateway.requests.clear()
            if fail == "late":
                with patch.object(self.service, "search", return_value=None):
                    await self.say("Anything new?")
            else:
                self.endpoint.status = 500
                await self.say("Anything new?")
                self.assertTrue(self.service.down())
            request, = self.gateway.requests
            names = {spec["function"]["name"] for spec in request["tools"]}
            self.assertFalse(names & controls.EMBEDDING_TOOLS, fail)
            self.assertEqual(request["tools"], sera_chat.tool_menu(False))
            # The long window carries the older turns themselves (none was
            # summarised: no summary request, no summary note).
            contents = [message["content"] for message in request["messages"]]
            for index in range(8):
                self.assertIn(f"turn {index} " + "w" * 900, contents, (fail, index))
            self.assertFalse(any("summary of earlier" in text for text in contents))
            self.assertEqual(self.recall_note(request), "")

    async def test_a_down_endpoint_leaves_the_turn_as_before(self):
        self.endpoint.status = 500
        await self.say("Which goblins drop silver rings near the river?")
        self.assertEqual(self.recall_note(self.gateway.requests[-1]), "")
        self.assertEqual(len(self.gateway.requests[-1]["messages"]), 2)
        # Backed off now: its tools are not offered either.
        self.assertTrue(self.service.down())
        await self.say("And the silver rings?")
        names = {spec["function"]["name"] for spec in self.gateway.requests[-1]["tools"]}
        self.assertFalse(names & controls.EMBEDDING_TOOLS)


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
        # The tools that need embeddings are not offered: the menu is the
        # one without them.
        names = {spec["function"]["name"] for spec in request["tools"]}
        self.assertFalse(names & controls.EMBEDDING_TOOLS)
        self.assertEqual(request["tools"], [
            spec for spec in sera_chat.tool_menu()
            if spec["function"]["name"] not in controls.EMBEDDING_TOOLS])
        self.assertEqual(request["tools"], sera_chat.tool_menu(False))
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


GATE_TEXT = "The north gate gives no hint even after reading every sign near the gate."
ISSUE_URL = "https://github.com/atrinik/content/issues/7"


class FeedbackDedupeTests(EmbeddingFixture):
    """Real producer subjects and claims (feedback_producers.py,
    sera_chat.feedback_finding), the real screen."""

    def items(self):
        return {item["id"]: item for item in self.memory.feedback_items("Sera")}

    def note(self, found: feedback.Finding) -> int:
        item_id, _ = feedback.note(self.memory, "Sera", found, at=time.time(),
                                   private=self.client.feedback_private_terms())
        return item_id

    def owner(self, text: str = GATE_TEXT, kind: str = "hint") -> feedback.Finding:
        return sera_chat.feedback_finding(
            {"kind": kind, "repo": "atrinik/content", "title": text, "text": text},
            stats={}, map_path="/town", at=time.time())

    def lock_hint(self, region: str = "town", text: str = GATE_TEXT,
                  title: str = "") -> feedback.Finding:
        return feedback.Finding(
            kind="hint", repo="atrinik/content",
            subject=feedback_producers.LOCK_GENERIC_PREFIX + region,
            claim=feedback_producers.LOCK_CLAIM, title=title or text,
            evidence={"excerpts": [text]})

    def typo(self, x: int, text: str = GATE_TEXT, kind: str = "clarity") -> feedback.Finding:
        return feedback.Finding(
            kind=kind, repo="atrinik/content", subject=f"sign:/town:{x},4",
            claim="a typo in its text", title=f"Typo in the sign text at /town ({x},4)",
            evidence={"excerpts": [text]})

    def file(self, item_id: int, status: str = "filed", url: str = ISSUE_URL) -> None:
        self.assertTrue(self.memory.update_feedback(
            "Sera", item_id, expect_status=feedback.STATUSES,
            fields={"status": status, "issue_url": url}))

    async def passes(self, *item_ids):
        """A screen pass, the worker's checks, and a second pass."""
        self.client.screen_feedback_queue()
        for item_id in item_ids:
            await asyncio.to_thread(self.service.check_feedback, item_id, timeout=5.0)
        self.client.screen_feedback_queue()

    async def test_her_report_is_held_while_an_open_issue_matches_and_released_after(self):
        issue = self.note(self.owner())
        self.file(issue)
        mine = self.note(self.lock_hint())
        await self.passes(mine)
        held = self.items()[mine]
        # Held as a draft (never a terminal status), the match named.
        self.assertEqual(held["status"], "draft")
        self.assertTrue(held["error"].startswith(f"held: near-duplicate of feedback #{issue}"))
        self.assertIn(ISSUE_URL, held["error"])
        status = self.service.status()
        self.assertEqual((status["duplicates"], status["skips"][0]["matched"]), (1, issue))
        # Another occurrence: still a draft, still held, never absorbed.
        self.assertEqual(self.note(self.lock_hint()), mine)
        await self.passes(mine)
        self.assertEqual(self.items()[mine]["status"], "draft")
        self.assertEqual(self.service.status()["duplicates"], 1)
        # The issue closes: the screen alone (no check asked) judges it
        # again; nothing open matches, so it is queued.
        self.file(issue, status="closed")
        for _ in range(100):
            self.client.screen_feedback_queue()
            if self.items()[mine]["status"] != "draft":
                break
            await asyncio.sleep(0.02)
        released = self.items()[mine]
        self.assertEqual(released["status"], "approved")
        self.assertFalse(released["error"])

    async def test_one_producer_is_never_compared_with_itself(self):
        # Two typo reports on one map, the first filed: their subjects
        # tell them apart, however alike their templated text.
        first = self.note(self.typo(3))
        self.file(first)
        second = self.note(self.typo(5))
        await self.passes(second)
        self.assertEqual(self.items()[second]["status"], "approved")

    async def test_another_kind_is_never_compared(self):
        typo = self.note(self.typo(3, text=GATE_TEXT))
        self.file(typo)
        # The same words (only the kind and the producer differ).
        mine = self.note(self.lock_hint(title="Typo in the sign text at /town (3,4)"))
        await self.passes(mine)
        self.assertEqual(self.items()[mine]["status"], "approved")

    async def test_only_an_open_public_issue_matches(self):
        # Queued, fixed and closed reports, and a filed one without its
        # URL, match nothing; neither do other drafts.
        for index, (status, url) in enumerate((("approved", None), ("checking", None),
                                               ("fixed", ISSUE_URL), ("closed", ISSUE_URL),
                                               ("filed", None))):
            item = self.note(self.owner(f"{GATE_TEXT} Report number {'abcde'[index]}."))
            self.file(item, status=status, url=url)
        self.note(self.owner(f"{GATE_TEXT} Still a draft."))
        mine = self.note(self.lock_hint())
        await self.passes(mine)
        self.assertEqual(self.items()[mine]["status"], "approved")

    async def test_a_draft_with_no_verdict_is_queued_after_the_hold(self):
        issue = self.note(self.owner())
        self.file(issue)
        self.endpoint.gate = threading.Event()   # the endpoint hangs, never errs
        self.addCleanup(self.endpoint.gate.set)
        mine = self.note(self.lock_hint())
        with patch.object(embeddings, "HOLD_SECONDS", 0.3):
            self.client.screen_feedback_queue()
            self.assertEqual(self.items()[mine]["status"], "draft")
            await asyncio.sleep(0.4)
            self.client.screen_feedback_queue()
        self.assertEqual(self.items()[mine]["status"], "approved")
        self.endpoint.gate.set()

    async def test_the_owners_report_is_filed_and_the_chat_names_the_match(self):
        issue = self.note(self.lock_hint())
        self.file(issue)
        await self.say(GATE_TEXT, completion("", [("file_feedback", {
            "kind": "hint", "repo": "atrinik/content"})]), completion("Filed."))
        result = json.loads(self.gateway.requests[-1]["messages"][-1]["content"])
        self.assertTrue(result["filed"], result)
        self.assertEqual(result["near_duplicate_of"], issue)
        self.assertIn(f"looks like report #{issue}", result["note"])
        # Never held: her screen queues it as she asked.
        await self.passes(result["feedback"])
        self.assertEqual(self.items()[result["feedback"]]["status"], "approved")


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
