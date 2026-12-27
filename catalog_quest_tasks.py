"""Catalog-driven executors for Atrinik's formal authored quests."""

from __future__ import annotations

import re
import time
import weakref
from collections.abc import Sequence
from dataclasses import dataclass

from . import builds
from . import constants as c
from . import planner
from .client import AtrinikClient
from .navigation import (PLANNING, BackgroundPlans, FarmCircuitTask, NavigateTask,
                         NavigateThenTask, ShopUpgradeSweepTask, WorldGraph,
                         farm_spawn_plan)
from .quest_tasks import DialogTask, EscapingDesertedIslandTask
from .quests import (QuestDefinition, QuestObjective, dialogue_choices,
                     flatten_parts, load_catalog)
from .tasks import (BotTask, BuyGroundItemsTask, FarmTask, LootPolicy, ManaCrystal, SafetyPolicy,
                    TaskStatus, map_object_semantic)


@dataclass(frozen=True, slots=True)
class Place:
    map_path: str
    x: int
    y: int


@dataclass(frozen=True, slots=True)
class Action:
    """How to make progress when a quest objective is not yet satisfied."""

    kind: str
    place: Place | None = None
    npc: str = ""
    item: str = ""
    target: str = ""
    quantity: int = 1
    patrol: tuple[tuple[int, int], ...] = ()
    object_arch: str = ""
    object_name: str = ""
    goal_action: str = ""
    goal_uid: str = ""
    choices: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PartPolicy:
    action: Action
    turnin_npc: str = ""
    turnin_place: Place | None = None
    turnin_uid: str = ""
    turnin_choices: tuple[str, ...] = ()
    objective_pattern: str = ""
    # The level the step wants when it is harder than its quest.
    level: int = 0
    # The step is done once her quest crystal holds this much: the crystals
    # before and after it share one name.
    capacity: int = 0
    # The step's item shows this face: the item before it has the same name.
    face: str = ""


@dataclass(frozen=True, slots=True)
class QuestPolicy:
    name: str
    start: Action
    parts: dict[str, PartPolicy]
    priority: tuple[str, ...] = ()


def _p(path: str, x: int, y: int) -> Place:
    return Place(path, x, y)


NPC: dict[str, Place] = {
    "Albar": _p("/shattered_islands/world_13_6", 22, 5),
    "Jonaslen": _p("/shattered_islands/world_0_69", 2, 5),
    "Silmedsen": _p("/shattered_islands/world_5_52", 7, 10),
    "Crimdon Crazymix": _p("/shattered_islands/world_4_42", 19, 22),
    "Gwenty": _p("/shattered_islands/world_4_53_-1", 4, 11),
    "Brownrott": _p("/shattered_islands/world_4_51_-2", 18, 14),
    "Frevia": _p("/shattered_islands/world_8_59", 6, 6),
    "Tomboyish Fairy": _p("/shattered_islands/world_7_61", 8, 8),
    "Galann Strongfist": _p("/shattered_islands/world_1_67", 22, 16),
    "Gandyld": _p("/shattered_islands/world_6_58", 19, 10),
    "Lairwenn": _p("/shattered_islands/world_2_68", 3, 20),
    "Melanye": _p("/shattered_islands/world_1_67", 6, 19),
    "Farmer Maggot": _p("/shattered_islands/world_1_47", 19, 19),
    "Maplevale": _p("/shattered_islands/world_9_69", 8, 6),
    "Talthor Redeye": _p("/shattered_islands/world_0_68_1", 23, 10),
    "Lynren": _p("/shattered_islands/strakewood_island/zechna_temple/zechna_temple_0_0", 10, 18),
    "Steve Bruck": _p("/shattered_islands/world_5_48", 9, 20),
    "Gashir": _p("/shattered_islands/world_6_48", 3, 21),
    "Rienn Howell": _p("/shattered_islands/world_5_67", 9, 6),
    "Tortwald Howell": _p("/shattered_islands/strakewood_island/underground_city/underground_city_2_3_-1", 3, 2),
    # Dockside Sam owns the Lost Memories quest interface. The other Incuna
    # Sam on world_0_83 is the later voyage NPC for sailing to Strakewood.
    "Sam Goodberry (Incuna)": _p("/shattered_islands/world_4_85", 4, 13),
    "Elara Harth": _p("/shattered_islands/world_4_84", 16, 19),
    "Brelend Lee": _p("/shattered_islands/world_4_84", 7, 7),
    "Ken Berger": _p("/shattered_islands/world_4_84", 20, 9),
    "John Aldman": _p("/shattered_islands/world_4_83_-1", 6, 17),
    "Tom Istrad": _p("/shattered_islands/world_3_83", 11, 10),
    "Arvend Blessed": _p("/shattered_islands/world_3_84", 15, 17),
    "Angela Sawthrow": _p("/shattered_islands/world_3_83_-1", 14, 16),
    "Rick Grizley": _p("/shattered_islands/world_3_83", 9, 15),
    "Pedro": _p(
        "/shattered_islands/eld_woods_island/clearhaven/mine/mine_unique",
        9, 12),
}

def _dialog(npc: str, *, place: Place | None = None,
            object_arch: str = "", object_name: str = "",
            goal_action: str = "", goal_uid: str = "",
            choices: tuple[str, ...] = ()) -> Action:
    return Action("dialog", place or NPC[npc], npc, object_arch=object_arch,
                  object_name=object_name, goal_action=goal_action,
                  goal_uid=goal_uid, choices=choices)


def _part(action: Action, npc: str = "", uid: str = "", *,
          turnin_choices: tuple[str, ...] = (),
          objective_pattern: str = "", level: int = 0,
          capacity: int = 0, face: str = "") -> PartPolicy:
    return PartPolicy(action, npc, NPC.get(npc), uid, turnin_choices,
                      objective_pattern, level, capacity, face)


