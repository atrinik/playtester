"""Text embeddings from the owner's local gateway: her memory, by meaning
(owner request, 2026-12-18; docs/LEARNING_AND_FEEDBACK.md 4.16).

An OpenAI-compatible endpoint the owner configures (``POST
{base}/v1/embeddings``, model ``nomic-embed-text:v1.5`` by default) turns
text into vectors. Four features read them, each only when the owner sets
``--embed-url``:

1. **Chat memory recall** (sera_chat.py): each Sera chat turn is given the
   past turns, her active owner guidance and her facts closest in meaning
   to the owner's message, beside the rolling summary.
2. **Lore and NPC search**: the lore books, scrolls and quest texts she
   read (her authored observations) and the NPC dialogue she saw. The
   ``search_knowledge`` read tool (controls.py, so the MCP server has it
   too), the interpreter's prompt and her model-made choices look up
   related text. Results sit under the untrusted-game-text wrapper.
3. **Feedback dedupe** (client.screen_feedback_queue): before the screen
   queues a draft of one of her producers for the filer, it is compared
   by meaning with the public issues still open (filed, with an issue
   URL) in the same repository and of the same kind, made by another
   producer (feedback.producer_key). A draft at least
   ``DUPLICATE_SIMILARITY`` alike is held as a draft, with the matched
   item in its ``error``, and judged again each pass: once its match is
   no longer an open filed issue it is queued as usual. The owner's own
   chat reports are never held (the chat only tells the model about a
   match). The exact fingerprint dedupe (feedback.note) is unchanged.
4. **Similar situations**: her fights, deaths and route failures (the
   fight, decision and route-event records) are embedded, so the
   Internals tab and the ``find_similar_situations`` read tool can show
   past situations like the current one. Read and inform only: nothing
   here decides a fight, a route or a feedback verdict beyond (3).

**Off without a URL.** ``Embeddings()`` (``OFF``) starts no thread, sends
nothing and stores nothing; every caller then behaves exactly as before
this module existed (``search`` returns None, ``feedback_verdicts`` {}).

**Threads.** One daemon thread (``sera-embeddings``) does every request,
database read and search. Nothing called on the event loop waits on it:
``offer``, ``feedback_verdicts``, ``watch_situation`` and ``status`` are
dictionary and deque operations under a lock, and ``search_async`` awaits
a future. ``search`` (and ``check_feedback``) block their caller, so they
refuse to run on a thread with a running event loop. Requests are batched
(``BATCH``), each with ``REQUEST_TIMEOUT``; an endpoint error backs off as
choices.py does (``BACKOFF_START`` doubling to ``BACKOFF_MAX``), and every
query meanwhile answers None at once. Queries go before indexing.

**Storage.** One row a source item in the ``embeddings`` table of her
memory (BotMemory): the vector normalised and packed as little-endian
float32, the model, a hash of the exact text sent (model, task prefix and
screened text), the screened text and a little metadata. At most
``CAPS[kind]`` rows a kind. A search scores the newest
``SEARCH_CANDIDATES`` rows of each kind asked for, in pure Python (a dot
product of normalised vectors). The sweep (``SWEEP_SECONDS``) embeds what
is missing or stale, at most ``SWEEP_BUDGET`` texts a sweep: a changed
model re-embeds everything, row by row, and a text already embedded with
the model (under any item) is reused, never sent again.

**Privacy.** Every text, queries included, is screened with her full
private-term set (client.feedback_private_terms: account, password,
access code, host, certificate pin, character, party and every player she
has seen; the persona's name kept, as sera_chat does), read on the event
loop, before it is sent or stored. A text the screen cannot clean is not
embedded. Long token-like runs (``SECRETISH``, unless the world's own map
paths hold exactly that run) and the endpoint's own key are replaced too.
The key is read once from an owner-only file (the interpreter's rules: 0400
or 0600, at most 4 KiB) and sent only in the Authorization header
(local_model.py: no proxy, no redirect).
"""

from __future__ import annotations

import array
import asyncio
import collections
import concurrent.futures
import hashlib
import json
import logging
import math
import operator
import re
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Collection, Iterable, Sequence

from . import local_model
from .local_model import Refused, RetryableError, Transport, urllib_transport

log = logging.getLogger(__name__)

DEFAULT_MODEL = "nomic-embed-text:v1.5"
CHAT, GUIDANCE, FACT, LORE, NPC, FEEDBACK, SITUATION = (
    "chat", "guidance", "fact", "lore", "npc", "feedback", "situation")
KINDS = (CHAT, GUIDANCE, FACT, LORE, NPC, FEEDBACK, SITUATION)
# Rows kept per kind (her memory's embeddings table).
CAPS = {CHAT: 3000, GUIDANCE: 500, FACT: 2000, LORE: 3000, NPC: 2000, FEEDBACK: 2000,
        SITUATION: 3000}
RECALL_KINDS = (CHAT, GUIDANCE, FACT)
KNOWLEDGE_KINDS = (LORE, NPC)
SITUATION_KINDS = (SITUATION,)
# Observation source kinds indexed as lore (facts.READING_SOURCES but NPC
# talk, which is never an observation: NPC dialogue is offered from her
# dialog windows instead).
LORE_SOURCES = ("book", "scroll", "journal")
# Her world knowledge (knowledge.py) indexed as lore; its NPC dialogue is
# offered live from her dialog windows (Embeddings.offer), as before.
KNOWLEDGE_LORE_KINDS = ("book", "sign", "painting", "item", "sight")
# Fact kinds never embedded: a door's spoken password is a spoiler, and
# the word must never sit near her own credentials.
FACT_KINDS_LEFT_OUT = frozenset({"password"})
FACT_STATUSES = frozenset({"candidate", "confirmed"})
# The newest rows of each kind a search scores.
SEARCH_CANDIDATES = 3000
BATCH = 32
REQUEST_TIMEOUT = 30.0
QUERY_TIMEOUT = 10.0
QUERY_LIMIT = 16
QUERY_CACHE = 128
SWEEP_SECONDS = 60.0
# The longest the idle worker sleeps between looks at its queues.
IDLE_SECONDS = 30.0
SWEEP_BUDGET = 256
OFFER_LIMIT = 256
CHECK_LIMIT = 64
BACKOFF_START = 15.0
BACKOFF_MAX = 600.0
ERROR_LIMIT = 160
# Characters of screened text embedded and stored: a longer reading is cut
# into at most CHUNKS pieces.
TEXT_CHARS = 1500
CHUNKS = 4
MIN_TEXT = 12
DIMS_LIMIT = 8192
# Terms are read on the event loop at most this often for queries; each
# sweep reads them afresh.
TERMS_SECONDS = 5.0
# Feedback dedupe: the similarity at which a draft is a near-duplicate
# (untuned: a guess to check against the real model), the statuses of the
# open public issues it is compared with, and how long the screen waits
# for a verdict before queueing a draft anyway.
DUPLICATE_SIMILARITY = 0.92
OPEN_ISSUE_STATUSES = frozenset({"filed", "filed-unlabelled"})
DEDUPE_STATUSES = frozenset({"draft", "needs-review"})
HOLD_SECONDS = 600.0
VERDICTS_KEPT = 4000
# The owner's chat reports (sera_chat.feedback_subject): never held.
OWNER_CHAT_SUBJECT = "owner-chat:"
# What a held draft's error says, so a pass knows its own note.
HELD_NOTE = "held: near-duplicate of feedback #"
# The Internals tab's similar situations: looked up again when her
# situation's text changes, or this long after the last lookup.
SITUATION_REFRESH = 300.0
SITUATION_HITS = 5
RECENT_SKIPS = 20
# The persona's name is never screened (sera_chat.PERSONA).
PERSONA = "Sera"
# A run that looks like a key or token: replaced before anything is sent.
SECRETISH = re.compile(r"[A-Za-z0-9+/=_-]{32,}")
SECRET_MARK = "<secret>"
_MARKUP = re.compile(r"\[/?[a-z]+(?:=[^\]]*)?\]", re.I)
_SPACE = re.compile(r"\s+")


