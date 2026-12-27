"""Home storage: the gear sets she keeps per build, bags of holding, and the
index of what her apartment chest holds.

She carries only her active set (worn gear, heals, recall, the identify
device, the mana crystal, quest items, keys and money); everything else
useful goes to her apartment chest (FarmCircuitTask._storable_items). The
chest's contents are not part of the dashboard state, and are sent only
while she has it open, so what she deposited and retrieved is kept in her
character memory (``GameState.apartment_storage``) and replaced by the
chest's real contents whenever she opens it.

Each stored piece of gear carries the build sets it belongs to
("melee:weapon", "caster:ring", ...), ranked per build by the gear scorer
(equipment.GearScorer), so a later build change can fetch the right set.
"""

from __future__ import annotations

import math
import re
import time
from collections.abc import Callable, Iterable
from typing import Any

from . import constants as c
from .model import Item

# The builds a set is kept for: GearScorer's styles (equipment.GEAR_STYLES).
# The client loads the index without the gear model (equipment.py needs
# the content tools), so that is imported only where sets are ranked.
BUILDS = ("melee", "caster", "bow")

# Bag of holding multipliers (content arch/artifacts.art: the artifact's
# weapon_speed). The server multiplies everything inside by it
# (server/object.c, sack_can_hold).
BAG_TITLES: dict[str, float] = {
    "minor": 0.85, "small": 0.75, "medium": 0.65, "": 0.55,
    "fine": 0.45, "great": 0.40, "greater": 0.35, "weightless": 0.30,
}
BAG_TITLE = re.compile(
    r"\bof (?:(minor|small|medium|fine|great|greater|weightless) )?holding\b", re.I)
# Examine of an identified container (types/player.c).
BAG_EXAMINE = re.compile(
    r"It decreases the weight of items inside by (\d+(?:\.\d+)?)%", re.I)
HOLD_ONLY = re.compile(r"It can hold only (.+?)(?: and its weight limit|\.)", re.I)
# What a container's name says it may hold, where examine has not.
NAMED_RACES = (
    ("key ring", "keys"), ("stone quiver", "sling stones"),
    ("bolt quiver", "crossbow bolts"), ("quiver", "arrows"),
    ("pouch", "gold and jewels"),
)

# She carries her best bag of holding only while what she carries would
# weigh more than this share of her limit without it (where
# GearScorer starts to score weight); a carried bag goes home again
# once that drops below BAG_SPARE, so it does not shuttle back and forth.
BAG_NEEDED = 0.50
BAG_SPARE = 0.40

# The index keeps at most this many entries. Her 225 kg chest alone held 591
# (2026-12-27); a cut one hides what she owns and how full it is.
INDEX_LIMIT = 4000

# What goes into a carried bag of holding: gems and ammunition. Never her
# coins (her wallet is read from the coins she carries) nor a heal or
# recall she must use at once.
BAG_FILL_TYPES = (c.TYPE_GEM, c.TYPE_JEWEL, c.TYPE_PEARL, c.TYPE_NUGGET,
                  c.TYPE_ARROW)
GEM_TYPES = (c.TYPE_GEM, c.TYPE_JEWEL, c.TYPE_PEARL, c.TYPE_NUGGET)


def bag_factor(item: Item) -> float | None:
    """A bag of holding's weight multiplier, from its examine or its
    "of ... holding" title; None for anything else."""
    if item.item_type != c.TYPE_CONTAINER:
        return None
    examined = item.extra.get("bag_factor")
    if isinstance(examined, (int, float)) and 0 < examined < 1:
        return float(examined)
    match = BAG_TITLE.search(item.name)
    if match is None:
        return None
    return BAG_TITLES[(match.group(1) or "").casefold()]


def read_bag_examine(item: Item, text: str) -> bool:
    """Keep what a container's examine says: its weight reduction and
    what it may hold. True when it said either."""
    found = False
    match = BAG_EXAMINE.search(text)
    if match is not None:
        item.extra["bag_factor"] = round(1.0 - float(match.group(1)) / 100.0, 4)
        found = True
    match = HOLD_ONLY.search(text)
    if match is not None:
        item.extra["bag_race"] = match.group(1).strip().casefold()
        found = True
    return found


