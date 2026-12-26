# Routing: alternative routes, unlocks and learned costs

Status: design proposal, being implemented phase by phase (section 5).
Sections 1 to 3 record the navigator as it was before P1; each landed phase
says so in section 5.

The owner wants the navigator to reach a place another way when one route is
dangerous. That includes the world's shortcuts: one-way and two-way ones,
locked ones, ships and NPC voyages, teleporters. Examples are Morg'eean's
ship between Asteria and Brynknot, the entrances to the Underground City and
the Old Outpost. She should always take the safest route her unlocks allow,
and learn from her own experience when terrain or monsters block the way.

The owner chose the model: **a map-derived graph with learned costs**.

- The content graph says which routes exist and what each one requires.
- Only routes she has unlocked are offered.
- Every edge and area carries a cost learned from her own experience, stored
  in her memory database. The cost decays over time.
- She takes the cheapest available route. A route that keeps failing gets
  more expensive until an alternative wins.

The owner has also decided (2026-11-14):

- **Exchange rate.** One expected death costs the same as 30 minutes of extra
  travel.
- **No automatic walls.** Learned danger never becomes a hard wall on its
  own. It can stop a trip only through that trip's budget or farm cap
  (4.5).
- **Owner blocks.** The dashboard gets a control to block a route or a map.
  Every block expires after a duration she chooses, from 1 hour to 7 days.
  The dashboard shows it, and she can remove it early (4.7).
- **Probes are bounded and safe-only.** Routes with unknown requirements may
  be probed only at full health, only where the approach is low-danger, at
  most a few a day, stopping at the first failure (4.6).

And, in a second round of answers:

- **Essential trips cross owner blocks with care.** If an essential trip's
  only route crosses an owner block, she crosses it at full HP and SP with a
  ready recall, and records an override that the dashboard shows. Blocks
  still apply to every other trip (4.5, 4.7).
- **Route cost stays in the playtester.** Learned route cost is a
  playtester-side filter only. The `atrinik/tools` analyzer stays
  content-only; its issue #34 added content approach danger to the analyzer,
  locked since v3.10.0 (4.9).
- **Deaths to other players are excluded** from route danger (4.4).
- **The three `savebed` voyages are excluded from routing permanently.**
  Quest tasks may still take them on purpose (1.4, 4.2).

And a third round:

- **Farm limits stay as proposed:** horizon 3600 s, per-spot cap 3000 s,
  chokepoint cap 4500 s, 6 h half-life. They are tuned later from shadow
  data.
- **Decay stays as proposed:** deaths, recalls and damage at 6 h, blockers at
  30 min, and 0.7 recovery per safe pass, which applies to recall, damage
  and blocked danger only, never to deaths (4.4).
- **Errands and quest steps get a budget of one expected death (1800 s).**
  Above it, the trip is declined and retried later (4.5).
- **Switch-on.** After 24 h of shadow play, a divergence report is posted on
  the PR: where she would have routed or farmed differently, and why. The
  owner approves each flag flip. Nothing flips automatically.

And a fourth round:

- **Starving food trips (owner-approved exception).** A food trip while
  starving may cross an owner block with only a ready recall, if she owns
  one, plus hold-fire. It is recorded as `essential-care-starving` and
  alerted on the dashboard (4.5).
- **Probe limits confirmed:** at most 3 probes a day, and a 300 s ceiling
  (a sixth of a death) for a low-danger approach (4.6).

And a fifth (2026-11-18):

- **Hungry food trips too.** Any food trip that must cross an owner block,
  hungry or starving, needs only a ready recall, if she owns one, plus
  hold-fire. Waiting to regenerate burns food, so the wait itself would
  starve her. A hungry crossing is recorded as `essential-care-food` and
  alerted like the starving one (4.5).

And a sixth (2026-11-19):

- **One recent death counts fully** against a trip's budget: a death
  counts its whole 1800 s for budget and override comparisons until it is
  older than its 6 h half-life, then decays as before (4.5).

And a seventh (2026-11-22):

