"""Lock hint clarity: when a lock's texts never say how it opens.

docs/LEARNING_AND_FEEDBACK.md 4.9 (phase F9, the lock part; "F9 as built"
there records how this differs from the design). The owner (2026-12-17):
a locked door, gate or force field whose texts never tell her which key
opens it, or who holds it, is feedback she can file.

Three inputs, kept apart (4.1 principle 2):

- **Content truth** (``LockIndex``, built from the world graph and the
  authored-text index): the locked squares and their lock ids, the key
  names that open them, where each map-placed key lies and who carries it,
  whether a map script or interface names the lock id, and which signs and
  magic mouths stand near. It decides only whether a key exists at all
  (``generic``, ``no-source``, ``false-promise``), whether a fact she read
  matches this lock, and the "What the content says" section of a draft.
- **What she saw**: her stored observations of the texts on and next to
  the lock and of the signs and magic mouths within ``NEAR`` squares, and
  the facts (facts.py) they and her other readings state.
- **Her encounters**: the UTC days she stood next to the lock without a key
  that opens it (``EncounterLedger``, kept in her memory).

The fair-chance rule decides when a verdict is due at all; nothing is
drafted before it holds (``fair_chance``):

- she met the lock on ``FAIR_DAYS`` different UTC days, and
- she has read every authored sign and magic mouth with a message within
  ``NEAR`` squares of it on its map.

4.9 also asks that she talked to every NPC with dialogue on its map and the
maps next to it. That needs the dialogue sweep (F13), which does not exist
yet: until it does, no NPC dialogue is stored, so none can name a key, and
this part of the rule is not checked (the gap is recorded in each draft's
note and in 4.9's "as built").

Verdicts (``verdict``), from what she saw only:

- ``clear``: a fact named the key or its holder (on the lock, or anywhere
  she read it, when it matches this lock's key or holder);
- ``misleading``: a colour stated on or next to the lock is not the colour
  of any key that opens it (section 5.3);
- ``generic``: she saw only the archetype's default text ("You need a
  special key ...", "The ... is locked.") or no message at all, nothing
  near named a key, and a key exists;
- ``unexplained``: she saw other text (lore) that names no key or holder,
  and a key exists;
- ``no-source``: the lock's text asks for a key, and no key, archetype,
  artifact, quest reward or script provides its lock id;
- ``false-promise``: the lock id is ``no_entry`` (no key opens it) and its
  text asks for a key.

Locks whose texts say they do not open (``unopenable`` facts), ``no_entry``
locks that do not ask for a key, unprovided locks that do not ask for one
(staff and vault doors that markers open), and locks with a key named
nearby that is not theirs get no draft. ``generic`` and ``false-promise``
locks are aggregated, one draft a region; ``misleading``, ``no-source``
and ``unexplained`` are one draft a lock (4.9). Nothing here touches the
network: drafts go to the queue through ``feedback.note``.
"""

from __future__ import annotations

import re
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Collection, Iterable, Mapping, Sequence

from . import facts as fact_parsers
from .requirements import NAME_LOCK_PREFIX, Consumes, Item

# A lock is met when she stands within this many squares of it.
MEET_RADIUS = 1
# Texts on or this close to a lock are its own (a magic mouth beside a
# force field, section 5.3).
OWN_RADIUS = 1
# Signs and magic mouths this close must all be read first (4.9).
NEAR = 8
# Distinct UTC days she must have met a lock on (4.9).
FAIR_DAYS = 2
# Days kept a lock in the ledger, newest last, and locks kept.
DAYS_KEPT = 10
LEDGER_LIMIT = 2000
LEDGER_KIND = "lock_encounters"

NO_ENTRY = "no_entry"
LOCK_KINDS = frozenset({"door", "gate", "lever", "sign", "magic_mouth"})
READ_KINDS = frozenset({"sign", "magic_mouth"})
# generic-lock values that ask her to find a key.
KEY_PROMISES = frozenset({"special-key", "unnamed-key"})

VERDICTS = ("clear", "misleading", "generic", "unexplained", "no-source",
            "false-promise", "unopenable", "unprovided", "other-key-nearby")
# Verdicts that become a draft: per lock, or aggregated per region.
PER_LOCK = frozenset({"misleading", "unexplained", "no-source"})
AGGREGATED = frozenset({"generic", "false-promise"})

_COLOUR_WORD = re.compile(rf"\b({'|'.join(fact_parsers.COLOURS)})\b", re.I)
_COLOUR_SAME = {"gray": "grey", "golden": "gold"}


