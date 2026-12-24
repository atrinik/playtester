"""Leads from her world knowledge, read by a local model (owner request,
2026-12-20: "Moderate" model time).

Each new knowledge row (knowledge.py: NPC dialogue, a book, a sign, a
painting, an item story) is read once by the interpreter's endpoint and
model (``--interpreter-url``, the gateway's ``medium`` group): a short
summary, and at most ``LEADS_PER_TEXT`` leads, each a place to visit, a
quest or an item worth having, with the subject copied from the text and
the text's own words about it as the detail. Once a day the chat's endpoint and model (``--chat-url``, the
gateway's ``large`` group) write a digest of what she learned since the
last one.

- **No new endpoint, key or flag.** It runs only when the interpreter is
  configured, with its URL, model and key file; the digest only when the
  chat is configured too, with the chat's.
- **Off the event loop.** One daemon thread (``sera-leads``) does every
  request and database call. The game's only call is ``offer``: an event
  set, never I/O. Requests are one at a time and at least ``PACE_SECONDS``
  apart (at most one a minute; longer after a long one, see Budgets), so the gateway's per-key limits and the
  chat and choices sharing the models keep their room; an endpoint error
  backs off ``BACKOFF_START`` doubling to ``BACKOFF_MAX``.
- **Budgets.** A text sent is at most ``INPUT_CHARACTERS`` (the medium
  model's context is 16k tokens), with ``MAX_TOKENS`` for qwen3's reasoning
  and the answer (that model always reasons, often for thousands of
  tokens); after a request the next waits at least twice as long as it
  took (``local_model.background_wait``), and the lesson reader too
  (``local_model.BackgroundGate``), so the background readers together
  hold the model's node, which serves one request at a time, at most
  about a third of the time; the digest's input is at most ``DIGEST_INPUT_CHARACTERS``
  within the large model's 8k context, and it waits for that model's slot
  (``local_model.LargeSlot``). No ``think`` field is ever sent.
- **Validation.** Strict JSON; a lead is kept only when its kind is one of
  ``LEAD_KINDS`` and its subject is a short name the text holds and says
  something about (``passage``); lists of creatures or spells and a shop's
  or service's lines give none (``NO_LEADS``). A new ``PROMPT_VERSION``
  reads every text again, and its leads replace the older version's. Leads
  are suggestions: the dashboard and the Sera chat show them under "leads",
  choices see them as related text, and an errand (curiosity.py) may take
  one up only within her safety rules.
- **Private.** Leads and digests stay in her memory, like the knowledge
  they come from; nothing on the public feedback path reads them.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from . import knowledge
from .local_model import (BACKGROUND_GATE, BACKGROUND_MAX_TOKENS,
                          BACKGROUND_TEMPERATURE, BACKGROUND_TIMEOUT,
                          BackgroundGate, LargeSlot, NoAnswer, Refused, RetryableError,
                          Transport, background_wait, endpoint_url, public_host,
                          read_key_file, send, urllib_transport)

log = logging.getLogger(__name__)

PROMPT_VERSION = "l2"
LEAD_KINDS = ("place", "quest", "item")
LEADS_PER_TEXT = 3
# Leads kept; the open ones last.
LEAD_CAP = 500
INPUT_CHARACTERS = 6000
# The medium model reasons long (local_model.BACKGROUND_MAX_TOKENS): at
# 3,072 every request live on 2026-12-21 gave no answer.
MAX_TOKENS = BACKGROUND_MAX_TOKENS
REQUEST_TIMEOUT = BACKGROUND_TIMEOUT
PACE_SECONDS = 60.0
IDLE_SECONDS = 60.0
BACKOFF_START = 15.0
BACKOFF_MAX = 600.0
# A text the endpoint refuses this many times is marked read.
REFUSALS_PER_TEXT = 3
SUMMARY_CHARACTERS = 300
SUBJECT_CHARACTERS = 60
SUBJECT_WORDS = 7
# A passage with fewer words besides the subject says nothing about it.
DETAIL_WORDS = 4
DETAIL_CHARACTERS = 300
# The daily digest (the large model, 8k context).
DIGEST_SECONDS = 24 * 3600.0
DIGEST_RETRY_SECONDS = 3600.0
DIGEST_INPUT_CHARACTERS = 5000
DIGEST_MAX_TOKENS = 2560
DIGEST_CHARACTERS = 2000
DIGEST = "digest"
DIGEST_CAP = 90
ERROR_LIMIT = 160

SYSTEM_PROMPT = (
    "You read one text from a fantasy role-playing game, as a player's notes: what "
    "a non-player character said, a book, a sign, a painting's inscription or an "
    "item's story. Answer with JSON only: a one or two sentence summary of what it "
    "teaches about the game world, and at most three leads.\n"
    "A lead is something the text itself gives the player a reason to go to, do or "
    "look for. Each is one of:\n"
    "- place: a named or hidden place the text says how to reach, or what is there;\n"
    "- quest: a task someone asks for and still wants done, or a secret to unlock;\n"
    "- item: one special item worth having, with what it does or where it is.\n"
    "subject: the short name of that place, task or item, one to six words copied "
    "exactly from the text, never a whole sentence and never a person.\n"
    "These are not leads: monsters or spells that are only listed; an item that "
    "only harms its wearer; goods, prices and payments of a shop or a service; "
    "thanks for something already done; greetings and general warnings; scenery; "
    "what happened in a story and is over. Most texts have no lead or one: an "
    "empty list is a good answer.\n"
    "Examples:\n"
    "\"Behind the waterfall at Fern Hollow is a cave full of silver.\" -> "
    "[{\"kind\": \"place\", \"subject\": \"waterfall at Fern Hollow\"}]\n"
    "\"Bring me ten wolf pelts and I will pay you well.\" -> "
    "[{\"kind\": \"quest\", \"subject\": \"ten wolf pelts\"}]\n"
    "\"Thank you for slaying that ogre! Be careful out there.\" -> []")
RESPONSE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["summary", "leads"],
    "properties": {
        "summary": {"type": "string"},
        "leads": {"type": "array", "maxItems": LEADS_PER_TEXT, "items": {
            "type": "object", "additionalProperties": False,
            "required": ["kind", "subject"],
            "properties": {
                "kind": {"type": "string", "enum": list(LEAD_KINDS)},
                "subject": {"type": "string"}}}}},
}
DIGEST_PROMPT = (
    "You keep a fantasy game character's journal. From the notes below (what she "
    "heard and read since the last entry, and her open leads), write a short "
    "journal entry in plain prose: what she learned about the world, and the few "
    "leads most worth following next and why. At most 250 words. Use only the "
    "notes.")
_SPACE = re.compile(r"\s+")
# Texts that never hold a lead, by the words the server itself writes: a
# book's list of creatures or of a path's spells (classic readable.c), and
# a shop's or a paid service's lines (content maps/python). They still get
# a summary.
NO_LEADS = re.compile(
    r"^herein (?:is|are) detailed (?:creatures|the names of incantations)\b"
    r"|^you pay\b.*\bcoins?\b|\bwill cost you\b.*\bcoins?\b"
    r"|\bhow many do you want to (?:purchase|sell)\b"
    r"|\bi can offer you the following\b"
    r"|\bi would be interested in the following items\b", re.IGNORECASE | re.MULTILINE)
# Money is what a thing costs, never the thing.
_MONEY = re.compile(r"\bcoins?\b", re.IGNORECASE)
# A sentence's end inside a subject; "St. Moss" is a name.
_SENTENCE = re.compile(r"[!?;:](?:\s|$)|\w{4,}\.\s")
_EDGES = " \t\"'.,;:"
_SENTENCE_END = re.compile(r"(?<=[.!?])(?<!\b(?:St|Mr|Dr)\.)\s+|(?<=[.!?][\"')])\s+")
_TITLE = re.compile(r"<t t=\"([^\"]*)\">")
# A book of artifacts (classic readable.c): each one's name, its rarity and
# value, then its properties on one line.
_ARTIFACT_BOOK = re.compile(r"^herein (?:is|are) detailed (?:an artifact|some artifacts).*$",
                            re.IGNORECASE | re.MULTILINE)
_ARTIFACT = re.compile(r"^(.+)\nIt is an? .+\nProperties of this artifact include:\s*\n(.+)$",
                       re.MULTILINE)
# What makes an artifact worth having (classic item.c,
# object_get_description): a property raised or a good flag. Its item power
# (what wearing it costs), hunger and a weapon's delay are no gain.
_RAISED = re.compile(
    r"\((?:(?!item power|hunger|delay)[^()]*\+\d"
    r"|(?:lifesaving|reflect (?:spells|missiles)|see invisible|infravision"
    r"|xray-vision|stealth|flying|makes (?:invisible|ethereal))\b|attuned:|slay\b)", re.IGNORECASE)
# Subjects that point at something without naming it.
_ARTICLE = re.compile(r"^(?:an?|the|this|that|some|my|your|his|her|their|our)\s+", re.IGNORECASE)
_NAMELESS = frozenset("""
    it he she they them him you me i we us here there place places thing things
    something someone somebody anything town city village shop store house room
    world area player adventurer adventurers spellcaster spellcasters friend
    quest task item items treasure treasures reward
