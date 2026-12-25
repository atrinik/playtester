"""Leads from her world knowledge, read by a local model (owner request,
2026-12-20: "Moderate" model time).

Each new knowledge row (knowledge.py: NPC dialogue, a book, a sign, a
painting, an item story) is read once by the interpreter's endpoint and
model (``--interpreter-url``, the gateway's ``medium`` group): a short
summary, and at most ``LEADS_PER_TEXT`` leads, each a place to visit, a
quest or an item worth having, with the subject copied from the text and
the text's own words about it as the detail.

- **No new endpoint, key or flag.** It runs only when the interpreter is
  configured, with its URL, model and key file.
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
  about a third of the time. No ``think`` field is ever sent.
- **Validation.** Strict JSON; a lead is kept only when its kind is one of
  ``LEAD_KINDS`` and its subject is a short name the text holds and says
  something about (``passage``); lists of creatures or spells and a shop's
  or service's lines give none (``NO_LEADS``). A new ``PROMPT_VERSION``
  reads every text again, and its leads replace the older version's. Leads
  are suggestions: the dashboard and the Sera chat show them under "leads",
  choices see them as related text, and an errand (curiosity.py) may take
  one up only within her safety rules.
- **What a lead means.** Between texts, a lead whose subject names no map or
  NPC as the game writes it (``unresolved``, curiosity.next_errand) is asked
  about once: embeddings.py finds the ``NEAREST_NAMES`` closest names, and
  the model picks one or "none". The pick counts only when the text itself
  holds that name (``holds_name``), and is kept with the lead
  (``read_as``); an errand to it passes every rule any errand does. Off
  without embeddings.
- **Private.** Leads stay in her memory, like the knowledge they come from; nothing on the public feedback path reads them.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable

from . import knowledge
from .local_model import (BACKGROUND_GATE, BACKGROUND_MAX_TOKENS,
                          BACKGROUND_TEMPERATURE, BACKGROUND_TIMEOUT,
                          BackgroundGate, NoAnswer, Refused, RetryableError,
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
# The most daily digests kept (knowledge kind ``digest``) until her diary
# (diary.py) took their place on 2026-12-24; the diary still shows them.
DIGEST_CAP = 90
ERROR_LIMIT = 160
# The names of maps and NPCs the model picks from for one lead.
NEAREST_NAMES = 5
NO_NAME = "none"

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
NAME_PROMPT = (
    "A player of a fantasy role-playing game noted something from a text she heard or "
    "read. Decide which one of the listed places and people of the game the note itself "
    "is about: the same place or person under another wording, or the person the text "
    "tells her to go to. Answer \"none\" when no listed name is that place or person. "
    "Most notes are about a thing, a task, a creature or an unnamed spot: then the "
    "answer is \"none\". A name that is only alike, or only in the same area, is "
    "\"none\". Answer with JSON only: {\"name\": \"<one listed name, or none>\"}.")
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


def name_request(model: str, lead: dict[str, Any], names: dict[str, str],
                 heard_on: str = "") -> dict[str, Any]:
    """Which of ``names`` (each "place" or "person") a lead is about."""
    note = {"note": str(lead.get("subject") or ""), "text": str(lead.get("detail") or ""),
            "from": str(lead.get("source_name") or ""), "read_at": heard_on,
            "names": [{"name": name, "is": kind} for name, kind in names.items()]}
    return {
        "model": model,
        "messages": [{"role": "system", "content": NAME_PROMPT},
                     {"role": "user", "content": json.dumps(note, ensure_ascii=False)}],
        "temperature": 0,
        "max_tokens": MAX_TOKENS,
        "stream": False,
        "response_format": {"type": "json_schema", "json_schema": {
            "name": "name", "strict": True, "schema": {
                "type": "object", "additionalProperties": False, "required": ["name"],
                "properties": {"name": {"type": "string",
                                        "enum": [*names, NO_NAME]}}}}},
    }


_NAME_WORD = re.compile(r"\w+(?:'(?!s\b)\w+)*(?:'s\b)?")
# Words of a name that name nothing, and those a text may leave out.
_SMALL_WORDS = frozenset("the of in an a under below on at".split())
_PLACE_WORDS = frozenset("island city town village".split())


def _name_words(text: str) -> list[str]:
    """The words of a text without "'s" and a plural's "s"."""
    words = (word.removesuffix("'s")
             for word in _NAME_WORD.findall(text.replace("\u2019", "'")))
    return [word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss")
            else word for word in words]