- **A working emergency recall is never a blocker.** "They should be used
  when possible and needed but not relied on (eventually she can find a
  reusable horn or rod etc)." This supersedes the recall parts of the
  rules above: a care crossing, owner block or not, needs a ready recall
  only when she owns one she could ready, and owning only empty or
  unusable recall sources never makes her wait. A food trip, hungry or
  starving, with no ready recall crosses with hold-fire only. Recall
  shopping is no longer an essential trip (4.5;
  [COMBAT](../COMBAT.md#a-working-recall-is-never-a-blocker-owner-decision-2026-11-22)).

This document first records what the navigator does today, then the gaps
against that model, then the design and a plan of small pull requests.

## How the evidence was gathered

Every claim about content behaviour below was checked, not inferred from
names:

- Source: this repository at `995685d` (origin/main). Line numbers refer to
  that revision.
- Content: the locked content input, `atrinik/content` v1.14.0 at
  `49f5aab`, from `dependencies.lock.json`. The world graph was built offline
  from that tree with this revision's `WorldGraph.build()` (3,660 maps,
  16,814 edges: 15,334 tile seams and 1,480 exits), then queried with
  `route_points()` and `NavigateTask._plan()`.
- Server behaviour: Classic server source (`server/src/types/check_inv.c`,
  `server/src/server/map.c`).
- Live state: one read-only `GET /api/state` of the running bot (build
  v1.64.0, `479efb5`) on 2026-11-14, for the incident's decisions,
  post-mortems, inventory and quest journal.

The probe scripts are not part of this change. Where something is
unverified, the text says so.

## 1. Inventory: what the navigator does today

### 1.1 Graph building (`WorldGraph.build`)

`WorldGraph.build()` (`navigation.py:443-946`) parses every map file once.
The graph is a set of `MapNode`s (`navigation.py:234-276`), each with
directed `MapEdge`s (`navigation.py:221-231`: `source`, `destination`,
departure `x, y`, arrival `destination_x, destination_y`, `kind` of `"tile"`
or `"exit"`, `label`, `automatic`).

Edge sources:

- **Declared tile paths.** `_add_declared_tiles` (`navigation.py:1051-1067`)
  turns `tile_path_1..10` header attributes into `kind="tile"` edges at a
  nominal border point.
- **Coordinate seams.** `_coordinate_name` (`navigation.py:331-345`) parses
  `prefix_X_Y[_Z]` basenames as `server/map.c` does. `_add_coordinate_tiles`
  (`navigation.py:1069-1100`) adds the eight horizontal neighbours that exist.
  Vertical neighbours are never invented; they need an authored stair.
- **Type-66 exits.** An exit with a `slaying` destination becomes a
  `kind="exit"` edge with its authored `hp/sp` arrival
  (`navigation.py:820-826`). `walk_on`/`fly_on` mark it `automatic`.
- **Scripted exit suffixes.** If an exit's event script appends a literal to
  `me.slaying` (Portal of Llwyfen's Nyhelobo variant), the suffixed map is
  added as an alternative edge (`navigation.py:827-859`). Quest state, which
  decides the real destination, is not modelled.
- **Destination-less stairs.** `last_heal` 9/10 selects the coordinate map
  above or below (`navigation.py:860-874`). When no such map exists, or the
  exit has no `last_heal`, its own coordinates (`hp`/`sp`) lead there on the
  same map, as `exit.c` does (added 2026-12-22: maps whose parts join only by
  such ladders were out of her reach). Such stairs with `xrays` lead one
  square on, as in `exit.c`: the way they face going down, the opposite way
  going up. Past the map's edge that is a square of the map tiled there
  (`WorldGraph._stair_landing`; 2026-12-22: 146 stairs led one square off in
  the graph, 4 of them to the wrong map). Three of them land in a wall and
  are no way through: the server drops her beside it, onto stairs leading
  back.
- **Auto-connected exits.** Other destination-less exits are paired within
  five tiles by type and subtype, as `exit_find()` does
  (`navigation.py:875-883`, `896-907`; 172 such edges). Shop mats crossing a
  counter use this. Paying for unpaid stock walks across one
  (`ShopUpgradeSweepTask._checkout_goals`): on her own map, or on a tiled
  neighbour where the shop floor continues across the seam (Greyton's
  shop is on world_9_67, its mats on world_10_67).
- **Apartments.** `_apartment_destinations` (`navigation.py:348-374`) reads
  `python/Apartments.py` with `ast`, without running it. Entrance exits
  scripted with `apartment_teleport.py` get an edge to every tier of the
  region (`navigation.py:780-807`); `apartment_out.py` exits get an edge back
  to every entrance (`navigation.py:808-818`, `884-894`). Routing enters an
  apartment only when it is the destination (`navigation.py:1392-1399`).
- **Filtering and ordering.** Edges to maps that do not exist, and seams whose
  border square is not walkable, are dropped (`navigation.py:909-920`).
  Walk-on exits sort first (`navigation.py:921-923`) and are kept out of
  ordinary walking as `automatic_exits` (`navigation.py:924-932`).

Tile walkability comes from `terrain_type` bit 1, `no_pass` objects other
than doors, checkers and exits, and multipart footprints
(`navigation.py:560-586`). Living spawns are `occupied`: walkable, but never
an exact seam arrival (`navigation.py:582-588`). Spawn levels, casters,
peaceful identities, named spawns with `aggro_radius` and schedules, savebeds,
shop stock and dialogue vendors are indexed in the same pass.

### 1.2 Locked doors and inventory checkers

`MapNode` has `locked`, `lock_requirements` and `lock_exclusions`
(`navigation.py:244-247`). `lock_allowed` (`navigation.py:255-269`) checks
one locked tile against an access set: `True` opens everything, an empty set
opens nothing, otherwise the tile's requirement must be in the set and its
exclusion must not.

- **Locked doors** (type 20): a door whose archetype name contains "locked"
  and has a `slaying`, or one with `locked 1`, is locked with that
  requirement (`navigation.py:705-711`). One Ogre Guard passage keeps its key
  id on a colocated conditional `magic_mouth`; `conditional_access` reads it
  (`navigation.py:515-531`, `698-704`).
- **Inventory checkers** (type 64) with a `slaying` and `last_grace 1` are
  locked tiles. `sp == "0"` makes the slaying an exclusion, anything else a
  requirement (`navigation.py:712-721`).
- **`access_item_names`** (`navigation.py:722-731`) maps each lock id to the
  names of key objects authored in map files with that `slaying`. For
  `set_individual_value` keys, whose slaying a pickup script sets, the key's
  own name is the id.
- **`_allow_locked`** (`navigation.py:1700-1708`) builds her access set from
  the top-level inventory names that match `access_item_names`. A task can
  override it (`allow_locked=True` is used once, `catalog_quest_tasks.py:988`).
  `ACCESS_ITEM` (`navigation.py:1594`) is defined but unused.

### 1.3 How keys and unlocks are known

Only from inventory item names, as in 1.2. Nothing reads the quest journal
for routing: `client.state.quests` (parsed by `quests.parse_quest_book`,
`quests.py:143-182`) drives quest executors, not edges. Nothing remembers a
route that worked. The ship key has a dedicated acquisition task,
`MorgeeanShipKeyTask` (`navigation.py:3848-3920`), queued from level 8 when
she lacks it (`navigation.py:6402-6406`). Keys that monsters carry are fetched by a key
hunt (4.12).

### 1.4 Ships and NPC transport

- **Morg'eean's ship.** The "enchanted" ship is a static map,
  `/shattered_islands/ships/ship_2`, with gangway stairs to Brynknot's dock
  (`world_2_70`, 5,12), Asteria/Morg'eean's yard (`world_6_51`, 16,6),
  Morliana (`world_15_4`) and Lyondale (`world_18_3`). The deck splits into
  two walkable halves: Brynknot and Asteria share one, Morliana and Lyondale
  the other. There is no dialogue or script in the crossing: the ordinary
  graph already models it. Morg'eean's dialogue
  (`interfaces/strakewood_island/morgeean.xml`) only gives permission; the
  key opens a `celestial_gate1_locked` gate with a colocated `check_inv`
  (`morgeean_ship_key`) on both docks.
  Verified: with the key, Brynknot `world_2_69` to `world_6_51` is 3
  transitions (`world_2_70 > ship_2 > world_6_51`); without it, 28 surface
  maps. Brynknot general store to Asteria armour is 10 transitions with the
  key and 35 without. Without the key the Brynknot dock is a sealed 16-tile
  component; on the Asteria side the static model reaches the gangway
  without passing the gate. Whether that matches the live map is unverified.
- **NPC voyages (Sam Goodberry).** These are dialogue teleports:
  `<action teleport="map x y [savebed]"/>` in interface XML attached to an
  NPC. Seven exist in content, three of them with `savebed`. The graph
  models none of them:
  - Incuna to Brynknot: Sam's Lost Memories interface with
    `state="completed"` teleports to the ocean map `world_0_83` (8,17), whose
    stairs lead below deck and out at Brynknot `world_0_70`. From
    `world_0_83` the graph already routes to `world_0_70` (2 transitions);
    only the dialogue hop is missing, so Incuna `world_4_85` to Brynknot is
    unroutable today, and so is the way back.
  - Brynknot back to Incuna: Sam on `world_0_70`
    (`interfaces/strakewood_island/brynknot/sam_goodberry.xml`) teleports to
    the ocean map `world_2_87` (5,6). Only that first hop is dialogue:
    `world_2_87` has static stairs at (7,7) down to
    `ship_lower_deck_to_incuna`, whose stairs lead to `world_4_85`.
  - Three teleports also move her respawn point (`savebed`): the two
    Deserted Island voyages (`interfaces/ocean/sam_goodberry.xml`,
    `interfaces/quests/escaping_deserted_island/quest.xml`) and Lost
    Memories' `the_journey` (`interfaces/quests/lost_memories/quest.xml:939`).
  The bot handles the scripted intro voyage with a bespoke task,
  `LostMemoriesArrivalTask` (`catalog_quest_tasks.py:377-430`), whose
  docstring says the ocean map is "deliberately disconnected from the static
  world graph".
- **Other scripted teleports.** Twelve map Python files call `TeleportTo`
  (guilds, houses, jail, the arena exit, apartments, the lake and Nyhelobo
  portals). Only the apartment scripts are modelled.
- **Ship 1.** `ships/ship_1` links six pairs of ports, Brynknot's south dock
  `world_0_70` (20,16) with `world_6_78` among them. These are ordinary
  edges.

### 1.5 One-way edges

Edges are directed and `route_points` searches directed component states, so
an exit with no reverse is already one-way. 303 map pairs have no reverse
edge, carried by 73 exit and 272 seam edges. The seams were not checked one
by one; a border walkable on one side only would explain them. One example
is the Brynknot sewers `lab` exit into the Underground City.

There is no notion of a direction-dependent lock: a door "not possible to
open from this side" (`underground_city_5_2_-1`) is one undirected locked
tile. Time-limited forces granted by markers are not modelled either; see
G9.

### 1.6 Route planning and cost

- **Component routing.** `route_points` (`navigation.py:1342-1440`) is the
  planner every trip uses. A state is a (map, static walkable component),
  found with `_component` (`navigation.py:1177-1226`, native
  `grid_reachable`). Tile seams resolve to one crossing per destination
  component (`_tile_transitions`, `navigation.py:1228-1283`); exits must be
  reachable by `local_path` (`_transition`, `navigation.py:1285-1340`). The
  graph is then searched with native `graph_search`.
- **Seam squares that lead on (2026-12-22).** A crossing whose arrival square
  holds a walk-on exit is not used: stepping onto it takes her on at once, so
  she never stands on the map across the seam. The seam is crossed on another
  square, or not at all when it has none; `_step_to_open_boundary`, which
  crosses beside an occupied square, keeps to the same rule. The authored maps have 14 such
  crossing squares, on 12 seams. Unnoticed, one made her step across, be
  lifted to the surface, take the stairs back down beside the seam and step
  across again, a lap every three seconds.
- **Diagonal seam crossings (2026-12-17).** The server moves a player one
  square in any of eight directions and checks only the square stepped onto
  (`move.c` `move_ob()`, no corner-cutting rule), across map edges too
  (`get_map_from_coord()`). `_tile_transitions` therefore also crosses a
  side seam diagonally, from the border square beside the straight
  departure. The crossing square past the border is still the edge's `x, y`
  and alone decides the arrival; a straight crossing into a component is
  kept over a diagonal one. `local_path` ends a walk to a crossing square
  beside it when the clamped border square is a wall or out of reach, and
  the walker's last step goes onto the crossing square, so it is diagonal
  there. Corner seams (`coordinate 1,-1,0` and the like) stay unused: each
  transition costs 1, so corner hops cut the transition count of open
  country routes and pulled them onto single corner squares (Sera's curse
  removal ranked a farther priest first). Before this the graph had no way
  into the Brynknot deep sewers: the hole on `world_2_69` lands in a pocket
  of `world_2_69_-1` ((0,5)-(0,7)) that meets `world_1_69_-1`'s corridor
  ((23,0)-(23,4)) only diagonally, the path the farming analyzer's
  8-neighbour seams model.
  - A diagonal departure lands on the same arrival square as the straight
    one, so it is offered only for a crossing square whose straight
    departure is not in her component or not walkable (her own live square
    can be statically blocked yet in her component, and is no departure):
    no crossing the straight model had changes.
  - A seam's departure is decided by one of two rules. Walks take the
    crossing square itself as their goal and let `local_path` choose: the
    clamped border square if she can reach it, else the nearest reachable
    square beside it. `_click_path`, `_segment_steps`, `_walk_cost` (route
    variety and `_recall_first_costs`), route events' planned path and the
    alternatives of `_retry_stalled_tile_crossing` do this. Where no walk is
    planned, `WorldGraph.crossing_departures` lists the static departures:
    the clamped border square first, then those beside it, never a walk-on
    exit (stepping onto it teleports her). `route_events.departure`
    (`route_costs` priors) takes the first. `_retry_stalled_tile_crossing`
    takes the one her rejected step went to (`_issued_click`) when it is
    among them, so with both sides of a wall open the two rules agree on
    the square she actually stepped onto. Because the retry walks to each
    alternative crossing square, it can pick one whose straight departure
    is a wall and cross it diagonally: in the guarded-departure tests
    (modelled on Greyton's lower west seam) she now lands one row from the
    guarded crossing, not two. `local_path` never ends a walk on a walk-on
    exit clamped from a crossing square, only on one that is itself the
    goal; `_step_along_boundary` passes it the crossing itself for that
    reason (one seam has such an exit: `world_3_66_-2`'s east edge at
    (24,12)). `_step_to_open_boundary` steps diagonally off the
    border when the straight arrival on the neighbour is a wall or
    occupied (`_seam_step`), and `_bump_boundary_door` opens a door on the
    arrival square from a diagonal departure too.
  - Existing routes change where a diagonal crossing saves a transition.
    Of the reviewer's 158 route plans from her savebed (`world_7_64_1`,
    every 40th world map, her keys and all locks), 5 changed:
    `world_3_51_-2` (23 to 22 transitions) and `world_2_52_-3` (26 to 25)
    now cross `world_5_53_-2` (0,20) to `world_4_53_-2` (23,19)
    diagonally, under both access sets, and `world_4_67_-2` became
    reachable with every lock open.
  - Planning cost: the same 158 plans took 69.6 s on main and 78.9 s with
    this change (first version: 92 s), on a loaded host. The remainder is
    the search reaching more components (about 3 % more states expanded,
    each with its exits' `local_path` checks), not the crossing generation
    (`_tile_transitions` 5.0 s against 5.3 s in a 20-plan profile).
- **Cost.** Every transition costs 1. With `penalized_maps`, entering one of
  them costs `1 + (states + 1)`, so the route enters as few as possible, then
  takes the fewest transitions (`navigation.py:1428-1435`). Walking distance
  inside a map is not counted: a 60-tile walk across one map costs the same
  as one step through a doorway.
- **Map-level routing.** `route()` (`navigation.py:1535-1578`) searches
  map-to-map and ignores components and locks. It serves
  `routes_into_component` (`navigation.py:1501-1533`) and the savebed
  shortlist `_nearest_spot_maps` (`navigation.py:4304-4319`).
- **Native core.** `pathfinding.py` wraps the pinned libatrinik pathfinding
  release. `graph_search` (`pathfinding.py:76-92`) accepts `uint64` per-edge
  costs and runs Dijkstra when costs are given, breadth-first otherwise
  (`native/pathfinding_module.c:601-625`, `684`; `grid_search` chooses the
  same way at `379`). Overflow is reported as
  `"cost overflow"` (`test_pathfinding.py:104-110`). `grid_search` accepts a
  per-tile `uint8` cost grid (`pathfinding.py:50-62`). `local_path` passes
  one only for the walk's spawn-radius cost (`extra_costs`, below).
  Learned costs therefore need no native change.
- **Spawn-radius cost on the walk (2026-11-26).** On an optional trip
  (not essential or critical, no care staging) to a farm, the walk's step
  path (`NavigateTask._click_path`) on the farm map and the maps tiled to
  it (`spawn_cost_maps`) costs 3 extra steps for each square within an
  aggressive spawn's detection radius (its authored radius, at least 3)
  plus 1 (`_spawn_costs`, cached per map). The walk then skirts a spawn
  when a route about as short goes round it, instead of waking a train of
  followers on the way in (COMBAT.md, "Safe squares and approach
  discipline"). Other maps, trips and searches are unchanged.
- **Tile walks.** `_segment_steps` and `_route_walk`
  (`navigation.py:4344-4391`) estimate the tiles walked along a planned route.
  Only savebed selection uses them.
- **Search states.** A `route_points` state is (map, `min(component)`). Its
  position is the arrival square of the first edge that reached it, in
  breadth-first order (`navigation.py:1374`, `1413-1419`). Later edges
  into the same component reuse the state and keep that position, so
  onward transitions are resolved from wherever she first arrived, not from
  the arrival the final route actually uses. With unit costs this only
  affects which seam crossing is picked. With travel-time costs it matters
  (4.5).

### 1.7 Hazard tiers in `_plan`

`NavigateTask._plan` (`navigation.py:1795-1810`):

- **Learned hazards** (`_learned_route_hazards`, `navigation.py:1789-1793`)
  are `penalized_maps`: "a cost, never a wall". Leaving the map she stands on
  is free; re-entering it is not.
- **`_plan_avoiding`** (`navigation.py:1857-1956`) avoids content-derived
  hazards. Ranged and caster transit maps are avoided below level 18
  (`navigation.py:1717-1734`); maps with spawns `level + max(3, (level+4)//5)`
  or more above her (`navigation.py:1736-1755`); open-world and tiled-level
  `world_*` maps where three or more aggressors join (`navigation.py:1760-1787`,
  regexes at `1757-1758`); `KNOWN_LETHAL_TRANSIT` (`navigation.py:1598-1600`,
  one map). It relaxes in tiers: tiled levels, then over-level maps, then, if
  `allow_ranged_hazard_fallback`, ranged and pack maps. A relaxed hazard joins
  the penalized set.
- **`_plan_strict`** (`navigation.py:1812-1855`) avoids every hazard with no
  fallback. Economy and cure trips use it (`TOWN_SERVICES`,
  `navigation.py:4019-4025`).
- **Level-18 fallback.** `FarmCircuitTask._retry_unavoidable_return_route`
  (`navigation.py:5172-5197`) retries a failed farm trip once with
  `allow_ranged_hazard_fallback` when the combat level is 18 or more,
  starting at the fallback tier (1.12). Quest trips set it from the same
  level before they start (`catalog_quest_tasks.allow_quest_transit`),
  always as a defended leg: a dialogue trip's walk becomes a
  `NavigateThenTask` (pack split, retreat, cornered fight) that heals at
  85% and flees at 70%, as the quest farm and kill trips, which take it
  too, then do. Live, on
  2026-11-26, the Fort Sether Illness quest could not route at all from
  the Burnt Forest, which pack-hazard maps ring; with the flag the route
  from world_16_74 is 48 edges.
  The recovery phase's ordinary walk home (`RecoveryTask._new_home_walk`)
  sets it from the same level, so she is not stranded where every way to
  her savebed crosses pack-hazard maps. When a new walk's plan takes a
  fallback tier (`NavigateTask.hazard_fallback_taken`: not the tunnel
  retry, not a learned-cost plan), she rests first on a map without
  hostile spawns. Her strict walk never takes it
  ([COMBAT.md](../COMBAT.md), recovery phase).

The pack estimate (`transit_max_aggro_pack`) only rates `world_*` maps.
Dungeon maps are never pack hazards, however dense: Underground City
`underground_city_0_0` has an eight-monster aggro pack.

### 1.8 Runtime exclusions (one trip, in memory)

- `_exclude_edge` (`navigation.py:1622-1632`) excludes one exit, or a whole
  seam, for 75 s, doubling on each repeat up to 300 s
  (`navigation.py:1609-1610`). The callers are a failed click path
  (`navigation.py:2696-2697`), a seam with no remaining crossing
  (`navigation.py:2570-2580`) and an exit held by a pack for 15 s
  (`NavigateThenTask._bypass_pack_blocked_exit`, `navigation.py:2769-2800`).
  A pack-held exit is excluded only while the static graph still joins her
  to the destination without it: the last way on is kept, recorded once as
  `navigation-pack-exit-kept`, and she holds by it, trying again every
  15 s, for at most 3 minutes in all per exit and trip
  (`PACK_EXIT_KEEP_SECONDS`); then it is excluded as before. While she
  holds, the transit defence decides whether she fights; with two or more
  of the pack near she fights back only with the cornered-fight fix
  (https://github.com/atrinik/playtester/pull/132), and the 3-minute cap
  bounds the exposure either way. Live (2026-11-24) a pack beside both Old
  Outpost stairs down (`old_outpost_0202` (10,18) and (10,19)) got each
  excluded in turn and the errand failed on "no component route".
- A plan that fails while live exclusions are what close the graph (it
  routes without them, not with them; `NavigateTask._wait_for_exclusions`)
  does not fail the trip the first time: the route is dropped until the
  first exclusion expiry that reopens it, not an unrelated sooner one
  (`navigation-exclusion-wait`; at most 300 s),
  then replanned. This also covers a click that found no path and a voyage
  NPC that did not answer. It happens once a trip: an edge that fails again
  fails the trip as before, as does any other plan failure. On the
  destination map she makes no click toward the goal while waiting.
- Both checks ask only the static map graph (`WorldGraph.route_open`,
  cached per start component and inputs): no hazard tier, strict-safety
  avoidance or owner block. A walled or strict trip whose only allowed way
  on is held can still have it excluded, and fails as before.
- **Loops (2026-12-22).** Every map change counts as progress for the stall
  timers, so a walk can circle for ever where the graph is wrong about a
  crossing. A route never takes one crossing twice, so the third time the
  walk itself takes the same one towards the same goal within 10 minutes
  (`LOOP_CROSSINGS`, `LOOP_WINDOW_SECONDS`, `NavigateTask._note_crossing`)
  closes it for the rest of the trip, records `navigation-loop` and replans.
  Of a seam only that crossing square is closed; a second looping square
  closes the whole seam. Waiting mends no such crossing, so a trip with no
  other way fails at once and its owner's usual wait follows. A map change
  that was not the walk's own next crossing (a retreat, a lead-away, a
  recall, a death) starts the count afresh, and so does another goal; a trip
  that starts again opens them all. Something the graph does not know can
  also carry her back each time, so 8 of the same crossing within 2 minutes
  (`LOOP_DRIVEN_CROSSINGS`) close it whatever took her back, and so do 8
  within the 10 minutes when no enemy hit her and she killed none in all that
  time: otherwise it may be a fight that keeps driving her back. Farm walks have no time limit
  of their own, so for them this is the only bound.
- **Exits that do nothing (2026-12-22).** An exit under her that she applied
  `EXIT_TRIES` (8) times over at least `EXIT_TRY_SECONDS` (10 s) without
  leaving is closed for the trip like a looping crossing, and recorded as
  `navigation-exit-dead`. Without this she applied one that was not there
  about once a second until the trip ended.
- **Exits she makes appear.** An exit inside a creator is not on the map until
  something connected to the creator is set off. When a pedestal that a
  player's own step sets off is connected to it, the edge keeps that square
  as `MapEdge.trigger`: the walk steps on it first (`navigation-exit-open`)
  and has `EXIT_OPEN_SECONDS` (15 s) to get through before it steps on it
  again, at most `EXIT_OPENINGS` (3) times a trip. An exit in any other
  creator is no edge at all.
- **Gates a switch elsewhere opens for a while** (`gate_passages.py`,
  2026-12-26). A closed gate is a wall in the graph. For a passage named in
  `PASSAGES` (owner's approval; the content must bear it out: a switch that
  resets itself, connected to a gate between the two named squares) the graph
  gets one edge from the switch to the square behind the gate, with
  `MapEdge.gate`. `NavigateTask._pass_gate` takes it: she stands on the switch
  until it has reset, the walk to the gate is planned, she has 90 % of her
  health and 80 % of her SP (not asked for a gate right beside its switch, or
  on an urgent trip) and nothing within `HELD_REACH` (2) closes the only way
  off it (`gate_held_by`), and pulls it (`navigation-gate-switch`). Her route then is that walk, the step
  through the gate and what was left of the trip, so the walk avoids and fights
  as any other. `_watch_gate` notes her getting through
  (`navigation-gate-passed`) and ends a try once the gate has shut or another
  route replaced the walk (`navigation-gate-missed`): the way is planned again
  from where she stands, up to `GatePassage.TRIES` (2) pulls a trip; then it is
  closed for the trip. A hostile that closes the way, beside her before the pull or
  within `HELD_REACH` after it, is fought at once, and once beside her before
  the others there (she still steps back from a pack where she can) (`navigation-gate-held`), unless
  it is out of her league or she is below her flee line: live, one stood on the
  only square beside the switch for 13 and 21 of the gate's 22.5 seconds. While the gate is open she neither loots nor starts a
  lock trial, and a pack she avoids does not drop her route: she walks round
  it. If the only walk to the gate is excluded for a while (something stood in
  a crossing), she waits at the switch for it. Route variety never adds a gate,
  and learned costs price its wait.
- **Traps she stays off.** The columns of a map in
  `gate_passages.CLOSED_COLUMNS` are a wall to her from top to bottom, so no
  route crosses from one side to the other.
- `_failed_tile_crossings` (`navigation.py:1673`, filled at `2519`) holds
  seam crossings that stalled, so `_retry_stalled_tile_crossing`
  (`navigation.py:2450-2595`) tries another row or column.
- `_rejected_departures` (`navigation.py:1677`, `2093-2124`) holds seam
  departure squares that rejected a step, with the same expiry rule.
- `_runtime_blocked`, `_threat_blocked` and `_temporary_blocked` are tile sets
  for learned stall blockers, threat halos and visible occupants
  (`_movement_blockers`, `navigation.py:2067-2091`). They clear on a map
  change (`_record_progress`, `navigation.py:2041-2051`). Other players
  are no occupants (`_passable_player`): outside PvP areas players share
  squares, while monsters and NPCs (`FLAG_MONSTER`) block every living
  thing (server `map.c` `blocked()`), and in a PvP area, where players
  block, the server names them red; on a map marked PvP her party
  members (green) block her too. The server names weaker creatures
  green as well, so a green name counts as a player only when it is no
  authored name (without her authored names, only white does). Live, on 2026-11-26 on world_0_67,
  the owner's character on the next square kept her stepping off her
  route and back four times a second. A square an occupant newly blocks
  `OCCUPANT_BLOCK_REPEATS` (3) times within 10 s starts a 3 s hold
  (`navigation-occupant-hold`): she stands still instead of stepping
  round it and back. Only a friendly occupant (a townsperson, a guard)
  within two squares of her counts, and never while something hits her
  or on an essential or critical trip: a hostile one is fled or fought.
  Friendly occupants who close the way to her exit on her map for
  `OCCUPANT_DETOUR_SECONDS` (3 s) are walked round over a map tiled to it
  (`_friend_closes_exit`, `_way_round`, `navigation-occupant-detour`): the
  seam crossings of a way of at most 24 steps go in front of her route.
  It never enters a map her plan avoids or penalizes as a hazard, one the
  owner blocked or a PvP map, and a plan with learned costs has none.
  With no way round she waits, as before. The exit is not excluded, which
  would send her through hazard maps instead.
  Live, on 2026-12-23 on world_9_42, a dockworker in a passage at the
  map's border held her for minutes on end beside an open way over
  world_10_42.

None of this persists, or reaches another trip or task.

### 1.9 Learned hazards and memory persistence

`memory.py` (`BotMemory`) is one SQLite file with a `memory` key/value table
keyed by (server, account, character, kind), plus `metadata` and `chat_log`
(`memory.py:30-68`). The kinds in use are `state`, `decisions`,
`post_mortems` and `trends` (`client.py:315-348`).

Route learning today is one dictionary in the `state` record:
`route_hazards: {map path: expiry wall time}`. It is loaded at
`client.py:411-415`, kept in `GameState.route_hazards` (`model.py:257`) and
written by `remember_route_hazard` (`client.py:626-640`). Only
`FarmCircuitTask._learn_from_failure` writes it (`navigation.py:4903-4917`):
after a farm-trip death that the review classifies as `route`, when she took
damage on the death map, that map is a hazard for `ROUTE_HAZARD_SECONDS`
(6 h, `navigation.py:4598`). There is no gradation, no count, no edge or area
key, no travel time and no success signal. `state` is one JSON blob rewritten
on every save.

Related farm memory: `farm_adaptations`, with per-kit `kit_failures` and
each spot's maps and bounded areas, feeds `self_improvement.kit_hazard`.
`farm_zone_quarantine` maps quarantined spot maps to their expiry.

**PR #94** (`fix(navigation): stop route deaths from looping through one
transit map`, merged to main as `c97661b`) adds a farm-selection rule.

- Each route death is kept in `farm_adaptations` `kit_failures`, with its
  transit map and the damage taken there (`map_damage`).
- `route_death_maps` makes such a map a hazard for 6 h
  (`ROUTE_DEATH_HAZARD_SECONDS`), until her kit has improved
  (`CombatProfile.no_survivability_gain`).
- `route_death_blocked_maps` finds the maps that farming must not go to. It
  computes reachability from her savebed (`route_death_origin`, with
  `WorldGraph.reachable_maps`), and blocks the death maps plus everything
  reachable only through them, as a hard skip.
- Two exceptions are cost-only. A death on her savebed map blocks nothing.
  So does a death on a chokepoint: a map whose removal cuts off more than
  half the maps she can reach (`ROUTE_DEATH_CHOKEPOINT_SHARE = 0.5`). Those
  keep only the planner's penalized cost. If several hazards together cut
  off more than that share, the largest cuts are dropped to cost-only first
  and the rest stay blocked.
- With no known savebed, standing on a death map blocks just the death maps,
  so she walks off instead of holding there.
- The PR also lets recall work while travelling. It does not change
  `_observe_farm_death`.

An earlier revision (`0b4f787`) used a per-spot `route_enters_death_map`
search instead. Section 4.9 says how this design wraps and then replaces the
merged rule.

### 1.10 Farming and the planner

- `analyzer_farm_choice` (`navigation.py:4134-4193`) takes the analyzer's
  ranking and skips quarantined and kit-hazardous spots. While she is
  depleted, it also skips spots whose maps cannot reach every town service on
  a strict route (`town_safely_reachable`, `navigation.py:4055-4103`). The
  only route check is whether a route exists. Its cost and danger are never
  compared.
- `_observe_farm_death` (`navigation.py:4781-4834`) blames a death on the way
  on the requested destination. `_learn_from_failure`
  (`navigation.py:4869-4968`) adapts margins, pauses the spot for an hour at
  the maximum level after repeated failures, and records route hazards as in
  1.9.
- Savebed selection routes with `route_points` but no access set
  (`navigation.py:4430`), so keyed shortcuts such as the ship do not count.
- Since 2026-11-24 (COMBAT.md, the Old Outpost stall) two cheap distance
  terms exist outside the planner. `map_hops` counts map transitions over
  the authored edges alone (no component, lock or hazard): among comparable
  safe spots `analyzer_farm_choice` takes the nearest from where she
  stands, and `farm_home_first` sends her home before farming when she is
  off the surface grid and far from both her savebed and the spot. On a
  defended walk, `NavigateThenTask._retreat_step` ranks progress towards
  the route's square out of the current map (`_way_out`) after separation.
  Neither compares route cost or danger; the farm score (4.5) would replace
  the first.

### 1.11 Dashboard and metrics

The Tasks view shows the active `NavigateTask`: remaining edges, current edge,
runtime, threat and occupant blockers, threat maps, the fallback flag and
failed seam crossings (`web_server.py:364-415`). Learned route hazards, the
access set and per-edge costs are not shown. Prometheus has
`deaths_total{cause}`, `state_seconds_total{state="travelling"}` and
`actions_total{kind}`, whose kinds include `route-hazard-learned`,
`navigation-threat-fallback` and `navigation-seam-excluded`. No series
describes routes.

### 1.12 Where planning runs (2026-11-25)

Her connection (QUIC keepalives and acknowledgements), safety, healing,
combat, chat and every task tick share one asyncio event loop. A planner
that runs on it holds all of them. Live on 2026-11-24/25 the temple food
ranking (`temple_food_trip`: a whole-world route plan to each of the 23
temple priests) took about 45 s from `world_7_79`. The connection went
quiet past its idle timeout (about 30 s), the server dropped her, and the
reconnect dropped the idle food trip, so the next tick ranked again:
about 1,000 disconnects, heals cast on a dead connection, and six
starvations.

- **Rankings run on the planner worker** (`planner.py`). One daemon
  thread runs submitted plans, an essential or critical trip's own route
  first, then survival: food rankings (the temple
  and food merchants), then the heal restock's, then the rest; within a
  priority in order. `BackgroundPlans.get` starts a
  ranking and answers `PLANNING` (falsy) until it is done; the tick
  carries on meanwhile (safety, healing, combat, the farm's fights). It
  covers the temple ranking (`TempleFoodPlanner`: autoplay's temple-food
  phase, the farm circuit and `IdleSurvival`) and the circuit's food, heal
  and recall merchant rankings (`_new_food_resupply`, `_new_heal_restock`,
  `_new_recall_shopping`; 10 s, 6 s and 2 s from `world_7_79` offline).
  A finished result is used only for the same inputs (the priests passed
  over, the strict flag) and within `RESULT_SECONDS` (60 s) of finishing;
  older, it is planned again. A ranking's error is raised on the tick that
  collects it, as the ranking itself raised it before. An identical
  ranking (same name and inputs) is never submitted while one is queued or
  running. A dropped ranking (its inputs changed, its result went stale,
  its owner forgot it) is cancelled: queued, it never runs; running, its
  next probe stops it (`PlanCancelled`). A ranking that has *run* for
  `MAX_PENDING_SECONDS` (5 minutes; time queued behind others does not
  count) is given up (`planner-timeout`) and counts as no route, so the
  caller's retry and alert run. A worker that has run one job that long
  is abandoned (`planner-replaced`): its daemon thread may finish or hang,
  its result is never read, and a fresh worker with graph views of its own
  takes the queue. While the food ranking runs, the circuit starts no
  later errand (storage, selling, banking, shopping) in its place, the
  heal restock aside; while the heal or recall ranking runs, no lesser
  shopping trip: survival trips keep their priority.
- **The worker reads no state the loop changes.** `planning_client`
  gives it `planner.PlanningClient`: a copy of her game state taken on the
  loop (each container field copied one level deep, each item with its own
  `extra`; deeper values such as tiles are shared, and the planners only
  read them) and of her decision and action histories. Other attributes
  are read through to her client: configuration, the analyzer's combat
  profile and recall-device retry times, each read with a single lookup;
  attributes the planners set stay on the copy, and `record_action` calls
  (a probe's `navigation-threat-fallback`) are kept and replayed on the
  loop when the result is collected. Her owner walls, dialogue offer and
  access set (`PlanInputs`) are read on the loop too, because their caches
  live on her client and in module state (`route_blocks`,
  `dialogue_edges`, `unlocks`). With learned costs on, her learned model
  is refreshed on the loop and frozen on the copy (its state reads as
  never stale), so `route_costs.learned_model` on the worker returns it
  and never opens her memory database. The refresh on the loop reads
  her memory there only for her first model (or an explicit
  `refresh=True`): a due re-read is a brief job on the worker, and the
  loop keeps the model it has until it collects the answer (P6, **Kit
  and recovery**; 2026-12-18).
- **The worker never touches the loop's graph caches.** The map data never
  changes after `WorldGraph.build`, but searches fill and clear derived
  caches (`_component_cache`, `_route_open_cache`, `_aggro_pack_cache`,
  `_seam_exposure_cache`, `_pull_reach_cache`, `_seam_window_cache`,
  `_gated_route_snapshots`,
  `_world_search_snapshot`, `_component_access_order`). On the worker,
  `NavigateTask.graph` is `WorldGraph.planner_view()`: the same map data
  with caches of its own, and its own copies of the graph's defaultdicts
  (a lookup of a missing key grows one; each copy is one C-level dict
  copy, which the GIL keeps whole). Each worker generation has its own
  view (the current one and its predecessor's are kept) and only that
  worker thread plans on it, so no lock is held while
  planning and the loop never waits for the worker. The native searches release the GIL;
  the Python parts share it at the interpreter's switch interval
  (`planner.SWITCH_INTERVAL`, 0.5 ms: each file, socket or SQLite call on the
  loop waits about that long for it, and at Python's 5 ms a few hundred of
  them were a stall, issue 220), so the
  loop is slowed, never held (a replay of the incident's ranking: worst
  loop lag 12 ms, against 15 s on the loop before).
- **One component refresh per ranking.** A failed plan is retried once
  with the components cleared, in case a stale one closed the route
  (`_refresh_components`). A ranking's probes share one refresh
  (`ComponentRefresh`, carried by its planning client, so the merchant
  rankings share one too): after the first, the components are fresh, and
  clearing them for every unreachable priest only rebuilt them (1.1 to
  1.3 s a priest before, 0.8 s now; the ranking from `world_7_79` 23 s
  offline before, 15 s now). A single trip still retries once.
- **A trip a disconnect dropped keeps its priest, on the same map.** A
  temple ranking holds for the priests it passed over and runs to the end
  wherever she walks meanwhile: the trip plans its own route from where
  she is, so a ranking from a map or two back is harmless.
  `TempleFoodPlanner` remembers the priest it chose for `RESUME_SECONDS`
  (10 minutes) with the map the ranking started from: after a connection
  drop, while she is still on that map, the next trip goes to the same
  priest at once, one route instead of a new ranking. Anywhere else she
  ranks again, off the loop; a drop partway along the walk usually means
  a new ranking. The trip
  itself is rebuilt, not resumed: a temple dialogue cut by a reconnect is
  not continued. A ranking under way survives the reconnect too.
  Autoplay's adaptive-farming circuits share its planner, so a rebuilt
  circuit keeps the priest as well. A completed or failed trip, a task
  taking over from idle survival, and an operator hold while she is not
  starving forget the priest; a failed priest is also passed over for an
  hour.
- **Stalls are visible.** `planner.LoopWatchdog` sleeps 0.5 s at a time
  and measures the overshoot. A stall over 1 s logs a warning and records
  `event-loop-stall` ("2.3s late in autoplay:level-115 > adaptive-farming
  (safety)": the engine's task, its child and the client's action context
  as the loop resumes, usually the tick that stalled), and the dashboard
  raises the `loop-stall` warning for 15 minutes. It groups that window's
  stalls by source (`alerts.stall_source`: a short label such as "route
  checks" from the innermost project frames of the stack, else
  file:function), "Event loop stalls: 21 route checks, 2 lore books, 2
  other (last 1.1 s late)", and keeps the last stall's whole record as its
  detail (the tooltip, and the toast a click opens). A suspended process
  reads as a stall too.

- **A stall names its code (2026-12-06).** The task name was all a stall
  said. Live on v1.123.0 to v1.126.0 she stalled 1.5 to 2.2 s about once an
  hour while she idled, with nothing else logged, and 1.1 to 2.9 s in
  bursts while she farmed (90 in three hours in Hemlock Cave on
  2026-12-05, some at 4-10 % health). The disk (a 400 KB ledger save,
  about 6 ms), swap (none) and the dashboard's state requests (about
  60 ms) were too fast to explain them. Now:
  - `planner.StallSampler`, a daemon thread, samples the loop thread's
    Python stack every 0.1 s while the loop is more than 0.25 s past its
    wake. The stall's record adds the most sampled stack, innermost first
    ("1.6s late in idle; blocked in copy.py:… deepcopy < navigation.py:…
    planning_client < … (9/12 samples)"). The warning log adds what each
    other thread was running, the planner workers first. A Python thread
    cannot run during one long C call that holds the interpreter lock, so
    the stack is the one that made the call, sampled when it returns.
  - `LoopWatchdog` times garbage collection (`gc.callbacks`, a running
    collection included) and adds "gc 0.4s", before the stack, when a
    stall held 0.1 s or more of it.
  - `planner.freeze_startup_heap` (gc.freeze) takes what startup builds
    out of the collector's full passes: the world graph and the
    authored-text and gear indexes, about 2.1 million tracked objects. A
    full collection walks every tracked object. On that heap one took
    0.38 to 0.41 s on a desktop under Python 3.11, whose collector works
    as 3.13's (CT 130) does, and CT 130 ran the same collection benchmark
    1.4 to 1.6 times slower: about 0.6 s of each full pass, before
    anything she adds while she plays. Python 3.13 runs a full pass when
    enough new objects have outlived younger ones, which matches the
    stalls' rhythm: about every two minutes while she farmed and about
    hourly while she idled. Frozen, the startup heap costs a full pass
    nothing (0.000 s): the cycle collector never walks it. Reference
    counting still frees what is released; only a cycle among frozen
    objects is never reclaimed, and they live as long as the process
    anyway.

- **A trip's own route plans off the loop too (2026-11-26).** Live after
  #136 the remaining stalls (1.3 to 4.5 s) were each one trip's own
  `_plan` on the loop, failing every hazard tier and then retrying with
  the fallback. `NavigateTask.start` and `_replan` now plan through
  `_plan_off_loop`: a `BackgroundPlans` plan of the trip's own, on a copy
  of the trip (`_planning_copy`: its own containers and care crossing)
  with her `PlanningClient`, keyed by the map and the static component
  she stood in and whether her quest list had arrived (`_plan_key`:
  planned again once it arrives, and from another map or another
  part of the same one, such as across a shop mat; a step within the
  same part in a fight does not restart it).
  - Until it is done the route stays empty, `NavigateTask.planning` is
    true and the trip's tick returns before any step: she does not move,
    and a path the server still walks for her is stopped. Her trip's
    defence (fights, heals, retreats) carries on as for any other
    `PLANNING` answer.
  - When it is collected, what the plan sets on the trip (`PLAN_STATE`:
    owner walls, the dialogue offer, care crossings, the learned plan,
    threat maps, the fallback flags) is copied back; a care crossing
    finished on the loop meanwhile stays finished. Its recorded actions
    are replayed, and what it would write to her client (the shadow
    report, the live learned plan's metrics, a care-wait record) is
    written then, on the loop (`_defer`): the worker writes nothing the
    loop reads. Its error fails or waits as it did on the loop. She takes
    her first step on the next tick, so her trip (a route-death hold)
    sees the route first.
  - An edge excluded meanwhile drops the plan, which is planned again
    with it. Expired exclusions are pruned on the trip itself when a plan
    is asked for, not only on its copy. A worker thread blocks every
    signal but the faults, so a signal the main thread holds blocked
    (the feedback filer's SIGTERM during cleanup) never goes to it. A trip dropped with its plan under way cancels it
    (`weakref.finalize`): queued it never runs, running it stops at its
    next tier (`_check_cancelled` in `_route_points`).
  - Essential and critical trips (`critical`: an aborted expedition's
    retreat) plan at `PRIORITY_URGENT`, before anything else queued and
    inside a ranking under way (*Every search a tick asked for*, below). An optional trip waits behind such a job, and she stands
    still that long.
- **Plans made before a trip serve its start.** `NavigateTask.prepare`
  plans a trip that has not started, off the loop, as the trip itself (a
  live plan, with its care and learned-cost decisions, not a ranking's
  probe); its start takes that plan while she stands where it was made
  and for `PREPARED_SECONDS` (60 s). The recovery walk home's
  hazard-fallback check (`RecoveryTask._judge_home_walk`) is that plan:
  one plan, not a probe and then the walk's own, and she holds still,
  defending, while it runs. The farm circuit's route-death check
  (`_route_crosses`) uses the leg's own plan the same way (holding while
  a leg not started is planned) and never plans on the loop. The
  checkout-mat ranking (`ShopUpgradeSweepTask._new_settlement`) runs on
  the worker as a ranking; the walk it picks plans its own live route.
- **Route variety searches here too.** An optional trip's first plan
  on the worker may take a less-used route about as good as the best,
  searched in the best route's own graph in at most 2 s (4.11); on the
  loop it never runs.
- **A retry with the fallback starts at it.** When every hazard tier
  short of the fallback fails, `_plan_avoiding` keeps the inputs it
  failed for (`_tiers_failed_at`: origin, goal, exclusions, hazard sets,
  access, walls, offer). The farm return's retry with
  `allow_ranged_hazard_fallback` (`_retry_unavoidable_return_route`) then
  searches only the fallback tier, the tier the full search would reach
  anyway; any change of input searches every tier again.
- **Route-death reach searches here (2026-12-13).** Live on v1.156.0,
  farming `world_17_73` with three route recalls in six hours, she
  stalled 1.0 s late "blocked in `grid_search` < `local_path` <
  `_transition` < `_expand_component_states` < `drain` <
  `_component_states`": #94's farm-choice verdict
  (`route_death_blocked_maps`, `_reachable_from`) ran each whole-world
  `reachable_maps` on the loop, one per
  `ROUTE_DEATH_SEARCH_INTERVAL_SECONDS` (2 s), from her savebed and then
  without each death map. Offline from `world_7_79` (805 maps) one took
  0.4 to 0.7 s on a desktop, so about 1 s on CT 130. Each now runs on
  the worker, on its planner view (`_search_reach`), one at a time for
  every caller; until it answers the verdict is undecided (None), which
  the farm choice, the circuit's hold and the dashboard already treat as
  not yet searched, and a later tick collects it. The contact and
  overdue rules, the rate limit and the cache are unchanged. Each poll
  of a search not done unsticks a worker held too long by any job, as a
  ranking's does; a search that has itself run
  `ROUTE_DEATH_SEARCH_MAX_PENDING_SECONDS` (300 s) is given up, and a
  failed one is logged and searched again. The search is a `brief` job
  (`planner.submit`): it never makes the worker `busy`. A planner on the worker
  that asks searches there and then. Queued behind a ranking, a verdict,
  and the circuit's hold on it, can take a minute longer. The same three-recall verdict offline: the
  longest call on the loop 694 ms before, 1 ms now; the worst loop lag
  413 ms before, 6 ms now; decided after 10.4 s before, 8.7 s now.
- **Savebed walks and voyage checks here too (2026-12-13).** Two more
  stalls, live:
  - On v1.156.0, farming `underground_city_2_0`, she stalled four times
    in a row, 1.3 to 1.4 s each, "blocked in `grid_search` < ... <
    `route_points_iter` < `drain`". The farm circuit's nearest-savebed
    search (`_needs_savebed`, `SavebedSearch`) prices each bed with a
    whole-world tile route (`_bed_walk`), one per tick, on the loop. Each
    step is now a `brief` job on the worker
    (`FarmCircuitTask._step_savebed_search`), on the worker's planner
    view; the loop collects it on a later tick and asks for the next.
    One step runs at a time. A search whose inputs change (or whose
    worker is replaced) starts again and drops the step under way; a
    step that has run `SAVEBED_STEP_MAX_PENDING_SECONDS` (300 s) is
    given up, and a failed one is logged and recorded
    (`savebed-search-failed`), and the search waits
    `SAVEBED_SEARCH_RETRY_SECONDS` (300 s). Until it is done the circuit
    keeps her bed, as it did while the search spread over ticks.
  - On v1.157.0, at login, she stalled 1.7 s "in idle" in
    `_component_states`: her journal loading changed the dialogue offer's
    inputs, and the dashboard's read (`dialogue_summary`) checked every
    voyage's route back on the loop (14 to 134 ms each on a desktop).
    The dashboard now never checks on the loop: it asks the worker
    (`dialogue_edges._check_on_worker`, a `brief` job of `_routable` on
    the worker's own planner view, given only values read from her state
    there and then, `_candidates`) and shows "checking a route back"
    until it answers. A plan still gets the offer for her state now: on a
    cache miss it checks there and then, as it always did, unless the
    worker has just answered for these inputs; when the dashboard asked
    first and the worker was free, it has. A job for older inputs is dropped, and
    a failed one is logged and asked again after `EVALUATE_RETRY_SECONDS`
    (60 s). A plan's first offer after her keys or journal change is
    still checked on the loop when no dashboard read came first, or
    before the worker has answered one (queued behind a ranking).
    Superseded for background plans and reach verdicts by the next
    bullet (2026-12-18), and for a voyage about to be taken by the last
    one (2026-12-21): only a plan on the loop and its exclusion wait still
    check there.
- **Her reach verdicts and plans' offers too (2026-12-18).** Live on
  v1.167.0 with `dialogue_edges` on, she stalled 21 times in 18 hours,
  1.0 to 2.4 s each, in the same `_component_states` chain: whenever her
  offer's inputs changed (access set, journal, savebed, refusals), the
  first caller to miss the one-entry cache checked every voyage's route
  back on the loop, most often a farm tick's route-death reach
  (`_reachable_from`, which asked for the offer before its own cache)
  or a background plan's inputs (`plan_inputs`). Those callers, and the
  farm shadow's snapshot, now ask with `dialogue_offer(..., wait=False)`:
  on a miss the worker is asked (the dashboard's brief job) and, until
  it answers, they get the *interim* offer (`pending` set: no voyage, her
  gated exits closed as they are now). Nothing plans on it: the reach
  verdict stays undecided (None, as while its own search runs) and its
  cache is not filled; the shadow skips that comparison; a plan on the
  worker settles it first (`dialogue_edges.settled`, in
  `NavigateTask._plan`), running the same check there on its planner
  view. The check (`RouteBackCheck`) runs once for its inputs on each
  worker, whichever asks first there, the brief job or a plan (a worker
  that replaced an abandoned one has a lock of its own and never waits
  for the abandoned check). In the `EVALUATE_RETRY_SECONDS` after a
  failed check no job is asked for, and each interim offer then carries
  a check of its own, so every plan given one checks for itself on the
  worker. Either way no edge failure,
  exclusion, quarantine or refusal is ever recorded against a trip
  planned without its voyages. The cache keeps
  `OFFER_CACHE_ENTRIES` (4) sets of inputs, replaced whole (a plan on
  the worker reads it through her planning client). A check with no
  answer after `CHECK_MAX_PENDING_SECONDS` (300 s; its worker was
  replaced) is asked again. The rarer callers still wait for the offer
  for her state now, checked there and then on a miss: a trip's plan on
  the loop (an urgent trip while the worker is busy, a care walk), a
  voyage about to be taken (`_take_voyage`) and the exclusion wait's
  open-route checks; by then a farm tick or plan has mostly had the
  worker check her new inputs. (Since 2026-12-21 a voyage, a care walk and
  an urgent trip wait for the worker's answer: last bullet.)
- **Learned-cost reads off the loop (2026-12-18).** The same day, seven
  more stalls over a second were SQLite reads of her learned rows on the
  loop, each with a fresh connection: three of her learned model's
  30-second re-read (`route_costs.learned_model`, from the farm shadow's
  `request_farm`) and four of the dashboard's learned subjects
  (`RouteRecorder.learned`, from `/api/state`). A due model re-read is
  now a `brief` job on the worker and the loop keeps its model until it
  collects the answer; only her first model is read on the loop. The
  dashboard's subjects are read in a thread (`asyncio.to_thread`) that
  `/api/state` awaits before it answers; one read runs at a time. Her
  memory store is made on the loop, and each read opens its own
  connection.

- **Every search a tick asked for (2026-12-21).** The stalls "blocked in
  `grid_search` < `local_path` < `_transition`" went on after the exclusion
  wait moved to the worker (https://github.com/atrinik/playtester/issues/220).
  The record held six frames, and a whole-world search alone fills them, so
  it never named the caller. Offline from `world_7_79` each search still on
  the loop took 0.75 to 1.3 s on a desktop. All of them now run on the
  worker:
  - *An essential or critical trip's plan while the worker ran another job.*
    `planner.serve_urgent` runs the queued `PRIORITY_URGENT` jobs inside the
    job under way, between two of its searches (`_between_searches`: before
    each plan and each hazard tier), on the same thread and planner view, so
    such a trip waits for one or a few searches, not for a ranking. An
    urgent job is never interrupted by another, and its time does not count
    towards the limit at which `unstick` abandons the worker (it does count
    in the outer plan's own `MAX_PENDING_SECONDS`). One the worker has not started after
    `URGENT_QUEUE_SECONDS` (15 s: a hung job, or one that never lets it in)
    is planned on the loop, logged: a stall beats a survival trip that waits
    for minutes.
  - *A care crossing's walk to her savebed* (`_begin_care_staging`) is
    planned as any route of the trip (`_planning` is "staging"); she stands
    still meanwhile, and with no walk she waits where she is, as before.
  - *Whether a pack-held exit is the last way on*
    (`graph_route_open_off_loop`, asked by `_bypass_pack_blocked_exit`). The
    cooperative search it replaces handed the loop back every 200 states:
    offline, up to 1.1 s apart on a cold cache. One or two searches, so it
    runs at `PRIORITY_URGENT` for any trip.
  - *The strict town check while she is depleted* (`town_safely_reachable`):
    undecided until it has answered.
  - *A key quest's way to its chest* (`KeyThenContainerTask._way_open`).
  - *The dialogue offer for a voyage about to be taken*: while the worker
    checks her new inputs' routes back, at the trip's own priority
    (`_voyage_offer`), she stands still.

  A stall's record now keeps 24 frames (`StallSampler.DEPTH`), which reach
  the task that asked, and her stall report names the last stall's callers.

Still on the loop, and visible to the watchdog when it runs long: a plan
the worker did not start within `URGENT_QUEUE_SECONDS`, with its dialogue
offer and its exclusion wait's `graph_route_open`; the settlement goals of a
shop's mats (`_checkout_goals`: paths on her map and its neighbours, no
route search); autoplay's map-level hop counts (`WorldGraph.route`); and
the shadow planner (`route_shadow.py`), a few milliseconds a tick.

### 1.13 Strict errands from a farm (2026-12-11)

https://github.com/atrinik/playtester/issues/181. Live on 2026-12-10 and
11, level-54 Sera's bank deposit, junk sale, identify and apartment
storage trips were refused about 700 times. Every refusal came from a
farm spot (the Burnt Forest, `world_17_74` to `world_19_73`, and the
Underground City); strict trips that started in town planned normally.
From those spots no strictly safe route reaches any town service. They
sit inside a ring of strict hazards: the Eld Woods and Burnt Forest
treant and bear packs, the ranged Hemlock Cave and Vielumin Ruins,
Dragons Island, and the orcs at the Underground City entrance
(`world_5_65`, where a pack of `PACK_TRIVIAL_MAX` or more counts at any
level). Every town service reaches every other strictly at her level,
even while depleted. Learned costs were off, and no learned danger lay
near town. She retried each trip every 120 s from the same map: about
40 whole-world searches an hour. The owner chose a trip home and
level-scoped ranged hazards. A fewest-hazard fallback was rejected,
because it can cross Dragons Island maps.

- **Errand trip home.** Autoplay's circuit (`errands_from_home`) asks
  to go home (`request_errand_home`) when a strict town trip is refused
  off her savebed's map for want of a strict route from where she stands
  (`strict_route_refused`). A destination that is itself a hazard is one
  from anywhere, so it only backs off. Only trips with a short retry of
  their own count: the bank deposit, junk sale, identify fetch and
  identify-all, apartment storage, and a cursed-gear fetch or curse
  removal whose trip was refused. A curse removal whose strict priest
  ranking finds no priest is still deferred on its own
  (`uncurse-deferred`). Autoplay hands the circuit over as it does for
  recovery: discretionary trips are dropped, and essential trips and a
  farm fight finish first, for at most `HANDOVER_SECONDS`. No
  trip of her own takes the circuit meanwhile. She walks home the
  farm's way (`farm_home_walk`: defended, not strict, with the level-18
  hazard fallback), planned on the worker as any trip is (1.12), unless
  a ready rod of word of recall takes her (1.14). The
  trip counts from when the walk starts (`begin_errand_home`, recorded
  as `errand-home`). A request that a temple food trip, say, overtook
  counts for nothing. On arrival (`errand-home-arrived`) the next circuit
  starts at her savebed. It drops the retries that strict refusals set
  on other maps (below), so its first maintenance ticks run those trips
  from there, where strict routes exist, before she walks out. She takes
  at most one trip home every `ERRAND_HOME_SECONDS` (30 min). After
  `ERRAND_HOME_FRUITLESS` (2) trips in a row with no town errand
  completed since the trip before, she goes home for none for
  `ERRAND_HOME_GIVE_UP_SECONDS` (6 h, `errand-home-given-up`) and farms
  on. The cure-funding farm keeps its own break home
  ([COMBAT.md](../COMBAT.md)). A circuit started by hand never asks. The
  state is in memory only. A smith she could not reach is still passed
  over for 6 h (`smith_unreachable`), but arriving home from an errand
  trip clears those marks, so identify-all goes to the cheapest smith
  she can reach from her savebed whose level covers what waits. Successive smiths refused from one map
  back off like any strict trip (120 s, 240 s, ...).
- **Back-off.** A refused strict trip no longer retries every 120 s.
  Each refusal in a row of the same errand from the same map doubles
  the wait, from `STRICT_ROUTE_RETRY_SECONDS` (120 s) up to
  `STRICT_ROUTE_RETRY_MAX_SECONDS` (1 h). Refusals more than
  `STRICT_REFUSAL_STREAK_SECONDS` (2 h) apart start over
  (`FarmCircuitTask.strict_retry_seconds`). Another map or errand counts
  on its own. The wait holds only on the map it came from: a successor
  circuit inherits each such retry with its map (`STRICT_RETRY_PREFIX`
  in `backoffs`), and one that starts elsewhere drops it
  (`_release_strict_retries`), whether she came home from an errand
  trip, from recovery or a temple food trip, or from the cure-funding
  farm's break home. Recovery's own circuit, which is never started,
  drops them when she is at her savebed. A deadline pushed later since
  (a full chest's 6 h, a failed trip's) is kept. Each circuit rebuilt on
  another map (another leg, a restart) may so plan the trip once more,
  then backs off for that map. Recovery's funding errands (identify-all,
  junk sale, deposit) back off the same way when refused from her
  savebed; the temple trip itself keeps its 120 s retry.
- **Ranged hazards follow her level.** A strict trip used to count
  every ranged or caster map at any level. Now, from level 18
  (`RANGED_HAZARD_LEVEL`) and while she is not depleted
  (`pack_fragile`), a ranged spawn at most a third of her level does not
  count (`PACK_TRIVIAL_LEVEL_FRACTION`, as for packs, unchanged). One
  with no authored level, or a rerolled one, always counts
  (`_strict_ranged_hazard_maps`). Below level 18, where her ordinary
  trips avoid every ranged map, and while she is depleted, every one
  counts. In content v1.14.0 this frees 14 maps at level 54, among them
  the level-5 to level-7 lost souls and rock thrower by Brynknot
  (`world_9_78`, `world_4_67`, `world_3_69`). Hemlock Cave (levels 27 to
  41) and the Vielumin Ruins (44 to 48) stay walls.
- **The draft names the map.** In the `routing:strict-unroutable`
  draft, the item for an errand and destination lists the maps she was
  refused from that day: at most `STRICT_SOURCES` (5), newest last, and
  never a player's own map.

### 1.14 Home by rod of recall (2026-12-11)

The owner's decision: "Rod only, wands for emergencies". A ready rod of
word of recall now replaces each of these walks to her savebed
(`recall_home_walk`, [COMBAT.md](../COMBAT.md)):
- recovery's walk home, which also serves the cure-funding farm's break
  home;
- the errand trip home (1.13);
- the walk home before farming (`farm_home_first`).

The recall is tried before the walk plans a route, and again every few
seconds while contact, a threat or a blocked square stops it. Landed
home, the walk completes without planning (or finishing) a route.
Otherwise she walks as before, planned on the worker (1.12). A walk home
that arrives is recorded as `home-walk`. On her savebed's own map she
walks, uncounted.

Not covered:
- the care-crossing staging walk to her savebed inside an essential trip
  (`_begin_care_staging`);
- the way back out to a farm, which is still walked.

A farm circuit's town trip goes home first by rod when the trip from her
savebed is the shorter (owner decision, 2026-12-11, "Recall first when
shorter"; [COMBAT.md](../COMBAT.md)). Before it walks, the trip is planned
and priced twice on the worker (1.12), from where she stands and from her
savebed (`_recall_first_costs`, priced by `_walk_cost`; an apartment bed
from her recorded return). It recalls first when the walk from home plus
the recall's 15 s is shorter, or when only home has a route. A strict trip
refused from a farm (1.13) may so start from town without walking home.
An essential one of these trips walks without a comparison; only when it
has no route from where she stands is it compared, once, before it fails
(`NavigateThenTask._cut_off`). The walk after a lead (`lead-errand`) goes
home first by the same rule. The verdict is kept for
30 min. The comparison costs two more whole-world searches per trip, and
a recall one more, all on the worker.

### 1.15 How she steps: walk queue and doors (2026-12-20)

The server buffers her movement commands and runs each one once her speed
credit allows (classic `socket_server_handle_client`: one speed credit per
1/8 s tick, and a step costs 1). Before this change she sent one step,
waited for the map update that showed her on that square, and sent the next
step on the following 0.25 s engine tick. That held her to about 4 squares
a second at any speed. At speed 0.85 the server allows 6.8.

- **Walk queue.** `NavigateTask._click_path` sends several steps of her
  local path at once (`AtrinikClient.walk`), enough for
  `WALK_AHEAD_SECONDS` (0.5 s) of her pace and at most `WALK_AHEAD_MAX`
  (4). While she walks, `_walk_on` tops the queue up from its last square.
  At speed 0.25 or less the queue is one step, and she steps exactly as
  before.
- **Where a queue stops.** A queue is one straight run (`_walk_steps`).
  If a monster refuses a step, every later step aims at that same square,
  so wherever the server stops her she stands on the planned path. A
  turn waits for the run to end: one engine tick. So a path that turns at
  every square (east, north-east, east, ...) gets runs of one step and is
  walked at the old pace of one step per engine tick. A queued step never goes
  past a door (the step may only open it), a gate or lock, a walk-on exit,
  an exit or the map's edge (`_walk_stop`). Those she enters with one
  plain step, as before.
- **Clearing.** A map update that lands her on a queued square drops it
  and the steps before it. A move onto no queued square (a teleport)
  clears the rest at once, in the map handler
  (`AtrinikClient._settle_walk`). A queued square that becomes blocked, a
  new goal or a reconnect clears it too.
- **A lost step.** The server spends a refused step (a monster stepped
  in) like any other. Her straight run then walks on one square behind
  the queue, and at its end the client still waits for a step that never
  comes. `_walk_lost` drops a queued walk once she has not moved for one
  step's time (`_door_retry_seconds`) and twice her round trip more
  (`_walk_lost_seconds`; map updates that come late are no lost step),
  records `navigation-walk-lost`,
  learns nothing and sends the next step alone. A square that keeps
  refusing her then stalls as a single step and is learned as before. One
  refusal costs her about 1.25 s at speed 0.85 in the simulation, where
  it cost a 2.5 s stall and a falsely blocked square.
- **Other commands.** Every other buffered command (attack, cast, apply,
  target, combat, any other step, a `/command`) first sends `S_CLEAR`
  (`AtrinikClient.send`). Nothing waits behind her walk, and she never
  walks on after deciding to stop.
  - `walk_dropped` tells `_click_path` that its step in flight is gone, so
    it plans from where she stands. A dropped walk is no stall and teaches
    no blocker.
  - Another task's `clear_actions` (a corpse step, a retreat, a stuck
    route's reset) raises `walk_dropped` too, whenever it drops something
    of her walk: a queued step, a single step sent since she last moved,
    or where a finished walk ended, before the walker has read it
    (`walk_finished`). A detour to a corpse clears only when it takes a
    step (`_combat_step_toward(clear_first=True)`), so a corpse she cannot
    reach never drops her walk tick after tick.
    `NavigateTask`'s own clears (`_walker_clear`) leave the flag as it
    was, since it resets its walk itself.
  - `S_CLEAR` empties the server's whole buffer. So while a non-step
    command may still be buffered (`buffered_command_age` under one step's
    time), she queues no more than a single plain step. Targeting and
    combat-mode commands count too, so retargeting near monsters keeps her
    to single steps: slower, never a dropped command.
  - Read-only requests (resources, the quest list) leave the walk alone
    and wait behind it, at most `WALK_AHEAD_SECONDS`.
- **Doors.** A step into a closed door opens it without moving her. Before
  this change she then waited out the whole stall wait (`_stall_seconds`,
  up to 6 s). Now `_rebump_door` steps again once that step had its time:
  one step at her speed, two server ticks and her round trip
  (`_door_retry_seconds`). It does this at most `DOOR_REBUMPS` (2) times,
  then the stall handling decides as before. The decision log records
  `navigation-door-step`.

**Measured** with `test_movement.WalkSimulationTests`: her real
`_click_path` and client against a model of the server's speed credit and
command buffer, on a 30-square corridor with 30 ms one-way latency.

| speed | before, squares/s | after, squares/s | door, before | door, after |
|---|---|---|---|---|
| 0.10 (her floor) | 0.82 | 0.82 | 6.5 s | 2.5 s |
| 0.50 | 4.05 | 4.12 | 3.0 s | 1.12 s |
| 0.85 (unloaded base) | 4.05 | 6.81 | 2.25 s | 0.87 s |
| 1.20 | 4.05 | 9.51 | 2.25 s | 0.75 s |

The door time runs from her arrival beside the door to her arrival on it.
At speed 0.1 the step that opens the door and the step through it take
1.25 s each, so 2.5 s is the floor.

## 2. The 2026-11-14 incident

From the live decision log and post-mortems (all times UTC, all on the way
to the analyzer's Underground City circuit at `underground_city_0_4`):

| UTC | Event |
| --- | --- |
| 20:34:13 | death in `old_outpost_0101`, cause `resources` |
| 20:38:44 | death on `underground_city_0_0` at (19,1), cause `pack` |
| 20:40:32 | death on `underground_city_0_0` at (19,4), cause `pack` (puddings, jellies, orcs, poison) |
| 20:42:29 | death on `underground_city_0_2` at (17,16), cause `pack`; hazard learned for 6 h (364 damage from orcs); review `route`; adaptation level 4 |
| 20:42:31 | `farm-return-threat-fallback` (combat level 34), then `navigation-threat-fallback` to `underground_city_0_4` |
| 20:45:24 | death on `underground_city_0_0`; hazard learned |
| 20:47:07 | death on `underground_city_0_0`; spot paused for an hour after repeated failures at the maximum level |
| 20:47:12 | Burnt Forest circuit selected |

That is five deaths in nine minutes in the Underground City, four of them on
`underground_city_0_0`. Two more `underground_city_0_0` deaths are on record
from 2026-11-07, at (19,2) and (21,1). Every `underground_city_0_0` death
with a recorded position is between x 19-21 and y 1-4, the map's north-east,
about 18 tiles from the arrival stairs at (1,1). The 20:45 and 20:47
post-mortems were not among the reports the dashboard returned.

What the graph says, with her actual access set
(`morgeean_ship_key`, `forgotten_tunnels_kobold_key`):

- **`underground_city_0_0` is the only way into the Underground City's upper
  halls.** From Brynknot the route is 9 surface maps to `world_5_65`, the
  stairs down into `underground_city_0_0`, then south through `0_1`, `0_2`,
  `0_3` to `0_4`. With `underground_city_0_0` avoided, no route exists.
  Penalizing it, the "cost, never a wall" rule, cannot change the route,
  because there is no alternative to prefer.
- **The Brynknot entrances lead in, but cannot be reached from Brynknot.**
  `world_2_69` (0,6) and the sewers `lab` (11,12) are both in the graph. Both
  arrive at (23,13) in `underground_city_0_1`, in an 11-tile walled pocket
  (21-23, 11-14, with Dunsor's corpse). The pocket is not a dead end. Its
  east column is on the map border: the coordinate seam crosses at (24,13)
  into `underground_city_1_1` (0,13), a 322-tile component. From the pocket,
  `route_points` reaches `0_4` through `1_1 > 1_2 > 1_3 > 1_4 > 0_4` with no
  lock and without `0_0`. The green lake portal (22,12) only gates the other
  way out of the pocket: its script, `scripts/lake_portal.py`, bounces the
  player unless Portal of Llwyfen's `portal_found` part is complete, and the
  graph treats it as an ordinary exit.
  So the Brynknot side is still not a way in statically, but for a different
  reason: neither entrance is reachable from Brynknot's main component.
  `world_2_69` (0,6) is reached only from (0,7). The two squares form an
  islet ringed by water, and (0,7) is also the lake portal's arrival. The
  islet's other way in is the ladder up from `world_2_69_-1` (0,7). That
  ladder stands in a 3-square pocket, (0,5)-(0,7), whose only entrance is
  the islet's hole, so it opens no way in. The `lab` is entered
  only from `world_3_66_-2` (23,12), and no static route reaches that map
  from Brynknot. The live sewers may connect in a way the graph does not
  model (section 7).
- **Other entrances need unlocks she lacks.** With every lock open, the
  drow entrance `world_4_67_-1` (7,17) to `underground_city_5_2_-1` reaches
  `0_4` in 14 transitions without `0_0`. The minimum access is
  `underground_city_key_drow`, `underground_city_force_drow` and
  `underground_city_key1`. The drow key is not a quest reward. It is a
  `quest_container` carried by the level-56 drow annihilator that spawns at
  (4,17) in `underground_city_5_2_-1`, and its description calls it a one-way
  passage. The force is granted by a `marker` as she walks through, and the
  door is "not possible to open from this side". The yellow portal from
  `world_6_67_-1` and the Bone Cairn plane give lower-level entrances.
- **The `1_x` column is the alternative inside, and an over-level hazard
  blocks it.** From `0_0`, with `0_0` and `0_2` penalized, the planner would
  switch to `0_0 > 1_0 > 1_1 > ... > 1_4 > 0_4`. From the Brynknot pocket, the
  same column avoids `0_0` entirely. Either way it crosses `1_1`, which holds
  level-49 ghouls and shadow ghouls. At level 34 the over-level margin is 7,
  so anything at 41 or above is avoided before learned penalties are weighed.

The conclusion is the most important input to this design. **For this
incident, a better graph alone would not have saved her.** With her unlocks,
from where she could start, every route the planner would take crosses
`underground_city_0_0`. The content does have alternatives: the drow
passage, and the Brynknot pocket into the `1_x` column. But she cannot reach
them, and the column is over her level. What was missing was a route cost
that the trip and the spot selection could refuse. "Only route is lethal"
should mean "do not go", not "go anyway, cheapest". The design keeps "a
cost, never a wall" for choosing between routes. It adds a **budget** that
an errand's cheapest route must fit, and a farm **score** that weighs a
spot's value against its learned route danger (4.5).

## 3. Gaps against the owner's model

Each gap names the content that shows it.

- **G1. Route cost ignores time.** Every transition costs 1 (1.6), so a route
  through many small maps can lose to one long walk across a single large
  map. The ship (3 transitions against 28) wins anyway, but the planner
  cannot compare walking time with risk, and cannot learn that a route is
  slow.
- **G2. No refusal budget.** Learned hazards only reorder routes. When every
  route crosses a learned hazard, the trip goes ahead (section 2). Farm
  selection never compares route danger with what the spot is worth.
- **G3. Learned memory is one bit per map with a fixed expiry.** Five deaths
  and one death look the same. Damage without death, emergency recalls,
  blockers, failed crossings and slow traversals are not remembered. There
  are no edge or area keys, though deaths cluster in parts of a map (every
  located `underground_city_0_0` death is in its north-east), and no success
  signal to clear a hazard sooner.
- **G4. Dungeons are never pack hazards.** The prior pack estimate only rates
  `world_*` maps (1.7), so `underground_city_0_0` (pack 8) has no prior cost
  until she dies there.
- **G5. Quest-gated edges are not modelled.** The lake portal needs Portal of
  Llwyfen `portal_found`. Sam's Incuna voyage needs Lost Memories completed
  (`<interface npc="Sam Goodberry" state="completed">`). The Nyhelobo exit
  suffix depends on quest state (1.1). The journal is parsed but never read
  for routing.
- **G6. Dialogue transport is missing.** The seven `<action teleport>`
  voyages are not edges (1.4), so Incuna to Brynknot is unroutable, and the
  intro voyage needs a bespoke task. Teleports with `savebed` also move her
  respawn point, a side effect the planner must know about.
- **G7. Keys given by quests or NPCs are invisible.** `access_item_names`
  only knows keys placed in map files. Sera holds "Incuna Western Gate Key"
  and "Incuna Tavern Barn Key", both rewarded by Lost Memories dialogue from
  `incuna/artifacts.art`, but their lock ids (`incuna_western_gate_key`,
  `incuna_tavern_barn`) have no known key item. Her computed access set is
  `{morgeean_ship_key, forgotten_tunnels_kobold_key}`; she also holds the Blue
  Crystal Talisman. 24 of the 58 lock ids in the graph have no known key
  item, among them Underground City `key3`, `force1` and `force_drow`.
- **G8. The checker semantics differ from the server.** The server's
  `check_inv()` recurses into containers and matches `slaying` when `sp` is
  non-zero, the `name` otherwise. `blocked_tile()` requires the object when
  `last_sp` is set and forbids it when not (`check_inv.c:50-85`,
  `map.c:764-790`). The bot keys requirement against exclusion on `sp`
  instead of `last_sp`, and reads only top-level inventory. In content
  v1.14.0 no blocking checker sets `sp 0` explicitly, so the exclusion
  branch never runs. Nine blocking "must not have" checkers
  (`last_grace 1`, `last_sp 0`) are modelled as requirements instead, which
  is conservative: six in Greyton jail (`jail_force`) and three on
  `world_13_62` (`berri_lur_stench`). Three checkers in Rockforge and two in
  the Zechna temple have no `slaying`, `race` or `hp`. Those match any object
  she carries, so they are effectively open, and leaving them unmodelled is
  right in practice.
  The bot also ignores `last_heal`, which makes a checker consume the
  matching object (`decrease_ob`) each time she passes. Five checkers do
  this: `underground_city_5_2_-1` (8,3), `underground_city_5_3_-1` (4,12),
  `hierro_lair` (10,4), `creation_0801` (11,18) and `world_12_65` (5,19). A
  single-use pass is treated as permanent.
  Sera carries a key ring; a key moved into it would still open doors live
  but vanish from planning. Whether the client sees closed container
  contents is unverified.
- **G9. Directional locks and granted forces.** The Underground City drow
  passage is one-way by design: a `marker` grants a timed force as she walks
  through, and a force-locked door opens only from one side. Locks are
  undirected tiles and forces are never in her access set, so the passage is
  never offered. That is safe, but the route is lost.
- **G10. No owner block.** The owner wants to "block off a dangerous
  route". The only static block is the hard-coded `KNOWN_LETHAL_TRANSIT`
  (one map), and the only runtime ones are per-trip exclusions.
- **G11. Map routing and savebed selection ignore unlocks.** `route()` and
  savebed walks plan without her access set (1.6, 1.10), so they disagree
  with what `NavigateTask` would do.
- **G12. No visibility.** The dashboard cannot show why a route was chosen,
  what she has unlocked, or what she has learned, and no metric tracks route
  outcomes.

## 4. Design

### 4.1 Principles

1. **The content graph decides what exists; requirements decide what is
   offered; learned costs decide what is chosen; a budget decides whether to
   go at all.** Each of these layers is separately testable.
2. **Fail closed on unknown requirements.** An edge whose requirement cannot
   be evaluated is not offered. The exception is an explicit, bounded probe
   (4.6).
3. **Ordinary player knowledge only.** Unlock state comes from what her
   client sees: inventory, quest journal, server messages, where she ended
   up. Never privileged server state.
4. **Shadow before switch.** The new planner first runs beside the current
   one and logs where they disagree. Behaviour changes only behind a flag the
   owner turns on. New edge kinds that act in the live world (dialogue
   voyages, quest-gated exits) also stay behind their own flag until a
   supervised run. Owner blocks are the only exception: the owner sets them
   herself (P3).
5. **Keep the existing tiers as priors.** The content hazards (ranged,
   over-level, pack, lethal) become prior costs in the same units as learned
   ones, so nothing that works today is lost.

### 4.2 Edge model

`MapEdge` gains fields with defaults, so existing construction keeps working:

```python
@dataclass(slots=True, frozen=True)
class MapEdge:
    ...existing fields...
    transport: str = "walk"        # walk | exit | seam | dialogue | scripted
    requires: Requirement = NONE   # what must hold to use it
    one_way: bool = False          # no usable reverse (derived, informational)
    side_effects: frozenset[str] = frozenset()  # e.g. {"savebed"}
    interaction: tuple = ()        # dialogue: (npc name, response chain)
```

`Requirement` is a small immutable expression: `All`/`Any` of atoms.

| Atom | Meaning | Source |
| --- | --- | --- |
| `Item(lock_id)` | carries an object matching the lock (by slaying or by name, per checker `sp`) | doors, checkers |
| `NotItem(lock_id)` | must not carry it (checker `last_sp 0`) | checkers |
| `Consumes(lock_id)` | carries it, and passing uses one up (checker `last_heal 1`) | checkers |
| `Quest(quest, part, state)` | a journal part is completed, or not | interface `state=`, scripts using `qm.completed(...)` |
| `Learned(edge key)` | she has passed it before and nothing since says otherwise | observations |
| `Unknown(reason)` | cannot be evaluated offline | unparsed checks |

A `Consumes` atom is satisfied only by an item she carries now, counted by
quantity along the route. A `Learned` "passed" record never satisfies it
again: she passed by spending the item.

Lock tiles keep their place in `MapNode` for local walking. The planner still
handles a locked tile by testing its walkability with the evaluated access set,
so the component machinery does not change. New edge kinds come from new
compilers. Each lives in its own function with its own fixtures:

- **Dialogue teleports.** Parse interface XML for `<action teleport="map x y
  [savebed]">`. The edge's source is the NPC's tile (an approach within one
  tile), and the event `race` attachment gives the NPC (as
  `_dialogue_seller_interfaces` already finds them). The response chain is
  the `destination` path from `hello`. `state=` and `<check>/<ncheck>`
  elements on the path become `Quest` atoms; any other element becomes
  `Unknown`. A `savebed` teleport is compiled but never offered to the
  planner (owner decision). In v1.14.0 this yields the seven voyages in 1.4:
  four routable, and three `savebed` ones left to quest tasks.
- **Quest-gated scripted exits.** A small allow-list of recognised script
  patterns, starting with `QuestManager(...).completed("uid")` guarding a
  bounce (`lake_portal.py`), becomes `Quest` atoms on that exit. An exit whose
  script is not recognised keeps today's behaviour; it is not newly blocked.
- **Granted-force passages (later phase).** A `marker` granting force F, on
  the only approach to a door locked by F, becomes one compound one-way edge
  from before the marker to beyond the door. Its requirements are those of
  the marker's tile, the drow key here.

Edge identity, used for learned costs and stable across rebuilds:

- exit: `exit:{source}:{x},{y}>{destination}`
- seam: `seam:{source}>{destination}` (the whole border)
- dialogue: `talk:{source}:{npc}>{destination}`
- map area: `map:{path}`; tile cell: `cell:{path}:{x//8},{y//8}` (8x8 cells,
  so one corner of a map can be costed without per-tile noise)

### 4.3 Unlock state

A new `unlocks.py` module computes an `UnlockState` snapshot. It is immutable
per plan and cached until one of its inputs changes.

- **Inventory**, walked recursively through containers, as `check_inv()`
  does. Container contents are known only while the client lists them, so
  a key in a closed key ring counts once she opens it; a container never
  counts as itself (P2 notes in section 5).
- **Key aliases** come from map-placed keys (today), plus archetypes and
  artifacts (`*.art`) with a `slaying`, plus quest reward objects
  (`<object arch=...>` in quest XML). This closes G7 for the Incuna keys.
  Only KEY objects count, and a name shared by several lock ids opens none.
- **Quest journal**: `client.state.quests` (part names and status), mapped to
  part uids through the quest catalog already loaded by `quests.py`.
  `Quest` atoms compare uids. Before the journal has loaded, quest atoms are
  unknown, not false.
- **Learned**: the outcome of her own attempts at an edge (4.4).
  - A rejection marks the edge `blocked-for-requirement`. It needs message
    evidence: a server line matched against the edge's authored text, such
    as the lake portal's "The portal bounces you away" or a magic mouth's
    "prevented from reaching", within a few seconds of the attempt.
  - A wrong arrival with no such message is not a requirement outcome. It is
    a `crossing_failed` cost, so a flaky crossing can never close an edge.
  - A rejection lasts until a related input changes (a quest part completes,
    or an item matching its lock is acquired), and at most 24 h. The time
    limit matters for edges that have no `Item` or `Quest` atom: otherwise
    one false rejection would close them for good.
  - A success marks the edge `passed`, which can satisfy `Unknown` atoms but
    never `Consumes` atoms.
  - These records are hers alone, in their own table (4.4).

`_allow_locked` becomes a thin call into `UnlockState`, so every caller,
including savebed walks and `route()`, uses one access set (G11).

### 4.4 Learned costs

**Units.** Every cost is in *expected seconds*. Travel time is measured in
seconds, and danger is converted to seconds at an exchange rate, so the two
add up. The owner set the exchange rate: one expected death = 1800 s
(30 min of travel).

**Travel-time prior.** For each edge, estimated tiles from the arrival square
to the next departure (`_segment_steps`) times her measured seconds per tile
(from `movement_ack_timeout`/speed), plus a fixed transition overhead. This
closes G1 even before anything is learned.

**Danger prior.** From content, as today's tiers but graded: over-level
margin, aggro-pack size (rated on every map, not only `world_*`, closing G4),
ranged or caster residents, `KNOWN_LETHAL_TRANSIT`. A prior is a cost in the
same units, so a high prior behaves like today's avoidance but can be
outweighed.

**Observed signals**, one record each, written when they happen.
Requirement outcomes (`passed`, `rejected`) are not cost signals; they live
in `route_requirements` (4.3).

| Signal | Subject | Magnitude | Trigger (existing hook) |
| --- | --- | --- | --- |
| `death` | map + cell (+ edge if crossing) | 1 | death while a `NavigateTask` is active (decision `death`, post-mortem map, x, y), unless another player killed her |
| `recall` | map + cell | 1 | emergency recall or disengage during transit |
| `damage` | map + cell | HP lost / max HP | `hits_between` over the time on that map |
| `blocked` | edge | seconds blocked | `navigation-pack-exit-bypass`, `_exclude_edge` |
| `crossing_failed` | edge | 1 | seam excluded, rejected departure, failed click path |
| `traversal` | edge | seconds taken | arrived across the edge; used for time and as positive evidence |

Deaths to other players are excluded (owner decision): a death whose
post-mortem names a player attacker, and damage from players, record nothing.

A death in transit always counts against the map and the edge she was
walking toward. It counts against a cell only when the death square is on
the planned local path, or within 3 tiles of it. A death further away
happened in flight or pursuit, and charging that cell would teach the
planner nothing about the route. The incident's `underground_city_0_0`
deaths at x 19-21, y 1-4 were off the route from the stairs at (1,1) to the
south seam, so they would be map-level only. That separates "this corner of
the route is deadly" from "the whole map is", without inventing corners.

Each danger record also stores her survivability description from
`CombatProfile`. The kit rule is #94's, so the two never disagree: a record
stops counting once she has a survivability gain and no material loss since
it was made (the revised #94 predicate). A weaker kit keeps it counting.
There is no partial discount.

**Aggregation.** For a subject, cost = prior + Σ weight(signal) × magnitude ×
decay(age) × kit factor. A `traversal` success multiplies the subject's
accumulated recall, damage and blocked danger by a recovery factor of 0.7.
It never reduces deaths: otherwise every safe pass would shorten the death
cycle, to about one death every 2.3 h per spot and every 0.8 h at a
chokepoint. Deaths decay only with time, so the death-rate bounds in 4.5
hold. The proposed
defaults, all named constants in one module:

| Signal | Weight (s) | Half-life |
| --- | --- | --- |
| death | 1800 (the owner's rate) | 6 h |
| recall | 900 | 6 h |
| damage (per full HP) | 300 | 6 h |
| blocked | 1 × seconds | 30 min |
| crossing_failed | 120 | 30 min |
| traversal time | measured mean replaces the prior | 24 h |

The 6 h death half-life matches #94's 6 h window: a death is worth 1800 s at
once, 900 s after 6 h and 450 s after 12 h. Contributions below 1 s are
dropped. Danger rows older than 7 days are deleted. "A route that keeps
failing gets more expensive until an alternative wins" follows directly:
each death on `underground_city_0_0` adds 1800 s to it, and two in an hour
add about 3400 s.

**Cold start.** Every edge starts untraversed, which would put every trip
under the first-traversal care rule (4.6) on day one. Two measures avoid
that. First, P5 seeds map-level `traversal` counts from the persisted
decision ledger (`decisions`, up to 2,000 records with a `map` field). The
client's `map_arrivals` cannot be used: they are kept only in memory, capped
at 100 (`client.py:709-710`). Second, the care rule ramps in: for the
first 7 days after route recording starts, it applies only to edges whose
prior is at the avoid level.

**Persistence.** Four tables in `memory.sqlite3`, all in the same
(server, account, character) namespace. Each grows in its own bounded way,
and a route death never rewrites the large `state` blob.

```sql
-- Rare danger and failure signals, one row per event.
CREATE TABLE IF NOT EXISTS route_events (
    server TEXT NOT NULL, account TEXT NOT NULL, character TEXT NOT NULL,
    at REAL NOT NULL,             -- wall clock
    subject TEXT NOT NULL,        -- edge/map/cell key from 4.2
    signal TEXT NOT NULL,         -- death | recall | damage | blocked | crossing_failed
    magnitude REAL NOT NULL,
    kit TEXT NOT NULL DEFAULT '', -- survivability description, no item names
    content TEXT NOT NULL DEFAULT '' -- content lock revision
);
-- Successful traversals, aggregated: one row per subject, upserted.
CREATE TABLE IF NOT EXISTS route_traversals (
    server TEXT NOT NULL, account TEXT NOT NULL, character TEXT NOT NULL,
    subject TEXT NOT NULL,
    count INTEGER NOT NULL, mean_seconds REAL NOT NULL,
    last_at REAL NOT NULL,
    PRIMARY KEY (server, account, character, subject)
);
-- Owner blocks (4.7).
CREATE TABLE IF NOT EXISTS route_blocks (
    server TEXT NOT NULL, account TEXT NOT NULL, character TEXT NOT NULL,
    subject TEXT NOT NULL, created_at REAL NOT NULL, until REAL NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (server, account, character, subject)
);
-- Requirement outcomes per edge (4.3).
CREATE TABLE IF NOT EXISTS route_requirements (
    server TEXT NOT NULL, account TEXT NOT NULL, character TEXT NOT NULL,
    edge TEXT NOT NULL, outcome TEXT NOT NULL, -- passed | rejected
    at REAL NOT NULL, until REAL NOT NULL,
    inputs TEXT NOT NULL,         -- fingerprint of the related quest/item state
    evidence TEXT NOT NULL DEFAULT '', -- the matched server line, truncated
    PRIMARY KEY (server, account, character, edge)
);
```

- `route_traversals` is updated in place with an upsert (`count + 1`, a
  running mean), so it grows with the number of distinct subjects she has
  crossed, not with time. Rows idle for 30 days are deleted.
- `route_events` is capped per signal, not as a whole, so a flood of
  `blocked` rows can never evict the rare ones. Proposed caps per character:
  death 1,000; recall 1,000; damage 5,000; blocked 2,000;
  crossing_failed 2,000. Plus the 7-day age limit.
- `route_blocks` rows are removed when `until` passes, or when the owner
  removes them.
- `route_requirements` rows are removed when `until` passes (24 h for a
  rejection, 30 days for a pass), or when `inputs` no longer matches.

Writes are best effort, with the post-mortem's short lock timeout. Play
never waits on telemetry, and a failed write keeps the event in memory for
the next save. On load, the tables are folded into an in-memory
`RouteCostModel`. Subjects whose edge no longer exists in the current
content are ignored until they age out.

**One source per death.** From P5 on, the live `death` recorder is the only
writer of new route deaths. History from before P5 is migrated once, under
a `metadata` marker:

- #94's route deaths in `kit_failures` (cause `route`, `map_damage` > 0) with
  a time before P5's install become `death` events with their own time, kit
  and map. Later `kit_failures` entries are never mirrored, because the live
  recorder already has them.
- A `route_hazards` entry stores the learn time plus 6 h, and
  `remember_route_hazard` keeps only the latest per map. The learn time
  (`until − 6 h`) comes after the death review, while `kit_failures` stores
  the earlier `review.time`. So the entry is matched to the latest migrated
  `kit_failures` route death on the same map with a time in
  `[until − 6 h − L, until − 6 h]`, where `L = 10 min` bounds the review
  delay. A matched entry is dropped. Otherwise it becomes one synthetic
  `death` at `until − 6 h`, standing for at least the latest death there.

**Privacy.** Only her own observations, in her own namespace. Subjects are
content coordinates. Monster names are not stored; the post-mortem keeps
those. An attacker that is a player is recorded only as the signal, never by
name. No chat, no other characters' positions, no account data. The dashboard
exposes the aggregates through the same loopback-only rules as `/api/state`.

### 4.5 Choosing a route

**Search.** `route_points` already supports per-edge costs. It gains a cost
callback: the edge's travel time, plus the entered map's danger (prior plus
learned), plus the danger of the arrival cell and the departure cell (the
departure being the edge she walks to). That is still a single Dijkstra over
component states, with costs scaled to integers. Within a map, `local_path`
passes per-tile costs (learned cells mapped to the `uint8` grid) so the walk
itself bends away from a deadly corner. The native code needs no change.

**The state approximation.** States stay (map, `min(component)`) with the
first arrival's position (1.6). The walking time charged to an edge is
measured from that first arrival, not from the arrival the cheapest route
really uses. Two consequences, and how they are handled:

- **Error bound.** For each map transit, the time error is at most the walk
  between two squares of the same component: its walking diameter (`d`,
  computed once per component from the cached `grid_reachable` result). A
  route's time error is at most the sum of `d` over the maps it crosses. On
  open 24x24 maps `d` is around 46 steps, well under a minute against
  1800 s for a death. Mazes and long dungeons can be much larger, so `d` is
  measured, not assumed.
- **Danger shifts too.** Map and edge danger do not depend on the arrival
  square. Cell danger does: the arrival cell, and which departure a seam
  crossing picks, follow the first arrival. So a route can be charged a
  wrong cell's danger, bounded by the most dangerous cell in each
  component it crosses. P9's cell costs make this term non-zero, which is
  one reason P9 also offers exact arrival states.
- **When it matters.** It can pick the wrong one of two routes whose true
  costs differ by less than these bounds. P6's shadow
  mode logs every divergence with both routes' exact walked tiles
  (`_route_walk`), so the frequency is measured, not guessed.
- **The exact alternative.** If shadow data shows the approximation
  matters, P9 changes the state to (map, component, arrival square), with
  arrival-to-departure distances cached per component. Those distances
  depend only on static content and the access set, so they are computed
  once per graph build in the existing parse worker pool.

**Performance plan.** The extra cost is the travel-time term for each
expanded edge.

- It comes from `_segment_steps`, which runs `local_path`. Calls are
  memoized per (map, arrival, departure, access set). The content is static,
  so the memo survives across plans and is cleared with `_component_cache`.
- The danger term is a dictionary lookup in the `RouteCostModel`.
- `benchmark_pathfinding.py` gains whole-world weighted plans over a fixed
  set of real trips, including the incident's and the ship's. The gate is a
  median weighted plan time no worse than 1.5x today's breadth-first plan on
  the same trips, measured with a warm memo, plus a reported cold-memo
  figure.
- If the gate fails, the fallback is to precompute the memo for the maps
  the analyzer's spots and town services use, at graph build time.

**Hard walls versus costs.**

- *Walls* (never offered): a requirement known to be unmet; an
  `Unknown` requirement outside a probe; an owner block, except for an
  essential trip (4.7, G10); the three `savebed` voyages; apartments that
  are not the destination (today's rule).
- *Costs*: everything learned and every content prior. Learned danger never
  becomes a wall by itself; only a trip's budget can stop it (owner
  decision). This keeps the rule at `navigation.py:1797-1810`.

**Safety against time.** Total = time + λ × danger, with λ from her state:
1.0 normally, higher for the `safety` objective, while depleted, without a
ready recall, or when the destination is optional. With the owner's rate
(one death = 30 min), safety wins every realistic comparison and time breaks
ties. That matches "always choose the safest available route".

`strict_safety` stays an exclusion, not a huge cost, and is framed as the
strict form of the trip budget: a per-map budget. Its avoided set is today's
(ranged at any level, over-level, pack, `KNOWN_LETHAL_TRANSIT`, learned;
since 2026-12-11 ranged maps follow her level as packs do, 1.13),
with "learned" redefined as every map whose learned danger is at least
`STRICT_LEARNED_AVOID_SECONDS` (900 s, half a death). So learned danger is
part of "above avoid", as it is today in `_plan_strict`. Building it as an
exclusion keeps it exact and fast, and a long detour cannot outweigh it.

This is a budget the trip sets, not a wall learned danger makes on its own,
so it keeps the owner's rule. It must never strand her, though. When a
strict plan fails and the trip is essential (a cure, the depletion service,
or the selling and bank trips that fund them), the trip goes through the
essential override below instead of waiting. Optional strict trips keep
today's behaviour: they fail and are retried later.

**Budget.** The caller gives each trip that is not a farm trip a danger
budget, in the same seconds. If the cheapest route's danger is at or above
it, planning returns `RouteDeclined(cost, budget, worst subjects)` instead of
a route. This closes G2 for errands, and it is the only way learned danger
can stop a trip (owner decision). Farm trips use selection instead (below).

- **Optional errands** (upgrade sweeps, utility shopping, the heal
  restock, junk sale) and
  **quest steps** get a budget of one expected death, 1800 s (owner
  decision). Above it, the trip is declined and retried later.
- **One recent death counts fully** (owner decision, 2026-11-19). For the
  budget and override comparisons, a death counts at its full 1800 s until
  it is older than its half-life (6 h), then decays as everywhere else. So
  one recent death on the only route declines an errand and sends an
  essential trip through the care crossing, as the one-death budget means.
  The budget weight is therefore a step at 6 h onto the normal decay curve:
  1800 s up to 6 h, then 900 s at once, halving every 6 h from there.
  Route choice, the strict avoid set and the farm score and caps keep the
  decaying cost, so 4.5's death-rate bounds hold.
- **Essential trips** are food when hungry or starving (never on a server
  where food is obsolete, `hunger.food_obsolete`: there `hungry` and
  `starving_without_food` are false, so no trip yields to hunger), a cure or the
  depletion service, the savebed move, and a bank trip that pays for one of
  these. They are never declined into stranding. When their budget, their
  strict plan or an owner block would decline them, they take the cheapest
  route anyway, with care. They wait to be at full HP and SP (resting where
  it is safe), need a ready recall when she owns one she could ready, and
  use transit hold-fire. Without one they cross with the rest of the care
  rule: a working recall is never a blocker (owner decision, 2026-11-22,
  superseding the recall parts of the earlier rules here). Each one
  records an `essential-route-override` decision, which the dashboard
  shows. Crossing an owner block this way is the owner's
  decision; no other trip crosses a block.
  - **Bounded wait.** For a budget or strict-plan override, the wait for
    care is bounded by `CARE_WAIT_SECONDS = 600`. After it she goes anyway
    and records `essential-care-timeout`.
  - **Owner blocks are always crossed with care.** An essential trip whose
    only route crosses an owner block waits for care with no time limit.
    After `CARE_WAIT_SECONDS` it raises a dashboard alert and keeps
    waiting.
  - **Food trips.** A food trip while starving cannot wait for full HP and
    SP, because she may not regenerate. Its care condition is a ready recall
    when she owns one, plus hold-fire, including when it crosses an owner
    block; with no ready recall to own, hold-fire alone (owner decision,
    2026-11-22). It records `essential-care-starving` and is alerted on the
    dashboard (owner-approved). The owner extended this to hungry food
    trips (2026-11-18): regenerating burns food, so waiting would starve
    her. A hungry crossing records `essential-care-food`, alerted alike.

**Farm selection: value minus danger.** A per-spot budget fails at the
edges: it divides by zero when a rate is 0, goes negative when rankings mix
objectives, declines a danger-free spot that ties with the next, and
ignores the next spot's own danger. So farm trips have no budget. Instead,
`analyzer_farm_choice` picks the usable spot with the highest score:

```text
score(spot) = FARM_VALUE_HORIZON_SECONDS × r_spot / r_top − D(spot)
```

- `r_spot` is the analyzer's predicted rate for the scored objective,
  clamped to at least 0. The scored objective is the first of
  `analyzer_farm_choice`'s two rankings: the effective objective
  (`effective_farm_objective`, which is `safety` while depleted).
  Only if no spot in it is usable is the chosen objective's ranking scored,
  on its own, as the existing fallback does. Rates from the two rankings are
  never compared.
- **Usable** means not quarantined, not kit-hazardous, with a known `D`, and
  under its cap (below). A spot whose `D` is not known yet, because the
  per-call planning budget has not reached it, is not yet usable, as #94
  treats an undecided search. If no spot is usable yet, she keeps her
  current spot or holds, and the next call continues.
- `r_top` is the highest clamped rate among the usable spots, so it is taken
  after quarantine, kit hazard and the caps. If `r_top ≤ 0`, the value term
  is 0 and the least dangerous spot wins, in ranking order on ties.
- `FARM_VALUE_HORIZON_SECONDS = 3600` is the rate conversion: an hour of
  farming at the top spot's rate is worth 3600 s, the same unit as danger
  (one death = 1800 s).
- `D(spot)` is the transit danger in seconds on every map of the cheapest
  route from her savebed to the spot, and on every map of the spot's own
  legs. Route events are recorded only while a `NavigateTask` runs (4.4), so
  they are all transit danger. A transit death on map M counts for every
  spot whose route or legs include M, which matches #94 blocking M. Deaths
  while farming are not route events; they feed the spot's adaptation
  records and the analyzer as today. Her savebed map is excluded, since
  leaving the map she stands on is free.
- **Content danger and tools #34.** The analyzer owns content danger (owner
  decision). Tools #34 added approach danger to it, and the analyzer lock
  moved to that release, v3.10.0, in
  https://github.com/atrinik/playtester/pull/100: each result's
  `safety_score` is the lower of the spot's safety and its approach safety
  from her savebed, and autoplay already prefers spots with a known, safe
  approach. At Sera's recorded profile (2.25 s per swing) the locked release
  charges the Underground City entrance about 735 expected damage, an
  approach safety of 0.27 at 197 HP and 0.33 at 244 HP. (The 0.85 at 244 HP
  quoted during #34's review was for a 1.0 s weapon.) So the score here does
  not subtract navigation's content priors for the route's maps: that would
  count content danger twice. The caps and the care threshold below use
  learned `D` only, so content danger can never pause or slow farming
  without a death: that would be a content wall.
- **Cap.** A spot that is not behind a chokepoint is not farmed while
  `D ≥ FARM_MAX_TRANSIT_DANGER_SECONDS` (3000 s), even when it is the only
  one.
- **Chokepoints and the farming pause.** A chokepoint is a map whose
  removal cuts off more than half the maps reachable from her savebed
  (#94's test). Its danger adds the same amount to every spot behind it, so
  it cannot reorder those spots, and a per-spot cap would remove almost all
  farming at once. So chokepoint danger does not count toward the per-spot
  cap. It has its own, higher cap instead:
  `FARM_MAX_CHOKEPOINT_DANGER_SECONDS = 4500` (2.5 fresh deaths). At or
  above it, every spot behind that chokepoint is paused, she holds position
  safely, and essential trips go on through the override.
- **Care on dangerous farm routes.** Any farm trip whose route carries
  `D ≥ 1800` (one fresh death), chokepoint or not, must meet the
  essential-trip care conditions: full HP and SP, a ready recall when she
  owns one, and transit hold-fire. It records a `farm-route-care` decision,
  shown on the dashboard like an override. The wait for those conditions is
  bounded by P3's `CARE_WAIT_SECONDS`. If they are not met by then, for
  example because the recall is still recharging, that spot drops out of
  this selection round and the next-best spot is scored.

The rule, and why it is one rule: danger never becomes a wall by itself
(owner decision). It reorders spots through the score, it makes a dangerous
route a careful one at one death, and it pauses only at a cap. The cap is
higher where pausing costs more, at a chokepoint that stops most farming.

The guarantees, stated with the death rate they allow:

- **One fresh death moves her to a comparable alternative.** A death adds
  1800 s to every spot whose route or legs cross that map. Spot A then loses
  to an untouched spot B when (r_A − r_B) / r_top × 3600 < 1800, that is,
  when B's rate is within half the top rate of A's. "Comparable value"
  means exactly that.
- **With no alternative, she still farms the best spot,** with care once
  `D ≥ 1800`, while `D` stays under the cap.
- **Ordinary cap: two deaths close together pause the spot.** Two deaths Δ
  apart give D = 1800 × (1 + 0.5^(Δ / 6 h)). That reaches 3000 when
  0.5^(Δ / 6 h) ≥ 2/3, so for Δ ≤ 6 × log2(1.5) ≈ 3.5 h. Two deaths further
  apart do not pause her. Worst case, with every trip ending in a death: she
  travels only while D < 3000, a death lifts D to at most 4800, and it takes
  6 × log2(4800 / 3000) ≈ 4.1 h to fall back. If every careful trip still
  fails, that is two deaths in a burst, a third 1.6 h later (when 3600 s
  decays to 3000), then a rate converging to one every 4.1 h: about 8
  deaths in the first 24 h per spot, and about 6 a day after that. The
  existing adaptation pause (an hour after repeated failures at the maximum
  level) and the kit-hazard skip still apply on top.
- **Chokepoint cap: three deaths close together pause farming.** Three
  deaths spaced Δ apart reach 4500 when 1 + x + x² ≥ 2.5, with
  x = 0.5^(Δ / 6 h), so for Δ ≤ 6 × log2(1 / 0.823) ≈ 1.7 h. Worst case, a
  death lifts D to at most 6300, and it takes 6 × log2(6300 / 4500) ≈ 2.9 h
  to fall back. So: three deaths in a burst, a fourth 1.6 h later (when
  5400 s decays to 4500), then a rate converging to one every 2.9 h, always
  on careful trips. This is looser than the ordinary cap on purpose: a
  chokepoint pause stops most farming, and the care rule applies first.
- **Consistency with #94.** A death on her savebed map adds nothing to `D`,
  so, as in #94, it blocks nothing. A chokepoint death is cost-only, as in
  #94, until its own higher cap. A death elsewhere is cost, not #94's hard
  skip, but one fresh death already moves her as above, and two close
  together pause the spot.

The incident with numbers: after the first `underground_city_0_0` death, the
Underground City spot has `D = 1800` and every alternative avoiding that map
has `D = 0`. It is abandoned for any alternative rated within half the top
rate. The Burnt Forest circuits she switched to are such alternatives unless
the Underground City spot was rated at least twice as high. If the
Underground City spot is the top (`r_top = r_A`) and B is rated 80% of it,
the gap is 720 s. A stays behind B until 1800 × 0.5^(t / 6 h) < 720, that is
t > 6 × log2(2.5) ≈ 7.9 h. The analyzer's actual rates for the Underground
City spot were not in the live state when it was read, so this uses the
condition, not the actual ratio. If it was worth more than twice the next
spot, she would go back, but on a careful trip, and the second death within
3.5 h pauses it. Either way: at most two deaths in a burst, not five, then
the rate bound above.
`underground_city_0_0` is not a chokepoint by #94's test, as far as the
static graph shows: removing it cuts off the Underground City, not half her
world.

### 4.6 Exploration risk

- **Untraversed edges** cost only their prior. Priors are pessimistic, never
  optimistic: there is no exploration bonus. A new route is taken only when
  it is the cheapest under the prior, which is how she finds alternatives.
- **First traversal under care.** When the chosen route has an edge or map
  she has never traversed, and its prior danger is above a threshold, the
  trip requires full HP and SP and a ready recall before leaving, and
  records `traversal` or the failure signals on the way. This reuses the
  existing hostile-route expedition rules.
- **Probes for unknown requirements.** An `Unknown` edge, such as a dialogue
  with an unparsed check or a force passage, may be probed within the
  owner's bounds:
  - only at full HP and SP;
  - only where the approach to the edge is low-danger: every map and cell on
    the route to its departure is below `PROBE_MAX_DANGER_SECONDS`
    (proposal: 300 s, a sixth of a death);
  - at most `PROBES_PER_DAY = 3` a day, and once per edge per day;
  - stopping for the day at the first failure;
  - only when a known route to the same destination exists as fallback.
  Failure gives a `rejected` requirement outcome (with its 24 h limit);
  success gives `passed`.
- **Side effects.** The three `savebed` voyages are excluded from routing
  permanently (owner decision) and are never probed. Quest tasks that need
  one take it on purpose through their own dialogue steps, as
  `LostMemoriesArrivalTask` does today.

### 4.7 Owner blocks

The owner can block a map, an exit or a seam from the dashboard. Each block
has a duration she picks, from 1 hour to 7 days. The dashboard lists every
active block with its expiry and a control to remove it early. A block is a
wall for transit for every trip except an essential one, which may cross it
with care and an override record (4.5, owner decision). The blocked map
stays usable as a destination unless she says otherwise. Blocks live in
`route_blocks` (4.4) and are deleted when they expire.
`KNOWN_LETHAL_TRANSIT` (one map) stays a code constant until the owner
replaces it with a block of her own; seeding a block would need an expiry
she did not choose. The control accepts writes only with the same loopback
and cross-origin protections as the existing control endpoints.

### 4.8 Metrics and dashboard

Prometheus (bounded labels only, no map labels):

- `route_plans_total{result}`: planned, declined, no_route, shadow_diverged;
- `route_events_total{signal}`;
- `route_plan_cost_seconds{part}` gauge for the active plan: time, danger,
  budget;
- `route_learned_subjects` gauge: subjects with non-zero learned cost.

Dashboard, Navigation section:

- the active route with each edge's time, danger and the subjects that
  dominate it; for a declined trip, why and against what budget;
- **Unlocks**: keys detected (and where: inventory or an open container),
  ambiguous key names,
  quest gates open or closed, transports available or unavailable and why;
- **Learned**: the 25 highest-cost subjects with their signals, last event
  and when their cost drops below half;
- **Blocks**: owner blocks with their expiry, a remove control, and the
  block form (subject and a 1 h to 7 d duration);
- shadow mode: the last 20 divergences between the current and the new plan;
- **Internals** tab (README, "Internals"): the trip she walks with its
  learned plan, quarantines, the ledger's route reasons and refusals, and
  the planner worker and event-loop stalls per hour, all read-only. No
  alternative route is kept after planning (`_plan_on_copy` drops its
  search), so only a declined plan's cheaper candidate and the shadow
  comparison are shown.

### 4.9 Interaction with the farming analyzer

AGENTS.md puts spot ranking in the locked `atrinik/tools` analyzer and rules
out bot-side spot tables. Route risk is live, personal experience, the same
category as the quarantines and `kit_hazard` filters that
`analyzer_farm_choice` already applies. So:

- `analyzer_farm_choice` asks the planner for each candidate spot's cheapest
  route from her savebed and its learned danger `D`, then picks by score
  (4.5), within the existing per-call planning budget.
  Results are cached per (savebed, unlock fingerprint, learned-cost
  version).
- The analyzer's ranking is unchanged. Learned route cost stays on the
  playtester side and is never fed to the analyzer (owner decision). The
  analyzer stays content-only; `atrinik/tools` issue #34 added content
  approach danger to it, and the lock carries it since v3.10.0. So `D(spot)`
  uses no content priors (4.5).
- Since v3.11.0 (https://github.com/atrinik/tools/pull/35) the lock also
  carries the analyzer's encounter model. A separate encounter run passes
  her combat style, measured healing and speed, and its fields only warn
  (COMBAT.md, "Encounter warnings"); the ranking run passes no style, so
  the analyzer's ranking and the score's inputs (4.5) are unchanged. The
  runs for the other builds' styles (COMBAT.md, "Combat builds per spot")
  feed only the build she fields on the chosen spot, never the spot.
- Her measured XP yield per spot and level band orders the xp ranking once
  a spot holds an hour of it, and scales the spots she has not measured by
  the median measured/expected ratio (COMBAT.md, "Measured farm yield",
  2026-12-17). Like learned route cost it is live, personal experience on
  the playtester side, never fed to the analyzer; it changes only the
  order among spots `analyzer_farm_choice` already allows. The farm
  score's shadow (`route_costs.spot_rate`) takes the calibrated rate for
  the xp objective as `r` once a calibration factor exists (without one
  it keeps the analyzer's rate for every spot), so it ranks and scores the
  same numbers. At a new level band, a spot measured only at an earlier
  band carries in effect the rate measured there (its earlier ratio times
  the current prediction), not rescaled for her new level.
- Savebed selection ranks beds by route cost, not tiles. The ship then counts
  for a Brynknot bed serving Asteria spots.
- `_observe_farm_death` already blames the destination for a transit death
  (`navigation.py:4813-4821`). #94 keeps that. The new route events add the
  transit evidence the planner uses.

**Relation to #94.** P8 first wraps #94's rule, then replaces it. At any time
exactly one of them decides farm selection, so no death counts twice:

- Until P8 is switched on, #94's `route_death_blocked_maps` decides, as
  merged, whatever the learned-cost flag of P7 says. P7 changes navigation
  only: it plans farm trips with learned costs but gives them no budget and
  does not touch spot selection. P5's live recorder captures every route
  death, and its one-time migration brings in #94's earlier ones (4.4), so
  the history is there when P8 switches.
- With P8's flag on, the score decides and `route_death_blocked_maps` is
  not called. Its savebed and chokepoint exceptions carry over (4.5). Its
  kit rule is the same predicate (4.4). Its hard skip of other death maps
  becomes a cost, which one fresh death already makes decisive against a
  comparable alternative.
- Once P8's flag has been on for the owner's acceptance period, a later PR
  removes `route_death_blocked_maps`, `route_death_maps` and
  `ROUTE_DEATH_HAZARD_SECONDS`.

### 4.10 Test strategy

- **Unit tests on synthetic graphs**, the way `test_bot.py` already builds
  small `WorldGraph`s:
  - requirement evaluation: checker `sp`, `last_sp` and `last_heal`
    combinations matching `check_inv.c`; `Consumes` counted by quantity and
    never satisfied by a `passed` record; keys in containers; artifact and
    quest-reward keys; quest atoms before and after the journal loads;
    unknown atoms;
  - learned requirement outcomes: a rejection needs message evidence, a
    wrong arrival alone is only a cost, and a rejection expires after 24 h or
    when its inputs change;
  - dialogue edges: compiling an interface fixture, `state=` and `ncheck`
    gating, `savebed` side effects;
  - the cost model: each signal's weight and half-life with an injected
    clock, recovery never reducing deaths, the #94 kit predicate, cell attribution only near the planned
    path, recovery on traversal, per-signal caps, the traversal upsert,
    the one-time migration (pre-P5 `kit_failures` only, a `route_hazards`
    entry dropped when a migrated death lies in
    `[until − 6 h − 10 min, until − 6 h]`), a new route death
    recorded once while #94 is live, cold-start seeding from `decisions`;
  - persistence: round trip, the namespace, a locked database not stalling
    play, block and requirement expiry, privacy (a player attacker leaves no
    name in any row);
  - the planner: the cheapest route wins, a repeated failure flips the choice
    to the alternative, the budget declines an errand, an essential trip
    overrides a decline, a failed strict plan or an owner block with care,
    an owner block is a wall for other trips, and `strict_safety` matches
    today's results on the existing strict-trip tests;
  - farm selection: no division by zero at `r_top ≤ 0`, negative rates
    clamped, the two objectives' rankings never mixed, a danger-free tie
    keeps the higher-ranked spot, spots without a known `D` not yet usable,
    one fresh death moves her to a spot within half the top rate, a transit
    death on a spot's own leg map counts for it, a lone spot is farmed under
    3000 s and not at or over it, two deaths 3 h apart pause it and 4 h apart
    do not, savebed-map deaths add nothing, chokepoint danger skips the
    per-spot cap but pauses all spots behind it at 4500 s, a farm route at
    `D ≥ 1800` waits at most 600 s for the care conditions, then drops out
    of the round, and content priors never enter the score, the caps or
    care (the locked analyzer reports `approach_status`);
  - deaths to other players record nothing.
- **Content regression tests** against the locked bundle, like
  `test_lost_memories_uses_quest_sam_not_departure_sam`:
  - ship: 3 transitions with the key, more than 20 without;
  - Underground City, as in section 2: with her access set, every route
    from Brynknot to `0_4` enters `0_0`. The `world_2_69` (0,6) and `lab`
    arrivals land in the `0_1` pocket, which reaches `0_4` by the seam into
    `1_1` without a lock. Brynknot's main component reaches neither arrival.
    The lake portal exit is offered only with `portal_found`. The drow
    passage is absent without its unlocks;
  - Incuna `world_4_85` to Brynknot `world_0_70` routable through Sam only
    with Lost Memories completed, and only with the dialogue flag on;
    Brynknot to Incuna uses one dialogue hop, then the `world_2_87` stairs;
    the three `savebed` voyages are never in a plan;
  - the Old Outpost well bucket only with the orange stone giant key;
  - the Incuna gate keys recognised as keys;
  - the five `last_heal` checkers compile as `Consumes`.
- **Incident replay.** Feed the 2026-11-14 decisions and post-mortems into
  the cost model and, in shadow mode, `analyzer_farm_choice`. Assert that the
  shadow choice leaves the Underground City spot for a Burnt Forest circuit
  after the first `underground_city_0_0` death, with the analyzer rates
  recorded for the test.
- **Performance.** The benchmark gate in 4.5.
- **Live soak.** 24 h of live play in shadow mode, then a divergence report
  posted on the PR: where she would have routed or farmed differently, and
  why. The owner approves each flag flip (P7, P8); nothing flips
  automatically. This gates the flips, not merging the shadow code.

### 4.11 Route variety (2026-11-26)

Every trip took the single cheapest route, so she walked the same roads
for ever. The owner saw her find secret ways out of Greyton they had
forgotten and wants her to see more of the world: optional trips now
alternate between routes about as good as the best (`route_variety.py`).

- **Counts.** Per character, how often she entered each map and crossed
  each edge (its `route_blocks.edge_subject`), counted as she crosses on a
  trip (`route_variety.note_crossing`, on the loop) and kept in
  `GameState.route_map_visits` and `route_edge_uses`, and in her character
  memory as `route_visits`, next to `route_hazards`. A count halves every
  24 h, is forgotten after a week without use and is capped at 20; the
  tables keep the 500 maps and 1,000 edges used last. A load drops a
  malformed, non-finite, overflowing, future or forgotten entry. An exit
  is counted as that exit only when she arrives on its authored arrival
  square (`_took_exit`); otherwise, as a seam always is, by its pair of
  maps (`pair:SOURCE>DESTINATION`); an exit taken from a displaced
  arrival is missed as that exit (one missing dashboard record), which
  is accepted. The record is updated at each crossing
  and written at most every 5 minutes, and at once on a disconnect, a
  character switch or reload and a clean shutdown, each write waiting at
  most 0.25 s; a failed write waits for the next window. A crash loses the
  counts since the last write (at most about 5 minutes).
- **Optional trips** (`optional_trip`, `NavigateTask.vary_route`): the farm
  circuit's walk to a spot, and the maintenance errands: the junk sale,
  the bank balance and deposit, apartment storage and set swaps, mass
  identification, upgrade and utility shopping, and spell purchases. A
  trip marked essential or critical, a care crossing or its walk home,
  learned-cost plans, and a character below 70 % HP, hungry, starving or
  depleted never vary. A route on hazards may vary (owner decision,
  2026-11-26, "allow on hazard routes"): one that took a fallback or threat
  tier varies only within that tier's search, and only by a route that
  spends no longer among the hazards (Choice, below). Critical escapes, recall walks, survival and cure
  trips and timed quest steps are never marked. Only the trip's first
  plan varies (`start`, `prepare`): never a replan, and a trip that failed
  (`fail`, so the farm return's fallback retry) never again.
- **Candidates.** The first plan keeps the search its route came from
  (`RouteSearch`: the CSR graph of the winning tier's `route_points`, with
  its avoided and penalized maps, exclusions, owner walls and offer). On
  that graph, with no new expansion of the world, one native search
  avoids each of the best route's most used ways (up to 8; every square
  of a pair of maps at once, so a twin door takes no slot), and one
  prices every edge by her counts. A candidate that adds a voyage, or
  crosses the same maps as the best route (another square of the same
  doors), is dropped.
- **Cost.** Each route's walk in steps: each map's authored path
  (`local_path`) with the spawn-radius cost (`_spawn_costs`, 1.6) on a
  farm trip's maps and on every danger map (below) whatever the trip,
  plus 4 steps an exit or voyage (a load), one step a tile seam, and the
  walk to the goal; and its walk on each map (the start map's first leg,
  each entry's 4 steps or 1 for a seam, and the destination's leg to the
  goal included, so two short passes of a map never undercut one long
  one). Each leg is the path she will walk (`local_path` with the runtime
  walk's own `_spawn_costs`, which skirts spawns only on a farm trip's
  maps), priced with the spawn squares that path crosses on her farm maps
  and on every danger map: the pricing follows the walk actually taken,
  never a skirting path she would not walk. A danger map with no named
  aggressive spawn (ranged, caster or over-level only) is compared in
  plain steps, and a ranged attacker's reach can exceed the cost box. A
  leg with no authored path prices the route out. A voyage's leg is the
  walk to the nearest square beside its NPC (`dialogue_approaches`, as
  `_take_voyage` walks it; none within a square of the NPC), priced the
  same way; a voyage with no square beside its NPC prices the route out
  too. A best route that cannot be priced is kept.
  A route that skirts the farm map's spawns is priced as the walk will
  walk it, so variety never trades the approach discipline (COMBAT.md) for
  a fresh road; the approach rules themselves are unchanged.
- **Choice** (`route_variety.choose`). The danger maps are the hazards of
  every tier (ranged and caster maps at any level, over-level, pack,
  `KNOWN_LETHAL_TRANSIT`), learned route hazards, her counting route
  deaths and her quarantined spots. A candidate is eligible when:
  - it costs at most 15 % more than the best route in all
    (`ClientConfig.route_variety_tolerance`, `--route-variety-tolerance`,
    `ATRINIK_BOT_ROUTE_VARIETY_TOLERANCE`; 0 turns variety off, at most
    0.5);
  - it enters no danger map the best route does not, the start map
    counting as entered;
  - on every danger map it shares with the best route, the start map and
    the destination included, its walk there costs no more than the best
    route's: an archer destination entered by a seam far from the goal
    loses to the stairs beside it;
  - it crosses no learned hazard, route-death or quarantined map on the
    way, even one the best route crosses; the start map is exempt only
    while the candidate does not come back to it, the destination only
    as the last map;
  - it adds no voyage and crosses other maps than the best route.
  Among the best route and the eligible ones she takes the one with the
  largest share of unvisited ways (each edge counted by its pair of maps,
  so the twin squares of one entrance are one way; under 0.5 is
  unvisited; a share, so a route never wins only for having more edges),
  then the least mean use,
  a random draw breaking ties. Once a road is the more used, the other
  wins the next trip. The shadow report (route_shadow.py) still compares
  the planner's best route. The walk cost ignores live blockers (threat
  halos, occupants): they change by the second, and the walk itself
  steps round them as on any route.
- **Bounds.** The search runs once a trip, in the trip's own plan on the
  planner worker (1.12, `_plan_on_copy`); a plan made on the loop
  (`_plan_here`) never runs it. It gives up after 2 s and keeps the
  best route (`route_variety.SEARCH_SECONDS`), and stops with its plan
  when the plan is dropped. Measured offline on the built world: 10 to
  41 ms on top of plans of 0.25 to 2.4 s (Brynknot's shop and bank from
  world_7_79, the Asteria sage from Greyton, the Burnt Forest from
  Brynknot). The two long trips take a hazard tier and still vary, each
  by an alternative no longer on any hazard map; the short town trips
  have none within 15 %.
- **Dashboard.** Each search records `route-variety`: the route taken (or
  the best route kept), its cost against the best route's and how many
  alternatives were left out as longer or more dangerous. A map she
  enters for the first time in her memory records `route-new-map`; an exit
  she took (`_took_exit`) between a pair of maps new to her records
  `route-new-exit` (never the other square of a known door), or `route-secret-exit` when
  it is authored invisible (`sys_object` or `invisible`, `MapEdge.hidden`)
  and leaves a map she already knew: a new way out of a familiar place.
  `invis_exit` also authors ordinary cave mouths and house doors, so a
  hidden exit from a map new to her counts only as new. Their ledger saves
  wait at most 0.25 s, as the tick's other records do.
  These are decision records (the decision list and `actions_total`), not
  the observation ledger, which keeps only her authored readings.

### 4.12 Key hunts (2026-12-17)

Some keys are not quest rewards: a monster carries them, and killing it
gives the key. Sera (level 60) farmed the Underground City's first level,
and nearly every map of its second level (`underground_city_*_-1`) is
reachable from her savebed only with `underground_city_key1`. That key is
the quest item of a `quest_container` of sub_type 3
(`QUEST_TYPE_ITEM_DROP`) inside Vlassa, a level-40 skeleton mage on
`underground_city_4_0` (18,3). When Vlassa dies the server copies it into
the killer's inventory unless she already carries one
(`quest_check_item_drop`; only an item flagged `one_drop` is limited to
once per character, and this key is not). Nothing went to get it, so the
farm choice only ever found no route there.

Autoplay's chooser starts the same hunt for a quest behind a locked door
(AUTOPLAY.md, "Keys for locked quest doors"), with the same records and back-off.

- **Carriers.** `WorldGraph.build` records `key_carriers`: lock id to
  `KeyCarrier` (map, spawn square, monster name, authored level, key name)
  (`_monster_key_carriers`). Only one kind of carrier counts: a hostile
  monster with a sub_type 3 quest container in its inventory whose quest
  item (the first object of its inventory that is not a `sys_object`: the
  last in file order for a monster placed on the map, as the loader
  inserts each at the head, and the first for a spawn point's monster,
  whose inventory the spawn copies, head first, again) is a KEY (type 21,
  with a slaying and a name). A key in the monster's own inventory is
  usually `startequip` or `no_drop`, or on a `startequip` monster, and is
  destroyed with it (the King Rhun vault lords Relurgh and Chrordir); a
  key in a quest container of another sub_type needs a quest under way.
  An authored peaceful monster (`_authored_peaceful`, the rule the graph
  uses for peaceful identities: unaggressive, or an NPC that is friendly,
  `no_attack`, invulnerable or of a faction other than "monsters") is
  never a carrier, but for those the owner named (`PEACEFUL_KEY_CARRIERS`,
  below). Only lock ids that gate a tile are kept, and only
  carriers whose key name is an alias of that lock
  (`access_item_names`), so the key shows in her access. A rerolled level
  counts as unknown (0). On content v1.14.0 the carriers are:

  | Lock | Carrier (level) | Map |
  | --- | --- | --- |
  | `asteria_dungeon_key2` | stair guardian golem (30) | `world_6_44_-1` |
  | `asteria_dungeon_key3` | Orgloroth, the Key Guardian (35) | `world_6_43_-2` |
  | `brynknot_sewers2` | green jelly (rerolled) | `world_1_70_-3` |
  | `drow_daorosio_portal` | Daorosio the sorcerer (78) | `underground_city_0_1_-2` |
  | `forgotten_tunnels_kobold_key` | kobold clan chief (rerolled) | `world_3_81_-1` |
  | `king_rhun_vault` | stone giant king Rhun (30) | `old_outpost_a_0203` |
  | `underground_city_key1` | Vlassa (40) | `underground_city_4_0` |
  | `underground_city_key2` | Bordok (56, named exception) | `underground_city_3_3_-1` |
  | `underground_city_key_drow` | drow annihilator (56) | `underground_city_5_2_-1` |
  | `zechna_temple_key1` | demilich master researcher (58) | `zechna_temple_0_1` |
  | `zechna_temple_key2` | skeleton mage master (79) | `zechna_temple_0_0_-1` |
  | `zechna_temple_key3` | dread gazer master (101) | `zechna_temple_1_1_-3` |
  | `zechna_temple_key4` | raas master (105) | `zechna_temple_1_1_-3` |
  | `zechna_temple_key5` | lom lobon master (104) | `zechna_temple_1_0_-3` |

  A door that asks for a key by its name has the lock id `name:KEY`; the
  carrier of a key with that name is listed under it too.

  Bordok is unaggressive: she hunts him for his key by the owner's decision
  of 2026-12-26, which covers him alone (`PEACEFUL_KEY_CARRIERS`, map and
  exact name). Every other peaceful creature stays off limits, such as Warden
  Argoth (Asteria Dungeon Key 1), of the `asteria_guards` faction. The hunt's
  farm names its target, which is what lets it attack him
  (`FarmTask.ignore_unrequested_peaceful`); no other trip does.
- **Decision.** `key_hunt_verdict` is pure apart from the reach searches.
  A hunt is due when a spot the farm choice could pick (from the effective
  and chosen objectives' rankings after seam exposure, as the choice reads
  them first; never an `encounter_deadly` spot, which it never farms)
  cannot be reached from her savebed (`route_death_origin`) with her
  access, but can with exactly one more lock, and a carrier of that lock
  qualifies: she lacks the lock; no hunt for it failed in the last 6
  hours, or started or was dropped in the last hour (`key-hunt-failed`,
  `key-hunt-start`, `key-hunt-dropped`, from her persisted decision ledger,
  or the client's in-memory note); its level is known and, as her
  defence rates it when they meet (`WorldGraph.carrier_level`: by name and
  looks, on this map and the maps tiled to it on its floor), at least
  `KEY_HUNT_LEVEL_GAP` (10, `NavigateThenTask.OUTCLASSED_LEVEL_GAP`) under
  hers; its key name opens that lock alone (an ambiguous name never shows
  in her access); and its map is reachable now, not quarantined, not
  behind a route death, not all out of her league (kinds that out-healed
  her) and without a hostile resident her defence steps away from
  (`dangerous_residents`, `DANGEROUS_LEVEL_GAP` above her by the same
  rating: live, on 2026-12-24, they boxed her in on such a hunt). Spots go in rank
  order, each lock's carriers by level. Every reach search goes through
  `_reachable_from` (1.12): cached, rate limited, one at a time on the
  planner worker. It needs one search for her access and one per
  candidate lock, and answers `PLANNING` until they have run. Whether she
  then farms the opened spot stays with the farm choice and its encounter
  verdict.
- **Errand.** The farm circuit asks at most every 10 minutes (every 2 s
  while undecided), only when analyzer driven, after its other optional
  trips, and never while held, on the cure-funding farm or mid-fight. A due
  hunt becomes `_key_hunt`, a `KeyHuntTask`: a `NavigateThenTask` to the
  carrier's map with an errand's route budget (not a farm's), fighting
  the carrier by name with the circuit's own farm (`_farm_trip`: build,
  spawn plan, margins). Its walk ends on the square the farm pulls the
  carrier from alone (the spawn plan's `pull_squares`): the farm's patrol
  never steps inside another resident's pull range, and live (2026-12-18)
  it found no step from the west edge of Vlassa's map to Vlassa's corner,
  so she held there until the cap. A storm group's square (taken only
  when the farm can pay for the group) and a carrier with no clear square
  are left to the farm, as before. It completes once the lock is in her
  access. It fails on a death after it started, when its walk fails, when
  its fight ends without the key, after 15 minutes on the carrier's map
  without the key (from her first arrival there, a route through it
  included: a respawn wait, well under autoplay's 20-minute stall watch,
  which would quarantine the carrier's map), or after 30 minutes in all.
  The map cap used to count from the start, and live the careful-clear
  walk to Vlassa took 11.5 of its 15 minutes. At either cap a fight or
  loot under way is finished first, for at most 3 minutes more. A failure
  backs that lock off for 6 hours. Its end clears her actions and combat.
  It is a maintenance trip (`SERVICE_ATTRIBUTES`), dropped at a handover
  like other discretionary trips (`key-hunt-dropped`); a hunt lost with its
  circuit or a restart waits an hour from its start. A death or emergency
  recall on the hunt, or the first one after it (before her farm walk is
  on its leg again), is never the farm spot's (`_observe_farm_death`);
  any later one counts as on any approach, route deaths included. Decisions:
  `key-hunt-start`, `key-hunt-done`, `key-hunt-failed`,
  `key-hunt-dropped`, `key-hunt-threat-fallback`.
- **Walk.** Before a failed walk ends the hunt, the circuit gives it the
  retry a farm walk gets (`_retry_unavoidable_return_route`): from combat
  level 18, a walk that found no route avoiding every known hazard ("no
  component route") is planned once more with the careful clear
  (`allow_ranged_hazard_fallback`), which still tries the safe tiers
  first and crosses as few hazard maps as it can
  (`key-hunt-threat-fallback`). The reach searches above ignore content
  hazards, so without it a hunt whose every route crossed a pack hazard
  failed at once. Live (2026-12-18, v1.166.0) both hunts for `underground_city_key1`
  failed that way within a second: every route to `underground_city_4_0`
  enters through `world_5_65`, the Underground City's entrance, whose
  ten-strong pack makes it a pack hazard, while her farm walks to the maps
  beside it took this retry. Only a hunt its walk's own failure ended is
  retried: one that failed otherwise (a death, the cap, a train held on
  the approach) is settled as before. The hunt's walk keeps its own
  defence and critical escape, but not the circuit's transit guards a farm
  walk passes first (transit emergency recall, low-health retreat, route
  death hold, recall wand wait).
- **Dashboard.** `/api/state` has a `key_hunts` field (slow poll), shown
  under the ranking in the Farming tab: each lock she hunted and still
  lacks, with its key, carrier and map, the last try (`outcome`: hunting,
  failed, dropped, interrupted, or done for a key lost since) and its
  reason, the careful-clear retry if its walk took one, and `next_at`,
  when the back-off ends (`key_hunt_retry_at`, the time
  `key_hunt_failed_recently` turns false). It reads only the in-memory
  decision ledger, her task tree and the cached unlock state; a key she
  never hunted is not listed, since knowing which keys a ranked spot needs
  takes the reach searches above.

## 5. Phased plan

Each phase is one small pull request that can ship alone, with tests, and
leaves behaviour unchanged unless it says otherwise. The order is chosen so
that each phase's acceptance needs only what earlier phases built.

**P1. `fix(navigation)`: match the server's checker semantics.** Require or
forbid on `last_sp`, match `slaying` or `name` on `sp`, model `NotItem` and
`Consumes` (`last_heal`), and walk containers for keys.
*Accept:* unit tests per `check_inv.c` combination; the six Greyton jail and
three `world_13_62` checkers become exclusions; the five `last_heal`
checkers compile as `Consumes`; no change to routes in the content
regression set except where a forbid-checker opens; `ACCESS_ITEM` removed or
used.
*Landed:* `requirements.py` holds the `Item`, `NotItem`, `Consumes` and
`Unknown` atoms; `MapNode.locks` maps each gated tile to its requirement;
`ACCESS_ITEM` is removed. Notes against the text above, checked in the
server source:
- Two blocking checkers leave `sp` at its archetype default 0 and so match
  by name: the orange and blue stone giant keys (`world_5_57_-2`,
  `old_outpost_a_0203`). Their lock ids are now `name:<name>`, which
  replaces the `set_individual_value` alias. Like the server, the match is
  exact and case-sensitive, but it compares the name the client is sent: an
  item renamed with a custom name cannot be told apart client-side and may
  still mismatch.
- Forbid atoms judge forces the client cannot see as not carried. Both
  forbidding lock ids in the content, `jail_force` and `berri_lur_stench`,
  are such forces, so their tiles read as open. That is intended: the jail
  tiles are barred anyway, and nothing in the content grants the stench.
  If content ever grants such a force, the server blocks the tile without
  the planner knowing, and the learned-blocker logic has to catch it. A
  later phase can track granted forces, as P10 does for marker-granted
  ones.
- In `underground_city_5_3_-1` (4,12) the consuming checker is a second,
  non-blocking one on the gate's tile. Consumption happens on stepping on
  any checker with `last_sp` and `last_heal`, blocking or not, so it is
  folded into that tile's requirement.
- The six Greyton jail exclusions change no route: their tiles are also
  blocked by the cell bars. Only the three `world_13_62` tiles open, and
  only for plans that know her inventory. The map-level `route()` ignored
  gates altogether until P2.
- `Consumes` is satisfied by what she carries now; counting quantity along
  a route waits for the planner phases.
- Containers are walked as far as the client has seen their contents; a
  container never opened counts as itself. Checkers that match by object
  type (`hp`) or archetype (`race`), and a filterless forbidding checker,
  compile as `Unknown`; none blocks in the locked content.

**P2. `feat(navigation)`: an unlock state from inventory, artifacts and quest
rewards.** Add `unlocks.py`; `_allow_locked`, savebed walks and `route()`
use it; the dashboard shows unlocks read-only.
*Accept:* Sera's live inventory yields the Incuna gate and barn lock ids;
savebed walks use the ship with the key; existing tests pass.
*Landed:* `unlocks.py` holds `UnlockState`. Notes against the text above:
- **Inventory.** Only what the client shows now counts: her top-level
  inventory and the contents of containers it currently lists. This
  departs from 4.3: closed containers are not remembered. The client's
  open flag is not reliable for inventory containers (the server sends
  the container's flags before it marks it open, and again before it
  clears its contents on closing), and a key used up or picked up into a
  closed container is invisible. A container never counts as an object
  itself, open or not: the server's `key_match()` takes only KEY and
  FORCE objects, and `check_inv()` never matches a container that holds
  something. The cost is a false negative: a key in a closed key ring
  counts only once she opens the ring.
- **Key aliases.** Only KEY objects (type 21) are aliases, map-placed or
  from content. Before P2 the map heuristic also took any object with
  "key" in its name or archetype, so the key ring placed with slaying
  `locked` on `world_3_85` opened the 9 `locked` tiles (the celestial gate
  on `world_3_44_-1`, the Everlink gates and the Brynknot sewers lab).
  `WorldGraph.build` adds the names of KEY archetypes and artifacts whose
  `slaying` is a lock id that gates a tile, and keeps only lock ids that
  gate a tile. An artifact without its own `name` uses its `def_arch`'s
  name and plural. Quest rewards (`<object arch=...>`) name an archetype
  or artifact, so they need no separate parser. In the locked content this
  adds the two Incuna keys and the Underground City skull key. 21 of the
  57 lock ids that gate a tile have no key item. The type-21 filter is narrower
  than `check_inv()`, which matches an object of any type by `slaying`
  when the checker's `sp` is set and `hp` is 0; in the locked content
  every such slaying is carried by a KEY object, so nothing changes.
- **Ambiguous names.** A name that is an alias of more than one lock id
  opens none of them, and the dashboard lists it as ambiguous. This is
  more conservative than before P2, when carrying any "strange key" (the
  generic `key2` archetype name) opened every lock it was an alias for.
  The client cannot see which `slaying` a strange key carries, and
  planning through a gate she cannot pass sent savebed and route choices
  into gates that would refuse her. In the locked content "strange key"
  names 10 lock ids. 8 of them (`incuna_bank`, `incuna_docks`,
  `incuna_ellamin`, `incuna_jail`, `incuna_marshes`, `incuna_tavern`,
  `rockforge_tavern`, `wizards_tower_archmage_treasury`) have no other key
  name, so planning never opens them. LEARNING F8's learned tiles are the
  way to open them from experience.
  A later follow-up could disambiguate by provenance. Every map-placed
  strange key has a known (map, x, y, slaying), and the Incuna key ring
  holds a fixed authored set of slayings, so tracking where she picked
  each one up would credit the six Incuna locks and open the Arvend
  Blessed pocket (`world_3_84` 15,17). That needs pickup tracking that
  survives reconnects, so P2 does not attempt it.
- **One access set.** `NavigateTask._allow_locked`, the strict town-service
  check, #94's reachability verdicts, the farm circuit's savebed search and
  `route()` all read `unlock_state(client, graph).access`. The snapshot is
  cached until her carried objects, her journal or its loaded flag change.
- **`route()`.** It takes `access` and an optional `source_xy`. A
  `source_xy` that is not walkable under the access set (she stands on a
  closed gate or an unmapped margin) lets any component of the source map
  start. A map where
  the access set leaves a gated tile closed is split into one state per
  walkable component its edges touch, so the route never passes that gate.
  Every other map stays one state, as before, so the result is still an
  estimate: it does not see a component sealed by walls on a neighbouring
  map. Without `access` it ignores gates as before. That form is kept for
  tests and offline tools only. The split graph is cached per access set
  (about 0.07 s to build for the locked content), and the walkable
  component cache keeps at most four access sets.
- **Savebed walks.** `SavebedSearch`, `nearest_savebed`, `savebed_walk` and
  the shortlist pass the access set to `route()`, `route_points` and the
  in-map walks. From the `world_1_67_1` bed to Morg'eean's yard
  (`world_6_51`) the walk is 112 moves with the ship key and 600 without.
- **Quest journal.** `UnlockState.quests` holds the journal's (quest, part,
  status) rows by the names the client shows. `quest_part()` returns None
  until the journal has loaded. Mapping names to part uids is left to P4,
  which compiles the first `Quest` atoms.
- **Learned.** `UnlockState.learned_tiles` and `tile_allowed()` are the
  hook LEARNING F8 fills. They are always empty here, and the component
  planner does not read them yet; F8 amends 4.3 as LEARNING 4.5 says.
  `fingerprint` is the item and quest state digest 4.4's `inputs` uses.
- **Dashboard.** `/api/state` has an `unlocks` field, and the Routes tab has
  a read-only **Unlocks** section. It lists the lock ids she can open, with
  the matching items, where each is carried and the gated tile count, the
  ambiguous key names she carries, and the state fingerprint. Quest gates and transports wait for P4, which
  compiles them.

**P3. `feat(dashboard)`: owner route and map blocks.** The `route_blocks`
table, the dashboard form (subject, 1 h to 7 d), the list with expiry and
early removal, and the planner treating active blocks as transit walls.
This phase also introduces the essential-trip classification (food, cure,
depletion service, savebed move and their funding trips) and the
care-crossing machinery: wait for full HP and SP where it is safe, require
a ready recall, hold fire in transit, and record an override. Essential
trips cross a block only when it is their only route, with care and an
`essential-route-override` record. P6 reuses both for budget and strict
overrides, and P8 for farm-route care. It also defines `CARE_WAIT_SECONDS`
and its rules: the bounded wait and `essential-care-timeout` for budget and
strict-plan overrides, the unbounded wait with an alert for owner-block
crossings, and the starving-food exception (4.5). Behaviour changes only
when the owner sets a block.
*Accept:* a block on a synthetic route forces the alternative; with no
alternative, an optional trip fails with a block reason, and an essential
trip crosses at full HP and SP with a ready recall and an override shown on
the dashboard, waiting without limit and alerting after 600 s, while a
starving food trip waits only for a ready recall; a block expires on time
and can be removed early; writes are refused off loopback or
cross-origin.
*Landed:* `route_blocks.py` holds the subjects, the planner's walls and the
dashboard's reads and writes; `NavigateTask` holds the essential-trip
classification and the care crossing. Behaviour is unchanged while no block
is set. Notes against the text above:
- **Subjects** are 4.2's: `map:{path}`, `exit:{source}:{x},{y}>{destination}`
  and `seam:{source}>{destination}`. A bare map path names the map. Each is
  checked against the content graph when it is set. An exit or seam block is
  one direction; the reverse edge is its own subject.
- **Storage.** `route_blocks` is 4.4's table, in her (server, account,
  character) namespace. Expired rows are deleted on the next read rather
  than by a timer; a block stops counting at its expiry whether or not its
  row is gone. The planner reads blocks through a per-client cache,
  refreshed every 60 s and at once after a dashboard write. A failed read
  keeps the last blocks read (a busy database never lifts one) and is
  retried every 5 s until one succeeds. Before the first successful read
  the planner knows no blocks; that gap lasts until the retry. Writes wait
  at most 0.25 s for the database and answer 503 when it is busy.
- **Writes** go through `POST /api/route-blocks` (`add` with a subject, whole
  seconds from 3,600 to 604,800 and an optional note; `remove` with a
  subject). Besides the loopback listener, the `Host` check and the `Origin`
  check every POST gets, the route accepts only `application/json`, as the
  operator assist does, so an HTML form cannot write one cross-site. It needs
  no approval key: 4.7 asks for the existing control endpoints' protections,
  and LEARNING 4.10.5's approval key belongs to feedback filing. Each write
  is a `route-block` or `route-unblock` decision.
- **Walls.** `NavigateTask._route_points` applies the walls tier by tier,
  strict and fallback alike, as `route_points(walls=...)`: a blocked map is
  never entered except as the destination, and a blocked exit or seam is
  never taken. A block never relaxes a hazard tier. When a tier finds no
  route behind the walls, its retries that relax no hazard (a fresh
  component cache, and the dense-tunnel retry of `_plan_avoiding`) run
  behind the walls first; only then is the same tier tried without them.
  If that succeeds, the block is the only obstacle. An essential trip then takes
  that route with care. Any other trip fails with
  `owner block: every route to ... crosses ...`, which no tier catches, so
  it is never sent through a relaxed hazard instead. Only a tier that fails
  without the walls too relaxes, as before. The route taken may cross more
  than one block; choosing the one that crosses the fewest waits for P6's
  costs. The level-18 farm return fallback (1.7) does not retry a block
  failure, and an analyzer spot behind a block is quarantined as
  unreachable, as before.
- **Estimates ignore blocks.** The map-level `route()`, the savebed search
  and shortlist, `town_safely_reachable`, #94's reachability verdicts and
  the quest catalog's direct `route_points` call do not read blocks. So a
  savebed whose walk crosses a block can still be chosen; the savebed move is
  essential and crosses it with care. Temple food and food resupply rank a
  destination reachable only across a block after every other.
- **Essential trips.** `NavigateTask.essential` names the kind: `food` (temple
  food, food resupply; essential only while `hungry` or starving), `cure`,
  `depletion`, `savebed`, `funding` (the cure-funding chest trip, and the
  recovery phase's bank, identify, sale and deposit errands), and, from the
  owner's P3 brief, the recovery phase's walk to her savebed (`home`).
  `mark_essential` also reaches the walks a task starts later, as
  `MorgeeanShipKeyTask` does. The recovery phase's recall shopping and
  ship key (`recall`) were essential until the owner decision of
  2026-11-22 (a working recall is never a blocker): recovery no longer
  shops for recall, and the farm circuit's recall shopping is an ordinary
  trip that never crosses a block.
- **The care crossing** (`require_care`) is decided before the first step,
  in `NavigateTask.tick`. She waits for full HP and SP and a ready recall
  only at a safe place: no creature that is not authored peaceful within 8
  tiles, and either her savebed or a map without hostile spawns. Combat text
  is not read for this: damage over time ("poison hit you", a damaging
  disease symptom) reads like a hit, and would keep a poisoned or diseased
  character from ever being safe. A fight, or an attacker she cannot see,
  holds the trip in its defence instead. Off her savebed on a map with hostile spawns she first
  walks to her savebed by a route that crosses no block
  (`essential-care-staging`), whatever else makes the place unsafe; with no
  such walk, or no savebed known, she waits where she stands. Resting at a
  safe place, HP or SP that has not risen above its peak for 60 s counts as
  full (`CARE_PLATEAU_SECONDS`), so a disease or poison that keeps it below
  the maximum cannot hold her forever; the override then says so. A
  hostile in view at a check, or a gap of more than 5 s between care checks
  (a fight holds the trip in its defence, which skips them), starts the
  plateau afresh, so a fight's damage and the regeneration after it never
  count as one. So does a fall of more than 15 % of the maximum below the
  plateau's peak (`CARE_PLATEAU_BAND`). That is what catches an attacker
  she cannot see: with no trail to back along, and no square that refused
  her step to back away from (`_step_from_refused`) or to send her cone at
  (`_cast_at_unseen`, at most six from one square, while her SP lasts), the defence's
  unseen-attacker retreat does not hold the trip, so the care checks go on
  while she is hit. Damage over time stays within the band (pneumonic
  plague, the worst in the content, takes 11 % a pulse) and does not
  restart the plateau; an attacker's damage below the band for a whole
  minute would pass for one. The wait
  pauses no safety: whatever keeps her alive on a trip runs as it does on
  any other, such as healing, eating, the low-health retreat and defence
  (`NavigateThenTask`), the recovery phase's emergency recall, Stop and the
  operator hold.
- **Recall.** She owns a recall when she carries what
  `FarmTask.emergency_recall_candidates` could fire once ready: the Word of
  Recall spell, or a paid, identified, uncursed rod or wand not known to be
  empty. Ready means that function returns it now (charge, SP, device
  retry). A recall spell costing more SP than her maximum could never be
  readied and does not count. Owning none, she crosses without one: the
  owner decision of 2026-11-22 (a working recall is never a blocker)
  supersedes the recall parts of the P3 brief and of the 2026-11-15 and
  2026-11-18 food-trip rules. The override then says `no working recall`
  (`hold-fire only` on a food trip), and the dashboard's food-crossing
  alert names a ready recall only when there was one
  (`care_status()["recall_ready"]`).
- **Waits.** `CARE_WAIT_SECONDS = 600`. An owner-block crossing
  (`CARE_OWNER_BLOCK`) waits without limit, records `essential-care-alert`
  and raises a critical `essential-care-wait` dashboard alert after 600 s,
  which replaces the stuck alert while it lasts. `CARE_BOUNDED`, for P6's
  budget and strict overrides, goes after 600 s and records
  `essential-care-timeout`; nothing uses it yet. A removed or expired block
  ends the wait at once. A trip other than a food trip does not wait, or
  walk home to wait, while she is hungry: it fails
  (`essential-care-yield`), and the food trip goes first; regenerating to
  full burns food (`player_do_some_living`), so waiting could otherwise
  starve her. Autoplay's handover can rebuild a trip: a running trip's new
  owner-block wait, for the same kind of trip and the same blocked
  subjects, within 300 s of the last one's tick, keeps its start and its
  alert (`CARE_WAIT_RESUME_SECONDS`), so the alert is neither postponed nor
  repeated. A crossing that clears forgets it; planning probes, such as
  the temple ranking's, neither read nor write it.
- **Food trips.** A food trip, hungry or starving (owner decisions of
  2026-11-15 and 2026-11-18), needs only a ready recall, if she owns one,
  without the safe place or a walk home, and holds fire; with none, it
  crosses with hold-fire only (2026-11-22). While she is starving
  (`starving_without_food`) a recall spell she lacks the SP for does not
  count as owned: at food 0 the server regenerates no SP, so she could
  never ready it. The crossing records `essential-care-starving` or, hungry,
  `essential-care-food`, alerted critically while it lasts and as a warning
  for an hour after.
- **Crossing.** The crossing records `essential-route-override`. Once under
  way she does not wait again on later replans. `NavigateThenTask` holds
  fire on every map, the destination included, while a crossed block is
  underfoot or still on her route. Each tick checks the remaining route, so
  hold-fire ends once she has crossed, without a replan. The cornered last
  resort still fights back, though not at a passer-by's hits, and a
  passer-by that blocks her way is fought ([COMBAT.md](../COMBAT.md),
  "Passers-by on the way").
- **Dashboard.** `/api/state` has a `route_blocks` field: the active blocks,
  the care crossings under way and the last 25 care decisions. The Tasks
  tab's **Owner blocks** section has the form (subject, 1 h to 7 d, note),
  the list with expiry and a remove control, and **Care crossings**. Each
  navigation entry in the task trace carries its `essential` kind and
  `care`. No metrics were added; 4.8's route metrics come with P5 and P6.

**P4. `feat(navigation)`: quest-gated and dialogue edges, behind a flag.**
Compile `<action teleport>` voyages and the recognised quest-gated portal
script. `NavigateTask` executes a dialogue edge with the existing dialogue
task. Flag `dialogue_edges`, default off; the owner turns it on after one
supervised voyage.
*Accept:* with the flag on, `world_4_85` to `world_0_70` plans through Sam
when Lost Memories is completed and not otherwise; the lake portal is
offered only with `portal_found`; the three `savebed` voyages are never in
a plan; with the flag off, routes are unchanged.
`LostMemoriesArrivalTask` stays in this PR.
*Landed:* `dialogue_edges.py` compiles the voyages and the quest gate, and
holds the flag's offer; `NavigateTask` takes a voyage with
`VoyageDialogTask`, a `DialogTask` that follows authored pages only.
`LostMemoriesArrivalTask` is unchanged. Notes against the text above:
- **Flag.** `ClientConfig.dialogue_edges` (`--dialogue-edges`,
  `ATRINIK_BOT_DIALOGUE_EDGES=1`), off by default. With it off the planner
  receives no offer, and plans are main's: a test plans the same trips on
  the graph and on a copy stripped of every P4 compilation, and a one-off
  comparison with main's code on 84 content trips matched exactly (16,814
  static edges either way).
- **Edge model.** `MapEdge` gains no fields. A voyage is a separate
  `Voyage` record (NPC, interface, pages, requirement, side effects) whose
  planner edge has `kind="dialogue"`, departs from the NPC's authored
  square and is labelled with the NPC's name. Voyages stay out of
  `node.edges`. `NavigateTask` passes the offer, tier by tier, walled or
  not, and so does #94's reachability (`_reachable_from`, cached per
  offer), so its verdicts follow the planner. The map-level estimates do
  not: `route()` and with it `routes_into_component`, the savebed search
  and shortlist, `town_safely_reachable` and the quest catalog's direct
  `route_points` call still plan on the static graph and treat the lake
  portal as an ordinary exit. With the flag on, an estimate can therefore
  miss a voyage (a savebed or town ranked unreachable that a trip could
  reach) or count the closed portal; the trip itself then plans with the
  offer and fails or detours as any plan does. This is a known gap, left
  while the flag stays off until a supervised voyage.
- **Voyages.** Seven compile, as 1.4 says: four ordinary and three with
  `savebed`, which are never offered. A voyage is the path from `hello` to
  a dialogue with `<action teleport>` through `<response destination>`
  links. Every dialogue on the path may hold only plain messages and
  links, and the last only messages, `<close/>` and the teleport; anything
  else (objects, quest actions, `enemy`, checks, code, inheritance, a
  formatted message, a response with another action or NPC, a teleport
  without `<close/>`) adds an `Unknown` atom, so no offered voyage starts
  or advances a quest, buys, sets an enemy or types text. `<check>` and
  `<ncheck>` also compile as `Unknown`, not as `Quest` atoms: no voyage
  path in the content has one. No voyage charges a fare, and a fare could
  only be taken by those elements, so there is no wallet check to make.
  Server dispatch the compiler does not
  model is `Unknown` too: an interface with anything but `<dialog>`
  children (`<precond>`, `<code>`, a direct `<and>`), a `regex` dialogue
  (whose matchers run before the named dialogue), two dialogues with one
  name, or another interface for the same NPC in the file with a direct
  `<and>` or `<or>`, which compiles to the module's `preconds()` and can
  pick another dialogue class. Two interfaces that compile to one dialogue
  class, two dialogues whose names differ only in case, and a path through
  a capitalised dialogue name (the server looks dialogues up by the
  lowercased link text) are `Unknown` too. Interfaces count by the module
  the server runs, as `plugin_python.c` picks it: for a `quest.xml`, the
  NPC's name normalised (spaces to `_`, only ASCII letters, digits and `_`,
  lowercased), so `npc="Sam Goodberry."` shares Sam's module; for any other
  file, its stem, so a named interface there that is not the stem is never
  run and compiles to nothing. Interface-level `<code>` in the module that
  does more than define methods of its class runs when the module loads
  and makes its voyages `Unknown`. A residual is accepted:
  `<precond>` and method-defining `<code>` in another interface run only
  when the server picks that interface's class, and dialogue-level code
  off the voyage's path only when that dialogue is called. Failing those
  closed would also close the Incuna Sam voyage, whose module defines a
  `dialog_hello` for Lost Memories' `speak_sam` part.
- **Interface state.** `state="completed"` on a quest's own interface is a
  `Quest(quest)` atom. Any other state, and a quest file's stateless
  interface (the server's fallback when no state matches), is `Unknown`.
  The Incuna Sam's `completed` voyage and The Journey's `savebed` one
  share one NPC square and arrival, so one planner edge. The offer maps
  each offered edge to exactly one voyage, whose pages are followed; two
  offered voyages on one edge would offer neither.
- **Quest atoms** carry the journal's names (`Quest(quest, part, uid)`),
  mapped from uids through each `quest.xml`: the journal the server sends
  shows names only, never uids. Part names are unique within each quest in
  the locked content, so a name names one part. `UnlockState.met` reads them
  against her journal; an unloaded journal meets none. The server lists a
  completed quest by its title only, so a part also counts as done once
  its quest is completed, unless some dialogue of that quest can fail the
  part. An access set alone never meets a `Quest` atom, so tile locks are
  unaffected.
- **Quest-gated exit.** Recognised only: `qm = QuestManager(activator,
  uid)` and one `if not qm.completed("part"):` whose body calls
  `SetReturnValue(1)`, with no other `SetReturnValue` or `TeleportTo` in
  the script. In the locked content only `lake_portal.py` matches, so the
  lake portal from `underground_city_0_1` (22,12) is offered only with
  Portal of Llwyfen's "A Strange Portal" done. Passing it shatters the
  amulet of Llwyfen, which has no other use; that is not modelled. The
  Nyhelobo suffix (1.1) is unchanged. LEARNING 4.5's `quest-gate` facts
  are not read: F8 offers them.
- **Quest list still to come.** A login clears `quests_loaded`, and every
  quest-gated exit is closed until the list arrives. Her client asks for it
  again every 5 seconds, and a farm walk without a route waits up to a minute
  for it (`farm-quest-list-hold`) before it is planned, so that no farm behind
  such an exit is set aside as unreachable.
- **No stranding.** A voyage is offered only when, from its arrival, a
  component route over the static graph and the other offered voyages
  reaches the map she boarded on or her savebed map. Dropping one voyage
  can strand another, so the check repeats until nothing changes. It
  ignores hazards and owner blocks. Without Lost Memories completed no way
  back from Incuna is known, so, unless her savebed is there, no voyage at
  all is offered. The offer is cached per access set, journal, savebed and
  refusals. For the locked content a recomputation takes 0.03 s to 0.15 s
  with Lost Memories completed, and up to about 1 s without it, when every
  voyage is dropped in turn.
- **Taking a voyage.** She walks to a square beside the NPC's authored
  square (the server finds an NPC by name within 3 squares), stops, says
  `hello` and checks every page against the authored one, only a page that
  arrived after what she last saw (the interface open before `hello` is
  never taken for the answer): its text (with
  `{activator.name}`-style fields as wildcards), every link in order, no
  text box and no objects. Only then is the authored link chosen. After the
  last link she must reach the arrival map within 8 s. A page that
  differs, a voyage that does not leave and one that lands elsewhere are
  refused (`navigation-voyage-refused`): plans leave the voyage out until
  her unlock state's fingerprint changes, and at most a day. P4 keeps
  refusals in memory; P5's `route_requirements` can persist them. An NPC
  that does not answer within 3 s (it wandered, or a fight), and a walk
  beside the NPC that has not moved her for 20 s or finds no square, only
  exclude the edge like a held exit (`navigation-voyage-failed`). Each voyage
  records `navigation-voyage` and `navigation-voyage-arrived`.
- **Route events (P5).** P5's hooks fire around a voyage as around any
  edge: `note_tick` at the top of every trip tick, so the voyage edge is
  the one she walks toward. Arriving within 2 squares of its arrival
  square records a traversal of its `talk:` subject (with the time from
  boarding, the dialogue included) and of the map she left, and a
  `passed` requirement for the `talk:` subject.
  `navigation-voyage-failed` (no answer, a stalled walk beside the NPC)
  is a `crossing_failed` event against the `talk:` subject, like a failed
  click. A refusal is not written as a `rejected` requirement: 4.3 asks
  for a server line as evidence, and a page that differs is not one. It
  stays the in-memory refusal described above. The learned-cost model
  does not read `talk:` subjects yet (P6).
- **Owner blocks.** A voyage's subject is
  `talk:{source}:{npc}>{destination}`, as in 4.2, checked against the
  compiled voyages. Blocking it, or the arrival map, walls it like an exit:
  an essential trip crosses it only with care.
- **Dashboard.** `/api/state` has a `dialogue_edges` field (slow poll): the
  flag, each compiled voyage with its requirement, side effects and status
  (offered, flag off, requirement not met, journal not loaded, refused, no
  known route back, never: moves her savebed), and each quest-gated exit,
  open or closed. The Routes tab shows it read-only under **Voyages**.

**P5. `feat(memory)`: record route events.** The `route_events`,
`route_traversals` and `route_requirements` tables, the recorders from 4.4,
per-signal caps, cold-start seeding from `decisions`, the `route_hazards`
migration, and #94's route deaths from before P5 migrated once; new deaths
come from the live recorder only. The dashboard lists learned subjects. The
planner is unchanged.
*Accept:* every signal has a test from a recorded decision sequence; a
locked database delays a death by at most the post-mortem timeout; no player
names in rows, and no rows for deaths to players; caps hold under a
synthetic flood of `blocked` rows without evicting deaths; a death present
in both `route_hazards` and `kit_failures` is migrated once; a new route
death while #94 is live is recorded once.
*Landed:* `route_events.py` holds the recorder (`RouteRecorder`, one per
client), the migration and the dashboard summary; `memory.py` holds the
three tables. The planner is unchanged. Notes against the text above:
- **Subjects** are P3's: `map:`, `exit:` and `seam:` from `route_blocks.py`,
  so P6 joins blocks and events on the same strings, plus
  `cell:{path}:{x//8},{y//8}`.
- **The trip under way.** `NavigateTask.tick` tells the recorder its map and
  the edge it walks toward (the first edge of its route leaving her map).
  A trip counts while its task is running and ticked within 120 s, on the
  map it last saw. `NavigateThenTask` keeps it fresh on each of its own
  ticks, so a fight, looting or a recovery hold that stops the navigation
  does not end it, and those ticks keep the first square she is seen on
  after a map change, which judges the crossing even when she has walked
  on before the navigation ticks again. Seen back on the trip's map (a
  chase across a seam and back), she forgets it. Once she stands on the destination map with no edge
  left, the trip has arrived: a death or recall there is the destination's
  (the farm's own review), not the route's. A death ends the trip's
  attribution on that map: nothing more there counts, and her respawn is
  no crossing. A recall or disengage does not end it: a recall is
  confirmed when it starts, so she can still be hit or die before it
  lands (or it fizzles), and all of that still counts. Its landing is told
  from a crossing by the arrival check below alone; the residual is a
  recall landing within 2 tiles of the arrival square of the edge she was
  walking toward, which counts as a crossing. Hits on a map she leaves
  without a crossing are dropped.
- **Signals.** Each comes from a recorded decision while a trip is under
  way, except damage and traversals, which the trip's ticks and her
  messages give:
  - `death`: the `death` decision, then its post-mortem. The map and the
    edge always; the cell only within 3 tiles of the planned local path,
    which is computed from her arrival square to the edge's departure (or
    the destination square) with her access set. A PvP-area defeat ("You
    have been defeated in combat!"), or a post-mortem attacker she has seen
    as a player in this process (`ObservationRecorder.player_names`, or in
    view, and not an authored creature name), records nothing.
  - `recall`: `emergency-recall` or `emergency-disengage`, at most once a
    minute (a disengage repeats while she flees), against the map and the
    cell near the path.
  - `damage`: "... hit you for N" lines from the server while she is on a
    transit map, minus hits from players, summed per cell where she stood
    and written when she leaves the map across her edge: HP lost over
    maximum HP (at most 10) against the map, and against each cell near the
    path. Hits on a map she then leaves by death or recall are left to that
    death or recall, and hits on the destination map are not transit.
    On a map whose header says `pvp 1` no damage counts: an unseen player
    or their spell can hit her under any name there.
  - `blocked`: `navigation-pack-exit-bypass` only, with the seconds the pack
    held the exit (the decision now says `held=Ns`). The other
    `_exclude_edge` callers are crossing failures.
  - `crossing_failed`: `navigation-seam-excluded`, `navigation-seam-retry`
    (a rejected departure) and the new `navigation-click-failed` decision,
    recorded where the click path finds no way to the edge (its ledger
    save waits at most 0.25 s).
  - `traversal`: arriving on the map her edge leads to, within 2 tiles of
    the exit's arrival square or of the border a seam crosses to. The edge
    and the map she crossed each get a count and, when her arrival on that
    map was seen, its seconds.
- **Traversals** have one more column than 4.4's sketch, `timed`, the
  number of crossings in `mean_seconds`, so seeded and untimed counts never
  pull the mean toward zero.
- **Requirement outcomes.** Each exit or seam crossed is `passed` for 30
  days with empty `inputs`: no P5 edge has an `Item` or `Quest` atom. A
  `rejected` outcome needs the refusing server line as evidence, and lasts
  24 h; matching a line to an edge's authored text waits for P4's and P10's
  edges, so nothing records one yet. Reads delete expired rows and the rows
  of edges whose non-empty `inputs` fingerprint changed; a row without one
  depends on no item or quest state and lasts until it expires.
- **Kit.** A danger row keeps only the survivability that #94's predicate
  compares (maximum health, armour class, protections, character level),
  from her current farm profile, or nothing when none is known. No names.
- **Writes.** Rows wait in memory and are written at most every 5 s, a death
  at once, each write waiting at most 0.25 s (`WRITE_TIMEOUT`,
  `DEATH_WRITE_TIMEOUT`, the post-mortem's `POST_MORTEM_SAVE_TIMEOUT`). A
  failed write keeps its rows (at most 500, deaths dropped last) and is
  retried after 5 s. Every hook catches its own errors. The caps and the
  7-day and 30-day limits are applied in each write. The death decision's
  own ledger save is unchanged (it waits SQLite's usual 10 s).
- **Migration.** It runs once, in the first write after she logs in, under a
  `metadata` marker. "Before P5's install" is before this process first
  loaded her: everything after that is the live recorder's, and a death
  whose write had not succeeded before a restart is migrated from
  `kit_failures` by the next process. #94's deaths count once each, however
  many spot records share them. A `route_hazards` entry learned after that
  load is a live death too, and is not migrated. Map visits in the decision
  ledger from before that load seed untimed `map:` traversal counts. The
  7-day age limit applies to migrated rows as to live ones.
- **Dashboard.** `/api/state` has a `route_learned` field and the Routes tab
  a read-only **Learned routes** section: the 25 subjects with the highest
  provisional cost (4.4's weights and half-lives, without the kit rule or
  traversal recovery, which are P6's), their signals, the last event and
  when the cost falls below half, re-read at most every 30 s, in a
  thread (`DashboardState.refresh_route_learned`, which `/api/state`
  awaits before it builds its answer), never on the event loop. Metrics:
  `route_events_total{signal}`, once per occurrence (a death with a map,
  an edge and a cell row counts one); the plan and learned-subject metrics of 4.8
  come with P6.

**P6. `feat(navigation)`: a cost model, budgets and shadow planning.** Travel
time and danger priors, aggregation, weighted `route_points`, errand
budgets, the essential-trip override (P3's classification and care), and
the shadow farm score. With the flag
off, the live plan and farm choice are today's. The new ones are computed
alongside and logged (`route-shadow-diverge`, `route-shadow-decline`) with
metrics.
*Accept:* the incident replay's shadow farm choice leaves the Underground
City spot after one death; strict trips are identical; the benchmark gate
in 4.5 passes.
*Landed:* `route_costs.py` holds the cost model, the priors, the plan
types and the farm score; `navigation.learned_route` and
`navigation.farm_shadow` plan with them; `route_shadow.py` runs them beside
the live plans. Notes against the text above:
- **Flag.** `ClientConfig.learned_route_costs` (`--learned-route-costs`,
  `ATRINIK_BOT_LEARNED_ROUTE_COSTS=1`), off by default. With it on, live
  plans use `learned_route`, budgets and the essential override, so P7 is
  the flip and its tests. Spot selection is never live here: P8 adds its
  own flag. With it off, `NavigateTask._plan` is unchanged and only hands
  its result to the shadow: a test plans content trips and the farm choice
  with and without the shadow running to completion, and a one-off
  comparison with main's code on 84 content trips (savebed to savebed,
  strict and fallback mixed) matched exactly.
- **Search.** `route_points` takes an `edge_cost` callback and becomes a
  generator (`route_points_iter`, `_expand_component_states`) that yields
  after each state; without a callback the result is today's. Costs are
  tenths of a second, at least one.
- **Travel time.** The prior is the Chebyshev distance from her first
  arrival on the source map to the departure, at 1 / speed seconds a tile
  (0.5 s unknown, clamped 0.1 to 2), plus 2 s a transition and 20 s a
  voyage. That is a lower bound on the walk, not `_segment_steps`: the
  exits' `local_path` is already run by the expansion, and a second one per
  edge would double it. An edge's measured mean (P5's timed traversals,
  the seconds on its source map before crossing it) replaces the prior
  with weight 0.5^(age / 24 h).
- **One death counts once.** P5 writes a death on the map, the edge and a
  cell. A visit to map M left by edge E costs M's learned danger plus E's
  own failures (blocked, crossing_failed); edge and cell deaths are not
  added again, so 4.5's arithmetic holds. Cells wait for P9. `talk:`
  subjects are costed like any edge: their failures and measured times.
- **Priors.** Over-level spawns 900 s plus 60 s a level beyond the margin
  (at most 1800 s); ranged or caster residents 900 s below level 18; an
  aggro pack of three or more on any map 300 s a member from the third (at
  most 1800 s, so `underground_city_0_0`'s pack of 8 is 1800 s, G4);
  `KNOWN_LETHAL_TRANSIT` 3600 s; at most 3600 s a map. λ is 2 for the
  safety objective, while depleted, without a ready recall, and on
  optional trips (every trip but a farm or essential one), else 1.
- **Kit and recovery.** `farm_analyzer.survivability_unchanged` is #94's
  predicate on the four fields a row keeps, and
  `CombatProfile.no_survivability_gain` now calls it. Each distinct kit
  text is parsed once per model. The model is re-read early after any
  write that changed something, traversals and recoveries included. Only
  her first model is read on the event loop: each re-read there is a
  `brief` job on the planner worker (`route_costs._refresh_on_worker`,
  one at a time, asked again after `MODEL_JOB_MAX_PENDING_SECONDS`), and
  the loop keeps the model it has until a later call collects the answer.
  A safe pass is a
  timed crossing with no damage or recall on that visit; it multiplies the
  map's and the edge's earlier recall, damage and blocked rows by 0.7, in
  a new `recovery` column of `route_events`. Deaths keep 1; cells never
  recover.
- **Budgets.** A budget compares learned danger only: content priors never
  decline a trip. Farm and strict trips and the walk home to wait for care
  have none; every other trip (errands and quest steps, which report as
  `errand`) has 1800 s. A death counts its full 1800 s against it until it
  is 6 h old (owner decision, 2026-11-19: `LearnedView.budget_maps`,
  `RouteCost.budget_learned`), so one recent death on the only route
  declines an errand and overrides an essential trip with care. Declined
  live trips record `route-declined` and fail, to be retried.
- **Planning probes** (a trip not started: the temple, food and recall
  vendor rankings, `town_safely_reachable`) have no side effects: no
  decision, no metric, no bounded care. They rank by the cheapest route
  even over its budget, with its threat fields set as for any route, so a
  learned hazard on it is passed over as before, and every ranking (temple,
  food, recall) puts an over-budget route after safe ones (`over_budget`);
  the trip they rank for decides when it runs. A food probe is food-kind. The town
  reach proxy carries her flag and learned model, so with the flag on its
  strict verdict uses learned danger of 900 s or more, as live strict trips
  do.
- **Care subjects.** A bounded override crosses every subject on its route
  with learned danger at the strict level (900 s), else every one with
  any, else (a strict override for content hazards alone) the route's maps
  in the strict avoid set or with a prior at the avoid level. Hold-fire
  for a bounded override includes the destination when it is one of them;
  an owner-blocked destination still is no crossing. A route both blocked
  and over budget waits as an owner block (no time limit) and keeps the
  bounded subjects (`CareCrossing.bounded`): hold-fire lasts until neither
  a crossed block nor a bounded subject is left here or ahead, and only
  the blocks' expiry ends its wait.
- **Strict.** The avoid set is today's with learned danger of 900 s or more
  in place of `route_hazards` (a test compares the sets); within it the
  search is weighted. An essential strict trip with no strict route takes
  the cheapest unrestricted route (`route-strict-override`); a budget
  override records `route-budget-override`. Both cross with
  `CARE_BOUNDED` care, so `essential-care-timeout` follows a 600 s wait.
  Owner blocks keep P3's rules inside `learned_route`.
- **Shadow.** A live plan of a running trip (never a planning probe or the
  walk home to wait for care) takes a snapshot of its inputs; the search
  is advanced by the task engine after each step for at most 20 ms, at
  least one state expansion. At most one trip and one farm comparison are
  in flight, a trip every 15 s at most and the same trip (kind, map,
  destination, live route) every 10 minutes; the farm score every 5
  minutes unless its inputs change, and never within 30 s. The jobs in
  flight take turns leading a step: the leader may use the whole 20 ms and
  always advances one expansion, the other only while time is left. A
  step so costs at most 20 ms plus one expansion of the leader (a state, a
  chokepoint reach or one spot's search), and each job leads every other
  step. The engine steps the shadow after every step, with or without a
  task, so rows are written while she idles, and once more at shutdown. A
  comparison still running after 3 minutes is dropped. Every hook catches
  its own errors. A whole-world search takes about 0.4 s, so a comparison
  completes over roughly 20 to 40 engine steps. A shadow without a route
  where the live plan has none either is an agreement. A zero-length trip
  (a live plan made with no edges, as she is already there, and a shadow
  route of no edges, planned or overridden rather than failed) is no
  comparison: it is neither logged nor stored, and the `route-shadow`
  report ignores such rows stored earlier (from a map to itself, no edges
  on either side, no live error, the shadow routed), printing only how
  many it ignored. A failed plan on either side is always compared. The snapshot copies the trip's goals
  and runtime exclusions.
- **Logs.** `route-shadow-diverge` (another route, a route where the live
  plan has none, another spot) and `route-shadow-decline` (declined, no
  route, blocked, an essential override, farming paused), each at most
  once an hour for the same trip and result. Every comparison, agreements
  included, is a row in the new `route_shadow` table (7 days, 10,000 rows)
  with both routes' maps, time, prior, learned danger, worst subjects, the
  first difference and what the shadow saves by part, trimmed field by
  field to stay valid JSON within 8,000 characters. The `route-shadow`
  command summarises it per trip kind, read-only, for the divergence
  report; the Routes tab's **Shadow routes** section shows the counts, the
  last farm comparison and the last 20 differences.
- **Farm score.** It scores the usable spots of `analyzer_farm_choice`
  without #94's block (quarantine and kit hazard as live, the top 25 of
  each ranking), from one weighted search from her savebed; chokepoints
  are found on that search's states for the 12 most dangerous learned maps,
  so it runs no extra whole-world search and never touches #94's shared
  reach cache or its rate limit. Its search weighs danger with λ as a farm
  trip's would. While she is depleted at the temple
  threshold it does not run. The care rule's wait is P8's; the shadow
  reports `care` from D ≥ 1800.
- **Incident replay.** On the locked content, from the `world_1_67_1` bed,
  with the Underground City circuit first and a Burnt Forest circuit at
  80 % of its rate: the Old Outpost death leaves the shadow on the
  Underground City; the first `underground_city_0_0` death moves it to the
  Burnt Forest (D 1800 against 0) while the live choice stays; a second
  death within 3.5 h pauses the circuit at its cap.
- **Metrics.** `route_plans_total{result,trip}` (shadow comparisons as
  `shadow_*`), `route_plan_cost_seconds{part}` (time, danger, learned,
  budget of the latest plan) and `route_learned_subjects`.
- **Benchmark gate.** `benchmark_pathfinding.py --world` times today's
  `route_points` and the weighted one, warm, on six content trips
  (incident, ship with and without the key, Burnt Forest, Brynknot to
  Strakewood; the Incuna trip has no route without Lost Memories). On
  2026-11-19: median ratio 0.989 (gate 1.5), from 0.91 to 1.15 per trip,
  about 390 to 460 ms a plan warm and 650 to 1140 ms cold.
- **Unchanged.** The Learned routes summary keeps its provisional cost;
  savebed ranking by route cost and the map-level estimates are P8's and
  later.

**P7. `feat(navigation)`: plan with learned costs.** Turn the flag on: live
plans use learned costs, errand budgets apply, and essential overrides take
effect. Farm trips plan with learned costs but have no budget, and spot
selection stays #94's, so no death counts twice (4.9).
*Gate:* 24 h of shadow play from P6, the divergence report on the PR, and
the owner's approval of this flip.
*Accept:* a repeated transit failure switches to the alternative in a
synthetic graph; a sole lethal route declines an optional trip; an essential
trip on the same route proceeds with care.

**P8. `feat(farm)`: route-aware spot and savebed selection.**
`analyzer_farm_choice` picks by score (4.5), and savebeds rank by route cost.
Behind its own flag; with it on, this replaces #94's
`route_death_blocked_maps`, and with it off #94 decides (4.9).
*Gate:* the same soak and divergence report as P7, for farm choices, and
the owner's approval of this flip.
*Accept:* the farm-selection unit tests in 4.10, including both caps, the
care rule and its bounded wait; the incident replay leaves
the Underground City spot after one death, live rather than in shadow;
savebed choice uses the ship; analyzer ranking untouched; no death is
counted by both rules.

**P9. `feat(navigation)`: in-map cell costs and exact arrival states.**
Learned cells feed `local_path` through `grid_search` costs. If P6's shadow
data shows the first-arrival approximation changes choices, states carry
arrival squares (4.5).
*Accept:* in a synthetic map, a path bends around a cell with two on-path
deaths while a cheaper path exists; off-path deaths do not bend it; the
benchmark gate holds.

**P10. `feat(navigation)`: probes and granted-force passages.** Probes of
`Unknown` edges within the owner's bounds, and compound one-way edges for
marker-granted forces (the drow passage).
*Accept:* a probe runs only at full HP and SP, on a low-danger approach, at
most 3 a day, and stops for the day at the first failure; a failure records
a `rejected` outcome for at most 24 h; the drow passage is offered only
with the drow key and in the open direction.

Unlock *acquisition*, such as getting the Underground City keys because they
open a safer route, is out of scope. It needs goal planning beyond routing.

## 6. Open questions for the owner

None remain. Settled on 2026-11-14 and 2026-11-15 and folded in above: the
exchange rate (30 min per death), no automatic walls, owner blocks with a 1 h
to 7 d expiry, bounded and safe-only probes, essential trips crossing blocks
with care, route cost as a playtester-only filter, no route danger from deaths
to players, the `savebed` voyages excluded from routing, the farm limits and
decay as proposed, a one-death budget for errands and quest steps,
owner-approved flag flips after a 24 h shadow soak and a divergence report,
the owner-approved starving exception (a starving food trip may cross an owner
block with only a ready recall plus hold-fire, recorded as
`essential-care-starving` and alerted on the dashboard), and the probe limits
(3 a day, 300 s ceiling), and, on 2026-11-19, that one recent death counts
in full against a trip's budget until it is older than its half-life, and,
on 2026-11-22, that a working recall is never a blocker: a ready recall is
required only when she owns one she could ready.

A separate learning-and-feedback design is coming in
`docs/LEARNING_AND_FEEDBACK.md` (doors and hints, books and facts, terrain
tactics, a feedback queue). It will feed unlock knowledge into P2 and P4.

## 7. Known uncertainties

- The static model reaches the Asteria-side gangway without passing
  Morg'eean's gate. This was not checked live.
- The static graph finds no route from Brynknot to the `world_2_69` (0,6)
  islet. `world_3_66_-2`, the only way into the sewers `lab`, and the other
  `world_*_-2` deep sewers were unreachable because diagonal seam crossings
  were not modelled (1.6). Since that fix they are reached, but only through
  the locked door on `world_2_68_-1` (0,7) (`celestial_gate1_locked`,
  `slaying brynknot_maze_key`): the hole down at `world_1_68_-1` (23,5) lies
  behind it. The oty spawned at `world_2_68_-1` (0,9) and the oty captain
  at `world_1_68_-1` (23,8), both on the near side, carry the key; without
  it the deep sewers stay closed to her.
- Whether the client receives the contents of closed containers, such as the
  key ring, was not verified.
- Why her deaths cluster in `underground_city_0_0`'s north-east was not
  established. They are off the stairs-to-seam route, so flight or pursuit
  is likely, and the post-mortems show disengage and retreat steps.
- The weights in 4.4, the transit priors and the farm score constants
  (horizon and both caps) are starting points. The replay and the shadow
  soak calibrate them.
- 1.9 and 4.9 follow #94 as merged (`c97661b`).
- `atrinik/tools` #34 shipped in v3.10.0, which the lock carries since
  https://github.com/atrinik/playtester/pull/100, so `D(spot)` uses no
  content priors.
- Whether `underground_city_0_0` is a chokepoint by #94's test was reasoned
  from the static graph, not computed with #94's code.
