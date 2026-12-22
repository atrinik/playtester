"""Where her knowledge sits and what it is about, for the dashboard's
Mind graph (docs/DASHBOARD.md).

Two things /api/knowledge adds to her rows:

* ``places`` and ``regions``: each map she read on becomes a place (every
  map of one name in one region, so a library's floors are one place)
  inside its region, the nearest region of the maps' regions.reg with a
  name of its own (an unnamed sub-region, a dungeon's lower levels, folds
  into the region above it). The regions keep their parents, so a town
  hangs off its island.
* ``about``: a text's links to what it names. Only names she already has
  in mind (the NPCs she spoke to, the creatures she fought, her quests,
  the items of her leads and those she examined) and the authored place and region names, so a
  link stays rare and right; a name is matched as a whole word, single
  words only capitalised and not a common word, and a place name used by
  many places names none of them.

Pure helpers: no client, no database. The server passes the graph and
her rows in.
"""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from . import constants as c

# The root region: every region's ancestor, and no place of its own. A map
# in it (or in no region) belongs to no region.
ROOT_REGION = "world"
# A place name used by more places than this names none of them (a House,
# a Shop): a link from it would most likely be wrong.
MAX_PLACES_PER_NAME = 3
# Shortest single-word name matched (shorter ones are too often words).
MIN_WORD = 4
# Shortest item lead subject matched, without its article or count.
MIN_ITEM = 8
# Words that are no name on their own, however capitalised.
GENERIC = frozenset("""
    the world town city village house home shop store inn tavern church temple
    chapel guild bank library castle palace tower keep fort dungeon cave
    caves cavern sewer sewers island isle hall room cellar basement attic
    level floor prison jail mine mines graveyard cemetery crypt tomb farm
    garden road path beach ocean sea lake river bridge arena smithy barracks
    ruins swamp desert mountain mountains hill hills valley plains woods
    forest wilderness underground north south east west entrance exit
    unknown map storage apartment well pit portal gate stairs ship boat
    shops stores inns taverns churches temples towers caverns dungeons
    houses rooms halls tombs crypts ruin
    guard guards shopkeeper merchant priest priestess smith blacksmith mayor
    captain bartender innkeeper gatekeeper sentry soldier soldiers guide
    sage teacher trainer banker king queen lord lady sir master mistress
    wizard mage healer hermit farmer fisherman sailor knight
""".split())
# Lesson kinds that are an attack, a spell or a missile, not a creature.
NOT_CREATURES = frozenset(c.ATTACK_NAMES) | frozenset(
    "arrow arrows bolt bolts bullet missile rune spell lightning storm cloud ray "
    "blast nova splash wave".split())
ARTICLE = re.compile(
    r"^(?:an?|the|some|\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s+",
    re.IGNORECASE)
# Money is no item to link by: every shop's line names coins.
MONEY = re.compile(r"\bcoins?\b", re.IGNORECASE)


@dataclass(frozen=True)
class Region:
    key: str
    name: str = ""
    parent: str = ""


def read_regions(path: Path) -> dict[str, Region]:
    """Every region of a regions.reg (``region KEY``, ``parent KEY``,
    ``longname NAME``, ``end``); nothing when the file is missing."""
    regions: dict[str, Region] = {}
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return regions
    key = name = parent = ""
    in_msg = False
    for raw in lines:
        line = raw.strip()
        if in_msg:
            in_msg = line != "endmsg"
            continue
        if line == "msg":
            in_msg = True
        elif line.startswith("region "):
            key, name, parent = line[7:].strip(), "", ""
        elif key and line.startswith("parent "):
            parent = line[7:].strip()
        elif key and line.startswith("longname "):
            name = line[9:].strip()
        elif key and line == "end":
            regions[key] = Region(key, name, parent)
            key = ""
    return regions


def named_region(regions: dict[str, Region], key: str) -> str:
    """The region itself, or its nearest ancestor, with a name; "" for the
    root, an unknown region or a loop."""
    seen: set[str] = set()
    while key and key != ROOT_REGION and key not in seen:
        seen.add(key)
        region = regions.get(key)
        if region is None:
            return ""
        if region.name:
            return key
        key = region.parent
    return ""


