"""The first feedback producers (docs/LEARNING_AND_FEEDBACK.md 4.11.5, F5).

Each producer is a function of what she already keeps: a stored
observation row (authored text only, after the ingestion filter), her own
stats and skills, and her own gear's effective stats (equipment.py). None
reads chat, the network or another player's text. They return ``Finding``s
for ``feedback.note``:

- **"+N with no effect"** (4.8.3): an examined item of hers whose name shows
  "+N" on a type and base that gain nothing from it (by the rule of her
  live server's release, learned with "/version"). One aggregate
  ``clarity`` draft for ``atrinik/classic`` lists the families she met.
- **Book experience at low Int** (4.11.2): an authored book she read at Int
  10 or lower, where ``book_exp_mod`` is negative. One ``bug`` draft for
  ``atrinik/classic``.
- **Typos** in authored lock and sign text, from a small list of common
  slips. One ``clarity`` draft per source for ``atrinik/content``.

Friction producers (owner request, 2026-12-07) report her own trouble to
``atrinik/playtester``, from her own counts only:

- **Strict errand with no route**: a strict-safety errand (bank, sale,
  storage, identify) found no route to the same authored map
  ``STRICT_REPEATS`` times in a UTC day. One aggregate ``bug`` draft lists
  every map and errand (owner decision, 2026-12-11; the per-map drafts of
  before are merged into it, client.AtrinikClient.merge_strict_drafts),
  each with the maps she was refused from that day.
- **Unanswered heal casts**: ``HEAL_REPEATS`` heals in a UTC day got no
  answer from the server and were sent again: true drops only, with no
  new action timer and no swing of hers in the way. A heal lost to her own
  swing is the known melee race and never counts. One ``bug`` draft.

Pattern producers (owner choices, 2026-12-17) read her counts over the
last ``PATTERN_DAYS`` days, kept in her memory (``tally``):

- **Silent server refusals**: FIREs the server dropped without a word,
  for ``atrinik/classic`` (``silent_refusals``).
- **Farm balance evidence**: her measured XP per hour on a spot against
  the farming analyzer's prediction (``farm_balance``).
- **Her own bugs**: the same stall, loop or futile action on several days,
  or a trip that keeps failing for the same reason, one draft per pattern
  (``self_bugs``).
- **Closed ways** (owner decision, 2026-12-27): an authored friendly
  character who keeps closing the only way she knows to a place, for
  ``atrinik/content`` (``blocked_ways``).
"""

from __future__ import annotations

import calendar
import hashlib
import json
import math
import re
import time
from pathlib import Path
from typing import Any, Collection, Iterable, Sequence

from . import constants as c
from . import feedback
from .feedback import Finding, excerpt, name, prose, utc_day
from .observations import MARKUP

# The locked inputs and this build, for each draft's "Where".
_VERSIONS: dict[str, str] | None = None
LOCK_PATH = Path(__file__).with_name("dependencies.lock.json")


def versions() -> dict[str, str]:
    """Locked content and Classic server releases and this playtester's
    build. The server's is the locked source release; the client puts the
    live one over it (client.feedback_versions; owner decision,
    2026-12-27). The lock is read as JSON, not through the downloader
    module."""
    global _VERSIONS
    if _VERSIONS is None:
        found: dict[str, str] = {}
        try:
            inputs = json.loads(LOCK_PATH.read_text(encoding="utf-8"))["inputs"]
            for key, lock_key in (("content", "content"), ("server", "classic_server")):
                release = inputs.get(lock_key, {}).get("release")
                if isinstance(release, str) and release:
                    found[key] = release
        except Exception:
            pass
        try:
            from .build_info import build_info
            build = build_info()
            if build.get("commit"):
                found["playtester"] = (f"{build['version'] or 'unreleased'} "
                                       f"({build['short_commit']})")
        except Exception:
            pass
        _VERSIONS = found
    return dict(_VERSIONS)


def public_map(path: Any) -> str | None:
    """A map path a draft may name: an authored map path ("/..."), never a
    player's own map file (``/players/``) or anything else the client was
    told. An apartment is named by its authored template path, which
    carries no player."""
    path = str(path or "")
    if not path.startswith("/") or "/players/" in path or path.startswith("/players"):
        return None
    return path


def _stat(stats: dict[str, Any], key: str) -> int | None:
    value = stats.get(key)
    try:
        return None if value is None else int(value)
    except (TypeError, ValueError):
        return None


def state_parts(stats: dict[str, Any], extra: Iterable[str] = ()) -> list[Any]:
    """Her own state: level, extras such as "Int 9", health."""
    parts = []
    level = _stat(stats, "level")
    if level:
        parts.append(f"Level {level}")
    parts.extend(extra)
    hp, maxhp = _stat(stats, "hp"), _stat(stats, "maxhp")
    if maxhp:
        parts.append(f"HP {hp or 0}/{maxhp}")
    return prose("; ".join(parts) + ".") if parts else []


# "+N with no effect" (4.8.3).
PLUS_N_SUBJECT = "presentation:plus-n-no-effect"
PLUS_N_CLAIM = "an item's name shows +N where its type and base stats gain nothing from it"
# EffectiveStats notes (equipment.effective_stats) that say exactly that.
NO_EFFECT_NOTES = (re.compile(r"^[+-]\d+ on .+ adds no AC: "),
                   re.compile(r"^[+-]\d+ on .+ adds nothing: "))


def plus_n_no_effect(entries: Iterable[tuple[str, int, int, Any]], *,
                     stats: dict[str, Any], at: float) -> Finding | None:
    """One aggregate finding from her gear: ``entries`` are (family name,
    item type, "+N", EffectiveStats) of identified items she carries. An
    entry counts when its effective stats come from her examine (an
    artifact can add base stats the archetype lacks; a light needs none,
    since it adds nothing at all) and a note says the "+N" adds nothing.
    On a live server with the new "+N" rule (equipment.PLUS_N_EFFECT_RELEASE)
    armour adds it to AC and a light glows stronger for it, so their notes
    say so and they no longer count. The family is the authored archetype
    name (or the generic family), never the shown name, which a player
    could have set."""
    items = []
    for family, item_type, magic, effective in entries:
        if not magic or effective is None or not family:
            continue
        if effective.source != "examine" and item_type != c.TYPE_LIGHT_APPLY:
            continue
        if not any(p.match(note) for note in effective.notes for p in NO_EFFECT_NOTES):
            continue
        why = ("a light gives no stats when worn" if item_type == c.TYPE_LIGHT_APPLY
               else "it has no base AC, WC, damage, block or absorb, and examine shows none")
        items.append({"key": f"{family}|{magic:+d}",
                      "text": prose(name(family), f" shown as {magic:+d}: {why}.")})
    if not items:
        return None
    families = sorted({item["key"].split("|")[0] for item in items})
    return Finding(
        kind="clarity", repo="atrinik/classic", subject=PLUS_N_SUBJECT, claim=PLUS_N_CLAIM,
        title="Item names show “+N” on gear it adds nothing to in combat",
        evidence={
            "what": prose(
                "Her identified gear shows a magic bonus (“+N”) in its name "
                "on items whose type and base stats gain nothing from it. The bonus "
                "adds only to AC, WC, damage, block and absorb the item already has "
                "(a launcher's goes to its arrows), so on these items it means a "
                "lighter weight and a higher price, not a combat bonus, and nothing "
                "on the item says so."),
            "where": prose("Items she carried; the server's item names and descriptions."),
            "versions": versions(),
            "tried": [prose(f"{utc_day(at)}: examined her gear; ",
                            *[part for index, family in enumerate(families)
                              for part in ((", " if index else ""), name(family))],
                            " showed a “+N” with no combat effect.")],
            "items": items,
            "expected": prose(
                "Either no “+N” on such items, or a description that says "
                "what the bonus does on them."),
            "server": [
                prose(name("server/src/living.c"), " lines 564-593 add the bonus only "
                      "to a non-zero base AC, block, absorb, WC and damage."),
                prose(name("server/src/treasure.c"), " lines 833-854 make an item with "
                      "a bonus lighter and more valuable."),
                prose(name("server/src/item.c"), " lines 1003-1011 describe the base "
                      "values without the bonus."),
            ],
            "state": state_parts(stats),
        },
        labels=("enhancement", "component: server"), issue_type="Feature",
        occurrence=f"{','.join(families)}|{time.strftime('%Y-%m-%d', time.gmtime(at))}",
    )