POLICIES: dict[str, QuestPolicy] = {
    "Clearhaven Mine": QuestPolicy(
        "Clearhaven Mine", _dialog("Pedro"), {
            "A Miner Supply Problem": _part(Action(
                "container_sweep",
                _p("/shattered_islands/eld_woods_island/clearhaven/mine/mine_unique_a",
                   2, 12),
                item="small bomb", quantity=10,
                patrol=((2, 12), (4, 3), (4, 17), (8, 3), (8, 12),
                        (9, 16), (11, 12), (16, 13), (17, 22), (22, 5)),
                object_name="bomb chest"),
                "Pedro", "recover_bombs"),
        }),
    "Construction of Telescope": QuestPolicy(
        "Construction of Telescope", _dialog("Albar"), {
            "The Shard": _part(_dialog("Jonaslen", object_arch="blue_crystal_fragment"), "Albar", "get_shard"),
            "Information Gathering": _part(_dialog("Jonaslen"), "Jonaslen", "ask_flash"),
            "The Flash": _part(_dialog("Albar"), "Albar", "report_flash"),
            "A Clear Crystal": _part(Action("buy", _p("/shattered_islands/world_6_51_-1", 20, 15), item="clear crystal"), "Albar", "get_clear_crystal"),
            "Ancient Wood": _part(_dialog("Silmedsen", object_arch="silmedsen_potion_bottle"), "Albar", "get_wood"),
            "The Thirsty Tree": _part(Action("apply", _p("/shattered_islands/world_13_5", 7, 10), item="potion bottle"), "Silmedsen", "get_morliana_water",
                                      face="potion_cyan.101"),
        }),
    "Crazymix's Alchemical Reagents": QuestPolicy(
        "Crazymix's Alchemical Reagents", _dialog("Crimdon Crazymix"), {
            "Mythical Scarlet Pimpernel flower": _part(
                Action("dependency", item="Frevia's Tomboyish Fairy",
                       target="Mythical Scarlet Pimpernel flower"),
                "Crimdon Crazymix", "the_flower"),
        }),
    "Fort Sether Illness": QuestPolicy(
        "Fort Sether Illness", _dialog("Gwenty"), {
            "Poisoned Waters": _part(
                _dialog("Brownrott"), "Brownrott", "figure",
                turnin_choices=(r"=:garden\]", r"=:whynot\]")),
            "The Kobold Gardener": _part(_dialog("Gwenty"), "Gwenty", "report"),
            "Delivery of a Cure": _part(_dialog(
                "Brownrott", goal_action="start", goal_uid="get_hearts",
                choices=(r"=:want\]",))),
            "The Kobold Delicacy": _part(Action(
                "farm", _p("/shattered_islands/world_4_52_-2", 3, 17),
                item="sword spider's heart", target="sword spider", quantity=10,
                patrol=((3, 17), (7, 4), (11, 20), (14, 15), (17, 2), (20, 20))),
                "Brownrott", "get_hearts"),
            "The Reward": _part(_dialog("Gwenty"), "Gwenty", "reward"),
        }),
    "Frevia's Tomboyish Fairy": QuestPolicy(
        "Frevia's Tomboyish Fairy", _dialog("Frevia"), {
            "The Fairy": _part(_dialog("Tomboyish Fairy"), "Tomboyish Fairy", "find_fairy"),
            "Report to Frevia": _part(_dialog("Frevia"), "Frevia", "report"),
        }),
    "Galann's Revenge": QuestPolicy(
        "Galann's Revenge", _dialog("Galann Strongfist"), {
            "Enemy of the Past": _part(Action(
                "kill", _p("/shattered_islands/strakewood_island/old_outpost/old_outpost_0202", 12, 20),
                target="Torathog", patrol=((12, 20),)), "Galann Strongfist", "kill_torathog",
                # Trolls stand on the way there, as for the crystal's pool.
                level=30),
        }),
    # Each part dips the crystal in a concoction pool (the pool's apply
    # script, pool_concoction.py). The second pool is in King Rhun's vault,
    # behind a door whose key King Rhun himself carries.
    "Gandyld's Mana Crystal": QuestPolicy(
        "Gandyld's Mana Crystal", _dialog("Gandyld"), {
            "A Better Crystal": _part(Action(
                "apply_ground", _p("/shattered_islands/strakewood_island/old_outpost/old_outpost_a_0201", 7, 8),
                item="strange concoction",
                target="You dip the mana crystal into the pool"),
                "Gandyld", "enhance_crystal_alchemists", level=30, capacity=100),
            "A Stronger Crystal": _part(Action(
                "apply_ground", _p("/shattered_islands/strakewood_island/old_outpost/old_outpost_a_0204", 7, 17),
                item="strange concoction",
                target="You dip the mana crystal into the pool"),
                "Gandyld", "enhance_crystal_rhun", level=35, capacity=200),
        }),
    "Lairwenn's Notes": QuestPolicy(
        "Lairwenn's Notes", _dialog("Lairwenn"), {
            "Finding the Notes": _part(Action(
                "container", _p("/shattered_islands/world_2_68_2", 6, 19),
                item="Lairwenn's Notes", object_name="luggage"),
                "Lairwenn", "get_notes"),
        }),
    "Melanye's Lost Walking Stick": QuestPolicy(
        "Melanye's Lost Walking Stick", _dialog("Melanye"), {
            "The Stick": _part(Action(
                "farm", _p("/shattered_islands/world_3_68", 10, 14),
                item="Melanye's Walking Stick", target="evil treant", patrol=((10, 14),)),
                "Melanye", "get_stick"),
        }),
    "The Mushroom Demon": QuestPolicy(
        "The Mushroom Demon", _dialog("Farmer Maggot"), {
            "The Demon": _part(Action(
                "kill", _p("/shattered_islands/world_2_47_-1", 13, 8),
                target="mushroom demon", patrol=((13, 8),)), "Farmer Maggot", "kill_demon"),
        }),
    "Portal of Llwyfen": QuestPolicy(
        "Portal of Llwyfen", Action(
            "visit", _p("/shattered_islands/strakewood_island/underground_city/underground_city_0_1", 22, 12)), {
            "A Strange Portal": _part(_dialog("Maplevale"), "Maplevale", "portal_found"),
            "Investigation of the Portal": _part(Action(
                "farm", _p("/shattered_islands/world_1_68_-1", 23, 8),
                item="Letter from Nyhelobo", target="oty captain", patrol=((23, 8),)),
                "Maplevale", "portal_investigate"),
            "Talthor Redeye": _part(_dialog("Talthor Redeye"), "Talthor Redeye", "speak_captain"),
            "The Attack": _part(Action(
                "kill", _p("/shattered_islands/strakewood_island/brynknot/sewers/lab_nyhelobo", 10, 4),
                target="Nyhelobo", patrol=((10, 4),)), "Talthor Redeye", "kill_boss",
                level=72),
        }),
    "Rescuing Lynren": QuestPolicy(
        "Rescuing Lynren", _dialog("Lynren"), {
            "The Book": _part(Action(
                "container", _p("/shattered_islands/world_7_44", 13, 10), item="Lynren's book"),
                "Lynren", "rescue"),
        }),
    "Shipment of Charob Beer": QuestPolicy(
        "Shipment of Charob Beer", _dialog("Steve Bruck"), {
            "Deliver the Shipment": _part(Action(
                "container", _p("/shattered_islands/world_5_48", 7, 11), item="shipment of Charob Beer"),
                "Gashir", "deliver"),
            "The Reward": _part(_dialog("Steve Bruck"), "Steve Bruck", "reward"),
        }),
    "Two Lovers Doomed": QuestPolicy(
        "Two Lovers Doomed", _dialog("Tortwald Howell"), {
            "Tortwald's Letter": _part(_dialog("Rienn Howell"), "Rienn Howell", "deliver_tortwalds_letter"),
            "Rienn's Letter": _part(_dialog("Tortwald Howell"), "Tortwald Howell", "deliver_rienns_letter"),
        }),
}


# Main-story policy. The lethal ant route is deterministic; optional training
# is completed before departure when those parts remain active.
POLICIES["Lost Memories"] = QuestPolicy(
    "Lost Memories", _dialog("Sam Goodberry", place=NPC["Sam Goodberry (Incuna)"]), {
        "Speak with Sam Goodberry": _part(_dialog(
            "Sam Goodberry", place=NPC["Sam Goodberry (Incuna)"],
            choices=(r"=:remember\]",))),
        "Your First Apartment": _part(Action(
            "apartment_tutorial", NPC["Elara Harth"], "Elara Harth",
            choices=(r"=:claim\]",))),
        # The heal response completes speak_priest and immediately renders the
        # first healed_body page without closing the interface. Keep one
        # ordered policy across that authored part boundary.
        "The Priest": _part(_dialog(
            "Brelend Lee", choices=(
                r"=:helprecover\]", r"=:storm\]", r"=:bumped\]",
                r"=:heal\]", r"=:headhealed\]", r"=:nodifferent\]",
                r"=:noremember\]",
            )), "Brelend Lee", "speak_priest"),
        "Healed Body...": _part(_dialog("Brelend Lee"), "Brelend Lee", "healed_body"),
        "... Broken Spirit": _part(_dialog("Sam Goodberry", place=NPC["Sam Goodberry (Incuna)"]), "Sam Goodberry", "broken_spirit"),
        "Gearing Up": _part(_dialog(
            "Ken Berger", goal_action="complete", goal_uid="gear",
            # Prefer the forward confirmation over the confirmation page's
            # `gearup` back-edge, while retaining the complete route for
            # whichever page is currently open after a resumed task.
            choices=(r"=:confirm_sword\]", r"=:sword\]", r"=:gearup\]"))),
        "The Arcane": _part(_dialog("John Aldman"), "John Aldman", "sorcery"),
        "Shooting Practice": _part(_dialog(
            "Tom Istrad", goal_action="complete", goal_uid="archery",
            choices=(r"=:confirm_bow\]", r"=:bow\]", r"=:archery\]"))),
        "Helping Out": _part(_dialog(
            "Arvend Blessed", goal_action="start", goal_uid="ant_trouble")),
        "Ant Trouble": _part(_dialog(
            "Arvend Blessed", goal_action="start", goal_uid="the_priestess")),
        "The Priestess": _part(_dialog(
            "Angela Sawthrow", goal_action="start", goal_uid="slay_queen",
            choices=(r"=:infestation\]", r"=:tellmore\]", r"=:tellslay\]",
                     r"=:sure\]"))),
        "The Ants": _part(Action(
            "farm", _p("/shattered_islands/world_4_85_-2", 7, 12),
            item="ant queen head", target="ant queen", patrol=((7, 12),)),
            "Arvend Blessed", "the_ants"),
        "To Slay A Queen": _part(Action(
            "farm", _p("/shattered_islands/world_4_85_-2", 7, 12),
            item="ant queen head", target="ant queen", patrol=((7, 12),)),
            "Arvend Blessed", "slay_queen"),
        "Making Friends": _part(Action(
            "apply", _p("/shattered_islands/world_4_85_-2", 2, 6),
            item="Angela's calming tonic")),
        "Report To Angela": _part(_dialog(
            "Angela Sawthrow", goal_action="complete", goal_uid="report_angela",
            choices=(r"=:resolved\]",))),
        "Report To Arvend": _part(_dialog("Arvend Blessed"), "Arvend Blessed", "report_arvend"),
        "Back To You, Sam": _part(_dialog("Sam Goodberry", place=NPC["Sam Goodberry (Incuna)"]), "Sam Goodberry", "report_sam"),
        "The Solution?": _part(_dialog("Brelend Lee"), "Brelend Lee", "the_solution"),
        "The Kobolds": _part(Action(
            "key_container", _p("/shattered_islands/world_3_81_-1", 19, 1),
            npc="Rick Grizley", item="Blue Crystal Talisman",
            choices=(r"=:out\]", r"=:brelend\]")),
            "Brelend Lee", "the_kobolds",
            # The guard's replies are not the priest's. The talk goes on
            # through "The Presence" without closing.
            turnin_choices=(r"=:crystal\]", r"=:goes\]", r"=:whatwas\]",
                            r"=:trouble\]", r"=:clicked\]", r"=:talk\]"),
            objective_pattern="Blue Crystal Talisman"),
        "The Presence": _part(_dialog("Brelend Lee"), "Brelend Lee", "the_presence"),
        "The Journey": _part(_dialog("Sam Goodberry", place=NPC["Sam Goodberry (Incuna)"]), "Sam Goodberry", "the_journey"),
    }, priority=(
        "Speak with Sam Goodberry", "Your First Apartment",
        "The Priest", "Healed Body...", "... Broken Spirit", "Gearing Up",
        "The Arcane", "Shooting Practice", "The Priestess",
        # The authored tonic route is safe for the intended level-1 character.
        # Killing the queen remains the fallback if the peaceful branch is no
        # longer active.
        "Making Friends", "Report To Angela", "Report To Arvend",
        "To Slay A Queen", "The Ants",
        "Ant Trouble", "Helping Out",
        "Back To You, Sam", "The Solution?", "The Kobolds",
        "The Presence", "The Journey",
    ))


