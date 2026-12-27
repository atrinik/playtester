"""Character-independent live world state reconstructed from server packets."""

from __future__ import annotations

import copy
import time
from dataclasses import dataclass, field
from typing import Any

from . import constants as c
from .hunger import FoodWatch


@dataclass(slots=True)
class Character:
    archetype: str
    name: str
    region: str
    animation: int
    level: int


@dataclass(slots=True)
class Item:
    tag: int
    location: int = 0
    flags: int = 0
    weight: float = 0.0
    face: int = 0
    direction: int = 0
    item_type: int = 0
    subtype: int = 0
    quality: int = 255
    condition: int = 255
    required_level: int = 0
    required_skill_tag: int = 0
    name: str = ""
    animation: int = 0
    animation_speed: int = 0
    quantity: int = 1
    glow: str = ""
    glow_speed: int = 0
    extra: dict = field(default_factory=dict)


@dataclass(slots=True)
class MapObject:
    layer: int
    face: int
    object_flags: int
    flags: int
    name: str = ""
    name_color: str = ""
    target_id: int = 0
    is_friend: bool = False
    target_hp: int = 0
    direction: int = 0
    # For animated map objects the wire ``face`` field is actually an
    # animation-table ID. Keep that ID explicit; the following packet byte is
    # animation speed, not another identifier.
    animation: int = 0
    animation_speed: int = 0
    # Which part of a multi-square object this is (constants.MULTIPART_SHAPES).
    quick_pos: int = 0
    # What its animation shows it doing (constants.ANIM_MOVING, ANIM_ATTACKING).
    anim_flags: int = 0
    # The object exactly as the server sent it, for the dashboard's drawn map
    # (scene_feed.py), which shows more of it than she needs.
    wire: bytes = field(default=b"", repr=False, compare=False)