class EmbeddingConfigError(local_model.ConfigError):
    """The configured embedding endpoint or key file cannot be used."""


def endpoint_url(base: str) -> str:
    """``{base}/v1/embeddings``; a base ending in /v1, or the full path,
    is kept."""
    return local_model.endpoint_url(base, label="embedding", error=EmbeddingConfigError,
                                    suffix="/embeddings")


# -- Text and vectors -------------------------------------------------------------

def model_input(model: str, text: str, role: str = "document") -> str:
    """What is sent for ``text``: nomic-embed models take a task prefix
    (``search_document:`` for what is stored, ``search_query:`` for a
    question)."""
    if model.casefold().startswith("nomic-embed"):
        return ("search_query: " if role == "query" else "search_document: ") + text
    return text


def text_hash(model: str, sent: str) -> str:
    """The key of one embedded text: its model and the exact input sent."""
    return hashlib.sha256(f"{model}\0{sent}".encode("utf-8")).hexdigest()


def plain(text: Any) -> str:
    """Game markup and runs of whitespace removed."""
    return _SPACE.sub(" ", _MARKUP.sub("", str(text or ""))).strip()


def map_runs(paths: Iterable[str]) -> frozenset[str]:
    """The key-like runs the world's own map paths hold: no secrets."""
    return frozenset(run for path in paths for run in SECRETISH.findall(path))


def _secretish(match: re.Match, known: Collection[str] = ()) -> str:
    run = match.group()
    if run in known:
        return run
    digits = sum(ch.isdigit() for ch in run)
    letters = sum(ch.isalpha() for ch in run)
    return SECRET_MARK if digits >= 4 and letters >= 4 else run


def scrub(text: str, known: Collection[str] = ()) -> str:
    """``text`` without its key-like runs; one in ``known`` (map_runs) stays."""
    return SECRETISH.sub(lambda match: _secretish(match, known), text)


def chunks(text: str, size: int = TEXT_CHARS, limit: int = CHUNKS) -> list[str]:
    """``text`` cut at spaces into at most ``limit`` pieces of about
    ``size`` characters."""
    out: list[str] = []
    rest = text
    while rest and len(out) < limit:
        if len(rest) <= size:
            out.append(rest)
            break
        cut = rest.rfind(" ", size // 2, size)
        cut = size if cut <= 0 else cut
        out.append(rest[:cut].strip())
        rest = rest[cut:].strip()
    return [piece for piece in out if piece]


def normalised(values: Sequence[float]) -> array.array | None:
    """``values`` as a unit float32 vector; None if empty, too long, not
    finite or zero."""
    if not 0 < len(values) <= DIMS_LIMIT:
        return None
    try:
        floats = [float(value) for value in values]
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(value) for value in floats):
        return None
    norm = math.sqrt(sum(value * value for value in floats))
    if not norm or not math.isfinite(norm):
        return None
    return array.array("f", (value / norm for value in floats))


def pack(vector: array.array) -> bytes:
    """Little-endian float32 bytes."""
    if sys.byteorder == "big":
        vector = array.array("f", vector)
        vector.byteswap()
    return vector.tobytes()


def unpack(blob: bytes) -> array.array:
    vector = array.array("f")
    vector.frombytes(blob[:len(blob) - len(blob) % 4])
    if sys.byteorder == "big":
        vector.byteswap()
    return vector


def similarity(a: Sequence[float], b: Sequence[float]) -> float:
    """The cosine of two normalised vectors (0 when their sizes differ)."""
    if len(a) != len(b):
        return 0.0
    return sum(map(operator.mul, a, b))


def parse_vectors(body: bytes, count: int) -> list[array.array]:
    """The normalised vectors of an embeddings answer, in input order.
    ValueError unless it holds exactly ``count`` valid vectors of one
    size."""
    reply = json.loads(body.decode("utf-8"))
    data = reply["data"]
    if not isinstance(data, list) or len(data) != count:
        raise ValueError("wrong number of embeddings")
    ordered: list[Any] = [None] * count
    for position, item in enumerate(data):
        index = item.get("index", position) if isinstance(item, dict) else None
        if not isinstance(index, int) or not 0 <= index < count or ordered[index] is not None:
            raise ValueError("bad embedding index")
        ordered[index] = item.get("embedding")
    vectors = []
    for values in ordered:
        if not isinstance(values, list):
            raise ValueError("not a vector")
        vector = normalised(values)
        if vector is None:
            raise ValueError("not a usable vector")
        vectors.append(vector)
    if len({len(vector) for vector in vectors}) > 1:
        raise ValueError("vectors of different sizes")
    return vectors


class Screen:
    """Her private terms (and the endpoint key) out of a text, as
    sera_chat.screen_for does: controls.Screen, the persona's name kept.
    ``clean`` gives None for a text the screen cannot clean or too short
    to mean anything. ``known``: the runs scrub leaves in (map_runs)."""

    def __init__(self, terms: Iterable[str], extra: Iterable[str] = (),
                 known: Collection[str] = ()):
        from .controls import Screen as ControlsScreen
        from .feedback import fold

        keep = PERSONA.casefold()
        names = [term for term in terms if term and fold(term) != keep]
        self.screen = ControlsScreen([*names, *(term for term in extra if term)])
        self.known = known

    def clean(self, text: Any, limit: int = TEXT_CHARS) -> str | None:
        from .controls import WITHHELD

        value = plain(text)
        if not value:
            return None
        screened = self.screen.text(value)
        if WITHHELD in screened:
            return None
        screened = scrub(screened, self.known)[:limit].strip()
        return screened if len(screened) >= MIN_TEXT else None

    def name(self, text: Any, limit: int = 120) -> str:
        """A short label (an NPC's or a book's name), screened: "" when the
        screen cannot clean it."""
        from .controls import WITHHELD

        value = plain(text)
        if not value:
            return ""
        screened = self.screen.text(value)
        return "" if WITHHELD in screened else scrub(screened, self.known)[:limit].strip()


@dataclass(frozen=True)
class Doc:
    """One source item to embed."""
    kind: str
    ref: str
    text: str
    at: float
    meta: dict[str, Any] = field(default_factory=dict)


# -- Sources (read on the worker thread) ---------------------------------------------

def chat_docs(memory: Any, character: str) -> list[Doc]:
    return [Doc(CHAT, str(turn["id"]), turn["text"], turn["at"],
                {"session": turn["session"], "role": turn["role"]})
            for turn in memory.sera_recent_turns(character, limit=CAPS[CHAT], timeout=5.0)]


def guidance_docs(store: Any, character: str = "") -> list[Doc] | None:
    """Her active owner guidance (guidance.py), as listed; None while the
    store is not loaded (for ``character``), when its empty list says
    nothing and must never prune her guidance vectors."""
    if store is None:
        return None
    loaded = str(store.loaded_for(timeout=5.0) or "")
    if not loaded or (character and loaded.casefold() != character.casefold()):
        return None
    from .guidance import ACTIVE

    return [Doc(GUIDANCE, str(row["id"]), str(row.get("text") or ""),
                float(row.get("created_at") or 0.0), {"kind": str(row.get("kind") or "")})
            for row in store.items(ended=0, timeout=5.0) if row.get("status") == ACTIVE]