SUGGESTED_LEVELS = {
    "Escaping the Deserted Island": "1–4",
    "Lost Memories": "1–4",
    "Clearhaven Mine": "10–17",
    "Lairwenn's Notes": "5–9",
    "Melanye's Lost Walking Stick": "5–9",
    "Shipment of Charob Beer": "5–9",
    "Frevia's Tomboyish Fairy": "5–17",
    "Crazymix's Alchemical Reagents": "5–17",
    "Fort Sether Illness": "10–17",
    "Galann's Revenge": "18–29",
    "Gandyld's Mana Crystal": "18–39",
    "Construction of Telescope": "18–29",
    "The Mushroom Demon": "30–39",
    "Two Lovers Doomed": "35–54",
    "Rescuing Lynren": "about 50",
    "Portal of Llwyfen": "55–84 (final boss: 70+)",
}


def quest_level(name: str, part: PartPolicy | None = None) -> int:
    """The level the quest, or its step ``part``, wants."""
    if part is not None and part.level:
        return part.level
    return int(re.search(r"\d+", SUGGESTED_LEVELS[name]).group())


def active_part(client: AtrinikClient, policy: QuestPolicy) -> str:
    """The part she works on next, "" for a quest she has not started."""
    quest = client.state.quests.get(policy.name)
    active = [part.name for part in (quest.parts if quest else [])
              if part.status not in ("done", "completed", "failed")]
    for name in policy.priority:
        if name in active:
            return name
    return active[-1] if active else ""


def quest_transit_level(client: AtrinikClient) -> int:
    """Her level for a quest trip's hazard fallback: the farm circuit's
    combat progression level (her weapon school's, else her own)."""
    try:
        return FarmCircuitTask._combat_progression_level(client)
    except AttributeError:
        stats = getattr(getattr(client, "state", None), "stats", None) or {}
        return int(stats.get("level", 0) or 0)


def allow_quest_transit(navigation: NavigateTask, client: AtrinikClient) -> None:
    """Let a quest trip that has not started yet cross hazard maps from
    FarmCircuitTask.SWAMP_TRANSIT_LEVEL, as farm, shop and recovery trips
    do. The hazard-free route is still tried first: the planner falls back
    only when none exists (navigation-threat-fallback). Live, on
    2026-11-26, the Fort Sether Illness quest could not route at all: the
    Burnt Forest is ringed by pack-hazard maps."""
    if (navigation.status == TaskStatus.READY and
            not navigation.allow_ranged_hazard_fallback and
            quest_transit_level(client) >= FarmCircuitTask.SWAMP_TRANSIT_LEVEL):
        navigation.allow_ranged_hazard_fallback = True


class DialogAtTask(BotTask):
    def __init__(self, graph: WorldGraph, place: Place, npc: str,
                 choices: tuple[str, ...]):
        super().__init__(f"dialog-at:{npc}")
        self.graph = graph
        self.place = place
        self.navigation = NavigateTask(
            graph, place.map_path, (place.x, place.y), tolerance=1)
        self.dialog = DialogTask(npc, choices=choices)
        self._dialogue_prepared = False
        # The defended walk (NavigateThenTask) a trip that may cross hazard
        # maps takes instead of a bare navigation (_defended_walk).
        self._leg: NavigateThenTask | None = None

    # A walk that may cross hazard maps heals and steps away early, as the
    # other defended quest legs do (apply_ground_trip).
    HAZARD_SAFETY = (0.85, 0.70)

    def _defended_walk(self, client: AtrinikClient) -> None:
        """From FarmCircuitTask.SWAMP_TRANSIT_LEVEL a walk not started yet
        may cross hazard maps (allow_quest_transit), but only as a defended
        leg: a NavigateThenTask with its pack split, retreat, cornered
        fight and early heal and flee, never a bare navigation."""
        if (self._leg is not None or self.navigation.status != TaskStatus.READY or
                quest_transit_level(client) < FarmCircuitTask.SWAMP_TRANSIT_LEVEL):
            return
        heal, flee = self.HAZARD_SAFETY
        leg = NavigateThenTask(
            self.graph, self.place.map_path, ArrivedTask(),
            destination_xy=(self.place.x, self.place.y), combat_approach=True,
            safety=SafetyPolicy(heal_below=heal, flee_below=flee))
        leg.navigation.tolerance = self.navigation.tolerance
        allow_quest_transit(leg.navigation, client)
        self.navigation, self._leg = leg.navigation, leg

    def _walked(self) -> bool:
        if self._leg is not None:
            return self._leg.status == TaskStatus.COMPLETE
        return self.navigation.status == TaskStatus.COMPLETE

    async def tick(self, client: AtrinikClient) -> None:
        if self.status == TaskStatus.READY:
            await self.start(client)
        if not self._walked():
            self._defended_walk(client)
            walker = self._leg or self.navigation
            try:
                await walker.tick(client)
            except ValueError as exc:
                if (self.navigation.tolerance == 1 and
                        "no component route" in str(exc)):
                    self.navigation = NavigateTask(
                        self.graph, self.place.map_path,
                        (self.place.x, self.place.y), tolerance=2)
                    self._leg = None
                    recorder = getattr(client, "record_action", None)
                    if recorder is not None:
                        recorder("dialog-approach-expand", self.dialog.npc)
                    return
                raise
            if walker.status == TaskStatus.FAILED:
                if (self.navigation.tolerance == 1 and
                        "no component route" in walker.error):
                    self.navigation = NavigateTask(
                        self.graph, self.place.map_path,
                        (self.place.x, self.place.y), tolerance=2)
                    self._leg = None
                    recorder = getattr(client, "record_action", None)
                    if recorder is not None:
                        recorder("dialog-approach-expand", self.dialog.npc)
                else:
                    self.fail(walker.error)
            return
        if not self._dialogue_prepared:
            await client.clear_actions()
            await client.set_combat(False)
            await client.clear_target()
            self._dialogue_prepared = True
            return
        await self.dialog.tick(client)
        if self.dialog.status == TaskStatus.FAILED:
            self.fail(self.dialog.error)
        elif self.dialog.status == TaskStatus.COMPLETE:
            self.complete()


