"""What hit her, and who was behind it.

The server's hit line names the object that struck (attack.c,
send_attack_msg): a creature's blow names the creature, but a spell names
its flame or bullet, a bow its arrow, a trap the trap and an illness the
disease, never the caster or the archer. The locked content tells these
apart (the struck object's archetype) and says which creatures of a map
carry which spells and missiles (navigation's ``MapNode.damage_sources``),
so a spell is traced to who can cast it there.

Only what she reads about her fights uses this (her lessons, failure
reviews and post-mortems), and that a sprung trap is no attacker. Her
outlook and her recall rules count every hit, whatever its source.
"""

from __future__ import annotations

import logging
import re
from functools import lru_cache
from typing import Any, Callable, Iterable, NamedTuple

from . import constants as c
from .observations import plain

log = logging.getLogger(__name__)

CREATURE, SPELL, MISSILE, TRAP, AILMENT = (
    "creature", "spell", "missile", "trap", "ailment")
_KIND_OF_TYPE = {
    # Bullets, bolts and cones, and the spells themselves.
    "2": SPELL, "12": SPELL, "88": SPELL, str(c.TYPE_SPELL): SPELL,
    str(c.TYPE_ARROW): MISSILE,
    # Runes and traps, on a square, a door or a container.
    "154": TRAP,
    str(c.TYPE_POISONING): AILMENT, str(c.TYPE_DISEASE): AILMENT,
    str(c.TYPE_SYMPTOM): AILMENT,
}
# A creature's ability (type 110) holds a spell number near her (sp) and one
# from afar (hp). What each harmful spell strikes under (classic
# spellist.h; an asteroid bursts into ice, a meteor into fire).
ABILITY_TYPE = "110"
SPELL_HITS = {
    0: ("fire",), 1: ("ice",), 7: ("asteroid", "ice"), 8: ("asteroid", "ice"),
    11: ("cause light wounds",), 13: ("magic bullet",),
    34: ("meteor", "fire"), 35: ("meteor", "fire"),
    37: ("magic bullet",), 38: ("magic bullet",), 39: ("destruction",),
    43: ("magic missile",), 46: ("frostbolt",), 47: ("firebolt",),
    48: ("lightning",), 49: ("lightning",), 50: ("negative energy bolt",),
    51: ("holy word",),
}
# At most this many creatures are named as a spell's possible casters.
MAX_CASTERS = 4
_ACTED = re.compile(r"^(?:(?P<missed>.+?) misses you\b|(?P<killed>.+?) killed .+? with )",
                    re.I)


class Source(NamedTuple):
    """What a hit's name is ("" when nothing authored has it), and for a
    spell or missile the creatures that may have sent it: those she saw in
    the fight, else every one of the map and the maps tiled to it."""
    what: str
    casters: tuple[str, ...] = ()


@lru_cache(maxsize=1)
def authored_kinds() -> dict[str, str]:
    """The kind of every name an effect, missile, trap or illness of the
    locked content strikes under; a monster's name is none of them."""
    try:
        # Not at import: the client imports this module without the content.
        try:
            from tools.world_content_audit import load_archetypes
        except ImportError:
            from world_content_audit import load_archetypes
        records = load_archetypes()
    except Exception as error:
        log.warning("damage sources unavailable: %s", error)
        return {}
    kinds: dict[str, str] = {}
    creatures = set()
    for arch, record in records.items():
        attrs = record.get("attrs", {})
        name = plain(str(attrs.get("name") or arch))
        if str(attrs.get("monster", "0")).strip() == "1":
            creatures.add(name)
        elif (kind := _KIND_OF_TYPE.get(str(attrs.get("type", "")).strip())):
            kinds.setdefault(name, kind)
    return {name: kind for name, kind in kinds.items() if name not in creatures}


def trap_names() -> frozenset[str]:
    """The folded names of the authored traps and runes."""
    return frozenset(name for name, kind in authored_kinds().items() if kind == TRAP)


def no_creature(name: str) -> bool:
    """Whether a hit's name is surely an effect, missile, trap or illness."""
    return plain(str(name)) in authored_kinds()


def present_names(messages: Iterable[Any]) -> set[str]:
    """The names server lines show acting near her: who missed her, and who
    killed someone "with" a spell (attack.c names the caster there)."""
    found = set()
    for entry in messages:
        match = _ACTED.match(str(entry[-1]).strip())
        if match:
            found.add(plain(match["missed"] or match["killed"]))
    return found


def ability_hits(sp: Any, hp: Any) -> set[str]:
    """The names an ability's spells strike under."""
    found: set[str] = set()
    for value in (sp, hp):
        try:
            found.update(SPELL_HITS.get(int(value or 0), ()))
        except (TypeError, ValueError):
            continue
    return found


def tracer(graph: Any, map_path: str, seen: Iterable[str] = ()
           ) -> Callable[[str], Source]:
    """What a hit's name is on ``map_path`` (Source); ``seen``: the names of
    the creatures she saw in the fight or that struck her themselves."""
    nodes = getattr(graph, "nodes", None) or {}
    floor = getattr(graph, "floor_maps", None)
    paths = floor(map_path) if callable(floor) else [map_path]
    is_monster = getattr(graph, "is_monster", None)
    present = {plain(str(name)) for name in seen}

    def trace(name: str) -> Source:
        name = plain(str(name))
        carriers: set[str] = set()
        for path in paths:
            carriers |= (getattr(nodes.get(path), "damage_sources", None) or
                         {}).get(name, set())
        what = authored_kinds().get(name, "")
        if not what and callable(is_monster) and is_monster(name):
            return Source(CREATURE)
        if not what and carriers:
            # A missile a map renamed.
            what = MISSILE
        if what not in (SPELL, MISSILE):
            return Source(what)
        casters = sorted(carriers & present or carriers)
        return Source(what, tuple(casters) if len(casters) <= MAX_CASTERS else ())

    return trace