""".split())


def _fold(text: Any) -> str:
    return _SPACE.sub(" ", str(text or "")).strip().casefold()


def _names_something(subject: str) -> bool:
    """A subject is a short name: not a sentence, a price or a pronoun."""
    if (len(subject) > SUBJECT_CHARACTERS or len(subject.split()) > SUBJECT_WORDS
            or _SENTENCE.search(subject) or _MONEY.search(subject)):
        return False
    bare = _ARTICLE.sub("", _fold(subject))
    return bool(bare) and bare not in _NAMELESS


def _adds(detail: str, subject: str) -> bool:
    """The detail says something its subject does not."""
    return len(re.findall(r"\w+", _fold(detail).replace(_fold(subject), " "))) >= DETAIL_WORDS


def _mention(text: str, subject: str) -> re.Match | None:
    """Where a text names a subject, as whole words."""
    words = r"\s+".join(re.escape(word) for word in subject.split())
    return re.search(rf"(?<!\w){words}(?!\w)", text, re.IGNORECASE) if words else None


def passage(text: str, subject: str) -> str:
    """What the text itself says about a subject: the properties a book of
    artifacts lists for it, else the first sentence that names it and says
    more (a title borrows the sentence after it). Never the model's words,
    so a lead cannot promise what the text does not."""
    artifact = _ARTIFACT_BOOK.search(text)
    if artifact:
        # The server puts the material first ("silver ring of Moss"): the
        # end of one listed name is enough, if it still names a thing.
        bare = _ARTICLE.sub("", _fold(subject))
        listed = [(_fold(name), properties)
                  for name, properties in _ARTIFACT.findall(text, artifact.end())]
        found = [properties for name, properties in listed if name == bare][:1]
        if not found and " " in bare and not bare.startswith("of "):
            found = [properties for name, properties in listed if name.endswith(" " + bare)]
        return (_SPACE.sub(" ", found[0]).strip()[:DETAIL_CHARACTERS]
                if len(found) == 1 else "")
    plain = _SPACE.sub(" ", _TITLE.sub(r"\1. ", text)).strip()
    sentences = _SENTENCE_END.split(plain)
    named = [index for index, sentence in enumerate(sentences) if _mention(sentence, subject)]
    if not named:
        return ""
    for index in named:
        if _adds(sentences[index], subject):
            return _around(sentences[index], subject)
    titles = {_fold(title).strip(_EDGES) for title in _TITLE.findall(text)}
    for index in named:
        if _fold(sentences[index]).strip(_EDGES) in titles:
            return _around(" ".join(sentences[index:index + 2]), subject)
    return ""


def _around(sentence: str, subject: str) -> str:
    """At most DETAIL_CHARACTERS of a sentence, its subject among them: a
    verse or a list is one long sentence."""
    sentence = sentence.strip()
    match = _mention(sentence, subject)
    if match is None or match.end() <= DETAIL_CHARACTERS:
        return sentence[:DETAIL_CHARACTERS]
    start = max(0, min(match.start() - DETAIL_CHARACTERS // 2,
                       len(sentence) - DETAIL_CHARACTERS))
    space = sentence.find(" ", start, match.start())
    start = space + 1 if space >= 0 else start
    return sentence[start:start + DETAIL_CHARACTERS].strip()


def build_request(model: str, row: dict[str, Any]) -> dict[str, Any]:
    text = str(row.get("text") or "")[:INPUT_CHARACTERS]
    name = str(row.get("name") or "")[:120]
    user = (f"Source: {row.get('kind', '')}" + (f" ({name})" if name else "")
            + f"\n\nText:\n{text}")
    return {
        "model": model,
        "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                     {"role": "user", "content": user}],
        # Not greedy decoding: local_model.BACKGROUND_TEMPERATURE.
        "temperature": BACKGROUND_TEMPERATURE,
        "max_tokens": MAX_TOKENS,
        "stream": False,
        # No "think" field (local_model): the gateway keeps qwen3's
        # reasoning apart without it.
        "response_format": {"type": "json_schema", "json_schema": {
            "name": "leads", "strict": True, "schema": RESPONSE_SCHEMA}},
    }


def validate(answer: str, row: dict[str, Any]) -> tuple[str, list[dict[str, str]], int]:
    """The summary and the leads an answer gives that pass, and how many
    leads it gave that did not.

    A lead passes when its kind is known, its subject is a short name the
    text holds, and the text says something about it (``passage``, kept as
    the lead's detail); an artifact must raise something. A text of
    NO_LEADS gives none."""
    try:
        data = json.loads(answer)
    except (ValueError, RecursionError):
        return "", [], 1
    if not isinstance(data, dict):
        return "", [], 1
    summary = _SPACE.sub(" ", str(data.get("summary") or "")).strip()[:SUMMARY_CHARACTERS]
    items = data.get("leads")
    if not isinstance(items, list):
        return summary, [], 0
    text = str(row.get("text") or "")
    if NO_LEADS.search(text):
        return summary, [], len(items)
    kept, discarded, seen = [], 0, set()
    for item in items[:LEADS_PER_TEXT * 2]:
        if not isinstance(item, dict):
            discarded += 1
            continue
        kind = str(item.get("kind") or "")
        subject = _SPACE.sub(" ", str(item.get("subject") or "")).strip(_EDGES)
        detail = passage(text, subject) if _names_something(subject) else ""
        useful = (_RAISED.search(detail) if _ARTIFACT_BOOK.search(text)
                  else _adds(detail, subject))
        if (kind not in LEAD_KINDS or not useful
                or _fold(subject) in seen or len(kept) >= LEADS_PER_TEXT):
            discarded += 1
            continue
        seen.add(_fold(subject))
        kept.append({"kind": kind, "subject": subject, "detail": detail})
    return summary, kept, discarded


def digest_request(model: str, notes: str) -> dict[str, Any]:
    return {
        "model": model,
        "messages": [{"role": "system", "content": DIGEST_PROMPT},
                     {"role": "user", "content": notes[:DIGEST_INPUT_CHARACTERS]}],
        "temperature": 0.3,
        "max_tokens": DIGEST_MAX_TOKENS,
        "stream": False,
    }


def digest_notes(rows: list[dict[str, Any]], leads: list[dict[str, Any]]) -> str:
    """What the digest reads: each new row's summary (or its opening) and
    her open leads, within DIGEST_INPUT_CHARACTERS."""
    lines = ["New notes:"]
    for row in rows:
        gist = str(row.get("summary") or "") or str(row.get("text") or "")[:200]
        name = str(row.get("name") or "")
        lines.append(f"- {row.get('kind', '')}" + (f" ({name})" if name else "")
                     + f": {_SPACE.sub(' ', gist).strip()}")
    if leads:
        lines.append("\nOpen leads:")
        lines.extend(f"- {lead['kind']}: {lead['subject']}"
                     + (f" ({lead['detail']})" if lead.get("detail") else "")
                     for lead in leads)
    out, size = [], 0
    for line in lines:
        if size + len(line) + 1 > DIGEST_INPUT_CHARACTERS:
            break
        out.append(line)
        size += len(line) + 1
    return "\n".join(out)


class NullLeads:
    """Leads off: no thread, nothing sent."""

    active = False

    def offer(self, row_id: int | None = None) -> None:
        return None

    def start(self) -> None:
        return None

    def stop(self) -> None:
        return None

    def status(self) -> dict[str, Any]:
        return {"active": False}


class LeadReader:
    """The lead reader on its own daemon thread (module docstring)."""

    active = True

    def __init__(self, url: str, *, model: str, key: str = "",
                 store: Callable[[], Any], character: Callable[[], str],
                 digest_url: str = "", digest_model: str = "", digest_key: str = "",
                 transport: Transport = urllib_transport,
                 clock: Callable[[], float] = time.time,
                 pace: float = PACE_SECONDS, timeout: float = REQUEST_TIMEOUT,
                 gate: BackgroundGate = BACKGROUND_GATE, slot: LargeSlot | None = None):
        self.url = endpoint_url(url)
        self.model = model.strip()
        self.tag = f"leads/{self.model}/{PROMPT_VERSION}"
        self.__key = key
        self.digest_url = endpoint_url(digest_url) if digest_url.strip() else ""
        self.digest_model = digest_model.strip()
        self.__digest_key = digest_key
        self.store, self.character = store, character
        self.transport, self.clock = transport, clock
        self.pace, self.timeout = pace, timeout
        self.gate = gate
        # The large model's one slot, shared with the chat (the digest).
        self.slot = slot if slot is not None else LargeSlot()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self.next_at = 0.0
        self.backoff_until: float | None = None
        self._failures = 0
        self._refusals: dict[int, int] = {}
        self.digest_due_at: float | None = None
        self.sent = self.read = self.leads = self.discarded = 0
        self.no_answer = self.errors = self.digests = 0
        self.last_error, self.last_error_at = "", None
        self.last_digest_at: float | None = None
        for target in (self.url, self.digest_url):
            if target and public_host(target):
                log.warning("leads endpoint is a public address: her knowledge would "
                            "leave the machine; point it at a local or lab host")

    def __repr__(self) -> str:
        return f"LeadReader(model={self.model!r}, digest={self.digest_model!r})"

    # The game's side: no I/O.

    def offer(self, row_id: int | None = None) -> None:
        """A new knowledge row: read it at the next paced turn."""
        self._wake.set()

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {"active": True, "model": self.model, "tag": self.tag,
                    "digest_model": self.digest_model if self.digest_url else "",
                    "sent": self.sent, "read": self.read, "leads": self.leads,
                    "discarded": self.discarded, "no_answer": self.no_answer,
                    "errors": self.errors, "digests": self.digests,
                    "last_error": self.last_error, "last_error_at": self.last_error_at,
                    "backoff_until": self.backoff_until,
                    "last_digest_at": self.last_digest_at}

    # The thread.

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="sera-leads", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                wait = self.step()
            except Exception:
                log.exception("leads: a step failed")
                wait = IDLE_SECONDS
            self._wake.wait(max(0.5, wait))
            self._wake.clear()

    def step(self) -> float:
        """One paced turn: the digest when due, else the newest unread
        knowledge row. Returns the seconds until the next turn."""
        now = self.clock()
        if self.backoff_until is not None and now < self.backoff_until:
            return self.backoff_until - now
        if now < self.next_at:
            return self.next_at - now
        character = self.character()
        memory = self.store() if character else None
        if memory is None:
            return IDLE_SECONDS
        # While the slot is taken the medium reader goes on.
        if self._digest_due(memory, character, now) and self.slot.take():
            try:
                self._digest(memory, character, now)
            finally:
                self.slot.release()
            return self._paced(now)
        rows = memory.knowledge(character, kinds=knowledge.KINDS, unread_by=self.tag,
                                limit=1, timeout=5.0)
        if not rows:
            return IDLE_SECONDS
        # The medium node is shared with the lesson reader
        # (local_model.BackgroundGate).
        wait = self.gate.acquire()
        if wait:
            return wait
        # _read releases the gate once its request is answered.
        began = self.clock()
        self._read(memory, character, rows[0])
        return self._paced(began)

    def _paced(self, began: float) -> float:
        """Set the next turn after a request that began at ``began``
        (local_model.background_wait); the seconds until it."""
        wait = background_wait(self.pace, self.clock() - began)
        self.next_at = self.clock() + wait
        return wait

    def _read(self, memory: Any, character: str, row: dict[str, Any]) -> None:
        """Read one row; the gate (held by the caller) is released as soon
        as the request is answered or fails, before any database write."""
        try:
            try:
                with self._lock:
                    self.sent += 1
                answer = send(self.transport, self.url, self.__key,
                              build_request(self.model, row), self.timeout, label="leads")
            finally:
                self.gate.release()
        except NoAnswer:
            with self._lock:
                self.no_answer += 1
            log.info("leads: no answer for a %s (reasoning took the token budget)",
                     row.get("kind", ""))
            memory.mark_knowledge_read(character, [row["id"]], self.tag, timeout=5.0)
            self._ok()
            return
        except RetryableError as error:
            self._error(str(error), backoff=True)
            return
        except Refused as error:
            count = self._refusals.get(row["id"], 0) + 1
            self._refusals[row["id"]] = count
            if count >= REFUSALS_PER_TEXT:
                self._refusals.pop(row["id"], None)
                memory.mark_knowledge_read(character, [row["id"]], self.tag, timeout=5.0)
            self._error(str(error), backoff=True)
            return
        self._ok()
        summary, found, discarded = validate(answer, row)
        for lead in found:
            memory.record_lead(character, {**lead, "knowledge_id": row["id"],
                                           "map": str(row.get("map") or ""),
                                           "model": self.tag, "at": self.clock()},
                               cap=LEAD_CAP, timeout=5.0)
        if summary:
            # Read again with a newer prompt or model: what the older one
            # made of this text goes (a lead she took up stays).
            memory.drop_stale_leads(character, row["id"], self.tag, timeout=5.0)
        memory.mark_knowledge_read(character, [row["id"]], self.tag,
                                   summary=summary or None, timeout=5.0)
        with self._lock:
            self.read += 1
            self.leads += len(found)
            self.discarded += discarded
        log.info("leads: read a %s: %d lead(s), %d discarded", row.get("kind", ""),
                 len(found), discarded)

    def _digest_due(self, memory: Any, character: str, now: float) -> bool:
        if not self.digest_url:
            return False
        if self.digest_due_at is None:
            last = memory.knowledge(character, kinds=(DIGEST,), limit=1, timeout=5.0)
            self.last_digest_at = float(last[0]["first_at"]) if last else None
            self.digest_due_at = (self.last_digest_at or now - DIGEST_SECONDS) + DIGEST_SECONDS
        return now >= self.digest_due_at

    def _digest(self, memory: Any, character: str, now: float) -> None:
        since = self.last_digest_at or now - DIGEST_SECONDS
        rows = [row for row in memory.knowledge(character, kinds=knowledge.KINDS, limit=200,
                                                timeout=5.0)
                if float(row.get("first_at") or 0.0) > since]
        if not rows:
            # Nothing new: look again in an hour.
            self.digest_due_at = now + DIGEST_RETRY_SECONDS
            return
        open_leads = memory.leads(character, status="open", limit=20, timeout=5.0)
        notes = digest_notes(rows, open_leads)
        with self._lock:
            self.sent += 1
        try:
            answer = send(self.transport, self.digest_url, self.__digest_key,
                          digest_request(self.digest_model, notes), self.timeout,
                          label="digest")
        except (NoAnswer, RetryableError, Refused) as error:
            # The large model may be away (a game on its host): try later,
            # never holding the medium reader back.
            self._note_error(f"digest: {error}")
            self.digest_due_at = now + DIGEST_RETRY_SECONDS
            return
        text = _SPACE.sub(" ", answer).strip()[:DIGEST_CHARACTERS]
        if len(text) < knowledge.MIN_TEXT:
            self.digest_due_at = now + DIGEST_RETRY_SECONDS
            return
        day = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")
        memory.record_knowledge(character, knowledge.Entry(
            DIGEST, f"digest:{day}", f"Journal {day}", "model", text, at=now).row(),
            caps={DIGEST: DIGEST_CAP}, prune_every=1, timeout=5.0)
        with self._lock:
            self.digests += 1
        self.last_digest_at = now
        self.digest_due_at = now + DIGEST_SECONDS

    def _ok(self) -> None:
        self._failures = 0
        self.backoff_until = None

    def _note_error(self, message: str) -> None:
        with self._lock:
            self.errors += 1
            self.last_error = message[:ERROR_LIMIT]
            self.last_error_at = self.clock()

    def _error(self, message: str, *, backoff: bool) -> None:
        self._note_error(message)
        if backoff:
            self._failures += 1
            delay = min(BACKOFF_MAX, BACKOFF_START * 2 ** (self._failures - 1))
            self.backoff_until = self.clock() + delay
            log.info("leads: %s; next try in %.0f s", message[:ERROR_LIMIT], delay)


def build(url: str, *, model: str, key_file: Path | None, store: Callable[[], Any],
          character: Callable[[], str], digest_url: str = "", digest_model: str = "",
          digest_key_file: Path | None = None,
          slot: LargeSlot | None = None) -> "LeadReader | NullLeads":
    """The reader the configuration asks for: ``NullLeads`` with no URL.
    Raises local_model.ConfigError for an unusable URL or key file."""
    if not url.strip():
        return NullLeads()
    key = read_key_file(key_file, label="leads") if key_file is not None else ""
    digest_key = (read_key_file(digest_key_file, label="digest")
                  if digest_url.strip() and digest_key_file is not None else "")
    return LeadReader(url, model=model, key=key, store=store, character=character,
                      digest_url=digest_url, digest_model=digest_model,
                      digest_key=digest_key, slot=slot)
