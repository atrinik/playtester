"""The playtester's feedback queue: deduplicated drafts with evidence.

docs/LEARNING_AND_FEEDBACK.md 4.10, phase F5 ("F5 as built" there records
how this differs from the design). A producer turns something she saw into
a ``Finding``; ``note`` fingerprints it, merges it into the stored draft of
the same fingerprint (or starts one) and renders the draft's body from its
evidence with one template.

Nothing here leaves the machine. This module opens no socket and imports
no network library: drafts are rows in her memory database, shown on the
dashboard's read-only Feedback tab and by ``atrinik-playtester feedback
list|show``. The running bot queues every draft it has screened for the
filer, and only the separate filer (``feedback file``, feedback_filer.py,
phase F6) talks to GitHub: it files queued items and keeps their issues up
to date (owner decision, 2026-12-11). The owner may still reject or edit an
item with ``atrinik-playtester feedback reject|edit`` (cli.py).

Privacy (4.10.4): drafts carry only authored text and her own state.

- Text from the game appears only as excerpts, in a fenced code block whose
  fence is longer than any backtick run in it, with ``<!--``, ``-->`` and
  control characters removed, so a ``@name``, ``#123``, link or forged
  fingerprint line in it is inert. Names (items, books, maps) appear only
  as inline code, the same way.
- Every excerpt line naming another character she has seen is dropped, not
  masked.
- Before a draft is stored, its title and body are checked against every
  private term (her account, character and server address, the invite
  code, other characters' names): a draft containing one is not stored.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Collection, Iterable

log = logging.getLogger(__name__)

KINDS = ("bug", "hint", "balance", "qol", "clarity")
# atrinik/tools takes only the farm balance evidence for its farming
# analyzer (owner decision, 2026-12-17); the feedback App must be installed
# there, or its items are held (feedback_filer.NotInstalled).
REPOS = ("atrinik/content", "atrinik/classic", "atrinik/playtester", "atrinik/tools")
STATUSES = ("draft", "approved", "checking", "needs-review", "filing", "filed",
            "filed-unlabelled", "fixed", "closed", "rejected", "duplicate", "snoozed",
            "failed", "withdrawn")

# Excerpts: at most this many lines and characters in a draft (4.10.3).
EXCERPT_LINES = 10
EXCERPT_CHARS = 1500
# Lists merged across occurrences, newest kept: what she tried, and the
# items of an aggregate draft.
TRIED_LIMIT = 10
ITEMS_LIMIT = 50

# The organization's issue types (owner decision, 2026-11-19), and the
# type an item without one is filed with, by kind.
ISSUE_TYPES = ("Bug", "Feature", "Task")
DEFAULT_ISSUE_TYPES = {"bug": "Bug", "hint": "Task", "balance": "Task", "qol": "Feature",
                       "clarity": "Task"}
# Every issue the filer opens also carries this label, which the owner
# creates by hand in each repository (the filer never creates labels).
FILED_LABEL = "playtester"
LABEL_LIMIT = 10
LABEL_CHARS = 50
TITLE_CHARS = 256
BODY_CHARS = 60_000

FINGERPRINT_PREFIX = "Playtester fingerprint: "
FOOTER = "Filed by the Atrinik playtester, which keeps this issue up to date."
# The footer of bodies rendered before automatic filing (owner decision,
# 2026-12-11): still accepted, and replaced by ``FOOTER`` when sent.
LEGACY_FOOTER = "Filed by the Atrinik playtester after owner review."
SHORT_FINGERPRINT = re.compile(r"^pt-[0-9a-f]{12}$")
RELATED_PREFIX = "Possibly related: "
RELATED_LIMIT = 10
# The per-map strict-route drafts of before the aggregate (owner decision,
# 2026-12-11): merged by the running bot, never queued or filed on their own.
STRICT_LEGACY_PREFIX = "routing:strict-unroutable:/"

# The component version that matters for an issue in each repository, from
# a draft's ``versions`` evidence: a closed issue's problem counts as back
# only in a newer one (owner decision, 2026-12-11).
RELEVANT_VERSION = {"atrinik/content": "content", "atrinik/classic": "server",
                    "atrinik/playtester": "playtester", "atrinik/tools": "analyzer"}
_VERSION = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")

# Removed from anything rendered: HTML comment delimiters (a comment would
# hide text from the reader but not from the filer), control characters
# and the invisible formatting characters that reorder or hide text.
_COMMENT = re.compile(r"<!--|-->")
_INVISIBLE = re.compile(
    "[\x00-\x08\x0b-\x1f\x7f-\x9f\u00ad\u061c\u180e\u200b-\u200f\u2028-\u202e"
    "\u2060-\u2069\ufeff\U000e0000-\U000e007f]")
# Game markup ("[b]", "[a=#charname]"): removed before names are compared.
_MARKUP = re.compile(r"\[/?[a-z]+(?:=[^\]]*)?\]", re.I)
_BACKTICKS = re.compile(r"`+")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


class PrivateText(ValueError):
    """A draft would contain a private term; it is not stored."""


def fingerprint(kind: str, repo: str, subject: str, claim: str) -> str:
    """sha256 of (kind, repo, subject, normalized claim), hex (4.10.2)."""
    material = "\n".join((kind, repo, subject, " ".join(claim.split()).casefold()))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def producer_key(kind: str, repo: str, claim: str) -> str:
    """Which producer made a report: each of hers fixes its kind, repo and
    claim (the owner chat's claim is the owner's message), so this hash
    tells two producers apart without reading their subjects. The meaning
    dedupe never compares two reports of one producer (embeddings.py)."""
    material = "\n".join((kind, repo, " ".join(claim.split()).casefold()))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def short_fingerprint(digest: str) -> str:
    """The form drafts and issues show: ``pt-`` and 12 hex digits."""
    return f"pt-{digest[:12]}"


def inert(text: str) -> str:
    """Text with comment delimiters and invisible characters removed; a
    removal that forms a new delimiter ("<!<!---->") is removed too."""
    text = _INVISIBLE.sub("", str(text))
    while True:
        cleaned = _COMMENT.sub("", text)
        if cleaned == text:
            return cleaned
        text = cleaned


def _longest_run(text: str) -> int:
    return max((len(run) for run in _BACKTICKS.findall(text)), default=0)


def code(text: Any) -> str:
    """Inline code: a delimiter longer than any backtick run inside, padded
    when the text starts or ends with a backtick (CommonMark code spans)."""
    body = " ".join(inert(text).split())
    if not body:
        return "` `"
    fence = "`" * (_longest_run(body) + 1)
    pad = " " if body.startswith("`") or body.endswith("`") else ""
    return f"{fence}{pad}{body}{pad}{fence}"


def quote(lines: Iterable[str]) -> str:
    """A fenced code block holding ``lines`` verbatim, made inert."""
    body = "\n".join(inert(line).rstrip() for line in lines)
    fence = "`" * max(3, _longest_run(body) + 1)
    return f"{fence}text\n{body}\n{fence}"


def _term_pattern(term: str) -> re.Pattern:
    return re.compile(rf"(?<!\w){re.escape(term)}(?!\w)", re.I)


def fold(text: Any) -> str:
    """Text as names are compared: NFKC, invisible characters and game
    markup removed, whitespace collapsed, case folded."""
    text = unicodedata.normalize("NFKC", str(text))
    text = _MARKUP.sub(" ", _INVISIBLE.sub("", text))
    return " ".join(text.split()).casefold()


def private_terms(values: Iterable[Any]) -> list[str]:
    """The distinct, folded, non-trivial terms to keep out of drafts."""
    terms = {fold(value) for value in values if value}
    return sorted(term for term in terms if len(term) >= 2)


def names_private(text: str, terms: Collection[str]) -> str | None:
    """The first private term ``text`` contains as a word, or None; both
    are compared folded (``fold``), so "[b]Zo[/b]" or a full-width or
    zero-width-split name still matches."""
    clean = inert(unicodedata.normalize("NFKC", str(text)))
    folded = fold(clean)
    # Markup removed with nothing in its place, after invisible characters
    # are gone: "Zo[\u200bb]e" and "[b]Mal[/b]lory" join up again.
    folded_joined = fold(_MARKUP.sub("", clean))
    for candidate in (folded, folded_joined):
        for term in terms:
            if term in candidate and _term_pattern(term).search(candidate):
                return term
    return None


def excerpt(texts: Iterable[str], names: Collection[str]) -> list[str]:
    """Excerpt lines from authored texts: blank lines dropped, every line
    naming one of ``names`` (other characters she has seen, case folded)
    dropped whole, then at most ``EXCERPT_LINES`` lines and
    ``EXCERPT_CHARS`` characters."""
    terms = private_terms(names)
    kept: list[str] = []
    size = 0
    for text in texts:
        for line in str(text).splitlines():
            line = inert(line).strip()
            if not line or names_private(line, terms):
                continue
            room = EXCERPT_CHARS - size
            if room <= 0 or len(kept) >= EXCERPT_LINES:
                return kept
            if len(line) > room:
                line = line[:max(0, room - 1)].rstrip() + "…"
            kept.append(line)
            size += len(line)
    return kept


# Prose in evidence is a list of parts: a plain string is the playtester's
# own wording, ``{"code": text}`` a name or value from the game, rendered as
# inline code.
Part = Any


def name(text: Any) -> dict[str, str]:
    """A part holding a name or value from the game (rendered as code)."""
    return {"code": str(text)}


def prose(*parts: Part) -> list[Part]:
    return [part if isinstance(part, dict) else str(part) for part in parts]


def _parts(parts: Any) -> str:
    if isinstance(parts, str):
        parts = [parts]
    out = []
    for part in parts or ():
        if isinstance(part, dict) and "code" in part:
            out.append(code(part["code"]))
        else:
            out.append(inert(part))
    return "".join(out)


def _day(at: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(at))


def utc_day(at: float) -> str:
    """The day of a time, UTC: drafts never carry the time of day she played."""
    return time.strftime("%Y-%m-%d", time.gmtime(at))


@dataclass(frozen=True, slots=True)
class Finding:
    """One thing a producer found: ``subject`` and ``claim`` (with kind and
    repo) are its fingerprint; ``evidence`` renders its body; a repeat with
    an ``occurrence`` key already counted adds no occurrence."""
    kind: str
    repo: str
    subject: str
    claim: str
    title: str
    evidence: dict[str, Any] = field(default_factory=dict)
    labels: tuple[str, ...] = ()
    issue_type: str = ""
    occurrence: str = ""

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError(f"unknown feedback kind {self.kind!r}")
        if self.repo not in REPOS:
            raise ValueError(f"unknown feedback repository {self.repo!r}")
        if not self.subject or not self.claim or not self.title:
            raise ValueError("a finding needs a subject, a claim and a title")

    @property
    def fingerprint(self) -> str:
        return fingerprint(self.kind, self.repo, self.subject, self.claim)


def merge_evidence(stored: dict[str, Any] | None, new: dict[str, Any]) -> dict[str, Any]:
    """The new evidence, keeping what earlier occurrences added: ``tried``
    lines (newest ``TRIED_LIMIT``), and an aggregate's ``items`` and the
    ``content_items`` that say what the content says about each (by
    ``key``, newest ``ITEMS_LIMIT``), unless the new evidence has
    ``replace_items``: then its lists replace the stored ones."""
    merged = dict(new)
    if not isinstance(stored, dict):
        return merged
    tried = [line for line in stored.get("tried", []) if line not in new.get("tried", [])]
    merged["tried"] = (tried + list(new.get("tried", [])))[-TRIED_LIMIT:]
    for name in ("items", "content_items"):
        if new.get("replace_items"):
            # The producer rebuilt the whole list: what it left out is gone.
            break
        items: dict[str, Any] = {}
        for item in [*stored.get(name, []), *new.get(name, [])]:
            if isinstance(item, dict) and item.get("key"):
                items.pop(item["key"], None)
                items[item["key"]] = item
        if items:
            merged[name] = list(items.values())[-ITEMS_LIMIT:]
    return merged


def render(evidence: dict[str, Any], *, digest: str, occurrences: int, days: int,
           first_seen: float, last_seen: float) -> str:
    """The draft body (4.10.3), from its evidence and counts."""
    out: list[str] = []

    def section(title: str, lines: list[str], block: str = "") -> None:
        for line in lines:
            # A paragraph never opens with a code span: a name there could
            # read as a fence opening to a lenient parser (producer bug).
            if line.startswith(("`", "~")):
                raise ValueError(f"a {title!r} line starts with a code span")
        if block or lines:
            out.extend((f"### {title}", *([block] if block else []), *lines, ""))

    section("What happened", [_parts(evidence.get("what"))])
    where = [_parts(evidence.get("where"))] if evidence.get("where") else []
    versions = evidence.get("versions") or {}
    shown = [f"{label} {code(versions[key])}" for key, label in (
        ("content", "Content"), ("server", "Classic server"),
        ("playtester", "playtester"), ("analyzer", "farming analyzer")) if versions.get(key)]
    if shown:
        where.append(", ".join(shown) + ".")
    section("Where", [" ".join(where)] if where else [])
    section("What she tried", [f"- {_parts(line)}" for line in evidence.get("tried", [])])
    saw: list[str] = []
    excerpts = [str(line) for line in evidence.get("excerpts", [])][:EXCERPT_LINES]
    saw.extend(f"- {_parts(item['text'])}" for item in evidence.get("items", [])
               if isinstance(item, dict) and item.get("text"))
    saw.extend(_parts(note) for note in evidence.get("notes", []))
    section("What she saw", saw, quote(excerpts) if excerpts else "")
    section("What she expected", [_parts(evidence["expected"])]
            if evidence.get("expected") else [])
    section("What the content says", [f"- {_parts(line)}" for line in [
        *evidence.get("content", []),
        *(item["text"] for item in evidence.get("content_items", [])
          if isinstance(item, dict) and item.get("text"))]])
    section("What the server source says", [f"- {_parts(line)}"
                                            for line in evidence.get("server", [])])
    state = _parts(evidence.get("state")) if evidence.get("state") else ""
    present = int(evidence.get("players_present", 0) or 0)
    if present:
        state = (state + " " if state else "") + (
            f"{present} other player{'s' if present != 1 else ''} in view.")
    section("Her state", [state] if state else [])
    section("Occurrences", [
        f"{occurrences} time{'s' if occurrences != 1 else ''} on {days} "
        f"day{'s' if days != 1 else ''}; first {_day(first_seen)}, last {_day(last_seen)}."])
    out.extend(("---", f"{FINGERPRINT_PREFIX}{short_fingerprint(digest)}", FOOTER))
    return "\n".join(out) + "\n"


def _fingerprint_lines(lines: list[str]) -> list[tuple[int, str]]:
    """(index, fingerprint) of each fingerprint line outside fenced code."""
    found: list[tuple[int, str]] = []
    fence = ""
    for index, line in enumerate(lines):
        match = _FENCE.match(line)
        if fence:
            if (match and match.group(1)[0] == fence[0] and
                    len(match.group(1)) >= len(fence) and not line.strip(" `~")):
                fence = ""
            continue
        # A backtick fence's info string has no backtick (CommonMark): a
        # line such as "```a```" is a code span, not a fence.
        if match and not (match.group(1)[0] == "`" and "`" in line[match.end():]):
            fence = match.group(1)
            continue
        if line.startswith(FINGERPRINT_PREFIX):
            found.append((index, line[len(FINGERPRINT_PREFIX):].strip()))
    return found


def fingerprints_outside_code(body: str) -> list[str]:
    """The fingerprint lines of a body outside fenced code blocks: the only
    ones the filer (F6) may read, so one quoted from the game counts for
    nothing."""
    return [value for _, value in _fingerprint_lines(body.splitlines())]


def issue_url_pattern(repo: str, *, comment: bool = False) -> re.Pattern:
    """An issue URL (or, with ``comment``, also an issue comment URL) of
    ``repo``: the only links the filer stores or adds to a body."""
    suffix = r"(?:#issuecomment-\d+)?" if comment else ""
    return re.compile(rf"^https://github\.com/{re.escape(repo)}/issues/(\d+){suffix}$")


def outgoing(item: dict[str, Any], related: Iterable[Any] | None = None) -> str:
    """The body the filer sends for an item (``compose``): its stored body
    with the closed issue it came back after and its related issues, both
    only as issue URLs of its own repository and never its own issue, and
    the current footer. ``related`` (``{"url": ...}`` entries) defaults to
    the item's stored ones."""
    pattern = issue_url_pattern(str(item.get("repo") or ""))
    if related is None:
        try:
            related = json.loads(item.get("remote_candidates_json") or "[]")
        except (TypeError, ValueError):
            related = []
    own = str(item.get("issue_url") or "")
    urls = [str(entry.get("url", "")) for entry in (related if isinstance(related, list) else [])
            if isinstance(entry, dict)]
    previous = str(item.get("previous_issue_url") or "")
    return compose(str(item.get("body_md") or ""),
                   related=[url for url in urls if pattern.match(url) and url != own],
                   previous=previous if pattern.match(previous) and previous != own else "")