def bag_race(item: Item) -> str:
    """What a container may hold ("" for anything)."""
    race = item.extra.get("bag_race")
    if isinstance(race, str):
        return race
    name = item.name.casefold()
    return next((race for word, race in NAMED_RACES if word in name), "")


def key_ring(item: Item) -> bool:
    """A container for keys (a key ring): never a key itself, so a "key" in
    its name protects nothing (tasks.InventoryPolicy.key_named)."""
    return item.item_type == c.TYPE_CONTAINER and bag_race(item) == "keys"


# An empty key ring's weight as the client shows it (key_ring.arc: 50 g).
# A container's weight includes what it holds, and a key adds 5 g, so a
# ring above this may hold a key.
EMPTY_KEY_RING_WEIGHT = 0.05


def spare_key_rings(items: Iterable[Item]) -> list[Item]:
    """Key rings she does not need: every empty plain one but the best.

    Keys she carries stay in her own inventory, and a closed ring's
    contents count for nothing (unlocks.py), so one ring is plenty. Live
    on 2026-12-17 she carried ten, all empty (0.05 each): "key" in their
    names had kept each one from every sale and store. Only plain rings at
    an empty ring's weight (EMPTY_KEY_RING_WEIGHT) go: one that may hold a
    key, a magical one and a key ring of holding (a bag, best_bag) never
    do, as the duplicate-container rule keeps them, and nor does an
    unidentified one, whose magic the client does not show yet. Of the
    empty ones the best quality stays.
    """
    rings = [item for item in items if key_ring(item) and
             bag_factor(item) is None and
             not item.flags & (c.ITEM_APPLIED | c.ITEM_UNPAID | c.ITEM_MAGICAL)]
    from .tasks import InventoryPolicy
    policy = InventoryPolicy()
    empty = [item for item in rings if policy.identified(item) and
             float(item.weight or 0) <= EMPTY_KEY_RING_WEIGHT + 1e-6]
    if len(empty) < 2:
        return []
    empty.sort(key=lambda item: (-int(item.quality or 0), item.tag))
    return empty[1:]


# What an ordinary empty bag weighs as the client shows it (arch
# items/container, kg). One above it holds something.
EMPTY_BAG_WEIGHTS = (("rucksack", 0.3), ("quiver", 0.25), ("sack", 0.25),
                     ("bag", 0.2), ("pouch", 0.05))


def empty_plain_bag(item: Item) -> bool:
    """An ordinary bag with nothing in it. Never a magical one, a bag of
    holding, a key ring, nor a sack she bought or placed (sack_stock)."""
    name = item.name.strip()
    if (item.item_type != c.TYPE_CONTAINER or item.flags & c.ITEM_MAGICAL or
            bag_factor(item) is not None or SHOP_SACK.match(name) or PLACED_SACK.match(name)):
        return False
    empty = next((weight for word, weight in EMPTY_BAG_WEIGHTS
                  if name.casefold().endswith(word)), None)
    return empty is not None and 0 < float(item.weight or 0) <= empty + 1e-6


def throwing_weapon(item: Item) -> bool:
    """A throwing dagger, star, axe or hammer (never an arrow, bolt or
    stone): no build of hers throws."""
    return (item.item_type == c.TYPE_ARROW and
            re.search(r"\bthrowing\b", item.name, re.I) is not None)


def holds(bag: Item, item: Item) -> bool:
    """Whether the bag takes this item, as far as its race shows."""
    race = bag_race(bag)
    if not race:
        return True
    if race == "gold and jewels":
        return item.item_type in GEM_TYPES
    if race == "keys":
        return item.item_type == c.TYPE_KEY
    name = item.name.casefold()
    return item.item_type == c.TYPE_ARROW and any(
        word in name for word in race.split() if len(word) > 3)