class LostMemoriesArrivalTask(BotTask):
    """Finish the scripted Deserted Island voyage before normal routing.

    The ocean map is deliberately disconnected from the static world graph:
    Sam's dialog teleports the player below deck, and the gangway then leads
    onto Incuna. Treating it as an ordinary map route makes the navigator
    repeatedly walk into shipboard Sam instead of advancing the voyage.
    """

    OCEAN_MAP = "/shattered_islands/world_-6_79"
    LOWER_DECKS = (
        "/shattered_islands/incuna/ship_lower_deck",
        "/shattered_islands/incuna/ship_lower_deck_to_incuna",
    )
    INCUNA_ARRIVAL_MAP = "/shattered_islands/world_4_85"
    SHIP_SAM = _p(OCEAN_MAP, 4, 7)

    def __init__(self, graph: WorldGraph):
        super().__init__("voyage:deserted-island-to-incuna")
        self.graph = graph
        self.child: BotTask | None = None

    async def tick(self, client: AtrinikClient) -> None:
        if self.status == TaskStatus.READY:
            await self.start(client)
        if client.state.phase != "playing":
            return
        if self.child is not None:
            await self.child.tick(client)
            if self.child.status == TaskStatus.FAILED:
                self.fail(self.child.error)
            elif self.child.status == TaskStatus.COMPLETE:
                self.child = None
            return

        current = client.state.map.path
        if current == self.OCEAN_MAP:
            # "Very well" is the authored choice to rest below deck. Its
            # script teleports directly to ship_lower_deck at (2, 2).
            self.child = DialogAtTask(
                self.graph, self.SHIP_SAM, "Sam Goodberry",
                (r"=:verywell\]",),
            )
            return
        if current in self.LOWER_DECKS:
            # Both stairs at x=6 lead through the Incuna gangway. Routing to
            # the destination map lets NavigateTask select a valid stair.
            self.child = NavigateTask(
                self.graph, self.INCUNA_ARRIVAL_MAP)
            return

        # Once off the scripted ship, the normal graph can route to Incuna
        # Sam and the ordinary Lost Memories start policy takes over.
        self.complete()


class ApplyAtTask(BotTask):
    def __init__(self, graph: WorldGraph, place: Place, item_pattern: str):
        super().__init__(f"apply-at:{item_pattern}")
        self.graph = graph
        self.place = place
        self.pattern = re.compile(item_pattern, re.I)
        # Area-triggered items should enter any reachable component first and
        # evaluate their authored proximity requirements there. Retain the
        # exact coordinate only as the fallback for ordinary apply actions.
        area_triggered = bool(re.search(
            r"calming tonic", self.pattern.pattern, re.I))
        self.navigation = NavigateTask(
            graph, place.map_path,
            None if area_triggered else (place.x, place.y))
        self.applied = False

    def _requirements_met(self, client: AtrinikClient) -> bool:
        """Recognize authored area-use requirements before a fixed fallback."""
        if (client.state.map.path != self.place.map_path or
                not re.search(r"calming tonic", self.pattern.pattern, re.I)):
            return False
        px, py = client.state.map.world_x, client.state.map.world_y
        nearby = [point for point in self.graph.landmarks
                  if point.map_path == self.place.map_path and
                  max(abs(point.x - px), abs(point.y - py)) <= 5]
        has_food = any(point.name.casefold() in ("straw", "grain")
                       for point in nearby)
        has_ant = any(
            "ant" in point.name.casefold() or
            point.archetype.casefold().startswith("ant_")
            for point in nearby)
        return has_food and has_ant

    async def tick(self, client: AtrinikClient) -> None:
        if self.status == TaskStatus.READY:
            await self.start(client)
        if (self.navigation.status != TaskStatus.COMPLETE and
                not self._requirements_met(client)):
            await self.navigation.tick(client)
            if self.navigation.status == TaskStatus.FAILED:
                self.fail(self.navigation.error)
            return
        if self.applied:
            self.complete()
            return
        item = next((i for i in client.state.inventory if self.pattern.search(i.name)), None)
        if item is None:
            self.fail("required item is missing")
            return
        await client.apply(item.tag)
        self.applied = True


class ApplyGroundTask(BotTask):
    """Apply an object underfoot and wait for the message it causes."""

    TIMEOUT_SECONDS = 4.0

    def __init__(self, object_pattern: str, success_pattern: str):
        super().__init__(f"apply-ground:{object_pattern}")
        self.pattern = re.compile(object_pattern, re.I)
        self.success = re.compile(success_pattern, re.I)
        self._waiting_since = 0.0
        self._sent_at = 0.0
        self._position = 0

    async def tick(self, client: AtrinikClient) -> None:
        if self.status == TaskStatus.READY:
            await self.start(client)
        now = time.monotonic()
        if self._sent_at:
            if any(self.success.search(entry[3])
                   for entry in client.state.messages_since(self._position)
                   if len(entry) > 3):
                self.complete()
            elif now - self._sent_at > self.TIMEOUT_SECONDS:
                self.fail(f"applying {self.pattern.pattern} had no effect")
            return
        target = next((item for item in client.state.ground
                       if self.pattern.search(item.name)), None)
        if target is None:
            if not self._waiting_since:
                self._waiting_since = now
            elif now - self._waiting_since > self.TIMEOUT_SECONDS:
                self.fail(f"no {self.pattern.pattern} underfoot")
            return
        self._position = client.state.message_count
        self._sent_at = now
        await client.apply(target.tag)


def apply_ground_trip(graph: WorldGraph, action: Action) -> NavigateThenTask:
    """Walk to an object, fighting through hostile maps, and apply it."""
    assert action.place is not None
    task = NavigateThenTask(
        graph, action.place.map_path,
        ApplyGroundTask(action.item, action.target),
        destination_xy=(action.place.x, action.place.y),
        combat_approach=True,
        safety=SafetyPolicy(heal_below=0.85, flee_below=0.70))
    # The Old Outpost pools lie past several hostile maps; without this
    # the navigator finds no route at all.
    task.navigation.allow_ranged_hazard_fallback = True
    return task


class ArrivedTask(BotTask):
    """Done on arrival: lets NavigateThenTask serve as a defended leg."""

    def __init__(self):
        super().__init__("arrived")

    async def tick(self, client: AtrinikClient) -> None:
        self.complete()


def defended_walk(graph: WorldGraph, place: Place,
                  client: AtrinikClient | None = None, *,
                  tolerance: int = 0) -> NavigateThenTask:
    """Walk to a quest place, fighting back and healing early on the way;
    with ``client``, across hazard maps from her level (allow_quest_transit)."""
    heal, flee = DialogAtTask.HAZARD_SAFETY
    walk = NavigateThenTask(
        graph, place.map_path, ArrivedTask(), destination_xy=(place.x, place.y),
        combat_approach=True, safety=SafetyPolicy(heal_below=heal, flee_below=flee))
    walk.navigation.tolerance = tolerance
    if client is not None:
        allow_quest_transit(walk.navigation, client)
    return walk


def trip_danger(record: dict) -> bool:
    """Whether a decision record is a death or a recall out of danger: her
    own, or the one that ends a lock trial (lock_trials.py), but not that
    trial only readying its rod."""
    action = record.get("action")
    return (action in ("death", "emergency-recall") or
            action == "lock-trial-recall" and
            ": readied " not in str(record.get("detail", "")))


def trip_failure(client: AtrinikClient, since: float) -> str:
    """A death or recall out of danger (trip_danger) recorded since ``since`` (wall clock),
    as the failure of an errand that left the farm circuit, whose death
    and recall handling never sees it; "" when none."""
    for record in reversed(getattr(client, "decision_history", ())):
        if not isinstance(record, dict):
            continue
        if float(record.get("time", 0.0) or 0.0) < since:
            break
        if trip_danger(record):
            return f"{record['action']} during the trip"
    return ""