def compose(body: str, *, related: Iterable[str] = (), previous: str = "") -> str:
    """The body the filer sends, from a stored one: a legacy footer replaced
    by ``FOOTER``, and before the footer's ``---`` (or its fingerprint
    line) a line naming the issue this problem came back after and a
    "Possibly related:" line. ``related`` and ``previous`` must be issue
    URLs the filer validated; nothing else is added, so the stored body's
    screen still covers the result."""
    lines = str(body).rstrip("\n").split("\n")
    marks = _fingerprint_lines(lines)
    end = marks[-1][0] if marks else len(lines)
    for index in range(len(lines) - 1, end, -1):
        if lines[index] == LEGACY_FOOTER:
            lines[index] = FOOTER
            break
    related = [str(url) for url in related if url and url != previous][:RELATED_LIMIT]
    added = ([f"It came back after {previous} was closed as completed."] if previous else []) + (
        [RELATED_PREFIX + ", ".join(related)] if related else [])
    if added:
        at = end - 1 if marks and end > 0 and lines[end - 1] == "---" else end
        block = [*added, ""]
        if at > 0 and lines[at - 1].strip():
            block.insert(0, "")
        lines[at:at] = block
    return "\n".join(lines) + "\n"


def issue_sha(title: Any, body: Any) -> str:
    """sha256 of an issue's title and body, compared as GitHub may store
    them (line ends as "\\n", outer white space dropped): how the filer
    tells whether a person edited an issue since she last wrote it."""
    title = str(title or "").strip()
    body = str(body or "").replace("\r\n", "\n").strip()
    return hashlib.sha256(f"{title}\n{body}".encode("utf-8")).hexdigest()


