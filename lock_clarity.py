"""Lock hint clarity: when a lock's texts never say how it opens.

docs/LEARNING_AND_FEEDBACK.md 4.9 (phase F9, the lock part; "F9 as built"
there records how this differs from the design). The owner (2026-12-17):
a locked door, gate or force field whose texts never tell her which key
opens it, or who holds it, is feedback she can file.

Three inputs, kept apart (4.1 principle 2):

- **Content truth** (``LockIndex``, built from the world graph and the
  authored-text index): the locked squares and their lock ids, the key
  names that open them, where each map-placed key lies and who carries it,
  whether a map script or interface names the lock id, and the door's or
  gate's own authored message. The server prints that message to anyone
  who tries to open the door (classic ``types/door.c`` ``door_try_open``),
  but she never tries a locked door (F7 does not exist), so it is taken
  from the content and marked so in every draft; it is what any player
  gets on trying the door.
- **What she read**: her stored observations of the signs and magic mouths
  on, next to and near the lock, and the facts (facts.py) they and her
  other readings state.
- **Her meetings**: the UTC days she stopped in front of the lock without a
  key that opens it (``EncounterLedger``, kept in her memory).

The fair-chance rule decides when a verdict is due at all; nothing is
drafted before it holds (``fair_chance``): she met the lock on
``FAIR_DAYS`` different UTC days, and she read every authored sign and
magic mouth with a message within ``NEAR`` squares of it on its map. 4.9's
NPC part (every NPC with dialogue on the map and the maps next to it)
needs the dialogue sweep (F13), which does not exist yet: no dialogue is
stored, so none can name a key, and each draft says so.

Since every text the verdict reads is either fixed content (the door's
message) or a sign or magic mouth she must have read first, a lock's
verdict is the same whatever order she read them in: a lock stays in one
draft. Only a key or holder named elsewhere (a book) can later make it
``clear``, which drops it from its region's draft.

Verdicts (``verdict``), from the door's message and what she read:

- ``clear``: a text names the key or its holder;
- ``misleading``: a colour stated on or next to the lock is not the colour
  of any key that opens it (section 5.3);
- ``generic``: the door's message is the archetype's default ("You need a
  special key ...", "The ... is locked.") or none, nothing near names a
  key, and a key exists;
- ``unexplained``: other text (lore) that names no key or holder, and a
  key exists;
- ``no-source``: the text names a key, or asks for one in its own words,
  and no key, archetype, artifact, quest reward, script or marker provides
  its lock id;
- ``false-promise``: text that asks for a key on a lock no key opens: a
  lock id no key opens (``no_entry``, ``locked``), or only the default
  "special key" text on a lock nothing provides (staff, bank and vault
  doors).

No draft for: a text that says it does not open (``unopenable``), a shut
lock that does not ask for a key, an unprovided lock that does not ask for
one (staff and vault doors that markers open), and a key named nearby that
is not this lock's. ``generic`` and ``false-promise`` locks are items of
one draft a region, rebuilt from the current verdicts each time;
``misleading``, ``no-source`` and ``unexplained`` are one draft a lock
(4.9). Nothing here touches the network.
"""

from __future__ import annotations

import re
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Collection, Iterable, Mapping, Sequence

from . import facts as fact_parsers
from .requirements import NAME_LOCK_PREFIX, Consumes, Item, NotItem

# She meets a lock by standing on a walkable square beside it (not
# diagonally, so never through a wall corner) for at least this long.
DWELL_SECONDS = 2.0
# Signs and magic mouths this close to a lock are its own (a magic mouth
# beside a force field, section 5.3).
OWN_RADIUS = 1
# Signs and magic mouths this close must all be read first (4.9).
NEAR = 8
# Distinct UTC days she must have met a lock on (4.9).
FAIR_DAYS = 2
# Days kept a lock in the ledger, newest last, and locks kept.
DAYS_KEPT = 10
LEDGER_LIMIT = 2000
LEDGER_KIND = "lock_encounters"

# Lock ids no key opens: ``no_entry`` (section 5.1) and ``locked``, the
# slaying of key rings, which the server never matches as a key.
SHUT_IDS = frozenset({"no_entry", "locked"})
READ_KINDS = frozenset({"sign", "magic_mouth"})
# generic-lock values that ask her to find a key.
KEY_PROMISES = frozenset({"special-key", "unnamed-key"})