class IncunaApartmentTutorialTask(BotTask):
    """Claim the main-line Incuna apartment and use its tutorial hammock."""

    INCUNA_MAP = "/shattered_islands/world_4_84"
    APARTMENT_MAP = "/shattered_islands/incuna/apartments/beach_nook"
    PORTAL_XY = (17, 18)
    # She arrives one square east of it.
    HAMMOCK_XY = (10, 11)

    def __init__(self, graph: WorldGraph, action: Action):
        super().__init__("lost-memories:incuna-apartment")
        self.graph = graph
        self.action = action
        self.stage = "claim"
        self.child: BotTask | None = None
        self.applied = False
        self.last_move = 0.0
        self.portal_attempts = 0

    def _inside_apartment(self, client: AtrinikClient) -> bool:
        path = client.state.map.path
        raw = getattr(client.state.map, "raw_path", "")
        return self.APARTMENT_MAP in path or self.APARTMENT_MAP in raw

    async def tick(self, client: AtrinikClient) -> None:
        if self.status == TaskStatus.READY:
            await self.start(client)
        if client.state.phase != "playing":
            return
        if self.applied:
            self.complete()
            return
        if self._inside_apartment(client):
            self.stage = "hammock"
            self.child = None
        if self.child is not None:
            await self.child.tick(client)
            if self.child.status == TaskStatus.FAILED:
                self.fail(self.child.error)
            elif self.child.status == TaskStatus.COMPLETE:
                self.child = None
                if self.stage == "portal":
                    self.portal_attempts += 1
                    if self.portal_attempts >= 3:
                        self.fail("apartment portal did not activate")
                else:
                    self.stage = "portal"
            return
        if self.stage == "claim":
            assert self.action.place is not None
            self.child = DialogAtTask(
                self.graph, self.action.place, self.action.npc,
                self.action.choices)
            return
        if self.stage == "portal":
            if client.state.map.path != self.INCUNA_MAP:
                self.fail("apartment portal did not enter the Incuna beach nook")
                return
            self.child = NavigateTask(
                self.graph, self.INCUNA_MAP, self.PORTAL_XY)
            return

        hammock = next((
            item for item in client.state.ground
            if item.name.casefold() == "hammock to reality"
        ), None)
        if hammock is not None:
            await client.apply(hammock.tag)
            self.applied = True
            return
        if time.monotonic() - self.last_move < 0.65:
            return
        current_x = client.state.map.world_x
        current_y = client.state.map.world_y
        dx = self.HAMMOCK_XY[0] - current_x
        dy = self.HAMMOCK_XY[1] - current_y
        if max(abs(dx), abs(dy)) > 8:
            self.fail("apartment hammock is outside the bounded entry route")
            return
        view_x = client.state.map.player_x + dx
        view_y = client.state.map.player_y + dy
        await client.move_to_view(view_x, view_y)
        self.last_move = time.monotonic()


class AcquireContainerItemTask(BotTask):
    def __init__(self, graph: WorldGraph, place: Place, item_pattern: str,
                 container_pattern: str = "", required_quantity: int = 1):
        super().__init__(f"acquire:{item_pattern}")
        self.navigation = NavigateTask(graph, place.map_path, (place.x, place.y))
        self.pattern = re.compile(item_pattern, re.I)
        self.container_pattern = (re.compile(container_pattern, re.I)
                                  if container_pattern else None)
        self.required_quantity = required_quantity
        self.opened: set[int] = set()
        self.last_action = 0.0

    async def tick(self, client: AtrinikClient) -> None:
        if self.status == TaskStatus.READY:
            await self.start(client)
        if sum(i.quantity for i in client.state.inventory
               if self.pattern.search(i.name)) >= self.required_quantity:
            self.complete()
            return
        if self.navigation.status != TaskStatus.COMPLETE:
            await self.navigation.tick(client)
            return
        if time.monotonic() - self.last_action < 0.5:
            return
        nested = next((i for i in client.state.items.values()
                       if i.location in self.opened and self.pattern.search(i.name)), None)
        if nested:
            await client.move_item(client.state.player_tag, nested.tag, nested.quantity)
            self.last_action = time.monotonic()
            return
        direct = next((i for i in client.state.ground if self.pattern.search(i.name)), None)
        if direct:
            await client.move_item(client.state.player_tag, direct.tag, direct.quantity)
            self.last_action = time.monotonic()
            return
        container_names = re.compile(
            r"\b(chest|box|luggage|cabinet|desk|drawer|barrel|sack|bag|bookcase|bookshelf)\b",
            re.I)
        container = next((i for i in client.state.ground
                          if i.tag not in self.opened and
                          (i.item_type == c.TYPE_CONTAINER or
                           container_names.search(i.name)) and
                          (self.container_pattern is None or
                           self.container_pattern.search(i.name))), None)
        if container:
            await client.apply(container.tag)
            self.opened.add(container.tag)
            self.last_action = time.monotonic()
            return
        self.fail("quest container is not visible at the authored location")


class AcquireContainerItemsTask(BotTask):
    """Visit authored one-shot containers until an item quantity is met."""

    def __init__(self, graph: WorldGraph, action: Action):
        super().__init__(f"acquire:{action.quantity}:{action.item}")
        assert action.place is not None
        self.graph = graph
        self.action = action
        self.places = tuple(
            Place(action.place.map_path, x, y) for x, y in action.patrol)
        self.pattern = re.compile(action.item, re.I)
        self.index = 0
        self.child: AcquireContainerItemTask | None = None

    def _count(self, client: AtrinikClient) -> int:
        return sum(item.quantity for item in client.state.inventory
                   if self.pattern.search(item.name))

    async def tick(self, client: AtrinikClient) -> None:
        if self.status == TaskStatus.READY:
            await self.start(client)
        count = self._count(client)
        if count >= self.action.quantity:
            self.complete()
            return
        if self.child is not None:
            await self.child.tick(client)
            if self.child.status in (TaskStatus.COMPLETE, TaskStatus.FAILED):
                self.child = None
                self.index += 1
            return
        if self.index >= len(self.places):
            self.fail(
                f"authored containers yielded {count}/{self.action.quantity} "
                f"{self.action.item}")
            return
        self.child = AcquireContainerItemTask(
            self.graph, self.places[self.index], self.action.item,
            self.action.object_name, required_quantity=count + 1)


class BuyItemTask(BotTask):
    """Buy a quest item from the shop square its stock lies on.

    ``place`` is the stock's own square: Classic shops sell what lies on
    their floor, and no merchant answers a spoken "buy". The price is read
    first, so a purchase she cannot pay for fails with that as its reason
    and she never carries unpaid goods to the mat. Crossing the mat pays;
    a restart between the two resumes with the crossing.
    """

    def __init__(self, graph: WorldGraph, place: Place, item: str):
        super().__init__(f"buy:{item}")
        self.graph, self.item = graph, item
        self.pattern = re.compile(re.escape(item), re.I)
        self.navigation = NavigateTask(graph, place.map_path, (place.x, place.y))
        self.purchase = BuyGroundItemsTask(self.pattern.pattern, 1, cash_reserve=0)
        self.checkout: ShopUpgradeSweepTask | None = None

    async def tick(self, client: AtrinikClient) -> None:
        if self.status == TaskStatus.READY:
            await self.start(client)
        carried = [item for item in client.state.inventory
                   if self.pattern.search(item.name)]
        if any(not item.flags & c.ITEM_UNPAID for item in carried):
            self.complete()
            return
        if carried and self.checkout is None:
            # No waypoints: the sweep only pays for what she carries.
            self.checkout = ShopUpgradeSweepTask(
                self.graph, (), allow_hostile_transit=True)
        child = (self.checkout or
                 (self.purchase if self.navigation.status == TaskStatus.COMPLETE
                  else self.navigation))
        await child.tick(client)
        if child.status == TaskStatus.FAILED:
            self.fail(f"could not buy {self.item}: {child.error}")
        elif (child is self.checkout and child.status == TaskStatus.COMPLETE and
              not any(self.pattern.search(item.name) for item in client.state.inventory)):
            self.fail(f"could not buy {self.item}: it was gone before she paid")


# A quest kill step with no progress this long fails (QuestKillTask.idle);
# a longer gap between its looks counts as progress.
QUEST_KILL_IDLE_SECONDS = 10 * 60
QUEST_KILL_IDLE_GAP_SECONDS = 30.0


def patrol_room(graph: WorldGraph, path: str,
                patrol: Sequence[tuple[int, int]]) -> list[tuple[int, int]]:
    """The patrol squares in the one room of the map that holds the most of
    them (the first such room). Empty when none can be stood on."""
    node = graph.nodes.get(path)
    rooms: dict[tuple[int, int], list[tuple[int, int]]] = {}
    for x, y in patrol:
        if node is not None and node.walkable(x, y):
            room = min(graph._component(path, (x, y)), default=(x, y))
            rooms.setdefault(room, []).append((x, y))
    return max(rooms.values(), key=len, default=[])