def version_key(text: Any) -> tuple[int, int, int] | None:
    """The first ``v?MAJOR.MINOR.PATCH`` in ``text``, or None."""
    match = _VERSION.search(str(text or ""))
    return (int(match.group(1)), int(match.group(2)), int(match.group(3))) if match else None


def newer(version: Any, than: Any) -> bool:
    """Whether ``version`` is newer than ``than``; unparseable on either
    side is never newer."""
    mine, theirs = version_key(version), version_key(than)
    return mine is not None and theirs is not None and mine > theirs


def relevant_version(repo: str, versions: Any) -> str:
    """The version of the component an issue in ``repo`` is about, from a
    draft's ``versions`` evidence ("" when unknown)."""
    key = RELEVANT_VERSION.get(str(repo))
    value = versions.get(key) if key and isinstance(versions, dict) else None
    return str(value) if value else ""


def note(memory: Any, character: str, finding: Finding, *, at: float | None = None,
         private: Collection[str] = (), timeout: float = 0.25
         ) -> tuple[int, bool] | None:
    """Store ``finding`` as a new draft or another occurrence of its draft.

    Returns the row id and whether the draft is new, or None when the draft
    would contain a private term (nothing is stored). An item's title and
    body are rendered again on each occurrence until it is filed, and while
    the playtester keeps its issue up to date (``BotMemory.record_feedback``);
    a rejected or closed item only gains occurrences, and a fixed one starts
    over as a new draft when the problem comes back in a newer version.
    ``private`` must be the running bot's full set of private terms: a
    stored render counts as screened (``screened_at``).
    """
    at = time.time() if at is None else at
    digest = finding.fingerprint
    terms = private_terms(private)

    def build(stored: dict[str, Any] | None, occurrences: int, days: int,
              first_seen: float, last_seen: float) -> dict[str, Any]:
        evidence = merge_evidence(stored, finding.evidence)
        body = render(evidence, digest=digest, occurrences=occurrences, days=days,
                      first_seen=first_seen, last_seen=last_seen)
        title = " ".join(inert(finding.title).split())
        hit = names_private("\n".join((title, body, finding.subject, *finding.labels,
                                        finding.issue_type)), terms)
        if hit is not None:
            raise PrivateText("a private term")
        return {"title": title, "body_md": body,
                "evidence_json": json.dumps(evidence, ensure_ascii=False,
                                            separators=(",", ":"), sort_keys=True),
                "labels_json": json.dumps(list(finding.labels)),
                "issue_type": finding.issue_type}

    try:
        found = memory.record_feedback(
            character, fingerprint=digest, repo=finding.repo, kind=finding.kind,
            subject=finding.subject, at=at, occurrence=finding.occurrence,
            build=build, timeout=timeout,
            version=relevant_version(finding.repo, finding.evidence.get("versions")))
    except PrivateText:
        # Never logged with the term or the text: only that it happened. A
        # stored item that would now name one is withheld for good (only an
        # explicit owner action, phase F6, may release it).
        log.warning("feedback draft %s not kept: it named a private term",
                    short_fingerprint(digest))
        try:
            memory.withhold_feedback_fingerprint(character, digest, timeout=timeout)
        except Exception as error:
            log.warning("feedback draft %s not withheld: %s", short_fingerprint(digest), error)
        return None
    # Its producer, for the meaning dedupe (embeddings.py): best effort,
    # an item without one is never compared.
    setter = getattr(memory, "set_feedback_producer", None)
    if setter is not None:
        try:
            setter(character, found[0], producer_key(finding.kind, finding.repo,
                                                     finding.claim), timeout=timeout)
        except Exception as error:
            log.info("feedback draft %s: producer not recorded: %s",
                     short_fingerprint(digest), error)
    return found