@dataclass(slots=True, frozen=True)
class KeySource:
    """A map-placed key (content truth): where it lies and who carries it."""
    map: str
    x: int
    y: int
    holder: str = ""     # the carrying creature's authored name, or ""
    name: str = ""       # the key's authored name


@dataclass(slots=True, frozen=True)
class LockSite:
    """One lock: adjacent locked squares of one map with the same lock ids."""
    map: str
    squares: tuple[tuple[int, int], ...]
    lock_ids: tuple[str, ...]
    region: str = ""
    # Content truth, by lock id: the key names that open it, where its
    # map-placed keys lie, and whether a script or interface names it.
    key_names: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    sources: Mapping[str, tuple[KeySource, ...]] = field(default_factory=dict)
    scripted: frozenset[str] = frozenset()
    # Authored text sources: on or next to the lock, and the signs and
    # magic mouths with a message within NEAR squares (source keys).
    own_keys: tuple[str, ...] = ()
    near_keys: tuple[str, ...] = ()
    # What the map shows on the lock squares ("metal door"), or "".
    label: str = ""

    @property
    def subject(self) -> str:
        x, y = self.squares[0]
        return f"lock:{self.map}:{x},{y}"

    @property
    def keyed_ids(self) -> tuple[str, ...]:
        return tuple(lock_id for lock_id in self.lock_ids if lock_id != NO_ENTRY)

    def provided(self, lock_id: str) -> bool:
        if lock_id.startswith(NAME_LOCK_PREFIX):
            # Any object of that name opens it; whether one exists is not
            # known here, so such a lock is never called unprovided.
            return True
        return bool(self.key_names.get(lock_id) or self.sources.get(lock_id) or
                    lock_id in self.scripted)

    def all_key_names(self) -> set[str]:
        names = {name.casefold() for lock_id in self.keyed_ids
                 for name in self.key_names.get(lock_id, ())}
        return names | {lock_id[len(NAME_LOCK_PREFIX):].casefold()
                        for lock_id in self.keyed_ids
                        if lock_id.startswith(NAME_LOCK_PREFIX)}

    def holders(self) -> set[str]:
        return {source.holder.casefold() for lock_id in self.keyed_ids
                for source in self.sources.get(lock_id, ()) if source.holder}

    def near(self, x: int, y: int, radius: int) -> bool:
        return any(max(abs(x - sx), abs(y - sy)) <= radius for sx, sy in self.squares)


def scripted_lock_ids(lock_ids: Iterable[str], map_root: Path) -> frozenset[str]:
    """The lock ids a map script (``*.py``) or interface (``*.xml``) names:
    a script can make a key with any slaying, so such a lock is never
    called unprovided. Read once when the world graph is built."""
    wanted = {lock_id for lock_id in lock_ids
              if lock_id and not lock_id.startswith(NAME_LOCK_PREFIX)}
    if not wanted:
        return frozenset()
    pattern = re.compile("|".join(re.escape(lock_id) for lock_id in
                                  sorted(wanted, key=len, reverse=True)))
    found: set[str] = set()
    root = Path(map_root)
    for suffix in ("*.py", "*.xml"):
        for path in root.rglob(suffix):
            try:
                text = path.read_text(errors="replace")
            except OSError:
                continue
            for match in pattern.finditer(text):
                # Whole identifiers only: "key1" is not "key10".
                before = text[match.start() - 1:match.start()]
                after = text[match.end():match.end() + 1]
                if not (before.isalnum() or before == "_" or
                        after.isalnum() or after == "_"):
                    found.add(match.group(0))
    return frozenset(found)


def _lock_ids(requirement: Any) -> tuple[str, ...]:
    """The lock ids a locked square requires: key slayings, and the
    ``name:`` ids of checkers that want an object of that name (force
    fields, section 5.3)."""
    ids = set(requirement.lock_ids(Item)) | set(requirement.lock_ids(Consumes))
    return tuple(sorted(lock_id for lock_id in ids if lock_id))