def body_squares(x: int, y: int, obj: MapObject | None) -> list[tuple[int, int]]:
    """Every square a creature seen at x, y stands on.

    The server names a 2x2 dragon on one square only, whichever of its parts
    is first in sight from the south-east (request.c); selecting it takes
    that square, but it blocks and strikes from them all."""
    shape, part = divmod(getattr(obj, "quick_pos", 0) or 0, 16)
    width, parts = c.MULTIPART_SHAPES.get(shape, (1, 1))
    if part >= parts:
        return [(x, y)]
    x, y = x - part % width, y - part // width
    return [(x + n % width, y + n // width) for n in range(parts)]


def body_gap(x: int, y: int, obj: MapObject | None, to_x: int, to_y: int) -> int:
    """How many squares to_x, to_y is from the nearest square of a creature
    seen at x, y: 1 is beside it, 0 inside it."""
    return min(max(abs(to_x - body_x), abs(to_y - body_y))
               for body_x, body_y in body_squares(x, y, obj))


# Floor, floor mask and wall: the per-sub-layer kinds the client keeps in fog.
REMEMBERED_LAYER_KINDS = frozenset({0, 1, 4})


@dataclass(slots=True)
class Tile:
    darkness: list[int] = field(default_factory=lambda: [0] * 7)
    # Wire radiance is Q5.11, independent of target authority.
    support_height: int = 0
    objects: dict[int, MapObject] = field(default_factory=dict)
    fogged: bool = False
    # Only for the dashboard's drawn map (scene_feed.py): the local light and
    # the occluder as the server sent them, whether it said if the tile is in
    # sight, and whether it cleared it, so that it lists it afresh next time.
    local_wire: bytes = field(default=b"", repr=False, compare=False)
    occluder_wire: bytes = field(default=b"", repr=False, compare=False)
    fog_told: bool = field(default=False, repr=False, compare=False)
    cleared: bool = field(default=False, repr=False, compare=False)
    # Layers from before the last clear that the server has not listed since:
    # they are gone, though she still remembers them.
    unlisted: frozenset[int] = field(default=frozenset(), repr=False, compare=False)

    @property
    def fog_of_war(self) -> bool:
        """Compatibility observation backed by the authority fog flag."""
        return self.fogged

    @fog_of_war.setter
    def fog_of_war(self, value: bool) -> None:
        self.fogged = bool(value)

    def copy(self) -> "Tile":
        """A tile of its own, to change while this one stays as it is. The
        map objects are shared: a decoder replaces one, never edits it."""
        return Tile(list(self.darkness), self.support_height,
                    dict(self.objects), self.fogged, self.local_wire,
                    self.occluder_wire, self.fog_told, self.cleared,
                    self.unlisted)

    def remember_as_fog(self) -> None:
        """Keep remembered geometry and forget transient state, like the client.

        Classic's map_clear_live_cell() drops item, item2, living and effect
        layers but keeps floor, floor-mask and wall layers as fog-of-war
        memory. Wire layers are 7 * sub_layer + object_layer - 1, so geometry
        is layer % 7 in (0, 1, 4).
        """
        self.objects = {layer: obj for layer, obj in self.objects.items()
                        if layer % 7 in REMEMBERED_LAYER_KINDS}
        self.fogged = True

    @property
    def targets(self) -> list[MapObject]:
        if self.fogged:
            return []
        return [obj for obj in self.objects.values() if obj.target_id]


@dataclass(slots=True, frozen=True)
class TileAnimation:
    """One MAP2 tile animation (``MAP_EXT_ANIM``): the damage number the
    server shows on a tile whose living object was hit this round
    (``ANIM_DAMAGE``, the damage dealt) or the kill marker where something
    died (``ANIM_KILL``), server ``socket/request.c``. ``x``, ``y`` are
    world squares on ``map`` at ``depth``; ``at`` is the wall clock."""

    at: float
    map: str
    x: int
    y: int
    depth: int
    sub_layer: int
    kind: int
    value: int


@dataclass(slots=True, frozen=True)
class PartyVitals:
    """One party member's health and mana in percent (1 to 100), from
    ``CMD_PARTY_UPDATE`` or ``CMD_PARTY_WHO`` (server ``party.c``)."""

    name: str
    hp: int
    sp: int


# The tile animations GameState keeps, newest last.
MAX_TILE_ANIMATIONS = 512


# DRAWINFO channels that carry player chat (constants.CHAT_TYPE_*).
CHAT_MESSAGE_TYPES = frozenset({3, 4, 5, 7})
# The markup naming a player, which frames speech on any channel ("[a=#
# charname]Zoey[/a] says: ..."); server feedback never quotes a player.
PLAYER_NAME_LINK = "[a=#charname]"


@dataclass(slots=True)
class MapState:
    name: str = ""
    path: str = ""
    raw_path: str = ""
    region: str = ""
    region_longname: str = ""
    music: str = ""
    weather: str = ""
    width: int = 17
    height: int = 17
    world_x: int = 0
    world_y: int = 0
    player_x: int = 8
    player_y: int = 8
    player_sub_layer: int = 0
    in_building: bool = False
    tiles: dict[tuple[int, int], Tile] = field(default_factory=dict)
    # MAP2 carries independently cached maps from six levels below through six
    # levels above the player's current map.  ``tiles`` remains the depth-zero
    # compatibility view used by the navigation policy.
    level_tiles: dict[int, dict[tuple[int, int], Tile]] = field(default_factory=dict)
    # Actor counts the server would not select, with the monotonic time until
    # which they are no longer offered as targets.
    ignored_targets: dict[int, float] = field(default_factory=dict)
    # The tile animations of the MAP2 generation being built or last
    # published: (view x, view y, depth, sub-layer, kind, value). The
    # client turns them into GameState.tile_animations on publish.
    animations: list[tuple[int, int, int, int, int, int]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if 0 in self.level_tiles:
            self.tiles = self.level_tiles[0]
        else:
            self.level_tiles[0] = self.tiles

    def staged_copy(self) -> "MapState":
        """This map for a packet to change, published only once the whole
        packet is valid; this one stays exactly as it is.

        The containers are the copy's own and the Tile objects are shared,
        so a published tile must never be changed in place: the decoder
        puts a Tile.copy() in the copy's place first
        (AtrinikClient._map_tile_copy). A deep copy of every tile here held
        the event loop for each map packet, with only a few tiles changed.
        """
        staged = copy.copy(self)
        staged.level_tiles = {depth: dict(tiles)
                              for depth, tiles in self.level_tiles.items()}
        # ``tiles`` is normally the depth-zero level itself: keep it so.
        depth = next((depth for depth, tiles in self.level_tiles.items()
                      if tiles is self.tiles), None)
        staged.tiles = (dict(self.tiles) if depth is None
                        else staged.level_tiles[depth])
        staged.ignored_targets = dict(self.ignored_targets)
        staged.animations = list(self.animations)
        return staged

    def tiles_at_depth(self, depth: int) -> dict[tuple[int, int], Tile]:
        if not -6 <= depth <= 6:
            raise ValueError("map depth outside MAP2 range")
        return self.level_tiles.setdefault(depth, {})

    def tile(self, x: int, y: int, depth: int = 0) -> Tile:
        return self.tiles_at_depth(depth).setdefault((x, y), Tile())

    def clear(self, x: int, y: int, depth: int = 0) -> None:
        self.tiles_at_depth(depth)[(x, y)] = Tile()

    def scroll(self, dx: int, dy: int) -> None:
        shifted: dict[tuple[int, int], Tile] = {}
        for depth, tiles in self.level_tiles.items():
            shifted: dict[tuple[int, int], Tile] = {}
            for (x, y), tile in tiles.items():
                nx, ny = x - dx, y - dy
                if 0 <= nx < self.width and 0 <= ny < self.height:
                    shifted[(nx, ny)] = tile
            self.level_tiles[depth] = shifted
        self.tiles = self.level_tiles.setdefault(0, {})

    def scroll_depths(self, zoff: int) -> None:
        shifted: dict[int, dict[tuple[int, int], Tile]] = {}
        for depth, tiles in self.level_tiles.items():
            new_depth = depth - zoff
            if -6 <= new_depth <= 6:
                shifted[new_depth] = tiles
        self.level_tiles = shifted
        self.tiles = self.level_tiles.setdefault(0, {})

    def target_ignored(self, target_id: int) -> bool:
        return self.ignored_targets.get(target_id, 0.0) > time.monotonic()

    # Every visible actor, set-aside ones included: threat detection must
    # still see them. Choosing whom to attack consults target_ignored.
    def targets(self, friendly: bool | None = None):
        for (x, y), tile in self.tiles.items():
            for obj in tile.targets:
                if friendly is None or obj.is_friend == friendly:
                    yield x, y, obj

    def depth_targets(self, friendly: bool | None = None):
        for depth, tiles in self.level_tiles.items():
            for (x, y), tile in tiles.items():
                for obj in tile.targets:
                    if friendly is None or obj.is_friend == friendly:
                        yield depth, x, y, obj


@dataclass(slots=True)
class InterfaceState:
    title: str = ""
    text: str = ""
    links: list[str] = field(default_factory=list)
    input_text: str | None = None
    input_prepend: str = ""
    autocomplete: str = ""
    objects: list[Item] = field(default_factory=list)


@dataclass(slots=True)
class QuestPartProgress:
    name: str
    description: str = ""
    status: str = "active"
    current: int | None = None
    required: int | None = None


@dataclass(slots=True)
class QuestProgress:
    name: str
    status: str = "active"
    parts: list[QuestPartProgress] = field(default_factory=list)


# The apartment the intro quests give every character; other apartments and
# houses are private, so their beds cannot be used without owning them.
STARTER_APARTMENT = "/shattered_islands/strakewood_island/apartments/apartment_cheap"
STARTER_APARTMENT_BED = (4, 1)
NORMAL_APARTMENT = "/shattered_islands/strakewood_island/apartments/apartment_normal"


@dataclass(frozen=True, slots=True)
class ApartmentLayout:
    """One Strakewood apartment tier, as its map and the seller script
    (python/Apartments.py, python/generic/apartment_seller.py) author it.

    ``entry`` is where the teleporter puts her, and where an upgrade drops
    everything the old apartment held, loose (server main.c
    swap_apartments). ``containers`` are (square, name, capacity kg) in the
    order storage fills them: biggest first."""

    tier: str
    price: int
    entry: tuple[int, int]
    containers: tuple[tuple[tuple[int, int], str, float], ...]
    # Free floor squares a sack she buys may stand on, one each (not the
    # entry, the exit or the door): her top apartment's overflow.
    sack_squares: tuple[tuple[int, int], ...] = ()

    @property
    def spots(self) -> tuple[tuple[int, int], ...]:
        return tuple(spot for spot, _, _ in self.containers)

    def container_name(self, spot: tuple[int, int]) -> str:
        return next((name for where, name, _ in self.containers if where == spot),
                    "chest")

    @property
    def capacity(self) -> float:
        return sum(kg for _, _, kg in self.containers)


# The apartments she can own, cheapest first; Darlin sells the next one up.
APARTMENT_LAYOUTS: dict[str, ApartmentLayout] = {
    # The 225 kg chest_4 and the 125 kg chest_sw_1 by the bed.
    STARTER_APARTMENT: ApartmentLayout(
        "cheap", 3000, (1, 2),
        (((1, 3), "chest", 225.0), ((4, 3), "chest", 125.0))),
    # chest_w1, the weapon rack, chest_4, the bookcase and the desk: none
    # restricts what it holds.
    NORMAL_APARTMENT: ApartmentLayout(
        "normal", 25000, (1, 2),
        (((1, 5), "chest", 350.0), ((3, 3), "weapon rack", 250.0),
         ((5, 1), "chest", 225.0), ((3, 2), "bookcase", 140.0),
         ((5, 4), "desk", 45.0)),
        ((4, 2), (5, 2), (4, 3), (5, 3), (1, 4), (2, 4), (3, 4), (4, 4),
         (2, 5), (3, 5), (4, 5))),
}


def apartment_layout(path: str) -> ApartmentLayout:
    """The layout of ``path``, else the starter apartment's."""
    return APARTMENT_LAYOUTS.get(path) or APARTMENT_LAYOUTS[STARTER_APARTMENT]


def next_apartment(path: str) -> str | None:
    """The modelled tier Darlin sells above ``path``, if any."""
    paths = list(APARTMENT_LAYOUTS)
    if path not in paths or paths.index(path) + 1 >= len(paths):
        return None
    return paths[paths.index(path) + 1]


@dataclass(slots=True)
class GameState:
    phase: str = "disconnected"
    account: str = ""
    connection_id: str = ""
    previous_connection_id: str = ""
    previous_connection_time: int = 0
    characters: list[Character] = field(default_factory=list)
    player_tag: int = 0
    player_name: str = ""
    # Constructed/test states are complete by default. The live client lowers
    # this at PLAYER login and raises it only after the server's authoritative
    # delete-and-replace inventory packet has been decoded atomically.
    inventory_replay_complete: bool = True
    stats: dict[str, int | float] = field(default_factory=dict)
    stat_observed_at: dict[str, float] = field(default_factory=dict)
    # Whether food still matters (hunger.food_obsolete): "on", "off" or
    # "auto". A constructed state keeps the hunger rules; the live client
    # takes the command line's setting (on, for the live server).
    food_obsolete: str = "off"
    food_watch: FoodWatch = field(default_factory=FoodWatch)
    bank_balance: int = 0
    bank_balance_known: bool = False
    bank_balance_observed_at: float = 0.0
    last_bank_deposit_at: float = 0.0
    depletion_points: int = 0
    depletion_points_known: bool = False
    # The status effects the server reports on her, by key
    # (ailments.Status), and whether it has reported any set since login.
    statuses: dict[str, Any] = field(default_factory=dict)
    statuses_known: bool = False
    last_upgrade_shop_sweep_at: float = 0.0
    last_upgrade_shop_sweep_level: int = 0
    last_upgrade_shop_sweep_wallet: int = 0
    last_upgrade_shop_sweep_policy: int = 0
    active_upgrade_shop_sweep_policy: int = 0
    active_upgrade_shop_sweep_cursor: int = 0
    last_recall_shop_check_at: float = 0.0
    # Why the last attempt to replace her recall source came to nothing
    # (a failed or fruitless recall shop, a failed ship key), and when:
    # recall_alerts' recall-unavailable note, kept across restarts.
    recall_unavailable: str = ""
    recall_unavailable_at: float = 0.0
    last_utility_shop_check_at: float = 0.0
    # The farm circuit's heal restock (FarmCircuitTask._needs_heal_restock):
    # why the last one came to nothing, and the wall-clock time before
    # which she does not try again; heal_restock_alerts shows the note.
    heal_restock_note: str = ""
    heal_restock_retry_until: float = 0.0
    # What her apartment chest holds, as far as she knows (storage.py): her
    # deposits and retrievals, replaced by the chest's contents whenever
    # she opens it. Kept in her character memory.
    apartment_storage: list = field(default_factory=list)
    # Wall-clock time before which a paid-but-ineffective temple restoration
    # is not attempted again.
    paid_restoration_retry_until: float = 0.0
    # The same for a disease (FarmCircuitTask._needs_disease_cure_purchase).
    paid_cure_retry_until: float = 0.0
    # The cure-funding farm (navigation.cure_funding_farm): the wall-clock
    # time it started (0 while none runs), the deaths counted since and
    # the time up to which they are counted, when the cure first became
    # affordable (0 while it is not), and the time before which, after
    # its death backoff, no new one starts.
    cure_funding_farm_since: float = 0.0
    cure_funding_farm_deaths: int = 0
    cure_funding_farm_counted_at: float = 0.0
    cure_funding_farm_funded_at: float = 0.0
    cure_funding_farm_retry_until: float = 0.0
    # In memory only: when the cure-funding farm last went home because a
    # strict town trip could not start from its spot
    # (navigation.send_cure_funding_farm_home), and whether recovery has
    # resumed it since.
    cure_funding_farm_home_at: float = 0.0
    cure_funding_farm_home_resumed: bool = False
    # When a town errand last completed, breaks home in a row with none
    # completed since the break before, and whether she stopped going
    # home for this funding farm (navigation.send_cure_funding_farm_home).
    cure_funding_farm_errand_at: float = 0.0
    cure_funding_farm_home_fruitless: int = 0
    cure_funding_farm_home_given_up: bool = False
    # In memory only: strict town trips refused in a row from one map
    # ("map|errand": [refusals, wall-clock time of the last];
    # FarmCircuitTask.strict_retry_seconds), and the farm's errand trips
    # home (navigation.request_errand_home): when the last began, trips in
    # a row with no town errand completed since the trip before, and the
    # wall-clock time before which she goes home for none.
    strict_refusals: dict = field(default_factory=dict)
    errand_home_at: float = 0.0
    errand_home_fruitless: int = 0
    errand_home_given_up_until: float = 0.0
    # How her quest steps and exploring trips ended (agenda.py), by quest,
    # map or dangerous place: the wall-clock time until which it waits, why, how
    # many deaths and failures, and her combat level then. Kept across restarts.
    outing_tries: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Maps where a route death took combat damage, by wall-clock time until
    # which navigation avoids them.
    route_hazards: dict[str, float] = field(default_factory=dict)
    # Route variety (route_variety.py): per map and per edge subject, her
    # decayed use count and when she last used it (wall clock), kept in her
    # memory as route_visits. Values are tuples, so a planning copy's one
    # level copy never shares a mutable entry with the loop.
    route_map_visits: dict[str, tuple[float, float]] = field(default_factory=dict)
    route_edge_uses: dict[str, tuple[float, float]] = field(default_factory=dict)
    vendor_quotes: dict[str, dict[str, int | float | str]] = field(
        default_factory=dict)
    # Shop upgrades she bought (tasks.BuyShopUpgradeTask.purchase_identity
    # -> wall-clock time of the purchase), kept in her memory as
    # upgrade_purchases: one she no longer owns is never bought again
    # (atrinik/playtester issue 235).
    upgrade_purchases: dict[str, float] = field(default_factory=dict)
    # Her empty wands (tasks.note_empty_wands): casefolded name -> how many
    # were empty and when (wall clock), kept in her memory.
    empty_wands: dict[str, tuple[int, float]] = field(default_factory=dict)
    # Unpaid shop stock in her pack (tag -> its purchase identity and how
    # many paid copies she carried when it was seen), until paid or gone
    # (BuyShopUpgradeTask.note_paid). Not kept across restarts: the next
    # sweep sees unpaid stock afresh.
    unpaid_stock: dict[int, tuple[str, int]] = field(default_factory=dict)
    farm_zone_quarantine: dict[str, float] = field(default_factory=dict)
    # Analyzer spot path -> its live-XP record (navigation.FarmCircuitTask.
    # _observe_underperforming_spot): open window seconds and XP, last
    # live/predicted ratio, strikes, XP-quarantine end (wall clock).
    farm_xp_yield: dict[str, dict] = field(default_factory=dict)
    # Creature kind (folded) -> the worst burst it did to her and when
    # (danger.learn_bursts): her own hit lines, kept a day.
    combat_kinds: dict[str, dict] = field(default_factory=dict)
    # Damage type (and reflection) -> the damage her fights dealt her before
    # her armour, fading (protection_need.note_fight).
    damage_seen: dict[str, float] = field(default_factory=dict)
    # Farm leg map -> when a train of followers held her approach to it
    # (approach-train-held), the last day's: each repeat backs it off
    # longer (FarmCircuitTask._leave_train_held_spot).
    farm_train_holds: dict[str, list[float]] = field(default_factory=dict)
    # "reason|farm map" -> when that map was quarantined for that reason
    # (farm-zone-quarantine), the last FARM_QUARANTINE_MEMORY_SECONDS':
    # each repeat quarantines it longer
    # (FarmCircuitTask._quarantine_farm_path).
    farm_quarantine_history: dict[str, list[float]] = field(default_factory=dict)
    # Every lock she has been able to open (navigation.lift_key_quarantines).
    farm_locks_seen: frozenset[str] = frozenset()
    # The release whose first farm choice last ended the holds of maps she
    # could not reach (navigation.lift_release_quarantines).
    farm_holds_release: str = ""
    # Which farming-analyzer ranking autoplay follows (see farm_analyzer.OBJECTIVES).
    farm_objective: str = "xp"
    # The farming objective an active owner goal asks for (guidance.py);
    # "" while none does. effective_farm_objective prefers it.
    owner_goal_objective: str = ""
    # The operator's combat build per farm spot (its path) or for every
    # spot ("*"): a build name or "auto" (builds.py).
    build_choices: dict[str, str] = field(default_factory=dict)
    # Her observed hits per damage spell (farm_analyzer.build_profile):
    # spell -> {"hits": [...], "attack": "..."}.
    spell_samples: dict[str, dict] = field(default_factory=dict)
    # HP of her recent landed heal-spell casts (farm_analyzer.healing_rate).
    heal_samples: list[int] = field(default_factory=list)
    # The build the farm circuit fields, since when (wall clock) and a
    # swap not yet made (navigation.FarmCircuitTask._field_build).
    build_state: dict = field(default_factory=dict)
    # Per-spot lessons from deaths and emergency recalls (self_improvement.py).
    farm_adaptations: dict[str, dict] = field(default_factory=dict)
    farm_zone_last_checked: dict[str, float] = field(default_factory=dict)
    lore_attempt_counts: dict[str, int] = field(default_factory=dict)
    apartment_bed_bound: bool = False
    # Where the server respawns the character: the last savebed it applied.
    savebed_map: str = ""
    savebed_xy: tuple[int, int] | None = None
    # Where leaving each apartment actually put the character: the server
    # returns to the per-player entrance recorded at runtime.
    apartment_returns: dict[str, tuple[str, tuple[int, int]]] = field(default_factory=dict)
    # The apartment she owns (a key of APARTMENT_LAYOUTS), and whether an
    # upgrade left her old apartment's items loose at its entry to put away.
    owned_apartment: str = STARTER_APARTMENT
    apartment_restow: bool = False
    # Every container of her apartment said full: kept until she owns a
    # bigger one.
    apartment_full: bool = False
    # Pickups in a row that took nothing from the upgrade pile: on the
    # state, so a rebuilt farm circuit keeps counting.
    apartment_restow_misses: int = 0
    # The sacks she placed in her apartment ({"spot": [x, y], "name": the
    # name she gave it, "kind": what it holds}): more containers.
    apartment_sacks: list = field(default_factory=list)
    equipment: dict[int, int] = field(default_factory=dict)
    protections: dict[int, int] = field(default_factory=dict)
    items: dict[int, Item] = field(default_factory=dict)
    inventories: dict[int, list[int]] = field(default_factory=dict)
    map: MapState = field(default_factory=MapState)
    game_seconds: int = 0
    game_millis_per_minute: int = 0
    interface: InterfaceState | None = None
    messages: list[tuple[float, int, str, str]] = field(default_factory=list)
    # Messages trimmed from the front of ``messages``. Positions count from
    # the first message ever received, so a watcher's position stays valid
    # once the bounded history is full.
    message_offset: int = 0
    books: list[bytes] = field(default_factory=list)
    quests: dict[str, QuestProgress] = field(default_factory=dict)
    quests_loaded: bool = False
    target_code: int = 0
    target_level: int = 0
    target_actor_count: int = 0
    target_relative_depth: int = 0
    target_id: int = 0
    target_color: str = ""
    target_name: str = ""
    combat: bool = False
    combat_force: bool = False
    # The last actor the server reported selecting, and when (monotonic).
    target_ack: tuple[int, float] = (0, 0.0)
    # The actor automation is trying to select, since when, and when it last
    # asked (monotonic).
    target_request: tuple[int, float, float] = (0, 0.0, 0.0)
    party_name: str = ""
    # The configured operator character's health and mana percent and when
    # they arrived (wall clock), while that character shares her party
    # (CMD_PARTY_UPDATE/WHO). No other member's vitals or name are kept.
    operator_vitals: tuple[int, int, float] | None = None
    # Digests of her party members' names (owner_watch.name_digest), in
    # memory only: a green creature name a member carries may be them.
    party_member_digests: set[str] = field(default_factory=set)
    # MAP2 damage and kill tile animations, newest last (TileAnimation),
    # bounded like ``messages``; positions count from the first ever.
    tile_animations: list[TileAnimation] = field(default_factory=list)
    tile_animation_offset: int = 0
    server_version: int = 0
    # The live server's release (major, minor, patch), from her "/version"
    # once a session (AtrinikClient.request_server_release); None until it
    # answers. Kept across reconnects until a new answer replaces it.
    server_release: tuple[int, int, int] | None = None
    last_packet_at: float = 0.0

    def add_message(self, msg_type: int, color: str, text: str) -> None:
        self.messages.append((time.time(), msg_type, color, text))
        excess = len(self.messages) - 500
        if excess > 0:
            del self.messages[:excess]
            self.message_offset += excess

    def add_tile_animation(self, animation: TileAnimation) -> None:
        self.tile_animations.append(animation)
        excess = len(self.tile_animations) - MAX_TILE_ANIMATIONS
        if excess > 0:
            del self.tile_animations[:excess]
            self.tile_animation_offset += excess

    @property
    def tile_animation_count(self) -> int:
        """The position after the newest tile animation."""
        return self.tile_animation_offset + len(self.tile_animations)

    def tile_animations_since(self, position: int) -> list[TileAnimation]:
        return self.tile_animations[max(0, position - self.tile_animation_offset):]

    @property
    def message_count(self) -> int:
        """The position after the newest message."""
        return self.message_offset + len(self.messages)

    def messages_since(self, position: int, *, chat: bool = False
                       ) -> list[tuple[float, int, str, str]]:
        """Messages from ``position`` on, as far as the history still holds.

        Player chat is left out unless asked for: watchers wait for server
        feedback, and other players must not be able to forge it.
        """
        entries = self.messages[max(0, position - self.message_offset):]
        if chat:
            return entries
        return [entry for entry in entries
                if entry[1] not in CHAT_MESSAGE_TYPES and PLAYER_NAME_LINK not in entry[3]]

    @property
    def inventory(self) -> list[Item]:
        return [self.items[tag] for tag in self.inventories.get(self.player_tag, [])
                if tag in self.items]

    @property
    def ground(self) -> list[Item]:
        return [self.items[tag] for tag in self.inventories.get(0, [])
                if tag in self.items]

    def remove_item(self, tag: int) -> None:
        item = self.items.pop(tag, None)
        if item is not None and item.location in self.inventories:
            try:
                self.inventories[item.location].remove(tag)
            except ValueError:
                pass
        for children in self.inventories.values():
            if tag in children:
                children.remove(tag)
        for child in list(self.inventories.pop(tag, [])):
            self.remove_item(child)

    def place_item(self, item: Item, location: int, append: bool = True) -> None:
        old = self.items.get(item.tag)
        if old is not None and old.location in self.inventories:
            children = self.inventories[old.location]
            if item.tag in children:
                children.remove(item.tag)
        item.location = location
        self.items[item.tag] = item
        children = self.inventories.setdefault(location, [])
        if item.tag not in children:
            if append:
                children.append(item.tag)
            else:
                children.insert(0, item.tag)
