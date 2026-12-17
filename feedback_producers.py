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
"""

from __future__ import annotations

import json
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


# Lock hint clarity (4.9, F9): lock_clarity.py decides the verdict of each
# key door; these are its drafts. All go to atrinik/content.
LOCK_GENERIC_PREFIX = "region-generic:"
LOCK_CLAIMS = {
    "generic": "its locks show only the default lock text or none, and nothing "
               "names the key that opens them or who holds it",
    "unexplained": "its texts never name the key that opens it or who holds it",
    "misleading": "its text names a colour that the key opening it does not have",
}
LOCK_DIALOGUE_GAP = ("She does not read NPC dialogue yet, so an NPC who names "
                     "the key is not counted here.")
LOCK_DOOR_NOTE = ("She never tries a locked door, so a door's message is taken "
                  "from the content: it is what anyone trying the door without "
                  "its key is told.")
_CONTENT_NOTE = "From the content maps, not something she saw: "


def _squares(site: Any) -> str:
    shown = [f"({x},{y})" for x, y in site.squares]
    return shown[0] if len(shown) == 1 else ", ".join(shown[:-1]) + " and " + shown[-1]


def _lock_label(site: Any) -> str:
    return site.label or "door"


def _door_message(site: Any) -> list[Any]:
    if not site.door_texts:
        return [f"the {_lock_label(site)}'s authored message is none"]
    parts: list[Any] = [f"the {_lock_label(site)}'s authored message is "]
    for index, text in enumerate(site.door_texts):
        parts.extend((" and " if index else "", name(" ".join(text.split()))))
    return parts


def _key_truth(site: Any) -> list[Any]:
    parts: list[Any] = ["lock id ", name(site.lock_id)]
    shown = sorted({source.name for source in site.sources if source.name}) or \
        list(site.key_names)
    if shown:
        parts.append(", opened by ")
        for position, key in enumerate(shown[:3]):
            parts.extend((", " if position else "", name(key)))
    for source in site.sources[:3]:
        where = public_map(source.map)
        if where is None:
            continue
        if source.holder:
            parts.extend((", carried by ", name(source.holder), " on ", name(where),
                          f" ({source.x},{source.y})"))
        else:
            parts.extend((", lying on ", name(where), f" ({source.x},{source.y})"))
    if not site.sources:
        parts.append(", a key archetype or artifact (a quest reward or gift)")
    return parts


def lock_content(site: Any) -> list[Any]:
    """What the content says about a key door (content truth, marked)."""
    return prose(_CONTENT_NOTE, *_door_message(site), "; ", *_key_truth(site), ".")


def _private(parts: Any, terms: Collection[str]) -> bool:
    return feedback.names_private(feedback._parts(parts), terms) is not None


def lock_hint(site: Any, found: Any, *, days: Sequence[str], names: Collection[str] = (),
              stats: dict[str, Any] | None = None, players_present: int = 0
              ) -> Finding | None:
    """The draft of one key door's ``unexplained`` or ``misleading``
    verdict (lock_clarity.verdict), or None for any other (``region_hint``
    drafts ``generic``)."""
    kind = getattr(found, "kind", "")
    where = public_map(site.map)
    if where is None or not days or kind not in ("misleading", "unexplained"):
        return None
    label, squares = _lock_label(site), _squares(site)
    tried = [prose(f"{met}: stopped in front of the {label} at ", name(where),
                   f" {squares} without its key.") for met in sorted(days)]
    notes = [prose(f"She had read every sign and magic mouth within 8 squares "
                   f"({len(site.near_keys)}).")] if site.near_keys else []
    notes += [prose(LOCK_DOOR_NOTE), prose(LOCK_DIALOGUE_GAP)]
    if kind == "unexplained":
        what = prose(
            f"She met the {label} on {len(set(days))} days without its key. Its "
            "message, and every sign and magic mouth near it, never say which key "
            "opens it or who holds it.")
        expected = prose("A text at the door, or near it, that names the key or who "
                         "holds it.")
        title = f"Nothing says which key opens the {label} at {where} {squares}"
    else:
        keys = sorted(site.all_key_names())
        what = prose(f"The text at the {label} says ", name(found.colour),
                     ", but the key that opens it is ",
                     *[part for index, key in enumerate(keys[:3])
                       for part in ((" or " if index else ""), name(key))], ".")
        expected = prose("A hint, and a door, of the colour of the key that opens it.")
        title = f"The {label} at {where} {squares} names the wrong key colour"
    return Finding(
        kind="hint", repo="atrinik/content", subject=site.subject,
        claim=LOCK_CLAIMS[kind], title=title,
        evidence={"what": what, "where": prose("Map ", name(where), f" {squares}."),
                  "versions": versions(), "tried": tried,
                  "excerpts": excerpt([str(row.get("text") or "") for row in found.own_rows],
                                      names),
                  "notes": notes, "expected": expected, "content": [lock_content(site)],
                  "state": state_parts(stats or {}), "players_present": players_present},
        labels=("maps",), issue_type="Task", occurrence=sorted(days)[-1])


def region_hint(region: str, entries: Sequence[tuple[Any, Sequence[str]]], *,
                trigger: str, day: str, private: Collection[str] = (),
                stats: dict[str, Any] | None = None, players_present: int = 0
                ) -> Finding:
    """The one draft of a region's ``generic`` key doors, rebuilt from every
    door of the region with that verdict now (``entries``: (site, days
    met)). Its items replace the stored ones (``replace_items``), so a door
    now clear drops out; with none left, the draft says so and lists none.
    A door whose item would name a private term (a holder named like a
    player) is left out, not the whole draft. ``trigger`` is the door whose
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
        truth = {"key": site.subject, "text": prose(
            "At ", name(where), f" {squares}: ", *_door_message(site), "; ",
            *_key_truth(site), ".")}
        if _private(item["text"], terms) or _private(truth["text"], terms):
            continue
        items.append(item)
        content_items.append(truth)
    hidden = max(0, len(items) - feedback.ITEMS_LIMIT)
    items, content_items = items[:feedback.ITEMS_LIMIT], content_items[:feedback.ITEMS_LIMIT]
    notes = [prose(LOCK_DOOR_NOTE), prose(LOCK_DIALOGUE_GAP)]
    if hidden:
        notes.insert(0, prose(f"{hidden} more doors of this region are not listed."))
    if items:
        what = prose(
            "Key doors in the region ", name(region), " say only the default lock "
            "text (“You need a special key ...”, “The ... is locked.”) or nothing "
            "when tried without their key. She stopped in front of each on two days "
            "or more without its key, read every sign and magic mouth near it, and "
            "nothing she read named the key that opens it or who holds it. A key "
            "exists for each (below).")
    else:
        what = prose(
            "No key door of the region ", name(region), " is listed any more: for "
            "each one this draft listed she has since read a text naming its key "
            "or who holds it.")
    return Finding(
        kind="hint", repo="atrinik/content", subject=LOCK_GENERIC_PREFIX + region,
        claim=LOCK_CLAIMS["generic"],
        title=f"Locks in the {region} region never say which key opens them",
        evidence={"what": what,
                  "where": prose("Region ", name(region), "; each door is listed under "
                                 "What she saw."),
                  "versions": versions(),
                  "tried": [prose(f"{day}: stopped in front of a key door of the region "
                                  "without its key.")],
                  "items": items, "content_items": content_items, "replace_items": True,
                  "notes": notes,
                  "expected": prose("A text at each door, or near it, that names the key "
                                    "or who holds it; or none for doors meant to stay shut."),
                  "state": state_parts(stats or {}), "players_present": players_present},
        labels=("maps",), issue_type="Task", occurrence=f"{trigger}|{day}")
