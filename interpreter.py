"""The optional offline interpreter: free prose no parser explained, read by
a local model into hypotheses.

docs/LEARNING_AND_FEEDBACK.md 4.3.3, phase F17 ("F17 as built" there).
It is **off by default**: ``NullInterpreter`` is what the client holds
until the owner configures an endpoint, and it starts no thread and sends
nothing. ``LocalInterpreter`` talks to an OpenAI-compatible local endpoint
the owner configures (``POST {base}/v1/chat/completions``):

- **Input.** Her NPC talk (below), and only her stored readings that are ``authored = 1``, of the
  reading kinds (books, scrolls, NPC talk, quest descriptions), read by
  the current deterministic parser set (``facts.VERSION``) with no
  deterministic fact citing them. Each is answered at most once per model
  and prompt version (``observations.interpreted_by``). The text is cut to
  ``INPUT_CHARACTERS``. NPC talk is no observation (observations.py), so it
  comes from her world knowledge (knowledge.py: the dialog pages the server
  sent her, screened with her private terms), marked in
  ``knowledge.interpreted_by``. It is only ever backlog: read after the
  readings and at the backlog's pace, and only when the background readers'
  shared gate is free (``local_model.BackgroundGate``).
- **Off the event loop.** One daemon thread sends one request at a time
  (``REQUEST_TIMEOUT`` each) from a bounded queue of reading ids
  (``QUEUE_LIMIT``, the oldest dropped). ``offer`` is the only call the
  game makes: a lock and a deque append, never I/O. When the queue is
  empty the thread fills it from her memory (``BACKLOG_SECONDS``), so a
  dropped or failed reading is tried later. Live readings go first; after
  each backlog reading it answers, the next backlog reading waits
  ``BACKLOG_PACE_SECONDS``, so a long backlog never holds the gateway the
  chat and choices share. Errors that say more about the
  endpoint than the reading (no connection, a broken response, a timeout,
  401/403/404/405/408/415/429, 3xx, 5xx, a 200 that is no chat completion)
  back off exponentially up to ``BACKOFF_MAX`` and leave the reading
  unanswered. Another 4xx, or an answer cut at the token limit, is a
  refusal of that reading: it backs off too, and once some reading was
  answered through the endpoint, a third refusal skips the reading. An
  answer that is reasoning only, cut at the token limit
  (``local_model.NoAnswer``), answers the reading with nothing
  (``NO_ANSWER``): no back-off, no error. Every database call goes through her ``BotMemory``,
  one connection per call.
- **Output.** Strict JSON (``response_format`` with a JSON schema, then
  validation here). A fact is kept only if its kind is one of
  ``KINDS``, the name it gives appears in the text and is one she knows
  (the names ``facts.parse`` matches, ``AuthoredContent.names``); anything
  else is discarded. Kept facts are ``facts.Fact`` rows with
  ``parser = "llm/<model>/<prompt version>"`` and confidence at most
  ``facts.HYPOTHESIS_CONFIDENCE``.
- **Hypotheses only.** ``BotMemory.facts`` leaves them out unless asked,
  ``BotMemory.hypotheses`` reads them; nothing that opens a route, files
  feedback, fights or judges a hint's clarity reads them.

The key is read once from an owner-only file, is sent only in the
``Authorization`` header (no proxy, no redirect), and is never logged,
shown or stored. The owner points the URL at a local or lab host; a public
IP literal gets a warning at start (names are not resolved).
"""

from __future__ import annotations

import collections
import json
import logging
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, Collection, Protocol, Sequence

from . import facts as fact_parsers
from . import local_model
# The shared endpoint client (local_model.py), under the names this module
# always had.
from .local_model import (ENDPOINT_ERRORS, KEY_FILE_LIMIT, Refused, RetryableError,
                          Transport, TruncatedAnswer, answer_text, public_host,
                          urllib_transport)
from .observations import MARKUP, normalize

log = logging.getLogger(__name__)

