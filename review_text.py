"""The large model's words on a half-day review (docs/REVIEW.md, step 3).

``notes`` turns a computed report (review.py) into a page of plain lines,
``validate`` keeps of the model's answer only what names a finding and
gives no figure, and ``Explainer`` asks once a report, on the reviewer's
thread, through the chat's endpoint.

**Hints for the owner.** The figures and findings are code's and stand
without this. No word of it becomes a setting, a task or feedback
(AGENTS.md). The model never sees raw messages, chat or journal pages.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any, Callable

from .journals import grounded
from .local_model import (BACKGROUND_TIMEOUT, ConfigError, LargeSlot, NoAnswer, Refused,
                          RetryableError, Transport, endpoint_url, public_host,
                          read_key_file, send, urllib_transport)

log = logging.getLogger(__name__)

PROMPT_VERSION = "p1"
# The large model's context is 8k tokens, for the notes and the answer.
NOTES_CHARACTERS = 6000
MAX_TOKENS = 4096
TEMPERATURE = 0.3
SUMMARY_WORDS = 120
SUGGESTIONS = 3
# More findings than this make a suggestion about everything.
ABOUT = 3
TEXT_CHARACTERS = 400
SCENES = 3
RETRY_SECONDS = 3600.0
# An answer with no usable words: the report's fault, not the model's.
USELESS_TRIES = 3
ERROR_LIMIT = 160
# The figure of the next report that shows whether a suggestion about a
# finding worked. Code picks it: the model chose some that did not fit.
MEASURES = {"stall": "time stalled", "errand-share": "time on errands",
            "empty-trips": "trips that did nothing", "poor-farm": "XP an hour",
            "repeat-death": "deaths", "xp-drop": "XP an hour",
            "offline": "time off or held", "model-errors": "failed model requests"}

SYSTEM_PROMPT = (
    "You help the owner of Sera, a program that plays the fantasy role-playing game "
    "Atrinik by itself. You get a report on her last half-day. Its figures and "
    "findings were computed and are right; a finding is time she lost. Answer with "
    "JSON only:\n"
    "- readings: for the findings you can say something useful about, one or two "
    "sentences on what the finding may mean, using what the report says about it. "
    "Skip a finding you can only repeat.\n"
    "- suggestions: at most three, the most useful first. Each says what the owner "
    "could look at or try in the program, and lists the findings it is about.\n"
    f"- summary: how the half-day went and what held her back, at most {SUMMARY_WORDS} "
    "words.\n"
    "Rules: use only the report. Never write a number, in digits or in words: the "
    "owner sees the figures beside your text. Call her rate "
    "\"XP an hour\". Never name a finding by its id in a "
    "text. You do not know the cause of a stall: say \"may\" or \"perhaps\". Do not "
    "advise what she already does by herself, such as resting. Plain, short English, "
    "about \"she\" and \"her\".")

RULES = {"held": "held on the spot by blows from something not in view",
         "pacing": "stepping back and forth on a few squares",
         "circling": "entering the same map again and again without getting on",
         "idle": "standing still with nothing to wait for"}
# A figure, in digits or in words. "XP an hour", "half-day", "back and
# forth" and "doubled back" are none. The words are the usual ones, not all.
# "Once" counts at the end of a clause, not as in "once her bags are full".
_NUMBER = re.compile(
    r"\d|%|\b(?:zero|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve"
    r"|(?:thir|four|fif|six|seven|eigh|nine)teen"
    r"|(?:twen|thir|for|fif|six|seven|eigh|nine)t(?:y|ies)"
    r"|dozens?|hundreds?|thousands?|millions?|billions?|trillions?|percent(?:age)?|couple"
    r"|half(?![- ]days?\b)|halve[ds]?|thirds?|quarters?|(?<!at )once(?=\s*(?:[.,;:!?)]|$)"
    r"|\s+(?:in|on|at|during|while|for)\b)|twice|thrice|second time"
    r"|(?:four|fif|six|seven|eigh|nin|ten|eleven|twelf|hundred|thousand)ths?"
    r"|(?:thir|four|fif|six|seven|eigh|nine)teenths?"
    r"|(?:twen|thir|for|fif|six|seven|eigh|nine)tieths?"
    r"|(?:two|three|four|five|six|seven|eight|nine|ten|hundred)fold"
    r"|double[ds]?(?! back)|(?:triple|quadruple)[ds]?"
    r"|(?:one|single)[- ](?:deaths?|levels?|times?|trips?|stalls?)"
    r"|(?<!XP )(?<!experience )(?:an?|one|full|whole|entire|single|another)[- ]"
    r"(?:(?!half)\w+[- ])?(?:hour|minute|day|week))\b", re.I)
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
_SPACE = re.compile(r"\s+")


def _has_figure(text: str) -> bool:
    """Whether a text has a figure: a usual one in words, or any character
    that is a number (a half sign, a Roman numeral sign)."""
    return bool(_NUMBER.search(text)) or any(
        unicodedata.numeric(one, None) is not None for one in text)


def _hour(rate: Any) -> str:
    return "not known" if rate is None else f"{rate:,} XP an hour"


def _finding(finding: dict[str, Any], name: Callable[[str], str]) -> str:
    """A finding in plain words, with its figures."""
    v = finding["figures"]
    lost = f"{finding['minutes']:.0f} minutes lost"
    code = finding["code"]
    if code == "stall":
        return (f"stall at {name(v['map'])}: {RULES.get(v['rule'], v['rule'])}, "
                f"{v['times']} time(s), {lost}, while doing: {v['doing']}")
    if code == "errand-share":
        return (f"errands: {v['share']:.0%} of her farming hours were spent on errands and "
                f"walks around the farms, {lost}")
    if code == "empty-trips":
        examples = f" (such as: {'; '.join(v['examples'])})" if v.get("examples") else ""
        return (f"empty trips: {v['empty']} of {v['trips']} {v['kind']} trips did "
                f"nothing{examples}, {lost}")
    if code == "poor-farm":
        return (f"poor farm: {name(v['farm'])} gave {_hour(v['worth'])} with its errands, "
                f"{name(v['better'])} {_hour(v['better_worth'])}, {lost}")
    if code == "repeat-death":
        where = f"at {name(v['map'])}" if "map" in v else f"from {v['cause']}"
        return f"deaths: {v['deaths']} {where}, {v['xp_lost']:,} XP lost"
    if code == "xp-drop":
        return (f"slower: {_hour(v['per_hour'])}, after at least {_hour(v['before'])} in both "
                f"reports before, {lost}")
    if code == "offline":
        return f"no record for {finding['minutes']:.0f} minutes: off, disconnected or held"
    if code == "model-errors":
        return f"model requests for {v['user']}: {v['failed']} of {v['sent']} failed"
    return f"{code}: {lost}"


def _scene(scene: dict[str, Any] | None) -> str:
    """What code can say of a stall: who was in view and what she did."""
    if scene is None:
        return ""
    data = scene.get("data") or {}
    seen = list(dict.fromkeys(str(row[0]) for row in data.get("creatures") or () if row))[:6]
    done = [str(action) for action in list(data.get("actions") or {})[:4]]
    said = [f"in view: {', '.join(seen) if seen else 'nobody'}"]
    if done:
        said.append(f"she did mostly: {', '.join(done)}")
    if scene.get("reason"):
        said.append(f"it ended with: {scene['reason']}")
    return "; ".join(said)


def notes(report: dict[str, Any], scenes: dict[int, dict[str, Any]],
          name: Callable[[str], str]) -> str:
    """What the model reads, at most NOTES_CHARACTERS: the findings first,
    since the end is what gets cut. ``scenes`` are the costliest stalls' by
    id; ``name`` a map's name."""
    when, xp = report["time"], report["xp"]
    lines = [f"She played {when['played_hours']} hours."]
    if report["rates"]:
        lines.append(f"She gained {_hour(xp['per_hour'])}.")
        if report["previous"] and report["previous"][0]["per_hour"] is not None:
            lines.append(f"In the report before: {_hour(report['previous'][0]['per_hour'])}.")
    else:
        lines.append("That is too little play for any rate.")
    totals = report["totals"]
    lines.append(f"Deaths: {totals['deaths']}. Emergency recalls: {totals['recalls']}. "
                 f"Stalled: {report['stalls']['minutes']:.0f} minutes.")
    lines.append("Findings:" if report["findings"] else "Findings: none, nothing stood out.")
    for finding in report["findings"]:
        lines.append(f"{finding['id']}: {_finding(finding, name)}")
        said = _scene(next((scenes[one] for one in finding["scenes"] if one in scenes), None))
        if said:
            lines.append(f"   {said}")
    if report["better"]:
        lines.append("The findings of the report before:")
        lines.extend(f"- {_finding(one, name)}: now {one['now']}" for one in report["better"])
    lines.append("Her time: " + ", ".join(
        f"{row['activity']} {row['share']:.0%}" for row in when["activities"]))
    lines.extend(f"Farm {name(row['farm'])}: {row['on_minutes']:.0f} minutes there, "
                 f"{row['around_minutes']:.0f} around it, {_hour(row['worth'])} in all"
                 for row in report["farms"][:6])
    lines.extend(f"Died at {name(row['map'])}: {row['cause']}" for row in report["deaths"][-5:])
    lines.extend(f"Trips, {row['kind']}: {row['count']}, {row['minutes']:.0f} minutes, "
                 f"{row['empty']} did nothing" for row in report["trips"])
    lines.extend(f"Version {row['version']}: {row['hours']} hours, {_hour(row['xp_hour'])}"
                 for row in report["versions"])
    out, size = [], 0
    for line in lines:
        line = _SPACE.sub(" ", line).strip()
        if size + len(line) + 1 > NOTES_CHARACTERS:
            break
        out.append(line)
        size += len(line) + 1
    return "\n".join(out)