# Book experience at low Int (4.11.2): types/book.c book_exp_mod, Int 0-10.
BOOK_EXP_MOD = (-3.00, -2.00, -1.90, -1.80, -1.70, -1.60, -1.50, -1.40, -1.30,
                -1.20, -1.10)
BOOK_SUBJECT = "formula:book_exp_mod"
BOOK_CLAIM = "book_exp_mod is negative below Int 11, so a book gives no experience"


def book_experience(row: dict[str, Any], *, stats: dict[str, Any], literacy: int | None,
                    players_present: int = 0) -> Finding | None:
    """A finding when she read an authored book (a stored ``book``
    observation) at an Int whose ``book_exp_mod`` is negative."""
    if row.get("source_kind") != "book" or not row.get("authored"):
        return None
    intelligence = _stat(stats, "int")
    if intelligence is None or not 0 <= intelligence < len(BOOK_EXP_MOD):
        return None
    at = float(row.get("at") or row.get("last_at") or time.time())
    factor = BOOK_EXP_MOD[intelligence]
    title = str(row.get("source_name") or "")
    book = ["the book ", name(title)] if title else ["an authored book"]
    where = public_map(row.get("map"))
    extra = [f"Int {intelligence}"] + ([f"Literacy {literacy}"] if literacy else [])
    return Finding(
        kind="bug", repo="atrinik/classic", subject=BOOK_SUBJECT, claim=BOOK_CLAIM,
        title="Books give no experience below Int 11: book_exp_mod is negative",
        evidence={
            "what": prose(
                "Reading a book at Int 10 or lower gives no experience at all, and "
                "the book's one-time experience is used up. ", name("book_exp_mod"),
                " is negative for Int 0 to 10, so the book's experience becomes "
                "negative, which counts as none, and the book is still marked read. "
                "The table's comment says low Int should give less experience, not "
                "none; the values read as if their sign were wrong."),
            "where": (prose("She read ", *book, " on map ", name(where), ".") if where
                      else prose("She read ", *book, ".")),
            "versions": versions(),
            "tried": [prose(f"{utc_day(at)}: read ", *book, f" at Int {intelligence}.")],
            "notes": [prose(f"At Int {intelligence} the factor is ",
                            name(f"{factor:.2f}"), ".")],
            "expected": prose("Less experience from books at low Int, not none."),
            "server": [
                prose(name("server/src/types/book.c"), " lines 73-76 (", name("book_exp_mod"),
                      "): -3.00 at Int 0 rising to -1.10 at Int 10, then 1.00 from Int 11."),
                prose(name("server/src/types/book.c"), " line 163 multiplies the book's "
                      "experience by it; line 175 marks the book read."),
                prose(name("server/src/skill_util.c"), " lines 192-194: ",
                      name("calc_skill_exp"), " returns 0 for negative experience."),
            ],
            "state": state_parts(stats, extra),
            "players_present": players_present,
        },
        labels=("bug", "component: server"), issue_type="Bug",
        occurrence=f"book:{row.get('text_hash') or title}",
    )


# Typos (4.11.5): a small list of common slips, matched as whole words in
# authored lock and sign text with markup removed.
TYPO_SOURCES = {"door": "door", "gate": "gate", "lever": "lever", "sign": "sign",
                "magic_mouth": "magic mouth"}
_SMALL_WORDS = "a|an|the|to|is|of|and|you|it|in|on|be|for|with|are|was"
TYPO_PATTERNS: tuple[tuple[re.Pattern, str], ...] = (
    (re.compile(rf"\b({_SMALL_WORDS})\s+\1\b", re.I), "a repeated word"),
    (re.compile(r"\b(?:a|an)\s+(?:the|a|an)\b", re.I), "two articles"),
)
MISSPELLINGS = {
    "teh": "the", "recieve": "receive", "recieved": "received", "seperate": "separate",
    "untill": "until", "wich": "which", "thier": "their", "occured": "occurred",
    "definately": "definitely", "accross": "across", "acheive": "achieve",
    "beleive": "believe", "existance": "existence", "wierd": "weird", "alot": "a lot",
    "tommorow": "tomorrow", "begining": "beginning", "sucess": "success",
    "neccessary": "necessary", "truely": "truly", "noone": "no one",
    "posession": "possession", "gaurd": "guard", "entrence": "entrance",
    "dissapear": "disappear", "dissapeared": "disappeared", "occassion": "occasion",
}
_WORD = re.compile(r"[A-Za-z']+")


def find_typos(text: str) -> list[tuple[str, str]]:
    """(slip as written, what it is) for each slip, in order, once each."""
    plain = " ".join(MARKUP.sub("", str(text)).split())
    found: dict[str, str] = {}
    for pattern, what in TYPO_PATTERNS:
        for match in pattern.finditer(plain):
            found.setdefault(match.group(0), what)
    for match in _WORD.finditer(plain):
        correct = MISSPELLINGS.get(match.group(0).casefold())
        if correct:
            found.setdefault(match.group(0), f"probably “{correct}”")
    return list(found.items())


_SOURCE_KEY = re.compile(r"^(?P<prefix>[a-z_]+):(?P<map>/[^:]*):(?P<x>-?\d+),(?P<y>-?\d+)$")


def typo(row: dict[str, Any], *, names: Collection[str] = (), stats: dict[str, Any] | None = None,
         players_present: int = 0) -> Finding | None:
    """A finding for slips in an authored lock or sign text (a stored
    observation of a door, gate, lever, sign or magic mouth whose text is
    exactly authored). ``names`` are other characters she has seen: excerpt
    lines naming one are dropped."""
    label = TYPO_SOURCES.get(str(row.get("source_kind") or ""))
    if label is None or not row.get("authored"):
        return None
    key = str(row.get("source_key") or "")
    where = _SOURCE_KEY.match(key)
    if where is None or public_map(where.group("map")) is None:
        return None
    # Slips only from the lines that may be quoted: none from a dropped one.
    lines = excerpt([str(row.get("text") or "")], names)
    slips = find_typos("\n".join(lines))
    if not slips:
        return None
    map_path, x, y = where.group("map"), int(where.group("x")), int(where.group("y"))
    at = float(row.get("at") or row.get("last_at") or time.time())
    listed = [part for index, (slip, what) in enumerate(slips)
              for part in (("; " if index else ""), name(slip), f" ({what})")]
    return Finding(
        kind="clarity", repo="atrinik/content", subject=key, claim="a typo in its text",
        title=f"Typo in the {label} text at {map_path} ({x},{y})",
        evidence={
            "what": prose(f"The {label}'s text has {'a slip' if len(slips) == 1 else 'slips'}: ",
                          *listed, "."),
            "where": prose("Map ", name(map_path), f" ({x},{y})."),
            "versions": versions(),
            "tried": [prose(f"{utc_day(at)}: read the {label}'s text.")],
            "excerpts": lines,
            "expected": prose("The same text without the slip."),
            "state": state_parts(stats or {}),
            "players_present": players_present,
        },
        labels=("bug", "maps"), issue_type="Bug",
        occurrence=time.strftime("%Y-%m-%d", time.gmtime(at)),
    )