# p2 (the larger MAX_TOKENS and no "think" field): every reading is read
# once more, so those the old budget cut and skipped as answered under p1
# get a real answer.
PROMPT_VERSION = "p2"
DEFAULT_MODEL = "medium"
# Reading kinds sent (facts.READING_SOURCES): books, scrolls, NPC talk and
# quest descriptions. Lock texts are short and the parsers cover them.
SOURCES = fact_parsers.READING_SOURCES
# The fact kinds a hypothesis may have: each names something she knows.
KINDS = ("key-name", "key-holder", "weakness", "immunity", "quest-part")
QUEUE_LIMIT = 50
REQUEST_TIMEOUT = 120.0
# The model's context is 16k tokens: about 12k characters of text fit with
# the prompt and the answer.
INPUT_CHARACTERS = 12_000
# The answer (at most FACTS_PER_READING claims, about 1k tokens) and
# qwen3's reasoning before it (some 300 to 1,500 tokens: the gateway
# cannot turn it off), within the 16k context and REQUEST_TIMEOUT.
MAX_TOKENS = 2560
FACTS_PER_READING = 10
BACKOFF_START = 15.0
BACKOFF_MAX = 600.0
# How often an empty queue is filled from her memory.
BACKLOG_SECONDS = 60.0
# After answering a backlog reading (one _fill queued, not a live offer),
# the next backlog reading waits this long: a backlog (the p2 re-read is
# her whole one) never holds the gateway and model, which choices and the
# chat share, for hours back to back. Live readings go first, at once.
BACKLOG_PACE_SECONDS = 5.0
# A reading the endpoint refuses (HTTP 4xx other than 401, 403, 404, 405,
# 408, 415 and 429, or an answer cut at the token limit) this many times is
# marked answered, so it never blocks
# the rest; only once some reading was answered through this endpoint since
# start, so a 400 for a request field it refuses never skips readings.
REFUSALS_PER_READING = 3
ERROR_LIMIT = 160
# Related texts (embeddings.py, when on) added to a prompt as context.
RELATED_TEXTS = 3
RELATED_CHARS = 400
RELATED_QUERY_CHARS = 1000
# The dashboard's recent readings: what each answer kept and discarded.
RECENT_LIMIT = 20
RECENT_FACTS = 5
RECENT_NAME_CHARACTERS = 80
_MODEL_TAG = re.compile(r"[^A-Za-z0-9._:-]+")

SYSTEM_PROMPT = (
    "You read one text from a fantasy role-playing game: a book, a scroll, "
    "what a non-player character said, or a quest description. List only "
    "facts the text states plainly:\n"
    "- key-name: the name of a key or item that opens something;\n"
    "- key-holder: a creature or character said to hold or guard a key;\n"
    "- weakness / immunity: a creature that is weak to, or immune to, an "
    "attack type (give the creature as name and the attack type as attack);\n"
    "- quest-part: a named place, item or character a quest step needs.\n"
    "Copy each name exactly as the text writes it, and quote the sentence "
    "it comes from. Do not guess or invent. If the text states none, answer "
    'with an empty list. Answer only with JSON: {"facts": [{"kind": ..., '
    '"name": ..., "attack": ..., "quote": ..., "confidence": 0..1}]}.')

RESPONSE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["facts"],
    "properties": {"facts": {
        "type": "array",
        "maxItems": FACTS_PER_READING,
        "items": {
            "type": "object",
            "additionalProperties": False,
            "required": ["kind", "name", "attack", "quote", "confidence"],
            "properties": {
                "kind": {"type": "string", "enum": list(KINDS)},
                "name": {"type": "string"},
                "attack": {"type": "string"},
                "quote": {"type": "string"},
                "confidence": {"type": "number"},
            },
        },
    }},
}


class Interpreter(Protocol):
    """What the client holds (``AtrinikClient.interpreter``)."""

    def offer(self, character: str, observation_id: int) -> None:
        """Queue one stored reading; never blocks, never fails play."""

    def status(self) -> dict[str, Any]:
        """The dashboard indicator, from in-memory counters only."""


class NullInterpreter:
    """The default: no thread, no queue, nothing sent."""

    active = False

    def offer(self, character: str, observation_id: int) -> None:
        return None

    def start(self) -> None:
        return None

    def stop(self) -> None:
        return None

    def status(self) -> dict[str, Any]:
        return {"active": False, "model": "", "parser": "", "queue": 0,
                "queue_limit": 0, "backlog_queued": 0, "backlog_pace": 0.0,
                "paced_until": None, "sent": 0, "answered": 0, "facts": 0,
                "discarded": 0, "rejected": 0, "discard_reasons": {}, "no_answer": 0,
                "last_reject": "", "last_reject_at": None, "dropped": 0,
                "errors": 0, "last_error": "", "last_error_at": None,
                "backoff_until": None, "recent": []}