def _parent_region(regions: dict[str, Region], key: str) -> str:
    region = regions.get(key)
    return named_region(regions, region.parent) if region else ""


def _real_name(name: str) -> bool:
    return bool(name) and not name.startswith("<")


def _path_name(path: str) -> str:
    last = [part for part in str(path).split("/") if part]
    return last[-1].replace("_", " ") if last else "Unknown place"


class Atlas:
    """Her map graph's places and regions, and their names as terms; built
    once per graph (atlas())."""

    def __init__(self, nodes: dict[str, Any], regions: dict[str, Region]):
        self.nodes, self.regions = nodes, regions
        self.places: dict[str, tuple[str, str, str]] = {}
        names: dict[str, set[str]] = {}
        maps: dict[str, int] = {}
        # One map of each place, the first by path: a place a text names
        # is described by it.
        self.first: dict[str, str] = {}
        for path, node in sorted(nodes.items()):
            place = self._place(path, node)
            self.places[path] = place
            maps[place[0]] = maps.get(place[0], 0) + 1
            self.first.setdefault(place[0], path)
            if _real_name(getattr(node, "name", "")):
                names.setdefault(_bare(node.name), set()).add(place[0])
        terms: list[Term] = []
        region_names = set()
        for key, region in regions.items():
            name = _bare(region.name)
            if key == ROOT_REGION or ":" in name or not _proper(name):
                continue
            region_names.add(name)
            terms.append(Term(name, "region", f"region:{key}"))
        for name, keys in names.items():
            # A region of the same name is the better target (a town's
            # region holds its every map).
            if name in region_names or len(keys) > MAX_PLACES_PER_NAME or not _proper(name):
                continue
            # A name in a few places: the one with the most maps.
            best = max(keys, key=lambda k: (maps[k], k))
            terms.append(Term(name, "place", f"place:{best}"))
        self.matcher = Matcher(terms)

    def _place(self, path: str, node: Any) -> tuple[str, str, str]:
        """(place key, place name, region key) of a map."""
        region = named_region(self.regions, str(getattr(node, "region", "") or ""))
        name = str(getattr(node, "name", "") or "")
        if not _real_name(name):
            return path, _path_name(path), region
        # In no region, a name ties maps together only within one folder
        # (the overworld's maps are all "World", side by side; a "Cellar"
        # elsewhere is another place).
        if not region:
            return f"{posixpath.dirname(path)}|{name}", name, region
        return f"{region}|{name}", name, region

    def place(self, path: str) -> tuple[str, str, str]:
        if path in self.places:
            return self.places[path]
        return path, _path_name(path), ""

    def describe(self, paths: Iterable[str], targets: Iterable[str] = ()) -> tuple[dict, dict]:
        """``places`` (each path's place key, name and region) and
        ``regions`` (each of their regions and its named ancestors, with
        name and parent) for these paths, and for the places and regions
        that about links name (``place:KEY``, ``region:KEY``; a place by
        one of its maps)."""
        places, regions = {}, {}
        wanted = {p for p in paths if p}
        extra = []
        for target in targets:
            kind, _, key = target.partition(":")
            if kind == "place" and key in self.first:
                wanted.add(self.first[key])
            elif kind == "region" and key in self.regions:
                extra.append(key)
        for path in sorted(wanted):
            key, name, region = self.place(path)
            places[path] = {"key": key, "name": name, "region": region}
            extra.append(region)
        for region in extra:
            while region and region not in regions:
                parent = _parent_region(self.regions, region)
                regions[region] = {"name": self.regions[region].name, "parent": parent}
                region = parent
        return places, regions

    def ancestors(self, path: str) -> set[str]:
        """The place and regions a text read on this map is already linked
        to (read here): no about link to them."""
        key, _, region = self.place(path)
        found = {f"place:{key}"}
        while region and f"region:{region}" not in found:
            found.add(f"region:{region}")
            region = _parent_region(self.regions, region)
        return found