def fact_docs(memory: Any, character: str) -> list[Doc]:
    """Her facts, never the interpreter's hypotheses (BotMemory.facts
    leaves them out) and never a password."""
    out = []
    for row in memory.facts(character, limit=CAPS[FACT], timeout=5.0):
        if row.get("kind") in FACT_KINDS_LEFT_OUT or row.get("status") not in FACT_STATUSES:
            continue
        text = f"{row.get('kind')}: {row.get('subject')} = {row.get('value')}"
        if row.get("detail"):
            text += f". {row['detail']}"
        out.append(Doc(FACT, str(row["id"]), text, float(row.get("updated_at") or 0.0),
                       {"fact_kind": str(row.get("kind") or ""),
                        "status": str(row.get("status") or ""),
                        "map": str(row.get("map") or "")}))
    return out


def lore_docs(memory: Any, character: str) -> list[Doc]:
    """Her authored readings and her world knowledge (knowledge.py: the
    generated books, signs, paintings and item stories the readings do not
    hold), each cut into at most CHUNKS pieces, newest first."""
    out = []
    for row in memory.reading_observations(character, LORE_SOURCES, limit=CAPS[LORE],
                                           timeout=5.0):
        title = plain(row.get("source_name"))
        for index, piece in enumerate(chunks(plain(row.get("text")))):
            out.append(Doc(LORE, f"{row['id']}:{index}",
                           (f"{title}: " if title else "") + piece,
                           float(row.get("last_at") or 0.0),
                           {"source": str(row.get("source_kind") or ""), "name": title,
                            "map": str(row.get("map") or ""), "observation": int(row["id"])}))
    reader = getattr(memory, "knowledge", None)
    if callable(reader):
        from . import knowledge
        for row in reader(character, kinds=KNOWLEDGE_LORE_KINDS, limit=CAPS[LORE],
                          timeout=5.0):
            if row.get("kind") == knowledge.BOOK and row.get("origin") == "authored":
                # Her authored readings above hold it already.
                continue
            out.extend(knowledge_docs(LORE, row))
    out.sort(key=lambda doc: doc.at, reverse=True)
    return out


def knowledge_docs(kind: str, row: dict[str, Any]) -> list[Doc]:
    """One knowledge row (knowledge.py) as docs of ``kind``."""
    title = plain(row.get("name"))
    return [Doc(kind, f"k{row['id']}:{index}", (f"{title}: " if title else "") + piece,
                float(row.get("last_at") or 0.0),
                {"source": str(row.get("kind") or ""), "name": title,
                 "map": str(row.get("map") or ""), "knowledge": int(row["id"])})
            for index, piece in enumerate(chunks(plain(row.get("text"))))]


def feedback_text(item: dict[str, Any]) -> str:
    """What the dedupe compares: the item's title and its excerpts (the
    owner's message, or the game text her producer quoted), never the
    body, whose versions and state are alike in every report."""
    try:
        evidence = json.loads(item.get("evidence_json") or "{}")
    except (TypeError, ValueError, RecursionError):
        evidence = {}
    excerpts = evidence.get("excerpts") if isinstance(evidence, dict) else None
    lines = [str(line) for line in excerpts if isinstance(line, str)] \
        if isinstance(excerpts, list) else []
    return "\n".join([str(item.get("title") or ""), *lines])[:TEXT_CHARS * 2]


def owner_report(item: dict[str, Any]) -> bool:
    """Whether a report is the owner's own, from the chat."""
    return str(item.get("subject") or "").startswith(OWNER_CHAT_SUBJECT)


def open_issue(item: dict[str, Any]) -> bool:
    """A public issue still open: filed, with its URL, not withheld."""
    return (item.get("status") in OPEN_ISSUE_STATUSES and bool(item.get("issue_url"))
            and not item.get("withheld"))


def comparable(draft: dict[str, Any], issue: dict[str, Any]) -> bool:
    """Whether ``draft`` may be a near-duplicate of ``issue``: an open
    issue of the same repository and kind, from another producer (their
    producer keys, feedback.producer_key, both known and different). One
    producer's two reports are never compared: their subjects (a sign, a
    door, a region) already tell them apart exactly, and their templated
    titles look alike."""
    mine, theirs = str(draft.get("producer") or ""), str(issue.get("producer") or "")
    return (int(draft["id"]) != int(issue["id"]) and open_issue(issue)
            and draft.get("repo") == issue.get("repo")
            and draft.get("kind") == issue.get("kind")
            and bool(mine) and bool(theirs) and mine != theirs)


def feedback_doc(item: dict[str, Any]) -> Doc:
    return Doc(FEEDBACK, str(item["id"]), feedback_text(item),
               float(item.get("last_seen") or item.get("updated_at") or 0.0),
               {"repo": str(item.get("repo") or ""), "status": str(item.get("status") or ""),
                "kind": str(item.get("kind") or "")})


def feedback_docs(memory: Any, character: str) -> list[Doc]:
    """Every open filed issue first (what drafts are compared with: never
    pruned however long ago it was seen), then the newest other items, at
    most CAPS[FEEDBACK] in all."""
    issues = [item for item in memory.feedback_dedupe_rows(
        character, statuses=OPEN_ISSUE_STATUSES, limit=CAPS[FEEDBACK], timeout=5.0)
        if open_issue(item)]
    ids = {int(item["id"]) for item in issues}
    others = [item for item in memory.feedback_dedupe_rows(
        character, limit=CAPS[FEEDBACK], timeout=5.0)
        if int(item["id"]) not in ids and not item.get("withheld")
        and item.get("status") != "withdrawn"]
    return [feedback_doc(item) for item in (*issues, *others)][:CAPS[FEEDBACK]]


# Situations: the decisions and route-event signals that are one.
DEATH_ACTIONS = frozenset({"death", "emergency-recall", "emergency-disengage"})
ROUTE_FAILURES = {"death": "a death on the way", "recall": "an emergency recall on the way",
                  "blocked": "an exit held by a pack",
                  "crossing_failed": "a crossing that failed"}
SITUATION_DAYS = 60


def fight_text(row: dict[str, Any]) -> str:
    return (f"Fight on {row.get('map')} at {row.get('feature') or 'open ground'}: "
            f"{row.get('peak_attackers')} attackers at once, "
            f"{row.get('ranged_attackers')} ranged, {row.get('hostiles_in_view')} hostiles "
            f"in view; {row.get('kills')} kills, {row.get('damage_taken')} damage taken in "
            f"{float(row.get('seconds') or 0):.0f} s; {row.get('outcome')}.")


def situation_docs(memory: Any, character: str, now: float) -> list[Doc]:
    """Her fights (the fight records), deaths and emergency recalls (the
    decision ledger) and route failures (route events)."""
    since = now - SITUATION_DAYS * 86400
    out = []
    for row in memory.fights(character, limit=CAPS[SITUATION] // 2, since=since,
                             timeout=5.0):
        out.append(Doc(SITUATION, f"fight:{row['id']}", fight_text(row), float(row["ended"]),
                       {"what": "fight", "map": str(row.get("map") or ""),
                        "outcome": str(row.get("outcome") or "")}))
    ledger = memory.load(character, "decisions", [], timeout=5.0)
    for record in ledger if isinstance(ledger, list) else ():
        if not isinstance(record, dict) or record.get("action") not in DEATH_ACTIONS:
            continue
        at = record.get("time")
        if not isinstance(at, (int, float)) or not math.isfinite(at) or at < since:
            continue
        what = "Death" if record["action"] == "death" else "Emergency escape"
        text = (f"{what} on {record.get('map')} while {record.get('task') or 'idle'}: "
                f"{record.get('detail') or record['action']}.")
        out.append(Doc(SITUATION, f"{record['action']}:{at:.3f}", text, float(at),
                       {"what": record["action"], "map": str(record.get("map") or "")}))
    for at, subject, signal, magnitude in memory.route_events(character, since=since,
                                                               timeout=5.0):
        if signal not in ROUTE_FAILURES:
            continue
        text = f"Route failure at {subject}: {ROUTE_FAILURES[signal]} ({magnitude:g})."
        out.append(Doc(SITUATION, f"route:{signal}:{subject}:{at:.3f}", text, at,
                       {"what": f"route-{signal}", "subject": subject}))
    out.sort(key=lambda doc: doc.at, reverse=True)
    return out[:CAPS[SITUATION]]


