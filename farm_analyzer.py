"""Rank farming spots by running the locked farming analyzer in the background.

The analyzer (atrinik/tools ``farming_analyzer``) scores every authored map and
world-tile circuit from the pinned content and Classic experience tables. It
takes tens of seconds, so it runs as a separate low-priority process while the
bot keeps playing. It is fed the character's live combat profile (the
killing skill's level and the player doll's DAM, WC, weapon speed, AC and
protections; while training Wizardry, the spell's observed damage per cast,
cast delay and mana instead of the weapon; while the operator fields a
caster build on every spot, that build's own profile: ranking_profile) and
re-runs when that profile
changes materially, her savebed moves, or the result ages out. A spot is
judged from her savebed: the analyzer charges the maps crossed from there to
the spot (approach danger) against her maximum health. One ``--ranking all`` run yields every objective, so switching the
preferred objective never needs a new run.

Since analyzer v3.11.0 (report ``schema_version`` 2) each analysis is two
processes. The ranking run passes no ``--combat-style``, so every field she
chooses by (``safety_score``, ``spot_safety_score``, ``score`` and the views'
order) is the analyzer's pre-encounter estimate: with a style the analyzer
lowers those to its encounter safety. The encounter run then passes her
combat style, measured healing and speed, and its encounter fields
(``encounter_safety``, ``expected_pack``, ``worst_pack``,
``encounter_reasons``, ...) are copied onto the ranked spots by path. They
warned only (owner decision, 2026-11-25); since the owner decision of
2026-12-05 they are also the spot choice's verdict (encounter_passes,
navigation._analyzer_farm_choice). A report without a schema version (an
older analyzer) carries no encounter fields.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import functools
import math
from dataclasses import dataclass
import json
import logging
from pathlib import Path
import re
import statistics
import shutil
import sys
import time
from typing import Any, Callable

from . import constants as c

log = logging.getLogger(__name__)

# Dashboard objectives, mapped to the analyzer's ranking views.
OBJECTIVES = {
    "xp": "XP per hour",
    "money": "Money per hour",
    "loot": "Loot per hour",
    "balanced": "Balanced",
    "safety": "Safety",
}
DEFAULT_OBJECTIVE = "xp"
# Melee weapon schools and the damage type their weapons deal.
WEAPON_SCHOOLS = {
    "slash weapons": "slash",
    "impact weapons": "impact",
    "pierce weapons": "pierce",
    "cleave weapons": "cleave",
}
# The automatic secondary-combat plan: Wizardry, trained by spell-only kills
# (the server splits kill XP by each skill's share of the damage). One pure
# function of the character's state, shared by the farm circuit and the
# analyzer profile, so spots are ranked for the trained skill.
AUTO_WIZARD_START_LEVEL = 18
AUTO_WIZARD_FIRST_TARGET = 10
AUTO_WIZARD_AOE_REVIEW_LEVEL = 25
AUTO_WIZARD_AOE_TARGET = 15
# Her own hit text: "You hit <name> for <done> (<done - raw>) with <attack>."
HIT_TEXT = re.compile(r"^You hit .+ for (\d+) \((-?\d+)\) with ([a-z ]+)\.$", re.I)
# Attack types a damage spell's hit text can name, as the analyzer knows them.
SPELL_ATTACKS = frozenset({
    "fire", "cold", "electricity", "poison", "acid", "drain", "magic"})
# Hit-text attack names the locked analyzer lacks, mapped to the nearest it
# knows. Magic bullet deals weapon magic, which no monster archetype
# protects against; as "magic" it is understated only against the few that
# resist magic.
SPELL_ATTACK_ALIASES = {"weapon magic": "magic"}
SPELL_SAMPLES = 30
# Hit text this soon after her own offensive cast is that spell's damage.
SPELL_HIT_WINDOW_SECONDS = 3.0
# Seconds per heal cast in her melee healing estimate (healing_rate).
SPELL_CAST_DELAY = 1.0
# Seconds per cast in the caster model until her cadence is measured: the
# server's action timer after a wizardry cast, skill time 1 plus the spell's
# 8 ticks of 0.125 s (server/request.c, include/spellist.h) for firestorm,
# magic bullet and minor healing alike. Live, her casts came every 1.36 s.
CAST_DELAY_FALLBACK = 1.125
# Her measured cast cadence (FarmAnalyzer.observe_spells): the gaps between
# consecutive casts of one spell in a fight with no other cast or apply
# between them (a heal or a crystal draw), the newest CADENCE_SAMPLES of
# them; her cadence is their median. A gap over twice the server's time
# between casts is a pause (a step, a retreat, a rest, the next pull),
# which the analyzer charges itself (its per-kill and route overheads).
# The server allows no cast sooner than CAST_DELAY_FALLBACK; the lower
# bound only leaves room for the client's stamps. A cadence change over
# CADENCE_TOLERANCE calls for a new ranking (CombatProfile.materially_differs).
CADENCE_SAMPLES = 60
CADENCE_MIN_SECONDS = 0.5
CADENCE_MAX_SECONDS = 2 * CAST_DELAY_FALLBACK
CADENCE_TOLERANCE = 0.15
# The analyzer's server spell model (atrinik/tools, after v3.11.0; the locked
# one has it):
# a cast's hits by ring (--spell, --damage-per-hit), the mana kept for heals
# (--mana-reserve), health regeneration (--health-regen) and her heal spell
# (--heal-amount, --heal-cost, --heal-delay). Older analyzers reject these
# flags, so they are passed only when the locked analyzer's parser has all
# of them (analyzer_has_spell_model).
SPELL_MODEL_FLAGS = ("--spell", "--damage-per-hit", "--mana-reserve",
                     "--health-regen", "--rest-health", "--heal-amount", "--heal-cost",
                     "--heal-delay")
# The server's answer to every heal that lands (tasks.HEALED_MESSAGE).
HEALED_TEXT = re.compile(r"^The spell heals you for (\d{1,9}) hp", re.I)
# A heal answer this soon after her FIRE of a healing spell is that spell's.
HEAL_ATTRIBUTION_SECONDS = 2.0
HEAL_SAMPLES = 30
# An arrow that reaches its target hits without a roll against its AC (server
# projectile.c common_object_projectile_hit), so the bow is rated with a
# to-hit no monster's AC reaches.
ARROW_WEAPON_CLASS = 1000
# The analyzer's combat styles (--combat-style) for her two kits.
MELEE_STYLE = "melee"
RANGED_KITE_STYLE = "ranged-kite"


def analyzer_has_spell_model(analyzer_root: Path) -> bool:
    """Whether the locked analyzer's CLI takes SPELL_MODEL_FLAGS."""
    try:
        source = (Path(analyzer_root) / "farming_analyzer" / "cli.py").read_text(
            errors="replace")
    except OSError:
        return False
    return all(f'"{flag}"' in source for flag in SPELL_MODEL_FLAGS)


def mean(values) -> float:
    """The mean of a non-empty sample, rounded to 0.1; 0 when empty."""
    values = list(values)
    return round(statistics.fmean(values), 1) if values else 0.0


def owned_skill_level(state, name: str) -> int:
    """The level of the named skill she has, or 0 (also when unreadable)."""
    folded = name.casefold()
    levels = []
    for item in state.inventory:
        if item.item_type == c.TYPE_SKILL and item.name.casefold() == folded:
            try:
                levels.append(int(item.extra.get("level", 0) or 0))
            except (TypeError, ValueError):
                levels.append(0)
    return max(levels, default=0)


def automatic_training_plan(state) -> tuple[str, str, int]:
    """The (skill, spell, target level) to train next, or ("", "", 0)."""
    level = int(state.stats.get("level", 0) or 0)
    wizardry = owned_skill_level(state, "wizardry spells")
    known = {item.name.casefold() for item in state.inventory
             if item.item_type == c.TYPE_SPELL}
    spell = next((name for name in ("magic bullet", "cause light wounds")
                  if name in known), "")
    if not spell or level < AUTO_WIZARD_START_LEVEL:
        return "", "", 0
    if wizardry < AUTO_WIZARD_FIRST_TARGET:
        return "wizardry spells", spell, AUTO_WIZARD_FIRST_TARGET
    if level >= AUTO_WIZARD_AOE_REVIEW_LEVEL and wizardry < AUTO_WIZARD_AOE_TARGET:
        return "wizardry spells", spell, AUTO_WIZARD_AOE_TARGET
    return "", "", 0


# The largest likely simultaneous aggro (the analyzer's --max-aggro-pack)
# a spot may have for her ordinary kit. She fights one target at a time
# (an area spell is a fielded build's, whose own profile caps its pack:
# build_profile), so a pack larger than two outlasts her heals. Live,
# on 2026-11-23 (level 37, 330 health), the analyzer allowed any pack
# (0), and she died at an Underground City circuit of pack 3. The analyzer
# rejects such a map before it forms circuits.
SINGLE_TARGET_MAX_AGGRO_PACK = 2
# Seam exposure (seam_adjusted, WorldGraph.seam_exposure): a caster on a
# map tiled to a spot's map, outside the spot, within this many tiles of
# where she pulls (a spawn's detection radius from it) joins her fights
# there, as does a melee spawn within its own detection radius. The
# analyzer models only the spot's own maps, each alone. An orc sorcerer's
# magic bullet flies until something blocks its line of sight.
SEAM_REACH_TILES = 10
# A spawn near a pull joins the seam pack only when it can walk to it in
# this many steps, doors and gates open, or has a clear line to it
# (navigation.PullReach): twice the reach, so the way round a wall counts
# and a monster in the room behind it does not.
SEAM_WALK_STEPS = 20
# Danger added per seam caster, the analyzer's own caster bonus.
SEAM_CASTER_DANGER = 20.0
# The analyzer report schema that carries the encounter model's fields.
ENCOUNTER_SCHEMA = 2
# A spot's encounter warning (encounter_warning) fires below this encounter
# safety or above this bad pull (worst_pack). With analyzer v3.11.0 and her
# live kit (2026-11-25: level 37, 333 health, melee, 3 HP/s) every Burnt
# Forest map she died on rated 0.40 to 0.77 with bad pulls of 7 and 8; the
# maps whose bad pull stays under four health bars rated 0.80 and up.
# Since the owner decision of 2026-12-05 the warning is also the spot
# choice's verdict (encounter_passes): live, from 2 to 5 December, she died
# about ten times to packs on the Burnt Forest circuits, rated 0.003 with a
# bad pull of 18, while they ranked first to fifth.
ENCOUNTER_WARN_SAFETY = 0.8
ENCOUNTER_WARN_WORST_PACK = 6
# Below this encounter safety a spot is deadly: never farmed, not even as
# the fallback when no spot passes (encounter_deadly). It is the analyzer's
# own band (encounter.rating: "deadly" under 0.40, "lethal" at 0): an
# expected pull there costs at least two thirds of her health bar.
ENCOUNTER_DEADLY_SAFETY = 0.40
# The analyzer's --min-xp-fraction: 0 scores every spot whatever its XP per
# kill, so spots below her level are ranked too, not hidden. With its
# default (0.35 then), on 2026-12-05 (level 41, slash 40) it ranked 15 spots,
# every one a Burnt Forest, Hemlock Cave, Underground City or Dragons
# Island map with an encounter warning or an unmodelled approach, so the
# cure-funding farm found none and she waited 13 hours. A replay at 0
# ranks 309: 96 with a known approach, danger under 71 and no encounter
# warning, 58 of those earning over 2,000 copper an hour.
MIN_XP_FRACTION = 0.0
# Encounter-model fields copied from the styled run onto the ranked spots
# (FarmAnalyzer._merge_encounters). The ranking's own fields are untouched.
ENCOUNTER_FIELDS = (
    "encounter_style", "encounter_applied", "expected_pack",
    "mean_expected_pack", "worst_pack", "encounter_need", "encounter_worst_need",
    "encounter_safety", "encounter_expected_safety", "encounter_worst_safety",
    "encounter_pull", "encounter_reasons", "wanderer_spawns", "caster_spawns",
    "ranged_spawns", "linking_spawns", "spawn_density", "doorways", "seam_spawns",
)