class InterpreterConfigError(local_model.ConfigError):
    """The configured endpoint or key file cannot be used."""


def model_tag(model: str) -> str:
    """The model as it appears in the parser tag: safe characters only."""
    return _MODEL_TAG.sub("-", model.strip())[:40].strip("-") or DEFAULT_MODEL


def parser_tag(model: str, prompt_version: str = PROMPT_VERSION) -> str:
    return f"{fact_parsers.HYPOTHESIS_PREFIX}{model_tag(model)}/{prompt_version}"


def endpoint_url(base: str) -> str:
    """``{base}/v1/chat/completions``; a base that already ends in /v1 or
    is the full path is kept (local_model.endpoint_url)."""
    return local_model.endpoint_url(base, label="interpreter", error=InterpreterConfigError)


def read_key_file(path: Path) -> str:
    """The key in an owner-only regular file (mode 0400 or 0600), stripped
    (local_model.read_key_file). The error never quotes the file's content."""
    return local_model.read_key_file(path, label="interpreter", error=InterpreterConfigError)


def build_request(model: str, observation: dict[str, Any],
                  related: Sequence[dict[str, Any]] = ()) -> dict[str, Any]:
    """The chat-completions body for one reading; ``related`` (other texts
    she read, from embeddings.py) is context only: validation keeps only
    names this reading's own text holds."""
    text = str(observation.get("text") or "")[:INPUT_CHARACTERS]
    source = str(observation.get("source_kind") or "")
    name = normalize(MARKUP.sub("", str(observation.get("source_name") or "")))[:200]
    user = f"Source: {source}" + (f" ({name})" if name else "") + f"\n\nText:\n{text}"
    if related:
        context = "\n".join(
            f"- {item.get('source', '')}"
            + (f" ({str(item.get('name'))[:80]})" if item.get("name") else "")
            + f": {str(item.get('text') or '')[:RELATED_CHARS]}"
            for item in list(related)[:RELATED_TEXTS])
        user += ("\n\nRelated texts she read before (context only; list facts only "
                 f"from Text above):\n{context}")
    return {
        "model": model,
        "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                     {"role": "user", "content": user}],
        "temperature": 0,
        "max_tokens": MAX_TOKENS,
        "stream": False,
        # No "think" field: through the gateway "think": false only moves
        # qwen3's reasoning into the content (local_model); without it the
        # reasoning comes apart, in reasoning_content.
        "response_format": {"type": "json_schema", "json_schema": {
            "name": "facts", "strict": True, "schema": RESPONSE_SCHEMA}},
    }


# Names too generic to be a hypothesis: the deterministic parsers' generic
# keys, and the bare lock words.
GENERIC_NAMES = frozenset({*fact_parsers.GENERIC_KEYS, "keys", "door", "doors", "gate",
                           "gates", "lever", "levers", "lock", "locks"})
# Common irregular plurals; otherwise -ies, -ves, -es and -s are tried.
IRREGULAR_PLURALS = {"men": "man", "women": "woman", "children": "child", "mice": "mouse",
                     "geese": "goose", "teeth": "tooth", "feet": "foot", "oxen": "ox",
                     "lice": "louse", "dice": "die", "people": "person"}


def singulars(name: str) -> list[str]:
    """``name`` and the singulars its last word may be the plural of."""
    head, _, last = name.rpartition(" ")
    prefix = f"{head} " if head else ""
    forms = [name]
    if last in IRREGULAR_PLURALS:
        forms.append(prefix + IRREGULAR_PLURALS[last])
    # The plainest first ("caves" is a cave before a cafe, "axes" an axe
    # before an ax); the caller takes the first form she knows.
    if last.endswith("s") and len(last) > 1:
        forms.append(prefix + last[:-1])
    if last.endswith("es") and len(last) > 2:
        forms.append(prefix + last[:-2])
    if last.endswith("ies") and len(last) > 3:
        forms.append(prefix + last[:-3] + "y")
    if last.endswith("ves") and len(last) > 3:
        forms += [prefix + last[:-3] + "f", prefix + last[:-3] + "fe"]
    return forms