# Friction producers: her own trouble, for atrinik/playtester.
STRICT_SUBJECT = "routing:strict-unroutable"
# The per-map drafts before the aggregate (subject: this and the map path).
STRICT_LEGACY_PREFIX = feedback.STRICT_LEGACY_PREFIX
STRICT_CLAIM = "a strict-safety errand finds no route to its destination"
STRICT_REPEATS = 10
# The maps an item names that the errand was refused from (the newest).
STRICT_SOURCES = 5
_STRICT_DESTINATION = re.compile(r"no route to (/\S+) avoiding every known hazard")
_STRICT_SOURCE = re.compile(r"no component route(?: for now)? from (/\S+)")
_STRICT_DAY = re.compile(r"^(\d{4}-\d{2}-\d{2}): ")


def strict_destination(error: str) -> str | None:
    """The authored destination of a strict trip's no-route error."""
    match = _STRICT_DESTINATION.search(str(error or ""))
    return public_map(match.group(1)) if match else None


def strict_source(error: str) -> str | None:
    """The authored map a strict trip's no-route error planned from."""
    match = _STRICT_SOURCE.search(str(error or ""))
    return public_map(match.group(1)) if match else None


def strict_unroutable(errand: str, destination: str, failures: int, *,
                      stats: dict[str, Any], at: float,
                      sources: Sequence[str] = ()) -> Finding | None:
    """A strict-safety errand that found no route to ``destination``
    ``failures`` times today, once that is ``STRICT_REPEATS`` or more: an
    occurrence of the one aggregate draft, whose items list every map and
    errand (keyed map and errand, each with the last day it happened and
    the authored ``sources`` it failed from that day, newest last)."""
    where = public_map(destination)
    if where is None or failures < STRICT_REPEATS or not errand:
        return None
    day = utc_day(at)
    named = [source for source in map(public_map, sources) if source][-STRICT_SOURCES:]
    origins: list[Any] = []
    for index, source in enumerate(named):
        origins.extend(((" from " if not index else ", "), name(source)))
    return Finding(
        kind="bug", repo="atrinik/playtester", subject=STRICT_SUBJECT,
        claim=STRICT_CLAIM,
        title="Strict-safety errands find no route to some destinations",
        evidence={
            "what": prose(
                "Her strict-safety errands (bank, junk sale, apartment storage, "
                "identify) route around every known hazard and give up when no "
                "route remains. The errands below kept failing for the same "
                "destination, so they never ran: money stays unbanked, junk "
                "unsold, loot unstored."),
            "where": prose("The playtester's hazard sets (navigation.py ",
                           name("_plan_strict"), "); the destinations, and the "
                           "maps she was refused from, are listed under What "
                           "she saw."),
            "versions": versions(),
            # No count in the line: a day keeps one line an errand and map
            # however often the draft is updated (feedback.merge_evidence).
            "tried": [prose(f"{day}: ", name(errand), " found no route to ", name(where),
                            f" {STRICT_REPEATS} or more times.")],
            "items": [{"key": f"{where}|{errand}",
                       "text": prose(name(errand), " to ", name(where), *origins,
                                     f": no route {STRICT_REPEATS} or more times a day; "
                                     f"last {day}.")}],
            "expected": prose(
                "A strictly safe route, or the hazard sets relaxed where they "
                "cannot hurt her, so the errand runs."),
            "state": state_parts(stats),
        },
        labels=("bug",), issue_type="Bug", occurrence=f"{day}|{errand}|{where}",
    )


def strict_legacy_tries(evidence: Any) -> list[tuple[str, str]]:
    """(day, errand) of each "What she tried" line of a per-map draft from
    before the aggregate ("2026-12-01: `bank deposit` found no route ...")."""
    found: list[tuple[str, str]] = []
    tried = evidence.get("tried", []) if isinstance(evidence, dict) else []
    for line in tried if isinstance(tried, list) else []:
        parts = [line] if isinstance(line, str) else line
        if not isinstance(parts, list) or not parts or not isinstance(parts[0], str):
            continue
        day = _STRICT_DAY.match(parts[0])
        errand = next((str(part["code"]) for part in parts
                       if isinstance(part, dict) and part.get("code")), "")
        if day and errand:
            found.append((day.group(1), errand))
    return found


HEAL_SUBJECT = "safety:heal-unanswered"
HEAL_CLAIM = "her heal casts get no answer from the server and are sent again"
HEAL_REPEATS = 5


def heal_unanswered(heal: str, count: int, *, stats: dict[str, Any],
                    at: float) -> Finding | None:
    """``count`` heals today that the server dropped, once that is
    ``HEAL_REPEATS`` or more: true drops only (SafetyPolicy._settle_heal),
    no heal, no refusal and no new action timer, with no swing of hers in
    the way. A heal lost to her own swing is the known melee race and never
    counts. ``heal`` is the last one's authored spell name, or "a heal
    item", never a shown name."""
    if count < HEAL_REPEATS or not heal:
        return None
    day = utc_day(at)
    return Finding(
        kind="bug", repo="atrinik/playtester", subject=HEAL_SUBJECT, claim=HEAL_CLAIM,
        title="Heal casts get no answer from the server",
        evidence={
            "what": prose(
                "A heal she sent got no answer from the server (no heal, no "
                "refusal and, for a cast, no new action timer) and was sent "
                "again. No swing of hers answered in its place, so it was not "
                "the known melee race. A server older than Classic pull "
                "request 702 drops a cast without a word when it finds no "
                "such spell or skill, or her action timer still runs; a "
                "newer one says which, so there a cast with no word is "
                "probably another fault."),
            "where": prose("Her safety policy (tasks.py ", name("SafetyPolicy._heal"),
                           ", ", name("SafetyPolicy._settle_heal"), "); the server's ",
                           name("socket/request.c"), " FIRE checks."),
            "versions": versions(),
            "tried": [prose(f"{day}: {HEAL_REPEATS} or more heals went unanswered "
                            "(the last: ", name(heal), ").")],
            "expected": prose("Every heal she sends lands or is refused with a word."),
            "state": state_parts(stats),
        },
        labels=("bug",), issue_type="Bug", occurrence=f"{day}",
    )


# Lock hint clarity (4.9, F9): lock_clarity.py decides which key doors are
# ``generic``; region_hint is the one draft of a region's generic doors.
# It goes to atrinik/content. It never names a key, who holds one or where
# one lies: that would spoil the puzzle it reports.
LOCK_GENERIC_PREFIX = "region-generic:"
LOCK_CLAIM = ("its key doors print only a default lock message, or none, when "
              "tried without their key")
LOCK_DIALOGUE_GAP = ("She does not read NPC dialogue yet, so an NPC who names "
                     "the key is not counted here.")
LOCK_DOOR_NOTE = ("She never tries a locked door, so a door's message is taken "
                  "from the content maps, not something she saw: it is what anyone "
                  "trying the door without its key is told.")


def _squares(site: Any) -> str:
    shown = [f"({x},{y})" for x, y in site.squares]
    return shown[0] if len(shown) == 1 else ", ".join(shown[:-1]) + " and " + shown[-1]


def _lock_label(site: Any) -> str:
    return site.label or "door"


def _door_message(site: Any) -> list[Any]:
    if not site.door_texts:
        return [f"the {_lock_label(site)} has no message"]
    parts: list[Any] = [f"the {_lock_label(site)}'s message is "]
    for index, text in enumerate(site.door_texts):
        parts.extend((" and " if index else "", name(" ".join(text.split()))))
    return parts


def _private(parts: Any, terms: Collection[str]) -> bool:
    return feedback.names_private(feedback._parts(parts), terms) is not None


