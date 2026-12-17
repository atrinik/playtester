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
  one draft per signature (``self_bugs``).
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
    build. The server's is the locked source release, which issue versions
    and recurrence keep using (owner decision, 2026-12-11); the live
    release her "/version" learns (state.server_release) decides only her
    "+N" gear rule. The lock is read as JSON, not through the downloader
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
_STRICT_SOURCE = re.compile(r"no component route from (/\S+)")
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
                "the known melee race. The server drops a cast without a word "
                "when it finds no such spell or skill, or her action timer "
                "still runs; which one is not known from her side."),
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


# Patterns kept across days (owner choices, 2026-12-17): silent server
# refusals, farm balance evidence and her own bugs. Unlike the friction
# counts above (one process, one UTC day), these need several days, so
# their counts are kept in her memory (kind ``PATTERN_KIND``): a bounded
# dict of pattern key to per-day amounts and display info, the newest key
# last. The producers below read it and return findings only past their
# thresholds; client.AtrinikClient.note_pattern_feedback runs them.
PATTERN_KIND = "feedback_patterns"
# Days kept, counted back from the newest day noted, and keys kept.
PATTERN_DAYS = 14
PATTERN_LIMIT = 300
PATTERN_MAX_BYTES = 512 * 1024
_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_INFO_TEXT = 240


def _day_number(day: str) -> int:
    return calendar.timegm(time.strptime(day, "%Y-%m-%d")) // 86400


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
    """Her stored pattern counts, validated: string keys, days as UTC dates
    with finite non-negative amounts, info of short strings, string lists
    and numbers; at most ``PATTERN_LIMIT`` keys, the newest kept."""
    if not isinstance(value, dict):
        return {}
    patterns: dict[str, dict] = {}
    for key, entry in list(value.items())[-PATTERN_LIMIT:]:
        if not isinstance(key, str) or not key or not isinstance(entry, dict):
            continue
        days: dict[str, dict[str, float]] = {}
        for day, amounts in (entry.get("days") or {}).items() if isinstance(
                entry.get("days"), dict) else ():
            if not isinstance(day, str) or not _DAY.match(day) or not isinstance(amounts, dict):
                continue
            kept = {str(name)[:32]: number for name, amount in amounts.items()
                    if (number := _finite(amount)) is not None}
            if kept:
                days[day] = kept
        if not days:
            continue
        info = entry.get("info") if isinstance(entry.get("info"), dict) else {}
        patterns[key[:400]] = {
            "pattern": str(entry.get("pattern") or "")[:40],
            "days": dict(sorted(days.items())[-PATTERN_DAYS:]),
            "info": {str(name)[:32]: kept for name, item in info.items()
                     if (kept := _info_value(item)) is not None}}
    return patterns


def tally(patterns: dict[str, dict], key: str, pattern: str, day: str, *,
          info: dict[str, Any] | None = None, **amounts: float) -> None:
    """Add ``amounts`` (default one ``n``) to ``key`` on ``day``; ``info``
    replaces the display fields it names. The key's days older than
    ``PATTERN_DAYS`` before its newest, and keys past ``PATTERN_LIMIT``
    (the oldest), go."""
    entry = patterns.pop(key, None)
    if not isinstance(entry, dict):
        entry = {"pattern": pattern, "days": {}, "info": {}}
    patterns[key] = entry
    bucket = entry["days"].setdefault(day, {})
    for name, amount in (amounts or {"n": 1}).items():
        bucket[name] = bucket.get(name, 0) + amount
    for name, value in (info or {}).items():
        kept = _info_value(value)
        if kept is not None:
            entry["info"][name] = kept
    newest = _day_number(max(entry["days"]))
    for old in [old for old in entry["days"] if newest - _day_number(old) >= PATTERN_DAYS]:
        del entry["days"][old]
    while len(patterns) > PATTERN_LIMIT:
        del patterns[next(iter(patterns))]


def prune_patterns(patterns: dict[str, dict], today: str) -> None:
    """Drop days older than ``PATTERN_DAYS`` before ``today``, then keys
    with no day left."""
    now = _day_number(today)
    for key in list(patterns):
        days = patterns[key]["days"]
        for day in list(days):
            if now - _day_number(day) >= PATTERN_DAYS:
                del days[day]
        if not days:
            del patterns[key]


