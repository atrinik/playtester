"""Lock hint clarity: key doors that print only a default lock message.

docs/LEARNING_AND_FEEDBACK.md 4.9 (phase F9, the lock part; "F9 as built"
there records how this differs from the design). The owner (2026-12-17):
a locked door whose texts never tell her which key opens it, or who holds
it, is feedback she can file. Review of #197 narrowed that to the one
claim that is a fact about what the game prints, not a judgement of what
a text means: **these key doors print only a default lock message**
("You need a special key ...", "The ... is locked.") **or none** to anyone
who tries them without the key.

**Only key doors are judged.** A key door is a door or gate square whose
own ``slaying`` is its lock id, that the world graph routes as locked by
keys alone, and whose key she can most likely get (a best-effort filter
for the verdict; no draft claims it): a hostile monster drops it
(WorldGraph.key_carriers), or it lies loose on a map or in an unlocked
container (WorldGraph.loose_keys), on a square that reaches the open world
without passing this door's lock (``reaches_world``). Everything else is
out of scope: checker-only squares and force fields, doors without a
slaying (they open for anyone), locks only a marker's force or a script
opens, lock ids the graph takes from a magic mouth, ``no_entry`` and
``locked`` doors, and keys that are only archetypes or artifacts (a quest
may give them; nothing tells which), held by peaceful NPCs, creators or
spawn points, or behind their own lock.

Three inputs, kept apart (4.1 principle 2):

- **Content truth** (``LockIndex``, from the world graph and the
  authored-text index): the key doors, their lock ids, their authored
  messages and whether a key can likely be had. She never tries a locked
  door (F7 does not exist), so the door's message is taken from the
  content and marked so in every draft; it is what any player trying the
  door is told. Key names and holders stay internal: no draft names them
  (they would spoil the puzzle).
- **What she read**: her stored observations of the signs and magic mouths
  near the door, and the facts (facts.py) they and her other readings state.
- **Her meetings**: the UTC days she stopped in front of the door without
  its key (``EncounterLedger``, kept in her memory).

Fair chance (``fair_chance``): met on ``FAIR_DAYS`` different UTC days, and
every authored sign and magic mouth with a message within ``NEAR`` squares
read. 4.9's NPC part needs the dialogue sweep (F13), which does not exist
yet; each draft says so.

``generic`` (the only verdict) holds when every message of the door and
every sign and magic mouth on or next to it is a default lock sentence (or
there is none), nothing she read within ``NEAR`` squares states any key
name, key holder, lock colour or that it does not open, and no stored fact
names this door's key or one of its carriers (the interpreter's hypotheses,
facts.is_hypothesis, never count). Such doors are items of
their region's draft. Nothing here touches the network.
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
# After a failed read or write of her memory, meetings wait this long.
RETRY_SECONDS = 60.0
# A failing key search (the planner job) backs off from RETRY_SECONDS,
# doubling, to this.
REACH_RETRY_MAX = 3600.0
# A key's square must reach this many walkable components without its own
# lock to count as one she can get (reaches_world).
OPEN_STATES = 300

# Lock ids no key opens: ``no_entry`` (section 5.1) and ``locked``, the
# slaying of key rings, which the server never matches as a key.
SHUT_IDS = frozenset({"no_entry", "locked"})
READ_KINDS = frozenset({"sign", "magic_mouth"})
# Facts that make a door anything but generic: a text that names a key,
# who holds one, a colour, or says the door does not open.
NAMING = frozenset({"key-name", "key-holder", "lock-colour", "unopenable"})
_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@dataclass(slots=True, frozen=True)
class LockSite:
    """One key door: touching door squares of one map with one lock id."""
    map: str
    squares: tuple[tuple[int, int], ...]
    lock_id: str
    region: str = ""
    # Content truth, internal only (never in a draft): the key names that
    # open it and the names of the monsters that drop its key.
    key_names: tuple[str, ...] = ()
    holders: tuple[str, ...] = ()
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


def reaches_world(graph: Any, map_path: str, x: int, y: int, lock_id: str) -> bool:
    """Whether a square reaches the open world without passing ``lock_id``
    (every other lock counted open): the world graph's search from it
    (``_expand_component_states``, walkable components across maps) goes on
    past ``OPEN_STATES`` components. The open world has about 1,440 of
    them; a pocket shut by one lock has few (the Greyton jail's key room 2,
    the Forgotten Tunnels 110), so a key behind its own door is not one
    she can get. Unknown (no search, an unwalkable square) is False. At
    most ``OPEN_STATES`` steps, about 0.3 s, and a new access set each
    lock id: run it off the event loop on a planner view
    (obtainable_locks), whose component cache is not the loop's."""
    expand = getattr(graph, "_expand_component_states", None)
    if expand is None:
        return False
    access = frozenset({*(getattr(graph, "key_doors", {}) or {}).values(),
                        *(getattr(graph, "access_item_names", {}) or {})} - {lock_id})
    try:
        for steps, _ in enumerate(expand(map_path, (x, y), None, allow_locked=access), 1):
            if steps >= OPEN_STATES:
                return True
    except ValueError:
        return False
    return False


def _hostile_carriers(graph: Any) -> dict[str, list[Any]]:
    """The key carriers that fight back. A door whose key only a peaceful
    creature holds stays out of scope, also where she may take it
    (navigation.PEACEFUL_KEY_CARRIERS)."""
    return {lock_id: hostile
            for lock_id, found in (getattr(graph, "key_carriers", {}) or {}).items()
            if (hostile := [carrier for carrier in found
                            if not getattr(carrier, "peaceful", False)])}