def _plain(text: str) -> str:
    return " ".join(normalize(MARKUP.sub("", text)).split())


def _folded(text: str) -> str:
    return _plain(text).casefold()


def validate(answer: str, observation: dict[str, Any], names: Collection[str] | None,
             tag: str, reasons: "collections.Counter[str] | None" = None
             ) -> tuple[list[fact_parsers.Fact], int]:
    """The facts an answer gives that pass validation, and how many it gave
    that did not (each discard's reason added to ``reasons``). An answer that
    is not the schema's JSON gives none and counts as one discarded."""
    reasons = collections.Counter() if reasons is None else reasons
    try:
        data = json.loads(answer)
    except (ValueError, RecursionError):
        reasons[NOT_JSON] += 1
        return [], 1
    items = data.get("facts") if isinstance(data, dict) else None
    if not isinstance(items, list):
        reasons[NOT_JSON] += 1
        return [], 1
    plain = _plain(str(observation.get("text") or ""))
    text = plain.casefold()
    subject = str(observation.get("source_key") or "")
    kept: list[fact_parsers.Fact] = []
    seen: set[tuple[str, str, str]] = set()
    discarded = 0
    for item in items[:FACTS_PER_READING * 2]:
        fact, why = _fact(item, text, plain, subject, names, tag)
        if fact is None or len(kept) >= FACTS_PER_READING:
            discarded += 1
            reasons[why or OVER_LIMIT] += 1
            continue
        key = (fact.kind, fact.subject, fact.value)
        if key not in seen:
            seen.add(key)
            kept.append(fact)
    return kept, discarded


def _spelling(plain: str, text: str, start: int, found: str, known: str) -> str:
    """The text's own spelling of ``known``, the name (or the singular of
    the plural) ``found`` at ``start`` of the casefolded ``text``: the
    deterministic parsers store names as the text writes them, and facts
    deduplicate on the exact value. ``known`` itself when casefolding
    changed the text's length."""
    if len(plain) != len(text):
        return known
    shown = plain[start:start + len(found)]
    common = 0
    while common < min(len(found), len(known)) and found[common] == known[common]:
        common += 1
    return shown[:common] + known[common:]


# Why a claim was discarded (``validate``'s reasons): shown on the
# dashboard so a reject says what the model got wrong.
(NOT_JSON, BAD_CLAIM, NOT_IN_TEXT, UNKNOWN_NAME, GENERIC_NAME, BAD_ATTACK, OVER_LIMIT,
 NO_NAMES, NO_SUBJECT, SKIPPED) = (
    "not the schema's JSON", "malformed claim", "name not in the text",
    "name she does not know", "name too generic", "no known attack type",
    "over the per-reading limit",
    # Not the model's fault: her side had nothing to check a claim against.
    "her names not loaded", "reading has no subject",
    # Not validation: a reading refused too often, skipped as answered.
    "reading skipped after refusals")
# Not a discard and not an error: the model reasoned until the token
# limit (or gave reasoning only) and no answer, so the reading is answered
# with nothing. Counted in ``no_answer``, never in discard_reasons.
NO_ANSWER = "no answer: reasoning took the token budget"