WITHHELD_TITLE = "(withheld: it names a private term)"
# Every field of a stored item a reader may show or file; all are screened.
SCREENED_FIELDS = ("title", "body_md", "subject", "labels_json", "issue_type", "error")
# Common words: a private term among these (an account named "the") would
# withhold nearly every draft, so it is warned about.
COMMON_WORDS = frozenset((
    "a", "an", "the", "and", "or", "of", "to", "in", "on", "at", "it", "is", "be", "by",
    "for", "with", "from", "as", "you", "she", "her", "he", "his", "they", "this", "that",
    "door", "gate", "key", "book", "sign", "lever", "map", "level", "server", "content",
    "classic", "playtester", "what", "where", "time", "times", "day", "days", "first",
    "last", "read", "item", "items", "text"))


def common_terms(private: Collection[str]) -> list[str]:
    """The private terms that are common words (see ``COMMON_WORDS``)."""
    return [term for term in private_terms(private) if term in COMMON_WORDS]


def screen(items: Iterable[dict[str, Any]], private: Collection[str]) -> list[int]:
    """Check stored items against the private terms before anyone sees or
    files them (the dashboard, the CLI and the filer all call it): a term
    learned after an item was rendered, or one in an item past draft, is
    caught here. Every shown field (``SCREENED_FIELDS``) is checked. A
    failing or already withheld item is marked ``withheld`` and those
    fields are blanked in place; withholding is never undone here. Returns
    the ids that newly failed, for ``BotMemory.withhold_feedback``."""
    terms = private_terms(private)
    newly: list[int] = []
    for item in items:
        text = "\n".join(str(item.get(key) or "") for key in SCREENED_FIELDS)
        failed = names_private(text, terms)
        if failed is not None and not item.get("withheld"):
            newly.append(int(item["id"]))
        if failed is not None or item.get("withheld"):
            item.update(withheld=True, title=WITHHELD_TITLE, body_md="", subject="",
                        labels_json="[]", issue_type="", error="")
        else:
            item["withheld"] = False
    return newly