VERDICTS = ("clear", "misleading", "generic", "unexplained", "no-source",
            "false-promise", "unopenable", "unprovided", "other-key-nearby")
# Verdicts that become a draft: per lock, or as items of a region's draft.
PER_LOCK = frozenset({"misleading", "unexplained", "no-source"})
AGGREGATED = frozenset({"generic", "false-promise"})

_COLOUR_WORD = re.compile(rf"\b({'|'.join(fact_parsers.COLOURS)})\b", re.I)
_COLOUR_SAME = {"gray": "grey", "golden": "gold"}
_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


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
    """One lock: touching locked squares of one map with the same lock ids."""
    map: str
    squares: tuple[tuple[int, int], ...]
    lock_ids: tuple[str, ...]
    region: str = ""
    # Content truth, by lock id: the key names that open it, where its
    # map-placed keys lie, and whether a script, interface or marker
    # (whose force opens it like a key) names it.
    key_names: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    sources: Mapping[str, tuple[KeySource, ...]] = field(default_factory=dict)
    scripted: frozenset[str] = frozenset()
    # The signs and magic mouths with a message on or next to the lock,
    # and within NEAR squares (source keys).
    own_keys: tuple[str, ...] = ()
    near_keys: tuple[str, ...] = ()
    # What the map shows on the lock squares ("metal door"), or "".
    label: str = ""
    # The authored messages of the doors and gates on its squares, or, for
    # a checker with none, of those beside it (content truth: what trying
    # the door prints), distinct, in square order.
    door_texts: tuple[str, ...] = ()
    # Whether it has a door or gate at all (a force field has only a
    # checker, and its hint is a magic mouth).
    has_door: bool = False

    @property
    def subject(self) -> str:
        x, y = self.squares[0]
        return f"lock:{self.map}:{x},{y}"

    @property
    def keyed_ids(self) -> tuple[str, ...]:
        return tuple(lock_id for lock_id in self.lock_ids if lock_id not in SHUT_IDS)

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
        names |= {source.name.casefold() for lock_id in self.keyed_ids
                  for source in self.sources.get(lock_id, ()) if source.name}
        return names | {lock_id[len(NAME_LOCK_PREFIX):].casefold()
                        for lock_id in self.keyed_ids
                        if lock_id.startswith(NAME_LOCK_PREFIX)}

    def holders(self) -> set[str]:
        return {source.holder.casefold() for lock_id in self.keyed_ids
                for source in self.sources.get(lock_id, ()) if source.holder}

    def near(self, x: int, y: int, radius: int) -> bool:
        return any(max(abs(x - sx), abs(y - sy)) <= radius for sx, sy in self.squares)

    def beside(self, x: int, y: int) -> bool:
        """Next to one of its squares, not diagonally."""
        return any(abs(x - sx) + abs(y - sy) == 1 for sx, sy in self.squares)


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


def _lock_ids(requirement: Any) -> tuple[str, ...] | None:
    """The lock ids a locked square requires (key slayings, and the
    ``name:`` ids of checkers that want an object of that name), or None
    when something else decides it (a quest, a checker matching by type):
    whether she could pass is unknown, so such a lock is never judged."""
    atoms = getattr(requirement, "atoms", ())
    if any(not isinstance(atom, (Item, Consumes, NotItem)) for atom in atoms):
        return None
    ids = set(requirement.lock_ids(Item)) | set(requirement.lock_ids(Consumes))
    return tuple(sorted(lock_id for lock_id in ids if lock_id)) or None