class LockIndex:
    """Every lock of the world graph, by map, with its content truth."""

    def __init__(self, sites: Iterable[LockSite], ambiguous: Collection[str] = ()):
        self.by_map: dict[str, list[LockSite]] = defaultdict(list)
        for site in sites:
            self.by_map[site.map].append(site)
        self.by_subject = {site.subject: site for sites in self.by_map.values()
                           for site in sites}
        self.ambiguous = frozenset(ambiguous)

    @classmethod
    def build(cls, graph: Any, content: Any = None) -> "LockIndex":
        """From a world graph (``node.locks``, ``access_item_names``,
        ``key_sources``, ``scripted_lock_ids``) and the authored-text index
        (``AuthoredContent.sources``), or none."""
        from .unlocks import ambiguous_aliases
        aliases = getattr(graph, "access_item_names", {}) or {}
        key_sources = getattr(graph, "key_sources", {}) or {}
        scripted = frozenset(getattr(graph, "scripted_lock_ids", ()) or ())
        sources_by_map: dict[str, list[Any]] = defaultdict(list)
        for (map_path, _x, _y), found in (getattr(content, "sources", {}) or {}).items():
            sources_by_map[map_path].extend(found)
        sites: list[LockSite] = []
        for map_path, node in sorted((getattr(graph, "nodes", {}) or {}).items()):
            locks = getattr(node, "locks", {}) or {}
            squares = {point: ids for point, requirement in locks.items()
                       if (ids := _lock_ids(requirement))}
            for group in _groups(squares):
                ids = squares[group[0]]
                site = LockSite(
                    map_path, tuple(group), ids, str(getattr(node, "region", "") or ""),
                    {lock_id: tuple(sorted(aliases.get(lock_id, ()))) for lock_id in ids},
                    {lock_id: tuple(key_sources.get(lock_id, ())) for lock_id in ids},
                    frozenset(lock_id for lock_id in ids if lock_id in scripted))
                own = sorted({source.key for source in sources_by_map.get(map_path, ())
                              if source.kind in LOCK_KINDS and
                              site.near(source.x, source.y, OWN_RADIUS)})
                near = sorted({source.key for source in sources_by_map.get(map_path, ())
                               if source.kind in READ_KINDS and source.msg_hash and
                               site.near(source.x, source.y, NEAR)})
                label = next((source.name for point in group
                              for source in (getattr(content, "at", None) or
                                             (lambda *_: ()))(map_path, *point)
                              if source.kind in ("door", "gate") and source.name), "")
                sites.append(LockSite(site.map, site.squares, site.lock_ids, site.region,
                                      site.key_names, site.sources, site.scripted,
                                      tuple(own), tuple(near), label))
        return cls(sites, ambiguous_aliases(aliases))

    def met(self, map_path: str, x: int, y: int) -> list[LockSite]:
        """The locks she stands next to."""
        return [site for site in self.by_map.get(map_path, ())
                if site.near(x, y, MEET_RADIUS)]

    def opens(self, site: LockSite, carried: Sequence[Any]) -> bool:
        """Whether something she carries opens every keyed lock id of it."""
        from .unlocks import lock_matches
        ids = site.keyed_ids
        return bool(ids) and all(
            lock_matches(lock_id, site.key_names.get(lock_id, ()), carried, self.ambiguous)
            for lock_id in ids)


def _groups(squares: Mapping[tuple[int, int], tuple[str, ...]]
            ) -> list[list[tuple[int, int]]]:
    """Squares that touch (also diagonally) and share lock ids, each group
    sorted, the first square naming the lock."""
    seen: set[tuple[int, int]] = set()
    groups: list[list[tuple[int, int]]] = []
    for start in sorted(squares):
        if start in seen:
            continue
        group, pending = [], [start]
        seen.add(start)
        while pending:
            x, y = pending.pop()
            group.append((x, y))
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    point = (x + dx, y + dy)
                    if point not in seen and squares.get(point) == squares[start]:
                        seen.add(point)
                        pending.append(point)
        groups.append(sorted(group))
    return groups


class EncounterLedger:
    """The UTC days she met each lock, as kept in her memory (``LEDGER_KIND``):
    ``{subject: [day, ...]}``, newest ``DAYS_KEPT`` days a lock, the locks
    met most recently kept up to ``LEDGER_LIMIT``."""

    def __init__(self, stored: Any = None):
        self.days: dict[str, list[str]] = {}
        if isinstance(stored, dict):
            for subject, days in stored.items():
                if isinstance(subject, str) and isinstance(days, list):
                    kept = sorted({day for day in days if isinstance(day, str)})
                    if kept:
                        self.days[subject] = kept[-DAYS_KEPT:]

    def add(self, subject: str, day: str) -> bool:
        """Count a day; whether it was new."""
        days = self.days.pop(subject, [])
        new = day not in days
        self.days[subject] = sorted({*days, day})[-DAYS_KEPT:]
        while len(self.days) > LEDGER_LIMIT:
            del self.days[next(iter(self.days))]
        return new

    def get(self, subject: str) -> list[str]:
        return list(self.days.get(subject, ()))

    def value(self) -> dict[str, list[str]]:
        return {subject: list(days) for subject, days in self.days.items()}


