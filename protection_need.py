"""What each protection is worth to her: the damage it would have saved.

Her fights are added up by damage type (note_fight), as the server's hit
line gives them: what got through less the change her armour made ("18 (-27)
slash damage" was 45). A protection is worth the share of the damage still getting
through that it would stop, so one against a type nobody uses on her is
worth nothing, and one against a type she is nearly immune to little.

Reflection turns spells or missiles in flight back, never a cone
(projectile.c, cone.c), so it is worth the share of those.
"""

from __future__ import annotations

import math
from typing import Any, Iterable, Mapping

from . import constants as c, damage_sources, self_improvement
from .observations import plain

# Points on equipment.GearScorer's scale (an armour class 20, a hit point 1)
# for each percent of her damage saved. An armour piece as good against all
# four physical types keeps about the 8 a percent it always had.
POINTS_PER_PERCENT = 56.0
REFLECT_SPELLS, REFLECT_MISSILES = "reflect spells", "reflect missiles"
REFLECTIONS = frozenset((REFLECT_SPELLS, REFLECT_MISSILES))
# The chance a projectile of level 60 to 80 is turned back: 90% less a tenth
# of its level (projectile3d.c).
REFLECT_CHANCE = 0.83
# The spells that fly, by the name they strike under.
FLYING_SPELLS = frozenset((
    "magic bullet", "magic missile", "cause light wounds", "firebolt",
    "frostbolt", "lightning", "negative energy bolt", "meteor", "asteroid"))
# What she starts from, weighed as this much damage: a week of her hits in
# December 2026 and what creatures of level 55 to 115 are authored to deal.
PRIOR_DAMAGE = 30_000.0
PRIOR = {
    "cleave": 38, "slash": 31, "fire": 25, "cold": 15, "weapon_magic": 14,
    "drain": 12, "pierce": 12, "impact": 7, "poison": 3, "acid": 1,
    "electricity": 1, "chaos": 0.5, REFLECT_SPELLS: 7, REFLECT_MISSILES: 3}
# Older fights fade once this much damage is counted, about a week of play.
DAMAGE_KEPT = 150_000.0
KINDS = frozenset(c.ATTACK_NAMES) | REFLECTIONS


def load(value: Any) -> dict[str, float]:
    """The damage by type kept in her memory, malformed entries dropped."""
    return {kind: float(amount) for kind, amount in
            (value.items() if isinstance(value, Mapping) else ())
            if kind in KINDS and isinstance(amount, (int, float)) and
            not isinstance(amount, bool) and math.isfinite(amount) and amount > 0}


def _reflects(client: Any) -> set[str]:
    """The reflections she wears. Few names show one: a titled amulet's or a
    shield's is known from examining it."""
    from .equipment import item_effective_stats, parse_description
    found: set[str] = set()
    for item in getattr(client.state, "inventory", ()):
        if item.flags & c.ITEM_APPLIED:
            for stats in (item_effective_stats(client, item), parse_description(item.name)):
                found.update(stats.specials if stats is not None else ())
    return found & REFLECTIONS


def note_fight(client: Any, messages: Iterable[Any], now: float, seconds: float) -> None:
    """Add the hits of the last ``seconds`` before ``now`` to her count, each
    once: a fight's time overlaps the next one's by a few seconds."""
    seen: dict[str, float] = {}
    counted = getattr(client, "damage_counted_to", 0.0)
    worn = _reflects(client)
    for entry in messages:
        if (not now - seconds <= float(entry[0]) <= now + 1.0 or
                float(entry[0]) <= counted or
                not self_improvement.from_server(entry)):
            continue
        match = self_improvement._HIT.match(str(entry[-1]).strip())
        kind = (match["type"] or "").casefold().replace(" ", "_") if match else ""
        if kind not in c.ATTACK_NAMES:
            continue
        client.damage_counted_to = max(
            getattr(client, "damage_counted_to", 0.0), float(entry[0]))
        amount = max(0.0, float(match["amount"]) - float(match["cut"] or 0))
        seen[kind] = seen.get(kind, 0.0) + amount
        name = plain(match["who"])
        flying = (REFLECT_SPELLS if name in FLYING_SPELLS else
                  REFLECT_MISSILES if damage_sources.authored_kinds().get(name) ==
                  damage_sources.MISSILE else "")
        if flying:
            # What still hits her while she reflects is the rest of it.
            seen[flying] = seen.get(flying, 0.0) + float(match["amount"]) / (
                1.0 - REFLECT_CHANCE if flying in worn else 1.0)
    if not seen:
        return
    kept = load(getattr(client.state, "damage_seen", None))
    for kind, amount in seen.items():
        kept[kind] = kept.get(kind, 0.0) + amount
    total = sum(kept.get(kind, 0.0) for kind in c.ATTACK_NAMES)
    if total > DAMAGE_KEPT:
        kept = {kind: amount * DAMAGE_KEPT / total for kind, amount in kept.items()}
    setter = getattr(client, "set_damage_seen", None)
    if setter is not None:
        setter(kept)
    else:
        client.state.damage_seen = kept


def points(client: Any) -> dict[str, float]:
    """What a percent of each protection, and each reflection as a whole, is
    worth to her now, on GearScorer's scale; whole points and halves, so a
    single fight does not turn a choice round. "-cold" is what a percent
    less than nothing costs: the server takes it off after all the rest is
    combined (living.c), so her other pieces do not soften it."""
    state = client.state
    seen = load(getattr(state, "damage_seen", None))
    prior = PRIOR_DAMAGE / sum(PRIOR.get(kind, 0) for kind in c.ATTACK_NAMES)
    protections = getattr(state, "protections", None) or {}
    through, bare = {}, {}
    for index, kind in enumerate(c.ATTACK_NAMES):
        left = 1.0 - min(100, int(protections.get(index, 0) or 0)) / 100.0
        bare[f"-{kind}"] = seen.get(kind, 0.0) + PRIOR.get(kind, 0) * prior
        through[kind] = bare[f"-{kind}"] * left
    total = sum(through.values())
    if total <= 0:
        return {}
    for kind in (REFLECT_SPELLS, REFLECT_MISSILES):
        through[kind] = (seen.get(kind, 0.0) + PRIOR[kind] * prior) * REFLECT_CHANCE * 100
    return {kind: round(2 * POINTS_PER_PERCENT * amount / total) / 2
            for kind, amount in (*through.items(), *bare.items())}


def worth(values: Mapping[str, float], protections: Iterable[tuple[str, float]],
          specials: Iterable[str] = (), *,
          off: Iterable[tuple[str, float]] = ()) -> float:
    """What protections (as shown: "weapon magic", percent) and reflections
    are worth by ``values`` (points).

    ``off``: the protections of the worn piece this one is, or would
    replace, valued as if they were off. Her protections, which points()
    takes off, include them: two pieces about as good would otherwise each
    look better while the other is worn, and swap for ever."""
    without: dict[str, float] = {}
    for name, percent in off:
        if percent > 0:
            kind = _kind(name)
            without[kind] = without.get(kind, 1.0) * max(0.01, 1.0 - percent / 100.0)
    return (sum(values.get(_kind(name), 0.0) * percent / without.get(_kind(name), 1.0)
                if percent > 0 else values.get(f"-{_kind(name)}", 0.0) * percent
                for name, percent in protections) +
            sum(values.get(name, 0.0) for name in specials))


def _kind(name: str) -> str:
    return name.strip().casefold().replace(" ", "_")
