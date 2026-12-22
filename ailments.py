"""Her ailments: telling diseases, poison and the rest apart, what each costs
her and what cures it (COMBAT.md, "Ailments").

The server names every status effect on her in its PLAYER_STATUS packet, by a
stable key: ``disease:<archetype>``, ``poison:<n>``, ``effect:<n>`` (named
after its force: confusion, blindness, slowness, depletion) and
``condition:paralysis``. That packet is the authority; her messages stand in
only until the first one arrives.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import logging
import re
import time
from typing import Any, Iterable

from . import constants as c
from .observations import plain
from .protocol import Cursor, ProtocolError

log = logging.getLogger(__name__)

DISEASE = "disease"
POISON = "poison"
CONFUSION = "confusion"
# Forces that wear off on their own and that nothing she can buy cures.
PASSING = frozenset({"blindness", "slowness", "paralysis"})

# PLAYER_STATUS operations (protocol/schema/game-commands.json).
SNAPSHOT, UPSERT, REMOVE = 0, 1, 2
MAX_STATUSES = 48


@dataclass(frozen=True)
class Status:
    """One status effect the server reports on her."""

    key: str
    name: str
    # Seconds left when it was sent; negative when it does not run out.
    seconds: int = -1
    seen_at: float = 0.0

    @property
    def kind(self) -> str:
        prefix = self.key.partition(":")[0]
        if prefix in (DISEASE, POISON):
            return prefix
        name = plain(self.name)
        return name if name == CONFUSION or name in PASSING else ""

    def seconds_left(self, now: float) -> float:
        """Seconds until it wears off; infinite when it does not."""
        if self.seconds < 0:
            return float("inf")
        return max(0.0, self.seconds - (now - self.seen_at))


def read_statuses(cur: Cursor, current: dict[str, Status], now: float
                  ) -> dict[str, Status]:
    """Her status effects after one PLAYER_STATUS packet."""
    def entry() -> Status:
        key = cur.cstring()
        cur.u16()  # face
        name = cur.cstring()
        cur.cstring()  # tooltip
        return Status(key, name, cur.i32(), now)

    operation = cur.u8()
    if operation == SNAPSHOT:
        count = cur.u16()
        if count > MAX_STATUSES:
            raise ProtocolError(f"{count} player statuses")
        found = {status.key: status for status in
                 (entry() for _ in range(count))}
    elif operation == UPSERT:
        status = entry()
        found = {**current, status.key: status}
    elif operation == REMOVE:
        gone = cur.cstring()
        found = {key: status for key, status in current.items() if key != gone}
    else:
        raise ProtocolError(f"unknown player status operation {operation}")
    if cur.remaining:
        raise ProtocolError("trailing player status bytes")
    return found


def active(state: Any, kind: str = "") -> list[Status]:
    """Her ailments (of ``kind``) that have not run out."""
    now = time.time()
    return [status for status in getattr(state, "statuses", {}).values()
            if status.kind and (not kind or status.kind == kind) and
            status.seconds_left(now) > 0]


# What the server says once an ailment is gone (disease.c, spell_effect.c),
# when she casts the cure, drinks it or a priest does it.
CURED = {
    DISEASE: ("you are healed from disease", "you are not diseased"),
    POISON: ("your body feels cleansed", "you are not poisoned"),
    CONFUSION: ("your mind feels clearer", "you are not confused"),
}


def cured_text(kind: str, texts: Iterable[str]) -> bool:
    """Whether a message says her ``kind`` ailment is gone."""
    return any(marker in text.casefold() for text in texts
               for marker in CURED[kind])


@lru_cache(maxsize=1)
def disease_costs() -> dict[str, str]:
    """What each authored disease (type 158) takes from her, by its folded
    name: "food", "mana", "stats" or "health", several joined with "+"; ""
    for one that takes next to nothing (a single point of damage every minute
    or two). Loaded once; empty without content."""
    try:
        # Not at import: the client imports this module without the content.
        try:
            from tools.world_content_audit import load_archetypes
        except ImportError:
            from world_content_audit import load_archetypes
        records = load_archetypes()
    except Exception as error:  # content missing: every disease costs her
        log.warning("disease costs unavailable: %s", error)
        return {}
    costs = {}
    for arch, record in records.items():
        attrs = record.get("attrs", {})

        def value(name: str) -> int:
            try:
                return int(float(str(attrs.get(name, 0) or 0)))
            except ValueError:
                return 0

        if value("type") != c.TYPE_DISEASE:
            continue
        # A negative damage is a share of her maximum health.
        parts = [label for label, taken in (
            ("food", value("last_eat") > 0),
            ("mana", value("maxsp") != 0),
            ("stats", any(value(stat) < 0 for stat in
                          ("str", "dex", "con", "int", "pow"))),
            ("health", value("dam") < 0 or value("dam") > 2)) if taken]
        for name in (attrs.get("name") or arch, attrs.get("name_pl")):
            if name:
                costs[plain(str(name))] = "+".join(parts)
    return costs


def disease_cost(name: str, food_obsolete: bool = False) -> str:
    """What the disease ``name`` costs her; "unknown" for one the content
    does not name, which counts as a cost. Lost food is no cost where food
    never drains (hunger.food_obsolete)."""
    cost = disease_costs().get(plain(name), "unknown")
    if food_obsolete:
        cost = "+".join(part for part in cost.split("+") if part != "food")
    return cost


_HIT = re.compile(r"^(?P<who>.+?) hit you for \d+\b", re.I)


def disease_in_text(text: str) -> str:
    """The authored disease whose symptom this line is ("tapeworms hit you
    for 1 (0) internal damage."), or ""."""
    match = _HIT.match(text.strip())
    name = plain(match.group("who")) if match else ""
    return name if name in disease_costs() else ""
