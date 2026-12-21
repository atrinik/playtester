"""Leads from her world knowledge, read by a local model (owner request,
2026-12-20: "Moderate" model time).

Each new knowledge row (knowledge.py: NPC dialogue, a book, a sign, a
painting, an item story) is read once by the interpreter's endpoint and
model (``--interpreter-url``, the gateway's ``medium`` group): a short
summary, and at most ``LEADS_PER_TEXT`` leads, each a place to visit, a
quest, an item hint or an NPC's need, with the subject copied from the
text. Once a day the chat's endpoint and model (``--chat-url``, the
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
  within the large model's 8k context. No ``think`` field is ever sent.
- **Validation.** Strict JSON; a lead is kept only when its kind is one of
  ``LEAD_KINDS`` and its subject appears in the text it came from. Leads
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
                          BackgroundGate, NoAnswer, Refused, RetryableError,
                          Transport, background_wait, endpoint_url, public_host,
                          read_key_file, send, urllib_transport)

log = logging.getLogger(__name__)

PROMPT_VERSION = "l1"
LEAD_KINDS = ("place", "quest", "item", "npc_need")
LEADS_PER_TEXT = 5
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
SUBJECT_CHARACTERS = 80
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
    "teaches about the game world, and up to five leads a player could follow, "
    "each one of:\n"
    "- place: a named place worth visiting;\n"
    "- quest: a task or quest someone wants done;\n"
    "- item: a named item and what it is good for or where it is;\n"
    "- npc_need: what a named character needs or asks for.\n"
    "Copy each subject exactly as the text writes it. Give no lead the text does "
    "not state; an empty list is a good answer.")
RESPONSE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["summary", "leads"],
    "properties": {
        "summary": {"type": "string"},
        "leads": {"type": "array", "maxItems": LEADS_PER_TEXT, "items": {
            "type": "object", "additionalProperties": False,
            "required": ["kind", "subject", "detail"],
            "properties": {
                "kind": {"type": "string", "enum": list(LEAD_KINDS)},
                "subject": {"type": "string"},
                "detail": {"type": "string"}}}}},
}
DIGEST_PROMPT = (
    "You keep a fantasy game character's journal. From the notes below (what she "
    "heard and read since the last entry, and her open leads), write a short "
    "journal entry in plain prose: what she learned about the world, and the few "
    "leads most worth following next and why. At most 250 words. Use only the "
    "notes.")
_SPACE = re.compile(r"\s+")


def _fold(text: Any) -> str:
    return _SPACE.sub(" ", str(text or "")).strip().casefold()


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
    leads it gave that did not."""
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
    text = _fold(f"{row.get('name', '')}\n{row.get('text', '')}")
    kept, discarded, seen = [], 0, set()
    for item in items[:LEADS_PER_TEXT * 2]:
        if not isinstance(item, dict):
            discarded += 1
            continue
        kind = str(item.get("kind") or "")
        subject = _SPACE.sub(" ", str(item.get("subject") or "")).strip()
        if (kind not in LEAD_KINDS or not subject or len(subject) > SUBJECT_CHARACTERS
                or _fold(subject) not in text or (kind, _fold(subject)) in seen
                or len(kept) >= LEADS_PER_TEXT):
            discarded += 1
            continue
        seen.add((kind, _fold(subject)))
        detail = _SPACE.sub(" ", str(item.get("detail") or "")).strip()[:DETAIL_CHARACTERS]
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
                 gate: BackgroundGate = BACKGROUND_GATE):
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
        if self._digest_due(memory, character, now):
            self._digest(memory, character, now)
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
        memory.mark_knowledge_read(character, [row["id"]], self.tag, summary=summary,
                                   timeout=5.0)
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
          digest_key_file: Path | None = None) -> "LeadReader | NullLeads":
    """The reader the configuration asks for: ``NullLeads`` with no URL.
    Raises local_model.ConfigError for an unusable URL or key file."""
    if not url.strip():
        return NullLeads()
    key = read_key_file(key_file, label="leads") if key_file is not None else ""
    digest_key = (read_key_file(digest_key_file, label="digest")
                  if digest_url.strip() and digest_key_file is not None else "")
    return LeadReader(url, model=model, key=key, store=store, character=character,
                      digest_url=digest_url, digest_model=digest_model,
                      digest_key=digest_key)