def current_situation(client: Any, engine: Any = None) -> str:
    """Her situation now, in the words her fight records use: the map, the
    creatures in view and her task, read from her state on the event loop,
    no I/O."""
    state = getattr(client, "state", None)
    if state is None:
        return ""
    game_map = getattr(state, "map", None)
    path = str(getattr(game_map, "path", "") or "")
    if not path:
        return ""
    try:
        creatures = len(game_map.targets)
    except Exception:
        creatures = 0
    task = ""
    if engine is not None:
        try:
            task = str(engine.running_context())
        except Exception:
            task = ""
    # Only what changes slowly (map, crowd, task): her health and target
    # would make every look a new lookup.
    return (f"Fight on {path}: {creatures} creatures in view" +
            (f"; while {task}" if task else "") + ".")


# -- The service ---------------------------------------------------------------------

@dataclass
class _Query:
    text: str
    kinds: tuple[str, ...]
    limit: int
    role: str
    min_score: float
    exclude: frozenset
    future: concurrent.futures.Future
    asked_at: float
    # After this (clock) its caller has stopped waiting: never sent.
    deadline: float = float("inf")
    # Score these names instead of her stored items (``nearest``).
    names: tuple[str, ...] = ()


def _done(future: concurrent.futures.Future, value: Any) -> None:
    """Resolve ``future``. Its callbacks run here, so never call it while
    holding the service's lock."""
    if not future.done():
        try:
            future.set_result(value)
        except concurrent.futures.InvalidStateError:
            pass   # cancelled by its caller meanwhile