# Fields copied from each ranked result into the dashboard snapshot.
SUMMARY_FIELDS = (
    "path", "name", "region", "location", "map_paths", "monsters", "xp_hour",
    "money_hour", "loot_hour", "danger", "score", "safety_score",
    "aggressive_spawns", "max_aggro_pack", "max_monster_level", "danger_flags",
    # Approach danger (analyzer v3.10.0): safety_score is the lower of the
    # spot's own safety and the safety of the maps crossed to reach it.
    "spot_safety_score", "approach_status", "approach_origin", "approach_maps",
    "approach_danger", "approach_safety_score", "approach_worst_map",
    "approach_danger_flags", "approach_unknown",
    # The bot's seam exposure (seam_adjusted).
    "seam_aggressive_spawns", "seam_casters", "seam_maps",
    # The encounter model (analyzer v3.11.0, schema_version 2).
    "analyzer_schema_version", "encounter_applied", "encounter_style",
    "encounter_safety", "expected_pack", "worst_pack", "encounter_reasons",
    # Her measured yield (navigation.calibrated_xp_ranking; xp ranking only,
    # once she has measured a spot long enough).
    "xp_hour_expected", "xp_hour_calibrated", "xp_calibration",
    "xp_calibration_factor", "xp_calibration_band", "xp_hour_measured",
    "xp_kill_measured", "kills_hour_measured", "measured_hours",
    "measured_ratio", "measured_used",
)
# The approach safety an unreachable spot is capped at. The analyzer's walk
# follows exits and tiled seams only (no ships, scripts or keys), so
# "unreachable" means "not modelled", not "deadly": half credit ranks such a
# spot below every spot with a known safe approach in the balanced and safety
# views, but above a known lethal approach.
UNREACHABLE_APPROACH_SAFETY = 0.5
# Below this approach safety (maximum health / the worst approach pack's
# expected damage) crossing to the spot is expected to cost more than her
# whole health bar. The analyzer does not model fight variance, so anything
# short of full safety counts as a dangerous approach.
APPROACH_SAFETY_FLOOR = 1.0


def approach_safety(spot: dict) -> float:
    """A ranked spot's approach safety: an unreachable spot counts as
    UNREACHABLE_APPROACH_SAFETY, a result without approach fields as 1."""
    if spot.get("approach_unknown") is True or spot.get("approach_status") == "unreachable":
        return UNREACHABLE_APPROACH_SAFETY
    score = spot.get("approach_safety_score")
    if isinstance(score, (int, float)) and not isinstance(score, bool):
        return float(score)
    return 1.0


def risky_approach(spot: dict) -> bool:
    """Whether the way to a ranked spot is unknown or expected to be lethal.

    Autoplay prefers spots with a known, safe approach and farms a risky one
    only when no other spot is usable. Results without approach fields (an
    analyzer before v3.10.0) are not penalized.
    """
    if spot.get("approach_unknown") is True or spot.get("approach_status") == "unreachable":
        return True
    score = spot.get("approach_safety_score")
    return (isinstance(score, (int, float)) and not isinstance(score, bool) and
            score < APPROACH_SAFETY_FLOOR)


def _number(value) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value == value:
        return float(value)
    return None


def encounter_rated(spot: dict) -> bool:
    """Whether a ranked spot carries the analyzer's encounter model: its
    report has schema_version ENCOUNTER_SCHEMA or later (stamped on each
    spot as analyzer_schema_version, FarmAnalyzer._bounded) and the model
    ran for a combat style. Otherwise only the older fields are read."""
    version = spot.get("analyzer_schema_version")
    return (isinstance(version, int) and not isinstance(version, bool) and
            version >= ENCOUNTER_SCHEMA and spot.get("encounter_applied") is True)


def spot_safety(spot: dict) -> float:
    """A ranked spot's own safety, without its approach: the analyzer's
    spot_safety_score (v3.10.0), else its safety_score, else 1."""
    for key in ("spot_safety_score", "safety_score"):
        value = _number(spot.get(key))
        if value is not None:
            return value
    return 1.0


def risky_spot(spot: dict) -> bool:
    """Whether one encounter at a ranked spot is expected to cost more than
    her whole health bar (its own safety below APPROACH_SAFETY_FLOOR).

    Autoplay prefers spots that are neither this nor risky_approach. Live,
    on 2026-11-23, she farmed the XP view's first spot, an Underground City
    circuit of spot safety 0.95, and died there to three attackers at once.
    """
    return spot_safety(spot) < APPROACH_SAFETY_FLOOR


def encounter_summary(spot: dict, reasons: int = 3) -> str:
    """A short account of the encounter model's rating for the decision
    record, or "" for a spot it did not rate."""
    if not encounter_rated(spot):
        return ""
    safety = _number(spot.get("encounter_safety"))
    expected = _number(spot.get("expected_pack"))
    worst = _number(spot.get("worst_pack"))
    text = (f"{spot.get('encounter_style', '?')} encounter safety "
            f"{safety if safety is not None else 0:.2f}, pack "
            f"{expected if expected is not None else 0:.1f}/"
            f"{worst if worst is not None else 0:g}")
    listed = [str(reason) for reason in (spot.get("encounter_reasons") or ())
              if isinstance(reason, str)][:reasons]
    return text + (": " + "; ".join(listed) if listed else "")


def encounter_warning(spot: dict, reasons: int = 2) -> str:
    """Why the encounter model warns about a ranked spot, or "" when it
    does not (or did not rate it): its encounter safety under
    ENCOUNTER_WARN_SAFETY or its bad pull over ENCOUNTER_WARN_WORST_PACK.
    The spot choice reads it as its verdict (encounter_passes)."""
    if not encounter_rated(spot):
        return ""
    safety = _number(spot.get("encounter_safety"))
    worst = _number(spot.get("worst_pack"))
    causes = []
    if safety is not None and safety < ENCOUNTER_WARN_SAFETY:
        causes.append(f"encounter safety {safety:.2f} < {ENCOUNTER_WARN_SAFETY:g}")
    if worst is not None and worst > ENCOUNTER_WARN_WORST_PACK:
        causes.append(f"bad pull {worst:g} > {ENCOUNTER_WARN_WORST_PACK}")
    if not causes:
        return ""
    listed = [str(reason) for reason in (spot.get("encounter_reasons") or ())
              if isinstance(reason, str)][:reasons]
    return (f"{spot.get('name', '?')}: " + ", ".join(causes) +
            (": " + "; ".join(listed) if listed else ""))


def encounter_passes(spot: dict) -> bool:
    """Whether the encounter model lets autoplay farm a ranked spot
    (owner decision, 2026-12-05): it rated the spot and does not warn
    about it (encounter_warning), or it did not rate it (an older
    analyzer, or before the encounter run for this ranking is in)."""
    return not encounter_warning(spot)


def encounter_cleared(spot: dict) -> bool:
    """Whether the encounter model rated a spot and lets her farm it, both of
    its numbers known: bow training's stricter encounter_passes, where a
    missing rating is no."""
    return (encounter_rated(spot) and _number(spot.get("encounter_safety")) is not None and
            _number(spot.get("worst_pack")) is not None and not encounter_warning(spot))


def encounter_deadly(spot: dict) -> bool:
    """Whether the encounter model rated a spot deadly (encounter safety
    under ENCOUNTER_DEADLY_SAFETY): never farmed, fallback or not."""
    if not encounter_rated(spot):
        return False
    safety = _number(spot.get("encounter_safety"))
    return safety is not None and safety < ENCOUNTER_DEADLY_SAFETY


def pays_no_xp(spot: dict) -> bool:
    """Whether the ranking expects a spot to pay her no XP: its xp_hour,
    rated for the ranking's profile (FarmAnalyzer.ranking_profile), is a
    number at or under 0 (every kill there is below that skill's
    experience range; MIN_XP_FRACTION ranks such spots too). A spot
    without a number is not known to pay nothing."""
    rate = _number(spot.get("xp_hour"))
    return rate is not None and rate <= 0


def encounter_safety(spot: dict) -> float:
    """A ranked spot's encounter safety; 1 when it was not rated."""
    safety = _number(spot.get("encounter_safety")) if encounter_rated(spot) else None
    return 1.0 if safety is None else safety


@dataclass(frozen=True)
class SeamExposure:
    """What a spot's seam neighbours add (navigation.WorldGraph.seam_exposure).

    ``pack``: the most aggressive spawns at once at any of the spot's
    spawns where a seam adds to it, a neighbour's or one between the
    spot's own maps (0 where none does): all within
    their detection radius, and the neighbours' casters within
    SEAM_REACH_TILES of her pull square. ``aggressive`` and ``casters``:
    the neighbours' aggressive spawns, and casters among them, within
    SEAM_REACH_TILES of a pull square; ``maps``: those neighbours' maps.
    Spawns that can neither walk to the fight nor see it are left out
    (navigation.PullReach).
    """

    pack: int = 0
    aggressive: int = 0
    casters: int = 0
    maps: tuple[str, ...] = ()


def seam_adjusted(spot: dict, exposure: SeamExposure,
                  profile: "CombatProfile | None") -> dict | None:
    """A ranked spot with its seam exposure folded in, or None when its
    pack, the exposed one included, exceeds the profile's max_aggro_pack.

    The analyzer scores a circuit from its own maps alone, and judges its
    pack per map. Live, on 2026-11-23, it rated the Underground City circuit
    of 1_3, 2_2, 2_3 and 3_2 at pack 3 with casters only from 3_2, while
    three orc sorcerers on 1_2, seamlessly north of 1_3, stood about seven
    tiles from where she fought; they did 259 of the 565 damage that killed
    her. This keeps the analyzer's order and changes only what it missed:
    ``max_aggro_pack`` becomes the larger of the two packs, seam casters
    join ``danger_flags``, and the spot's own safety becomes at most her
    maximum health over the exposed encounter (the spot's danger per
    monster times the pack, plus SEAM_CASTER_DANGER per seam caster);
    ``safety_score`` is at most that. A spot nothing reaches is returned
    as it is.
    """
    ranked_pack = _number(spot.get("max_aggro_pack")) or 0.0
    pack = max(ranked_pack, float(exposure.pack))
    cap = int(getattr(profile, "max_aggro_pack", 0) or 0)
    if cap and pack > cap:
        return None
    if exposure.aggressive <= 0 and exposure.pack <= 0:
        return spot
    adjusted = dict(spot)
    adjusted.update(
        max_aggro_pack=pack, analyzer_max_aggro_pack=ranked_pack,
        seam_aggressive_spawns=exposure.aggressive,
        seam_casters=exposure.casters, seam_maps=list(exposure.maps))
    if exposure.casters:
        adjusted["danger_flags"] = [
            *(spot.get("danger_flags") or ()), f"seam caster×{exposure.casters}"]
    danger = _number(spot.get("danger"))
    health = float(getattr(profile, "max_health", 0) or 0)
    if danger is not None and health > 0 and (
            pack > ranked_pack or exposure.casters):
        encounter = danger * max(pack, 1.0) + SEAM_CASTER_DANGER * exposure.casters
        own = min(spot_safety(spot), min(1.0, health / max(encounter, 0.001)))
        adjusted["spot_safety_score"] = own
        overall = _number(spot.get("safety_score"))
        adjusted["safety_score"] = own if overall is None else min(overall, own)
    return adjusted


def survivability_unchanged(now: dict, earlier: dict) -> bool:
    """CombatProfile.no_survivability_gain on the four fields it compares
    (maximum health, armour class, protections, character level), as plain
    descriptions. A route event keeps only these (route_events.KIT_FIELDS),
    so the learned route cost (route_costs.py) applies the same predicate.
    A missing field counts as 0."""
    def number(data: dict, key: str) -> float:
        try:
            return float(data.get(key, 0) or 0)
        except (TypeError, ValueError):
            return 0.0

    def protections(data: dict) -> float:
        try:
            return float(sum(int(value) for value in dict(data.get("protections") or {}).values()))
        except (TypeError, ValueError, AttributeError):
            return 0.0

    changes = (
        (number(now, "max_health") - number(earlier, "max_health"),
         0.10 * max(number(earlier, "max_health"), 1)),
        (number(now, "armour_class") - number(earlier, "armour_class"), 2),
        (protections(now) - protections(earlier), 5),
        (number(now, "character_level") - number(earlier, "character_level"), 2),
    )
    gain = any(change > tolerance for change, tolerance in changes)
    loss = any(-change > tolerance for change, tolerance in changes)
    return not gain or loss