def holds_name(lead: dict[str, Any], name: str, kind: str) -> bool:
    """Whether a lead's own words hold the name the model picked: a small
    model picks a name that is only alike far too often. Of a person, the
    first or the last name; of a place, every word ("mushrooms cave",
    "Moss" for Moss Island), one of them written as a name when only
    one is there. Who said it counts for a place ("my cellar")."""
    text = f"{lead.get('subject') or ''} . {lead.get('detail') or ''}"
    if kind == "place" and lead.get("source_kind") == knowledge.NPC:
        text += f" . {lead.get('source_name') or ''}"
    words = _name_words(text)
    said = {word.casefold() for word in words}
    written = {word.casefold() for word in words if word[:1].isupper()}
    mine = [word.casefold() for word in _name_words(name)
            if word.casefold() not in _SMALL_WORDS]
    if not mine:
        return False
    if kind == "person":
        return mine[0] in written or mine[-1] in written
    there = [word for word in mine if word in said]
    return (set(mine) - said <= _PLACE_WORDS and
            (len(there) > 1 or any(word in written for word in there)))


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
                 transport: Transport = urllib_transport,
                 clock: Callable[[], float] = time.time,
                 pace: float = PACE_SECONDS, timeout: float = REQUEST_TIMEOUT,
                 gate: BackgroundGate = BACKGROUND_GATE,
                 graph: Callable[[], Any] = lambda: None):
        self.url = endpoint_url(url)
        self.model = model.strip()
        self.tag = f"leads/{self.model}/{PROMPT_VERSION}"
        self.__key = key
        self.store, self.character = store, character
        self.transport, self.clock = transport, clock
        self.pace, self.timeout = pace, timeout
        self.gate = gate
        # The world graph, and the names closest to a text
        # (embeddings.Embeddings.nearest, set when embeddings are on).
        self.graph = graph
        self.nearest: Callable[..., list[str] | None] | None = None
        self._places: Any = None
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self.next_at = 0.0
        self.backoff_until: float | None = None
        self._failures = 0
        # By knowledge row, or ("lead", id).
        self._refusals: dict[Any, int] = {}
        self.sent = self.read = self.leads = self.discarded = self.named = 0
        self.no_answer = self.errors = 0
        self.last_error, self.last_error_at = "", None
        if public_host(self.url):
            log.warning("leads endpoint is a public address: her knowledge would "
                        "leave the machine; point it at a local or lab host")

    def __repr__(self) -> str:
        return f"LeadReader(model={self.model!r})"

    # The game's side: no I/O.

    def offer(self, row_id: int | None = None) -> None:
        """A new knowledge row: read it at the next paced turn."""
        self._wake.set()

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {"active": True, "model": self.model, "tag": self.tag,
                    "sent": self.sent, "read": self.read, "leads": self.leads,
                    "discarded": self.discarded, "named": self.named,
                    "no_answer": self.no_answer,
                    "errors": self.errors,
                    "last_error": self.last_error, "last_error_at": self.last_error_at,
                    "backoff_until": self.backoff_until}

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
        """One paced turn: the newest unread knowledge row, else a lead that
        names nothing she knows. Returns the seconds until the next turn."""
        now = self.clock()
        if self.backoff_until is not None and now < self.backoff_until:
            return self.backoff_until - now
        if now < self.next_at:
            return self.next_at - now
        character = self.character()
        memory = self.store() if character else None
        if memory is None:
            return IDLE_SECONDS
        rows = memory.knowledge(character, kinds=knowledge.KINDS, unread_by=self.tag,
                                limit=1, timeout=5.0)
        if not rows:
            return self._name_a_lead(memory, character)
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

    def _name_a_lead(self, memory: Any, character: str) -> float:
        """Ask once what an unresolved lead means (module docstring); the
        seconds until the next turn."""
        from . import curiosity
        graph = self.graph()
        if self.nearest is None or graph is None:
            return IDLE_SECONDS
        lead = next((lead for lead in memory.leads(character, status="unresolved",
                                                   limit=LEAD_CAP, timeout=5.0)
                     if lead["read_as"] is None and
                     lead["kind"] in curiosity.ERRAND_KINDS), None)
        if lead is None:
            return IDLE_SECONDS
        if self._places is None or self._places.graph is not graph or \
                self._places.size != len(graph.nodes):
            self._places = curiosity.Places(graph)
        places = self._places
        name = curiosity.read_lead(places, lead)
        names = {} if name or places.shared(lead["subject"]) else \
            places.names(lead["map"], leave_out=lead["source_name"] or "")
        if names:
            near = self.nearest(f"{lead['subject']}. {lead['detail']}", names,
                                limit=NEAREST_NAMES)
            if near is None:
                return IDLE_SECONDS
            names = {known: names[known] for known in near}
        if names:
            wait = self.gate.acquire()
            if wait:
                return wait
            began = self.clock()
            node = graph.nodes.get(lead["map"])
            asked = self._ask_name(lead, names, str(getattr(node, "name", "") or ""))
            self._paced(began)
            if asked is None:
                return self.next_at - self.clock()
            name = asked
        memory.set_leads_read_as(character, [(lead["id"], name)], timeout=5.0)
        if name:
            with self._lock:
                self.named += 1
            log.info("leads: a lead is read as %s", name)
        return max(0.0, self.next_at - self.clock())

    def _ask_name(self, lead: dict[str, Any], names: dict[str, str],
                  heard_on: str) -> str | None:
        """The model's pick when the lead's words hold it, "" for none; None
        to ask again later. Releases the gate (held by the caller)."""
        key = ("lead", lead["id"])
        try:
            with self._lock:
                self.sent += 1
            answer = send(self.transport, self.url, self.__key,
                          name_request(self.model, lead, names, heard_on), self.timeout,
                          label="leads")
        except NoAnswer:
            with self._lock:
                self.no_answer += 1
            answer = ""
        except RetryableError as error:
            self._error(str(error), backoff=True)
            return None
        except Refused as error:
            self._refusals[key] = self._refusals.get(key, 0) + 1
            self._error(str(error), backoff=True)
            if self._refusals[key] < REFUSALS_PER_TEXT:
                return None
            del self._refusals[key]
            return ""
        finally:
            self.gate.release()
        self._ok()
        try:
            name = json.loads(answer)["name"]
        except (ValueError, TypeError, KeyError, RecursionError):
            return ""
        return (name if isinstance(name, str) and name in names and
                holds_name(lead, name, names[name]) else "")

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
          character: Callable[[], str],
          graph: Callable[[], Any] = lambda: None) -> "LeadReader | NullLeads":
    """The reader the configuration asks for: ``NullLeads`` with no URL.
    Raises local_model.ConfigError for an unusable URL or key file."""
    if not url.strip():
        return NullLeads()
    key = read_key_file(key_file, label="leads") if key_file is not None else ""
    return LeadReader(url, model=model, key=key, store=store, character=character,
                      graph=graph)