class Embeddings:
    """Her embedding worker (module docstring). Without a ``url`` it is
    off: no thread, nothing sent or stored, every caller's own fallback."""

    def __init__(self, url: str = "", *, model: str = DEFAULT_MODEL, key: str = "",
                 store: Callable[[], Any] | None = None,
                 character: Callable[[], str] = lambda: "",
                 terms: Callable[[], Iterable[str]] | None = None,
                 guidance: Callable[[], Any] = lambda: None,
                 maps: Callable[[], Collection[str]] = tuple,
                 transport: Transport = urllib_transport,
                 clock: Callable[[], float] = time.time,
                 timeout: float = REQUEST_TIMEOUT, batch: int = BATCH,
                 sweep_seconds: float = SWEEP_SECONDS, sweep_budget: int = SWEEP_BUDGET):
        self.url = endpoint_url(url) if url.strip() else ""
        self.active = bool(self.url)
        self.model = (model.strip() or DEFAULT_MODEL) if self.active else ""
        self.__key = key
        self.store, self.character, self.guidance = store, character, guidance
        self.terms = terms
        # The world's map paths, and their runs (map_runs), by their number.
        self.maps = maps
        self._map_runs: tuple[int, frozenset[str]] = (0, frozenset())
        self.transport, self.clock, self.timeout = transport, clock, timeout
        self.batch = max(1, int(batch))
        self.sweep_seconds, self.sweep_budget = sweep_seconds, max(1, int(sweep_budget))
        # Never held while a future is resolved (``_done`` runs its
        # callbacks) or while the situation lock is held.
        self._lock = threading.Lock()
        self._situation_lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._queries: collections.deque[_Query] = collections.deque()
        self._offers: collections.deque[Doc] = collections.deque(maxlen=OFFER_LIMIT)
        # Feedback item ids waiting for a verdict, with their futures.
        self._checks: collections.OrderedDict[int, list] = collections.OrderedDict()
        # (item id, text hash) -> (verdict, matched id, similarity).
        self._verdicts: collections.OrderedDict[tuple, tuple] = collections.OrderedDict()
        self._asked: collections.OrderedDict[tuple, float] = collections.OrderedDict()
        self._query_cache: collections.OrderedDict[str, array.array] = collections.OrderedDict()
        self._name_vectors: dict[str, array.array] = {}
        self._refused: set[str] = set()
        self._held: set[tuple[int, int]] = set()
        self._screen: tuple[float, Screen | None] = (float("-inf"), None)
        self._situation: dict[str, Any] = {}
        self._situation_pending = False
        self.skips: collections.deque[dict[str, Any]] = collections.deque(maxlen=RECENT_SKIPS)
        self.counts: dict[str, dict[str, int]] = {}
        self.sent = self.embedded = self.reused = self.searches = self.withheld = 0
        self.dropped = self.errors = self.duplicates = 0
        self.last_error = ""
        self.last_error_at: float | None = None
        self.backoff_until: float | None = None
        self.last_sweep_at: float | None = None
        self._next_sweep = 0.0
        self._failures = 0
        if self.active and local_model.public_host(self.url):
            log.warning("embedding endpoint is a public address: her texts will leave the "
                        "machine; point it at a local or lab host")

    def __repr__(self) -> str:
        return f"Embeddings(model={self.model!r})" if self.active else "Embeddings(off)"

    # -- lifecycle --

    def start(self) -> None:
        if not self.active:
            return
        if self._thread is None or not self._thread.is_alive():
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="sera-embeddings",
                                            daemon=True)
            self._thread.start()

    def stop(self, timeout: float = 0.0) -> None:
        """Stop the worker; with ``timeout``, wait that long for it to end
        (its request in flight, if any, finishes first)."""
        self._stop.set()
        self._wake.set()
        with self._lock:
            queries, self._queries = list(self._queries), collections.deque()
            checks, self._checks = list(self._checks.values()), collections.OrderedDict()
        for query in queries:
            _done(query.future, None)
        for futures in checks:
            for future in futures:
                _done(future, None)
        thread = self._thread
        if timeout > 0 and thread is not None and thread is not threading.current_thread():
            thread.join(timeout)

    def down(self, now: float | None = None) -> bool:
        now = self.clock() if now is None else now
        return self.backoff_until is not None and now < self.backoff_until

    # -- the loop's side: never waits --

    def offer(self, kind: str, ref: str, text: str, meta: dict[str, Any] | None = None,
              at: float | None = None) -> None:
        """Index one text seen live (an NPC's dialog); the oldest offer is
        dropped when OFFER_LIMIT wait. A no-op when off."""
        if not self.active or kind not in KINDS or not text:
            return
        with self._lock:
            if len(self._offers) == self._offers.maxlen:
                self.dropped += 1
            self._offers.append(Doc(kind, str(ref), str(text)[:TEXT_CHARS * 2],
                                    self.clock() if at is None else at, dict(meta or {})))

    def submit(self, text: str, kinds: Iterable[str], *, limit: int = 8,
               role: str = "query", min_score: float = 0.0,
               exclude: Iterable[tuple[str, str]] = (),
               timeout: float | None = None,
               names: Iterable[str] = ()) -> concurrent.futures.Future:
        """Queue one search; its future gets the hits, or None (off, down,
        a full queue, a refused text or an endpoint error). After
        ``timeout`` the query is dropped unsent: its caller stopped
        waiting."""
        future: concurrent.futures.Future = concurrent.futures.Future()
        wanted = tuple(kind for kind in KINDS if kind in set(kinds))
        names = tuple(names)
        if not self.active or not str(text or "").strip() or \
                not (wanted or names) or self.down():
            _done(future, None)
            return future
        now = self.clock()
        deadline = now + timeout if timeout is not None else float("inf")
        dropped: list[_Query] = []
        with self._lock:
            while len(self._queries) >= QUERY_LIMIT:
                dropped.append(self._queries.popleft())
                self.dropped += 1
            self._queries.append(_Query(str(text), wanted, max(1, min(int(limit), 50)),
                                        role, float(min_score), frozenset(exclude), future,
                                        now, deadline, names))
        for query in dropped:
            _done(query.future, None)
        self._wake.set()
        return future

    async def search_async(self, text: str, kinds: Iterable[str], *, limit: int = 8,
                           role: str = "query", min_score: float = 0.0,
                           timeout: float = QUERY_TIMEOUT) -> list[dict[str, Any]] | None:
        """``submit``, awaited on the event loop at most ``timeout``."""
        future = self.submit(text, kinds, limit=limit, role=role, min_score=min_score,
                             timeout=timeout)
        try:
            return await asyncio.wait_for(asyncio.wrap_future(future), timeout)
        except (asyncio.TimeoutError, concurrent.futures.CancelledError):
            future.cancel()
            return None

    def search(self, text: str, kinds: Iterable[str], *, limit: int = 8, role: str = "query",
               min_score: float = 0.0, exclude: Iterable[tuple[str, str]] = (),
               timeout: float = QUERY_TIMEOUT) -> list[dict[str, Any]] | None:
        """``submit`` and wait at most ``timeout`` (the chat's, the
        interpreter's and the choices' threads). RuntimeError on a thread
        running an event loop: use ``search_async`` there."""
        _refuse_on_loop("search")
        if not self.active:
            return None
        future = self.submit(text, kinds, limit=limit, role=role, min_score=min_score,
                             exclude=exclude, timeout=timeout)
        try:
            return future.result(timeout)
        except (concurrent.futures.TimeoutError, concurrent.futures.CancelledError):
            future.cancel()
            return None

    def nearest(self, text: str, names: Iterable[str], *, limit: int = 5,
                timeout: float = REQUEST_TIMEOUT) -> list[str] | None:
        """The ``limit`` of ``names`` (places and people of the world) closest
        in meaning to ``text``; None when off or on any failure. Blocks its
        thread as ``search`` does."""
        _refuse_on_loop("nearest")
        future = self.submit(text, (), limit=limit, timeout=timeout, names=names)
        try:
            return future.result(timeout)
        except (concurrent.futures.TimeoutError, concurrent.futures.CancelledError):
            future.cancel()
            return None

    def related(self, text: str, *, limit: int = 3, exclude: Iterable[tuple[str, str]] = (),
                timeout: float = 5.0, chars: int = 400) -> list[dict[str, Any]]:
        """Lore and NPC text related to ``text``, short, for another model's
        prompt (the interpreter's, the choices'); [] when off or on any
        failure."""
        hits = self.search(text, KNOWLEDGE_KINDS, limit=limit, exclude=exclude,
                           timeout=timeout, min_score=0.3) or []
        return [{"source": hit["meta"].get("source") or hit["kind"],
                 "name": str(hit["meta"].get("name") or "")[:80],
                 "text": hit["text"][:chars], "similarity": hit["similarity"]}
                for hit in hits]

    def feedback_verdicts(self, items: Iterable[dict[str, Any]], now: float | None = None
                          ) -> dict[int, tuple[str, int | None, float | None]]:
        """The meaning dedupe's verdict for each draft of hers the screen
        would queue: ("duplicate", matched id, similarity), ("unique",
        ...), or ("hold", None, None) while the worker has not judged it
        (queued here; at most HOLD_SECONDS, then it passes as "timeout").
        The owner's chat reports get none. An endpoint that is down passes
        everything. {} when off."""
        if not self.active:
            return {}
        now = self.clock() if now is None else now
        out: dict[int, tuple[str, int | None, float | None]] = {}
        down = self.down(now)
        dropped: list = []
        with self._lock:
            for item in items:
                if (item.get("status") not in DEDUPE_STATUSES or item.get("withheld")
                        or owner_report(item)):
                    continue
                item_id = int(item["id"])
                key = (item_id, hashlib.sha256(feedback_text(item).encode()).hexdigest())
                found = self._verdicts.get(key)
                if found is not None:
                    out[item_id] = found
                    continue
                if down:
                    out[item_id] = ("endpoint-down", None, None)
                    continue
                first = self._asked.setdefault(key, now)
                while len(self._asked) > VERDICTS_KEPT:
                    self._asked.popitem(last=False)
                if now - first >= HOLD_SECONDS:
                    out[item_id] = ("timeout", None, None)
                    continue
                dropped += self._check_locked(item_id, None)
                out[item_id] = ("hold", None, None)
        for waiting in dropped:
            _done(waiting, None)
        self._wake.set()
        return out

    def forget_verdict(self, item: dict[str, Any], now: float | None = None) -> None:
        """Judge ``item`` afresh (its match is no longer an open issue): its
        cached verdict goes, and its wait starts again."""
        key = (int(item["id"]), hashlib.sha256(feedback_text(item).encode()).hexdigest())
        with self._lock:
            self._verdicts.pop(key, None)
            self._asked[key] = self.clock() if now is None else now

    def _check_locked(self, item_id: int, future: concurrent.futures.Future | None
                      ) -> list[concurrent.futures.Future]:
        """Queue a check (the lock held); returns the futures of the checks
        it dropped, to resolve once the lock is released."""
        futures = self._checks.setdefault(item_id, [])
        if future is not None:
            futures.append(future)
        self._checks.move_to_end(item_id)
        dropped: list[concurrent.futures.Future] = []
        while len(self._checks) > CHECK_LIMIT:
            _, old = self._checks.popitem(last=False)
            self.dropped += 1
            dropped += old
        return dropped

    def check_feedback(self, item_id: int, *, timeout: float = QUERY_TIMEOUT
                       ) -> tuple[str, int | None, float | None] | None:
        """One item's verdict now (the chat's file_feedback): blocks its
        thread at most ``timeout``; None when off, down or late. The screen
        reuses it."""
        _refuse_on_loop("check_feedback")
        if not self.active or self.down():
            return None
        future: concurrent.futures.Future = concurrent.futures.Future()
        with self._lock:
            dropped = self._check_locked(int(item_id), future)
        for waiting in dropped:
            _done(waiting, None)
        self._wake.set()
        try:
            return future.result(timeout)
        except (concurrent.futures.TimeoutError, concurrent.futures.CancelledError):
            future.cancel()
            return None

    def note_hold(self, item_id: int, matched: int, score: float) -> bool:
        """A draft the screen holds as a near-duplicate (for the
        dashboard); whether this hold is new."""
        key = (int(item_id), int(matched))
        with self._lock:
            if key in self._held:
                return False
            self._held.add(key)
            if len(self._held) > VERDICTS_KEPT:
                self._held.clear()
            self.duplicates += 1
            self.skips.append({"at": self.clock(), "item": int(item_id),
                               "matched": int(matched), "similarity": round(score, 3)})
            return True

    def note_release(self, item_id: int) -> None:
        """A held draft went back to its normal path."""
        with self._lock:
            self._held = {key for key in self._held if key[0] != int(item_id)}

    def watch_situation(self, text: str) -> dict[str, Any]:
        """The Internals tab's similar past situations for ``text`` (her
        situation now): the last lookup's, and a new lookup queued when
        the text changed or SITUATION_REFRESH passed. Never waits."""
        if not self.active:
            return {}
        now = self.clock()
        with self._situation_lock:
            last = dict(self._situation)
            stale = (last.get("text") != text or
                     now - float(last.get("at") or 0.0) >= SITUATION_REFRESH)
            ask = bool(text) and stale and not self._situation_pending
            if ask:
                self._situation_pending = True
        if ask:
            future = self.submit(text, SITUATION_KINDS, limit=SITUATION_HITS + 1,
                                 role="document", timeout=QUERY_TIMEOUT)

            def settle(done: concurrent.futures.Future) -> None:
                # Runs wherever the future is resolved: only the situation
                # lock, never the service's.
                hits = done.result() if not done.cancelled() else None
                with self._situation_lock:
                    self._situation_pending = False
                    if hits is not None:
                        self._situation = {"text": text, "at": self.clock(),
                                           "hits": hits[:SITUATION_HITS]}
            future.add_done_callback(settle)
        with self._situation_lock:
            return {**last, "pending": self._situation_pending}

    def status(self) -> dict[str, Any]:
        """The dashboard's readout, in memory only (never the URL or key)."""
        if not self.active:
            return {"active": False, "model": "", "queue": 0, "checks": 0, "offers": 0,
                    "sent": 0, "embedded": 0, "reused": 0, "searches": 0, "withheld": 0,
                    "dropped": 0, "errors": 0, "duplicates": 0, "last_error": "",
                    "last_error_at": None, "backoff_until": None, "last_sweep_at": None,
                    "counts": {}, "caps": dict(CAPS), "skips": [], "situation": {}}
        with self._situation_lock:
            situation = {**self._situation, "pending": self._situation_pending}
        with self._lock:
            return {"active": True, "model": self.model, "queue": len(self._queries),
                    "queue_limit": QUERY_LIMIT, "checks": len(self._checks),
                    "offers": len(self._offers), "sent": self.sent,
                    "embedded": self.embedded, "reused": self.reused,
                    "searches": self.searches, "withheld": self.withheld,
                    "dropped": self.dropped, "errors": self.errors,
                    "duplicates": self.duplicates, "last_error": self.last_error,
                    "last_error_at": self.last_error_at,
                    "backoff_until": self.backoff_until if self.down() else None,
                    "last_sweep_at": self.last_sweep_at,
                    "counts": {kind: dict(value) for kind, value in self.counts.items()},
                    "caps": dict(CAPS), "threshold": DUPLICATE_SIMILARITY,
                    "skips": list(reversed(self.skips)),
                    "situation": situation}

    # -- the thread's side --

    def _run(self) -> None:
        from .planner import _block_signals
        _block_signals()
        while not self._stop.is_set():
            try:
                waited = self.step()
            except sqlite3.Error as error:
                self._error(f"memory unavailable ({type(error).__name__})", backoff=False)
                waited = 5.0
            except Exception:   # the worker never ends itself
                log.exception("embeddings step failed")
                waited = BACKOFF_START
            if waited > 0:
                self._wake.wait(waited)
                self._wake.clear()

    def step(self) -> float:
        """One piece of work, queries first; how long to wait for the next."""
        now = self.clock()
        if self.down(now):
            self._fail_waiting()
            return min(IDLE_SECONDS, self.backoff_until - now)
        if self._answer_queries():
            return 0.0
        if self._judge_feedback():
            return 0.0
        if now >= self._next_sweep:
            self._next_sweep = now + self.sweep_seconds
            self.sweep()
            return 0.0
        return min(IDLE_SECONDS, max(0.05, self._next_sweep - now))

    def _fail_waiting(self) -> None:
        """Nothing waits on a down endpoint: queries answer None, checks
        too (the screen's own hold passes their drafts)."""
        with self._lock:
            queries, self._queries = list(self._queries), collections.deque()
            checks, self._checks = list(self._checks.values()), collections.OrderedDict()
        for query in queries:
            _done(query.future, None)
        for futures in checks:
            for future in futures:
                _done(future, None)

    def screen(self, *, fresh: bool = False) -> Screen:
        """Her private-term screen (``terms``, read on the event loop),
        reused TERMS_SECONDS unless ``fresh``. Refused when unreadable:
        nothing is then sent or stored."""
        at, found = self._screen
        if found is not None and not fresh and time.monotonic() - at < TERMS_SECONDS:
            return found
        if self.terms is None:
            raise Refused("her private terms are not wired")
        try:
            terms = list(self.terms())
        except Exception as error:
            raise Refused(f"her private terms are unreadable ({type(error).__name__})"
                          ) from None
        maps = self.maps() or ()
        if len(maps) != self._map_runs[0]:
            self._map_runs = (len(maps), map_runs(list(maps)))
        found = Screen(terms, [self.__key], self._map_runs[1])
        self._screen = (time.monotonic(), found)
        return found

    def embed(self, texts: Sequence[str]) -> list[array.array]:
        """Vectors of ``texts`` (already screened and prefixed), BATCH at a
        time. RetryableError or Refused as local_model.post raises them,
        RetryableError for an answer that is no embeddings list."""
        vectors: list[array.array] = []
        for start in range(0, len(texts), self.batch):
            part = list(texts[start:start + self.batch])
            self.sent += 1
            body = local_model.post(self.transport, self.url, self.__key,
                                    {"model": self.model, "input": part}, self.timeout,
                                    label="embedding")
            try:
                vectors += parse_vectors(body, len(part))
            except (ValueError, KeyError, TypeError, AttributeError, UnicodeDecodeError,
                    RecursionError):
                raise RetryableError("answer was not an embeddings list") from None
            self.embedded += len(part)
        return vectors

    def _ok(self) -> None:
        self._failures = 0
        self.backoff_until = None

    def _error(self, message: str, *, backoff: bool = True) -> None:
        self.errors += 1
        self.last_error, self.last_error_at = message[:ERROR_LIMIT], self.clock()
        if backoff:
            self._failures += 1
            delay = min(BACKOFF_MAX, BACKOFF_START * 2 ** (self._failures - 1))
            self.backoff_until = self.clock() + delay
            log.warning("embeddings: %s; next try in %.0f s", self.last_error, delay)
        else:
            log.info("embeddings: %s", self.last_error)

    # queries

    def _answer_queries(self) -> bool:
        now = self.clock()
        with self._lock:
            taken = [self._queries.popleft() for _ in range(min(len(self._queries),
                                                                self.batch))]
        # A query its caller stopped waiting for (cancelled, or past its
        # deadline) is never sent.
        queries = [query for query in taken
                   if not query.future.done() and now < query.deadline]
        late = [query for query in taken if query not in queries]
        if late:
            with self._lock:
                self.dropped += len(late)
            for query in late:
                _done(query.future, None)
        if not taken:
            return False
        if not queries:
            return True
        try:
            self._answer(queries)
        except (RetryableError, Refused) as error:
            self._error(str(error), backoff=isinstance(error, RetryableError))
            for query in queries:
                _done(query.future, None)
        except Exception:
            for query in queries:
                _done(query.future, None)
            raise
        return True

    def _answer(self, queries: list[_Query]) -> None:
        memory = self.store() if self.store is not None else None
        character = self.character() if memory is not None else ""
        screen = self.screen()
        vectors: dict[int, array.array] = {}
        sends: list[tuple[int, str, str]] = []
        for index, query in enumerate(queries):
            clean = screen.clean(query.text)
            if clean is None or not character:
                self.withheld += clean is None
                _done(query.future, None if clean is None else [])
                continue
            sent = model_input(self.model, clean, query.role)
            digest = text_hash(self.model, sent)
            cached = self._query_cache.get(digest)
            if cached is not None:
                self._query_cache.move_to_end(digest)
                vectors[index] = cached
                self.reused += 1
            else:
                sends.append((index, sent, digest))
        if sends:
            made = self.embed([sent for _, sent, _ in sends])
            self._ok()
            for (index, _, digest), vector in zip(sends, made):
                vectors[index] = vector
                self._query_cache[digest] = vector
                while len(self._query_cache) > QUERY_CACHE:
                    self._query_cache.popitem(last=False)
        for index, vector in vectors.items():
            query = queries[index]
            self.searches += 1
            if query.names:
                _done(query.future, self._closest(vector, query.names, query.limit, screen))
                continue
            hits = self._score(memory, character, vector, query.kinds, query.limit,
                               query.min_score, query.exclude)
            _done(query.future, self._rescreen(hits, screen))

    def _closest(self, vector: array.array, names: Sequence[str], limit: int,
                 screen: Screen) -> list[str]:
        """The names closest to ``vector``. Their vectors stay in memory; a
        name her screen changes (a player's too) is left out."""
        names = [name for name in names if screen.name(name) == name]
        fresh = [name for name in names if name not in self._name_vectors]
        for start in range(0, len(fresh), self.batch):   # each kept though a later one fails
            part = fresh[start:start + self.batch]
            self._name_vectors.update(zip(part, self.embed(
                [model_input(self.model, name) for name in part])))
            self._ok()
        return sorted(names, key=lambda name: (
            -similarity(vector, self._name_vectors[name]), name))[:limit]

    @staticmethod
    def _rescreen(hits: list[dict[str, Any]], screen: Screen) -> list[dict[str, Any]]:
        """Hits screened again with her current terms (a player seen since
        a text was stored): a text that no longer screens clean is left
        out, a name that does not is blanked."""
        out = []
        for hit in hits:
            text = screen.clean(hit["text"], limit=TEXT_CHARS * 2)
            if text is None:
                continue
            meta = dict(hit.get("meta") or {})
            if meta.get("name"):
                meta["name"] = screen.name(meta["name"])
            out.append({**hit, "text": text, "meta": meta})
        return out

    def _score(self, memory: Any, character: str, vector: array.array, kinds: Sequence[str],
               limit: int, min_score: float, exclude: frozenset,
               refs: Iterable[str] | None = None) -> list[dict[str, Any]]:
        """The best ``limit`` stored items of ``kinds`` for ``vector``."""
        scored = []
        for row in memory.embedding_candidates(character, self.model, kinds,
                                               limit=SEARCH_CANDIDATES, refs=refs,
                                               timeout=5.0):
            if (row["kind"], row["ref"]) in exclude:
                continue
            score = similarity(vector, unpack(row["vector"]))
            if score >= min_score:
                scored.append((score, row))
        scored.sort(key=lambda pair: (-pair[0], -pair[1]["at"]))
        return [{"kind": row["kind"], "ref": row["ref"], "similarity": round(score, 4),
                 "text": row["text"], "at": row["at"], "meta": row["meta"]}
                for score, row in scored[:limit]]

    # feedback

    def _judge_feedback(self) -> bool:
        with self._lock:
            wanted = list(self._checks.items())[:self.batch]
            for item_id, _ in wanted:
                self._checks.pop(item_id, None)
        if not wanted:
            return False
        futures = {item_id: list(waiting) for item_id, waiting in wanted}
        try:
            verdicts = self.judge([item_id for item_id, _ in wanted])
        except (RetryableError, Refused) as error:
            self._error(str(error), backoff=isinstance(error, RetryableError))
            verdicts = {}
        except Exception:
            for waiting in futures.values():
                for future in waiting:
                    _done(future, None)
            raise
        for item_id, waiting in futures.items():
            for future in waiting:
                _done(future, verdicts.get(item_id))
        return True

    def judge(self, item_ids: Sequence[int]) -> dict[int, tuple[str, int | None, float | None]]:
        """Verdicts for drafts (thread): each compared only with the open
        public issues it is ``comparable`` with; never with queued items or
        other drafts."""
        memory = self.store() if self.store is not None else None
        character = self.character() if memory is not None else ""
        if not character:
            return {}
        wanted = memory.feedback_dedupe_rows(character, ids=item_ids, timeout=5.0)
        issues = [row for row in memory.feedback_dedupe_rows(
            character, statuses=OPEN_ISSUE_STATUSES, limit=CAPS[FEEDBACK], timeout=5.0)
            if open_issue(row)]
        vectors = self.index([feedback_doc(row) for row in (*wanted, *issues)],
                             budget=None)
        verdicts: dict[int, tuple[str, int | None, float | None]] = {}
        for row in wanted:
            item_id = int(row["id"])
            key = (item_id, hashlib.sha256(feedback_text(row).encode()).hexdigest())
            mine = vectors.get(str(item_id))
            verdict: tuple = ("unique", None, None)
            if row["status"] in DEDUPE_STATUSES and not row["withheld"] and mine is not None:
                best, matched = 0.0, None
                for issue in issues:
                    theirs = vectors.get(str(issue["id"]))
                    if theirs is None or not comparable(row, issue):
                        continue
                    score = similarity(mine, theirs)
                    if score > best:
                        best, matched = score, int(issue["id"])
                if matched is not None:
                    verdict = ("duplicate" if best >= DUPLICATE_SIMILARITY else "unique",
                               matched, round(best, 4))
            verdicts[item_id] = verdict
            with self._lock:
                self._verdicts[key] = verdict
                while len(self._verdicts) > VERDICTS_KEPT:
                    self._verdicts.popitem(last=False)
        return verdicts

    # indexing

    def index(self, docs: Sequence[Doc], *, budget: int | None) -> dict[str, array.array]:
        """Embed and store what of ``docs`` is missing or stale (another
        model, a changed text), at most ``budget`` new texts (None: all);
        the vector of every doc stored now, by ref, for one kind's docs."""
        memory = self.store() if self.store is not None else None
        character = self.character() if memory is not None else ""
        if not docs or not character:
            return {}
        screen = self.screen()
        prepared: list[tuple[Doc, str, str, str]] = []
        for doc in docs:
            clean = screen.clean(doc.text)
            if clean is None:
                self.withheld += 1
                continue
            sent = model_input(self.model, clean, "document")
            prepared.append((doc, clean, sent, text_hash(self.model, sent)))
        by_kind: dict[str, dict[str, tuple[str, str]]] = {}
        for kind in {doc.kind for doc, *_ in prepared}:
            by_kind[kind] = memory.embedding_index(
                character, kind, [doc.ref for doc, *_ in prepared if doc.kind == kind],
                timeout=5.0)
        fresh = [(doc, digest) for doc, _, _, digest in prepared
                 if by_kind[doc.kind].get(doc.ref) == (self.model, digest)]
        missing = [entry for entry in prepared
                   if by_kind[entry[0].kind].get(entry[0].ref) != (self.model, entry[3])
                   and entry[3] not in self._refused]
        reuse = memory.embedding_vectors_by_hash(
            character, self.model, {digest for *_, digest in missing}, timeout=5.0)
        rows: list[dict[str, Any]] = []
        vectors: dict[str, array.array] = {}
        to_send: list[tuple[Doc, str, str, str]] = []
        seen: dict[str, array.array] = {}
        for entry in missing:
            doc, clean, sent, digest = entry
            if digest in reuse:
                vector = unpack(reuse[digest])
                self.reused += 1
                rows.append(self._row(doc, clean, digest, vector))
                vectors[doc.ref] = vector
            elif digest not in {item[3] for item in to_send}:
                if budget is None or len(to_send) < budget:
                    to_send.append(entry)
        try:
            for start in range(0, len(to_send), self.batch):
                if self._queries and start:
                    # A query waits for at most one batch.
                    self._answer_queries()
                part = to_send[start:start + self.batch]
                for piece, made in self._embed_part(part):
                    for (doc, clean, _, digest), vector in zip(piece, made):
                        seen[digest] = vector
                        rows.append(self._row(doc, clean, digest, vector))
                        vectors[doc.ref] = vector
        finally:
            # A text two docs share is sent once; what was embedded before
            # an endpoint error is kept.
            for doc, clean, sent, digest in missing:
                if doc.ref not in vectors and digest in seen:
                    rows.append(self._row(doc, clean, digest, seen[digest]))
                    vectors[doc.ref] = seen[digest]
            if rows:
                memory.store_embeddings(character, rows, model=self.model, caps=CAPS,
                                        timeout=5.0)
        for kind in sorted({doc.kind for doc, _ in fresh}):
            for row in memory.embedding_candidates(
                    character, self.model, [kind], limit=CAPS[kind],
                    refs=[doc.ref for doc, _ in fresh if doc.kind == kind], timeout=5.0):
                vectors.setdefault(row["ref"], unpack(row["vector"]))
        return vectors

    def _embed_part(self, part: list[tuple[Doc, str, str, str]]
                    ) -> list[tuple[list, list[array.array]]]:
        """One batch's vectors, as (entries, vectors) pieces. A batch the
        endpoint refuses is tried again one text at a time, once: only the
        texts it refuses alone are never sent again this run."""
        try:
            made = self.embed([sent for _, _, sent, _ in part])
        except Refused as refusal:
            self._error(str(refusal), backoff=False)
            if len(part) == 1:
                self._refuse(part)
                return []
            out = []
            for entry in part:
                try:
                    out.append(([entry], self.embed([entry[2]])))
                except Refused:
                    self._refuse([entry])
            if out:
                self._ok()
            return out
        self._ok()
        return [(part, made)]

    def _refuse(self, entries: list[tuple[Doc, str, str, str]]) -> None:
        # This text, not the endpoint: never sent again this run.
        self._refused.update(digest for *_, digest in entries)
        if len(self._refused) > VERDICTS_KEPT:
            self._refused.clear()

    def _row(self, doc: Doc, clean: str, digest: str, vector: array.array) -> dict[str, Any]:
        meta = dict(doc.meta)
        if meta.get("name"):
            # An NPC's or a book's name is screened like its text.
            meta["name"] = self.screen().name(meta["name"])
        return {"kind": doc.kind, "ref": doc.ref, "model": self.model, "text_hash": digest,
                "at": doc.at, "dims": len(vector), "vector": pack(vector), "text": clean,
                "meta": meta}

    def sources(self, memory: Any, character: str,
                offers: list[Doc]) -> list[tuple[str, list[Doc]]]:
        """Every source as (kind, docs), in the order the sweep's budget
        serves them; the live NPC offers first. A source that fails is left
        out (and so never pruned)."""
        lists: list[tuple[str, list[Doc]]] = [(NPC, [doc for doc in offers
                                                     if doc.kind == NPC])]
        readers: list[tuple[str, Callable[[], list[Doc]]]] = [
            (FEEDBACK, lambda: feedback_docs(memory, character)),
            (CHAT, lambda: chat_docs(memory, character)),
            (FACT, lambda: fact_docs(memory, character)),
            (SITUATION, lambda: situation_docs(memory, character, self.clock())),
            (LORE, lambda: lore_docs(memory, character)),
        ]
        store = self.guidance()
        if store is not None:
            readers.insert(1, (GUIDANCE, lambda: guidance_docs(store, character)))
        for kind, read in readers:
            try:
                docs = read()
                if docs is None:
                    # Not readable now (guidance not loaded): neither
                    # indexed nor pruned.
                    continue
                lists.append((kind, docs))
            except sqlite3.Error:
                raise
            except Exception:
                log.exception("embeddings: a source failed; the rest go on")
        return lists

    def sweep(self) -> int:
        """Embed what is missing or stale, at most ``sweep_budget`` texts;
        then refresh the counts. Returns the texts sent."""
        memory = self.store() if self.store is not None else None
        character = self.character() if memory is not None else ""
        if not character:
            return 0
        try:
            self.screen(fresh=True)
        except Refused as error:
            self._error(str(error), backoff=False)
            return 0
        before = self.embedded
        with self._lock:
            offers, self._offers = list(self._offers), collections.deque(maxlen=OFFER_LIMIT)
        offered = False
        try:
            lists = self.sources(memory, character, offers)
            for kind, docs in lists:
                # Rows whose source is gone (a deleted fact, ended
                # guidance, a reading or fight past its window) go, so
                # they never evict current ones. NPC text has no source
                # but the live offers: kept to its cap.
                if kind != NPC:
                    memory.prune_embeddings(character, kind,
                                            [doc.ref for doc in docs[:CAPS[kind]]],
                                            timeout=5.0)
            for kind, docs in lists:
                left = self.sweep_budget - (self.embedded - before)
                if left <= 0 or self.down():
                    break
                # Newest first, never more than the kind keeps: what the
                # cap prunes is never sent again.
                self.index(docs[:CAPS[kind]], budget=left)
                offered = offered or kind == NPC
        except (RetryableError, Refused) as error:
            self._error(str(error), backoff=isinstance(error, RetryableError))
        finally:
            if not offered and offers:
                # The live NPC offers are tried again at the next sweep
                # (an endpoint error, or her memory unavailable).
                with self._lock:
                    for doc in reversed(offers):
                        if len(self._offers) < OFFER_LIMIT:
                            self._offers.appendleft(doc)
        self.last_sweep_at = self.clock()
        counts = memory.embedding_counts(character, self.model, timeout=5.0)
        with self._lock:
            self.counts = counts
        return self.embedded - before