def atlas(graph: Any) -> Atlas:
    """The graph's Atlas, cached on the graph with its map count."""
    nodes = getattr(graph, "nodes", None) or {}
    cached = getattr(graph, "_mind_atlas", None)
    if cached is not None and cached[0] == len(nodes):
        return cached[1]
    root = getattr(graph, "map_root", None)
    regions = read_regions(Path(root) / "regions.reg") if root else {}
    built = Atlas(nodes, regions)
    try:
        graph._mind_atlas = (len(nodes), built)
    except AttributeError:
        pass
    return built


def _bare(name: str) -> str:
    """A name without its leading "The" (matched either way)."""
    name = " ".join(str(name).split())
    return name[4:] if name[:4].lower() == "the " else name


def _proper(name: str) -> bool:
    """A name worth matching: several words with at least one not a common
    word, or one capitalised word of MIN_WORD letters or more that is not a
    common word."""
    words = name.split()
    if not words or not name[0].isupper():
        return False
    if len(words) == 1:
        return len(name) >= MIN_WORD and name.lower() not in GENERIC
    return any(re.sub(r"'s$", "", w.lower()) not in GENERIC for w in words)


@dataclass(frozen=True)
class Term:
    text: str
    kind: str
    to: str
    # Matched in any case (a creature's or an item's name), else only as
    # written, and with a plural "s" or "es" (creatures).
    fold: bool = False
    plural: bool = False


class Matcher:
    """Finds terms in a text as whole words, the longest first."""

    def __init__(self, terms: Iterable[Term]):
        self.exact: dict[str, list[Term]] = {}
        self.folded: dict[str, list[Term]] = {}
        for term in terms:
            table = self.folded if term.fold else self.exact
            key = term.text.casefold() if term.fold else term.text
            if term not in table.setdefault(key, []):
                table[key].append(term)
        self.patterns = [self._pattern(self.exact, 0), self._pattern(self.folded, re.IGNORECASE)]

    def _pattern(self, table: dict[str, list[Term]], flags: int) -> re.Pattern | None:
        if not table:
            return None
        plural = any(t.plural for terms in table.values() for t in terms)
        # A name's words across any whitespace (a line break in a book).
        words = "|".join(r"\s+".join(re.escape(w) for w in text.split())
                         for text in sorted(table, key=len, reverse=True))
        suffix = "(?:e?s)?" if plural else ""
        return re.compile(rf"(?<![\w'])({words}){suffix}(?![\w])", flags)

    def find(self, text: str) -> list[tuple[Term, str]]:
        found = []
        for pattern, table, fold in ((self.patterns[0], self.exact, False),
                                     (self.patterns[1], self.folded, True)):
            if pattern is None:
                continue
            for match in pattern.finditer(text):
                word = " ".join(match.group(1).split())
                terms = table.get(word.casefold() if fold else word, ())
                plural = match.end() != match.end(1)
                for term in terms:
                    if not plural or term.plural:
                        found.append((term, word))
        return found


def her_terms(world: list[dict], leads: list[dict], quests: list[dict],
              lessons: list[dict], items: Iterable[tuple[str, str]] = ()) -> list[Term]:
    """The names she already has in mind, as terms: the NPCs she spoke to
    (proper names only), her quests, the creatures of her combat lessons,
    the items of her item leads and those she examined (``items``: the
    source key and name of each; a name of several words only, as "torch"
    or "gauntlets" in a text is seldom hers)."""
    terms = []
    # One link per NPC: to their most recently seen row (one per map she
    # met them on).
    newest: dict[str, dict] = {}
    for row in world:
        name = " ".join(str(row.get("name") or "").split())
        if row.get("kind") == "npc" and _proper(name):
            if name not in newest or (row.get("last_at") or 0) > (newest[name].get("last_at") or 0):
                newest[name] = row
    for name, row in newest.items():
        terms.append(Term(name, "npc", f"world:{row['id']}"))
    for quest in quests:
        raw = str(quest.get("name") or "")
        name = " ".join(raw.split())
        if _proper(name):
            terms.append(Term(name, "quest", f"quest:{raw}"))
    for lesson in lessons:
        kind = " ".join(str(lesson.get("kind") or "").split())
        words = kind.lower().split()
        # "rune of fire" is a spell, "fire ant" a creature: the last word
        # names what it is.
        if (len(kind) >= MIN_WORD + 1 and kind.lower() not in GENERIC and
                kind.lower() not in NOT_CREATURES and words[-1] not in NOT_CREATURES):
            terms.append(Term(kind, "creature", f"lesson:{kind}", fold=True, plural=True))
    for lead in leads:
        if lead.get("kind") != "item":
            continue
        subject = ARTICLE.sub("", " ".join(str(lead.get("subject") or "").split()))
        if len(subject) >= MIN_ITEM and subject.lower() not in GENERIC and not MONEY.search(subject):
            terms.append(Term(subject, "item", f"lead:{lead['id']}", fold=True))
    for key, raw in items:
        name = ARTICLE.sub("", " ".join(str(raw or "").split()))
        if len(name) >= MIN_ITEM and " " in name and not MONEY.search(name):
            terms.append(Term(name, "item", f"reading:{key}", fold=True))
    return terms