def best_bag(items: Iterable[Item]) -> Item | None:
    """The bag of holding with the lowest multiplier."""
    bags = [(factor, item.tag, item) for item in items
            if (factor := bag_factor(item)) is not None and
            not item.flags & (c.ITEM_UNPAID | c.ITEM_CURSED | c.ITEM_DAMNED)]
    return min(bags, key=lambda entry: entry[:2])[2] if bags else None


def bag_fill(item: Item) -> bool:
    """Whether a carried item belongs in her bag of holding."""
    return (item.item_type in BAG_FILL_TYPES and
            not item.flags & (c.ITEM_APPLIED | c.ITEM_UNPAID | c.ITEM_LOCKED))


def unbagged_weight(inventory: Iterable[Item]) -> float:
    """What she carries would weigh without her bags' reduction."""
    total = 0.0
    for item in inventory:
        weight = float(item.weight or 0) * max(1, int(item.quantity or 1))
        factor = bag_factor(item)
        total += weight / factor if factor else weight
    return total


def load_ratio(state: Any) -> float:
    limit = float((getattr(state, "stats", {}) or {}).get("weight_limit", 0) or 0)
    if limit <= 0:
        return 0.0
    return unbagged_weight(getattr(state, "inventory", ())) / limit


def bag_wanted(state: Any, *, carried: bool = False) -> bool:
    """Whether she should carry her best bag of holding: above BAG_NEEDED
    of her limit; one she carries stays until below BAG_SPARE."""
    return load_ratio(state) > (BAG_SPARE if carried else BAG_NEEDED)


# --- Build sets -----------------------------------------------------------

def slot_count(item_type: int) -> int:
    return 2 if item_type == c.TYPE_RING else 1


def slot_label(item_type: int) -> str:
    from .equipment import GEAR_LABELS
    return GEAR_LABELS.get(item_type, "gear").casefold()


def rank(scorer: Any, items: list[Item]) -> list[Item]:
    """Items best first, on one scale: the effective one when every item
    has examine data, else the fallback for all (GearScorer.compare)."""
    values = [scorer.value(item) for item in items]
    if not all(value is not None for value in values):
        values = [scorer.fallback(item) for item in items]
    order = sorted(zip(values, items),
                   key=lambda pair: (-pair[0], not pair[1].flags & c.ITEM_APPLIED,
                                     pair[1].tag))
    return [item for _, item in order]


def best_sets(items: Iterable[Item], scorer_for: Callable[[str], Any], *,
              usable: Callable[[Item], bool],
              builds: Iterable[str] = BUILDS) -> dict[str, dict[int, list[Item]]]:
    """Per build, per gear family, the best ``usable`` items she owns
    (one per slot; two rings), by that build's gear scorer."""
    from .equipment import GEAR_LABELS
    pool = [item for item in items
            if item.item_type in GEAR_LABELS and
            item.item_type != c.TYPE_LIGHT_APPLY and usable(item)]
    families: dict[int, list[Item]] = {}
    for item in pool:
        families.setdefault(item.item_type, []).append(item)
    sets: dict[str, dict[int, list[Item]]] = {}
    for build in builds:
        scorer = scorer_for(build)
        sets[build] = {
            item_type: rank(scorer, members)[:slot_count(item_type)]
            for item_type, members in families.items()}
    return sets


def set_labels(sets: dict[str, dict[int, list[Item]]]) -> dict[int, list[str]]:
    """Each item's places in the sets: "melee:weapon", "caster:ring"."""
    labels: dict[int, list[str]] = {}
    for build, families in sets.items():
        for item_type, members in families.items():
            for item in members:
                labels.setdefault(item.tag, []).append(f"{build}:{slot_label(item_type)}")
    return labels


def set_tags(sets: dict[str, dict[int, list[Item]]], build: str | None = None) -> set[int]:
    """The tags in one build's set, or in any build's."""
    return {item.tag for name, families in sets.items()
            if build is None or name == build
            for members in families.values() for item in members}