class QuestKillTask(FarmTask):
    """A quest part's kill, fought as a farm until the quest counts it.

    Live on 2026-12-18 Galann's Revenge's kill step stood silent for 46
    minutes at Torathog's outpost until the errand's time cap failed it.
    Now every quest kill step (an errand's, all formal quests', the CLI's)
    fails itself after QUEST_KILL_IDLE_SECONDS with no progress (idle),
    so her errand fails within minutes. A target she sees but never
    fights keeps it alive: an errand's time cap bounds that.
    """

    def __init__(self, quest: str, part: str, **kwargs):
        super().__init__(**kwargs)
        self.quest, self.part = quest, part
        self.target_name = str(kwargs.get("target", "") or "")
        self.last_request = 0.0
        # Her last progress: when, and the quest counter and her square
        # then; and when idle last looked.
        self._progress_at = 0.0
        self._progress_mark: tuple | None = None
        self._idle_checked_at = 0.0

    def idle(self, client: AtrinikClient, counter: int | None) -> bool:
        """Whether she has made no progress for QUEST_KILL_IDLE_SECONDS.

        Progress is the quest counter rising, her moving (a patrol step,
        a pull, a flight), a fight (an engaged target), a rest (mana or
        between pulls) or the target in view. So is a gap of over
        QUEST_KILL_IDLE_GAP_SECONDS since it last looked (a reconnect, a
        trip away that ends on the same square): the step was not idle,
        it was not running."""
        now = time.monotonic()
        gap = now - self._idle_checked_at > QUEST_KILL_IDLE_GAP_SECONDS
        self._idle_checked_at = now
        m = client.state.map
        mark = (counter, m.path, m.world_x, m.world_y)
        if (not self._progress_at or gap or mark != self._progress_mark or
                self._engaged_target is not None or
                self.training_rest_active() or self.pull_rest_active() or
                self.target_in_view(client)):
            self._progress_at, self._progress_mark = now, mark
            return False
        return now - self._progress_at >= QUEST_KILL_IDLE_SECONDS

    def target_in_view(self, client: AtrinikClient) -> bool:
        """Whether a creature she is here to kill is in view."""
        return self.target_pattern is not None and any(
            self.target_pattern.search(map_object_semantic(client, obj))
            for _, _, obj in client.state.map.targets(friendly=False))

    async def tick(self, client: AtrinikClient) -> None:
        progress = client.state.quests.get(self.quest)
        live = next((p for p in (progress.parts if progress else [])
                     if p.name == self.part), None)
        if live is None or live.status in ("done", "completed") or (
                live.required is not None and live.current is not None and
                live.current >= live.required):
            self.complete()
            return
        if self.idle(client, live.current):
            self.fail(f"kill step idle {QUEST_KILL_IDLE_SECONDS // 60} "
                      f"min: no progress toward "
                      f"{self.target_name or self.part}")
            return
        if time.monotonic() - self.last_request > 2.0:
            await client.request_quests()
            self.last_request = time.monotonic()
        await super().tick(client)


class KeyThenContainerTask(BotTask):
    """Acquire an authored access key, then loot a specific quest chest."""

    TUNNEL_STAGING_MAP = "/shattered_islands/world_3_82_-1"
    TUNNEL_STAGING_XY = (13, 3)

    def __init__(self, graph: WorldGraph, action: Action):
        super().__init__(f"key-container:{action.item}")
        self.graph, self.action = graph, action
        self.child: BotTask | None = None
        self.acquiring = False
        # Whether the chest is reachable without her keys, asked on the
        # planner worker (ROUTING 1.12).
        self._key_plans = BackgroundPlans()
        weakref.finalize(self, self._key_plans.forget, "way")

    def _way_open(self, client: AtrinikClient) -> bool | None:
        """Whether an unlocked route leads to the chest from where she
        stands: a whole-world search, so on the planner worker; None until
        it has answered."""
        graph, place = self.graph, self.action.place
        start = (client.state.map.path,
                 (client.state.map.world_x, client.state.map.world_y))

        def search(_proxy) -> bool:
            try:
                graph.planner_view(planner.worker_generation()).route_points(
                    *start, place.map_path, [(place.x, place.y)],
                    allow_locked=False)
            except ValueError:
                return False
            return True

        answer = self._key_plans.get("way", graph, client, search,
                                     # A push within the same part of the
                                     # map changes nothing.
                                     key=(start[0], min(graph._component(*start),
                                                        default=start[1])))
        return None if answer is PLANNING else answer

    async def tick(self, client: AtrinikClient) -> None:
        if self.status == TaskStatus.READY:
            await self.start(client)
        if self.child is not None:
            await self.child.tick(client)
            if self.child.status == TaskStatus.FAILED:
                if (self.acquiring and client.state.map.path ==
                        "/shattered_islands/world_4_85"):
                    # Death returns the character to Incuna. Re-enter through
                    # the keyed gate and rebuild the northern approach instead
                    # of retrying the tunnel-only route from the bind point.
                    self.child = None
                    self.acquiring = False
                    return
                self.fail(self.child.error)
            elif self.child.status == TaskStatus.COMPLETE:
                if self.acquiring:
                    self.complete()
                else:
                    self.child = None
            return
        has_key = any("western gate key" in item.name.casefold()
                      for item in client.state.inventory)
        if not has_key:
            self.child = DialogAtTask(
                self.graph, NPC[self.action.npc], self.action.npc,
                self.action.choices)
            return
        assert self.action.place is not None
        way_open = self._way_open(client)
        if way_open is None:
            return
        if not way_open:
            # Incuna's north gate legitimately needs the key already in the
            # inventory, while the south shortcut is locked by the key the
            # chief drops. First cross the city gate and enter the tunnels
            # with owned keys enabled. From the stairs onward the quest chest
            # is reachable through the unlocked northern loop.
            self.child = NavigateTask(
                self.graph, self.TUNNEL_STAGING_MAP,
                self.TUNNEL_STAGING_XY, allow_locked=True)
            return
        acquire = AcquireContainerItemTask(
            self.graph, self.action.place, self.action.item)
        self.child = NavigateThenTask(
            self.graph, self.action.place.map_path, acquire,
            (self.action.place.x, self.action.place.y),
            # The chief only drops the south-shortcut key; the talisman is in
            # the chest at (19, 1). Clear threats encountered on the unlocked
            # northern route, but do not farm the chief as the objective.
            allow_locked=False,
            combat_approach=True)
        self.acquiring = True


class DependencyQuestTask(BotTask):
    """Finish another formal quest that supplies a required unique item."""

    def __init__(self, graph: WorldGraph, quest_name: str, item_pattern: str,
                 catalog: dict[str, QuestDefinition]):
        super().__init__(f"dependency:{quest_name}")
        self.pattern = re.compile(item_pattern, re.I)
        self.child = CatalogQuestTask(graph, POLICIES[quest_name], catalog)

    async def tick(self, client: AtrinikClient) -> None:
        if self.status == TaskStatus.READY:
            await self.start(client)
        if any(self.pattern.search(item.name) for item in client.state.inventory):
            self.complete()
            return
        await self.child.tick(client)
        if self.child.status == TaskStatus.FAILED:
            self.fail(self.child.error)
        elif self.child.status == TaskStatus.COMPLETE:
            self.fail("dependency is complete but its unique reward item is missing")


