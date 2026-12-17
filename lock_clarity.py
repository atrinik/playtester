"""Lock hint clarity: when a key door never says which key opens it.

docs/LEARNING_AND_FEEDBACK.md 4.9 (phase F9, the lock part; "F9 as built"
there records how this differs from the design). The owner (2026-12-17):
a locked door whose texts never tell her which key opens it, or who holds
it, is feedback she can file.

**Only key doors are judged.** A key door is a door or gate square whose
own ``slaying`` is its lock id, that the world graph routes as locked, and
whose lock id at least one real key provides (a map-placed key, one a
creature carries, or a key archetype or artifact, quest rewards included).
The server prints such a door's authored message to anyone who tries it
without the key (classic ``types/door.c``). Everything else is out of
scope and gets no verdict: checker-only squares and force fields (a
checker stops her without a word, ``map.c`` ``blocked_tile``), doors
without a slaying (they open for anyone), locks only a marker's force or a
script opens, lock ids the graph takes from a magic mouth, and ``no_entry``
or ``locked`` doors no key opens.

Three inputs, kept apart (4.1 principle 2):

- **Content truth** (``LockIndex``, from the world graph and the
  authored-text index): the key doors, their lock ids and authored
  messages, the key names, and where each map-placed key lies and who
  carries it. She never tries a locked door (F7 does not exist), so the
  door's message is taken from the content and marked so in every draft;
  it is what any player trying the door is told.
- **What she read**: her stored observations of the signs and magic mouths
  near the door, and the facts (facts.py) they and her other readings state.
- **Her meetings**: the UTC days she stopped in front of the door without
  its key (``EncounterLedger``, kept in her memory).

Fair chance (``fair_chance``): met on ``FAIR_DAYS`` different UTC days, and
every authored sign and magic mouth with a message within ``NEAR`` squares
read. 4.9's NPC part needs the dialogue sweep (F13), which does not exist
yet; each draft says so.

Verdicts (``verdict``):

- ``clear``: a text names the key or its holder: no draft;
- ``unopenable``: a text says it does not open: no draft;
- ``other-key-nearby``: a key or holder named near is not this door's: no
  draft (she might take it for this one);
- ``misleading``: a colour on or next to the door that no opening key has:
  one draft a door;
- ``generic``: only the default message ("You need a special key ...",
  "The ... is locked.") or none: an item of its region's draft;
- ``unexplained``: other text (lore) that names no key or holder: one
  draft a door.

Every text a verdict reads is fixed content (the door's message) or a sign
or magic mouth she must read first, so a door's verdict does not change as
she reads: it stays in one draft. Only a key or holder named elsewhere (a
book) can later make it ``clear``. Nothing here touches the network.
"""

from __future__ import annotations

import re
import time
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Collection, Iterable, Mapping, Sequence

from . import facts as fact_parsers
from .requirements import Consumes, Item, NotItem

# She meets a door by standing on a walkable square beside it (not
# diagonally, so never through a wall corner) for at least this long.
DWELL_SECONDS = 2.0
# Signs and magic mouths this close to a door are its own (section 5.3).
OWN_RADIUS = 1
# Signs and magic mouths this close must all be read first (4.9).
NEAR = 8
# Distinct UTC days she must have met a door on (4.9).
FAIR_DAYS = 2
# Days kept a door in the ledger, newest last, and doors kept.
DAYS_KEPT = 10
LEDGER_LIMIT = 2000
LEDGER_KIND = "lock_encounters"
# After a failed ledger write, meetings wait this long before trying again.
SAVE_RETRY_SECONDS = 60.0

# Lock ids no key opens: ``no_entry`` (section 5.1) and ``locked``, the
# slaying of key rings, which the server never matches as a key.
SHUT_IDS = frozenset({"no_entry", "locked"})
READ_KINDS = frozenset({"sign", "magic_mouth"})

VERDICTS = ("clear", "unopenable", "other-key-nearby", "misleading", "generic",
            "unexplained")
# Verdicts that become a draft: per door, or as items of a region's draft.
PER_LOCK = frozenset({"misleading", "unexplained"})
AGGREGATED = frozenset({"generic"})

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
    """One key door: touching door squares of one map with one lock id."""
    map: str
    squares: tuple[tuple[int, int], ...]
    lock_id: str
    region: str = ""
    # Content truth: the key names that open it and its map-placed keys.
    key_names: tuple[str, ...] = ()
    sources: tuple[KeySource, ...] = ()
    # The signs and magic mouths with a message on or next to the door,
    # and within NEAR squares (source keys).
    own_keys: tuple[str, ...] = ()
    near_keys: tuple[str, ...] = ()
    # What the map shows ("metal door"), and the authored messages of its
    # door squares (content truth), distinct, in square order.
    label: str = ""
    door_texts: tuple[str, ...] = ()

    @property
    def subject(self) -> str:
        x, y = self.squares[0]
        return f"lock:{self.map}:{x},{y}"

    def all_key_names(self) -> set[str]:
        return ({name.casefold() for name in self.key_names} |
                {source.name.casefold() for source in self.sources if source.name})

    def holders(self) -> set[str]:
        return {source.holder.casefold() for source in self.sources if source.holder}

    def near(self, x: int, y: int, radius: int) -> bool:
        return any(max(abs(x - sx), abs(y - sy)) <= radius for sx, sy in self.squares)

    def beside(self, x: int, y: int) -> bool:
        """Next to one of its squares, not diagonally."""
        return any(abs(x - sx) + abs(y - sy) == 1 for sx, sy in self.squares)