def readable(item: dict[str, Any]) -> bool:
    """Whether a reader without the running bot's full private terms (the
    CLI) may show an item's text: not withheld, and screened by the bot
    since its text last changed."""
    return (not item.get("withheld") and
            float(item.get("screened_at") or 0) >= float(item.get("updated_at") or 0) and
            float(item.get("updated_at") or 0) > 0)


def issue_type(item: dict[str, Any]) -> str:
    """The issue type an item is filed with: its own, else its kind's."""
    chosen = str(item.get("issue_type") or "")
    return chosen if chosen in ISSUE_TYPES else DEFAULT_ISSUE_TYPES.get(
        str(item.get("kind") or ""), "Task")


def labels(item: dict[str, Any]) -> list[str]:
    """An item's labels as stored (invalid JSON is none)."""
    try:
        value = json.loads(item.get("labels_json") or "[]")
    except (TypeError, ValueError):
        return []
    return [str(label) for label in value] if isinstance(value, list) else []


def clean_title(title: str) -> str:
    """A title the owner typed: one line, inert, at most ``TITLE_CHARS``."""
    title = " ".join(inert(title).split())
    if not title:
        raise ValueError("the title is empty")
    if len(title) > TITLE_CHARS:
        raise ValueError(f"the title is longer than {TITLE_CHARS} characters")
    return title