@dataclass(frozen=True)
class CombatProfile:
    """The live melee profile the analyzer simulates."""

    skill: str
    skill_level: int
    attack: str
    damage: int
    weapon_class: int
    weapon_speed: float
    character_level: int
    max_health: int
    speed: float
    armour_class: int
    protections: tuple[tuple[str, int], ...]
    # Largest likely simultaneous aggro a spot may have; 0 allows any. While
    # a secondary skill trains one target at a time, spots must not pack;
    # otherwise her single-target kit holds SINGLE_TARGET_MAX_AGGRO_PACK.
    max_aggro_pack: int = 0
    # Spell-only training: her mean raw damage per hit of the spell (0
    # simulates the weapon; the analyzer's spell model counts the hits a
    # cast lands), seconds per cast (her measured cadence), mana per cast,
    # mana regenerated per second, her whole bar (offence_mana is what the
    # healing reserve leaves), attack type.
    spell_damage: float = 0.0
    cast_delay: float = 0.0
    mana_cost: int = 0
    mana_regen: float = 0.0
    max_mana: int = 0
    spell_attack: str = ""
    # She has Meditation: resting out of combat ramps regeneration up to
    # tenfold (types/player.c, player_do_some_living).
    meditation: bool = False
    # The analyzer's encounter model (v3.11.0): how she fights (combat_style)
    # and the HP per second her heal spell sustains in a fight
    # (healing_rate); "" runs without the model.
    combat_style: str = ""
    healing_per_second: float = 0.0
    # A fielded build's encounter profile (build_profile): an area spell's
    # reach (--aoe-radius), the casts her bar beyond the healing reserve
    # and her crystal pay (with its regeneration over a fight;
    # spot_affordable), and
    # whether its spell damage is the server formula's estimate rather
    # than her sampled hits.
    aoe_radius: int = 0
    bar_casts: float = 0.0
    damage_estimated: bool = False
    # Her measured caster inputs (caster_inputs): the server spell she casts
    # ("" when the server's table lacks it), the mana of her bar kept for
    # three heals (max_mana is her whole bar), her mana crystal's capacity
    # and the charge it held when the profile was read (the dashboard's:
    # she banks it full before every pull, so the analyzer's laps start and
    # end with it full), her base health regeneration, and her heal spell's
    # mean landed HP, mana cost and seconds per cast.
    spell: str = ""
    mana_reserve: int = 0
    mana_crystal: int = 0
    crystal_charge: int = 0
    health_regen: float = 0.0
    heal_amount: float = 0.0
    heal_cost: int = 0
    heal_delay: float = 0.0
    # The health share she rests to between pulls (FarmTask.PULL_REST_HEALTH;
    # the analyzer's --rest-health).
    rest_health: float = 0.0

    @property
    def offence_mana(self) -> int:
        """Her bar beyond the healing reserve."""
        return self.max_mana - self.mana_reserve

    def arguments(self, styled: bool = False, spell_model: bool = False) -> list[str]:
        """The analyzer's profile arguments; without ``styled`` (the
        ranking run) no --combat-style, which would change the fields she
        ranks by. ``spell_model``: the locked analyzer takes
        SPELL_MODEL_FLAGS (analyzer_has_spell_model). Then a caster passes
        her spell and its mean damage per hit (the analyzer counts the hits
        a cast lands), her whole bar with its healing reserve, her health
        regeneration and her heal spell; otherwise her mean hit as the
        damage per cast and her bar beyond the reserve, as the older
        analyzer models a spell."""
        modelled = spell_model and self.spell_damage > 0
        if self.spell_damage > 0:
            if modelled and self.spell:
                args = [str(self.skill_level), "--spell", self.spell,
                        "--damage-per-hit", f"{self.spell_damage:g}"]
            else:
                args = [str(self.skill_level),
                        "--damage-per-attack", f"{self.spell_damage:g}"]
            args += [
                "--attack-delay", f"{self.cast_delay:g}",
                "--mana-cost", str(self.mana_cost),
                "--mana-regen", f"{self.mana_regen:g}",
                "--max-mana", str(self.max_mana if modelled else self.offence_mana),
            ]
            if modelled and self.mana_reserve:
                args += ["--mana-reserve", str(self.mana_reserve)]
            if self.mana_crystal and self.offence_mana >= 2:
                args += ["--mana-crystal", str(self.mana_crystal)]
            args += ["--attack-type", self.spell_attack]
            if self.meditation:
                args.append("--meditation")
        else:
            args = [
                str(self.skill_level),
                "--melee-damage", str(self.damage),
                "--weapon-class", str(self.weapon_class),
                "--weapon-speed", f"{self.weapon_speed:g}",
                "--melee-attack", f"{self.attack}=100",
            ]
        args += [
            "--character-level", str(self.character_level),
            "--max-health", str(self.max_health),
            "--character-speed", f"{self.speed:g}",
            "--player-ac", str(self.armour_class),
        ]
        for name, value in self.protections:
            args += ["--player-protection", f"{name}={value}"]
        if self.max_aggro_pack:
            args += ["--max-aggro-pack", str(self.max_aggro_pack)]
        if self.aoe_radius:
            args += ["--aoe-radius", str(self.aoe_radius)]
        heals = (modelled and self.heal_amount > 0 and self.heal_cost > 0 and
                 self.heal_delay > 0)
        if modelled and self.health_regen > 0:
            args += ["--health-regen", f"{self.health_regen:g}"]
            if self.rest_health > 0:
                args += ["--rest-health", f"{self.rest_health:g}"]
        if self.combat_style:
            if styled:
                args += ["--combat-style", self.combat_style]
            if heals:
                # Her heal spell and regeneration replace the estimate.
                args += ["--heal-amount", f"{self.heal_amount:g}",
                         "--heal-cost", str(self.heal_cost),
                         "--heal-delay", f"{self.heal_delay:g}"]
            else:
                args += ["--healing-per-second", f"{self.healing_per_second:g}"]
        return args

    def materially_differs(self, other: "CombatProfile | None",
                           spell_model: bool = False) -> bool:
        """Whether a new analysis could rank spots differently. Her combat
        style and healing feed only the encounter run (encounters_differ),
        never the ranking. Without ``spell_model`` (the locked analyzer
        takes no SPELL_MODEL_FLAGS) the spell's name, the reserve apart
        from the bar it leaves, and her health regeneration are never
        passed, so they never call for a run. Her cadence is a mean of
        noisy gaps: only a change over CADENCE_TOLERANCE counts."""
        if other is None:
            return True
        if (self.skill, self.skill_level, self.attack, self.character_level,
                self.max_aggro_pack, self.spell_attack, self.mana_cost,
                self.meditation) != (
                other.skill, other.skill_level, other.attack, other.character_level,
                other.max_aggro_pack, other.spell_attack, other.mana_cost,
                other.meditation):
            return True
        if spell_model and (self.spell, self.mana_reserve) != (other.spell, other.mana_reserve):
            return True
        if (self.spell_damage > 0) != (other.spell_damage > 0):
            return True

        def relative(new: float, old: float, fraction: float) -> bool:
            return abs(new - old) > fraction * max(abs(old), 1.0)

        if (relative(self.spell_damage, other.spell_damage, 0.15) or
                relative(self.cast_delay, other.cast_delay, CADENCE_TOLERANCE) or
                relative(self.mana_crystal, other.mana_crystal, 0.10) or
                (spell_model and
                 relative(self.health_regen, other.health_regen, 0.10)) or
                relative(self.mana_regen, other.mana_regen, 0.10) or
                relative(self.max_mana, other.max_mana, 0.10) or
                relative(self.offence_mana, other.offence_mana, 0.10) or
                relative(self.damage, other.damage, 0.10) or
                relative(self.weapon_speed, other.weapon_speed, 0.05) or
                relative(self.speed, other.speed, 0.05) or
                relative(self.max_health, other.max_health, 0.10) or
                abs(self.weapon_class - other.weapon_class) >= 2 or
                abs(self.armour_class - other.armour_class) >= 2):
            return True
        old = dict(other.protections)
        new = dict(self.protections)
        return any(abs(new.get(name, 0) - old.get(name, 0)) >= 5
                   for name in set(old) | set(new))

    def encounters_differ(self, other: "CombatProfile | None",
                          spell_model: bool = False) -> bool:
        """Whether the encounter run could rate spots differently: another
        style, or healing more than 15% off; with ``spell_model``, also her
        heal spell (cost, its HP more than 15% off, its delay over
        CADENCE_TOLERANCE off), which only that analyzer is passed."""
        if other is None:
            return True
        if (self.combat_style != other.combat_style or
                abs(self.healing_per_second - other.healing_per_second) >
                0.15 * max(abs(other.healing_per_second), 1.0)):
            return True
        return spell_model and (
            self.heal_cost != other.heal_cost or
            abs(self.heal_amount - other.heal_amount) >
            0.15 * max(abs(other.heal_amount), 1.0) or
            abs(self.heal_delay - other.heal_delay) >
            CADENCE_TOLERANCE * max(abs(other.heal_delay), 1.0))

    def no_survivability_gain(self, earlier: "CombatProfile") -> bool:
        """Whether a failure she had with ``earlier`` still applies to her now.

        Only what keeps her alive counts: maximum health, armour class,
        total protections and character level. Skill level and mana move
        constantly while she trains and say little about surviving a pack.
        The test is one-sided: being weaker or equal keeps the failure. It
        stops applying only after a genuine gain beyond the tolerance in
        one of them (maximum health more than 10%, armour class more than
        2, total protections more than 5, character level more than 2)
        with no loss beyond the tolerance in any other: armour class 15
        down for protections 6 up is no improvement. Live, depletion
        dropped Sera's maximum health from 322 to 244; a symmetric "within
        10%" test then stopped counting the deaths she had at full
        strength, so the weaker character walked back into the same fights.
        """
        return survivability_unchanged(
            {"max_health": self.max_health, "armour_class": self.armour_class,
             "protections": dict(self.protections),
             "character_level": self.character_level},
            {"max_health": earlier.max_health, "armour_class": earlier.armour_class,
             "protections": dict(earlier.protections),
             "character_level": earlier.character_level})

    @classmethod
    def from_description(cls, data: dict) -> "CombatProfile | None":
        """Rebuild a profile from ``describe()``, or None if incomplete."""
        names = {entry.name for entry in dataclasses.fields(cls)}
        try:
            values = {key: value for key, value in data.items() if key in names}
            values["protections"] = tuple(sorted(
                (str(name), int(amount))
                for name, amount in dict(data.get("protections") or {}).items()))
            return cls(**values)
        except (TypeError, ValueError, AttributeError):
            return None

    def describe(self) -> dict[str, Any]:
        return {
            "skill": self.skill, "skill_level": self.skill_level,
            "attack": self.attack, "damage": self.damage,
            "weapon_class": self.weapon_class, "weapon_speed": self.weapon_speed,
            "character_level": self.character_level, "max_health": self.max_health,
            "speed": self.speed, "armour_class": self.armour_class,
            "protections": dict(self.protections),
            "max_aggro_pack": self.max_aggro_pack,
            "spell_damage": self.spell_damage, "cast_delay": self.cast_delay,
            "mana_cost": self.mana_cost, "mana_regen": self.mana_regen,
            "max_mana": self.max_mana, "spell_attack": self.spell_attack,
            "meditation": self.meditation,
            "combat_style": self.combat_style,
            "healing_per_second": self.healing_per_second,
            "spell": self.spell, "mana_reserve": self.mana_reserve,
            "mana_crystal": self.mana_crystal, "crystal_charge": self.crystal_charge,
            "health_regen": self.health_regen, "heal_amount": self.heal_amount,
            "heal_cost": self.heal_cost, "heal_delay": self.heal_delay,
            "rest_health": self.rest_health,
        }


def healing_rate(state, heal: float, swing: float) -> float:
    """The HP per second her healing spell sustains in a fight, for the
    analyzer's --healing-per-second; 0 until a heal of it has landed.

    ``heal`` is the mean of her landed heal-spell casts
    (FarmAnalyzer.observe_spells; potions and scrolls do not count: they
    run out). In a fight a cast waits for her action timer (COMBAT.md,
    heals in melee), so one lands about every ``swing`` (her weapon's
    speed, or a cast while she trains with spells) plus SPELL_CAST_DELAY.
    Her mana bounds it too: regen_sp over the spell's cost, casts a
    second. Live, on 2026-11-25, minor healing landed 8 to 26 (median 12)
    with a 3 s weapon: 3 HP/s, against at most 5.5 seen.
    """
    if heal <= 0 or swing <= 0:
        return 0.0
    rate = heal / (swing + SPELL_CAST_DELAY)
    costs = [int(item.extra.get("cost", 0) or 0) for item in state.inventory
             if item.item_type == c.TYPE_SPELL and "heal" in item.name.casefold()]
    try:
        regen = float(state.stats.get("regen_sp", 0) or 0)
    except (TypeError, ValueError):
        regen = 0.0
    cost = min((value for value in costs if value > 0), default=0)
    if cost and regen > 0:
        rate = min(rate, heal * regen / cost)
    return round(rate, 2)


def launcher_readied(state) -> bool:
    ranged = state.items.get(state.equipment.get(c.EQUIP_WEAPON_RANGED, 0))
    return (ranged is not None and ranged.item_type == c.TYPE_BOW and
            bool(ranged.flags & c.ITEM_APPLIED))


def shield_stats(client):
    """What the shield she wears adds (equipment.EffectiveStats), or None:
    no shield, or one whose numbers are unknown."""
    from .equipment import item_effective_stats
    state = client.state
    shield = state.items.get(state.equipment.get(c.EQUIP_SHIELD, 0))
    if shield is None:
        return None
    try:
        return item_effective_stats(client, shield)
    except Exception:  # No examine or archetype data.
        return None


def _shifted_protections(protections: tuple[tuple[str, int], ...], shield,
                         sign: int) -> tuple[tuple[str, int], ...]:
    values = dict(protections)
    for name, value in shield.protections:
        name = name.casefold().replace("_", "").replace(" ", "")
        # Rounded against her either way.
        values[name] = max(-100, min(100, math.floor(values.get(name, 0) + sign * value)))
    return tuple(sorted((name, value) for name, value in values.items() if value))