class LockIndex:
    """Every lock of the world graph, by map, with its content truth."""

    def __init__(self, sites: Iterable[LockSite], ambiguous: Collection[str] = (),
                 walkable: Mapping[str, Any] | None = None):
        self.by_map: dict[str, list[LockSite]] = defaultdict(list)
        for site in sites:
            self.by_map[site.map].append(site)
        self.by_subject = {site.subject: site for sites in self.by_map.values()
                           for site in sites}
        self.by_region: dict[str, list[LockSite]] = defaultdict(list)
        for site in sorted(self.by_subject.values(), key=lambda site: site.subject):
            self.by_region[region_of(site)].append(site)
        self.ambiguous = frozenset(ambiguous)
        self.walkable = dict(walkable or {})

    @classmethod
    def build(cls, graph: Any, content: Any = None) -> "LockIndex":
        """From a world graph (``node.locks``, ``access_item_names``,
        ``key_sources``, ``scripted_lock_ids``) and the authored-text index
        (``AuthoredContent.sources``), or none."""
        from .unlocks import ambiguous_aliases
        aliases = getattr(graph, "access_item_names", {}) or {}
        key_sources = getattr(graph, "key_sources", {}) or {}
        scripted = frozenset(getattr(graph, "scripted_lock_ids", ()) or ()) | frozenset(
            getattr(graph, "marker_lock_ids", ()) or ())
        sources_by_map: dict[str, list[Any]] = defaultdict(list)
        for (map_path, _x, _y), found in (getattr(content, "sources", {}) or {}).items():
            sources_by_map[map_path].extend(found)
        at = getattr(content, "at", None) or (lambda *_: ())
        sites: list[LockSite] = []
        walkable: dict[str, Any] = {}
        for map_path, node in sorted((getattr(graph, "nodes", {}) or {}).items()):
            locks = getattr(node, "locks", {}) or {}
            squares = {point: ids for point, requirement in locks.items()
                       if (ids := _lock_ids(requirement))}
            if squares and getattr(node, "walkable", None) is not None:
                walkable[map_path] = node.walkable
            for group in _groups(squares):
                ids = squares[group[0]]
                doors = [source for point in group for source in at(map_path, *point)
                         if source.kind in ("door", "gate")]
                if not doors:
                    # A checker in front of a door (a one-way passage) is
                    # that door's lock: trying it, she tries the door.
                    doors = [source for x, y in group for dx in (-1, 0, 1)
                             for dy in (-1, 0, 1) if abs(dx) + abs(dy) == 1
                             for source in at(map_path, x + dx, y + dy)
                             if source.kind in ("door", "gate")]
                texts = tuple(dict.fromkeys(source.text for source in doors
                                            if source.text.strip()))
                readable = [source for source in sources_by_map.get(map_path, ())
                            if source.kind in READ_KINDS and source.msg_hash]
                probe = LockSite(map_path, tuple(group), ids)
                sites.append(LockSite(
                    map_path, tuple(group), ids, str(getattr(node, "region", "") or ""),
                    {lock_id: tuple(sorted(aliases.get(lock_id, ()))) for lock_id in ids},
                    {lock_id: tuple(key_sources.get(lock_id, ())) for lock_id in ids},
                    frozenset(lock_id for lock_id in ids if lock_id in scripted),
                    tuple(sorted({source.key for source in readable
                                  if probe.near(source.x, source.y, OWN_RADIUS)})),
                    tuple(sorted({source.key for source in readable
                                  if probe.near(source.x, source.y, NEAR)})),
                    next((source.name for source in doors if source.name), ""),
                    texts, bool(doors)))
        return cls(sites, ambiguous_aliases(aliases), walkable)

    def beside(self, map_path: str, x: int, y: int) -> list[LockSite]:
        """The locks she stands in front of: on a walkable square of their
        map, next to one of their squares but not diagonally (a door sits
        in a wall, so a diagonal neighbour is past the wall's corner)."""
        sites = [site for site in self.by_map.get(map_path, ()) if site.beside(x, y)]
        walkable = self.walkable.get(map_path)
        if sites and walkable is not None and not walkable(x, y):
            return []
        return sites

    def opens(self, site: LockSite, carried: Sequence[Any]) -> bool | None:
        """Whether something she carries opens every keyed lock id of it;
        None when that is unknown: she carries a name that is a key alias
        of more than one lock id (the server matches the slaying, which
        the client cannot see)."""
        from .unlocks import lock_matches
        ids = site.keyed_ids
        if not ids:
            return False
        names = {getattr(obj, "name", "").casefold().strip() for obj in carried}
        for lock_id in ids:
            aliases = {alias.casefold() for alias in site.key_names.get(lock_id, ())}
            if names & aliases & self.ambiguous:
                return None
        return all(lock_matches(lock_id, site.key_names.get(lock_id, ()), carried,
                                self.ambiguous) for lock_id in ids)