class CatalogQuestTask(BotTask):
    """Resume one compiled formal quest from its live per-character state."""

    def __init__(self, graph: WorldGraph, policy: QuestPolicy,
                 catalog: dict[str, QuestDefinition] | None = None, *,
                 combat_build: str = ""):
        super().__init__(f"quest:{policy.name}")
        self.graph, self.policy = graph, policy
        # The combat build she fields (builds.BUILDS; "" for none): a caster
        # build's kill steps fight as the farm circuit does
        # (_quest_kill_fighting).
        self.combat_build = combat_build
        self.catalog = catalog or load_catalog()
        self.definition = self.catalog[policy.name]
        self.parts = {part.name: part for part in flatten_parts(self.definition.parts)}
        self.child: BotTask | None = None
        self.last_request = 0.0
        self._examined = False

    # How often the journal is asked for while she hunts for a part.
    HUNT_JOURNAL_SECONDS = 5.0

    async def _hunt_over(self, client: AtrinikClient) -> bool:
        """Whether the journal says the part she walks or hunts for (a farm
        or kill trip, _action_task) is over (a completed quest lists no
        parts), asked every HUNT_JOURNAL_SECONDS
        and never answered yes in a fight. Loot does not count: a corpse she
        leaves things in would hold her until the next boss.

        Live on 2026-12-23 she handed a boss's letter in and set out for the
        next one before the journal had caught up. The boss drops it only
        for the open part, so she killed him again and again until the
        trip's 90-minute cap."""
        part_name = getattr(self.child, "quest_part", "")
        if not part_name:
            return False
        if time.monotonic() - self.last_request > self.HUNT_JOURNAL_SECONDS:
            await client.request_quests()
            self.last_request = time.monotonic()
        quest = client.state.quests.get(self.policy.name)
        over = quest is not None and (quest.status == "completed" or any(
            part.name == part_name and part.status in ("done", "completed", "failed")
            for part in quest.parts))
        return over and (
            not FarmCircuitTask._busy_finishing_fight_or_loot(
                client, self.child.task, held=True))

    @staticmethod
    def _has_objective(client: AtrinikClient, objective: QuestObjective,
                       pattern_override: str = "", face: str = "") -> bool:
        if objective.kind != "item":
            return False
        pattern = re.compile(pattern_override or objective.name or
                             objective.archetype.replace("_", " "), re.I)
        return sum(i.quantity for i in client.state.inventory
                   if pattern.search(i.name) and
                   not i.flags & c.ITEM_UNPAID and
                   (not face or client.faces.get(i.face) == face)) >= objective.quantity

    async def _crystal_ready(self, client: AtrinikClient, capacity: int) -> bool | None:
        """Whether her quest crystal holds ``capacity``; None while she
        examines it. Without a crystal the pool makes a new one. One she
        cannot read fails the step: it might be the finished one."""
        crystals = [item for item in client.state.inventory
                    if item.item_type == c.TYPE_POWER_CRYSTAL and
                    not item.flags & c.ITEM_UNPAID and
                    "gandyld's mana crystal" in item.name.casefold()]
        for crystal in crystals:
            if ManaCrystal.known(crystal) is not None:
                continue
            if not self._examined:
                self._examined = True
                crystal.extra.pop("crystal_examine_retry_at", None)
            if not await ManaCrystal.learn(client, crystal) and \
                    ManaCrystal.known(crystal) is None:
                self.fail("could not read the crystal's capacity")
            return None
        return any(ManaCrystal.known(crystal)[0] >= capacity for crystal in crystals)

    def _choices(self, npc: str, *, action: str = "", uid: str = "",
                 spec: Action | None = None) -> tuple[str, ...]:
        if spec and spec.choices:
            return spec.choices
        return dialogue_choices(
            self.definition, npc, action=action, uid=uid,
            object_arch=(spec.object_arch if spec else ""),
            object_name=(spec.object_name if spec else ""),
        )

    def _dialog_task(self, spec: Action, *, action: str = "", uid: str = "") -> BotTask:
        assert spec.place is not None
        return DialogAtTask(self.graph, spec.place, spec.npc,
                            self._choices(spec.npc, action=action, uid=uid, spec=spec))

    def _action_task(self, action: Action, part_name: str, *,
                     client: AtrinikClient | None = None) -> BotTask:
        """The trip for ``action``; with ``client``, a quest farm or kill
        trip may cross hazard maps from her level (allow_quest_transit)."""
        task = self._new_action_task(action, part_name, client=client)
        if (client is not None and isinstance(task, NavigateThenTask) and
                action.kind in ("farm", "kill")):
            task.quest_part = part_name
            allow_quest_transit(task.navigation, client)
            if task.navigation.allow_ranged_hazard_fallback:
                heal, flee = DialogAtTask.HAZARD_SAFETY
                task.safety = SafetyPolicy(heal_below=heal, flee_below=flee)
        return task

    def _quest_kill_fighting(self, action: Action,
                             client: AtrinikClient | None) -> dict:
        """QuestKillTask's keyword arguments for the build she fields.

        Live, on 2026-12-07, Sera (level 43, fielding the Wizardry cone
        build) fought Torathog's stone giant guards with her sword at full
        mana: the kill step was built bare, with no build and none of the
        map's resident data, so she walked onto his spawn and meleed. A
        fielded caster build with a spell she can cast now fights as the
        farm circuit fights it (FarmCircuitTask._new_child): spells only,
        the build's gear, and the map's resident spawn data
        (navigation.farm_spawn_plan) for pulls, storm groups and retreats.
        A patrol point on a spawn becomes that spawn's clear pull square or
        storm group square when the plan has one (a storm square only for a
        cone caster). The spawn point itself never follows: walking onto it
        wakes what the square was chosen to avoid. A storm square she passes
        (storm_patrol_skip: short of mana, a kind out of her league) holds
        her where she is until it clears, at most QUEST_KILL_IDLE_SECONDS
        without progress (QuestKillTask.idle) and within the errand's
        time cap.
        Without a caster build the step is the patrol and target alone; only
        the bow build pulls with a bow she carries.
        """
        assert action.place is not None
        patrol = list(action.patrol)
        fighting: dict = {"patrol": patrol,
                          "allow_launchers": self.combat_build == "bow"}
        build = self.combat_build
        if client is None or build not in builds.BUILDS:
            return fighting
        spell = builds.build_spell(build, client.state, self.graph.spell_levels())
        if not spell:
            return fighting
        plan = farm_spawn_plan(self.graph, action.place.map_path,
                               action.target, build_spell=spell)
        squares = [plan.pull_squares.get(point, point)
                   for point in patrol] or plan.patrol
        fighting.update(
            plan.farm_kwargs(), patrol=list(dict.fromkeys(squares)),
            combat_skill="wizardry spells", combat_spell=spell,
            allow_launchers=False)
        return fighting

    def _field_quest_build(self, task: FarmTask) -> None:
        """Mark a quest kill made by _quest_kill_fighting as fielding her
        caster build, as FarmCircuitTask._new_child marks its farm."""
        if task.combat_spell and self.combat_build in builds.BUILDS:
            task.fielded_caster = True
            task.gear_style_override = builds.BUILDS[self.combat_build].gear_style

    def _farm_walk(self, action: Action, task: FarmTask) -> NavigateThenTask:
        """The walk to a farm or kill step's map, ending in the room its
        patrol is in, and the patrol kept to that room.

        Live on 2026-12-22 a walk ended at the first room of the map she
        came into; the boss's corridor is not joined to it inside the map,
        and she held there with no way to her patrol square."""
        assert action.place is not None
        path = action.place.map_path
        walk = NavigateThenTask(self.graph, path, task, combat_approach=True)
        room = patrol_room(self.graph, path, task.patrol)
        if room:
            walk.navigation.room, task.patrol = tuple(room), room
        return walk

    def _new_action_task(self, action: Action, part_name: str, *,
                         client: AtrinikClient | None = None) -> BotTask:
        if action.kind == "dialog":
            part = self.parts.get(part_name)
            uid = part.uid if part else ""
            goal = action.goal_action or (
                "start" if action.object_arch or action.object_name else "complete")
            return self._dialog_task(
                action, action=goal, uid=action.goal_uid or uid)
        assert action.place is not None
        if action.kind == "visit":
            return defended_walk(self.graph, action.place, client)
        if action.kind == "apply":
            return ApplyAtTask(self.graph, action.place, action.item)
        if action.kind == "apply_ground":
            return apply_ground_trip(self.graph, action)
        if action.kind == "apartment_tutorial":
            return IncunaApartmentTutorialTask(self.graph, action)
        if action.kind == "container":
            return AcquireContainerItemTask(
                self.graph, action.place, action.item, action.object_name,
                action.quantity)
        if action.kind == "container_sweep":
            return AcquireContainerItemsTask(self.graph, action)
        if action.kind == "buy":
            return BuyItemTask(self.graph, action.place, action.item)
        if action.kind == "dependency":
            return DependencyQuestTask(
                self.graph, action.item, action.target, self.catalog)
        if action.kind == "key_container":
            return KeyThenContainerTask(self.graph, action)
        if action.kind == "farm":
            task = FarmTask(
                zone=action.place.map_path, target=action.target, item=action.item,
                quantity=action.quantity, patrol=list(action.patrol),
                # The bow she carries to train with (builds.training_kit) is
                # no pull weapon here.
                allow_launchers=self.combat_build == "bow",
                loot=LootPolicy(take_all=False, include=(action.item,)),
                priority_spawns=[(
                    action.place.x, action.place.y, action.target)],
            ) if action.item else QuestKillTask(
                self.policy.name, part_name, zone=action.place.map_path,
                target=action.target,
                loot=LootPolicy(take_all=True),
                priority_spawns=[(
                    action.place.x, action.place.y, action.target)],
                **self._quest_kill_fighting(action, client),
            )
            if not action.item:
                self._field_quest_build(task)
            return self._farm_walk(action, task)
        if action.kind == "kill":
            task = QuestKillTask(
                self.policy.name, part_name, zone=action.place.map_path,
                target=action.target,
                loot=LootPolicy(take_all=True),
                priority_spawns=[(
                    action.place.x, action.place.y, action.target)],
                **self._quest_kill_fighting(action, client),
            )
            self._field_quest_build(task)
            return self._farm_walk(action, task)
        raise ValueError(f"unknown quest action kind {action.kind}")

    async def tick(self, client: AtrinikClient) -> None:
        if self.status == TaskStatus.READY:
            await self.start(client)
        if client.state.phase != "playing":
            return
        if not client.state.quests_loaded:
            if time.monotonic() - self.last_request > 1.0:
                await client.request_quests()
                self.last_request = time.monotonic()
            return
        quest = client.state.quests.get(self.policy.name)
        if (quest and quest.status == "completed" and
                not getattr(self.child, "quest_part", "")):
            self.complete()
            return
        if self.child is not None:
            over = await self._hunt_over(client)
            if over:
                client.record_action("quest-hunt-over", f"{self.policy.name}: "
                                     f"{self.child.quest_part} is no longer open")
            else:
                await self.child.tick(client)
            if self.child.status == TaskStatus.FAILED:
                self.fail(f"{self.child.name}: {self.child.error}")
                return
            if not over and self.child.status != TaskStatus.COMPLETE:
                farm = getattr(self.child, "task", None)
                if (isinstance(farm, FarmTask) and
                        (client.state.map.world_x, client.state.map.world_y)
                        not in farm.patrol and
                        FarmCircuitTask._may_leave_given_up(client, farm)):
                    # As the farm circuit leaves such a farm, never mid-fight.
                    await client.clear_actions()
                    await client.set_combat(False)
                    self.fail(f"patrol stalled on {farm.zone}: no way to any "
                              "patrol square")
                return
            await client.clear_actions()
            await client.set_combat(False)
            await client.clear_target()
            self.child = None
            await client.request_quests()
            self.last_request = time.monotonic()
            return
        if time.monotonic() - self.last_request > 3.0:
            await client.request_quests()
            self.last_request = time.monotonic()
        if quest is None:
            if (self.policy.name == "Lost Memories" and
                    client.state.map.path in (
                        LostMemoriesArrivalTask.OCEAN_MAP,
                        *LostMemoriesArrivalTask.LOWER_DECKS,
                    )):
                self.child = LostMemoriesArrivalTask(self.graph)
                return
            first = flatten_parts(self.definition.parts)[0]
            if self.policy.start.kind == "dialog":
                self.child = self._dialog_task(
                    self.policy.start, action="start", uid=first.uid)
            else:
                self.child = self._action_task(self.policy.start, first.name, client=client)
            return
        part_name = active_part(client, self.policy)
        if not part_name:
            return
        policy = self.policy.parts.get(part_name)
        if policy is None:
            self.fail(f"no route policy for active part {part_name!r}")
            return
        definition = self.parts.get(part_name)
        objectives = definition.objectives if definition else []
        live = next((p for p in quest.parts if p.name == part_name), None)
        satisfied = bool(objectives) and all(
            self._has_objective(client, objective, policy.objective_pattern, policy.face)
            if objective.kind == "item"
            else bool(live and live.current is not None and live.required is not None
                      and live.current >= live.required)
            for objective in objectives
        )
        if policy.capacity:
            ready = await self._crystal_ready(client, policy.capacity)
            if ready is None:
                return
            satisfied = ready
        if objectives and not satisfied:
            self.child = self._action_task(policy.action, part_name, client=client)
            return
        if not objectives and (policy.action.kind != "dialog" or
                               policy.action.goal_action):
            self.child = self._action_task(policy.action, part_name, client=client)
            return
        npc = policy.turnin_npc or policy.action.npc
        place = policy.turnin_place or policy.action.place
        if not npc or place is None:
            self.child = self._action_task(policy.action, part_name, client=client)
            return
        uid = policy.turnin_uid or (definition.uid if definition else "")
        spec = Action("dialog", place, npc)
        self.child = DialogAtTask(
            self.graph, place, npc,
            policy.turnin_choices or
            policy.action.choices or
            self._choices(npc, action="complete", uid=uid, spec=spec),
        )