def window(entry: dict, at: float) -> list[tuple[str, dict[str, float]]]:
    """A pattern's (day, amounts) within ``PATTERN_DAYS`` up to ``at``'s day,
    oldest first."""
    now = _day_number(utc_day(at))
    return [(day, amounts) for day, amounts in sorted(entry.get("days", {}).items())
            if 0 <= now - _day_number(day) < PATTERN_DAYS]


def _span(days: Sequence[str]) -> str:
    count = len(days)
    plural = "s" if count != 1 else ""
    if count == 1:
        return f"on 1 day, {days[0]}"
    return f"on {count} day{plural}, {days[0]} to {days[-1]}"


def _signature(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


# Silent server refusals -> atrinik/classic, clarity. The server's FIRE
# handler (socket_command_fire) returns without a word, and without a new
# action timer, when it finds no such spell, skill or ranged weapon, when
# the skill check fails, and while her action timer still runs; a FIRE it
# takes always gets a new timer. Her own records say which: a heal or cone
# cast that her automatic swing's timer answered instead (the action timer
# still ran), or one no timer and no server text answered at all. This is
# about the server's silence, for the server's repository; whether her own
# retries are right is the playtester's heal draft (``heal_unanswered``,
# ``safety:heal-unanswered``), a different issue in another repository.
REFUSAL_SUBJECT = "server-silence:fire"
REFUSAL_CLAIM = "the server drops a FIRE command without a message or a new action timer"
REFUSAL_CAUSES = {
    "timer": ("while her action timer still ran (her automatic swing's timer "
              "answered instead)", "dropped while her action timer ran"),
    "unanswered": ("with no answer at all: no message and no new action timer",
                   "got no answer at all"),
}
# A day counts for a cause with this many of its refusals; a cause is
# drafted once it counted on this many days within PATTERN_DAYS.
REFUSAL_DAY_COUNT = 5
REFUSAL_DAYS = 3
REFUSAL_VIA = 5


def refusal_key(cause: str) -> str:
    return f"refusal|{cause}"


def silent_refusals(patterns: dict[str, dict], *, stats: dict[str, Any],
                    at: float) -> Finding | None:
    """One aggregate ``clarity`` finding for ``atrinik/classic`` once a
    refusal cause (``REFUSAL_CAUSES``) counted ``REFUSAL_DAY_COUNT`` or more
    on ``REFUSAL_DAYS`` or more days of the last ``PATTERN_DAYS``; an item
    per such cause."""
    items, tried = [], []
    for cause, (long, short) in REFUSAL_CAUSES.items():
        entry = patterns.get(refusal_key(cause))
        if not entry:
            continue
        days = [(day, int(amounts.get("n", 0))) for day, amounts in window(entry, at)
                if amounts.get("n", 0) >= REFUSAL_DAY_COUNT]
        if len(days) < REFUSAL_DAYS:
            continue
        total = sum(count for _, count in days)
        via = [str(part) for part in entry.get("info", {}).get("via", [])][-REFUSAL_VIA:]
        named: list[Any] = []
        for index, part in enumerate(via):
            named.extend((" (" if not index else ", ", name(part)))
        if named:
            named.append(")")
        items.append({"key": cause, "text": prose(
            f"A FIRE {long}: {total} times {_span([day for day, _ in days])}", *named, ".")})
        tried.extend(prose(f"{day}: {REFUSAL_DAY_COUNT} or more heals or casts "
                           f"{short}.") for day, _ in days)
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
                "new action timer; one it drops gets nothing, whatever the reason: no "
                "such spell or skill, a failed skill check, or an action timer still "
                "running. A player sees the spell simply not happen."),
            "where": prose("The server's FIRE handler (", name("socket_command_fire"),
                           "); her heal and cone casts."),
            "versions": versions(),
            "tried": tried,
            "items": items,
            "notes": [prose(
                "Only refusals with no server text at all count: a heal refused with "
                "a word, or a cast whose own timer answered, is not counted. Whether "
                "the playtester retries such heals well is tracked apart, in her own "
                "repository.")],
            "expected": prose(
                "A short message (\"You are still recovering.\", \"You cannot cast "
                "that.\") or a refusal the client can read, so a player knows the "
                "command was dropped and why."),
            "server": [
                prose(name("server/src/socket/request.c"), " lines 2785-2795 (",
                      name("socket_command_fire"), "): return with no message when no "
                      "object matches, when ", name("check_skill_to_fire"), " fails, and "
                      "while ", name("pl->action_attack > global_round_tag"), "."),
                prose(name("server/src/socket/request.c"), " lines 2818-2820: a FIRE "
                      "that is taken sets a new action timer."),
            ],
            "state": state_parts(stats),
        },
        labels=("enhancement", "component: server"), issue_type="Feature",
        occurrence=utc_day(at),
    )