def clean_labels(values: Iterable[str]) -> list[str]:
    """Labels the owner typed: trimmed, distinct, at most ``LABEL_LIMIT``."""
    out: list[str] = []
    for value in values:
        label = " ".join(inert(value).split())
        if not label:
            continue
        if len(label) > LABEL_CHARS or "," in label:
            raise ValueError(f"invalid label {label!r}")
        if label.casefold() not in {known.casefold() for known in out}:
            out.append(label)
    if len(out) > LABEL_LIMIT:
        raise ValueError(f"more than {LABEL_LIMIT} labels")
    return out


def clean_body(body: str, digest: str) -> str:
    """A body the owner wrote: made inert, and ending with this item's
    fingerprint footer outside any code block (added when missing; a body
    with the legacy footer keeps it, and the filer replaces it when it
    sends the body). A body that shows another fingerprint outside code is
    refused: the filer reads those for deduplication."""
    text = "\n".join(inert(line).rstrip() for line in str(body).splitlines()).strip("\n")
    short = short_fingerprint(digest)
    found = fingerprints_outside_code(text)
    if any(value != short for value in found):
        raise ValueError("the body shows another item's fingerprint")
    if short not in found:
        text = f"{text}\n\n---\n{FINGERPRINT_PREFIX}{short}\n{FOOTER}"
    if not fingerprints_outside_code(text + "\n"):
        # The appended footer landed inside an unclosed fence.
        raise ValueError("the body leaves a code block open")
    if len(text) > BODY_CHARS:
        raise ValueError(f"the body is longer than {BODY_CHARS} characters")
    return text + "\n"