class QuestStepTask(CatalogQuestTask):
    """One step of a quest, for autoplay's chooser (agenda.py).

    It ends when the quest journal changes (the quest started, a part begun
    or finished), so her survival checks, her shops and the chooser get
    their turn before the next step, which resumes from the journal. It
    fails after MAX_CHILDREN trips and talks that changed nothing. Autoplay
    ends it on a death, an emergency recall and its time limit. A quest in
    a place she cannot walk home from runs to its end (``whole``).
    """

    MAX_CHILDREN = 6
    # The journal follows the dialogue that changed it.
    JOURNAL_WAIT_SECONDS = 2.0
    # Steps whose own task walks undefended: a defended walk goes first.
    BARE_WALKS = frozenset({"apply", "buy", "container", "container_sweep"})

    def __init__(self, *args, whole: bool = False, **kwargs):
        super().__init__(*args, **kwargs)
        self.whole = whole
        self._journal: tuple | None = None
        self._children = 0
        self._last_child: BotTask | None = None
        self._ended_at = 0.0
        self._walks_to_start = False

    def _journal_now(self, client: AtrinikClient) -> tuple:
        quest = client.state.quests.get(self.policy.name)
        if quest is None:
            return ()
        return (quest.status, *sorted((part.name, part.status) for part in quest.parts))

    def _new_action_task(self, action: Action, part_name: str, *,
                         client: AtrinikClient | None = None) -> BotTask:
        if (client is not None and action.kind in self.BARE_WALKS and
                action.place is not None and
                client.state.map.path != action.place.map_path):
            return defended_walk(self.graph, action.place, client)
        return super()._new_action_task(action, part_name, client=client)

    async def tick(self, client: AtrinikClient) -> None:
        if self.child is not None and self.policy.start.kind == "visit":
            # The place itself starts the quest and moves her off its
            # square, so the walk never arrives: the journal says so.
            if self.policy.name not in client.state.quests:
                self._walks_to_start = True
                if time.monotonic() - self.last_request > 3.0:
                    await client.request_quests()
                    self.last_request = time.monotonic()
            elif self._walks_to_start:
                self.complete()
                return
        if self.child is None and client.state.quests_loaded:
            now = self._journal_now(client)
            if self._journal is None or self.whole and now != self._journal:
                self._journal, self._children = now, 0
            elif now != self._journal:
                self.complete()
                return
            elif time.monotonic() - self._ended_at < self.JOURNAL_WAIT_SECONDS:
                return
            elif self._children >= self.MAX_CHILDREN:
                self.fail(f"{self._children} tries changed nothing in the quest")
                return
            quest = client.state.quests.get(self.policy.name)
            if (quest is not None and quest.status != "completed" and
                    not active_part(client, self.policy)):
                self.fail("the quest has no step left to do")
                return
        await super().tick(client)
        if self.child is not None and self.child is not self._last_child:
            self._children += 1
        elif self.child is None and self._last_child is not None:
            self._ended_at = time.monotonic()
        self._last_child = self.child


RECOMMENDED_QUEST_ORDER = (
    "Escaping the Deserted Island", "Lost Memories", "Lairwenn's Notes",
    "Melanye's Lost Walking Stick", "Shipment of Charob Beer",
    "Frevia's Tomboyish Fairy", "Crazymix's Alchemical Reagents",
    "Fort Sether Illness", "Clearhaven Mine", "Galann's Revenge",
    "Gandyld's Mana Crystal",
    "Construction of Telescope", "The Mushroom Demon", "Two Lovers Doomed",
    "Rescuing Lynren", "Portal of Llwyfen",
)


class AllFormalQuestsTask(BotTask):
    """Complete all formal quests, resuming from live character state."""

    def __init__(self, graph: WorldGraph,
                 catalog: dict[str, QuestDefinition] | None = None):
        super().__init__("quests:all-formal")
        self.graph = graph
        self.catalog = catalog or load_catalog()
        self.index = 0
        self.child: BotTask | None = None

    async def tick(self, client: AtrinikClient) -> None:
        if self.status == TaskStatus.READY:
            await self.start(client)
        if client.state.phase != "playing":
            return
        if not client.state.quests_loaded:
            await client.request_quests()
            return
        while self.index < len(RECOMMENDED_QUEST_ORDER):
            name = RECOMMENDED_QUEST_ORDER[self.index]
            quest = client.state.quests.get(name)
            if quest and quest.status == "completed":
                self.index += 1
                continue
            break
        if self.index >= len(RECOMMENDED_QUEST_ORDER):
            self.complete()
            return
        if self.child is None:
            name = RECOMMENDED_QUEST_ORDER[self.index]
            self.child = (EscapingDesertedIslandTask(self.graph)
                          if name == "Escaping the Deserted Island" else
                          CatalogQuestTask(
                              self.graph, POLICIES[name], self.catalog))
        await self.child.tick(client)
        if self.child.status == TaskStatus.FAILED:
            self.fail(f"{self.child.name}: {self.child.error}")
        elif self.child.status == TaskStatus.COMPLETE:
            self.child = None
            self.index += 1
            await client.request_quests()