def region_hint(region: str, entries: Sequence[tuple[Any, Sequence[str]]], *,
                trigger: str, day: str, private: Collection[str] = (),
                update_only: bool = False, stats: dict[str, Any] | None = None,
                players_present: int = 0) -> Finding | None:
    """The one draft of a region's ``generic`` key doors, rebuilt from every
    door of the region that is generic now (``entries``: (site, days
    met)). Its items replace the stored ones (``replace_items``), so a door
    no longer generic drops out. A door whose item would name a private
    term is left out, not the whole draft. With no door left, there is no
    claim to make: None, unless ``update_only`` (the stored item is a filed,
    open issue: client._judge_locks), which then says only that no door of
    its list qualifies now. ``trigger`` is the door whose
    meeting today made this occurrence; it counts once a day."""
    terms = feedback.private_terms(private)
    items, content_items = [], []
    for site, days in sorted(entries, key=lambda entry: entry[0].subject):
        where = public_map(site.map)
        if where is None or not days:
            continue
        squares, label = _squares(site), _lock_label(site)
        item = {"key": site.subject,
                "text": prose(name(where), f" {squares}, {label}: met on "
                              f"{len(set(days))} days, last {sorted(days)[-1]}.")}
        truth = {"key": site.subject,
                 "text": prose("At ", name(where), f" {squares}: ", *_door_message(site),
                               ".")}
        if _private(item["text"], terms) or _private(truth["text"], terms):
            continue
        items.append(item)
        content_items.append(truth)
    if not items and not update_only:
        return None
    hidden = max(0, len(items) - feedback.ITEMS_LIMIT)
    items, content_items = items[:feedback.ITEMS_LIMIT], content_items[:feedback.ITEMS_LIMIT]
    notes = [prose(LOCK_DOOR_NOTE), prose(LOCK_DIALOGUE_GAP)]
    if hidden:
        notes.insert(0, prose(f"{hidden} more doors of this region are not listed."))
    if items:
        title = f"Key doors in the {region} region print only a default lock message"
        what = prose(
            "These key doors in the region ", name(region), " print only a default "
            "lock message (“You need a special key ...”, “The ... is locked.”), or "
            "none, to anyone who tries them without their key: that is their message "
            "in the content (below). She stopped in front of each on two days or more "
            "without its key and read every sign and magic mouth on the door's map "
            "within 8 squares of it; "
            "her text parsers found no key, key holder, colour or \"does not open\" "
            "in them.")
    else:
        title = f"Key doors in the {region} region: none listed qualifies now"
        what = prose("No door from this list currently qualifies.")
    return Finding(
        kind="hint", repo="atrinik/content", subject=LOCK_GENERIC_PREFIX + region,
        claim=LOCK_CLAIM, title=title,
        evidence={"what": what,
                  "where": prose("Region ", name(region), "; each door is listed under "
                                 "What she saw."),
                  "versions": versions(),
                  "tried": [prose(f"{day}: stopped in front of a key door of the region "
                                  "without its key.")],
                  "items": items, "content_items": content_items, "replace_items": True,
                  "notes": notes,
                  "expected": prose("A message at each door, or a text near it, that hints "
                                    "at the key or where to find it."),
                  "state": state_parts(stats or {}), "players_present": players_present},
        labels=("maps",), issue_type="Task", occurrence=f"{trigger}|{day}")


# Patterns kept across days (owner choices, 2026-12-17): silent server
# refusals, farm balance evidence and her own bugs. Unlike the friction
# counts above (one process, one UTC day), these need several days, so
# their counts are kept in her memory (kind ``PATTERN_KIND``): a bounded
# dict of pattern key to amounts per UTC day and relevant version (bucket
# "DAY@VERSION") and display info, the newest key last. The version is the
# one the draft's repository is about (feedback.relevant_version): once an
# issue is closed as fixed in a version, only events of a newer version
# count again, so counts from before the fix never file it again. The
# producers below return findings only past their thresholds, dated by the
# newest qualifying day; client.AtrinikClient.note_pattern_feedback runs
# them.
PATTERN_KIND = "feedback_patterns"
# Days kept, counted back from the newest day noted, and keys kept.
PATTERN_DAYS = 14
PATTERN_LIMIT = 300
PATTERN_MAX_BYTES = 512 * 1024
_INFO_TEXT = 240
_VERSION_TEXT = 64


def _day_number(day: str) -> int:
    return calendar.timegm(time.strptime(day, "%Y-%m-%d")) // 86400


def _bucket(key: Any) -> tuple[str, str, int] | None:
    """(day, version, day number) of a bucket key "DAY" or "DAY@VERSION",
    or None for a malformed one (a date that is no date included)."""
    if not isinstance(key, str):
        return None
    day, _, version = key.partition("@")
    if len(day) != 10 or len(version) > _VERSION_TEXT:
        return None
    try:
        return day, version, _day_number(day)
    except (ValueError, OverflowError):
        return None


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) and value >= 0 else None


def _info_value(value: Any) -> Any:
    if isinstance(value, str):
        return value[:_INFO_TEXT]
    if isinstance(value, list):
        return [str(part)[:_INFO_TEXT] for part in value[:8] if isinstance(part, str)]
    return _finite(value)


def load_patterns(value: Any) -> dict[str, dict]:
    """Her stored pattern counts, validated: string keys, buckets of real
    UTC dates (and a short version) with finite non-negative amounts, info
    of short strings, string lists and numbers; at most ``PATTERN_LIMIT``
    keys, the newest kept."""
    if not isinstance(value, dict):
        return {}
    patterns: dict[str, dict] = {}
    for key, entry in list(value.items())[-PATTERN_LIMIT:]:
        if not isinstance(key, str) or not key or not isinstance(entry, dict):
            continue
        stored = entry.get("days")
        days: dict[str, dict[str, float]] = {}
        for bucket, amounts in stored.items() if isinstance(stored, dict) else ():
            if _bucket(bucket) is None or not isinstance(amounts, dict):
                continue
            kept = {str(name)[:32]: number for name, amount in amounts.items()
                    if (number := _finite(amount)) is not None}
            if kept:
                days[bucket] = kept
        if not days:
            continue
        info = entry.get("info") if isinstance(entry.get("info"), dict) else {}
        patterns[key[:400]] = {
            "pattern": str(entry.get("pattern") or "")[:40],
            "days": dict(sorted(days.items())[-PATTERN_DAYS * 4:]),
            "info": {str(name)[:32]: kept for name, item in info.items()
                     if (kept := _info_value(item)) is not None}}
    return patterns


def tally(patterns: dict[str, dict], key: str, pattern: str, day: str, *,
          version: str = "", info: dict[str, Any] | None = None,
          **amounts: float) -> None:
    """Add ``amounts`` (default one ``n``) to ``key`` on ``day`` under
    ``version``; ``info`` replaces the display fields it names. The key's
    buckets older than ``PATTERN_DAYS`` before its newest, and keys past
    ``PATTERN_LIMIT`` (the oldest), go. A malformed ``day`` counts nothing."""
    version = str(version or "").replace("@", " ")[:_VERSION_TEXT]
    bucket_key = f"{day}@{version}" if version else day
    if _bucket(bucket_key) is None:
        return
    entry = patterns.pop(key, None)
    if not isinstance(entry, dict):
        entry = {"pattern": pattern, "days": {}, "info": {}}
    patterns[key] = entry
    # A stored entry whose parts are no mapping (a corrupt store) starts
    # those parts over.
    if not isinstance(entry.get("days"), dict):
        entry["days"] = {}
    if not isinstance(entry.get("info"), dict):
        entry["info"] = {}
    bucket = entry["days"].setdefault(bucket_key, {})
    for name, amount in (amounts or {"n": 1}).items():
        bucket[name] = bucket.get(name, 0) + amount
    for name, value in (info or {}).items():
        kept = _info_value(value)
        if kept is not None:
            entry["info"][name] = kept
    parsed = {bucket: _bucket(bucket) for bucket in entry["days"]}
    newest = max(found[2] for found in parsed.values() if found is not None)
    for bucket, found in parsed.items():
        if found is None or newest - found[2] >= PATTERN_DAYS:
            del entry["days"][bucket]
    while len(patterns) > PATTERN_LIMIT:
        del patterns[next(iter(patterns))]