# Farm balance evidence -> atrinik/playtester, balance. Her measured XP per
# hour on an analyzer spot (each FARM window of
# FarmCircuitTask._observe_underperforming_spot: time on the leg's map
# only) against the farming analyzer's prediction for the build she
# fielded. The analyzer is the locked atrinik/tools release, which the
# playtester's filer cannot file to; the playtester owns its use and the
# model's inputs (AGENTS.md), so the draft goes there as evidence.
BALANCE_SUBJECT = "balance:farm-analyzer-xp-rate"
BALANCE_CLAIM = "her measured farm XP per hour differs from the farming analyzer's prediction"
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


def farm_balance(patterns: dict[str, dict], *, stats: dict[str, Any],
                 at: float) -> Finding | None:
    """One aggregate ``balance`` finding with an item per spot and build
    whose measured rate, over ``BALANCE_HOURS`` or more on ``BALANCE_DAYS``
    or more days, is below ``BALANCE_LOW`` or above ``BALANCE_HIGH`` times
    the time-weighted prediction."""
    items, tried = [], []
    for key, entry in patterns.items():
        if entry.get("pattern") != "farm":
            continue
        days = window(entry, at)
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
        items.append({"key": key[len("farm|"):], "text": prose(
            name(spot), *((" with build ", name(build)) if build else ()),
            f": {measured:,.0f} XP/h measured against {predicted:,.0f} XP/h predicted "
            f"({ratio:.0%}), over {seconds / 3600:.1f} h in {windows} windows "
            f"{_span([day for day, _ in days])}" + (f", at {level}" if level else "") + ".")})
        tried.extend(prose(f"{day}: farmed ", name(spot), " for experience.")
                     for day, _ in days)
    if not items:
        return None
    analyzer = analyzer_release()
    return Finding(
        kind="balance", repo="atrinik/playtester", subject=BALANCE_SUBJECT,
        claim=BALANCE_CLAIM,
        title="Measured farm XP per hour differs from the farming analyzer's prediction",
        evidence={
            "what": prose(
                "On the farm spots below her measured experience per hour, over hours "
                "of farming on several days, is far from what the farming analyzer "
                "predicts for the build she fielded. This is evidence for the "
                "analyzer's model (its kill experience, kill time or spawn "
                "assumptions), not a request to change the game."),
            "where": prose("Her farm windows (navigation.py ",
                           name("FarmCircuitTask._observe_underperforming_spot"),
                           "): time on the spot's map only, service trips and "
                           "reconnects excluded; the prediction is the analyzer's ",
                           name("xp_hour"), " for the build she fielded."),
            "versions": versions(),
            "tried": tried,
            "items": items,
            "notes": [prose("The analyzer is the locked ", name("atrinik/tools"),
                            " farming analyzer", *((" ", name(analyzer)) if analyzer else ()),
                            "; a model fix belongs there, its use here.")],
            "expected": prose(
                f"Predictions within {BALANCE_LOW:.0%} to {BALANCE_HIGH:.0%} of what "
                "she measures, so the spot ranking picks spots that pay."),
            "state": state_parts(stats),
        },
        labels=(), issue_type="Task", occurrence=utc_day(at),
    )