def combat_profile(client, spell_damage: float = 0.0,
                   spell_attack: str = "", heal: float = 0.0, *,
                   cadence: float = 0.0,
                   table: dict[str, tuple[int, int]] | None = None) -> CombatProfile | None:
    """Read the killing skill and player doll, or None if unsupported.

    ``spell_damage``/``spell_attack`` are the observed mean raw damage per
    hit of her damage spell and its attack type, ``heal`` the mean of her
    landed heal-spell casts and ``cadence`` her measured seconds per cast
    (see FarmAnalyzer.observe_spells; caster_inputs). ``table`` is the
    server's spell table (spell_table), so the analyzer is told the spell
    only when the server knows it.

    Her combat style for the analyzer's encounter model: ``ranged-kite``
    while she trains with spells only (caster_kite holds one target at
    range and steps away), else ``melee``: her weapon fights one target in
    place, and melee_kite steps away only from a lone pursuer, standing
    when another hostile is close (KITE_CROWD_RADIUS). A fielded build's
    own profile and style (``aoe-kite`` for an area spell) are
    build_profile's, for the encounter runs only.
    """
    state = client.state
    weapon = state.items.get(state.equipment.get(c.EQUIP_WEAPON, 0))
    if weapon is None or not getattr(weapon, "required_skill_tag", 0):
        return None
    skill = state.items.get(weapon.required_skill_tag)
    if skill is None or skill.item_type != c.TYPE_SKILL:
        return None
    school = skill.name.casefold()
    attack = WEAPON_SCHOOLS.get(school)
    stats = state.stats
    try:
        skill_level = int(skill.extra.get("level", 0) or 0)
        damage = int(stats.get("dam", 0) or 0)
        weapon_class = int(stats.get("wc", 0) or 0)
        weapon_speed = float(stats.get("weapon_speed", 0) or 0)
        character_level = int(stats.get("level", 0) or 0)
        max_health = int(stats.get("maxhp", 0) or 0)
        speed = float(stats.get("speed", 0) or 0)
        armour_class = int(stats.get("ac", 0) or 0)
    except (TypeError, ValueError):
        return None
    if (attack is None or skill_level < 1 or damage < 1 or weapon_speed <= 0 or
            character_level < 1 or max_health < 1 or speed <= 0):
        return None
    protections = tuple(sorted(
        (name.replace("_", ""), max(-100, min(100, int(value))))
        for index, name in enumerate(c.ATTACK_NAMES)
        for value in (state.protections.get(index, 0),)
        if value))
    if launcher_readied(state) and (shield := shield_stats(client)) is not None:
        # A readied launcher takes her shield off her sheet (_without_shield):
        # her ordinary profile keeps it, or each bow kill would rank anew.
        armour_class += shield.ac
        protections = _shifted_protections(protections, shield, 1)
    # Training Wizardry, every hit is the spell (kill XP is split by damage
    # share), so it is ranked at that skill's level on spots that send one
    # monster at a time, killing with the spell's damage and mana. Until a
    # cast has been observed, the weapon stands in. Otherwise she fights one
    # target at a time, so spots are capped at SINGLE_TARGET_MAX_AGGRO_PACK.
    # The ranking uses this ordinary profile unless the operator fields a
    # caster build on every spot (FarmAnalyzer.ranking_profile); a fielded
    # build's own (build_profile) is otherwise for its encounter runs only.
    max_aggro_pack = SINGLE_TARGET_MAX_AGGRO_PACK
    caster: dict[str, Any] = {}
    spells_only = False
    training, spell_name, _ = automatic_training_plan(state)
    trained_level = owned_skill_level(state, training) if training else 0
    if trained_level >= 1:
        school, skill_level, max_aggro_pack = training, trained_level, 1
        spell = next((item for item in state.inventory
                      if item.item_type == c.TYPE_SPELL and
                      item.name.casefold() == spell_name), None)
        try:
            cost = int(spell.extra.get("cost", 0) or 0) if spell else 0
            regen = float(stats.get("regen_sp", 0) or 0)
            maxsp = int(stats.get("maxsp", 0) or 0)
        except (TypeError, ValueError):
            cost, regen, maxsp = 0, 0.0, 0
        heal_costs = [
            int(item.extra.get("cost", 0) or 0) for item in state.inventory
            if item.item_type == c.TYPE_SPELL and "heal" in item.name.casefold() and
            int(item.extra.get("cost", 0) or 0) > 0]
        offence = maxsp - min(heal_costs, default=0) * 3
        # As FarmTask.spell_only_training: she casts from range (caster_kite)
        # once the spell fits beyond the healing reserve, even before a hit
        # of it has been sampled; otherwise her weapon trains.
        spells_only = spell is not None and (maxsp <= 0 or cost <= offence)
        if (spell_damage > 0 and spell_attack in SPELL_ATTACKS and
                0 < cost <= offence and regen > 0):
            caster = dict(
                spell_damage=round(spell_damage, 1), mana_cost=cost,
                mana_regen=round(regen, 3), spell_attack=spell_attack,
                **caster_inputs(state, spell_name, cadence, heal, table or {}))
    swing = SPELL_CAST_DELAY if spells_only else weapon_speed
    style = RANGED_KITE_STYLE if spells_only else MELEE_STYLE
    return CombatProfile(
        skill=school, skill_level=skill_level, attack=attack, damage=damage,
        weapon_class=weapon_class, weapon_speed=round(weapon_speed, 3),
        character_level=character_level, max_health=max_health,
        speed=round(speed, 3), armour_class=armour_class, protections=protections,
        max_aggro_pack=max_aggro_pack,
        combat_style=style,
        healing_per_second=healing_rate(state, heal, swing), **caster)


def carried_crystal(state) -> tuple[int, int]:
    """Her mana crystal's (capacity, stored mana) once examined, else (0, 0):
    the largest one she carries and has paid for, as tasks.ManaCrystal
    banks and draws (its examine and applies keep them in its extras).
    Without food, where food matters (hunger.food_obsolete), she cannot
    bank it (mana regenerates only with food; bank_mana_crystal), so its
    capacity is then only what it holds."""
    best = (0, 0)
    for item in state.inventory:
        if item.item_type != c.TYPE_POWER_CRYSTAL or item.flags & c.ITEM_UNPAID:
            continue
        try:
            capacity = int(item.extra.get("crystal_capacity", 0) or 0)
            stored = int(item.extra.get("crystal_stored", 0) or 0)
        except (TypeError, ValueError):
            continue
        if capacity > best[0]:
            best = (capacity, max(0, min(stored, capacity)))
    from .hunger import food_obsolete

    try:
        fed = int(state.stats.get("food", 1) or 0) > 0 or food_obsolete(state)
    except (TypeError, ValueError):
        fed = True
    return best if fed else (best[1], best[1])


def caster_inputs(state, spell: str, cadence: float, heal: float,
                  table: dict[str, tuple[int, int]]) -> dict[str, Any]:
    """Her measured caster inputs, shared by her Wizardry training profile
    (combat_profile) and a fielded caster build's (build_profile).

    - the spell, when the server's table knows it (the analyzer's --spell);
    - seconds per cast: her measured cadence (``cadence``), or the server's
      CAST_DELAY_FALLBACK before one is measured;
    - her whole bar and the healing reserve FarmTask keeps from offence
      (three casts of her cheapest heal spell, tasks.healing_mana_reserve);
    - her mana crystal's capacity and current charge (carried_crystal);
    - her base health regeneration (the client's regen_hp), and the
      health share she rests to between pulls (FarmTask.PULL_REST_HEALTH);
    - her heal spell: the mean HP of her landed casts (``heal``), its mana
      cost, and a cast's seconds: the same action timer as the spell's.
    """
    stats = state.stats
    try:
        maxsp = int(stats.get("maxsp", 0) or 0)
        regen_hp = float(stats.get("regen_hp", 0) or 0)
    except (TypeError, ValueError):
        maxsp, regen_hp = 0, 0.0
    heal_costs = [int(item.extra.get("cost", 0) or 0) for item in state.inventory
                  if item.item_type == c.TYPE_SPELL and "heal" in item.name.casefold() and
                  int(item.extra.get("cost", 0) or 0) > 0]
    heal_cost = min(heal_costs, default=0)
    delay = round(cadence, 3) if cadence > 0 else CAST_DELAY_FALLBACK
    capacity, charge = carried_crystal(state)
    from .tasks import FarmTask

    return dict(
        spell=spell if spell in table else "", cast_delay=delay,
        max_mana=maxsp, mana_reserve=heal_cost * 3,
        mana_crystal=capacity, crystal_charge=charge,
        health_regen=round(max(0.0, regen_hp), 3),
        rest_health=FarmTask.PULL_REST_HEALTH,
        heal_amount=round(heal, 1) if heal > 0 and heal_cost else 0.0,
        heal_cost=heal_cost, heal_delay=delay if heal > 0 and heal_cost else 0.0,
        meditation=any(item.item_type == c.TYPE_SKILL and
                       item.name.casefold() == "meditation"
                       for item in state.inventory))


# The most monsters at once an AoE caster's profile allows (the analyzer's
# --max-aggro-pack); whether her bar can kill them is judged per spot from
# the rating (spot_affordable).
AOE_MAX_PACK = 6
# The attack type of each damage spell, for a provisional estimate before
# a hit of it is sampled (her own hits replace it).
SPELL_ATTACK_BY_NAME = {
    "firestorm": "fire", "icestorm": "cold", "frost nova": "cold",
    "firebolt": "fire", "frostbolt": "cold", "lightning": "electricity",
    "forked lightning": "electricity", "magic bullet": "magic",
    "bullet storm": "magic", "bullet swarm": "magic", "magic missile": "magic",
    "meteor": "fire", "meteor swarm": "fire", "asteroid": "cold",
}
# Swarms fire several copies of a child spell (server/spell_util.c
# fire_swarm): no estimate from their own table entry, only sampled hits,
# and the child's reach.
SWARM_SPELLS = frozenset({"bullet storm", "bullet swarm", "meteor swarm", "frost nova"})
SWARM_RADIUS = 3
# Spells that strike every monster in their reach (builds.AREA_SPELLS).
AREA_SPELL_NAMES = frozenset({"firestorm", "icestorm", "bullet storm", "bullet swarm",
                              "meteor swarm", "frost nova"})
# The Pow bonus to spell damage (server/spell_util.c spell_dam_bonus).
SPELL_DAM_BONUS = (
    -2.5, -2.0, -1.75, -1.5, -1.25, -1.0, -0.5, -0.5, -0.5, -0.25, -0.25,
    0.0, 0.0, 0.0, 0.0, 0.0, 0.15, 0.25, 0.4, 0.5, 0.65,
    0.75, 0.85, 0.95, 1.10, 1.30, 1.45, 1.55, 1.65, 1.80, 2.0)
# One entry of the server's spell table (include/spellist.h): id, name, sp,
# time, scrolls, charges, range, value_mul, bdam, bdur.
_SPELL_ENTRY = re.compile(
    r'\{"spell_\w+",\s*"([^"]+)",\s*(-?\d+),\s*(-?\d+),\s*(-?\d+),\s*(-?\d+),'
    r'\s*(-?\d+),\s*(-?[\d.]+),\s*(-?\d+),\s*(-?\d+),')


@functools.lru_cache(maxsize=4)
def spell_table(server_root: str) -> dict[str, tuple[int, int]]:
    """Each spell's base damage and base duration or range (bdam, bdur)
    from the pinned server's include/spellist.h; {} when unreadable."""
    try:
        text = (Path(server_root) / "include" / "spellist.h").read_text(errors="replace")
    except OSError:
        return {}
    return {match.group(1).casefold(): (int(match.group(8)), int(match.group(9)))
            for match in _SPELL_ENTRY.finditer(text)}


def estimated_spell_damage(state, spell: str, table: dict[str, tuple[int, int]]) -> float:
    """The server's average damage per hit of a spell at her Wizardry and
    Pow (server/spell_util.c SP_level_dam_adjust): bdam x LEVEL_DAMAGE
    (0.75 + level / 4) x (1 + the Pow bonus), rolled between 80% (plus a
    half) and all of it; her spell path's multiplier is taken as 1. 0 for
    a spell the table lacks."""
    bdam = table.get(spell, (0, 0))[0]
    level = owned_skill_level(state, "wizardry spells")
    if bdam <= 0 or level < 1 or spell in SWARM_SPELLS:
        return 0.0
    try:
        power = min(30, int(state.stats.get("pow", 0) or 0))
    except (TypeError, ValueError):
        return 0.0
    if power <= 0:
        # Her stats have not arrived: no estimate yet.
        return 0.0
    dam = max(1.0, bdam * (0.75 + level * 0.25) * (1.0 + SPELL_DAM_BONUS[power]))
    # rndm(int(0.8 x dam + 0.5), int(dam)): both bounds truncate.
    return round((int(dam * 0.8 + 0.5) + int(dam)) / 2.0, 1)