def _key_only(requirement: Any) -> bool:
    """Whether only keys decide the square: no quest, no checker matching
    by type (then whether she could pass is unknown)."""
    return all(isinstance(atom, (Item, Consumes, NotItem))
               for atom in getattr(requirement, "atoms", ()))


class LockIndex:
    """Every key door of the world graph, by map, with its content truth."""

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
        """From a world graph (``key_doors``, ``node.locks``,
        ``access_item_names``, ``key_sources``) and the authored-text index
        (``AuthoredContent``), or none."""
        from .unlocks import ambiguous_aliases
        aliases = getattr(graph, "access_item_names", {}) or {}
        key_sources = getattr(graph, "key_sources", {}) or {}
        nodes = getattr(graph, "nodes", {}) or {}
        at = getattr(content, "at", None) or (lambda *_: ())
        sources_by_map: dict[str, list[Any]] = defaultdict(list)
        for (map_path, _x, _y), found in (getattr(content, "sources", {}) or {}).items():
            sources_by_map[map_path].extend(found)
        doors_by_map: dict[str, dict[tuple[int, int], str]] = defaultdict(dict)
        for (map_path, x, y), lock_id in (getattr(graph, "key_doors", {}) or {}).items():
            node = nodes.get(map_path)
            requirement = (getattr(node, "locks", {}) or {}).get((x, y))
            if (requirement is None or not _key_only(requirement) or
                    lock_id in SHUT_IDS or not aliases.get(lock_id) or
                    lock_id not in (requirement.lock_ids(Item) |
                                    requirement.lock_ids(Consumes))):
                continue
            doors_by_map[map_path][(x, y)] = lock_id
        sites: list[LockSite] = []
        walkable: dict[str, Any] = {}
        for map_path, squares in sorted(doors_by_map.items()):
            node = nodes[map_path]
            if getattr(node, "walkable", None) is not None:
                walkable[map_path] = node.walkable
            readable = [source for source in sources_by_map.get(map_path, ())
                        if source.kind in READ_KINDS and source.msg_hash]
            for group in _groups(squares):
                lock_id = squares[group[0]]
                doors = [source for point in group for source in at(map_path, *point)
                         if source.kind in ("door", "gate")]
                probe = LockSite(map_path, tuple(group), lock_id)
                sites.append(LockSite(
                    map_path, tuple(group), lock_id, str(getattr(node, "region", "") or ""),
                    tuple(sorted(aliases.get(lock_id, ()))),
                    tuple(key_sources.get(lock_id, ())),
                    tuple(sorted({source.key for source in readable
                                  if probe.near(source.x, source.y, OWN_RADIUS)})),
                    tuple(sorted({source.key for source in readable
                                  if probe.near(source.x, source.y, NEAR)})),
                    next((source.name for source in doors if source.name), ""),
                    tuple(dict.fromkeys(source.text for source in doors
                                        if source.text.strip()))))
        return cls(sites, ambiguous_aliases(aliases), walkable)

    def beside(self, map_path: str, x: int, y: int) -> list[LockSite]:
        """The doors she stands in front of: on a walkable square of their
        map, next to one of their squares but not diagonally (a door sits
        in a wall, so a diagonal neighbour is past the wall's corner)."""
        sites = [site for site in self.by_map.get(map_path, ()) if site.beside(x, y)]
        walkable = self.walkable.get(map_path)
        if sites and walkable is not None and not walkable(x, y):
            return []
        return sites

    def opens(self, site: LockSite, carried: Sequence[Any]) -> bool | None:
        """Whether something she carries opens it; None when that is
        unknown: she carries a name that is a key alias of more than one
        lock id (the server matches the slaying, which she cannot see)."""
        from .unlocks import lock_matches
        names = {getattr(obj, "name", "").casefold().strip() for obj in carried}
        if names & {alias.casefold() for alias in site.key_names} & self.ambiguous:
            return None
        return bool(lock_matches(site.lock_id, site.key_names, carried, self.ambiguous))


def region_of(site: LockSite) -> str:
    """The region a door's aggregate draft is for: its map's ``region``,
    else its map's folder."""
    return site.region or site.map.rsplit("/", 1)[0] or "/"


def _groups(squares: Mapping[tuple[int, int], str]) -> list[list[tuple[int, int]]]:
    """Squares that touch (also diagonally) and share a lock id, each group
    sorted, the first square naming the door."""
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
    """The UTC days she met each door, as kept in her memory (``LEDGER_KIND``):
    ``{subject: [day, ...]}``, newest ``DAYS_KEPT`` days a door, the doors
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
    # door, oldest first (the door's message is ``site.door_texts``).
    own_rows: tuple[dict[str, Any], ...] = ()
    # The colour she was told, for ``misleading``.
    colour: str = ""


def _parse(rows: Iterable[dict[str, Any]], names: Collection[str] | None
           ) -> list[fact_parsers.Fact]:
    return [fact for row in rows for fact in fact_parsers.parse(row, names)]


def _generic_text(row: dict[str, Any], names: Collection[str] | None) -> bool:
    """Whether every sentence of a text is a default one that names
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
    """The clarity verdict of one key door, or None while the fair-chance
    rule does not hold. ``rows`` are her stored observations of its signs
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
        return Verdict("other-key-nearby", own_rows)
    if all(_generic_text(row, names) for row in lock_rows):
        return Verdict("generic", own_rows)
    return Verdict("unexplained", own_rows)


def utc_day(at: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(at))