# Her own bugs -> atrinik/playtester, bug: stalls, loops and futile
# actions she records herself (client.record_action), one draft per
# pattern signature. Each needs ``threshold`` records of one signature on
# ``SELF_DAYS`` or more days within PATTERN_DAYS, so a blip never files.
SELF_DAYS = 2
SELF_PATTERNS: dict[str, dict[str, Any]] = {
    "loop-stall": {
        "threshold": 10, "claim": "her event loop stalls repeatedly in the same code",
        "what": ("Her event loop, which runs her connection, safety and combat, "
                 "stalled over a second again and again, each time held in the "
                 "same code (the watchdog's event-loop-stall record). While it "
                 "stalls she neither moves nor heals."),
        "expected": "That work off the event loop (the planner worker), or made cheap."},
    "farm-stall": {
        "threshold": 3, "claim": "autoplay's farm stalls repeatedly on the same square",
        "what": ("Autoplay found her farm stalled (no XP, HP or SP change and no "
                 "real step for minutes) on the same square again and again "
                 "(autoplay-farm-stall)."),
        "expected": "A farm that never stalls there, or one that stops returning to it."},
    "route-escape": {
        "threshold": 10, "claim": "a route failure sends her into the same escape again and again",
        "what": ("A route she could not walk put her into the route-failure escape "
                 "again and again, on the same map with the same error "
                 "(navigation-route-failure-escape)."),
        "expected": "A route that works, or a plan that stops trying it."},
    "farm-quarantine": {
        "threshold": 3, "claim": "a farm map is quarantined again and again for the same reason",
        "what": ("She kept choosing a farm map and quarantining it again for the "
                 "same reason (farm-zone-quarantine): the spot choice does not learn "
                 "from it."),
        "expected": "A spot choice that remembers why the map failed."},
    "repeated-item": {
        "threshold": 4, "claim": "she buys or drops the same item again and again",
        "what": ("She bought, or dropped as obsolete, the same item again and again "
                 "on several days: work that undoes itself. The item is not named "
                 "here (a shown name may not be authored); her local decision "
                 "ledger has it."),
        "expected": "Each item bought or dropped once, unless it was really used up."},
}
_STALL_STACK = re.compile(r"blocked in (.+?) \(\d+/\d+ samples\)")
_STALL_RUNNING = re.compile(r"^[\d.]+s late in (.+?)(?:; gc [\d.]+s|; blocked in |$)")
_FRAME_LINE = re.compile(r":\d+ ")
_QUARANTINE = re.compile(r"^(\S+) until=\d+ after (.+)$")
_PLAYER_PATH = re.compile(r"/players/\S*")
_DIGITS = re.compile(r"\d+")
_ITEM_ACTIONS = {"shop-upgrade-buy": "bought", "obsolete-food-drop": "dropped as obsolete"}


def _general(text: str, limit: int) -> str:
    """Text as a signature compares it: a player's map path replaced,
    numbers as "#", white space collapsed."""
    text = _PLAYER_PATH.sub("(a player map)", str(text))
    return " ".join(_DIGITS.sub("#", text).split())[:limit]


def self_pattern(action: str, detail: str, *, map_path: str = "", x: int = 0,
                 y: int = 0) -> tuple[str, str, dict[str, Any]] | None:
    """(key, pattern, info) for one of her records that a self-bug
    pattern counts, else None. Info holds only what a draft may show."""
    detail = str(detail or "")
    if action == "event-loop-stall":
        stack = _STALL_STACK.search(detail)
        if stack:
            frames = [_FRAME_LINE.sub(" ", frame.strip())
                      for frame in stack.group(1).split(" < ")][:6]
            signature, info = " < ".join(frames), {"frames": frames}
        else:
            running = _STALL_RUNNING.match(detail)
            where = _general(running.group(1), 160) if running else ""
            signature = "running:" + (where or ("gc" if "; gc " in detail else "unknown"))
            info = {"running": where or ("garbage collection" if "; gc " in detail
                                         else "unknown")}
        return f"self|loop-stall|{_signature(signature)}", "loop-stall", info
    if action == "autoplay-farm-stall":
        where = public_map(map_path)
        if where is None:
            return None
        return (f"self|farm-stall|{where}:{int(x)},{int(y)}", "farm-stall",
                {"map": where, "x": int(x), "y": int(y)})
    if action == "navigation-route-failure-escape":
        where = public_map(map_path) or ""
        error = _general(detail, 160)
        return (f"self|route-escape|{_signature(where + '|' + error)}", "route-escape",
                {"map": where, "error": error})
    if action == "farm-zone-quarantine":
        match = _QUARANTINE.match(detail)
        where = public_map(match.group(1)) if match else None
        if where is None:
            return None
        reason = _general(match.group(2).split(":")[0], 80)
        return (f"self|farm-quarantine|{where}|{reason}", "farm-quarantine",
                {"map": where, "reason": reason})
    if action in _ITEM_ACTIONS:
        item = detail.split(" cost=")[0] if action == "shop-upgrade-buy" else \
            re.sub(r"^\d+\s+", "", detail)
        item = " ".join(item.split()).casefold()
        if not item:
            return None
        return (f"self|repeated-item|{_signature(action + '|' + item)}", "repeated-item",
                {"action": action})
    return None