def _refuse_on_loop(name: str) -> None:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    raise RuntimeError(f"embeddings.{name} blocks: never call it on the event loop")


def loop_terms(client: Any, loop: asyncio.AbstractEventLoop,
               timeout: float = 5.0) -> Callable[[], list[str]]:
    """Her full private terms (client.feedback_private_terms), read on the
    event loop from the worker thread."""

    def read() -> list[str]:
        async def terms() -> list[str]:
            return list(client.feedback_private_terms())
        return asyncio.run_coroutine_threadsafe(terms(), loop).result(timeout)
    return read


def build(url: str, *, model: str = DEFAULT_MODEL, key_file: Path | None = None,
          store: Callable[[], Any] | None = None,
          character: Callable[[], str] = lambda: "",
          terms: Callable[[], Iterable[str]] | None = None,
          guidance: Callable[[], Any] = lambda: None,
          maps: Callable[[], Collection[str]] = tuple) -> Embeddings:
    """The service the configuration asks for: off with no URL. Raises
    EmbeddingConfigError for an unusable URL or key file."""
    if not str(url or "").strip():
        return OFF
    key = (local_model.read_key_file(key_file, label="embedding", error=EmbeddingConfigError)
           if key_file is not None else "")
    return Embeddings(url, model=model, key=key, store=store, character=character,
                      terms=terms, guidance=guidance, maps=maps)


def service(client: Any) -> Embeddings:
    """The client's service; the off one when it has none."""
    found = getattr(client, "embeddings", None)
    return found if isinstance(found, Embeddings) else OFF


# The service an object without one uses: off.
OFF = Embeddings()