def fair_chance(site: LockSite, days: Collection[str], read_keys: Collection[str]) -> bool:
    """4.9's fair-chance rule, as far as it can be checked now: met on
    ``FAIR_DAYS`` different days, and every sign and magic mouth near read.
    The NPC part needs F13 and is not checked."""
    return len(set(days)) >= FAIR_DAYS and set(site.near_keys) <= set(read_keys)


@dataclass(slots=True, frozen=True)
class Verdict:
    kind: str
    # Rows of her own observations of the lock's texts, in the order seen.
    own_rows: tuple[dict[str, Any], ...] = ()
    # The colour she was told, for ``misleading``.
    colour: str = ""


def _parse(rows: Iterable[dict[str, Any]], names: Collection[str] | None
           ) -> list[fact_parsers.Fact]:
    return [fact for row in rows for fact in fact_parsers.parse(row, names)]


def _generic_text(row: dict[str, Any], names: Collection[str] | None) -> bool:
    """Whether every sentence of a lock text is a default one that names
    nothing ("You need a special key ...", "The ... is locked.")."""
    sentences = fact_parsers._sentences(str(row.get("text") or ""))
    return bool(sentences) and all(
        any(fact.kind == "generic-lock" for fact in fact_parsers.parse(
            {**row, "text": sentence}, names))
        for sentence in sentences)


def _colours(text: str) -> set[str]:
    return {_COLOUR_SAME.get(word.casefold(), word.casefold())
            for word in _COLOUR_WORD.findall(text)}


def _matches_key(value: str, key_names: set[str]) -> bool:
    folded = fact_parsers._bare(value).casefold()
    return bool(folded) and any(folded == name or folded in name for name in key_names)


def verdict(site: LockSite, *, days: Collection[str], rows: Iterable[dict[str, Any]],
            facts: Iterable[dict[str, Any]] = (), names: Collection[str] | None = None
            ) -> Verdict | None:
    """The clarity verdict of one lock, or None while the fair-chance rule
    does not hold. ``rows`` are her stored observations of the lock's own
    and near sources (``site.own_keys``, ``site.near_keys``); ``facts``
    her stored ``key-name`` and ``key-holder`` facts from anywhere."""
    rows = [row for row in rows if row.get("authored")]
    read = {str(row.get("source_key")) for row in rows}
    if not fair_chance(site, days, read):
        return None
    own_rows = tuple(sorted((row for row in rows if row.get("source_key") in site.own_keys),
                            key=lambda row: (float(row.get("first_at") or row.get("at") or 0),
                                             str(row.get("source_key")))))
    near_rows = [row for row in rows if row.get("source_key") not in site.own_keys]
    own = _parse(own_rows, names)
    near = _parse(near_rows, names)
    if any(fact.kind == "unopenable" for fact in own):
        return Verdict("unopenable", own_rows)
    promise = any(fact.kind == "key-name" or
                  (fact.kind == "generic-lock" and fact.value in KEY_PROMISES)
                  for fact in own)
    keyed = site.keyed_ids
    if not keyed:
        return Verdict("false-promise" if promise else "unopenable", own_rows)
    if not all(site.provided(lock_id) for lock_id in keyed):
        return Verdict("no-source" if promise else "unprovided", own_rows)
    key_names, holders = site.all_key_names(), site.holders()
    key_colours = set().union(*(_colours(name) for name in key_names)) if key_names else set()
    for fact in own:
        if fact.kind == "lock-colour" and key_colours and fact.value not in key_colours:
            return Verdict("misleading", own_rows, fact.value)
    if any(fact.kind in ("key-name", "key-holder") for fact in own):
        return Verdict("clear", own_rows)
    for fact in [*near, *(fact_parsers.Fact(str(row.get("kind")), str(row.get("subject")),
                                            str(row.get("value") or ""), 0.0, "")
                          for row in facts)]:
        if fact.kind == "key-name" and _matches_key(fact.value, key_names):
            return Verdict("clear", own_rows)
        if fact.kind == "key-holder" and fact.value.casefold() in holders:
            return Verdict("clear", own_rows)
    if any(fact.kind in ("key-name", "key-holder") for fact in near):
        # A key or holder named nearby that is not this lock's: she might
        # take it for this one, so it is not "nothing named a key".
        return Verdict("other-key-nearby", own_rows)
    if all(_generic_text(row, names) for row in own_rows):
        return Verdict("generic", own_rows)
    return Verdict("unexplained", own_rows)


def utc_day(at: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(at))
