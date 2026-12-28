"""Combat builds: how she fights a spot, and which build she fields there.

A build is one way to fight: her melee weapon, an area spell, a
single-target spell, or a launcher. Each has requirements she must meet to
field it (a known spell her Wizardry can cast, a launcher with ammunition
and its archery skill, a weapon and its school), a combat routine the farm
already has (FarmTask: the melee fight, the Wizardry spell kite, the
launcher pull), the gear scorer's style for its set (equipment.GearScorer,
storage.BUILDS) and the analyzer's encounter style that rates a spot for it
(tools v3.11.0 ``--combat-style``).

The build for a spot is the operator's choice for that spot or for every
spot (the dashboard, kept in her character memory), or on "auto" the
safest build she can field there by the encounter model's rating of each
build's own profile (farm_analyzer.build_profile,
FarmAnalyzer.style_ratings), ranked by XP, with a hold against near ties.
Fielding a caster build is not training: the farm casts its spell while
it is fielded, and the circuit's training plan is unchanged. A build she
cannot field leaves a gap: the next build she can field is used, the gap
is shown, and the farm circuit runs a "get this build" errand where a
known spell seller can fix it (navigation.LearnSpellTask).

Pure functions of her state, so the circuit, the analyzer and the dashboard
agree.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from . import constants as c

# Choices the operator can make per spot or for every spot.
AUTO = "auto"
# Where a choice for every spot is kept (GameState.build_choices).
EVERY_SPOT = "*"


@dataclass(frozen=True)
class Build:
    name: str
    label: str
    # The gear scorer's style (equipment.GEAR_STYLES) for its set.
    gear_style: str
    # The analyzer's encounter style (--combat-style) for its ratings.
    encounter_style: str
    # The FarmTask routine it fights with (for the dashboard).
    routine: str


BUILDS: dict[str, Build] = {
    "melee": Build("melee", "Melee", "melee", "melee",
                   "melee fight with her weapon"),
    "aoe": Build("aoe", "AoE caster", "caster", "aoe-kite",
                 "area spell kite (Wizardry)"),
    "single": Build("single", "Single-target caster", "caster", "ranged-kite",
                    "single-target spell kite (Wizardry)"),
    "bow": Build("bow", "Bow", "bow", "melee",
                 "launcher pull, then her weapon"),
}
BUILD_NAMES = tuple(BUILDS)
CHOICES = (AUTO, *BUILD_NAMES)
# The most spots with their own choice kept in her memory.
MAX_BUILD_CHOICES = 200

# Spells that strike several monsters at once (cones and swarms), first
# the ones to learn first: the owner's first target is Firestorm from
# Dunowen (Wizardry 15).
AREA_SPELLS = ("firestorm", "icestorm", "bullet storm", "bullet swarm",
               "meteor swarm", "frost nova")
# Damage spells that strike one monster.
SINGLE_SPELLS = ("magic bullet", "firebolt", "frostbolt", "lightning",
                 "forked lightning", "meteor", "asteroid", "magic missile",
                 "cause light wounds")
# A launcher's archery skill by the word in its name.
LAUNCHER_SKILLS = (("crossbow", "crossbow archery"), ("sling", "sling archery"),
                   ("bow", "bow archery"))
# Ammunition a launcher fires, by the same word.
AMMO_WORDS = {"crossbow archery": ("bolt",), "sling archery": ("stone", "pebble"),
              "bow archery": ("arrow",)}
# The bow build needs at least this much ammunition.
MIN_AMMO = 20
# The melee weapon schools (farm_analyzer.WEAPON_SCHOOLS).
WEAPON_SKILLS = ("slash weapons", "impact weapons", "pierce weapons", "cleave weapons")
_BAD = c.ITEM_UNPAID | c.ITEM_CURSED | c.ITEM_DAMNED


def skill_level(state: Any, name: str) -> int:
    levels = [int(item.extra.get("level", 0) or 0) for item in state.inventory
              if item.item_type == c.TYPE_SKILL and item.name.casefold() == name]
    return max(levels, default=0)


def known_spells(state: Any) -> set[str]:
    return {item.name.casefold() for item in state.inventory
            if item.item_type == c.TYPE_SPELL}


def castable(state: Any, names: Iterable[str],
             spell_levels: Mapping[str, int]) -> str:
    """The first of ``names`` she knows and her Wizardry can cast (the
    server refuses a spell above her Wizardry level, object_apply_item),
    or ""."""
    known = known_spells(state)
    wizardry = skill_level(state, "wizardry spells")
    return next((name for name in names if name in known and
                 wizardry >= int(spell_levels.get(name, 1) or 1)), "")


def launcher(state: Any) -> tuple[Any, str, int] | None:
    """Her best launcher, its archery skill and the ammunition she carries
    for it, or None."""
    best = None
    for item in state.inventory:
        if item.item_type != c.TYPE_BOW or item.flags & _BAD:
            continue
        name = item.name.casefold()
        skill = next((skill for word, skill in LAUNCHER_SKILLS if word in name), "")
        if not skill:
            continue
        ammo = sum(max(1, int(arrow.quantity or 1)) for arrow in state.inventory
                   if arrow.item_type == c.TYPE_ARROW and not arrow.flags & _BAD and
                   any(word in arrow.name.casefold() for word in AMMO_WORDS[skill]))
        entry = (item, skill, ammo)
        if best is None or (skill_level(state, skill), ammo) > (
                skill_level(state, best[1]), best[2]):
            best = entry
    return best


# Bow training (docs/AUTOPLAY.md, "Bow training"; owner decision,
# 2026-12-27): on an ordinary farm she makes whole kills with a short bow,
# for the experience, until this bow archery level.
BOW_TRAINING_SKILL = "bow archery"
BOW_TRAINING_UNTIL = 40
# The arrows she carries for it, from her chest and the shop. At archery 2 a
# kill takes about a hundred.
BOW_TRAINING_ARROWS = 200
# Smaller stacks stay in the chest: each one readied costs time in a fight.
BOW_TRAINING_STACK = 10
# Arrows of (greater) returning fly back to her, hit or miss, and break one
# time in 50 (100). From this many in one stack she shoots them first: with
# one in the air the stack must not run out, or it would need readying again.
RETURNING_LEAST = 3
_RETURNING = re.compile(r"\bof (?:greater )?returning\b", re.I)
_SHORT_BOW = re.compile(r"\bshort bow\b", re.I)


def _plus(item: Any) -> int:
    found = re.search(r"\+(\d{1,3})\b", item.name)
    return int(found.group(1)) if found else 0


def _usable(item: Any) -> bool:
    # A quality of 255 is an unidentified item's (InventoryPolicy.identified).
    return not item.flags & _BAD and item.quality != 255


def bow_rank(item: Any) -> tuple[int, int]:
    return _plus(item), item.condition


def training_bow(items: Iterable[Any], level: int) -> Any | None:
    """The best short bow of ``items`` to train with at this bow archery
    ``level``: identified, paid for, neither cursed nor damned, and one the
    server lets her ready (its level against her archery's)."""
    return max((item for item in items
                if item.item_type == c.TYPE_BOW and _SHORT_BOW.search(item.name) and
                _usable(item) and item.required_level <= level),
               # Of equals the one she carries: a chest's stand-in has a
               # negative tag (FarmCircuitTask._stored_gear).
               key=lambda item: (*bow_rank(item), item.tag > 0, -item.tag),
               default=None)


def returning(item: Any) -> bool:
    """Whether she shoots these first: arrows of returning, enough of them
    in the stack (RETURNING_LEAST), or readied already."""
    return bool(_RETURNING.search(item.name)) and (
        item.quantity >= RETURNING_LEAST or bool(item.flags & c.ITEM_APPLIED))


def training_arrows(items: Iterable[Any], level: int) -> list[Any]:
    """The stacks of ``items`` a short bow fires, usable as the bow must
    be: those that return first, then the readied one, then the largest."""
    return sorted((item for item in items
                   if item.item_type == c.TYPE_ARROW and _usable(item) and
                   item.required_level <= level and
                   any(word in item.name.casefold()
                       for word in AMMO_WORDS[BOW_TRAINING_SKILL])),
                  key=lambda item: (not returning(item), not item.flags & c.ITEM_APPLIED,
                                    -max(1, item.quantity), item.tag))


def arrow_count(items: Iterable[Any]) -> int:
    return sum(max(1, item.quantity) for item in items)


def stored_arrows(items: Iterable[Any], level: int) -> list[Any]:
    """The stacks of a chest's ``items`` worth carrying to train with."""
    return [item for item in training_arrows(items, level)
            if item.quantity >= BOW_TRAINING_STACK or returning(item)]


def training_level(state: Any) -> int:
    """Her bow archery level while bow training goes on, else 0 (no such
    skill, or BOW_TRAINING_UNTIL reached)."""
    level = skill_level(state, BOW_TRAINING_SKILL)
    return level if level < BOW_TRAINING_UNTIL else 0


def skill_experience(state: Any, name: str = BOW_TRAINING_SKILL) -> int:
    return max((int(item.extra.get("experience", 0) or 0) for item in state.inventory
                if item.item_type == c.TYPE_SKILL and item.name.casefold() == name),
               default=0)


def training_kit(state: Any, least: int = MIN_AMMO) -> tuple[Any, list[Any]] | None:
    """The short bow and arrow stacks she carries to train with, or None:
    training is over, no usable bow, or fewer than ``least`` arrows (one
    does for a kill under way: what hit is in the target until it dies)."""
    level = training_level(state)
    if not level:
        return None
    bow = training_bow(state.inventory, level)
    arrows = training_arrows(state.inventory, level)
    if bow is None or arrow_count(arrows) < least:
        return None
    return bow, arrows


def training_tags(state: Any) -> set[int]:
    """The tags of the kit she carries (training_kit), or none: the bow,
    and stacks up to BOW_TRAINING_ARROWS arrows. Looted ones beyond them go
    home as before."""
    kit = training_kit(state)
    return set() if kit is None else {kit[0].tag, *carried_arrows(kit[1])}


def carried_arrows(stacks: Iterable[Any]) -> set[int]:
    """The tags of the first of these stacks, up to BOW_TRAINING_ARROWS."""
    tags: set[int] = set()
    arrows = 0
    for item in stacks:
        if arrows >= BOW_TRAINING_ARROWS:
            break
        tags.add(item.tag)
        arrows += max(1, item.quantity)
    return tags


def gaps(name: str, state: Any, spell_levels: Mapping[str, int]) -> list[str]:
    """Why she cannot field a build now ([] when she can)."""
    if name == "melee":
        school = max(WEAPON_SKILLS, key=lambda skill: skill_level(state, skill))
        weapon = any(item.item_type == c.TYPE_WEAPON and not item.flags & _BAD
                     for item in state.inventory)
        missing = []
        if skill_level(state, school) < 1:
            missing.append("no melee weapon skill")
        if not weapon:
            missing.append("no melee weapon")
        return missing
    if name in ("aoe", "single"):
        names = AREA_SPELLS if name == "aoe" else SINGLE_SPELLS
        if castable(state, names, spell_levels):
            return []
        wizardry = skill_level(state, "wizardry spells")
        known = sorted(known_spells(state) & set(names))
        text = (f"no {'area' if name == 'aoe' else 'single-target'} spell she can cast "
                f"(Wizardry {wizardry}" +
                (f"; {', '.join(known)} needs more" if known else "") + ")")
        devices = sorted({item.name for item in state.inventory
                          if item.item_type in (c.TYPE_WAND, c.TYPE_ROD) and
                          any(spell in item.name.casefold() for spell in names)})
        if devices:
            # The farm fights with spells, not wands: a device is carried
            # with the set (consumables) but fields no build.
            text += f"; {', '.join(devices[:2])} do not count: the farm casts, it does not fire wands"
        return [text]
    if name == "bow":
        found = launcher(state)
        if found is None:
            return ["no launcher"]
        item, skill, ammo = found
        missing = []
        if skill_level(state, skill) < 1:
            missing.append(f"no {skill} skill for {item.name}")
        if ammo < MIN_AMMO:
            missing.append(f"{ammo} ammunition for {item.name} (needs {MIN_AMMO})")
        return missing
    return [f"unknown build {name}"]


def fieldable(state: Any, spell_levels: Mapping[str, int]) -> tuple[str, ...]:
    return tuple(name for name in BUILD_NAMES if not gaps(name, state, spell_levels))


def build_spell(name: str, state: Any, spell_levels: Mapping[str, int]) -> str:
    """The spell a caster build fights with ("" for the others). Fielding
    it is not training: the circuit's training plan (until levels) stays
    as it was, and the farm casts this spell while the build is fielded."""
    if name == "aoe":
        return castable(state, AREA_SPELLS, spell_levels)
    if name == "single":
        return castable(state, SINGLE_SPELLS, spell_levels)
    return ""


def fieldable_spells(state: Any, spell_levels: Mapping[str, int]) -> dict[str, str]:
    """The builds she can field and each one's spell ("" for none), for
    the analyzer's per-build encounter runs."""
    return {name: build_spell(name, state, spell_levels)
            for name in fieldable(state, spell_levels)}


@dataclass
class Choice:
    """The build for one spot and why."""

    build: str
    # The operator's choice that applied ("auto", or a build name).
    chosen: str = AUTO
    reason: str = ""
    # Gaps of the builds she cannot field (name -> reasons).
    gaps: dict[str, list[str]] = field(default_factory=dict)
    # Whether the operator's build could not be fielded.
    fallback: bool = False
    # The build a "get this build" errand works towards, or "".
    wanted: str = ""


def operator_choice(choices: Mapping[str, str], spot: str) -> str:
    """The operator's choice for a spot: that spot's, else every spot's,
    else auto."""
    for key in (spot, EVERY_SPOT):
        value = choices.get(key) if key else None
        if value in CHOICES:
            return value
    return AUTO


# On auto she leaves the build she fields only for a safer one (hers warns,
# the other does not) or one earning at least SWITCH_XP_GAIN more XP an
# hour, and not within HOLD_SECONDS of taking it up: a swap trip and a farm
# restart are not worth a near tie.
SWITCH_XP_GAIN = 0.20
HOLD_SECONDS = 3600.0
# When both warn, one this much safer (encounter safety) wins at once.
SWITCH_SAFETY_GAIN = 0.10


def wanted_build(choices: Mapping[str, str], missing: Mapping[str, list[str]],
                 chosen: str) -> str:
    """The build a "get this build" errand works towards: the operator's
    unmet choice here, else the AoE build while she cannot field it and
    auto or the operator wants it somewhere. With every spot set to
    another build, none."""
    if chosen != AUTO and chosen in missing:
        return chosen
    if "aoe" not in missing:
        return ""
    every = choices.get(EVERY_SPOT, AUTO)
    if every == AUTO or every == "aoe" or "aoe" in choices.values():
        return "aoe"
    return ""


def choose(state: Any, spot: str, ratings: Mapping[str, Mapping[str, Any] | None],
           choices: Mapping[str, str], spell_levels: Mapping[str, int], *,
           warn: Any = lambda rating: False, rated: Any = bool,
           current: str = "melee", held: bool = False) -> Choice | None:
    """The build she fields on ``spot`` (its key, FarmAnalyzer.spot_key's
    path), or None when she can field none.

    ``ratings`` maps each build to the spot's encounter rating with that
    build's own profile (FarmAnalyzer.style_ratings), or None; only a
    rating ``rated`` accepts (farm_analyzer.encounter_rated) counts, and
    ``warn`` is farm_analyzer.encounter_warning. An operator's choice
    applies at once. On auto, of the builds she can field and the analyzer
    rated, the safest (no warning) with the most XP; she keeps ``current``
    unless another is safer (hers warns and the other does not, or both
    warn and it is SWITCH_SAFETY_GAIN safer: at once) or
    earns SWITCH_XP_GAIN more (not while ``held``, HOLD_SECONDS since she
    took it up). Unrated, she keeps ``current``
    while she can field it, else melee (her default plan). Auto never picks
    the bow build, whose routine only pulls with it: she carries a bow and
    arrows for bow training (training_kit), not to field it.
    """
    missing = {name: gaps(name, state, spell_levels) for name in BUILD_NAMES}
    missing = {name: reasons for name, reasons in missing.items() if reasons}
    ready = [name for name in BUILD_NAMES if name not in missing]
    chosen = operator_choice(choices, spot)
    wanted = wanted_build(choices, missing, chosen)
    if not ready:
        return None
    if chosen != AUTO and chosen not in missing:
        return Choice(chosen, chosen, "operator's choice", missing, False, wanted)
    ready = [name for name in ready if name != "bow"]
    if not ready:
        return None
    scored = {name: ratings.get(name) for name in ready
              if ratings.get(name) and rated(ratings.get(name))}

    def xp(name: str) -> float:
        return float((scored.get(name) or {}).get("xp_hour") or 0.0)

    def safety(name: str) -> float:
        return float((scored.get(name) or {}).get("encounter_safety") or 0.0)

    if scored:
        best = min(scored, key=lambda name: (
            bool(warn(scored[name])), -safety(name) if warn(scored[name]) else -xp(name),
            -xp(name), BUILD_NAMES.index(name)))
        if current in scored and best != current:
            safer = bool(warn(scored[current])) and (
                not warn(scored[best]) or
                safety(best) >= safety(current) + SWITCH_SAFETY_GAIN)
            richer = (not warn(scored[best]) and
                      xp(best) >= xp(current) * (1.0 + SWITCH_XP_GAIN))
            # Safety does not wait for the hold.
            if not safer and (held or not richer):
                best = current
        reason = (f"{'kept' if best == current else 'safest she can field'}: "
                  f"{BUILDS[best].encounter_style} encounter safety {safety(best):.2f}, "
                  f"XP {xp(best):.0f}/h")
    elif current in ready and current != "melee":
        # Unrated (a new spot), she keeps what she fields: no swap back and
        # forth while a rating comes.
        best = current
        reason = "no encounter ratings yet: the build she fields"
    else:
        # Unrated, her default plan (melee: her weapon, with the automatic
        # Wizardry training).
        best = "melee"
        reason = "no encounter ratings yet: her default plan"
    if chosen != AUTO:
        reason = (f"{BUILDS[chosen].label} needs: " + "; ".join(missing[chosen]) +
                  f"; falling back to {BUILDS[best].label} ({reason})")
    return Choice(best, chosen, reason, missing, chosen != AUTO, wanted)


def choice_options(ratings: Mapping[str, Mapping[str, Any] | None], choice: Choice | None,
                   *, warn: Any = lambda rating: False, rated: Any = bool,
                   current: str = "melee", held: bool = False
                   ) -> list[tuple[str, str, dict[str, Any]]]:
    """The builds a model may pick among on auto (choices.py), as (name,
    bound, facts): ``choose``'s pick always, every other build she can
    field that the analyzer rated without a warning unless ``held`` (then
    bound "build-hold", as choose holds), the bow build bound
    "unfinished-build" (choose), and the rest bound "warned-build" or
    "unrated". On the operator's choice, or with no pick, none: the
    operator's choice is never routed."""
    if choice is None or choice.chosen != AUTO:
        return []
    options = []
    for name in BUILD_NAMES:
        if name in choice.gaps:
            continue
        rating = ratings.get(name)
        scored = bool(rating) and bool(rated(rating))
        warned = scored and bool(warn(rating))
        facts: dict[str, Any] = {"routine": BUILDS[name].routine}
        if scored:
            facts.update(xp_hour=round(float(rating.get("xp_hour") or 0.0)),
                         encounter_safety=round(
                             float(rating.get("encounter_safety") or 0.0), 2),
                         warning=warned)
        if name == choice.build:
            bound = ""
        elif name == "bow":
            bound = "unfinished-build"
        elif not scored:
            bound = "unrated"
        elif warned:
            bound = "warned-build"
        elif held and name != current:
            bound = "build-hold"
        else:
            bound = ""
        options.append((name, bound, facts))
    if choice.build not in {name for name, _, _ in options}:
        # Her rules' pick is always an allowed option.
        options.insert(0, (choice.build, "", {"routine": BUILDS[choice.build].routine}
                           if choice.build in BUILDS else {}))
    return options


# What her memory keeps of her spell samples (FarmAnalyzer.observe_spells).
MAX_SAMPLED_SPELLS = 20
MAX_SPELL_SAMPLES = 30
# farm_analyzer.CADENCE_SAMPLES
MAX_SPELL_GAPS = 60
# farm_analyzer.HEAL_SAMPLES
MAX_HEAL_SAMPLES = 30


def load_spell_samples(value: Any) -> dict[str, dict]:
    """Her saved hits per spell, validated and bounded."""
    if not isinstance(value, dict):
        return {}
    samples: dict[str, dict] = {}
    for spell, entry in list(value.items())[-MAX_SAMPLED_SPELLS:]:
        if not isinstance(spell, str) or not isinstance(entry, dict):
            continue
        hits = [int(hit) for hit in entry.get("hits", ()) or ()
                if isinstance(hit, int) and not isinstance(hit, bool) and 0 < hit <= 100_000]
        attack = entry.get("attack", "")
        # Her cadence: seconds between consecutive casts, within
        # farm_analyzer.CADENCE_MIN_SECONDS and CADENCE_MAX_SECONDS.
        gaps = [float(gap) for gap in entry.get("gaps", ()) or ()
                if isinstance(gap, (int, float)) and not isinstance(gap, bool) and
                0.5 <= gap <= 2.25]
        if hits and isinstance(attack, str):
            samples[spell.casefold()[:64]] = {"hits": hits[-MAX_SPELL_SAMPLES:],
                                              "attack": attack[:32]}
            if gaps:
                samples[spell.casefold()[:64]]["gaps"] = gaps[-MAX_SPELL_GAPS:]
    return samples


def load_heal_samples(value: Any) -> list[int]:
    """Her saved landed heals (HP each), validated and bounded."""
    if not isinstance(value, list):
        return []
    return [heal for heal in value
            if isinstance(heal, int) and not isinstance(heal, bool) and
            0 < heal <= 100_000][-MAX_HEAL_SAMPLES:]


def load_build_state(value: Any) -> dict:
    """The saved build state (active_build, active_build_since,
    pending_swap_build), validated."""
    if not isinstance(value, dict):
        return {}
    state: dict = {}
    for name in ("active_build", "pending_swap_build"):
        if value.get(name) in ("", *BUILD_NAMES):
            state[name] = value[name]
    since = value.get("active_build_since")
    if isinstance(since, (int, float)) and not isinstance(since, bool) and since >= 0:
        state["active_build_since"] = float(since)
    return state


# Spells she saves for and learns once her Wizardry casts them, whatever
# build she fields, once she is on the caster's path (she knows an area
# spell: Firestorm first, AREA_SPELLS). The owner's goal (2026-12-06):
# firebolt (Wizardry 20) from Galion in the Wizards' Tower. Learning one
# only makes it known and owned: which spell fights a spot stays her
# build's (build_spell), whose choice belongs to the combat and analyzer
# work. Bullet swarm (2026-12-27; Wizardry 65, from Olain there) is for her
# dragon hunts (hunts.py): five bullets for one cast, which no dragon
# resists. Meteor swarm and frost nova burst five squares wide and would
# wake the next dragon.
SPELL_GOALS = ("firebolt", "bullet swarm")
# She saves for a goal only this close to its Wizardry level.
GOAL_AHEAD = 5


def goal_target(state: Any, offers: Iterable[Any]) -> Any | None:
    """Her spell goal: the first of SPELL_GOALS she does not know that a
    known seller sells (the cheapest such offer), castable yet or within
    GOAL_AHEAD levels. None before she knows an area spell, when she knows
    them all, or when no seller has one."""
    known = known_spells(state)
    if not known & set(AREA_SPELLS):
        return None
    most = skill_level(state, "wizardry spells") + GOAL_AHEAD
    offers = [offer for offer in offers if offer.level <= most]
    for name in SPELL_GOALS:
        if name in known:
            continue
        found = [offer for offer in offers if offer.spell == name]
        if found:
            return min(found, key=lambda offer: (offer.price, offer.seller))
    return None


def learn_target(wanted: str, state: Any, offers: Iterable[Any]) -> Any | None:
    """The spell offer (navigation.SpellOffer) that fields ``wanted``: the
    first of its spells, in learning order, that a known seller sells and
    her Wizardry can cast once learnt. None when no seller has one."""
    names = AREA_SPELLS if wanted == "aoe" else SINGLE_SPELLS if wanted == "single" else ()
    known = known_spells(state)
    wizardry = skill_level(state, "wizardry spells")
    offers = list(offers)
    for name in names:
        if name in known:
            continue
        offer = next((offer for offer in offers
                      if offer.spell == name and offer.level <= wizardry), None)
        if offer is not None:
            return offer
    return None