# --- The stored index -------------------------------------------------------

# Rows from before her apartment had more than one container in use
# carry no spot: they are all in the first chest.
LEGACY_SPOT = (1, 3)


def row_spot(row: dict) -> tuple[int, int]:
    """The apartment square of the container that holds a stored row."""
    spot = row.get("spot")
    return (spot[0], spot[1]) if spot else LEGACY_SPOT


def entry(item: Item, labels: Iterable[str] = (), *, identified: bool = True,
          spot: tuple[int, int] | None = None) -> dict:
    """One stored item as kept in her memory, with the square of the
    container it is in."""
    row = {
        "name": item.name, "type": int(item.item_type),
        "quantity": max(1, int(item.quantity or 1)),
        "weight": round(float(item.weight or 0), 4),
        "identified": bool(identified),
        "magical": bool(item.flags & c.ITEM_MAGICAL),
        "cursed": bool(item.flags & (c.ITEM_CURSED | c.ITEM_DAMNED)),
        "sets": sorted(set(labels)),
        "at": round(time.time(), 1),
        # Kept so a build change can score the stored piece (its name
        # scores with them where no examine is kept).
        "quality": int(item.quality or 0), "condition": int(item.condition or 0),
        # Gear above her level is stored for later, never a build's best yet.
        "required_level": int(item.required_level or 0),
    }
    factor = bag_factor(item)
    if factor is not None:
        row["bag_factor"] = factor
    if item.face:
        row["face"] = int(item.face)
    if spot is not None:
        row["spot"] = [int(spot[0]), int(spot[1])]
    return row