def obtainable_locks(graph: Any, lock_ids: Iterable[str]) -> dict[str, bool]:
    """Whether she can likely get a key of each lock id: a hostile monster
    drops one, or one lies loose, on a square that reaches the open world
    without that lock (reaches_world). For a planner job
    (client.AtrinikClient.lock_index): on a worker, ``graph`` is the
    worker's planner view, with caches of its own."""
    found: dict[str, bool] = {}
    carriers = _hostile_carriers(graph)
    loose = getattr(graph, "loose_keys", {}) or {}
    for lock_id in lock_ids:
        points = [*((carrier.map_path, carrier.x, carrier.y)
                    for carrier in carriers.get(lock_id, ())), *loose.get(lock_id, ())]
        found[lock_id] = any(reaches_world(graph, *point, lock_id)
                             for point in dict.fromkeys(points))
    return found


class LockIndex:
    """Every key door of the world graph in scope, by map."""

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
        self._obtainable: dict[str, bool] = {}

    @classmethod
    def build(cls, graph: Any, content: Any = None) -> "LockIndex":
        """From a world graph (``key_doors``, ``node.locks``,
        ``access_item_names``, ``key_carriers``, ``loose_keys``) and the
        authored-text index (``AuthoredContent``), or none."""
        from .unlocks import ambiguous_aliases
        aliases = getattr(graph, "access_item_names", {}) or {}
        nodes = getattr(graph, "nodes", {}) or {}
        at = getattr(content, "at", None) or (lambda *_: ())
        sources_by_map: dict[str, list[Any]] = defaultdict(list)
        for (map_path, _x, _y), found in (getattr(content, "sources", {}) or {}).items():
            sources_by_map[map_path].extend(found)
        carriers = _hostile_carriers(graph)
        loose = getattr(graph, "loose_keys", {}) or {}
        doors_by_map: dict[str, dict[tuple[int, int], str]] = defaultdict(dict)
        for (map_path, x, y), lock_id in (getattr(graph, "key_doors", {}) or {}).items():
            node = nodes.get(map_path)
            requirement = (getattr(node, "locks", {}) or {}).get((x, y))
            if (requirement is None or not _key_only(requirement) or
                    lock_id in SHUT_IDS or not aliases.get(lock_id) or
                    lock_id not in (requirement.lock_ids(Item) |
                                    requirement.lock_ids(Consumes))):
                continue
            if carriers.get(lock_id) or loose.get(lock_id):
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
                    tuple(sorted({carrier.monster_name
                                  for carrier in carriers.get(lock_id, ())})),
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

    def lock_ids(self) -> list[str]:
        """The lock ids of its doors, sorted."""
        return sorted({site.lock_id for site in self.by_subject.values()})

    def obtainable(self, site: LockSite) -> bool | None:
        """Whether she can likely get a key of the door (obtainable_locks),
        for the verdict only (no draft says so); None until ``learn`` was
        told."""
        return self._obtainable.get(site.lock_id)

    def obtainable_known(self, lock_id: str) -> bool:
        """Whether ``learn`` was told about a lock id."""
        return lock_id in self._obtainable

    def learn(self, found: Mapping[str, bool]) -> None:
        """What obtainable_locks found, run off the event loop."""
        self._obtainable.update(found)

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
    """The region a door's draft is for: its map's ``region``, else its
    map's folder."""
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


def _matches_key(value: str, key_names: Collection[str]) -> bool:
    """A key-name fact names one of these keys exactly (articles aside)."""
    folded = " ".join(fact_parsers._bare(value).casefold().split())
    return bool(folded) and folded in {" ".join(name.casefold().split())
                                       for name in key_names}


def door_rows(site: LockSite) -> list[dict[str, Any]]:
    """The door's own messages as rows the fact parsers read (content truth)."""
    return [{"source_kind": "door", "source_key": f"door:{site.subject[5:]}",
             "authored": 1, "text": text} for text in site.door_texts]


def generic(site: LockSite, *, days: Collection[str], rows: Iterable[dict[str, Any]],
            facts: Iterable[dict[str, Any]] = (), names: Collection[str] | None = None
            ) -> bool | None:
    """Whether a key door is ``generic`` (module docstring), or None while
    the fair-chance rule does not hold. ``rows`` are her stored
    observations of its signs and magic mouths (``site.near_keys``, which
    hold ``site.own_keys``); ``facts`` her stored ``key-name`` and
    ``key-holder`` facts from anywhere. The door's own message comes from
    the content."""
    rows = [row for row in rows if row.get("authored") and
            row.get("source_key") in site.near_keys]
    if not fair_chance(site, days, {str(row.get("source_key")) for row in rows}):
        return None
    own = [*door_rows(site), *(row for row in rows if row.get("source_key") in site.own_keys)]
    if not all(_generic_text(row, names) for row in own):
        return False
    if any(fact.kind in NAMING for fact in _parse([*own, *rows], names)):
        return False
    holders = {holder.casefold() for holder in site.holders}
    for row in facts:
        if fact_parsers.is_hypothesis(row):
            # The interpreter's guesses never decide a verdict (4.3.3).
            continue
        value = str(row.get("value") or "")
        if row.get("kind") == "key-name" and _matches_key(value, site.key_names):
            return False
        if row.get("kind") == "key-holder" and value.casefold().strip() in holders:
            return False
    return True


def utc_day(at: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(at))