def names_in(report: dict[str, Any], scenes: dict[int, dict[str, Any]],
             name: Callable[[str], str]) -> list[str]:
    """Every name in the report that holds a figure, the longest first: the
    model may write those (a farm called "ruins 0303" or "Half Moon Inn"). A
    bare number is no name: it would let that figure through."""
    found: set[str] = set()

    def look(value: Any, key: str = "") -> None:
        if isinstance(value, dict):
            for one, inner in value.items():
                look(inner, one)
        elif isinstance(value, list):
            for inner in value:
                look(inner, key)
        elif isinstance(value, str) and key in ("map", "farm", "better", "version"):
            found.update((value, name(value)))
        elif isinstance(value, str) and key == "examples":
            found.add(value.partition(" · ")[0])   # a trip's label

    look(report)
    for scene in scenes.values():
        found.update(str(row[0]) for row in (scene.get("data") or {}).get("creatures") or ()
                     if row)
    return sorted((one for one in found if _has_figure(one) and
                   any(map(str.isalpha, _NUMBER.sub("", one)))),
                  key=lambda one: (-len(one), one))


def build_request(model: str, report: dict[str, Any], text: str) -> dict[str, Any]:
    ids = [finding["id"] for finding in report["findings"]]
    said = {"type": "string"}
    # No finding, no reading and no suggestion: the grammar allows none.
    some = {"maxItems": len(ids)} if ids else {"maxItems": 0}
    one = {"type": "string", "enum": ids} if ids else said

    def shape(**properties: Any) -> dict[str, Any]:
        return {"type": "object", "additionalProperties": False,
                "required": list(properties), "properties": properties}

    return {
        "model": model,
        "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                     {"role": "user", "content": f"The report:\n{text}"}],
        "temperature": TEMPERATURE, "max_tokens": MAX_TOKENS, "stream": False,
        "response_format": {"type": "json_schema", "json_schema": {
            "name": "review", "strict": True, "schema": shape(
                readings={"type": "array", **some, "items": shape(finding=one, text=said)},
                suggestions={
                    "type": "array", "maxItems": min(SUGGESTIONS, some["maxItems"]),
                    "items": shape(findings={"type": "array", "items": one}, text=said)},
                summary=said)}},
    }