def _fact(item: Any, text: str, plain: str, subject: str,
          names: Collection[str] | None, tag: str
          ) -> tuple[fact_parsers.Fact | None, str]:
    """The fact one claim gives, or None and why it was discarded."""
    if not subject:
        return None, NO_SUBJECT
    if not isinstance(item, dict):
        return None, BAD_CLAIM
    if not names:
        return None, NO_NAMES
    kind, name = item.get("kind"), item.get("name")
    if kind not in KINDS or not isinstance(name, str):
        return None, BAD_CLAIM
    bare = fact_parsers._bare(MARKUP.sub("", name))
    folded = " ".join(bare.casefold().split())
    if not folded or len(folded) > fact_parsers.VALUE_LIMIT:
        return None, BAD_CLAIM
    # Named in the text, and something she knows: never an invented name.
    match = re.search(rf"(?<!\w){re.escape(folded)}(?!\w)", text)
    if match is None:
        return None, NOT_IN_TEXT
    # A plural ("trolls are weak to fire", "wolves") names its singular.
    known = next((form for form in singulars(folded) if form in names), None)
    if known in GENERIC_NAMES or folded in GENERIC_NAMES:
        return None, GENERIC_NAME
    if known is None:
        return None, UNKNOWN_NAME
    spelled = _spelling(plain, text, match.start(), folded, known)
    folded = known
    quote = item.get("quote")
    detail = ""
    if isinstance(quote, str) and _folded(quote) and _folded(quote) in text:
        detail = normalize(MARKUP.sub("", quote))
    raw_confidence = item.get("confidence")
    try:
        confidence = float(raw_confidence) if not isinstance(raw_confidence, bool) else 0.5
    except (TypeError, ValueError):
        confidence = fact_parsers.HYPOTHESIS_CONFIDENCE
    if confidence != confidence:   # NaN
        confidence = 0.0
    confidence = max(0.0, min(fact_parsers.HYPOTHESIS_CONFIDENCE, confidence))
    if kind in ("weakness", "immunity"):
        attack = item.get("attack")
        attack = fact_parsers.ATTACKS.get(str(attack).casefold().strip()) \
            if isinstance(attack, str) else None
        if attack is None:
            return None, BAD_ATTACK
        return fact_parsers.Fact(kind, folded, attack, confidence, tag, detail), ""
    # Matched casefolded, stored as the text spells it (as key-name and
    # key-holder are), so the same fact from a parser is one row.
    return fact_parsers.Fact(kind, subject, spelled, confidence, tag, detail), ""


def _fact_label(fact: fact_parsers.Fact) -> str:
    """A kept fact as the dashboard lists it: its kind and name (and a
    weakness's or immunity's attack type)."""
    if fact.kind in ("weakness", "immunity"):
        label = f"{fact.kind}: {fact.subject} ({fact.value})"
    else:
        label = f"{fact.kind}: {fact.value}"
    return label[:RECENT_NAME_CHARACTERS]