def self_bugs(patterns: dict[str, dict], *, stats: dict[str, Any],
              at: float) -> list[Finding]:
    """A ``bug`` finding for ``atrinik/playtester`` per pattern signature
    with its pattern's threshold of records on ``SELF_DAYS`` or more days
    within ``PATTERN_DAYS``."""
    findings = []
    for key, entry in patterns.items():
        pattern = entry.get("pattern")
        spec = SELF_PATTERNS.get(str(pattern))
        if spec is None:
            continue
        days = window(entry, at)
        total = int(sum(amounts.get("n", 0) for _, amounts in days))
        if len(days) < SELF_DAYS or total < spec["threshold"]:
            continue
        info = entry.get("info", {})
        where: list[Any]
        if pattern == "loop-stall":
            frames = info.get("frames") or []
            if frames:
                # The innermost frame of her own code says whose call it was.
                own = frames[min(1, len(frames) - 1)]
                title = f"Her event loop stalls repeatedly in {own.split(' ')[-1]}"
                where = prose("Held in (innermost first) ",
                              *[part for index, frame in enumerate(frames)
                                for part in ((" < " if index else ""), name(frame))], ".")
            else:
                title = "Her event loop stalls repeatedly"
                where = prose("While running ", name(info.get("running") or "unknown"), ".")
        elif pattern in ("farm-stall",):
            title = f"Autoplay's farm stalls repeatedly at {info.get('map')} " \
                    f"({info.get('x')}, {info.get('y')})"
            where = prose("Map ", name(info.get("map")),
                          f" ({info.get('x')}, {info.get('y')}).")
        elif pattern == "route-escape":
            title = ("Route-failure escapes repeat" +
                     (f" on {info['map']}" if info.get("map") else ""))
            where = prose(*(("Map ", name(info["map"]), "; ") if info.get("map") else ()),
                          "the error: ", name(info.get("error") or "unknown"), ".")
        elif pattern == "farm-quarantine":
            title = f"Farm map {info.get('map')} is quarantined again and again"
            where = prose("Map ", name(info.get("map")), "; the reason: ",
                          name(info.get("reason") or "unknown"), ".")
        else:
            verb = _ITEM_ACTIONS.get(str(info.get("action")), "handled")
            title = f"She repeatedly {verb} the same item"
            where = prose("Her ", name(info.get("action") or "item"), " records.")
        dates = [day for day, _ in days]
        signature = key.split("|", 2)[-1]
        findings.append(Finding(
            kind="bug", repo="atrinik/playtester",
            subject=f"self:{pattern}:{_signature(key)}", claim=spec["claim"], title=title,
            evidence={
                "what": prose(spec["what"]),
                "where": where,
                "versions": versions(),
                "tried": [prose(f"{day}: it happened again.") for day in dates],
                "items": [{"key": signature, "text": prose(
                    f"{total} times {_span(dates)}.")}],
                "expected": prose(spec["expected"]),
                "state": state_parts(stats),
            },
            labels=("bug",), issue_type="Bug", occurrence=utc_day(at)))
    return findings