def _cut(text: str, limit: int) -> str:
    """Whole sentences within ``limit`` characters."""
    kept = ""
    for sentence in _SENTENCE_END.split(text):
        if len(kept) + len(sentence) + 1 > limit:
            break
        kept = f"{kept} {sentence}".strip()
    return kept


def validate(answer: str, report: dict[str, Any], known: str,
             names: list[str]) -> tuple[dict[str, Any] | None, int]:
    """The words to keep of an answer, or None without a usable summary,
    and how many sentences went. A sentence goes when it has a figure
    outside a name of the report, or a name the report does not have."""
    try:
        found = json.loads(answer)
    except (ValueError, RecursionError):
        return None, 0
    if not isinstance(found, dict):
        return None, 0
    ids, dropped = {finding["id"]: finding["code"] for finding in report["findings"]}, 0

    def words(value: Any, limit: int = TEXT_CHARACTERS) -> str:
        nonlocal dropped
        if not isinstance(value, str):
            return ""
        # Half a character, which JSON can hold, is one no database takes.
        value = value.encode("utf-8", "ignore").decode()
        text, gone = grounded(_SPACE.sub(" ", value).strip(), f"Sera Atrinik {known}")
        kept = []
        for sentence in _SENTENCE_END.split(text) if text else ():
            bare = sentence
            for one in names:
                bare = re.sub(re.escape(one), " ", bare, flags=re.I)
            if _has_figure(bare):
                gone += 1
            else:
                kept.append(sentence)
        dropped += gone
        return _cut(" ".join(kept), limit)

    def rows(name: str) -> list[dict[str, Any]]:
        value = found.get(name)
        return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []

    readings: dict[str, str] = {}
    for row in rows("readings"):
        one = row.get("finding")
        if isinstance(one, str) and one in ids and one not in readings:
            text = words(row.get("text"))
            if text:
                readings[one] = text
    suggestions = []
    for row in rows("suggestions"):
        about = row.get("findings")
        about = list(dict.fromkeys(one for one in about if isinstance(one, str))) if isinstance(
            about, list) else []
        text = words(row.get("text"))
        if text and about and all(one in ids for one in about) and not any(
                text == other["text"] for other in suggestions):
            about = about[:ABOUT]
            suggestions.append({"findings": about, "text": text, "measures": list(
                dict.fromkeys(MEASURES[ids[one]] for one in about))})
    summary = words(found.get("summary"), 2 * TEXT_CHARACTERS)
    if len(summary.split()) > SUMMARY_WORDS:
        short = ""
        for sentence in _SENTENCE_END.split(summary):
            if len(f"{short} {sentence}".split()) > SUMMARY_WORDS:
                break
            short = f"{short} {sentence}".strip()
        summary = short
    if not summary:
        return None, dropped
    return {"summary": summary, "readings": readings,
            "suggestions": suggestions[:SUGGESTIONS]}, dropped