class LocalInterpreter:
    """The local-model adapter on its own daemon thread (module docstring)."""

    active = True

    def __init__(self, url: str, *, model: str = DEFAULT_MODEL, key: str = "",
                 store: Callable[[], Any], names: Callable[[], Collection[str] | None],
                 character: Callable[[], str] = lambda: "",
                 transport: Transport = urllib_transport,
                 clock: Callable[[], float] = time.time,
                 queue_limit: int = QUEUE_LIMIT, timeout: float = REQUEST_TIMEOUT,
                 backlog_seconds: float = BACKLOG_SECONDS,
                 backlog_pace: float = BACKLOG_PACE_SECONDS,
                 gate: local_model.BackgroundGate = local_model.BACKGROUND_GATE):
        self.url = endpoint_url(url)
        self.model = model.strip() or DEFAULT_MODEL
        self.tag = parser_tag(self.model)
        self.__key = key
        self.store, self.names, self.character = store, names, character
        self.transport, self.clock = transport, clock
        self.timeout, self.backlog_seconds = timeout, backlog_seconds
        self.backlog_pace = backlog_pace
        self.gate = gate
        # Queued entries that came from _fill, and when the next of them
        # may go (BACKLOG_PACE_SECONDS).
        # An entry is (character, row id, talk): an observation's id, or with
        # ``talk`` a knowledge row's.
        self._backlog: set[tuple[str, int, bool]] = set()
        self.paced_until: float | None = None
        self.queue_limit = max(1, int(queue_limit))
        self._queue: collections.deque[tuple[str, int, bool]] = collections.deque()
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        # Refusals (HTTP 4xx) by queue entry, and whether any
        # reading has been answered through this endpoint since start.
        self._refusals: dict[tuple[str, int, bool], int] = {}
        self._endpoint_ok = False
        self._failures = 0
        self._backlog_at = 0.0
        self.sent = self.answered = self.produced = self.discarded = 0
        self.dropped = self.errors = 0
        self.last_error, self.last_error_at = "", None
        # Answers that kept nothing: validation working, not an error of
        # the endpoint (errors are only failures to get an answer).
        self.rejected = 0
        self.no_answer = 0
        self.discard_reasons: collections.Counter[str] = collections.Counter()
        self.last_reject, self.last_reject_at = "", None
        self.backoff_until: float | None = None
        # Lore and NPC text related to a reading (embeddings.Embeddings.
        # related, set when embeddings are on): context in the prompt only.
        self.related: Callable[..., list[dict[str, Any]]] | None = None
        # The last answered readings, newest last (status()["recent"]).
        self._recent: collections.deque[dict[str, Any]] = collections.deque(
            maxlen=RECENT_LIMIT)
        if public_host(self.url):
            log.warning("interpreter endpoint is a public address: readings will "
                        "leave the machine; point it at a local or lab host")

    def __repr__(self) -> str:
        return f"LocalInterpreter(model={self.model!r}, tag={self.tag!r})"

    # The game's side: no I/O.

    def offer(self, character: str, observation_id: int) -> None:
        """Queue a live reading; the oldest is dropped when the queue is
        full. It goes before any backlog reading, unpaced."""
        self._offer(character, observation_id, backlog=False)

    def _offer(self, character: str, row_id: int, *, backlog: bool,
               talk: bool = False) -> None:
        entry = (str(character), int(row_id), talk)
        with self._lock:
            if entry in self._queue:
                if not backlog:
                    self._backlog.discard(entry)   # offered live: no longer paced
                return
            if len(self._queue) >= self.queue_limit:
                self._backlog.discard(self._queue.popleft())
                self.dropped += 1
            self._queue.append(entry)
            if backlog:
                self._backlog.add(entry)
        self._wake.set()

    def status(self) -> dict[str, Any]:
        with self._lock:
            queued = len(self._queue)
            recent = list(self._recent)
            reasons = dict(self.discard_reasons.most_common())
            rejected, last_reject, last_reject_at = (
                self.rejected, self.last_reject, self.last_reject_at)
            no_answer = self.no_answer
            backlog = len(self._backlog)
        return {"active": True, "model": self.model, "parser": self.tag,
                "queue": queued, "queue_limit": self.queue_limit,
                "backlog_queued": backlog, "backlog_pace": self.backlog_pace,
                "paced_until": self.paced_until, "sent": self.sent,
                "answered": self.answered, "facts": self.produced,
                "discarded": self.discarded, "rejected": rejected,
                "discard_reasons": reasons, "no_answer": no_answer,
                "last_reject": last_reject,
                "last_reject_at": last_reject_at, "dropped": self.dropped,
                "errors": self.errors, "last_error": self.last_error,
                "last_error_at": self.last_error_at, "backoff_until": self.backoff_until,
                "recent": [dict(entry, kept=list(entry["kept"]))
                           for entry in reversed(recent)]}

    def start(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="sera-interpreter",
                                            daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    # The thread's side.

    def _run(self) -> None:
        from .planner import _block_signals
        _block_signals()
        while not self._stop.is_set():
            try:
                waited = self.step()
            except sqlite3.Error as error:
                self._error(f"memory unavailable ({type(error).__name__})")
                waited = 0.0
            except Exception:   # the interpreter never ends itself
                log.exception("interpreter step failed")
                waited = BACKOFF_START
            if waited > 0:
                self._wake.wait(waited)
                self._wake.clear()

    def _pop(self, now: float) -> tuple[tuple[str, int, bool] | None, bool]:
        """The next reading and whether it is a backlog one: live readings
        first; a backlog one only once its pace allows (else ``(None,
        True)``)."""
        with self._lock:
            for entry in self._queue:
                if entry not in self._backlog:
                    self._queue.remove(entry)
                    return entry, False
            if not self._queue:
                return None, False
            if self.paced_until is not None and now < self.paced_until:
                return None, True
            entry = self._queue.popleft()
            self._backlog.discard(entry)
            return entry, True

    def step(self) -> float:
        """Do one piece of work; how long to wait before the next (0: none)."""
        now = self.clock()
        if self.backoff_until is not None and now < self.backoff_until:
            return self.backoff_until - now
        entry, backlog = self._pop(now)
        if entry is None and backlog:
            return self.paced_until - now
        if entry is None:
            if now - self._backlog_at < self.backlog_seconds:
                return self.backlog_seconds - (now - self._backlog_at)
            self._backlog_at = now
            self._fill()
            entry, backlog = self._pop(now)
            if entry is None and backlog:
                return self.paced_until - now
            if entry is None:
                return self.backlog_seconds
        character, row_id, talk = entry
        store = self.store()
        observation = (store.talk_input(character, row_id, self.tag) if talk else
                       store.interpretation_input(character, row_id, self.tag, SOURCES))
        if observation is None:
            return 0.0
        if talk:
            # The leads and lessons readers share the node: one background
            # request at a time.
            wait = self.gate.acquire()
            if wait:
                with self._lock:   # back in its place, waking nobody
                    self._queue.appendleft(entry)
                    self._backlog.add(entry)
                return wait
        try:
            found, discarded, parsed, reasons = self._interpret(entry, observation)
        except RetryableError as error:
            self._error(str(error))
            return 0.0
        finally:
            if talk:
                self.gate.release()
        stored = self.store().record_interpretation(
            character, row_id, self.tag,
            [fact.row(at=self.clock()) for fact in found], talk=talk)
        self._refusals.pop(entry, None)
        if parsed:
            # Only a real answer shows the endpoint works.
            self._endpoint_ok = True
            self._failures = 0
            self.backoff_until = None
        self.answered += 1
        created = sum(1 for _, made in stored if made)
        self.produced += created
        self.discarded += discarded
        no_answer = reasons.pop(NO_ANSWER, 0) > 0
        self._remember(observation, found, discarded, created, parsed,
                       no_answer=no_answer)
        # Counted once the reading is stored: a store failure re-sends it.
        rejected = bool(parsed and discarded and not found)
        with self._lock:   # status() reads them from the dashboard's thread
            self.discard_reasons.update(reasons)
            self.no_answer += no_answer
            if rejected:
                self.rejected += 1
                self.last_reject = ", ".join(
                    f"{reason} ({count})" if count > 1 else reason
                    for reason, count in reasons.most_common())[:ERROR_LIMIT]
                self.last_reject_at = self.clock()
        if rejected:
            log.info("interpreter: answer kept nothing: %s", self.last_reject)
        if backlog and self.backlog_pace > 0:
            # A live offer wakes the thread and goes first meanwhile.
            self.paced_until = self.clock() + self.backlog_pace
            return self.backlog_pace
        return 0.0

    def _remember(self, observation: dict[str, Any], found: list[fact_parsers.Fact],
                  discarded: int, created: int, parsed: bool, *,
                  no_answer: bool = False) -> None:
        """One answered reading for the dashboard: its source, the facts
        kept (at most RECENT_FACTS, as kind and name), how many were new
        and how many discarded, and the outcome: kept, rejected (no fact
        validated), skipped (refused too often), no-answer (reasoning took the
        token budget) or none (an empty answer).
        Authored readings and NPC talk only; never the text. Counts nothing."""
        name = normalize(MARKUP.sub("", str(observation.get("source_name") or "")))
        outcome = ("kept" if found else "skipped" if not parsed
                   else "rejected" if discarded else "no-answer" if no_answer
                   else "none")
        entry = {"at": self.clock(), "id": int(observation.get("id") or 0),
                 "source": str(observation.get("source_kind") or ""),
                 "name": name[:RECENT_NAME_CHARACTERS], "outcome": outcome,
                 "kept": [_fact_label(fact) for fact in found[:RECENT_FACTS]],
                 "new": created, "discarded": discarded}
        with self._lock:
            self._recent.append(entry)

    def _fill(self) -> None:
        character = self.character()
        if not character:
            return
        store = self.store()
        readings = store.interpretation_candidates(
            character, self.tag, SOURCES, limit=self.queue_limit)
        for row_id in reversed(readings):
            self._offer(character, row_id, backlog=True)
        # NPC talk takes the room the readings leave.
        for row_id in store.talk_candidates(
                character, self.tag, limit=self.queue_limit - len(readings)):
            self._offer(character, row_id, backlog=True, talk=True)

    def _interpret(self, entry: tuple[str, int, bool], observation: dict[str, Any]
                   ) -> tuple[list[fact_parsers.Fact], int, bool, "collections.Counter[str]"]:
        """The facts of one answer, how many were discarded, and whether the
        endpoint gave a real chat completion. RetryableError for anything
        that says more about the endpoint than about this reading."""
        related = self._related(observation, talk=entry[2])
        self.sent += 1
        try:
            answer = local_model.send(self.transport, self.url, self.__key,
                                      build_request(self.model, observation, related),
                                      self.timeout, label="interpreter")
        except Refused as refusal:
            return self._refused(entry, str(refusal))
        except local_model.NoAnswer:
            # The endpoint answered, with reasoning only: the reading is
            # answered with nothing, no back-off and no error.
            log.info("interpreter: %s", NO_ANSWER)
            return [], 0, True, collections.Counter({NO_ANSWER: 1})
        reasons: collections.Counter[str] = collections.Counter()
        found, discarded = validate(answer, observation, self.names(), self.tag, reasons)
        return found, discarded, True, reasons

    def _related(self, observation: dict[str, Any], *, talk: bool = False
                 ) -> list[dict[str, Any]]:
        """Other texts she read that relate to this one (embeddings on), or
        []; never this reading's own pieces, nor for NPC talk that NPC's
        (indexed by another id, so told by the name)."""
        if self.related is None:
            return []
        own = int(observation.get("id") or 0)
        try:
            found = self.related(str(observation.get("text") or "")[:RELATED_QUERY_CHARS],
                                 limit=RELATED_TEXTS + 2,
                                 exclude=() if talk else
                                 {("lore", f"{own}:{index}") for index in range(8)})
        except Exception:   # context only: never fails a reading
            return []
        if talk:
            name = _folded(str(observation.get("source_name") or ""))
            found = [item for item in found or [] if item.get("source") != "npc" or
                     _folded(str(item.get("name") or "")) != name]
        return list(found or [])[:RELATED_TEXTS]

    def _refused(self, key: tuple[str, int, bool], reason: str
                 ) -> tuple[list[fact_parsers.Fact], int, bool, "collections.Counter[str]"]:
        """One refusal of this reading (another 4xx, or an answer cut at the
        token limit): a back-off, or after REFUSALS_PER_READING of them, once
        the endpoint is known good, the reading skipped as answered. Before
        any answer, a refusal likely means the endpoint refuses a request
        field (think, response_format): never a reason to skip readings."""
        refusals = self._refusals.get(key, 0) + 1
        if not self._endpoint_ok or refusals < REFUSALS_PER_READING:
            # Bounded: at most a few queues' worth.
            if len(self._refusals) >= self.queue_limit * 4:
                self._refusals.clear()
            self._refusals[key] = refusals
            raise RetryableError(reason)
        self._error(f"{reason}: reading skipped", backoff=False)
        # The next skip needs a fresh real answer first: a later change of
        # the endpoint (a refused field, every answer cut) never burns her
        # readings one by one.
        self._endpoint_ok = False
        return [], 1, False, collections.Counter({SKIPPED: 1})

    def _error(self, message: str, *, backoff: bool = True) -> None:
        self.errors += 1
        self.last_error, self.last_error_at = message[:ERROR_LIMIT], self.clock()
        if backoff:
            self._failures += 1
            delay = min(BACKOFF_MAX, BACKOFF_START * 2 ** (self._failures - 1))
            self.backoff_until = self.clock() + delay
            log.warning("interpreter: %s; next try in %.0f s", self.last_error, delay)
        else:
            log.info("interpreter: %s", self.last_error)


def build(url: str, *, model: str = DEFAULT_MODEL, key_file: Path | None = None,
          store: Callable[[], Any], names: Callable[[], Collection[str] | None],
          character: Callable[[], str] = lambda: "") -> "LocalInterpreter | NullInterpreter":
    """The interpreter the configuration asks for: ``NullInterpreter`` with
    no URL. Raises InterpreterConfigError for an unusable URL or key file."""
    if not url.strip():
        return NullInterpreter()
    key = read_key_file(key_file) if key_file is not None else ""
    return LocalInterpreter(url, model=model, key=key, store=store, names=names,
                            character=character)