def build_profile(client, build: str, spell: str, base: "CombatProfile",
                  samples: dict[str, list[int]], attacks: dict[str, str],
                  table: dict[str, tuple[int, int]] | None = None, *,
                  cadence: dict[str, list[float]] | None = None,
                  heal: float = 0.0) -> "CombatProfile | None":
    """Her profile fighting with a build (builds.py), for its encounter
    run; None when her real numbers cannot describe it, and then autoplay
    never fields it on its rating.

    - melee: her ordinary profile (combat_profile), whose style is her
      kit's.
    - single / aoe: the build's spell: the mean of her observed hits of
      it (``samples``, FarmAnalyzer.observe_spells; the analyzer counts
      the hits a cast lands), or before one is sampled the server
      formula's estimate from ``table`` (estimated_spell_damage;
      ``damage_estimated``); its SP cost, her SP regeneration, her bar,
      its healing reserve (three casts of her cheapest heal), her crystal,
      health regeneration, heal spell (``heal``: her landed heals' mean)
      and measured cadence (``cadence``, gaps per spell; caster_inputs),
      cast with spells only. A single-target caster takes one monster at a
      time (pack 1, as Wizardry training does); an AoE caster up to
      AOE_MAX_PACK, with the spell's reach as --aoe-radius (half its base
      range: a 90-degree cone that deep covers about a circle half as
      wide). Whether her bar and crystal kill a spot's monsters is judged
      from its rating (spot_affordable).
    - bow: whole kills with the short bow she trains with
      (builds.training_kit), else with her launcher, standing where she is
      as in melee: the arrow's damage at her archery level
      (arrow_get_damage), its to-hit (arrow_get_wc), the launcher's delay
      and the arrow's, and no shield, which a two-handed launcher takes off
      (living.c). None while her shield's own numbers are unknown.
    """
    state = client.state
    stats = state.stats
    if build == "melee":
        return base
    try:
        regen = float(stats.get("regen_sp", 0) or 0)
        maxsp = int(stats.get("maxsp", 0) or 0)
    except (TypeError, ValueError):
        return None
    if build in ("single", "aoe"):
        table = table or {}
        item = next((item for item in state.inventory
                     if item.item_type == c.TYPE_SPELL and item.name.casefold() == spell), None)
        hits = samples.get(spell) or []
        attack = attacks.get(spell, "") if hits else SPELL_ATTACK_BY_NAME.get(spell, "")
        damage = mean(hits) if hits else estimated_spell_damage(state, spell, table)
        if item is None or damage <= 0 or attack not in SPELL_ATTACKS or regen <= 0:
            return None
        cost = int(item.extra.get("cost", 0) or 0)
        heal_costs = [int(other.extra.get("cost", 0) or 0) for other in state.inventory
                      if other.item_type == c.TYPE_SPELL and
                      "heal" in other.name.casefold() and
                      int(other.extra.get("cost", 0) or 0) > 0]
        offence = maxsp - min(heal_costs, default=0) * 3
        if cost <= 0 or cost > offence:
            return None
        level = owned_skill_level(state, "wizardry spells")
        if level < 1:
            return None
        area = build == "aoe"
        if area and spell not in table:
            # Without the server's table its reach is unknown: not rated.
            return None
        reach = table.get(spell, (0, 0))[1] if area else 0
        gaps = (cadence or {}).get(spell) or ()
        inputs = caster_inputs(state, spell, statistics.median(gaps) if gaps else 0.0,
                               heal, table)
        return dataclasses.replace(
            base, skill="wizardry spells", skill_level=level,
            max_aggro_pack=AOE_MAX_PACK if area else 1,
            spell_damage=damage, mana_cost=cost,
            mana_regen=round(regen, 3), spell_attack=attack,
            combat_style="aoe-kite" if area else RANGED_KITE_STYLE,
            aoe_radius=(0 if not area else SWARM_RADIUS if spell in SWARM_SPELLS
                        else max(1, math.ceil(reach / 2))),
            # Her crystal refills the bar mid-fight (tasks.ManaCrystal draws
            # when a cast is unaffordable; she banks it before each pull).
            bar_casts=(offence + inputs["mana_crystal"]) / cost,
            damage_estimated=not hits, **inputs)
    if build == "bow":
        from . import builds
        from .equipment import (ARROW_REFERENCE_DELAY, DAM_BONUS, _table,
                                item_effective_stats)
        kit = builds.training_kit(state)
        if kit is not None:
            bow, skill, ammo = kit[0], builds.BOW_TRAINING_SKILL, kit[1][0]
        else:
            found = builds.launcher(state)
            if found is None:
                return None
            bow, skill, _ = found
            ammo = next((item for item in state.inventory
                         if item.item_type == c.TYPE_ARROW and
                         not item.flags & (c.ITEM_CURSED | c.ITEM_DAMNED | c.ITEM_UNPAID) and
                         any(word in item.name.casefold()
                             for word in builds.AMMO_WORDS[skill])), None)
        try:
            launched = item_effective_stats(client, bow)
            fired = item_effective_stats(client, ammo) if ammo is not None else None
        except Exception:  # No examine or archetype data.
            return None
        level = owned_skill_level(state, skill)
        if launched is None or fired is None or level < 1 or not launched.delay:
            return None
        shield = shield_stats(client)
        if shield is None and state.items.get(state.equipment.get(c.EQUIP_SHIELD, 0)) is not None:
            return None
        # LEVEL_DAMAGE, her Strength's share and the better condition of the
        # two (arrow_get_damage), rounded down.
        damage = int((launched.missile_dam + fired.missile_dam) * (0.75 + 0.25 * level) *
                     (1.0 + _table(DAM_BONUS, int(stats.get("str", 0) or 0)) / 10.0) *
                     min(100, max(bow.condition, ammo.condition)) / 100.0)
        if damage < 1:
            return None
        return dataclasses.replace(
            base, skill=skill, skill_level=level, attack="pierce", damage=damage,
            weapon_class=ARROW_WEAPON_CLASS,
            weapon_speed=round(launched.delay + ARROW_REFERENCE_DELAY, 3),
            armour_class=base.armour_class - (shield.ac if shield is not None else 0),
            protections=(_shifted_protections(base.protections, shield, -1)
                         if shield is not None else base.protections),
            max_aggro_pack=SINGLE_TARGET_MAX_AGGRO_PACK, spell_damage=0.0,
            cast_delay=0.0, mana_cost=0, mana_regen=0.0, max_mana=0, spell_attack="",
            combat_style=MELEE_STYLE, spell="", mana_reserve=0, mana_crystal=0,
            crystal_charge=0, health_regen=0.0, heal_amount=0.0, heal_cost=0,
            heal_delay=0.0, rest_health=0.0)
    return None


def spot_affordable(profile: "CombatProfile", rating: dict) -> bool | None:
    """Whether her bar kills the spot's monsters with a caster build: the
    casts one kill takes there (the rating's average kill time over her
    cast delay, rounded up; an area cast hits the whole pack, so that is
    also the pack's) against the casts her bar beyond the healing reserve
    and her mana crystal pay (bar_casts) plus what her SP regenerates over
    those casts. The analyzer reports only the average monster's kill, not
    the toughest's. None when the rating lacks those fields; True for a
    build without spells."""
    if profile.mana_cost <= 0:
        return True
    # The spell path's kill time is its casts x the cast delay (the
    # analyzer reports no attack rate for it).
    seconds = _number(rating.get("avg_kill_seconds"))
    if (seconds is None or not math.isfinite(seconds) or seconds <= 0 or
            profile.cast_delay <= 0):
        return None
    needed = math.ceil(seconds / profile.cast_delay - 1e-9)
    # Her SP regenerates between the casts: over needed - 1 delays.
    regenerated = (profile.mana_regen * max(0, needed - 1) * profile.cast_delay /
                   profile.mana_cost)
    return profile.bar_casts + regenerated >= needed


class _SpellRefused(RuntimeError):
    """The analyzer refused the --spell it was given (FarmAnalyzer.refused_spells)."""


class _OriginRejected(RuntimeError):
    """The analyzer refused the approach origin map (tools cli.py raises
    ``SystemExit("unknown approach origin map: ...")``, exit status 1)."""


ORIGIN_REJECTED_TEXT = "unknown approach origin map"