class Explainer:
    """Asks the large model for a report's words, once a report. The
    reviewer's thread calls ``step``; an answer may take minutes."""

    active = True

    def __init__(self, url: str, *, model: str, key: str = "", slot: LargeSlot,
                 name: Callable[[str], str] = str, transport: Transport = urllib_transport,
                 clock: Callable[[], float] = time.time, timeout: float = BACKGROUND_TIMEOUT):
        self.url, self.model, self.__key = endpoint_url(url), model.strip(), key
        self.slot, self.name = slot, name
        self.transport, self.clock, self.timeout = transport, clock, timeout
        self.tag = f"review/{self.model}/{PROMPT_VERSION}"
        self._lock = threading.Lock()
        self.sent = self.answered = self.no_answer = self.errors = self.dropped = 0
        self.last_error, self.last_error_at = "", None
        # The report at hand, its useless answers, and when to ask again.
        self._of: tuple[str, int] | None = None
        self._useless, self._next = 0, 0.0
        self._done = False
        # Words the database did not take yet.
        self._unsaved: dict[str, Any] | None = None
        if public_host(self.url):
            log.warning("review endpoint is a public address: her record would leave the "
                        "machine; point it at a local or lab host")

    def __repr__(self) -> str:
        return f"Explainer(model={self.model!r})"

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {"active": True, "model": self.model, "sent": self.sent,
                    "answered": self.answered, "no_answer": self.no_answer,
                    "errors": self.errors, "dropped": self.dropped,
                    "last_error": self.last_error, "last_error_at": self.last_error_at}

    def step(self, store: Any, character: str, *, oldest: float) -> bool:
        """Write the words of her newest report if it has none and ended at
        ``oldest`` or later: a newer one is due otherwise."""
        newest = store.reviews(character, limit=1)
        if not newest or newest[0]["until"] < oldest:
            return False
        report = newest[0]
        if self._of != (character, report["id"]):
            self._of, self._useless, self._next = (character, report["id"]), 0, 0.0
            self._unsaved, self._done = None, "text" in report
        if self._done:
            return False
        if self._unsaved is None:
            if self.clock() < self._next:
                return False
            if not report["time"]["played_hours"]:
                self._done = True   # off all the time: nothing to say
                return False
            if not self.slot.take():
                return False
            try:
                self._unsaved = self._ask(store, character, report)
            finally:
                self.slot.release()
            if self._unsaved is None:
                return False
        store.save_review_text(character, report["id"], self._unsaved)
        self._unsaved, self._done = None, True
        return True

    def _ask(self, store: Any, character: str,
             report: dict[str, Any]) -> dict[str, Any] | None:
        stalls = [finding["scenes"][0] for finding in report["findings"]
                  if finding["code"] == "stall" and finding["scenes"]][:SCENES]
        scenes = {one: found for one in stalls
                  if (found := store.stall_scene(character, one)) is not None}
        text = notes(report, scenes, self.name)
        self._next = self.clock() + RETRY_SECONDS
        with self._lock:
            self.sent += 1
        try:
            answer = send(self.transport, self.url, self.__key,
                          build_request(self.model, report, text), self.timeout,
                          label="review")
        except RetryableError as error:
            # The model may be away (a game on its host): an hour later.
            self._error(str(error))
            return None
        except (NoAnswer, Refused) as error:
            if isinstance(error, NoAnswer):
                with self._lock:
                    self.no_answer += 1
            else:
                self._error(str(error))
            self._no_use()
            return None
        found, dropped = validate(answer, report, text, names_in(report, scenes, self.name))
        with self._lock:
            self.answered += 1
            self.dropped += dropped
        if found is None:
            self._no_use()
            log.info("review: no usable words (%d sentence(s) dropped)", dropped)
            return None
        return {**found, "model": self.tag, "at": self.clock()}

    def _no_use(self) -> None:
        self._useless += 1
        self._done = self._useless >= USELESS_TRIES

    def _error(self, message: str) -> None:
        with self._lock:
            self.errors += 1
            self.last_error = message[:ERROR_LIMIT]
            self.last_error_at = self.clock()
        log.info("review: %s", message[:ERROR_LIMIT])


def build(url: str, *, model: str, key_file: Path | None, slot: LargeSlot,
          name: Callable[[str], str] = str) -> Explainer | None:
    """The explainer the configuration asks for: None without a chat model,
    or with a URL or key file that cannot be used (logged)."""
    if not url.strip():
        return None
    try:
        key = read_key_file(key_file, label="review") if key_file is not None else ""
        return Explainer(url, model=model, key=key, slot=slot, name=name)
    except (ConfigError, ValueError) as error:
        log.error("review texts off: %s", error)
        return None