def rerender(item: dict[str, Any]) -> str:
    """An item's body rendered again from its stored evidence and counts."""
    evidence = json.loads(item.get("evidence_json") or "{}")
    return render(evidence if isinstance(evidence, dict) else {},
                  digest=str(item["fingerprint"]), occurrences=int(item["occurrences"]),
                  days=int(item.get("days") or 1), first_seen=float(item["first_seen"]),
                  last_seen=float(item["last_seen"]))


def markdown_copy(item: dict[str, Any]) -> str:
    """What the owner files by hand without the App key (the dry run): where
    it goes, its labels, type and title, then the Markdown body exactly as
    the filer would send it (``outgoing``)."""
    target = str(item.get("target") or "new-issue")
    if target.startswith("comment:"):
        head = [f"Comment on: {target.removeprefix('comment:')}"]
    else:
        head = [f"Repository: {item['repo']} (a new issue)",
                f"Labels: {', '.join([*labels(item), FILED_LABEL])}",
                f"Type: {issue_type(item)}",
                f"Title: {item['title']}"]
    return "\n".join(head) + "\n\n" + outgoing(item)


def search_terms(subject: str) -> list[str]:
    """What the filer looks for in existing issue titles besides the
    fingerprint (4.10.2): a subject's map path (``door:/map:x,y`` gives
    ``/map``), or else its name (``formula:book_exp_mod`` gives
    ``book_exp_mod``). Quotes are removed; very short terms are dropped."""
    _, _, rest = str(subject).partition(":")
    if rest.startswith("/"):
        path, _, coordinates = rest.rpartition(":")
        rest = path if path and re.fullmatch(r"-?\d+,-?\d+", coordinates) else rest
    term = " ".join(rest.replace('"', " ").split())
    return [term] if len(term) >= 4 else []