def prune_patterns(patterns: dict[str, dict], today: str) -> None:
    """Drop malformed buckets and those older than ``PATTERN_DAYS`` before
    ``today``, then keys with no bucket left. Never raises for one bad
    entry."""
    now = _bucket(today)
    for key in list(patterns):
        entry = patterns[key]
        days = entry.get("days") if isinstance(entry, dict) else None
        if not isinstance(days, dict):
            del patterns[key]
            continue
        for bucket in list(days):
            found = _bucket(bucket)
            if found is None or (now is not None and now[2] - found[2] >= PATTERN_DAYS):
                del days[bucket]
        if not days:
            del patterns[key]


def bounded_patterns(patterns: dict[str, dict]) -> str:
    """The counts as saved: JSON no larger than ``PATTERN_MAX_BYTES``
    (what ``BotMemory.load`` reads back), the oldest keys dropped first."""
    while True:
        encoded = json.dumps(patterns, ensure_ascii=False, separators=(",", ":"))
        if len(encoded.encode("utf-8")) <= PATTERN_MAX_BYTES - 1024 or not patterns:
            return encoded
        del patterns[next(iter(patterns))]


def window(entry: dict, at: float, since: str = "") -> list[tuple[str, dict[str, float]]]:
    """A pattern's (day, amounts) within ``PATTERN_DAYS`` up to ``at``'s
    day, oldest first; with ``since`` (the version its issue was fixed in)
    only buckets of a newer version count."""
    now = _day_number(utc_day(at))
    days: dict[str, dict[str, float]] = {}
    stored = entry.get("days") if isinstance(entry, dict) else None
    for bucket, amounts in (stored.items() if isinstance(stored, dict) else ()):
        found = _bucket(bucket)
        if found is None or not isinstance(amounts, dict):
            continue
        day, version, number = found
        if not 0 <= now - number < PATTERN_DAYS:
            continue
        if since and not feedback.newer(version, since):
            continue
        total = days.setdefault(day, {})
        for name, amount in amounts.items():
            if (value := _finite(amount)) is not None:
                total[name] = total.get(name, 0.0) + value
    return sorted(days.items())


def occurrence_at(day: str) -> float:
    """When an occurrence dated ``day`` happened, for ``feedback.note``:
    noon UTC of the day, never later than now."""
    found = _bucket(day)
    if found is None:
        return time.time()
    return min(time.time(), found[2] * 86400.0 + 43200.0)


def _span(days: Sequence[str]) -> str:
    count = len(days)
    if count == 1:
        return f"on 1 day, {days[0]}"
    return f"on {count} days, {days[0]} to {days[-1]}"