class FarmAnalyzer:
    """Owns at most one background analyzer process and its latest ranking."""

    # Never re-run more often than this, however much the profile changes.
    MIN_INTERVAL_SECONDS = 600.0
    # Re-run an unchanged profile after this long.
    REFRESH_SECONDS = 6 * 3600.0
    # After a failure, retry no sooner than this.
    RETRY_SECONDS = 900.0
    TIMEOUT_SECONDS = 900.0
    # A new ranking waits this long for a running encounter run before it
    # cancels it (_cancel_encounters), so re-rankings at MIN_INTERVAL_SECONDS
    # never cancel every encounter run, while a hung one holds the ranking
    # up for at most this long. Live, a ranking run took 18 s with her
    # melee profile; in a replay of her state with --min-xp-fraction 0
    # (nice'd, one run at a time) her melee ranking and encounter runs took
    # 50 and 58 s, the Firestorm build's 273 and 275 s (482 candidates).
    ENCOUNTER_GRACE_SECONDS = 600.0
    # Results kept per objective. Raw rankings list every permutation of a
    # circuit: at Sera's level 36 profile the XP view holds 23 Underground
    # City circuits behind one dangerous entrance (and one unreachable spot)
    # before the first spot with a safe approach, at rank 25, so ten would
    # leave autoplay nothing safe to prefer.
    TOP = 40
    # The safety view is kept deeper (SAFETY_TOP), so the cure-funding farm
    # (navigation._analyzer_farm_choice) can reach the genuinely safer
    # spots. Its score is her maximum health over a spot's danger, capped at
    # 1, so every spot whose danger stays under her health ties at 1, and
    # the analyzer orders the ties by its balanced score. Live, on
    # 2026-11-23 (level 36, 322 health), 126 of 199 ranked spots tied at 1;
    # the first 40 were all Burnt Forest permutations at danger 71 to 126,
    # while the Underground City's outer maps, Hemlock Cave and Eld Woods
    # Island (danger 36 to 66) ranked 60th to 125th. A kit hazard on the
    # Burnt Forest rejected all 40, and she waited for a spot for good.
    # The analyzer scores every candidate in every run, so a deeper list
    # costs only its JSON (about 14 MB at 199 spots, every view at that
    # depth, parsed off the event loop); the other views are cut back to
    # TOP once it is read.
    SAFETY_TOP = 250
    # Circuits of one area (the analyzer's region and name) kept per view
    # but safety. The raw views list every permutation of a circuit: live,
    # on 2026-11-24, the XP view's first 40 were all Burnt Forest circuits,
    # every one rated hazardous for her kit, so she farmed the least
    # dangerous of them 49 map transitions away while the Underground
    # City's outer maps, Hemlock Cave and Eld Woods Island ranked 60th to
    # 125th. Capping the circuits per area leaves room for other areas; it
    # does not ensure that a kept circuit avoids a map that failed (live,
    # every Burnt Forest circuit shared one).
    AREA_CIRCUITS = 3
    # The encounter run lists every scored candidate in ``results`` (each
    # view and the results are cut at --top), so every ranked spot finds
    # its rating: about 200 candidates at her level.
    ENCOUNTER_TOP = 5000

    def __init__(self, analyzer_root: Path, content_root: Path, server_root: Path, *,
                 python: str = sys.executable,
                 clock: Callable[[], float] = time.time) -> None:
        self.analyzer_root = Path(analyzer_root)
        self.content_root = Path(content_root)
        self.server_root = Path(server_root)
        self.python = python
        self.clock = clock
        self.status = "idle"
        self.error = ""
        self.profile: CombatProfile | None = None
        # The approach origin (her savebed map) the current report was
        # ranked from; empty for the analyzer's default origins.
        self.origin = ""
        # Origins the analyzer rejected; their runs use the default origins.
        self.rejected_origins: set[str] = set()
        self.report: dict | None = None
        self.started_at = 0.0
        self.finished_at = 0.0
        # When the current report was produced; failures never move it.
        self.reported_at = 0.0
        self.duration = 0.0
        self.runs = 0
        self._last_attempt_at = 0.0
        # The latest run ranked for her weakened by depletion (poll).
        self._ranked_weakened = False
        self._task: asyncio.Task | None = None
        self._process: asyncio.subprocess.Process | None = None
        # Raw damage of her recent damage-spell hits, their attack type, the
        # spell they came from and the next message position to read.
        self.spell_samples: list[int] = []
        self.spell_attack = ""
        self.spell_name = ""
        # The merged encounter run: its task and process, why it last
        # failed ("" when it did not), when it last started, the profile it
        # rated and the ranking (report_generation) it was merged into.
        self._encounter_task: asyncio.Task | None = None
        self._encounter_process: asyncio.subprocess.Process | None = None
        self.encounter_error = ""
        self._encounter_attempt_at = 0.0
        # When the running encounter run (merged or per build) started.
        self._encounter_started_at = 0.0
        self.encounter_profile: CombatProfile | None = None
        self.encounter_generation = -1
        # Whether a merged encounter run has rated any spot since she
        # started (the verdict then stops passing unrated spots).
        self.ratings_known = False
        # Bumped each time a ranking run replaces the report.
        self.report_generation = 0
        # HP of her recent landed heal-spell casts (healing_rate).
        self.heal_samples: list[int] = []
        self._message_position = 0
        # Raw damage per hit and attack type of every damage spell she
        # cast, by spell (build_profile).
        self.samples_by_spell: dict[str, list[int]] = {}
        self.attack_by_spell: dict[str, str] = {}
        # Seconds between her consecutive casts of each spell in a fight
        # (her cadence, observe_spells), and the newest cast already read.
        self.gaps_by_spell: dict[str, list[float]] = {}
        self._last_cast_read: tuple | None = None
        # Whether the locked analyzer takes the server spell model's flags,
        # logged once; spells it refused are passed by their mean hit only.
        self.spell_model = analyzer_has_spell_model(self.analyzer_root)
        # Spell -> when the analyzer refused it; named again after
        # SPELL_REFUSAL_SECONDS (a new lock means a new process anyway).
        self.refused_spells: dict[str, float] = {}
        log.info("farming analyzer at %s: %s", self.analyzer_root,
                 "server spell model" if self.spell_model else
                 "legacy caster inputs (no server spell model)")
        # Loaded from and saved to her character memory (_load_samples).
        # The character whose samples are loaded ("" before any).
        self._samples_loaded = ""
        self._samples_saved = -1
        # Hits observed so far (saved when it moves).
        self._sample_count = 0
        self._samples_saved_at = float("-inf")
        # The encounter model's rating of every spot for each build she can
        # field, with that build's own profile (build_profile; the farm
        # circuit keeps the builds and their spells on the client as
        # ``fieldable_builds``, and the one she fields as ``active_build``):
        # build -> spot_key -> encounter fields and xp_hour. Only the run of
        # the build she fields is merged into the ranking (the verdict); the
        # others feed the build choice (builds.choose). A build whose
        # profile her real numbers cannot describe is not rated. Per build:
        # the ranking it rated, when it last started and why it last failed.
        self.style_ratings: dict[str, dict[tuple, dict]] = {}
        # The build the merged encounter run last rated for:
        # another build she fields re-runs it.
        self.encounter_key = "melee"
        self.style_generation: dict[str, int] = {}
        self._style_attempt_at: dict[str, float] = {}
        self.style_errors: dict[str, str] = {}
        # The profile each build was last rated with (_build_inputs_changed).
        self._style_profiles: dict[str, CombatProfile] = {}

    @classmethod
    def from_bundle(cls, installed: dict, **kwargs) -> "FarmAnalyzer":
        return cls(installed["analyzer"], installed["source"],
                   installed["classic_server"] / "src", **kwargs)

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def approach_origin(self, state) -> str:
        """Where her trips start, if known and in the locked content, else "".

        That is her savebed map, or for an apartment savebed its recorded
        return: an apartment is left only through a script, which the
        analyzer's walk does not follow, so from inside it every spot would
        be unreachable (as navigation.route_death_origin judges reach). The
        analyzer rejects an unknown origin map, so a savebed outside the
        content, an apartment without a recorded return, an origin the
        analyzer already rejected, or none yet fall back to its default
        origins.
        """
        path = str(getattr(state, "savebed_map", "") or "")
        if "/apartments/" in path:
            back = (getattr(state, "apartment_returns", {}) or {}).get(path)
            path = str(back[0]) if back else ""
        if path in self.rejected_origins:
            return ""
        relative = Path(path.lstrip("/"))
        if (not path.startswith("/") or ".." in relative.parts or
                not relative.parts or
                not (self.content_root / "maps" / relative).is_file()):
            return ""
        return path

    def command(self, profile: CombatProfile, origin: str = "", *,
                styled: bool = False) -> list[str]:
        """The isolated analyzer invocation for one profile.

        With an ``origin`` (her savebed map) the approach to every spot is
        judged from there alone, as she actually travels. ``styled`` is the
        encounter run (CombatProfile.arguments).
        """
        refused = self.refused_spells.get(profile.spell)
        if refused is not None and self.clock() - refused < self.SPELL_REFUSAL_SECONDS:
            profile = dataclasses.replace(profile, spell="")
        bootstrap = (
            "import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); "
            "sys.argv[0] = 'farming_analyzer'; "
            "runpy.run_module('farming_analyzer', run_name='__main__', alter_sys=True)")
        command = [
            self.python, "-E", "-s", "-c", bootstrap, str(self.analyzer_root),
            *profile.arguments(styled, spell_model=self.spell_model),
            "--content-root", str(self.content_root),
            "--server-root", str(self.server_root),
            "--ranking", "all",
            "--top", str(self.ENCOUNTER_TOP if styled else max(self.TOP, self.SAFETY_TOP)),
            "--json",
            "--unreachable-approach-safety", f"{UNREACHABLE_APPROACH_SAFETY:g}",
            # Both runs score the same candidates, so every ranked spot
            # finds its encounter rating.
            "--min-xp-fraction", f"{MIN_XP_FRACTION:g}",
        ]
        if origin:
            command += ["--approach-origin", origin, "--approach-origins-only"]
        nice = shutil.which("nice")
        return [nice, "-n", "10", *command] if nice else command

    def due(self, profile: CombatProfile | None, origin: str = "") -> bool:
        if profile is None or self.running:
            return False
        now = self.clock()
        if (self.encounter_running and
                now - self._encounter_started_at < self.ENCOUNTER_GRACE_SECONDS):
            # A running encounter run finishes first (the verdict needs its
            # ratings); only one past ENCOUNTER_GRACE_SECONDS is cancelled.
            return False
        if now - self._last_attempt_at < self.MIN_INTERVAL_SECONDS and self.runs:
            return False
        if self.status == "failed":
            # A failed run is retried on its own backoff, whatever the age or
            # profile of the report it failed to replace.
            return now - self._last_attempt_at >= self.RETRY_SECONDS
        if self.report is None:
            return True
        return (profile.materially_differs(self.profile, self.spell_model) or
                origin != self.origin or
                now - self.reported_at >= self.REFRESH_SECONDS)

    def observe_spells(self, client) -> None:
        """Record the raw damage of her damage spell from her own hit text,
        the HP of each heal-spell cast that lands (healing_rate), and her
        cadence: the seconds between consecutive casts of one spell, kept
        when within CADENCE_MIN_SECONDS to CADENCE_MAX_SECONDS (a fight's
        rotation, its steps included; a longer gap is a pause).

        Only hit text within a few seconds of her own offensive cast counts,
        so elemental melee (rings of fire and the like) is never sampled.
        A heal counts only when her latest FIRE or APPLY, at most
        HEAL_ATTRIBUTION_SECONDS before the server's answer, fired a
        healing spell she knows.
        """
        state = client.state
        entries = state.messages_since(self._message_position)
        self._message_position = state.message_count
        casts = list(getattr(client, "offensive_casts", ()))
        # The casts after the newest one already read (by identity, so a
        # wall-clock step never hides new ones; all of them once it has
        # left the bounded deque).
        start = next((index for index in range(len(casts) - 1, -1, -1)
                      if casts[index] == self._last_cast_read), 0)
        # Her FIREs and APPLYs: any between two casts (a heal, a crystal
        # draw, a cast that was not committed, such as a defence's) took the
        # action timer too, so that gap is not her cadence. Each cast's own
        # FIRE is recorded just before it is committed (client.fire, then
        # FarmTask.commit_offensive_spell), so it is the one FIRE of that
        # spell inside the gap's last OWN_FIRE_SECONDS that does not count.
        actions = sorted(
            (float(record.get("time", 0) or 0), str(record.get("action")),
             str(record.get("detail", "")).casefold())
            for record in list(getattr(client, "action_history", ()) or ())
            if isinstance(record, dict) and record.get("action") in ("fire", "apply"))
        for (earlier_at, earlier), (cast_at, name) in zip(casts[start:], casts[start + 1:]):
            gap = cast_at - earlier_at
            if name != earlier or not CADENCE_MIN_SECONDS <= gap <= CADENCE_MAX_SECONDS:
                continue
            between = [entry for entry in actions if earlier_at < entry[0] < cast_at]
            own = next((entry for entry in reversed(between)
                        if entry[1] == "fire" and entry[2].startswith(name + " ") and
                        cast_at - entry[0] <= self.OWN_FIRE_SECONDS), None)
            if own is not None:
                between.remove(own)
            if not between:
                self.gaps_by_spell[name] = (
                    self.gaps_by_spell.pop(name, []) + [round(gap, 3)])[-CADENCE_SAMPLES:]
                self._sample_count += 1
        if casts:
            self._last_cast_read = casts[-1]
        heal_spells = {item.name.casefold() for item in state.inventory
                       if item.item_type == c.TYPE_SPELL and
                       "heal" in item.name.casefold()}
        # Her FIREs and APPLYs, newest last: a heal answer belongs to the
        # latest one before it, and counts only if that FIRE cast a
        # healing spell (an applied potion or scroll does not).
        oldest = min((float(entry[0]) for entry in entries), default=0.0)
        orders = [(float(record.get("time", 0) or 0), record.get("action"),
                   str(record.get("detail", "")).casefold())
                  for record in list(getattr(client, "action_history", ()) or ())
                  if isinstance(record, dict) and
                  record.get("action") in ("fire", "apply") and
                  float(record.get("time", 0) or 0) >= oldest - HEAL_ATTRIBUTION_SECONDS]
        for timestamp, _, _, text in entries:
            text = str(text).strip()
            healed = HEALED_TEXT.match(text)
            if healed and heal_spells:
                order = next((entry for entry in reversed(orders)
                              if 0.0 <= timestamp - entry[0] <= HEAL_ATTRIBUTION_SECONDS),
                             None)
                if (order is not None and order[1] == "fire" and
                        any(order[2].startswith(name + " ") or order[2] == name
                            for name in heal_spells) and int(healed.group(1)) > 0):
                    self.heal_samples = (
                        self.heal_samples + [int(healed.group(1))])[-HEAL_SAMPLES:]
                    self._sample_count += 1
                continue
            spell = next((
                name for cast_at, name in reversed(casts)
                if 0.0 <= timestamp - cast_at <= SPELL_HIT_WINDOW_SECONDS), "")
            if not spell:
                continue
            if spell != self.spell_name:
                self.spell_name = spell
                self.spell_samples = []
                self.spell_attack = ""
            match = HIT_TEXT.match(text)
            if match is None:
                continue
            attack = match.group(3).casefold()
            attack = SPELL_ATTACK_ALIASES.get(attack, attack)
            if attack not in SPELL_ATTACKS:
                continue
            raw = int(match.group(1)) - int(match.group(2))
            if raw > 0:
                self.spell_samples = (self.spell_samples + [raw])[-SPELL_SAMPLES:]
                # Re-inserted, so the most recently cast spells are last
                # (her memory keeps the newest, builds.load_spell_samples).
                self.samples_by_spell[spell] = (
                    self.samples_by_spell.pop(spell, []) + [raw])[-SPELL_SAMPLES:]
                self._sample_count += 1
                self.attack_by_spell[spell] = attack
                self.spell_attack = attack

    def poll(self, client) -> bool:
        """Start a background analysis if the live profile calls for one.

        A ranking made while depletion weakened her is replaced right after
        the cure, whatever the interval. Live, on 2026-12-24, one started a
        minute after her death ranked for ten lost stat points, and for ten
        minutes after the cure she headed for a spot worth a quarter of her
        best."""
        from .navigation import depleted_for_temple

        self._load_samples(client, save=False)
        self.observe_spells(client)
        self._load_samples(client)
        # Only samples of the spell the training plan casts describe it,
        # kept per spell: a fielded caster's other spell never resets them.
        planned = automatic_training_plan(client.state)[1]
        observed = self.samples_by_spell.get(planned) or []
        gaps = self.gaps_by_spell.get(planned) or []
        weakened = depleted_for_temple(client.state)
        if self._ranked_weakened and not weakened:
            # Once: nothing rated for the weakened profile is waited for.
            self._ranked_weakened = False
            self._last_attempt_at = float("-inf")
            self._cancel_encounters()
        ordinary = combat_profile(
            client, mean(observed), self.attack_by_spell.get(planned, ""),
            mean(self.heal_samples),
            cadence=statistics.median(gaps) if gaps else 0.0,
            table=spell_table(str(self.server_root)))
        if ordinary is None:
            if self.report is None and not self.running:
                self.status = "unsupported"
                self.error = "no melee weapon school to simulate"
            return False
        profile = self.ranking_profile(client, ordinary)
        origin = self.approach_origin(client.state)
        if not self.due(profile, origin):
            return self._poll_encounters(client, ordinary)
        # A new ranking would drop an encounter run's result anyway: stop
        # one past its grace (due) so the two never share her host's cores.
        self._cancel_encounters()
        self._last_attempt_at = self.clock()
        self._ranked_weakened = weakened
        # Report the run as soon as it is scheduled, not when it first runs.
        self.status = "running"
        self.error = ""
        self.started_at = self._last_attempt_at
        self.runs += 1
        self._task = asyncio.get_running_loop().create_task(self._run(profile, origin))
        return True

    # Builds whose own profile the ranking run uses while the operator
    # fields them on every spot (ranking_profile): the caster builds,
    # which fight with their spell alone (FarmTask.fielded_caster). The bow
    # build pulls with the launcher and then fights with her weapon, so her
    # ordinary profile still ranks for it.
    RANKED_BUILDS = ("aoe", "single")

    def ranking_profile(self, client, ordinary: CombatProfile) -> CombatProfile:
        """The profile the ranking run ranks for: while the operator has
        chosen a caster build for every spot (GameState.build_choices,
        builds.EVERY_SPOT; owner decision, 2026-12-05) and she can field
        it (ranking_build), that build's own profile (build_profile:
        its spell's damage, cost, her SP and regeneration, its pack and
        reach), so the spots she ranks are rated for the spell she fights
        with everywhere; otherwise, or while her numbers cannot describe
        the build, her ordinary profile (combat_profile). The build is the
        operator's standing choice, never the one fielded on the current
        spot, so the ranking never follows its own pick. Live, on
        2026-12-05, every spot was set to the AoE build (Firestorm) while
        the ranking still rated her slash weapon: it ranked 15 spots of
        monster level 39 to 46, which her Firestorm (11 a hit at Wizardry
        15) rated 0.013 at best; ranked for the Firestorm build, the spots
        of level 11 to 25 it handles (Slime Tunnels, Strakewood and Eld
        Woods Island) rate 0.84 to 1."""
        build, spell = self.ranking_build(client)
        if not build:
            return ordinary
        return self._build_profile(client, build, spell, ordinary) or ordinary

    def ranking_build(self, client) -> tuple[str, str]:
        """The caster build the operator fields on every spot and its
        spell, when she can field it, else ("", ""). Judged from her own
        state (builds.build_spell, with the spell levels of the world graph
        on the client, ``world_graph``), not from the farm circuit's
        ``fieldable_builds``, which only a running analyzer circuit keeps:
        right after a restart, before any circuit has listed her builds,
        the first ranking already rates the build. Once a circuit has listed
        them, a build missing from that list is not ranked for (an explicit
        circuit lists none). Without a graph, the circuit's list."""
        from . import builds

        state = getattr(client, "state", None)
        choices = getattr(state, "build_choices", None) or {}
        build = choices.get(builds.EVERY_SPOT)
        if build not in self.RANKED_BUILDS:
            return "", ""
        listed = getattr(client, "fieldable_builds", None)
        if listed is not None and build not in listed:
            # A circuit has listed her builds without it (she cannot field
            # it, or an explicit circuit fields none): not ranked for it.
            return "", ""
        levels = getattr(getattr(client, "world_graph", None), "spell_levels", None)
        if callable(levels):
            spell = builds.build_spell(build, state, levels())
        else:
            spell = dict(getattr(client, "fieldable_builds", None) or {}).get(build, "")
        return (build, spell) if spell else ("", "")

    @property
    def encounter_running(self) -> bool:
        return self._encounter_task is not None and not self._encounter_task.done()

    def encounter_due(self, profile: CombatProfile | None) -> bool:
        """Whether the merged encounter run should rate the current
        ranking: never while either run is running, for a profile without a
        style, or before one heal has ever landed (her memory keeps them,
        _load_samples; healing_per_second 0 would
        rate every pull as unhealed and warn about nearly every spot). Then
        a new ranking, another style or healing 15% off (at most every
        MIN_INTERVAL_SECONDS) calls for one; a failed one is retried after
        RETRY_SECONDS."""
        if (profile is None or self.report is None or self.running or
                self.encounter_running or not profile.combat_style or
                profile.healing_per_second <= 0):
            return False
        elapsed = self.clock() - self._encounter_attempt_at
        if self.encounter_error:
            return elapsed >= self.RETRY_SECONDS
        if self.encounter_generation != self.report_generation:
            return True
        # The build she fields has its own measured inputs (cadence,
        # crystal, heal): their change re-rates it too.
        return (elapsed >= self.MIN_INTERVAL_SECONDS and (
            profile.encounters_differ(self.encounter_profile, self.spell_model) or
            profile.materially_differs(self.encounter_profile, self.spell_model)))

    # How long after her first ranking a farm waits for its ratings
    # (first_ratings_pending). Live, that run took 145 s after a restart.
    FIRST_RATINGS_SECONDS = 300.0

    def first_ratings_pending(self) -> bool:
        """Whether the first ranking since she started still waits for its
        encounter ratings. Until then every spot passes the verdict
        (farm_verdict_passes). Live, on 2026-12-28, she chose the Temple of
        Zechna two seconds after the ranking, and left it for the Brynknot
        Sewers 145 s later, once both were rated. Never after a failed run,
        without a landed heal (encounter_due starts none), or for longer than
        FIRST_RATINGS_SECONDS."""
        profile = self.profile
        return (self.report is not None and not self.ratings_known and
                self.encounter_generation < 0 and not self.encounter_error and
                profile is not None and bool(profile.combat_style) and
                profile.healing_per_second > 0 and
                self.clock() - self.reported_at < self.FIRST_RATINGS_SECONDS)

    def _cancel_encounters(self) -> None:
        """Kill a running encounter run's process and cancel its task. A
        process that has exited but is not reaped yet (returncode still
        None) raises ProcessLookupError on kill; it needs none."""
        process = self._encounter_process
        if process is not None and process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
        if self.encounter_running:
            self._encounter_task.cancel()

    # How long a spell the analyzer refused is passed by its mean hit only.
    SPELL_REFUSAL_SECONDS = 6 * 3600.0
    # How long before a cast's commit its own FIRE may be recorded
    # (observe_spells).
    OWN_FIRE_SECONDS = 1.0
    # Her per-spell samples are saved in her character memory at most this
    # often (client.set_spell_samples), and loaded from it once.
    SAMPLE_SAVE_SECONDS = 60.0

    def _load_samples(self, client, *, save: bool = True) -> None:
        """Her saved per-spell samples and landed heals, loaded once her
        character memory is (her name known), before this poll's hits are
        added; a new character starts from her own. Then saved at most every
        SAMPLE_SAVE_SECONDS. Without the heals no farm could be rated after
        a restart until one landed (encounter_due), and she chose her first
        farms unrated (live, 2026-12-23)."""
        state = getattr(client, "state", None)
        character = str(getattr(state, "player_name", "") or "")
        if not character:
            return
        if self._samples_loaded != character:
            self._samples_loaded = character
            self.samples_by_spell, self.attack_by_spell = {}, {}
            self.gaps_by_spell = {}
            self.heal_samples = list(getattr(state, "heal_samples", None) or ())
            self._samples_saved = -1
            saved = getattr(state, "spell_samples", None) or {}
            for spell, entry in saved.items():
                self.samples_by_spell[spell] = list(entry.get("hits", ()))
                self.attack_by_spell[spell] = str(entry.get("attack", ""))
                if entry.get("gaps"):
                    self.gaps_by_spell[spell] = list(entry["gaps"])
        if not save:
            return
        saver = getattr(client, "set_spell_samples", None)
        signature = self._sample_count
        if (saver is not None and signature != self._samples_saved and
                self.clock() - self._samples_saved_at >= self.SAMPLE_SAVE_SECONDS):
            self._samples_saved, self._samples_saved_at = signature, self.clock()
            saver({spell: {"hits": list(hits), "attack": self.attack_by_spell.get(spell, ""),
                           "gaps": list(self.gaps_by_spell.get(spell, ()))}
                   for spell, hits in self.samples_by_spell.items() if hits})
            if self.heal_samples and self.heal_samples != getattr(state, "heal_samples", None):
                client.set_heal_samples(self.heal_samples)

    def build_due(self, profile: CombatProfile | None, build: str) -> bool:
        """Whether another build (not the one she fields) should rate the
        current ranking: as encounter_due, once per ranking, after her own
        build's run, a failed one after RETRY_SECONDS."""
        if (profile is None or self.report is None or self.running or
                self.encounter_running or profile.healing_per_second <= 0 or
                self.encounter_generation != self.report_generation):
            return False
        if self.style_generation.get(build) == self.report_generation:
            return False
        elapsed = self.clock() - self._style_attempt_at.get(build, float("-inf"))
        return elapsed >= (self.RETRY_SECONDS if self.style_errors.get(build)
                           else self.MIN_INTERVAL_SECONDS)

    def _build_inputs_changed(self, build: str, styled: CombatProfile | None) -> bool:
        """Whether a rated build's own measured inputs (cadence, crystal,
        heal, ...) changed enough since its rating to re-rate it within the
        same ranking, at most every MIN_INTERVAL_SECONDS and never while a
        run is going."""
        rated = self._style_profiles.get(build)
        if (styled is None or rated is None or self.running or self.encounter_running or
                self.clock() - self._style_attempt_at.get(build, float("-inf")) <
                self.MIN_INTERVAL_SECONDS):
            return False
        return (styled.materially_differs(rated, self.spell_model) or
                styled.encounters_differ(rated, self.spell_model))

    def _build_profile(self, client, build: str, spell: str,
                       base: CombatProfile) -> CombatProfile | None:
        return build_profile(client, build, spell, base,
                             self.samples_by_spell, self.attack_by_spell,
                             spell_table(str(self.server_root)),
                             cadence=self.gaps_by_spell, heal=mean(self.heal_samples))

    def _poll_encounters(self, client, profile: CombatProfile) -> bool:
        """The encounter run of the build she fields (merged, the verdict;
        her ordinary profile while that build's cannot be derived), then one
        per other build she can field."""
        builds = dict(getattr(client, "fieldable_builds", None) or {})
        # While the ranking rates the operator's every-spot caster build
        # (ranking_profile), the merged run rates the same build, so the
        # verdict judges the spots that ranking kept (its pack cap among
        # them), even before the circuit fields it.
        ranked, spell = self.ranking_build(client)
        if ranked:
            builds[ranked] = spell
        current = ranked or str(getattr(client, "active_build", "") or "melee")
        own = self._build_profile(client, current, builds.get(current, ""), profile)
        fielded = str(getattr(client, "active_build", "") or "melee")
        if own is None and current != fielded:
            # The ranking's build cannot be described (the ranking then uses
            # her ordinary profile): the verdict rates the build she fields.
            self.style_ratings.pop(current, None)
            current = fielded
            own = self._build_profile(client, current, builds.get(current, ""), profile)
        if own is None:
            # Her numbers cannot describe the build she fields yet: its
            # warnings come from her ordinary profile, kept as melee's, and
            # the build itself stays unrated.
            self.style_ratings.pop(current, None)
            own, current = profile, "melee"
        if self.encounter_due(own) or (
                self.encounter_key != current and self.report is not None and
                not self.running and not self.encounter_running and
                own.combat_style and own.healing_per_second > 0 and
                (not self.encounter_error or
                 self.clock() - self._encounter_attempt_at >= self.RETRY_SECONDS)):
            self._encounter_attempt_at = self.clock()
            self.encounter_key = current
            self._encounter_started_at = self.clock()
            self._encounter_task = asyncio.get_running_loop().create_task(
                self._run_encounters(own, self.report_generation, key=current))
            return True
        for build, spell in builds.items():
            if build == current:
                continue
            styled = self._build_profile(client, build, spell, profile)
            if not self.build_due(own, build) and not self._build_inputs_changed(build, styled):
                continue
            if styled is None:
                # Not describable from her real numbers: never rated, so
                # auto never fields it on a rating.
                self.style_ratings.pop(build, None)
                self.style_generation[build] = self.report_generation
                continue
            self._style_attempt_at[build] = self.clock()
            self._encounter_started_at = self.clock()
            self._encounter_task = asyncio.get_running_loop().create_task(
                self._run_encounters(styled, self.report_generation, merge=False,
                                     key=build))
            return True
        return False

    async def _run_encounters(self, profile: CombatProfile, generation: int, *,
                              merge: bool = True, key: str = "") -> None:
        """One encounter run, merged into the ranking it was started for
        (``merge``: the build she fields), and kept as that build's ratings
        (style_ratings[key]). Her ranking never waits for it; a ranking
        replaced meanwhile drops the result, and the next poll rates the new
        one."""
        style = key or "melee"
        try:
            try:
                styled = await self._analyze(
                    self.command(profile, self.origin, styled=True), encounter=True)
            except _SpellRefused:
                styled = await self._analyze(
                    self.command(profile, self.origin, styled=True), encounter=True)
        except asyncio.CancelledError:
            if (self._encounter_process is not None and
                    self._encounter_process.returncode is None):
                with contextlib.suppress(ProcessLookupError):
                    self._encounter_process.kill()
            raise
        except Exception as error:  # The ranking stands, unrated or carried.
            if merge:
                self.encounter_error = str(error)
            self.style_errors[style] = str(error)
            log.warning("farming analyzer %s encounter run failed: %s", style, error)
        else:
            self.style_errors.pop(style, None)
            if merge:
                self.encounter_error = ""
            if generation == self.report_generation and self.report is not None:
                if merge:
                    self._merge_encounters(self.report, styled)
                    # From now on an unrated spot no longer passes the
                    # verdict (navigation._analyzer_farm_choice).
                    self.ratings_known = self.ratings_known or any(
                        encounter_rated(spot) for spot in self._spots(self.report))
                    self.encounter_profile = profile
                    self.encounter_generation = generation
                ratings = self._rated(styled)
                for rating in ratings.values():
                    # Only a caster build is gated on her bar; melee (even
                    # with her Wizardry training's spell model) never.
                    rating["build_affordable"] = (
                        spot_affordable(profile, rating) if style in ("single", "aoe")
                        else True)
                    rating["damage_estimated"] = profile.damage_estimated
                self.style_ratings[style] = ratings
                self.style_generation[style] = generation
                self._style_profiles[style] = profile
        finally:
            self._encounter_process = None

    async def _analyze(self, command: list[str], *, encounter: bool = False) -> dict:
        """One analyzer process's validated report, or RuntimeError. The
        encounter run keeps its process apart (_encounter_process)."""
        process = await asyncio.create_subprocess_exec(
            *command, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        if encounter:
            self._encounter_process = process
        else:
            self._process = process
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(), self.TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()
            raise RuntimeError(f"timed out after {self.TIMEOUT_SECONDS:.0f}s")
        if process.returncode != 0:
            text = stderr.decode(errors="replace")
            detail = text.strip().splitlines()[-1:] or [""]
            spell = (command[command.index("--spell") + 1]
                     if "--spell" in command else "")
            refused = detail[0].strip()
            if spell and (refused == f"unknown spell: {spell}" or
                          refused.startswith(f"{spell} hurts only ")):
                # The analyzer refused the spell (a race-limited cone, say):
                # never named again; the caller retries with its mean hit.
                self.refused_spells[spell] = self.clock()
                log.warning("farming analyzer refused spell %s: %s", spell, detail[0][:300])
                raise _SpellRefused(detail[0][:300])
            error = (_OriginRejected if ORIGIN_REJECTED_TEXT in text
                     else RuntimeError)
            raise error(
                f"exited with status {process.returncode}: {detail[0][:300]}")
        report = await asyncio.to_thread(json.loads, stdout)
        rankings = report.get("rankings") if isinstance(report, dict) else None
        if not isinstance(rankings, dict) or not all(
                isinstance(rankings.get(name), list) for name in OBJECTIVES):
            raise RuntimeError("report has no ranking for every objective")
        return report

    @staticmethod
    def spot_key(spot: dict) -> tuple[str, tuple[str, ...]]:
        """A spot's identity across runs: its path (a circuit's names only
        its maps' basenames) and its content-relative map paths."""
        return (str(spot.get("path", "")),
                tuple(str(path) for path in spot.get("map_paths") or ()))

    @staticmethod
    def _merge_encounters(report: dict, styled: dict) -> dict:
        """Copy the encounter run's ENCOUNTER_FIELDS onto the ranking's
        spots of the same identity (spot_key), stamping each with the
        encounter run's schema_version. Nothing the ranking chooses by
        changes. An identity the encounter run gives two different ratings
        is skipped rather than attached to the wrong spot; a spot it did not
        rate keeps the ranking run's unapplied (encounter_applied false)
        fields, which encounter_rated ignores."""
        version = styled.get("schema_version")
        if not (isinstance(version, int) and not isinstance(version, bool)):
            for spot in FarmAnalyzer._spots(report):
                if spot.pop("encounter_carried", None):
                    spot["encounter_applied"] = False
            return report
        found = FarmAnalyzer._found(styled, ENCOUNTER_FIELDS)
        for spot in FarmAnalyzer._spots(report):
            fields = found.get(FarmAnalyzer.spot_key(spot))
            if fields:
                spot.update(fields, analyzer_schema_version=version)
            elif spot.get("encounter_carried"):
                # A carried rating this run did not replace (_carry_encounters)
                # lapses: the spot is unrated, never judged by an old rating.
                spot["encounter_applied"] = False
            spot.pop("encounter_carried", None)
        return report

    @staticmethod
    def _carry_encounters(previous: dict, report: dict) -> dict:
        """Copy the previous ranking's merged encounter ratings onto the
        new ranking's spots of the same identity until the new encounter
        run replaces them, so the spot choice's verdict (encounter_passes)
        does not lapse at every re-ranking. A spot the previous ranking
        did not rate stays unrated."""
        carried: dict[tuple, dict] = {}
        for spot in FarmAnalyzer._spots(previous):
            # A carried rating carries on while merged runs fail or are
            # cancelled; the first that succeeds lapses what it does not
            # replace (_merge_encounters).
            if encounter_rated(spot):
                carried.setdefault(FarmAnalyzer.spot_key(spot), {
                    **{name: spot[name] for name in ENCOUNTER_FIELDS if name in spot},
                    "analyzer_schema_version": spot["analyzer_schema_version"]})
        if not carried:
            return report
        for spot in FarmAnalyzer._spots(report):
            fields = carried.get(FarmAnalyzer.spot_key(spot))
            if fields and not encounter_rated(spot):
                spot.update(fields, encounter_carried=True)
        return report

    @staticmethod
    def _found(styled: dict, names: tuple[str, ...]) -> dict[tuple, dict | None]:
        """Each spot identity's ``names`` fields in an encounter run; None
        for an identity it rates twice differently."""
        found: dict[tuple, dict | None] = {}
        for spot in [*(styled.get("results") or ()),
                     *(spot for ranked in (styled.get("rankings") or {}).values()
                       if isinstance(ranked, list) for spot in ranked)]:
            if not isinstance(spot, dict):
                continue
            key = FarmAnalyzer.spot_key(spot)
            fields = {name: spot[name] for name in names if name in spot}
            if key in found and found[key] != fields:
                found[key] = None
            else:
                found.setdefault(key, fields)
        return found

    @staticmethod
    def _rated(styled: dict) -> dict[tuple, dict]:
        """One style's ratings by spot identity: its encounter fields and
        XP rate, stamped like a merged spot (encounter_rated)."""
        version = styled.get("schema_version")
        if not (isinstance(version, int) and not isinstance(version, bool)):
            return {}
        return {key: {**fields, "analyzer_schema_version": version}
                for key, fields in FarmAnalyzer._found(
                    styled, (*ENCOUNTER_FIELDS, "name", "xp_hour", "kills_hour",
                             "avg_kill_seconds",
                             "avg_player_attacks_second",
                             # What a visit to a map no view ranks reads
                             # (navigation.FarmCircuitTask._visit_rating).
                             "map_paths", "monsters", "danger",
                             "aggressive_spawns", "max_aggro_pack")).items()
                if fields}

    def spot_ratings(self, spot: dict | None) -> dict[str, dict | None]:
        """A spot's latest rating in each style. A new ranking keeps the
        earlier ratings until each style's run for it replaces them, so
        the build she fields does not change while they are re-run."""
        if not spot:
            return {}
        key = self.spot_key(spot)
        return {style: ratings.get(key) for style, ratings in self.style_ratings.items()}

    @staticmethod
    def _spots(report: dict) -> list[dict]:
        """Every spot dict of a report: rankings, results, representatives."""
        return [spot for spot in [
            *(spot for ranked in report["rankings"].values()
              if isinstance(ranked, list) for spot in ranked),
            *(report.get("results") or ()),
            *(group.get("representative") for group in report.get("groups") or ()
              if isinstance(group, dict))] if isinstance(spot, dict)]

    @staticmethod
    def circuit_area(spot) -> tuple[str, str] | None:
        """The area a circuit permutation belongs to (its region and name);
        None for a single-map spot, which is its own area."""
        if not isinstance(spot, dict) or not str(
                spot.get("path", "")).startswith("circuit["):
            return None
        return str(spot.get("region", "")), str(spot.get("name", ""))

    def _distinct(self, ranked: list) -> list:
        """The first TOP spots of a view, at most AREA_CIRCUITS circuits of
        any one area (circuit_area), in rank order."""
        kept: list = []
        per_area: dict[tuple[str, str], int] = {}
        for spot in ranked:
            area = self.circuit_area(spot)
            if area is not None:
                if per_area.get(area, 0) >= self.AREA_CIRCUITS:
                    continue
                per_area[area] = per_area.get(area, 0) + 1
            kept.append(spot)
            if len(kept) >= self.TOP:
                break
        return kept

    def _bounded(self, report: dict) -> dict:
        """The report with its safety view cut back to SAFETY_TOP, every
        other view to TOP spots with at most AREA_CIRCUITS circuits of one
        area (_distinct; the analyzer's --top, SAFETY_TOP, applies to all
        of them), and its unranked results to TOP. Each spot is stamped
        with the report's schema_version (analyzer_schema_version, absent
        before v3.11.0), which encounter_rated checks before any encounter
        field is read."""
        version = report.get("schema_version")
        if isinstance(version, int) and not isinstance(version, bool):
            for spot in self._spots(report):
                spot["analyzer_schema_version"] = version
        rankings = report["rankings"]
        for name, ranked in list(rankings.items()):
            if isinstance(ranked, list):
                rankings[name] = (ranked[:self.SAFETY_TOP] if name == "safety"
                                  else self._distinct(ranked))
        for name in ("results", "groups"):
            if isinstance(report.get(name), list):
                report[name] = report[name][:self.TOP]
        return report

    async def _run(self, profile: CombatProfile, origin: str = "") -> None:
        log.info("farming analyzer started for %s %d", profile.skill, profile.skill_level)
        try:
            try:
                try:
                    report = await self._analyze(self.command(profile, origin))
                except _SpellRefused:
                    report = await self._analyze(self.command(profile, origin))
            except _OriginRejected as error:
                if not origin:
                    raise
                # The analyzer refused the origin itself: it is never passed
                # again, and this run retries once from the default origins.
                # Any other failure is an ordinary one.
                log.warning("farming analyzer rejected origin %s (%s); "
                            "retrying from the default origins", origin, error)
                self.rejected_origins.add(origin)
                origin = ""
                report = await self._analyze(self.command(profile))
            report = self._bounded(report)
        except asyncio.CancelledError:
            if self._process is not None and self._process.returncode is None:
                self._process.kill()
            raise
        except Exception as error:  # Keep playing on the previous ranking.
            self.status = "failed"
            self.error = str(error)
            log.warning("farming analyzer failed: %s", error)
        else:
            if self.report is not None:
                self._carry_encounters(self.report, report)
            self.report = report
            self.report_generation += 1
            self.profile = profile
            self.origin = origin
            self.status = "ready"
            self.reported_at = self.clock()
            log.info("farming analyzer finished in %.1fs; top xp spot: %s",
                     self.clock() - self.started_at,
                     (self.best("xp") or {}).get("name", "none"))
        finally:
            self._process = None
            self.finished_at = self.clock()
            self.duration = self.finished_at - self.started_at

    def ranking(self, objective: str) -> list[dict]:
        if self.report is None or objective not in OBJECTIVES:
            return []
        return list(self.report["rankings"].get(objective) or [])

    def best(self, objective: str) -> dict | None:
        """The analyzer's #1 spot for an objective."""
        ranked = self.ranking(objective)
        return ranked[0] if ranked else None

    def snapshot(self, objective: str,
                 ranked: list[dict] | None = None) -> dict[str, Any]:
        """The dashboard's view; ``ranked`` replaces the raw ranking (the
        seam-adjusted one, navigation.seam_ranking)."""
        objective = objective if objective in OBJECTIVES else DEFAULT_OBJECTIVE
        ranked = self.ranking(objective) if ranked is None else ranked
        return {
            "status": self.status,
            "error": self.error,
            "objective": objective,
            "objectives": OBJECTIVES,
            "running": self.running,
            "runs": self.runs,
            "started_at": self.started_at or None,
            "finished_at": self.finished_at or None,
            "duration": round(self.duration, 1) if self.duration else None,
            "profile": self.profile.describe() if self.profile else None,
            "spell_model": self.spell_model,
            "approach_origin": self.origin or None,
            "rejected_origins": sorted(self.rejected_origins),
            "encounter_error": self.encounter_error,
            "encounter_running": self.encounter_running,
            "ranking": [
                {**{key: item.get(key) for key in SUMMARY_FIELDS},
                 "approach_risky": risky_approach(item),
                 "spot_risky": risky_spot(item),
                 "encounter_warning": encounter_warning(item)}
                for item in ranked[:5]
            ],
        }

    async def close(self) -> None:
        for task in (self._task, self._encounter_task):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass


async def run_periodically(analyzer: FarmAnalyzer, client, *, interval: float = 30.0) -> None:
    """Check for a due analysis while the character is in the game."""
    while True:
        state = client.state
        if state.phase == "playing" and getattr(state, "inventory_replay_complete", True):
            try:
                analyzer.poll(client)
            except Exception:  # A broken profile must never stop the bot.
                log.exception("farming analyzer poll failed")
        await asyncio.sleep(interval)