def region_of(site: LockSite) -> str:
    """The region a lock's aggregate draft is for: its map's ``region``,
    else its map's folder."""
    return site.region or site.map.rsplit("/", 1)[0] or "/"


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


def valid_day(day: Any) -> bool:
    """A UTC day as the ledger keeps it: YYYY-MM-DD, a real date."""
    if not isinstance(day, str) or not _DAY.match(day):
        return False
    try:
        time.strptime(day, "%Y-%m-%d")
    except ValueError:
        return False
    return True


class EncounterLedger:
    """The UTC days she met each lock, as kept in her memory (``LEDGER_KIND``):
    ``{subject: [day, ...]}``, newest ``DAYS_KEPT`` days a lock, the locks
    met most recently kept up to ``LEDGER_LIMIT``."""

    def __init__(self, stored: Any = None):
        self.days: dict[str, list[str]] = {}
        if isinstance(stored, dict):
            for subject, days in stored.items():
                if isinstance(subject, str) and isinstance(days, list):
                    kept = sorted({day for day in days if valid_day(day)})
                    if kept:
                        self.days[subject] = kept[-DAYS_KEPT:]

    def with_day(self, subject: str, day: str) -> "EncounterLedger | None":
        """A copy with the day counted, or None when it is already counted
        (or no valid day): the caller keeps the copy only once it is saved."""
        if not valid_day(day) or day in self.days.get(subject, ()):
            return None
        copy = EncounterLedger()
        copy.days = {key: list(value) for key, value in self.days.items() if key != subject}
        copy.days[subject] = sorted({*self.days.get(subject, ()), day})[-DAYS_KEPT:]
        while len(copy.days) > LEDGER_LIMIT:
            del copy.days[next(iter(copy.days))]
        return copy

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
    # Her own observations of the signs and magic mouths on or next to the
    # lock, oldest first (the door's message is ``site.door_texts``).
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
    """A key-name fact names one of these keys exactly (articles aside)."""
    folded = " ".join(fact_parsers._bare(value).casefold().split())
    return bool(folded) and folded in {" ".join(name.split()) for name in key_names}


def door_rows(site: LockSite) -> list[dict[str, Any]]:
    """The door's own messages as rows the fact parsers read (content truth)."""
    return [{"source_kind": "door", "source_key": f"door:{site.subject[5:]}",
             "authored": 1, "text": text} for text in site.door_texts]


def verdict(site: LockSite, *, days: Collection[str], rows: Iterable[dict[str, Any]],
            facts: Iterable[dict[str, Any]] = (), names: Collection[str] | None = None
            ) -> Verdict | None:
    """The clarity verdict of one lock, or None while the fair-chance rule
    does not hold. ``rows`` are her stored observations of the lock's signs
    and magic mouths (``site.near_keys``, which hold ``site.own_keys``);
    ``facts`` her stored ``key-name`` and ``key-holder`` facts from
    anywhere. The door's own message comes from the content."""
    rows = [row for row in rows if row.get("authored") and
            row.get("source_key") in site.near_keys]
    read = {str(row.get("source_key")) for row in rows}
    if not fair_chance(site, days, read):
        return None
    own_rows = tuple(sorted((row for row in rows if row.get("source_key") in site.own_keys),
                            key=lambda row: (float(row.get("first_at") or row.get("at") or 0),
                                             str(row.get("source_key")))))
    near_rows = [row for row in rows if row.get("source_key") not in site.own_keys]
    lock_rows = [*door_rows(site), *own_rows]
    own = _parse(lock_rows, names)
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
        if not promise:
            return Verdict("unprovided", own_rows)
        # Only the archetype's default ("You need a special key ...") on a
        # door no key opens is a staff, bank or vault door that promises
        # what it should not: an item of its region's false-promise draft.
        # A text that names a key, or asks for one in its own words, is a
        # bug of its own.
        doors = door_rows(site)
        default = bool(doors) and all(_generic_text(row, names) for row in doors) and not any(
            fact.kind == "generic-lock" and fact.value == "unnamed-key"
            for fact in _parse(doors, names))
        return Verdict("false-promise" if default else "no-source", own_rows)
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
    if all(_generic_text(row, names) for row in lock_rows):
        return Verdict("generic", own_rows)
    return Verdict("unexplained", own_rows)


def utc_day(at: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(at))