def _signature(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


# Silent server refusals -> atrinik/classic, clarity. The server's FIRE
# handler (socket_command_fire) returns without a word, and without a new
# action timer, when it finds no such spell, skill or ranged weapon, when
# the skill check fails, and while her action timer still runs; a FIRE it
# takes always gets a new timer. Since
# https://github.com/atrinik/classic/pull/702 the server says why it drops
# one, and a drop it said a word about, or one just after such a word
# (tasks.fire_told_recently), never counts. Her records show two readings (owner
# decision, 2026-12-17: both are filed): a heal or cone cast followed by
# her automatic swing's action timer and no message ("timer"), and one
# that no timer and no recognised text answered at all ("unanswered").
# This is about the server's silence, for the server's repository; whether
# her own retries are right is the playtester's heal draft
# (``heal_unanswered``, ``safety:heal-unanswered``), another issue in
# another repository.
REFUSAL_SUBJECT = "server-silence:fire"
REFUSAL_CLAIM = "the server drops a FIRE command without a message or a new action timer"
REFUSAL_CAUSES = {
    "timer": ("was followed by her automatic swing's action timer and no message, "
              "which reads as dropped while her action timer still ran (in melee a "
              "FIRE dropped for no such spell or a failed skill check reads the same)",
              "were followed by her swing's timer and no message"),
    "unanswered": ("got no answer at all: no message and no new action timer",
                   "got no answer at all"),
}
# A day counts for a cause with this many of its refusals; a cause is
# drafted once it counted on this many days within PATTERN_DAYS.
REFUSAL_DAY_COUNT = 5
REFUSAL_DAYS = 3
REFUSAL_VIA = 5


def refusal_key(cause: str) -> str:
    return f"refusal|{cause}"


def _names(values: Any, limit: int) -> list[Any]:
    """`` (`a`, `b`)`` parts for a list of names; nothing for any other value."""
    names = [str(part) for part in values if isinstance(part, str)][-limit:] \
        if isinstance(values, list) else []
    parts: list[Any] = []
    for index, part in enumerate(names):
        parts.extend((" (" if not index else ", ", name(part)))
    return parts + [")"] if parts else []


def silent_refusals(patterns: dict[str, dict], *, stats: dict[str, Any], at: float,
                    since: str = "") -> Finding | None:
    """One aggregate ``clarity`` finding for ``atrinik/classic`` once a
    refusal cause (``REFUSAL_CAUSES``) counted ``REFUSAL_DAY_COUNT`` or more
    on ``REFUSAL_DAYS`` or more days of the last ``PATTERN_DAYS`` (of a
    version newer than ``since``); an item per such cause. Its occurrence
    is the newest qualifying day."""
    items, tried, newest = [], [], ""
    for cause, (long, short) in REFUSAL_CAUSES.items():
        entry = patterns.get(refusal_key(cause))
        if not entry:
            continue
        days = [(day, int(amounts.get("n", 0))) for day, amounts in window(entry, at, since)
                if amounts.get("n", 0) >= REFUSAL_DAY_COUNT]
        if len(days) < REFUSAL_DAYS:
            continue
        total = sum(count for _, count in days)
        dates = [day for day, _ in days]
        newest = max(newest, dates[-1])
        items.append({"key": cause, "text": prose(
            f"A FIRE that {long}: {total} times {_span(dates)}",
            *_names(entry.get("info", {}).get("via"), REFUSAL_VIA), ".")})
        tried.extend(prose(f"{day}: {REFUSAL_DAY_COUNT} or more heals or casts "
                           f"{short}.") for day in dates)
    if not items:
        return None
    return Finding(
        kind="clarity", repo="atrinik/classic", subject=REFUSAL_SUBJECT, claim=REFUSAL_CLAIM,
        title="The server drops FIRE commands without telling the player",
        evidence={
            "what": prose(
                "Heals and spells she fired were dropped by the server without any "
                "message, so her client had to infer the refusal from action-timer "
                "updates (or their absence). A FIRE the server takes always gets a "
                "new action timer; one that a server older than Classic pull request "
                "702 drops gets nothing, whatever the reason: no "
                "such spell or skill, a failed skill check, or an action timer still "
                "running. A player sees the spell simply not happen."),
            "where": prose("The server's FIRE handler (", name("socket_command_fire"),
                           "); her heal and cone casts."),
            "versions": versions(),
            "tried": tried,
            "items": items,
            "notes": [prose(
                "What she saw is what is counted, not why the server dropped it: "
                "only casts with no server text count, and a heal refused with a word, "
                "or a cast whose own timer answered, never does. A swing's timer after "
                "the FIRE is the server's action-timer check in most cases, but in "
                "melee a FIRE dropped for another reason is followed by her swing too. "
                "Whether the playtester retries such heals well is tracked apart, in "
                "her own repository.")],
            "expected": prose(
                "A short message (\"You are still recovering.\", \"You cannot cast "
                "that.\") or a refusal the client can read, so a player knows the "
                "command was dropped and why."),
            "server": [
                prose(name("server/src/socket/request.c"), " lines 2785-2795 (",
                      name("socket_command_fire"), ", before Classic pull request 702, "
                      "which adds the message): return with no message when no "
                      "object matches, when ", name("check_skill_to_fire"), " fails, and "
                      "while ", name("pl->action_attack > global_round_tag"), "."),
                prose(name("server/src/socket/request.c"), " lines 2818-2820: a FIRE "
                      "that is taken sets a new action timer."),
            ],
            "state": state_parts(stats),
        },
        labels=("enhancement", "component: server"), issue_type="Feature",
        occurrence=newest,
    )


# Farm balance evidence -> atrinik/tools, balance (owner decision,
# 2026-12-17: the analyzer's repository). Her measured XP per hour on an
# analyzer spot (each farm window of
# FarmCircuitTask._observe_underperforming_spot: time on the leg's map
# only) against the farming analyzer's prediction for the build she
# fielded the whole window.
BALANCE_SUBJECT = "balance:farm-analyzer-xp-rate"
BALANCE_CLAIM = "her measured farm XP per hour differs from the farming analyzer's prediction"
BALANCE_REPO = "atrinik/tools"
# Hours measured on a spot and build, on distinct days, within PATTERN_DAYS;
# and the measured/predicted ratio outside [LOW, HIGH].
BALANCE_HOURS = 4.0
BALANCE_DAYS = 2
BALANCE_LOW = 0.5
BALANCE_HIGH = 2.0


def farm_key(spot: str, build: str) -> str:
    return f"farm|{spot}|{build}"


def analyzer_release() -> str:
    """The locked farming analyzer's release, or ""."""
    try:
        inputs = json.loads(LOCK_PATH.read_text(encoding="utf-8"))["inputs"]
        release = inputs.get("farming_analyzer", {}).get("release")
        return release if isinstance(release, str) else ""
    except Exception:
        return ""


def farm_balance(patterns: dict[str, dict], *, stats: dict[str, Any], at: float,
                 since: str = "") -> Finding | None:
    """One aggregate ``balance`` finding for ``atrinik/tools`` with an item
    per spot and build whose measured rate, over ``BALANCE_HOURS`` or more
    on ``BALANCE_DAYS`` or more days (of an analyzer newer than ``since``),
    is below ``BALANCE_LOW`` or above ``BALANCE_HIGH`` times the
    time-weighted prediction."""
    items, tried, newest = [], [], ""
    for key, entry in patterns.items():
        if entry.get("pattern") != "farm":
            continue
        days = window(entry, at, since)
        seconds = sum(amounts.get("seconds", 0.0) for _, amounts in days)
        exp = sum(amounts.get("exp", 0.0) for _, amounts in days)
        weighted = sum(amounts.get("predicted_seconds", 0.0) for _, amounts in days)
        if len(days) < BALANCE_DAYS or seconds < BALANCE_HOURS * 3600 or weighted <= 0:
            continue
        measured = exp * 3600.0 / seconds
        predicted = weighted / seconds
        ratio = measured / predicted
        if BALANCE_LOW <= ratio <= BALANCE_HIGH:
            continue
        info = entry.get("info", {})
        spot = str(info.get("name") or key.split("|")[1])
        build = str(info.get("build") or "")
        low, high = info.get("level_min"), info.get("level_max")
        level = (f"level {int(low)}" if low == high else f"levels {int(low)}-{int(high)}"
                 ) if low and high else ""
        windows = int(sum(amounts.get("windows", 0) for _, amounts in days))
        dates = [day for day, _ in days]
        newest = max(newest, dates[-1])
        items.append({"key": key[len("farm|"):], "text": prose(
            name(spot), *((" with build ", name(build)) if build else ()),
            f": {measured:,.0f} XP/h measured against {predicted:,.0f} XP/h predicted "
            f"({ratio:.0%}), over {seconds / 3600:.1f} h in {windows} windows "
            f"{_span(dates)}" + (f", at {level}" if level else "") + ".")})
        tried.extend(prose(f"{day}: farmed ", name(spot), " for experience.")
                     for day in dates)
    if not items:
        return None
    analyzer = analyzer_release()
    return Finding(
        kind="balance", repo=BALANCE_REPO, subject=BALANCE_SUBJECT, claim=BALANCE_CLAIM,
        title="Measured farm XP per hour differs from the farming analyzer's prediction",
        evidence={
            "what": prose(
                "On the farm spots below the Atrinik playtester's measured experience "
                "per hour, over hours of farming on several days, is far from what the "
                "farming analyzer predicts for the build she fielded. This is evidence "
                "for the analyzer's model (its kill experience, kill time or spawn "
                "assumptions), not a request to change the game."),
            "where": prose("The playtester's farm windows (", name("atrinik/playtester"),
                           " navigation.py ",
                           name("FarmCircuitTask._observe_underperforming_spot"),
                           "): time on the spot's map only, service trips, reconnects and "
                           "windows with a build swap excluded; the prediction is the "
                           "analyzer's ", name("xp_hour"), " for that build."),
            "versions": {**versions(), **({"analyzer": analyzer} if analyzer else {})},
            "tried": tried,
            "items": items,
            "notes": [prose("Measured against the locked farming analyzer",
                            *((" ", name(analyzer)) if analyzer else ()), ".")],
            "expected": prose(
                f"Predictions within {BALANCE_LOW:.0%} to {BALANCE_HIGH:.0%} of what "
                "she measures, so the spot ranking picks spots that pay."),
            "state": state_parts(stats),
        },
        labels=(), issue_type="Task", occurrence=newest,
    )


# Her own bugs -> atrinik/playtester, bug: stalls, loops and futile
# actions she records herself (client.record_action). One aggregate draft
# per pattern, an item per signature (as the strict-route draft), so their
# number is bounded by the patterns. A signature counts once it has
# ``threshold`` records on ``days`` or more days within PATTERN_DAYS, so a
# blip never files.
SELF_ITEMS = 20
STALL_FRAMES = 3
# The frames after those that a report names as the last stall's callers,
# without the search's and the plan's own (STALL_PLUMBING), the same
# whichever task asked.
STALL_CALLERS = 8
STALL_PLUMBING = frozenset(f"navigation.py {function}" for function in (
    "_expand_component_states", "_component_states", "route_points_iter",
    "route_points", "route_open_iter", "route_open", "graph_route_open_iter",
    "_route_points", "_plan_avoiding", "_plan_strict", "_plan_learned",
    "learned_route", "search", "_plan_tiers", "_plan", "_plan_here",
    "_plan_off_loop")) | {"route_costs.py drain"}
# The minutes of long stalls on one map that make a report: one of half an
# hour is no blip.
LONG_STALL_TOTAL_MINUTES = 30
SELF_PATTERNS: dict[str, dict[str, Any]] = {
    "loop-stall": {
        "threshold": 10, "days": 2,
        "claim": "her event loop stalls repeatedly in the same code",
        "title": "Her event loop stalls repeatedly in the same code",
        "what": ("Her event loop, which runs her connection, safety and combat, "
                 "stalled over a second again and again, each time held in the "
                 "same code (the watchdog's event-loop-stall record, from its stack "
                 "samples; a stall with none, such as garbage collection alone or a "
                 "suspended process, is not counted). While it stalls she neither "
                 "moves nor heals."),
        "expected": "That work off the event loop (the planner worker), or made cheap."},
    "farm-stall": {
        "threshold": 3, "days": 2,
        "claim": "autoplay's farm stalls repeatedly on the same map",
        "title": "Autoplay's farm stalls repeatedly on the same maps",
        "what": ("Autoplay found her farm stalled (no XP and no "
                 "real step for minutes) on the same map again and again "
                 "(autoplay-farm-stall)."),
        "expected": "A farm that never stalls there, or one that stops returning to it."},
    "route-escape": {
        "threshold": 10, "days": 2,
        "claim": "a route failure sends her into the same escape again and again",
        "title": "Route failures send her into the same escape again and again",
        "what": ("A route she could not walk put her into the route-failure escape "
                 "again and again, on the same map with the same error "
                 "(navigation-route-failure-escape)."),
        "expected": "A route that works, or a plan that stops trying it."},
    "farm-quarantine": {
        "threshold": 3, "days": 2,
        "claim": "a farm map is quarantined again and again for the same reason",
        "title": "Farm maps are quarantined again and again for the same reason",
        "what": ("She kept choosing a farm map and quarantining it again for the "
                 "same reason (farm-zone-quarantine): the spot choice does not learn "
                 "from it."),
        "expected": "A spot choice that remembers why the map failed."},
    "repeated-item": {
        "threshold": 6, "days": 3,
        "claim": "she buys or drops the same item again and again",
        "title": "She buys or drops the same item again and again",
        "what": ("She bought (shop-upgrade-buy), or dropped as obsolete "
                 "(obsolete-food-drop), the same item again and again on several "
                 "days: work that undoes itself. An item is named by its authored "
                 "archetype when she knows it; otherwise only by a signature of its "
                 "shown name (which may not be authored), which her local decision "
                 "ledger resolves."),
        "expected": "Each item bought or dropped once, unless it was really used up."},
    "trip-failed": {
        "threshold": 3, "days": 2,
        "claim": "her trips to the same place keep failing for the same reason",
        "title": "Her trips to the same places keep failing for the same reason",
        "what": ("She set out for a quest or to explore and came to nothing, again "
                 "and again for the same place and reason (autoplay-trip-failed). "
                 "Only walks that never got there count, and none ended by danger."),
        "expected": "A walk that gets there, or a plan that knows it cannot."},
    "long-stall": {
        "threshold": LONG_STALL_TOTAL_MINUTES, "days": 1, "amount": "minutes",
        "claim": "she stands stalled for a long time",
        "title": "She stands stalled for a long time",
        "what": ("She gained no XP and got nowhere for a long time (long-stall): held "
                 "by an attacker she does not see, pacing, circling, or idle with "
                 "nothing that explains it."),
        "expected": "That she notices within minutes and does something else."},
}
_STALL_STACK = re.compile(r"blocked in (.+?)( \(\d+/\d+ samples\)|$)")
_FRAME = re.compile(r"^(\S+?):\d+ (\S+)$")
_QUARANTINE = re.compile(r"^(\S+) until=\d+ after (.+)$")
_PLAYER_PATH = re.compile(r"/players/\S*")
_DIGITS = re.compile(r"\d+")
_LONG_STALL = re.compile(r"^(held|pacing|circling|idle) for (\d+) min on (/\S+)$")
_ITEM_ACTIONS = {"shop-upgrade-buy": "bought", "obsolete-food-drop": "dropped as obsolete"}


def _general(text: str, limit: int) -> str:
    """Text as a signature compares it: a player's map path replaced,
    numbers as "#", white space collapsed."""
    text = _PLAYER_PATH.sub("(a player map)", str(text))
    return " ".join(_DIGITS.sub("#", text).split())[:limit]


def stall_stack(detail: str) -> list[str]:
    """The sampled frames of an event-loop-stall record, innermost first
    ("file.py function", no line numbers); none without samples. A
    record cut at LoopWatchdog.DETAIL_LIMIT loses its samples suffix and
    perhaps half its last frame, which is dropped."""
    stack = _STALL_STACK.search(str(detail or ""))
    if not stack:
        return []
    parts = [part.strip() for part in stack.group(1).split(" < ")]
    if not stack.group(2):
        parts = parts[:-1]
    frames = []
    for part in parts:
        match = _FRAME.match(part)
        if match is None:
            break
        frames.append(f"{match.group(1)} {match.group(2)}")
    return frames


def self_pattern(action: str, detail: str, *, map_path: str = "", x: int = 0,
                 y: int = 0, authored: str = "") -> tuple[str, str, dict[str, Any]] | None:
    """(key, pattern, info) for one of her records that a self-bug pattern
    counts, else None. Info holds only what a draft may show. ``authored``:
    the authored archetype name of an item record's item, when known."""
    detail = str(detail or "")
    if action == "event-loop-stall":
        stack = stall_stack(detail)
        frames = stack[:STALL_FRAMES]
        if not frames:
            return None
        # Callers are shown, never part of the signature: one cause keeps
        # one item whichever task asked.
        return (f"self|loop-stall|{' < '.join(frames)}", "loop-stall",
                {"frames": frames,
                 "callers": [frame for frame in stack[STALL_FRAMES:]
                             if frame not in STALL_PLUMBING][:STALL_CALLERS]})
    if action == "autoplay-farm-stall":
        where = public_map(map_path)
        if where is None:
            return None
        return (f"self|farm-stall|{where}", "farm-stall",
                {"map": where, "x": int(x), "y": int(y)})
    if action == "navigation-route-failure-escape":
        where = public_map(map_path) or ""
        error = _general(detail, 160)
        return (f"self|route-escape|{where}|{error}", "route-escape",
                {"map": where, "error": error})
    if action == "farm-zone-quarantine":
        match = _QUARANTINE.match(detail)
        where = public_map(match.group(1)) if match else None
        if where is None:
            return None
        reason = _general(match.group(2).split(":")[0], 80)
        return (f"self|farm-quarantine|{where}|{reason}", "farm-quarantine",
                {"map": where, "reason": reason})
    if action == "long-stall":
        # Its own map: the stall may have ended by leaving it.
        match = _LONG_STALL.match(detail)
        where = public_map(match.group(3)) if match else None
        if match is None or where is None:
            return None
        return (f"self|long-stall|{where}|{match.group(1)}", "long-stall",
                {"map": where, "rule": match.group(1), "minutes": int(match.group(2))})
    if action in _ITEM_ACTIONS:
        item = detail.split(" cost=")[0] if action == "shop-upgrade-buy" else \
            re.sub(r"^\d+\s+", "", detail)
        item = " ".join(item.split()).casefold()
        if not item:
            return None
        authored = " ".join(str(authored or "").split())[:80]
        if authored:
            return (f"self|repeated-item|{action}|{authored}", "repeated-item",
                    {"action": action, "item": authored})
        return (f"self|repeated-item|{action}|#{_signature(action + '|' + item)}",
                "repeated-item", {"action": action})
    return None


_UNREACHED = re.compile(r"could not reach (/[^\s:]+): (.+)")
_NO_WALK = re.compile(r"(?:no step towards|no component route(?: for now)? from /\S+ \([^)]*\) to) "
                      r"(/[^\s:]+)")
# The maps and squares in a walk's reason: the report names the place itself.
_PLACES = re.compile(r" (?:from|to|towards|at) /[^\s:]+(?: \(?-?\d+, ?-?\d+\)?)?| \[[^\]]*\]?")


def trip_pattern(why: str, blocker: Any = None) -> tuple[str, str, dict[str, Any]] | None:
    """(key, pattern, info) for a trip whose walk did not get there: a
    closed way when an authored ``blocker`` (map_path, x, y, named) stood in
    it, else her own. Only a failure that names the map the walk could not
    reach: a trip that got there and came to nothing (no key, attacked
    while reading), or that the owner's block stopped, is no such bug."""
    why = str(why or "")
    match = _UNREACHED.search(why)
    reason = match.group(2) if match else why
    place = match or _NO_WALK.search(why)
    where = public_map(place.group(1)) if place else None
    if where is None or "owner block" in why or "attacked" in reason:
        return None
    if blocker is not None:
        at = public_map(blocker.map_path)
        if at is None or not blocker.named:
            return None
        return (f"blocked|{at}|{blocker.named}", BLOCKED_PATTERN,
                {"map": where, "at": at, "x": int(blocker.x), "y": int(blocker.y),
                 "who": str(blocker.named)})
    reason = _general(_PLACES.sub("", reason.split(";")[0]), 160)
    if not reason:
        return None
    return f"self|trip-failed|{where}|{reason}", "trip-failed", {
        "map": where, "reason": reason}


# Closed ways -> atrinik/content, clarity.
BLOCKED_PATTERN = "blocked-way"
BLOCKED_SUBJECT = "map:blocked-way"
BLOCKED_CLAIM = "a friendly character stands on the only way to a place"
BLOCKED_TRIPS, BLOCKED_DAYS = 3, 2


def blocked_ways(patterns: dict[str, dict], *, stats: dict[str, Any], at: float,
                 since: str = "") -> Finding | None:
    """One aggregate finding for ``atrinik/content``: an item per authored
    character who closed the only way she knows on ``BLOCKED_TRIPS`` or more
    trips of ``BLOCKED_DAYS`` or more days."""
    items, dates = [], set()
    for key, entry in patterns.items():
        if entry.get("pattern") != BLOCKED_PATTERN:
            continue
        days = window(entry, at, since)
        total = int(sum(amounts.get("n", 0) for _, amounts in days))
        info = entry.get("info") if isinstance(entry.get("info"), dict) else {}
        where, place = public_map(info.get("map")), public_map(info.get("at"))
        if (len(days) < BLOCKED_DAYS or total < BLOCKED_TRIPS or
                where is None or place is None or not info.get("who")):
            continue
        dates.update(day for day, _ in days)
        items.append({"key": key[len("blocked|"):][:200], "text": prose(
            name(info["who"]), " at ", name(place),
            f" ({_int(info.get('x'))},{_int(info.get('y'))}): {total} trips "
            f"{_span([day for day, _ in days])}, the last one to ", name(where), ".")})
    if not items:
        return None
    return Finding(
        kind="clarity", repo="atrinik/content", subject=BLOCKED_SUBJECT,
        claim=BLOCKED_CLAIM,
        title="Friendly characters stand on the only way to some places",
        evidence={
            "what": prose(
                "On the way to the places below a friendly character stood on the "
                "only way the playtester found, each time she came, and she gave up. "
                "A player cannot walk through or past them there. This may be meant "
                "(a guard); then nothing she met told her how to be let through."),
            "where": prose("The maps under What she saw."),
            "versions": versions(),
            "tried": [prose(f"{day}: waited for the way to clear, and turned back.")
                      for day in sorted(dates)],
            "items": items,
            "expected": prose("Room to pass, or a hint from the character how to be "
                              "let through."),
            "state": state_parts(stats),
        },
        labels=("maps",), issue_type="Task", occurrence=max(dates))


def _chain(frames: list[str]) -> list[Any]:
    """Stack frames as prose parts, joined by " < "."""
    return [part for index, frame in enumerate(frames)
            for part in ((" < " if index else ""), name(frame))]


def _self_where(pattern: str, key: str, info: dict[str, Any]) -> list[Any] | None:
    """What a self-bug item says of where it happened; None when it may
    no longer name its map (``public_map`` again, on loaded values)."""
    if pattern == "loop-stall":
        frames = [frame for frame in info.get("frames") or [] if isinstance(frame, str)] \
            if isinstance(info.get("frames"), list) else []
        if not frames:
            return None
        callers = [frame for frame in info.get("callers") or [] if isinstance(frame, str)] \
            if isinstance(info.get("callers"), list) else []
        return prose("Held in (innermost first) ",
                     *_chain(frames),
                     *((", last called from ", *_chain(callers)) if callers else ()))
    if pattern in ("farm-stall", "farm-quarantine"):
        where = public_map(info.get("map"))
        if where is None:
            return None
        if pattern == "farm-stall":
            return prose("Map ", name(where), f" (last at {_int(info.get('x'))}, "
                                              f"{_int(info.get('y'))})")
        return prose("Map ", name(where), ", for ", name(info.get("reason") or "unknown"))
    if pattern == "route-escape":
        where = public_map(info.get("map"))
        return prose(*(("Map ", name(where), ", ") if where else ("A map, ",)),
                     "the error ", name(_general(info.get("error") or "unknown", 160)))
    if pattern == "long-stall":
        where = public_map(info.get("map"))
        return prose("Map ", name(where), ", ", name(info.get("rule") or "unknown")
                     ) if where else None
    if pattern == "trip-failed":
        where = public_map(info.get("map"))
        return prose("To map ", name(where), ", for ", name(
            _general(info.get("reason") or "unknown", 160))) if where else None
    verb = _ITEM_ACTIONS.get(str(info.get("action")))
    if verb is None:
        return None
    item = info.get("item")
    return prose(verb.capitalize(), " ", *((name(item),) if isinstance(item, str) and item
                                         else ("an item (signature ",
                                               name(key.rsplit("#", 1)[-1]), ")")))


def _int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def self_bugs(patterns: dict[str, dict], *, stats: dict[str, Any], at: float,
              since: dict[str, str] | None = None) -> list[Finding]:
    """A ``bug`` finding for ``atrinik/playtester`` per self-bug pattern
    with an item per signature that has its pattern's threshold of records
    on its days within ``PATTERN_DAYS`` (of a version newer than
    ``since[pattern]``); the ``SELF_ITEMS`` most frequent signatures."""
    found: dict[str, list[tuple[int, str, list[Any], list[str]]]] = {}
    for key, entry in patterns.items():
        pattern = str(entry.get("pattern"))
        spec = SELF_PATTERNS.get(pattern)
        if spec is None:
            continue
        days = window(entry, at, (since or {}).get(pattern, ""))
        total = int(sum(amounts.get(spec.get("amount", "n"), 0) for _, amounts in days))
        if len(days) < spec["days"] or total < spec["threshold"]:
            continue
        info = entry.get("info", {}) if isinstance(entry.get("info"), dict) else {}
        where = _self_where(pattern, key, info)
        if where is None:
            continue
        found.setdefault(pattern, []).append((total, key, where, [day for day, _ in days]))
    findings = []
    for pattern, entries in found.items():
        spec = SELF_PATTERNS[pattern]
        entries = sorted(entries, key=lambda entry: (-entry[0], entry[1]))[:SELF_ITEMS]
        dates = sorted({day for *_, days in entries for day in days})
        findings.append(Finding(
            kind="bug", repo="atrinik/playtester", subject=f"self:{pattern}",
            claim=spec["claim"], title=spec["title"],
            evidence={
                "what": prose(spec["what"]),
                "where": prose("Her own records; the cases are listed under What she saw."),
                "versions": versions(),
                "tried": [prose(f"{day}: it happened again.") for day in dates],
                "items": [{"key": key[len(f"self|{pattern}|"):][:200],
                           "text": prose(*where, f": {total} "
                                         f"{spec.get('amount', 'times')} {_span(days)}.")}
                          for total, key, where, days in entries],
                "expected": prose(spec["expected"]),
                "state": state_parts(stats),
            },
            labels=("bug",), issue_type="Bug", occurrence=dates[-1]))
    return findings