def _number(value: Any, default: float) -> float:
    """A finite number from memory, else ``default``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    value = float(value)
    return value if math.isfinite(value) else default


def valid_entry(value: Any) -> dict | None:
    """A stored row as loaded from memory, or None when malformed."""
    if (not isinstance(value, dict) or not isinstance(value.get("name"), str) or
            not isinstance(value.get("type"), int) or isinstance(value.get("type"), bool)):
        return None
    sets = value.get("sets", [])
    row = {
        "name": value["name"][:200], "type": value["type"],
        "quantity": max(1, min(1_000_000, int(_number(value.get("quantity", 1), 1.0)))),
        "weight": max(0.0, _number(value.get("weight", 0), 0.0)),
        "identified": bool(value.get("identified", True)),
        "magical": bool(value.get("magical", False)),
        "cursed": bool(value.get("cursed", False)),
        "sets": [str(label)[:40] for label in sets][:8] if isinstance(sets, list) else [],
        "at": _number(value.get("at", 0), 0.0),
    }
    for name in ("quality", "condition", "required_level"):
        number = value.get(name)
        if isinstance(number, int) and not isinstance(number, bool):
            row[name] = max(0, min(255, number))
    factor = _number(value.get("bag_factor"), 0.0)
    if 0 < factor < 1:
        row["bag_factor"] = factor
    face = value.get("face")
    if isinstance(face, int) and not isinstance(face, bool):
        row["face"] = face
    spot = value.get("spot")
    if (isinstance(spot, list) and len(spot) == 2 and
            all(isinstance(n, int) and not isinstance(n, bool) and 0 <= n < 256
                for n in spot)):
        row["spot"] = [spot[0], spot[1]]
    return row


def load_index(value: Any) -> list[dict]:
    rows = [row for row in map(valid_entry, value if isinstance(value, list) else ())
            if row is not None]
    return rows[-INDEX_LIMIT:]


def stored(state: Any) -> list[dict]:
    """What her chest holds, as far as she knows."""
    return list(getattr(state, "apartment_storage", None) or [])


def save(client: Any, rows: list[dict]) -> None:
    rows = rows[-INDEX_LIMIT:]
    setter = getattr(client, "set_apartment_storage", None)
    if setter is not None:
        setter(rows)
    else:
        client.state.apartment_storage = rows


def note_deposited(client: Any, rows: Iterable[dict]) -> None:
    added = list(rows)
    if added:
        save(client, stored(client.state) + added)


def note_retrieved(client: Any, items: Iterable[Item],
                   spot: tuple[int, int] | None = None) -> None:
    rows = stored(client.state)
    changed = False
    for item in items:
        # Rows of the container it came out of first.
        order = sorted(range(len(rows)),
                       key=lambda i: spot is not None and row_spot(rows[i]) != spot)
        index = next((i for i in order
                      if rows[i]["type"] == item.item_type and
                      rows[i]["name"] == item.name), None)
        if index is None:
            # Identify-all renamed it: any unknown row of its type.
            index = next((i for i in order
                          if rows[i]["type"] == item.item_type and
                          not rows[i]["identified"]), None)
        if index is not None:
            rows.pop(index)
            changed = True
    if changed:
        save(client, rows)


# What a sack holds, by item type (sack_kind): the name she gives it.
SACK_KIND_TYPES: dict[str, tuple[int, ...]] = {
    "weapons": (c.TYPE_WEAPON, c.TYPE_BOW, c.TYPE_ARROW),
    "armour": (c.TYPE_ARMOUR, c.TYPE_SHIELD, c.TYPE_HELMET, c.TYPE_BOOTS,
               c.TYPE_GLOVES, c.TYPE_BRACERS, c.TYPE_GIRDLE, c.TYPE_CLOAK),
    "jewellery": (c.TYPE_RING, c.TYPE_AMULET),
    "wands": (c.TYPE_WAND, c.TYPE_ROD),
    "valuables": GEM_TYPES,
}
# A sack's capacity (arch sack: container 75000 g).
SACK_CAPACITY = 75.0
# A sack as the server names it: the arch's material comes first for an
# identified one (server item.c object_get_material: "linen sack").
SHOP_SACK = re.compile(r"^(?:linen )?sacks?$", re.I)
# A sack she named and placed (sack_name): its container is looked up by
# that exact name, never as part of a longer one ("armour sack 1" is in
# "armour sack 11").
PLACED_SACK = re.compile(r"^[a-z]+ sack \d+$", re.I)


def sack_name(kind: str, number: int) -> str:
    """What she calls the ``number``th sack of ``kind`` (/rename)."""
    return f"{kind} sack {number}"


def sack_stock(inventory: Iterable[Item]) -> list[Item]:
    """The sacks she carries to place: bought, or named but never set down
    (a drop that did not happen), paid and not open. Sacks do not stack
    (sack.arc), so each is one item."""
    return [item for item in inventory
            if item.item_type == c.TYPE_CONTAINER and
            (SHOP_SACK.match(item.name.strip()) or PLACED_SACK.match(item.name.strip())) and
            not item.flags & (c.ITEM_UNPAID | c.ITEM_APPLIED)]


def sack_kind(item: Item, identified: bool = True) -> str:
    """The kind of sack ``item`` goes in: unknown items together, else by
    type, else "other"."""
    if not identified:
        return "unknown"
    return next((kind for kind, types in SACK_KIND_TYPES.items()
                 if item.item_type in types), "other")


def valid_sack(value: Any) -> dict | None:
    """A placed sack from memory, or None."""
    if not isinstance(value, dict):
        return None
    spot, name, kind = value.get("spot"), value.get("name"), value.get("kind")
    if (isinstance(spot, list) and len(spot) == 2 and
            all(isinstance(v, int) and not isinstance(v, bool) for v in spot) and
            isinstance(name, str) and name and isinstance(kind, str) and kind):
        return {"spot": [spot[0], spot[1]], "name": name, "kind": kind}
    return None


def stored_weight(state: Any) -> float:
    """What her index says her apartment holds, in kg."""
    return sum(_number(row.get("weight"), 0.0) * max(1, int(_number(row.get("quantity"), 1)))
               for row in stored(state))


def stored_bags(state: Any) -> list[dict]:
    return sorted((row for row in stored(state)
                   if row.get("bag_factor") and not row.get("cursed")),
                  key=lambda row: row["bag_factor"])


def stored_unidentified(state: Any, types: Iterable[int]) -> list[dict]:
    wanted = set(types)
    return [row for row in stored(state)
            if not row["identified"] and row["type"] in wanted]


def no_labels(client: Any, items: list[Item]) -> dict[int, list[str]]:
    """For chest visits outside the farm circuit (the dashboard, the CLI,
    the mana crystal's recovery): rows without set labels, which the
    circuit's next visit adds back."""
    return {}


def plain_indexer() -> "ChestIndexer":
    from .tasks import InventoryPolicy
    return ChestIndexer(no_labels, InventoryPolicy().identified)


class ChestIndexer:
    """Keeps the index current through one chest visit.

    Each tick (``observe``) it notes the items a deposit moved in and a
    retrieval took out, and, while the chest's contents are known (open),
    replaces the index with those contents, labelled with their sets. The
    labels are recomputed only when the contents change.
    """

    def __init__(self, labeler: Callable[[Any, list[Item]], dict[int, list[str]]],
                 identified: Callable[[Item], bool],
                 spot: tuple[int, int] | None = None):
        self.labeler = labeler
        self.identified = identified
        # The square of the container this visit uses: its rows are the
        # ones replaced, the other containers' rows are kept. None: the
        # square she stands on (a dashboard or CLI visit opens the chest
        # underfoot, wherever she is).
        self.spot = (int(spot[0]), int(spot[1])) if spot is not None else None
        self._signature: tuple | None = None
        self._deposits: dict[int, Item] = {}
        self._retrievals: dict[int, Item] = {}

    def _spot(self, state: Any) -> tuple[int, int]:
        if self.spot is not None:
            return self.spot
        where = getattr(state, "map", None)
        return (int(getattr(where, "world_x", 0) or 0),
                int(getattr(where, "world_y", 0) or 0))

    def deposit_sent(self, item: Item) -> None:
        self._deposits.setdefault(item.tag, item)

    def retrieval_sent(self, item: Item) -> None:
        self._retrievals.setdefault(item.tag, item)

    def observe(self, client: Any, container: Item) -> None:
        state = client.state
        if "/apartments/" not in str(getattr(getattr(state, "map", None), "path", "") or ""):
            # Only her apartment's chest is indexed (a dashboard deposit
            # may name any container).
            return
        carried = {item.tag for item in state.inventory}
        spot = self._spot(state)
        contents = state.inventories.get(container.tag)
        if contents is not None:
            items = [item for tag in contents
                     if (item := state.items.get(tag)) is not None]
            signature = tuple(sorted((item.tag, item.name, item.quantity) for item in items))
            if signature != self._signature:
                self._signature = signature
                labels = self.labeler(client, items)
                others = [row for row in stored(state) if row_spot(row) != spot]
                save(client, others + [
                    entry(item, labels.get(item.tag, ()),
                          identified=self.identified(item), spot=spot)
                    for item in items])
                self._log(client, f"{len(items)} item(s) in the chest at "
                          f"{spot[0]},{spot[1]}")
            # The contents are the truth: nothing to count by hand.
            self._deposits.clear()
            self._retrievals.clear()
            return
        moved_in = [item for tag, item in self._deposits.items() if tag not in carried]
        if moved_in:
            labels = self.labeler(client, moved_in)
            note_deposited(client, [entry(item, labels.get(item.tag, ()),
                                          identified=self.identified(item),
                                          spot=spot)
                                    for item in moved_in])
            for item in moved_in:
                self._deposits.pop(item.tag, None)
            self._log(client, "stored " + ", ".join(item.name for item in moved_in[:5]))
        taken = [item for tag, item in self._retrievals.items() if tag in carried]
        if taken:
            note_retrieved(client, taken, spot)
            for item in taken:
                self._retrievals.pop(item.tag, None)
            self._log(client, "took " + ", ".join(item.name for item in taken[:5]))

    @staticmethod
    def _log(client: Any, detail: str) -> None:
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("apartment-index", detail)