def about_links(atlas_: Atlas, world: list[dict], leads: list[dict],
                quests: list[dict], lessons: list[dict],
                items: Iterable[tuple[str, str]] = ()) -> list[dict]:
    """Each text's links to what it names: ``{"from", "to", "kind",
    "term"}``. ``from`` and ``to`` are ``world:ID``, ``lead:ID``,
    ``quest:NAME``, ``lesson:KIND``, ``reading:SOURCE_KEY``, ``place:KEY``
    or ``region:KEY``.

    World rows are matched on their name and full text, leads on their
    subject and detail, quests on their parts. No link to itself, to where
    it was read (its place and regions) or to the row its lead came
    from."""
    mine = Matcher(her_terms(world, leads, quests, lessons, items))
    # The row each lead came from: a lead is already linked to it (read
    # there), so that row's text naming the lead's item is no new link.
    lead_from = {f"lead:{lead['id']}": f"world:{lead['knowledge_id']}"
                 for lead in leads if lead.get("knowledge_id")}
    # An NPC's rows (one per map she met them on) by name: an NPC's own
    # lines are about them, not about their other rows.
    npc_name = {f"world:{row['id']}": " ".join(str(row.get("name") or "").split())
                for row in world if row.get("kind") == "npc"}
    sources = []
    for row in world:
        # An NPC's row is matched on its lines only (its name is itself).
        head = "" if row.get("kind") == "npc" else f"{row.get('name') or ''}\n"
        sources.append((f"world:{row['id']}", row.get("map") or "",
                        f"{head}{row.get('text') or ''}", ""))
    for lead in leads:
        source = f"world:{lead['knowledge_id']}" if lead.get("knowledge_id") else ""
        sources.append((f"lead:{lead['id']}", lead.get("map") or "",
                        f"{lead.get('subject') or ''}\n{lead.get('detail') or ''}", source))
    for quest in quests:
        parts = "\n".join(f"{p.get('name') or ''}\n{p.get('description') or ''}"
                          for p in quest.get("parts") or ())
        sources.append((f"quest:{quest.get('name') or ''}", "", parts, ""))
    links = []
    for origin, path, text, came_from in sources:
        skip = {origin, came_from} | (atlas_.ancestors(path) if path else set())
        seen: set[str] = set()
        for term, word in atlas_.matcher.find(text) + mine.find(text):
            if term.to in skip or term.to in seen or lead_from.get(term.to) in skip:
                continue
            if term.kind == "npc" and npc_name.get(origin) == npc_name.get(term.to):
                continue
            seen.add(term.to)
            links.append({"from": origin, "to": term.to, "kind": term.kind, "term": word})
    return links


def mind_links(graph: Any, world: list[dict], leads: list[dict],
               quests: list[dict], lessons: list[dict], here: str = "",
               paths: Iterable[str] = (),
               items: Iterable[tuple[str, str]] = (),
               about: list[dict] | None = None) -> dict[str, Any]:
    """``places``, ``regions`` and ``about`` for /api/knowledge; ``about``
    when it is already known for these texts."""
    found = atlas(graph)
    if about is None:
        about = about_links(found, world, leads, quests, lessons, items)
    places, regions = found.describe(
        [here, *paths, *(r.get("map") for r in world), *(lead.get("map") for lead in leads)],
        [link["to"] for link in about])
    return {"places": places, "regions": regions, "about": about}
