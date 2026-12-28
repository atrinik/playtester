# Combat: one-on-one pulls, then storm farming

This note describes how the bot fights aggressive residents today, why it
changed, and what comes next. It covers the farm loop in `tasks.py`
(`FarmTask`) and the pull squares that `navigation.py`
(`FarmCircuitTask._new_child`) computes for it.

## The problem

Sera (character level 28, slash weapons 28, Wizardry 10) trains Wizardry with
magic bullet (see "Spell-only Wizardry training" below). In a live session she
died 7 times in 40 minutes,
each time to an orc pack of 2-3 attackers, archers included, while at full
stats. One orc at a time is easy for her; two or three are not.

The old code let packs in through several gaps:

- `ranged_pull` and the Wizardry target filter refused a target only when
  another hostile stood within 2 tiles of it. Orcs detect from about 4 tiles,
  so a neighbour 3-4 tiles away joined the fight.
- Pull squares were checked for clearance only against the spawns the leg
  targets, not against the other residents of the map.
- After a pull she held a 2-4 tile gap for at most 2.5 s, then walked toward
  the target, often into the rest of its pack.

## One-on-one mode (implemented)

### Lone-pull predicate

`FarmTask._lone_target(client, candidate, fight_square)` decides whether a
candidate may be pulled, by spell or bow. It is lone when no other visible
hostile has either of these inside its own detection radius:

- the candidate's position;
- the square she fights from (her pull or anchor square).

A monster's detection radius comes from `aggressive_detection_ranges`, which
the circuit fills from the authored `aggro_radius` of every aggressive
resident on the map; unknown monsters default to 4. A neighbour whose name
marks it as a ranged attacker (see below) counts with a radius of at least 6.
Authored-peaceful creatures are ignored, since they never join a fight.
`ranged_pull` and the single-target Wizardry filter both use this one
predicate. The Wizardry filter still keeps a monster that is beside her or
already coming at her (an active threat), so she never ignores an attacker.

### Clear pull square as the kite anchor

`_new_child` searches the perimeter of each target spawn's `aggro_radius` for
a pull square. Clearance is now measured against every aggressive resident
of the map. Residents whose names contain "archer", "bowman", "slinger" or
"mage" (`RANGED_RESIDENT_MARKERS`) are given a radius of at least 6, because
they shoot from outside their detection range. The chosen squares are passed
to `FarmTask` as `pull_squares`. A spawn with no clear square is pulled
[in turn](#pulling-a-row-in-turn-owner-decision-2026-12-22), or by a fielded
cone caster together with its neighbours
([storm pull planner](#storm-pull-planner-2026-12-06)); else it is skipped.

When she pulls, the farm records an anchor. It is the pull square of the
target spawn nearest the target, provided that spawn is within 6 tiles of
the target and its pull square within 7 tiles of her. Both distances are
Chebyshev, with no path check, and apply only on the farm map itself.
Otherwise the anchor is the square she stands on. After the pull,
`melee_kite` prefers steps toward the anchor among steps that keep at least
4 tiles from every other hostile; separation still wins over the anchor.
`low_health_retreat` is unchanged except that, for the engaged target's
anchor, it prefers the step toward it when two steps are otherwise equal.

### Wait, then approach only if alone

After a pull she holds at or near the anchor for up to `PULL_WAIT_SECONDS`
(8 s). She steps back toward the anchor if she is off it, and never takes a
step that brings her closer to the target.

- If the target comes within 2 tiles, she fights it normally.
- If it has not come after 8 s, she approaches it only if it is still lone,
  measured at its current position.
- Otherwise she sets it aside for `PULL_SET_ASIDE_SECONDS` (120 s) and picks
  another target. A set-aside only hides the monster from target choice and
  pull candidates. It still counts as a threat throughout. The set-aside
  ends only when it expires or the monster arrives within 2 tiles of her,
  where a melee attacker must be. Standing within its detection radius of
  her does not end it, and while it stands near her its packmates do not
  become targets.

The old 2.5 s fallback that walked toward the target no longer applies to a
pulled target.

The pull mode does not use combat-text attribution. Combat text names an
attacker only by species, so a packmate's arrow ("orc archer hit you") or a
stale line from an orc killed earlier would look like the pulled orc
attacking. So:

- the wait ends only on arrival or the 8 s timeout;
- the set-aside ends only on expiry or arrival;
- a hit while she has no engagement commits her to the nearest threat that
  is neither set aside nor inside a set-aside monster's reach (its detection
  radius, at least 6 for a ranged monster, measured from that monster);
- if no such threat remains but a set-aside monster is visible, she does not
  commit. Healing comes first; otherwise she retreats with
  `low_health_retreat`, which steps away from the visible threats. On a
  neutral farm that retreat counts only monsters matching a named attacker,
  so when it finds none she falls back to the unseen-contact retreat. Its
  pursued-stand rule can still make her fight a packmate that stays
  adjacent through several retreat steps. With no threats in view at all,
  the existing unseen-contact retreat applies.

A ranged pulled target that shoots her therefore waits out the 8 s, and a
set-aside ranged monster is not fought until it closes to 2 tiles or its
120 s set-aside expires. The safety policy (healing and the flee threshold)
and the retreats still react to its damage.

Accepted limit: while she is unengaged, a monster standing within a
set-aside monster's reach is not fought back, unless it comes adjacent and
the pursued-stand rule fires, until the set-aside expires.

### Analyzer ranking (already shipped)

Pull request https://github.com/atrinik/playtester/pull/77 ranks
Wizardry-to-15 spots by running the farm analyzer at the trained skill's
level with `--max-aggro-pack 1`, so the circuit only picks spots where a lone
pull is possible. Otherwise her single-target kit ranks with
`--max-aggro-pack 2` ([Safer spot choice](#safer-spot-choice-2026-11-23)).

## Spell-only Wizardry training

The server splits kill XP between every skill that damaged the monster, in
proportion to each skill's share of the damage (`award_kill_exp` in
`server/src/server/attack.c`). Each skill's share is of its own capped kill
XP: at Wizardry 10 that cap is 10,000 per kill, reached by almost any monster
of level 10 or higher. The old finisher, where the sword brought a target
down and a spell landed the last hit, therefore fed Slash and left Wizardry
nearly unchanged. Live, Wizardry XP did not move for hours.

- **Every hit is the spell.** While Wizardry trains, `training_finisher`
  casts from the first hit. It has no hand-off window and no per-target cast
  limit, and auto-melee stays off. Safety heals first (on a neutral farm,
  the isolated kite heals only at its flee threshold, as before); after that
  it casts down to the flee threshold.
- **Out of mana, she waits.** When the next cast would dip into the
  healing reserve, she keeps her distance with combat off until mana
  regenerates, rather than let a melee finish hand Slash its share.
- **Never melee a training target.** Whenever the spell cannot be cast
  (hurt below the heal threshold, line blocked), the farm loop keeps her
  distance with combat off; safety and retreat handle her health. A fielded
  caster is the exception below: out of mana, or with no shot at a target
  within 2 tiles for 10 s, she fights it with her weapon by the ordinary
  rules. Pulls use
  the spell, never a launcher. On the farm's map, travel defence casts at a
  threat within reach after safety, or keeps its distance. A retreat step no
  longer swings at the engaged target. Melee remains only as survival: the
  cornered-retreat breakout, the pursued stand when she cannot cast (see
  "Caster kiting" below), travel defence against an
  adjacent attacker she cannot cast at or step away from, and transit maps'
  last-resort fight when cornered. Accepted limit: that travel-defence
  check reads any recent hit, so an unseen or distant attacker can make her
  fight an adjacent training creature that is not the one hitting her, and
  a kite refused only because the creature's health is not reported yet
  counts as cornered.
- **Pulls wait for a full bar.** Unengaged, with no creature coming at her
  and not under attack, she rests until her mana is full before the next
  pull (`training-rest`), unless she has no food (mana regenerates only
  with food). The circuit's dwell and empty-sweep switches wait out a fresh
  rest, so she does not set off with a partial bar; service detours still
  may. Resting out of combat also ramps her
  regeneration up: with Meditation, the server multiplies it by
  1 + seconds since combat / 10, up to tenfold (`player_do_some_living`).
  Only hits and offensive casts restart that clock.
- **A bar that cannot cast trains the weapon.** Spell-only training needs
  max mana to cover one cast beyond the healing reserve.
- **The analyzer ranks spell kills.** The profile sent for Wizardry training
  is the caster model: the mean raw damage of her recent spell hits, taken
  from her own hit text within 3 s of one of her recent casts of the
  planned spell ("You hit X for N (P)
  with ..." gives raw damage N - P; one line per hit, so a Firestorm cast
  that burns a monster three times gives three lines); her measured cast
  cadence (the median gap between consecutive casts of the spell, 0.5 to
  2.25 s, with no other cast or apply between them, in
  `FarmAnalyzer.gaps_by_spell`; the server's 1.125 s until measured);
  the spell's mana cost; `regen_sp` (the client shows it per second); her
  max mana and the three-heal reserve; her mana crystal's capacity;
  `regen_hp`; her heal spell; and `--meditation` when she has that skill.
  An analyzer with the server spell model (after v3.11.0; the
  locked analyzer has it) gets the spell itself and counts the hits a cast
  lands by ring; an older one gets the mean hit per cast and the bar beyond the reserve (README, "Farming
  analyzer"). Magic bullet deals weapon magic, which the locked
  analyzer cannot model, so it is passed as magic: understated only against
  the few monsters that resist magic. No monster archetype resists weapon
  magic. Until a cast has been observed, the weapon stands in.

For example, with her live mana (8 SP per cast, 0.3 SP/s, 50 SP usable) and an
assumed 14 damage per cast, the analyzer ranks level 10-11 spots first, at
about 145,000 XP/hour. Mana is the bottleneck: most of each clear is spent resting.
Raising mana regeneration (gear, Meditation) or capacity is what speeds
training up; see "Mana economy" below.

## Mana economy

### Caster gear scoring

While she trains Wizardry, both the farm's `maintain_inventory` and the shop
buyer score gear as a caster (`InventoryPolicy.caster_stats`). The farm
decides this as before. The shop sweep asks the circuit, which applies the
same rule: the build trains Wizardry and the skill is below its milestone.
Otherwise scoring is unchanged and every "+N" counts the same.

A caster bonus is worth only what it adds at her current stats, using the
server's formulas:

- **Mana regeneration.** The server regenerates mana in proportion to
  `gen_sp × 60 + maxsp + 10`. `gen_sp` starts at 1 and each worn non-weapon
  adds its regeneration. Item names show it as `(mana reg.+0.4)` per point,
  but only on untitled rings, amulets and trinkets: a titled item such as
  the Blue Crystal Talisman of Incuna hides its point. So `gen_sp` is read
  back from her `regen_sp` stat, which the server sends as
  `(gen_sp × 60 + maxsp + 10) / 15` tenths before Meditation (at the default
  8 ticks a second); names are only the fallback. A point's worth depends on
  what she already wears: with `gen_sp` 2 and 74 max mana it is +29%.
- **Pow.** Spell damage is multiplied by `1 + spell_dam_bonus[Pow]`, which is
  flat for 11-15: Pow 13 to 14 adds nothing, and 15 to 16 adds 15%. Pow also
  adds `sp_bonus[Pow] / 2.5` of base max mana.
- **Int.** Int adds `sp_bonus[Int]` of base max mana (also flat for 11-15)
  and no damage. Its value is capped at what the same change to Pow at the
  same stat value would give, so Int never outweighs Pow.
- **Max mana** (`(mana+N)`). Worth its share of her max mana, plus the
  regeneration it adds through `maxsp`.
- **Base max mana**, which Int and Pow scale, is the player archetype's 4
  times Wizardry level + 3 (64 at Wizardry 13), not derived from her total,
  which hidden item mana inflates.

A percent of regeneration counts as much as a percent of spell damage (8
points), because mana bounds her kill rate. A percent of max mana counts 2.
So one regeneration point (about 235 at `gen_sp` 2) outscores any single
stat. A worn item is valued against her stats without it, so a worn Pow+1
ring that lifts her from 12 to 13 is worth nothing next to a candidate that
would. Weapons add no max mana or regeneration on the server, so on a
weapon those count for nothing. Shop stock whose ground name lacks the
bonuses is valued from its examine text, and is never also counted at the
generic 40 per stat.

Protections count 8 per percent everywhere: through the name's generic
"+N", and in the shop examine score when the ground name lacks them. A
caster upgrade takes off a protection item only when it wins clearly, by
the protection's worth once more: one regeneration point does not displace
her "slow +14%" ring, two do. Melee scoring has no such margin. On
`GearScorer`'s effective scale (README, "Equipment") that worth is the
item's protections scaled by its condition, as the server counts them.

With both ring slots full, the server keeps whichever worn ring comes first
in inventory order and takes off the other, which may be the better one.
So a ring upgrade first takes off the weakest worn ring explicitly, then
puts the new one on.

### Greyton's ring stock

From level 30, the upgrade sweep also visits Greyton's general store
(`world_9_67`). Its stock includes a difficulty-50 `random_talisman` square
(14,8), which rolls a ring 60% of the time and an amulet 40%. Random rings
can roll Pow, Int or mana regeneration. The road from Aris
passes level 28-29 orc spawns, hence the level gate. Greyton comes last in
the sweep, so a saved cursor from an earlier sweep keeps its meaning. The
sweep policy version moved to 8, so characters at level 18 and above sweep
again.

### Gandyld's mana crystal

A power crystal (`types/power_crystal.c`) does one of two things when
applied, and nothing otherwise:

- at full mana it stores `min(space, sp / 2)`;
- below full mana it gives back `min(missing, stored)`.

`ManaCrystal` examines the crystal once to learn its capacity and a rough
charge ("It has capacity of 100 and is half full."). After that, the mana
change each apply causes keeps the stored amount up to date. An apply that
changes nothing proves the crystal full (when banking) or empty (when
drawing).

- **Banking.** During spell-only training she rests with no threats near.
  On a full bar, with food and room in the crystal, she applies it to bank
  half her mana (`mana-crystal-bank`). The rest then refills the bar, and
  she banks again until the crystal is full. Only then does she pull.
- **Drawing.** In a spell-only fight, when the next cast would dip into the
  healing reserve, she applies the crystal if it holds mana
  (`mana-crystal-draw`). She never applies an empty crystal, a full one at
  full mana, or one while a cast is still affordable. The mana a draw
  starts from is net of casts sent but not yet acknowledged, so a cast's
  cost landing after the apply is not read as an empty crystal.
- **Charge for other code.** `ManaCrystal.known_charge(client)` and
  `has_charge(client)` tell whether the crystal holds mana. Code that counts
  on a mana restorer should use them rather than the crystal's presence.

Getting the crystal and upgrading it is an ordinary quest
([docs/AUTOPLAY.md](docs/AUTOPLAY.md)); autoplay has no path of its own for
it. What is particular to it:

- **The pool steps go by capacity.** Gandyld's crystals share one name, so
  each pool step names the capacity its crystal must hold
  (`PartPolicy.capacity`: 100, then 200) and `CatalogQuestTask._crystal_ready`
  examines hers. One she cannot read fails the step and never goes into the
  pool: it might be the finished one.
- **A lost crystal needs no search.** The pool's script creates the enhanced
  crystal whether or not she carries the old one.
- **The second pool** is in a vault behind a locked door. She fetches the key
  that opens a way in first (docs/AUTOPLAY.md, "Keys for locked quest doors").

### Quest kills

How a quest's kill step fights. Galann's Revenge (Torathog, a stone giant in
the Old Outpost) taught most of it:

- **Watch item (resolved 2026-12-11).** `old_outpost_0202` holds lava
  golems (level 16, immune to fire, 80% fire attack) and the route runs
  past them, while she has no fire protection. Firestorm does not hurt
  them: storm groups leave them out, and cones that do no damage mark
  them immune for a while (`CONE_FUTILE_LIMIT`). Live on 2026-12-11
  Sera (level 54) circled them, kiting with her spell, and never went
  on to Torathog. Now they, and the map's stone giant guards and
  captains, are passers-by (below, "Passers-by on the way"), a pack of
  golems included: left alone unless one blocks her way or keeps
  hitting her for a minute, which she fights with her sword.
- **The kill fights with her fielded build.** Live, on 2026-12-07, Sera
  (level 43, fielding the Wizardry cone build) met Torathog's stone
  giant guards with her sword at full mana: the kill step
  (`QuestKillTask`) was built bare, with no build and none of the
  map's resident data, and walked onto his spawn. Autoplay now passes
  the build she fields (`client.active_build`, left by the circuit it
  replaces) to the quest step. A quest kill step, and a quest farm step
  with no item, under a caster build whose spell she can cast fights
  as the farm circuit's farm does: spells only, the build's gear
  style, and the map's resident spawn data from the same
  `navigation.farm_spawn_plan` (pull squares, storm groups, the radii
  the patrol keeps out of, the residents the retreat avoids). A patrol
  point on a spawn is led by that spawn's clear pull square or, for a
  cone caster, its storm group square: for Torathog, who has no clear
  square, a Firestorm group square that wakes him with one stone giant
  captain. The spawn point itself never follows: walking onto it would
  wake what the square avoids. A storm square she passes (short of
  mana, a kind out of her league) holds her until it clears, for at
  most 10 minutes with no progress (below) and within the trip's time
  cap. He stays the priority target. Under melee or the bow build, or
  with no castable spell, the step is as before, and the quest leg's
  safety margins are unchanged.
- **A hunt ends with its part.** Live, on 2026-12-23, she handed in a
  boss's letter and set out for another, most likely before her copy of the
  journal had caught up. The boss drops it only while the part is open, so she killed
  him again and again for 83 minutes, until the trip's cap. While she walks
  to or hunts for a quest part (item or kill), she now asks for the journal
  every 5 seconds, and once it says the part or the quest is over the trip
  ends (`CatalogQuestTask._hunt_over`, decision `quest-hunt-over`), after
  any fight; a kill step she has arrived at ends by itself, at once.
  Autoplay then chooses again.
- **An idle kill step fails.** Live, on 2026-12-18, the kill step stood
  silent for 46 minutes (see "Patrol steps that do not land") until
  the errand's ~70-minute cap failed it. Every quest kill step
  (`QuestKillTask`: autoplay's, all formal quests', the CLI's) now
  fails after `QUEST_KILL_IDLE_SECONDS` (10 minutes) with no progress:
  the quest counter rising, a move of hers, a fight, a rest, or the
  target in view (`QuestKillTask.idle`; "kill step idle 10 min: no
  progress toward Torathog"). A gap of over 30 s between its ticks (a
  reconnect, a trip away that ends on the same square) counts as
  progress. A target she sees but never fights keeps the step alive;
  a trip's time cap bounds that. The trip fails with the step and waits
  as any failed trip does (docs/AUTOPLAY.md).

## Caster kiting (implemented)

Live, the circuit made about 724,000 XP/hour against the analyzer's 2.0
million. Most decisions were retreats, pack splits and two-to-three-tile
melee-kite gaps. Pursued stands swung the sword at full health, so slash hits
landed inside Wizardry kills. And 9 of 10 recent deaths were packs on the
charred treant maps (`world_15_74` to `world_17_74`) and the Strakewood
underground city orcs.

### Aimed bullets, not eight lines

A bolt or bullet is aimed at the selected target when it is launched:
`fire_bolt` and `fire_arch_from_position` (`server/src/server/spell_util.c`)
pass the player's target to `projectile3d_launch`, which turns the heading
straight at it. It then flies in a straight line (only magic missile homes),
about 12 tiles for magic bullet, and stops at walls. Whatever damage a
creature does not absorb flies on into the next creature in its path
(`common_object_projectile_hit`): after a kill, but also after a block or a
hit reduced by protection. So the eight FIRE lines matter only for the
direction byte sent, the nearest one; what she needs is a clear path.

- `aimed_projectile_spell` names the aimed spells (magic bullet, magic
  missile, cause light wounds, the bolts, lightning, meteor, asteroid).
  Swarms keep exact lines. Cones are aimed at the selected target too
  (`cast_cone`); a fielded caster casts hers by
  [the cone rules](#firestorm-pack-tactics-2026-12-06), and only a farm
  that does not field the build still keeps exact lines for them.
- `ray_cells` ports the server's planar projectile advance
  (`types/common/projectile3d.c`), cell for cell: the heading's larger axis
  moves one tile per step, and a crossing through a corner touches all three
  cells around it (`boundary_event`).
- `bullet_ray_clear` checks every cell the flight crosses before the target
  cell: an authored wall or door, or another creature, blocks it. On a
  neutral farm the cells beyond the target count too, since leftover damage
  would wake a bystander.
- `aimed_fire_direction` gives the direction to send, or None when there is
  no clear shot. The finisher, spell pulls, pursuit casts and `caster_kite`
  use it; pack casts check the same ray through `pack_line`.
- **Casts that do nothing.** Terrain data can miss a wall, and some creatures
  shrug the bullet off. When a finisher cast's feedback times out with no
  target-HP drop and no "You hit" line, it counts against that line (target,
  her square). After `FUTILE_CAST_LIMIT` (2) such casts the line is futile:
  `aimed_fire_direction` refuses it, so she steps to another square.

### Range 4 to 8

While Wizardry trains, `caster_kite` holds the target 4 to 8 tiles away
(`CASTER_MIN_RANGE`, `CASTER_MAX_RANGE`): out of melee, in view, and inside
the bullet's flight. A fielded cone caster holds it 2 to 4 tiles away
instead ([Firestorm pack tactics](#firestorm-pack-tactics-2026-12-06)).

- She casts whenever the spell is ready and the shot is clear, from wherever
  she stands, the pull square included.
- Between casts (action timer, waiting for HP feedback, out of mana) she
  steps back from a target closer than 4 tiles, preferring squares with a
  clear shot.
- At range with no clear shot she steps to a square that has one, preferring
  one no closer to the target, never inside 4 or beyond 8. This replaces the
  old walk toward the target (`move_to_view`).
- After `CASTER_STALL_SECONDS` (10 s) without a shot she sets the target
  aside with the pull set-aside: hidden from target choice, still a threat,
  and released as soon as it comes within 2 tiles.
- A target within 2 tiles cannot be set aside that way: it would be released
  at once. After the same 10 s without a shot, a fielded caster wielding a
  weapon fights it with the weapon by the ordinary melee rules for the rest
  of that engagement (`no_shot_melee`, recorded as `caster-no-shot-melee`),
  as she does out of mana. The engagement over (released, abandoned, killed,
  or another creature engaged), the same creature is cast at again. Without
  a weapon, or in spell-only training outside a fielded build, she holds as
  before. Against a target she can neither shoot nor reach, with a weapon,
  she stays latched and stands there with combat on; the farm's and trip's
  own time limits end that, as they did before. Any cast restarts the
  10 s no-shot clock. Live on 2026-12-10 she stood two tiles from a quest's
  stone giant in an open room for 65 minutes, her cone blocked and combat
  off, until the quest trip's time limit.
- Steps respect the authored walkability, steps already found blocked, and
  occupied tiles. Separation from other hostiles wins, then a clear shot,
  then range, then the pull anchor.

`melee_kite` still serves weapon fights and the old hybrid handoff.

### Pursuit

An attacker still adjacent after one retreat step (`PURSUIT_CAST_STEPS`)
gets the spell: she casts at the most wounded adjacent attacker she has a
clear shot at, with combat off (`pursued-cast`), then keeps retreating until
the next cast is ready. She casts only above the flee threshold the farm uses
for the threats within 4 tiles (55%, or 80% for two, 94% for three or more)
and only when she can afford the cast. Otherwise the melee pursued stand
(three steps, the breakout latch) applies as before; a fielded cone caster's
stand casts the cone instead
([Firestorm pack tactics](#firestorm-pack-tactics-2026-12-06)). Pursuit and
pack casts start the finisher's cooldown, so it does not cast again straight
away.

### Packs

With two or more active threats within 4 tiles, and health above the pack
flee threshold (80% for two, 94% for three or more), `pack_cast` casts
instead of retreating:

- first choice, a shot whose ray passes through two or more pack members,
  aimed at the most wounded front one, so what it does not absorb carries on
  into the next;
- otherwise the most wounded pack member with a clear shot, but only while
  none is within 2 tiles.

Between casts, or when neither applies, the existing pack-split retreat
steps away and keeps her distance. A fielded cone caster casts at packs by
[the cone rules](#firestorm-pack-tactics-2026-12-06) instead.

### Safety

- **Recall-wand charges.** The client sees a wand's charges only in its
  examine text ("It has N charges left.", `types/player.c`). On a quiet farm
  tick she examines each identified recall wand of unknown charge. After she
  fires one, its count is forgotten and read again, since a fire can fizzle
  without spending a charge. "The wand says poof." (`types/wand.c`) after a
  fire marks it empty, and the same emergency tries the next recall source
  at once. An empty wand is no longer an emergency candidate, and recall
  shopping treats it as no device. When the last recall source is known
  empty, the recall shop check is reset so a replacement is bought, once
  she can afford it, without waiting out its daily interval. A scroll of
  recharge refills one
  ([heals and pulls](#heals-and-pulls-2026-11-25)). She farms on without
  a working recall
  ([owner decision, 2026-11-22](#a-working-recall-is-never-a-blocker-owner-decision-2026-11-22)).
- **Hazardous for her kit.** Each farm failure review now stores the
  analyzer's combat profile she failed with. A spot with three pack or
  out-damaged failures, or approach deaths, in 24 hours (`KIT_HAZARD_FAILURES`), each with the
  survivability as hers now or better, is hazardous for her kit. The test
  (`CombatProfile.no_survivability_gain`) is one-sided: a failure stops
  counting only once she has genuinely improved on it, with maximum health
  more than 10% up, armour class more than 2 up, total protections more
  than 5 up or character level more than 2 up, and none of them down by
  more than that. Weaker or equal, it still
  counts: live, depletion dropped Sera's maximum health from 322 to 244,
  and a symmetric test had stopped counting the deaths she had at full
  strength. Skill level and mana move constantly while she trains and are
  ignored. The circuit leaves such a spot at once (`farm-kit-hazard`), and
  `analyzer_farm_choice` skips it until her survivability improves. If every
  usable spot is hazardous, she farms the least dangerous one rather than
  idle. No map names are listed; maps qualify by their record. Live, the
  treant maps had eight such deaths in 90 minutes, `world_16_74` alone five;
  the underground city had two, so it qualifies on a third.
  An emergency recall on the way counts for the farm she was going to only
  where her way leads: in an area she can go around from her savebed, it
  counts for that area's farms instead (`failure_elsewhere`), and the next
  farm learns nothing from it. Live, on 2026-12-28, a recall while she left
  one farm shut the next, her best, for a day. Deaths still count for the
  farm she was going to. After a restart she also waits up to five minutes
  for the first ranking's safety ratings before she picks a farm
  (`awaiting-farm-ratings`).
  The hazard is judged per area, not per circuit: the analyzer ranks
  several overlapping circuits for one area (two for the underground city,
  three for the burnt forest), and live she moved to a sibling circuit after
  each one was marked, dying about three times an hour. A candidate spot
  counts the failures of every adaptation record whose spot shares a map
  or a bounded area with it (each record keeps its spot's maps and areas;
  see [Learning from deaths](#learning-from-deaths-2026-11-25)), plus its
  own record's. A
  death on the way to a spot (`route`) counts for that spot too, not for
  spots on the road map; so does an emergency recall on the way with three
  or more attackers at once (`ROUTE_PACK_ATTACKERS`), and no other recall
  on the way (see [Safer spot choice](#safer-spot-choice-2026-11-23)).
  Live, 22 such approach failures at the underground city had not counted. Records
  saved before maps were kept count for their own spot, and a single-map
  spot's also for spots sharing that map.
- **Route deaths mark the map she died on.** A death on the way to a spot
  also keeps the transit map and the damage taken on it. For six hours
  (`ROUTE_DEATH_HAZARD_SECONDS`, as long as navigation penalises that map),
  `route_death_blocked_maps` blocks that map and every map that she can
  reach from her savebed only through it. `analyzer_farm_choice` then skips
  any spot with a leg on a blocked map, whichever spot she was heading to,
  and the hazard and depletion fallbacks skip it too. Reach comes from the
  planner's own walkable-component expansion (`WorldGraph.reachable_maps`),
  judged from the savebed, where every death returns her. Without a known
  savebed, it is judged from where she stands, keyed by her component. The
  coarse map graph is not enough: it reaches the underground city's
  circuits around the entrance through seams she cannot walk.
  - A route emergency recall counts like a death when that map hurt her
    (`map_damage` above 0); toward kit hazards it counts only with three
    or more attackers at once.
    Live, on 2026-11-16, three recalls on the underground city entrance
    taught only a route cost, and then she died there.
  - Exceptions: a recall or death on a map that did not hurt her, a
    death with a kit she has since improved on, a death on her savebed
    map, and a death on a chokepoint block nothing. A chokepoint is a map
    cutting off more than half of what she reaches from the savebed
    (`ROUTE_DEATH_CHOKEPOINT_SHARE`). These keep only the planner's
    penalised cost. Blocking the town map next to her respawn would block
    all 40 ranked spots. When hazards that each stay under the share
    together cut off more than it, the largest cuts become cost-only, one at
    a time, until the rest are under it, so a small dead end stays blocked
    beside them. Repeated deaths
    on such a map remain possible until the routing design's care and cap
    rules land (docs/ROUTING.md, https://github.com/atrinik/playtester/pull/95).
  - Without a known savebed (or with an apartment savebed whose return is
    not recorded), reach is judged from where she stands. While she stands
    on a death map, only the death maps themselves are blocked, so a spot
    elsewhere sends her off it.
  - Each expansion covers the whole world (a few tenths of a second on the
    event loop). Results are cached, and at most one runs every
    `ROUTE_DEATH_SEARCH_INTERVAL_SECONDS` across all callers. None runs
    while she is being hit, while the circuit finishes a fight or loot, or
    for the dashboard and Prometheus, which read cached results only. Hits
    from before her last death do not count as contact, and the combat
    mode flag does not either: the server turns it on with every hit and
    keeps it through a death. The circuit also turns combat mode off once
    after each death.
  - While a route death is still being judged, nothing is usable. The
    circuit keeps its plan, and stops (`farm-spots-exhausted`) only once its
    own spot is judged blocked and no other spot is usable. Meanwhile a
    plan whose leg is on, or whose route from where she stands crosses, a
    counting route-death map is held in transit (`farm-route-death-hold`),
    after the transit recall, healing and the low-health retreat have run:
    she defends herself but does not walk on. While held, a corpse or loot
    from that defence does not hold off the search. From
    `ROUTE_DEATH_VERDICT_WAIT_SECONDS` (30 s) after the newest failure the
    search runs despite contact or an unfinished fight
    (`route_death_overdue`), still rate limited, so the hold lasts at most
    about that long plus a few searches; until a search completes the
    verdict stays undecided and nothing behind the death map is chosen. A
    decided verdict against her circuit keeps her held while a fight delays
    the switch. Only an undecided overdue verdict is searched mid-fight,
    and no town route is planned for it. While held, only her own
    engagement or hostile contact in this life is a fight: a target the
    server selected that has stopped attacking (a guard still in view) is
    not. Live, on 2026-11-16,
    she respawned and walked back towards the entrance that had just
    killed her for three minutes while the verdict stayed undecided. A
    pause after repeated failures rebuilds the farm task as well, so the
    fatal fight's engagement does not read as a fight still being
    finished.
  - Walks between a usable circuit's legs are not routed around blocked
    maps: learned route hazards only cost the planner more there. Every leg
    is reachable from the savebed without entering one, so a penalised
    route enters none unless the server's one-way links leave no other way.
  - Live, on 2026-11-14, Sera died six times in 13 minutes at the
    underground city entrance on the way to two circuits that do not farm
    it.
- **Recall on the way.** Off the farm map (except within
  `TRANSIT_RECALL_BED_RADIUS` tiles of her savebed, where recall leads
  anyway; the rest of an outdoor savebed map is ordinary road), the
  circuit asks the farm task's emergency recall
  first. It uses the same thresholds, device readiness, charge and
  in-flight handling and the same `emergency-recall` decision, before
  healing and the low-health retreat. Threats count as on the farm
  (`transit_threat_count`): the engaged target, a creature hitting her, or
  one within its detection radius. Those clearly weaker than her call it
  only by the damage they do
  ([recall for real danger](#recall-for-real-danger-2026-12-18)).
  A recall in flight is never followed by
  another for 30 s, even on another map. Clearing it on the map change had
  fired a second recall, and with it a second failure review, as soon as
  the first one landed her in town. Live, she had fled at 8-16 hit points
  with a seven-charge recall wand.
- **A recall counts once it starts.** The server drops a fire without a
  word while her previous action is still recovering
  (`socket_command_fire`'s `action_attack` check), so no recall is fired
  before her action timer has run out. While it waits she is in recall
  mode (`recall_waiting`, checked by `combat_allowed` at every combat
  entry point): combat mode is kept off (a hit turns it back on server
  side, and the combat guard answers that at once, since 2026-12-26), and no fight branch, cornered breakout, pursued stand, transit
  defence or healing spell runs, since each would restart the timer. She
  still steps away, drinks potions and reads scrolls, which leave it alone, and the
  readied device stays readied however long the wait. The device is fired
  by its own tag, never tag 0, which would shoot an arrow from a readied
  bow; the server's "You don't have that spell or skill." is a refusal. An
  apply of it that was never seen to take is not repeated, since a second
  one puts a readied rod away: it is fired by its tag instead. The fire is noted
  where she stands, so a "Something blocks" or countermagic answer marks
  that square or map. A fire counts only when the server answers "You feel a force
  starting to build up inside you." (`cast_wor`) within
  `RECALL_CONFIRM_SECONDS` (3 s); only then is `emergency-recall` recorded
  and the 30 s guard held. An unanswered or refused fire is recorded as
  `emergency-recall-dropped` and retried on the next eligible tick, which
  also waits for the timer the last fire set: a lagging answer costs at
  most an extra charge. Until the answer nothing empties the server's
  command buffer (`recall_unanswered_until`, checked in
  `AtrinikClient.send`): live, on 2026-12-26, a heal's clear left 0.04 s
  after the fire, and no recall came. The fire waits one server tick past
  her countdown, as heals do: too early, it is dropped without a word. "Powerful countermagic cancels all spellcasting
  here!" (`MAP_NOMAGIC`) marks the whole map as blocking magic, so she
  stops firing anywhere on it; "Something blocks…" marks the square. A rod
  that "whines for a while" (out of charge) or is "impossible to handle"
  gives way to the next source for `RECALL_DEVICE_RETRY_SECONDS`. Live, on
  2026-11-16, three recalls on the underground city entrance, exactly 30 s
  apart, never started, and she died there. A level-17 wand's force takes
  about 9 s to land (72 server ticks); it is not cancelled by moving or by
  damage. The decision is recorded where she is when the answer arrives:
  retreating across a seam in between, it is recorded on the neighbouring
  map, and the failure review judges that map.
- **Healing outpaced.** From the first heal in the last 8 s on, when the
  hits taken are at least what the later heals restored (her health at the
  latest heal is no higher than at the first), healing has stopped keeping
  up (`healing_outpaced`). The hits that pushed her under the heal threshold
  came before the first heal and do not count. She then stops chaining
  heals: from the heal threshold (or a higher pack flee line or burst
  top-up, "Bounded lessons") down she retreats with combat off
  (`healing-outpaced`, 4 s at a time), and an emergency recall fires at the
  heal threshold instead of the flee threshold, when the danger is real
  ([recall for real danger](#recall-for-real-danger-2026-12-18)). At the flee threshold
  healing resumes alongside the retreat. Below the flee threshold, heals
  that keep losing start the
  [heals-losing disengage](#heals-losing-on-the-farm-2026-11-23).

- **No casts where magic is blocked.** On a no-magic square the server
  answers every spell with "Something blocks your spellcasting."
  (`cast_spell`, `server/spell_util.c`, which checks the caster's own
  square). The client does not see square flags, so that answer is the
  signal. The client records the square of each spell, scroll, rod or wand
  use when it is sent, and `spell_blocked_here` attributes the answer to
  the square of the last use before it, so a step taken before the answer
  arrives does not mark the wrong square. Word of Recall's own check
  answers "Something blocks your spell." and counts too. The square is
  remembered for an hour, shared by every safety policy. There, safety
  heals only with potions and plain items, never a spell, scroll, rod or
  wand (`spell-blocked`; a read scroll turns to dust even so), and a
  blocked healing spell is no reason to hold still and wait for mana. Once
  she moves off the square, healing casts resume. Live, idle on her
  no-magic savebed square in Clearhaven, Sera sent about 11,641
  minor-healing casts while starving, and 135 of her last 150 messages were
  that answer.

## Firestorm pack tactics (2026-12-06)

Live on 5 and 6 December (the AoE build fielded on every spot, Wizardry 16,
370 health, 86 SP) she almost never cast Firestorm at a pack. In two hours at
`underground_city_0_0` she made 57 `farm-pack-split` retreats and no pack
cast: `pack_cast` took only an aimed bullet's line. All ten deaths of 5
December ended in retreats, minor-heal chains and `cornered-breakout` sword
swings with 30 to 82 SP unused (82 of 82 at one). Below the 95% heal line the
farm tick returned before any cast, and breakouts and pursued stands always
used the sword. Her casts came every 1.36 s (median) against a 1.125 s timer.
These rules apply only while the farm's caster build casts a cone
(`FarmTask.fielded_cone`: Firestorm or Icestorm, `fielded_caster`, spells
only and not dry). Other casters and farms keep the rules above.

What the server does (atrinik/classic, read in the code):

- **Aim.** `cast_cone` (`server/spell_util.c`) aims the cone at her selected
  visible target, whatever direction she sends. The direction byte counts
  only without one.
- **Shape.** `propagation_cone` and `expand` (`server/propagation.c`) flood
  from her square, one ring per step, each step within 45 degrees of the
  axis (`in_cone`). On one of the eight lines three steps pass: a 90-degree
  wedge of 3, 5, 7, 9 and 11 tiles, 35 in all. At any other angle two do: a
  45-degree wedge of 20. Walls and closed doors stop a step, a diagonal step
  needs both cells beside it clear, and creatures stop nothing. With no
  clear first step the cast fails.
- **Hits.** Each fire tile (`types/cone.c`) hits its square every tick and
  loses 2 hp, starting at 5, 4, 3, 2 and 1 by ring: 3 hits at one or two
  tiles, 2 at three or four, 1 at five (`CONE_RING_HITS`). At Wizardry 16
  that is about 37, 25 and 12 damage per monster per cast. Her own fire
  never hurts her.
- **Timer.** A cast sets her action timer to 9 ticks (1.125 s). A fire that
  arrives while it runs is dropped (`socket_command_fire`; an older server
  says nothing, a newer one "You are still recovering.").
  There is no fumble and no interruption. A hit with no active target turns
  combat mode on and selects the attacker (`attack_player_retarget`); an
  automatic swing then switches her skill and holds the next cast for her
  weapon's delay, 3 s with her fauchard.

The rules:

- **Cone geometry** (`cone_rings`, `FarmTask.cone_shot`). A port of the
  server's flood, with the farm map's authored walls and doors. A shot
  covers the fighters inside (the active threats and her engaged target)
  and sums their hits; any other hostile inside is a bystander it would
  wake, and a bystander that is an authored caster or an out-of-league
  kind is a dangerous one. A fighter her cone cannot hurt counts for no
  hits (`cone_useless`): a kind the content makes immune to its element
  (`protect_fire` or `protect_cold` 100 on the monster archetype, such as
  fire elementals, lava golems and fire dragons), or one her cones did
  nothing to (below).
- **Caster pack line** (`pack_flee_line`; owner decision, 2026-12-06).
  With three or more active threats within 4 tiles a fielded cone caster's
  flee line is `CONE_PACK_FLEE` (0.85, never below her own flee threshold)
  instead of the 0.94 other builds keep while she fights the pack with
  the cone: above it she casts into the pack, at or below it she heals or
  splits it as before. A pack she would split anyway (`cone_pack_hopeless`:
  five or more, a caster, an out-of-league kind, none she can hurt, low
  SP) keeps 0.94. With two the line stays
  at 0.80, and the pursuit cast uses the same lines.
- **Pack cast** (`cone_pack_cast`). With two or more active threats within
  4 tiles and her health above that line, she casts at the pack member
  whose cone is worth the most: the most hits, then an aligned (wider)
  cone, then the nearer ring, then the most wounded target. The shot must
  be worth a finisher cast (2 hits) and wake no bystander.
  `farm-pack-cast` records the target, `covered`, `hits`, `distance`,
  `ring`, `aligned`, the pack size, her health and her SP. Short of SP for
  the cast, she draws on a charged mana crystal.
- **Between casts** (`cone_pack_hold`). One retreat step from a pack member
  beside her (the farm retreat's step, with its hazards, trail and pursuit
  rules), so the pack stays within two tiles without melee contact.
  Otherwise she holds her square.
- **The split stays when she cannot win** (`cone_pack_hopeless`). She splits
  the pack as before when it has more than 4 active threats within 4 tiles
  (`PACK_CAST_MAX_PACK`), an authored caster or an out-of-league kind, or
  when her SP pays fewer than two casts beyond the healing reserve
  (`PACK_CAST_MIN_CASTS`) and her crystal holds no charge. She also splits
  it when her cone can hurt none of them, when no shot is worth casting,
  or when the server never acknowledges the shot's target.
  `farm-pack-split` then adds `reason=`: `pack-of-N`, `caster`,
  `out-of-league`, `futile`, `low-sp`, `no-shot` or `unselectable`.
- **Casts that do nothing** (`_settle_cone_effect`). Each cone cast is
  judged once the hit of its deepest covered ring can have arrived (that
  ring's tick plus two, at the server's 0.125 s tick, plus her round trip
  twice) and its own answer has come, and at the latest when her next cone
  goes: a hit line of its element for more than 0 damage counts. After two
  casts in a row with none (`CONE_FUTILE_LIMIT`) she records `cone-futile`,
  and the fighters the last one covered are futile for cones from her
  square (the finisher's futile lines, which now expire after five
  minutes); a fighter whose own named hit lines came but all said 0 (an
  immune kind the content does not name) is futile anywhere for five
  minutes. Live
  that would have been a cast every 1.3 s for no damage, draining her SP
  and crystal.
- **Range and position.** The finisher casts at a single target whose ring
  is 4 or less, from any angle (`finisher_cone_shot`); alignment is only a
  preference among pack shots. `caster_kite` holds the target 2 to 4 tiles
  away (`CONE_MIN_RANGE`, `CONE_MAX_RANGE`). She steps back from one beside
  her: at two tiles the cone's three hits land and it cannot reach her. She
  closes in one step at a time on one beyond four. On a neutral farm no
  bystander may be inside the cone, as the old ray rule kept other
  creatures off the line, and no single cast, pull or stand anywhere wakes
  a dangerous bystander: the kite steps to a square whose cone stops short
  of it. A cone pull reaches four tiles, at any angle.
- **Cadence** (`cast_timer_ready`). She casts once the server's timer as
  last reported has run out, plus one server tick (the heals' margin). Only
  an answer of the cone's own timer (`CONE_TIMER_TICKS`, 9 ticks, within
  half a tick) is its acknowledgement; one tick alone means the cone
  failed without its SP. The tick is the live server's default 0.125 s
  (`SERVER_TICK_SECONDS`); a server running at another speed is not
  supported by this check (every cone would read as dropped).
  Any other timer answering (an automatic swing), or none within
  `CAST_ACK_SECONDS` (0.5 s), means it was dropped: she records
  `cast-dropped`, credits its SP back, does not count it as a cast that did
  nothing, and casts again. A cone and a healing cast are never in flight
  together, so their answers (both 9 ticks) cannot be confused: a heal
  waits for a cone's answer (`offensive_cast_pending`), and a cone for a
  healing spell's, rod's or wand's (a potion or scroll answers with no
  timer, so it holds nothing). The cone has burnt out (5
  ticks) before her timer runs out (9), so the finisher judges the last
  cast then instead of waiting for feedback. Mid-fight her next cast skips
  the farm's 0.3 s tick throttle, and the engine wakes for it
  (`engine_wake_at`, `TaskEngine.sleep_seconds`) instead of waiting out its
  0.25 s tick. Every cone cast sends clear and combat off before it selects
  its target: the server runs a clear as soon as it reads it and empties
  the queue of player commands read with it
  (`socket_server_command_queue_reset`), so a target sent just before a
  clear is lost and the cone would follow the old selection.
- **No auto-melee** (`install_caster_combat_guard`, `caster_combat_hold`).
  With combat off no target is active, so every damaging hit selects the
  attacker and turns combat on (`attack_player_retarget`), and her next
  player tick runs her queued commands, then the automatic swing. Her
  casts come a tick or two after her timer runs out, so a hit just before
  that would draw a swing: her skill switches and the next cast waits 3 s.
  So while the farm holds combat off (renewed each tick), a client event
  handler answers that target packet with combat off as it arrives, which
  her server tick then runs before its swing check. Each farm tick also
  turns it off should one slip by, the engine wakes her for one such pass
  a server tick before her timer runs out, and no heal turns combat back
  on. Combat turned on on purpose stands the guard aside for 2 s
  (`melee_intended`: the client notes each deliberate combat-on, whether a
  sword breakout or stand that found no cone shot, which also ends the hold
  before it sends it, navigation's travel defence or any survival fight),
  and her next cone cast brings the guard back. A dry caster still fights
  with her weapon ([combat builds](#combat-builds-per-spot-2026-11-26)).
- **Offence while hurt** (`cone_fighting`, `SafetyPolicy.enforce` without
  `top_up`). Above the flee line she does not stop to top up her health
  while a cast will follow: she has SP for one (or a charged crystal), and
  either a pack she does not split with a shot worth casting, or a single
  active threat within 4 tiles that she fights (her engaged target when
  she has one) and has a shot at. A healing spell, rod or wand and a cast
  share her action timer, so each top-up cost a cast. Only the top-up is
  skipped: safety still settles a heal in flight, still eats, and heals at
  the flee threshold, and the cover step does not wait for a top-up that
  will not come. A potion or scroll, which no timer gates, is still used
  as before, and so is any heal when no cast follows (a pack she splits,
  no shot). At the flee line (the pack flee line with two or more near)
  she heals or retreats as before. The flee thresholds and the recall,
  out-healed and healing-outpaced rules are unchanged.
- **Breakouts** (`cone_stand`). The cornered breakout, the pursued stand and
  its latch cast the cone at the attackers beside her (an authored caster
  first, then the cone covering the most, any bystander but a dangerous
  one) instead of swinging, and hold between casts with combat off. They record
  `cornered-breakout-cast` and `pursued-stand-cast`. The pursuit cast
  (`pursued-cast`) aims the cone that covers the most and records
  `covered=`. Without SP for a cast, or with no cone that reaches any of
  them, the sword rules apply as before, checked before she holds, so a
  sword breakout is not turned off between swings.
- **On a walk** (owner decision, 2026-12-18). Every walk of hers while
  she fields the build, to the farm or anywhere else, uses the pack cast,
  the hold between casts and the cornered breakout too, where it would
  fight: [Packs on a walk](#packs-on-a-walk-cornered-and-outclassed-2026-11-24).
  In a walk's fight the cone's walls are those of the map she stands on
  and, across its seams, of the maps tiled to it, and the authored
  casters theirs as well as the farm area's (`FarmTask.walk_terrain`,
  lent by the walk for that call only: the farm's own tick, a seam
  retreat's included, judges by the farm map as before).

Expected effect: a pack of two or three at one or two tiles takes about 37
damage each per 13 SP cast instead of a retreat, so 75 to 110 damage a cast.
The 05:43 orc fight at `underground_city_0_0` would have taken about five
casts instead of 40 s of retreating. A full bar and a charged crystal pay
about 13 casts. In the fatal fights her last stands would have been cones
with 30 to 82 SP, not sword swings. None of this has been checked in game
yet.

Accepted limits:

- The hits assume the monsters stand still. One that walks onto a burning
  tile takes an extra hit; one that walks out takes fewer.
- Ordinary bystanders block only a pack cast, and every cone on a neutral
  farm. A single-target cone on an aggressive farm may still wake one in
  its wedge, as the exact-line cone could; only dangerous ones block it.
- An immune kind is known from its archetype's name only: one renamed on
  its map is found by her own casts, two of them, instead. Two fighters of
  one name share their hit lines.
- Pulling and gathering packs is the
  [storm pull planner](#storm-pull-planner-2026-12-06)'s job. The analyzer
  still rates one hit per cast; that belongs to the spot model.
- The combat guard answers as fast as the connection: a hit in the server
  tick just before her timer runs out can still draw a swing when the
  round trip is longer than the rest of that tick, or while her event loop
  is stalled.
- Terrain is the authored map's: a door opened in game still counts as
  closed, and a wall the terrain data misses makes casts that do nothing
  (the futile-line rule then moves her). The cone is modelled on her own
  storey; the server's cone can also step one storey up or down where the
  floors allow, which on stacked maps can carry it past a wall.
- An acknowledgement slower than `CAST_ACK_SECONDS` (server lag) is taken
  for a drop: the cast is sent again and the server drops that one. Her
  SP budget nets out once her SP arrives, but the fire metric and the
  analyzer's spell attribution count the second send. A swing with the
  cone's exact timer (9 ticks) would pass for its acknowledgement.

## Storm pull planner (2026-12-06)

Live at `underground_city_0_0` on 5 and 6 December she killed one
respawning brown cave pudding 28 times in two hours, and none of the 11 orcs
or three of the four slimes. Pull squares skipped every spawn with no square
clear of the other residents: seven of the fifteen there, the orc and slime
clusters. Pulls came one monster at a time, and orcs that came as two or
three were split and run from. The planner lets a fielded cone caster pull
a small group she can pay for, gather it into one cone and cast until it is
dead. It applies when the farm's caster build casts a cone (Firestorm or
Icestorm), on aggressive farms, with the residents' health from her circuit
or a quest kill step (`navigation.farm_spawn_plan`, `FarmTask.storm_spell`).
Other builds keep the rules above.

What the server does (atrinik/classic, read in the code):

- **Noticing.** A monster with no enemy looks for one on each of its own
  moves (`find_nearest_enemy`, `server/monster.c`). It notices her within
  its sensing range (`item_power`: usually 3, some 4 to 6, halved asleep),
  measured as `isqrt(dx² + dy²)`, with line of sight.
- **Chasing.** It keeps its first enemy: there is no threat table, and a
  hit does not change its enemy. With one it moves at four times its arch
  speed: orcs about 1.5 tiles a second, goblins about 2, puddings about 1.
  She walks about 7 a second, about 3 at the farm's tick.
- **Leash.** Each of its moves with her 9 tiles or more away
  (`MAX_AGGRO_RANGE`) counts, and it drops her on the 13th (more than
  `MAX_AGGRO_TIME`, 12): about 8.5 s for an orc, 13 for a pudding. Losing
  sight of her does not.
- **Help calls** (`monster_enemy_signal`). On taking an enemy and on each
  move after, there is a 1 in N chance (by Int: 1 in 9 for orcs). The call
  reaches floor(1.5 × item_power) less the caller's Manhattan distance to
  her. At item_power 3 only a caller within a Manhattan distance of 3 of her
  calls at all, and only idle allies 1 to 3 tiles from it hear. Spawn points
  linked by a shared `title` hear each other at any distance; five exist in
  all of content.
- **Health** (`living_update_monster`): maxhp × (level + 3) + (level / 2) ×
  maxhp, over 10. An orc fighter at L30 has 331; a brown cave pudding at
  L32 has 290.
- **Damage** (`SP_level_dam_adjust`): 3 × (0.75 + Wizardry / 4), rolled once
  a cast between 80% and all of it. That is 12.5 a hit on average at
  Wizardry 16, so about 37 a cast to each monster one or two tiles away.

The rules:

- **Budget** (`storm_budget`, `storm_need`).
  - Her casts: her SP beyond the healing reserve plus her crystal's charge,
    over the cast's cost. With 86 SP and a full crystal that is 13.
  - A group's casts (`storm_casts_needed`) assume the worst: the chasers
    line up in her cone one a ring, the weakest in front. The nearest two
    take 3 hits a cast and the next two take 2. One spare cast is added
    (`STORM_SPARE_CASTS`).
  - Each member's authored protection against the cone's element takes its
    share of the damage (`cone_hit_damage`, `authored_cone_protections`).
  - One orc takes 9 casts (live, a pudding took 9). Two take 9 (10 with the
    spare), and three or four take 12 (13).
  - After the turn the chasers' health left (their health bars) is costed
    again every tick, without the spare. A fight she can no longer pay for
    (heals spent her SP, the cones covered fewer than planned) ends as
    `budget` and she escapes; so does a cast she can neither pay nor draw
    for.
  - `storm_group_cap` is the most of one kind, 2 to 4, that her casts pay:
    4 orcs with a full crystal, none without one.
- **Storm groups** (`FarmCircuitTask._new_child`, `storm_group`). A spawn
  with no clear pull square is pulled with its neighbours from one square.
  - The square is on the spawn's perimeter and inside the clearance radius
    of 2 to 4 (`PACK_CAST_MAX_PACK`) resident spawns, each of which senses
    her there as the server does (`senses`: within its Euclidean range, no
    authored wall or door between). A square with one inside its radius
    that would not sense her there is not used. None of them may be
    ranged, an authored caster, immune to the build's cone (a lava golem to
    Firestorm, `authored_cone_immunities`) or of unknown health. It is
    clear of every other resident, as a lone square is.
  - The preference: the fewest members (a cluster split into small groups),
    then no member beside the square, then room from the others, then
    mobility.
  - Lone squares stay as they were. At `underground_city_0_0` all 15 spawns
    now have a square: 8 lone and 7 groups (four orc pairs, a slime pair and
    two slime triples).
  - The farm gets `storm_groups` (square → spawns, each with its kind and
    health) and `resident_hp` (kind → health), from the authored maxhp and
    level (`NamedSpawn.max_hp`). A spawn whose level the server rerolls
    from the map's difficulty (`item_condition`), or whose spawn point is
    linked by title, counts as of unknown health and is left out.
- **Plan or pass** (`storm_patrol_skip`). Heading for a group's square, she
  checks the group's casts against her budget and its kinds against her
  out-of-league marks.
  - She records `storm-pull-plan` (the square, the group's size, `need`,
    `budget`, `cap` and kinds) when she steps toward a group she can pull.
  - Otherwise she records `storm-pull-skip` with `reason=budget`,
    `out-of-league` or `no-cone` (she casts no cone: dry), and the patrol
    passes the square.
  - Each is recorded once until that square's verdict changes, so a square
    the patrol cannot reach and cycles past records nothing more.
  - With no square she can pull, she holds. She rests to a full bar and
    banks her crystal before a pull anyway.
  - Standing on a patrol square of the farm map, she holds rather than
    step onto the next one beside her (`PATROL_HOLD_TILES`) when it is a
    lone spawn's pull square and every spawn it pulls would sense her
    where she stands whenever it would sense her on that pull square: it
    has her in sight, and she is no farther from it as the server
    measures range (`patrol_holds`, `senses`). The step would wake none
    she does not wake already. The patrol counts it as visited.
    - A group's square she can pull she still steps onto: the square
      wakes the group. On it she holds while she can pay for the group;
      one she can no longer pay for she steps off, as before.
    - Patrols whose squares pull no spawn (a quest's squares, squares to
      stand on and pick up) she walks as before.
    - Live, on 2026-12-11, she paced every 2 seconds between the group's
      square (16, 23) at `underground_city_0_1` and the pull square
      (17, 22) beside it while she waited for respawns.
- **Creatures of several squares.** The server names a dragon, troll or
  other 2x2 creature on one square, usually its south-east one, and says
  which part that is. `model.body_squares` gives all of them: walks go
  round the whole body, a retreat never steps into it and keeps its
  distance from its nearest square, and an aimed spell is not sent through
  a bystander's. Selecting it still takes the square the server named.
- **How long a step may take.** `movement_ack_timeout` waits for a step as
  long as her speed needs (her speed is steps a server tick of 0.125 s)
  and half a second more, at least 1.5 s.
- **Patrol steps that do not land.** A patrol step that has not landed
  when she is off the square she stepped from, or still on it after
  `movement_ack_timeout`, marks the square it went to as blocked, and
  later steps go round it (`_patrol_blocked`). A fight or a flight that
  cuts a step short marks its square too, so such marks can cut her way
  to her patrol square. When they alone cut it, she forgets those of the
  map and steps (`patrol-blocks-reset`, with the goal and their count),
  as navigation forgets its learned blocks
  (`LEARNED_BLOCK_RESET_SECONDS`): at once the first time, then at most
  once a `PATROL_BLOCK_RESET_SECONDS` (60 s), so a square truly blocked
  is not retried every step. Her patrol steps never go through a walk-on
  exit (`automatic_exits`) other than her goal: it would teleport her off
  the patrol. With no step to a patrol square she is not on she holds
  and records `patrol-hold` (goal, `reason=no-step` or
  `reason=learned-blocks`) at most once a minute; on her one patrol
  square (a wait for respawns) she records nothing. Such a hold is
  bounded: see "A patrol hold and a retreat that never end".
  - Live, on 2026-12-18 (v1.165.0), after 15 minutes of fighting at
    Torathog's outpost, the squares so marked cut every way to her one
    patrol square, and she stood silent at (18, 17) for 46 minutes until
    the errand's time cap failed it.
- **Waking the group** (`_storm_tag`, `storm-pull-tag`). A monster within
  its radius may not have noticed her yet, and the pack rules would cast at
  the first two within reach before they come.
  - So she holds while she has at most one chaser and either two or more
    that may chase her or a group's square close by: within 3 tiles, or
    the widest radius of its members. The square must still be paid for.
  - Short of the square she steps onto it, which wakes the whole group.
  - She steps off a lone chaser beside her, but never out of the radius of
    one that has yet to notice her.
  - Her steps keep out of the radius of any other hostile in view and any
    other resident's spawn.
  - This lasts at most 4 s for each square (`STORM_TAG_SECONDS`), never
    with another creature beside her, and never to wake an authored
    caster, an out-of-league kind or one her cone cannot hurt
    (`storm_immune`).
  - She tops up her health meanwhile, and while she gathers: no cast
    follows yet (`storm_holding`).
- **Chasers** (`note_storm_chasers`). A monster within its radius is
  watched. One that would sense her (`senses`) and then leaves its square,
  one that comes nearer whatever `senses` says (the map's sight counts
  every blocking tile, furniture and water included; the server's only
  those that block view), one beside her and her engaged target chase her. It stays a chaser, and an active threat wherever it is, until
  it has been 9 tiles away or out of view as long as 13 of its chase moves
  take (`storm_forget`, by its kind's arch speed), never under 15 s
  (`STORM_CHASER_SECONDS`). One gone
  from view within 5 tiles of her just after "You killed" was killed and is
  forgotten at once; one only hidden (behind a corner) stays, costed at
  its health when last seen.
- **Gather** (`_storm_gather`). Two or more chasers before her first cast
  start a pull: `storm-pull-gather` (chasers, planned, need, budget, kinds,
  square).
  - While one cone aimed at one of them covers them all (`one_wedge`; the
    server aims at the selected target) and none is beside her, she holds
    and lets them close.
  - Otherwise she steps away (`_storm_step`, `storm-pull-step`). The square
    wakes nobody else, is 2 tiles or more from every chaser and keeps them
    all within 7 tiles (`STORM_LEASH_TILES`, two inside the leash).
  - She prefers a step that brings them into one cone, then room to go on,
    then away from them, then an orthogonal step, then her last direction.
    Chasers following her along a line arrive in a column or side by side,
    one cone. After diagonal steps they arrive at right angles, which needs
    two cones.
- **Turn** (`_storm_turn`, `storm-pull-turn`). She casts when one cone
  covers every chaser in view at rings 1 and 2, or one is beside her. Like
  every storm cast it wakes no bystander (`best_cone_shot`), and it counts
  no hits on a fighter the cone cannot hurt (`cone_useless`). After
  6 s (`STORM_GATHER_SECONDS`) she casts the best cone there is, or with
  none the pull ends (`stalled`). The record gives `covered=N/M`, hits,
  ring, aligned, and the gather's seconds and steps.
- **Fight** (`_storm_fight`, `storm-pull-cast`). After the turn, with two or
  more in view:
  - She casts the best cone (`best_cone_shot`) whenever the server takes a
    cast.
  - Between casts she steps away from one beside her, or to bring them back
    into one cone.
  - With no cone to cast for 6 s since the turn or her last cast (they do
    not come: a wall, a pen), the pull ends (`stalled`).
  - With one left, the finisher fights it. `storm-pull-done` (chasers,
    casts, seconds) follows once nobody chases her.
- **Abort** (`storm_pull_abort`, `storm-pull-abort` with a `reason=`):
  - `health`: below the flee line (the pack flee line with two or more
    near). Healing and retreat go on as before.
  - `joined`: more chasers than planned (help calls, a wanderer) that her
    casts do not pay, or more than 4.
  - `budget`: chasers she cannot pay for: before she turns, or after it
    with their health left.
  - `caster`, `out-of-league`: never pulled. The pack rules split these too.
  - `futile`: a chaser her cone cannot hurt, by the content's immunities or
    her own casts (`cone-futile`, `storm_immune`). The pack rules split a
    pack of them too.
  - `dry`: out of SP for a cast with no crystal charge; her dry fallback
    decides.
  - `stalled`: no cone to cast for 6 s; the usual rules decide.

  After `health`, `dry` or `stalled` the usual rules take over at once.
  After the others she does not engage them: she flees in a straight line
  (`storm-pull-flee`), never within 2 tiles of one and away from them
  before anything else, faster than they follow, until the leash drops
  them and she has forgotten them, for at most 30 s
  (`STORM_ABORT_SECONDS`). With one beside her and no flee step, the farm
  retreat takes the tick (its step, or its breakout with her cone or her
  weapon) rather than leave her standing under its hits.
  Going dry meanwhile does not end it. She tops up rather than fights on
  (`cone_pack_hopeless` gives `storm-` and the reason), and no new pull
  starts until nobody chases her.

The tests run against `StormWorld` in `test_bot.py`, a fake that keeps the
server's rules. Monsters notice her on their own moves by Euclidean sensing
range in sight (walls block it and their steps), chase at four times arch
speed, stop beside her and swing there. They drop her on the 13th move 9
tiles away and call for help with the server's reach. Her casts burn by the
cone's rings and hits.

Expected effect: every spawn at `underground_city_0_0` is pulled, the orc
pairs and slime groups as well as the lone pudding. In the tests a pair of
L30 orcs dies in 10 casts (a bar and part of the crystal), both in the cone
on every cast, where one orc alone took 9. None of this has been checked in
game.

Accepted limits, and the rest of the plan:

- **The caster pack line.** With three or more within 4 tiles the flee
  line is the fielded cone caster's `CONE_PACK_FLEE`, 0.85 (owner decision,
  2026-12-06; `pack_flee_line`), not 0.94. A group of three fights down to
  85% before the pull ends (`health`); pairs keep the 0.80 line.
- **No magic bullet tagging yet.** She wakes a group only by stepping onto
  its square. Tagging one member from range with magic bullet (11 SP, 12
  tiles) would split clusters further and pull from cover.
- **No doorways or corridors.** She gathers on whatever ground the squares
  give, stepping orthogonally, and walls only stop her steps. Fighting from
  the analyzer's doorway chokepoints comes next.
- **Sight is the authored map's.** Walls and doors on the ray block it;
  the server's tiles that block view may differ, and a door opened in game
  still counts as closed. A member that does not come anyway is ended by
  the 4 s wake limit and the 6 s `stalled` rule. A sleeping member
  (half range) comes only on a help call, and a monster that wanders into
  her radius and moves counts as a chaser.
- **The budget errs low on damage.** It leaves out regeneration during
  the fight, Pow and fire attunement, and assumes a column. Heals beyond
  the three-heal reserve come from the same SP; the recheck after the turn
  catches that.
- **Escapes on small maps.** A straight flee meets walls soon. In a dead
  end she breaks out, and after 30 s the pack rules fight whatever still
  chases her.
- **The analyzer still rates one monster a pull.** That belongs to the spot
  model.

## Stop: no tasks except survival

The dashboard's Stop (`{"type": "stop"}`) ends the running task: no
farming, questing, navigation or errands. It does not leave her unattended.
A connected Atrinik character keeps getting hungry, so with no task the
engine still runs a narrow survival guard (`TaskEngine._protect_idle`).
Where food is obsolete (Classic 5.119.0 and later, `--food-obsolete`, see
the README's Run section) hunger is gone: the guard only heals her, never
eats, and `IdleSurvival` starts no trip and ends one under way. On an older
server:

- the idle safety policy heals her and eats carried food below its food
  threshold (`idle-hunger`, "ate ..."). Only a rise in her food stat counts
  as a meal: after three applications without one, it stops applying what
  she carries for a minute and treats her as having no food. Only this
  idle policy does that; task safety policies keep applying food;
- once she is hungry with nothing to eat (`hungry`, the test autoplay
  uses), `IdleSurvival` walks to the nearest reachable temple priest for the
  free food service, the trip autoplay uses (`idle-hunger`, then
  `idle-hunger-fed`), and she stays idle where she ate;
- when no priest is reachable or the trip fails, it records
  `idle-hunger-failed`, passes that priest over for an hour, raises the
  dashboard's critical `idle-food` alert, and retries only after 10, 20,
  40, then every 60 minutes. Eating, a later trip, a task, or her food
  stat back at 180 or more clears the alert. It never loops.

Stop also ends a running idle food trip, and so do the manual dashboard
actions move, dialog, apply and apply on the ground, which would otherwise
fight it. Each records `idle-survival-hold`, trip or not. No trip starts
for the next 10 minutes (`IdleSurvival.RETRY_SECONDS`), so Stop during
autoplay's own temple-food phase does not send her off again at once.
Repeated actions cannot stretch that: one hunger episode is held at most
10 minutes from its first hold. The hold ends, or is not applied, once her
food is below 100: food falls about a point every 4.3 s, and at zero the
server drains her health one-for-one (`types/player.c`). After the hold, a
still-hungry character goes again: starving is worse than overriding the
operator. Starting any task hands her back to it; a trip in flight is
dropped. A disconnect drops it too, but the next trip goes to the priest
already chosen, without a new ranking (the temple-ranking stall). Live,
on 2026-11-14, Stop left Sera idle, without food or money, on her savebed in
Clearhaven; she starved to death 22 times, about every 50 minutes, and her
depletion rose from 41 to 67.

## No farming while unsafe (owner decision, 2026-11-17)

Live, on 2026-11-17, Sera died ten times in under three hours, eight of
them on the Burnt Forest circuits and the roads to them. Depletion rose
from 68 to 92 and her maximum health fell from 197 to 134. Both her recall
wands were empty, and she had 1,038 copper against a 2,865 cure. Every
safeguard above held as designed and none stopped her. The kit hazard
marked every Burnt Forest circuit, but with every usable spot hazardous
she farmed the least dangerous one. Pauses quarantined one leg map at a
time, so she moved to a sibling circuit. The temple threshold only changed
which objective she farmed, because farming was what paid the fee.

`farming_unsafe_reason` held farming in two cases. The second, a missing
working recall, was removed by the
[owner decision of 2026-11-22](#a-working-recall-is-never-a-blocker-owner-decision-2026-11-22),
which supersedes it; depletion is the only case left, and an unaffordable
cure no longer holds it for good (the
[owner decision of 2026-11-23](#an-unaffordable-cure-is-never-a-blocker-owner-decision-2026-11-23)):

- depletion at the temple-service threshold (`DEPLETION_SERVICE_THRESHOLD`,
  3 points, shown as `conditions.depletion_threshold`, with the live
  depletion force). The circuit already treated that as the point where
  the lowered stats make her spots deadly. The fee does not grow with the
  points, and every death adds one, so a higher limit would only allow
  more deaths. Maximum-health loss cannot serve as the limit: the client
  has no undepleted baseline, and level and gear move it too. The kit
  comparison is relative between failures, and its fallback is what kept
  her farming;
- (superseded on 2026-11-22) from level 18, owning recall sources none of
  which works.

While it holds, autoplay runs a recovery phase (`RecoveryTask`)
instead of a farm circuit, whether or not the analyzer ranks a spot.
When the switch is due, the circuit's discretionary trips end at once
(upgrade sweep, spell purchase, utility and recall shopping, savebed
rebinding). The exceptions are a shop trip still settling a purchase and,
while she carries unpaid stock, the one trip paying for it: those finish
paying first.
Essential trips finish first (food, bank, identify, storage, the cure and
its funding), and so does a fight on the farm map, under the farm's own
combat and emergency recall. Meanwhile the farm pulls no new target
(`FarmTask.hold_new_pulls`): it finishes the engaged one and fights what
comes at her; if farming turns safe again before the switch, the hold
lifts. The wait lasts at most `HANDOVER_SECONDS` (120 s), or
`HANDOVER_UNPAID_SECONDS` (300 s) while she still carries unpaid stock,
so a payment is not cut off. A fight on the road is no reason to wait,
since waiting would walk her on along the farm route. Each tick the
recovery phase:

- while she is hit, fires the emergency recall by the farm's own rule,
  then heals, takes the low-health retreat, or defends where she stands.
  A walk or errand under way defends itself. There is no farm route to
  resume;
- heals and eats. Hunger with nothing to eat is autoplay's temple food
  trip, as before;
- off her savebed with nothing running, walks home on a strict route.
  Where none exists it takes the ordinary route, which only costs learned
  hazards more, and records `recovery-home-unsafe-route`. Recovery
  usually starts on the farm, and live no strictly safe route led home
  from any Burnt Forest map. From combat level 18
  (`SWAMP_TRANSIT_LEVEL`), the level the farm circuit's own return does
  (`farm-return-threat-fallback`), that ordinary walk may also cross
  hazard maps when no hazard-free route exists
  (`navigation-threat-fallback`): pack-hazard maps, and with them learned
  ranged and over-level maps; only `KNOWN_LETHAL_TRANSIT` stays closed.
  Once, when such a walk is created, its plan (made on the planner
  worker, and the one the walk then follows; she holds still, defending,
  while it runs) is checked: if it takes
  that fallback, the walk heals below 85% and, below 70%, stops and steps
  away from what hits her, as the recall shopping and cure trips do. If
  she stands on a map without hostile spawns she first rests there, with
  her usual healing and defence, until her HP and SP are full, for at
  most `HAZARD_REST_SECONDS` (600 s), and records
  `recovery-home-hazard-rest`. On a map with hostile spawns she goes at
  once, since staying is worse. A replan during the walk never rests
  again; the next walk, after `HOME_RETRY_SECONDS`, is checked afresh.
  Quest trips take the same fallback from the same level (the Fort
  Sether Illness quest had no route out of the Burnt Forest), only as a
  defended leg. From level 18 every dialogue trip's walk is a defended
  `combat_approach` leg (`NavigateThenTask`, never a bare navigation),
  and from level 18 dialogue walks and quest farm and kill legs carry a
  leg policy that heals below 85% and steps away below 70% for the whole
  leg, not only where it crosses a hazard map. Both are intended.
  Already home (a death during the rest respawns her there), she does
  not rest. The rest, its record and the home-unreachable streak are the
  recovery task's own memory: a rebuilt task (autoplay's handover, Stop
  and Start, a restart) may rest and record again, and starts a new
  streak.
  The cure trip never crosses a known hazard while she is depleted, and
  waits instead. The walk home cannot: errands, the cure among them,
  start only from her savebed, so waiting off it would leave her uncured
  and unrested forever.
  Live, from 2026-11-18 (v1.81 to v1.87), recovery began at the Asteria
  sage (`world_4_47`), where her recall trip had taken a careful route
  out, and every way back to her Clearhaven savebed (`world_7_79`)
  crossed pack-hazard maps (`world_0_50` and `world_0_51` from the sage,
  `world_5_50` and `world_5_51` from `world_6_44_1`, then the Brynknot
  ship): 3,052 walks home failed, one every two minutes, until v1.88.0
  stopped suspending farming for recall. A failed walk retries after
  `HOME_RETRY_SECONDS`; the third in a row records
  `recovery-home-unreachable` once. Errands start only from her savebed,
  and the cure and funding trips stay strict;
- depleted: the strict temple cure when she can pay (a depletion potion
  first); otherwise the cure-funding path (identify-all, junk sale,
  deposit, the apartment chest); and once none of it is left to start,
  the [cure-funding farm](#an-unaffordable-cure-is-never-a-blocker-owner-decision-2026-11-23);
- otherwise waits at her savebed.

Recovery never shops for recall: no recall is bought with the cure's
money, and recall shopping is the farm circuit's opportunistic trip.

It never walks a farm route, rebinds her savebed or makes a discretionary
purchase. Its trips are the farm circuit's own, with their retry
deadlines (`FarmCircuitTask._tick_running_service`). Once nothing is
unsafe and nothing is under way, it records `farming-resumed`, and
autoplay starts a circuit again.

The dashboard reads its alerts from live state on every poll, so each one
clears as soon as its condition does:

- `farming-suspended` (warning), with the live reason, in any autoplay
  phase;
- `cure-unfunded`: depleted, short of the fee, and no funding trip under
  way (one that is merely due does not hide it). Operator assist can give
  her the gold. Critical while she is parked, a warning while she farms
  to fund the cure (see the
  [owner decision of 2026-11-23](#an-unaffordable-cure-is-never-a-blocker-owner-decision-2026-11-23));
- `cure-unreachable`: three strict temple trips in a row refused for want
  of a safe route from her savebed. Each refusal is a recorded decision
  (`cure-route-refused`, reset by `cure-route-cleared` or
  `farming-resumed`), so the count survives Stop and restarts;
- `home-unreachable`: three walks home in a row failed, with the latest
  error, while she is off her savebed. She keeps retrying, which is
  harmless: a learned hazard expires, but a content hazard such as a pack
  map lifts only when her level changes (below level 18 the walk never
  crosses one). Reaching her savebed (a respawn, say) clears it at once;
The recall alerts are no longer recovery blockers; see the
[owner decision of 2026-11-22](#a-working-recall-is-never-a-blocker-owner-decision-2026-11-22).

The `stuck` alert is left out only while she waits at her savebed on one
of these blockers. A cure walk or other errand that stalls still raises
it.

Before a farm circuit walks out, it examines every recall wand of unknown
charge and waits for the answers (or the 5 s timeout). The empty mark is
kept by item tag, and live, each life brought new tags for the same two
wands (most likely her checkpoint relogs), so she walked back out and
fired them again. Nobody sells recall charges, but a merchant's rolled
scroll of recharge refills an empty wand
([heals and pulls](#heals-and-pulls-2026-11-25)).

## A working recall is never a blocker (owner decision, 2026-11-22)

Live, on 2026-11-22 (v1.87.0), both of Sera's recall wands were empty.
From level 18 that suspended farming, and the recovery phase shopped for
a replacement: the cheapest recall the merchant had cost 9,595 copper
("recall shopping failed: merchant stock costs 95s 95c, wallet 24s 13c,
reserve 10s"). With farming suspended she could not earn it, and she
cycled errands for about three days without XP. The `recall-unfunded`
alert never fired, because it compared her wallet with the fixed 1,250
copper recall shopping needs to start, not with the real price.

The owner's decision: "A working emergency recall should never be a
blocker. They should be used when possible and needed but not relied on
(eventually she can find a reusable horn or rod etc)." It supersedes the
recall parts of the 2026-11-17 decision above and of the care-crossing
rules ([ROUTING 4.5](docs/ROUTING.md)):

- **Farming goes on without one.** A missing working recall is not a
  reason in `farming_unsafe_reason`; depletion at the temple threshold
  still is. The emergency recall is unchanged: when she owns a working
  source and needs it, she fires it.
- **Recall is bought opportunistically.** From level 18 the farm circuit's
  recall shopping runs between fights, like its other maintenance trips,
  only while she can afford it: with a recall quote from the last day
  (`recall_quote`, the merchant's cheapest recall stock, kept in her
  vendor quotes as `recall-source`), only with that price plus the 1,000
  copper reserve the purchase keeps (`RECALL_SHOP_RESERVE`); without one,
  with the 1,250 copper minimum to go and look. A quote older than a day
  no longer holds her back, since merchant stock changes. At the merchant
  she tries each recall choice in turn and buys the first she can pay for
  (`BuyDialogueStockTask(try_alternatives=True)`); when none is
  affordable the cheapest quote is recorded. The recovery phase never
  shops for recall, and recall shopping is not an essential trip, so it
  never crosses an owner block.
- **Care crossings do not wait for a recall she cannot ready.** An
  essential trip's owner-block crossing, and a food trip's, wait for a
  ready recall only when she owns one she could ready
  (`care_recall_ready`): known-empty wands, unidentified or cursed
  devices, and a recall spell costing more than her whole mana bar do not
  count. Without one she crosses with the rest of the care rule: full HP
  and SP and hold-fire, or for a food trip hold-fire alone. The override
  says which (`no working recall`, `hold-fire only`).
- **Alerts.** In any autoplay phase, from level 18 and while no recall
  source of hers works (`recall_alerts`), none of them critical:
  - `recall-unfunded` (warning): the quoted recall plus the reserve costs
    more than she has; the text names both amounts and says she farms on;
  - `recall-unavailable` (info): the last recall shopping failed or bought
    nothing, or getting the ship key it needs failed, within a day. The
    reason is kept in her persisted state (`recall_unavailable`), so it
    survives Stop and restarts, and is cleared once recall works again (or
    below level 18);
  - `recall-missing` (info): otherwise.
- **Without a recall, safety comes from not engaging, or starting
  optional trips, when out of heals.** The recall at 35 % used to pre-empt
  the worst case from level 18. Live, on 2026-11-22, with no heals and no
  recall, she took the mana-crystal-upgrade errand into the Old Outpost
  and sat at "critical health 15% and no usable heal" for 45 s until she
  died among troll guards, a stone giant master guard and a lava golem.
  So, from level 18, while she has neither a usable heal (an item, or a
  healing spell she has the SP for) nor a ready recall
  (`out_of_heals_and_recall`) and is below `UNPREPARED_HEALTH` (90 %,
  `unprepared_for_trips`):
  - **No new pull.** The farm fights only what is beside her or already
    coming at her, with its defence as ever. Otherwise she rests where she
    stands, combat off, recorded once as `unprepared-rest`
    (`FarmTask._unprepared_rest`). The circuit's dwell and empty-sweep
    leg switches wait meanwhile, so she makes no such unprepared walk to
    another map; a leg that stops being available on its schedule (at
    nightfall, say) still moves her.
  - **No optional trip.** The farm circuit starts no ship-key trip, spell
    purchase, or recall, utility or upgrade shopping (checked with the
    farm's own safety policy), and autoplay starts no quest step, exploring
    trip, hint or lead, whether a circuit runs or not: each is postponed,
    not rested for (`AutoplayTask._trip_hold`). Autoplay
    still starts the farm circuit, where the farm's rest keeps its
    defence. Essential trips are not delayed: temple food, the recovery
    phase and its cure, and the circuit's food, bank, identify, storage
    and savebed trips. The one optional trip the hold leaves alone is the
    [healing-potion restock](#healing-potion-restock), on its own rules.
  - **At most ten minutes.** The farm's rest and the circuit's optional
    trips share one hold, owned by the circuit (`UnpreparedHold`), so a
    rebuilt farm does not restart it. It lasts at most
    `UNPREPARED_REST_LIMIT_SECONDS` (600 s) of checks without a gap: then
    she goes on as before, recorded once as `unprepared-rest-timeout`,
    since damage over time can outpace regeneration. A gap of more than
    `UNPREPARED_GAP_SECONDS` (10 s) without a check, such as an essential
    trip, starts the hold afresh, and so does being prepared again. A
    farm rest checked within the last 3 s, with no circuit trip running,
    is an explained wait, so the dashboard's stuck alert stays quiet
    meanwhile, and only then.

  Each rest otherwise ends by itself: health regenerates passively, her
  SP buys a heal again, or a recall becomes ready. Below level 18, and
  with a heal or a ready recall, nothing changes. The routing danger weight already
  plans with the safety λ while she has no ready recall (ROUTING 4.5).
  Follow-up, not part of this change:
  preferring the analyzer's safety objective while she has no working
  recall (switching it re-ranks spots each time a wand's charge is
  learned). The in-fight escape on a walk is
  [below](#critical-escape-on-a-walk-2026-11-22), and so is the
  [healing-potion restock](#healing-potion-restock).
- **Recall alerts use fresh quotes only.** A recall quote older than a
  day (`RECALL_SHOP_INTERVAL`) is no price: it neither gates recall
  shopping nor raises `recall-unfunded`. When an alternative's quote never
  arrives, the cheapest price she could not pay is still recorded. A
  recall spell costing more SP than her whole bar is not a recall source.

## Home by rod of recall (owner decision, 2026-12-11)

Every errand starts from her savebed, and each trip there was a walk:
the recovery walk home, which also serves the cure-funding farm's break
home for its errands, the errand trip home from a farm
([ROUTING 1.13](docs/ROUTING.md)), and the walk home before farming
(`farm_home_first`). Recall was used only in emergencies. Sera now
carries a rod of word of recall, and the owner asked: "she has a rod of
recall now but does she use it? That would be a great replacement to the
wand of recall. It would cut her trips to her apartment/town
substantially". The decision was: "Rod only, wands for emergencies".

- **A ready rod replaces the walk.** Each of those walks
  (`recall_home_walk`) first asks her farm task's recall bookkeeping for
  a trip home (`FarmTask.start_recall_home`). It uses a rod of word of
  recall among the emergency candidates: paid, identified, uncursed, and
  not within `RECALL_DEVICE_RETRY_SECONDS` of saying it cannot fire
  (`home_recall_rod`). It never uses a wand or the spell. A rod regains a
  charge every few seconds (`types/rod.c`), while a wand's charges are
  finite and the spell spends the mana her heals need, so both stay for
  emergencies. The way back out to a farm is still walked.
- **Only out of combat.** She recalls only when all of these hold:
  - no recall is under way, each step judged by its own window. Older
    bookkeeping (say a landed emergency recall's) is left over, not under
    way. An emergency recall any task confirmed in the last 30 s does
    count as under way: the server would build a second force beside it;
  - no hostile contact in the last 10 s;
  - no threat within 4 tiles as `transit_threat_count` counts them: the
    engaged target, a creature hitting her, or one within its detection
    radius. An outclassed passer-by, which the walk leaves alone, counts
    too, while it is in that range and for 10 s after its hits: the rod
    waits until she has left it out of that range. A passer-by that
    follows her and keeps hitting her holds the rod off for that walk
    (an accepted limit: she is not out of combat);
  - not on a square or map known to block magic (`spell_blocked_here`).

  `recall_home_blocker` checks these, and the walk never asks in the
  middle of a ship captain's dialogue. While one of them stops it, she
  walks and the walk asks again every `RECALL_HOME_RETRY_SECONDS` (3 s),
  so a walk that began just after a fight still recalls once the contact
  has aged out. Autoplay hands over 5 s after a fight, and contact counts
  for 10 s. On her savebed's own map she walks the rest, the short way to
  the bed.
- **The emergency recall's own machinery.** The rod is readied and fired
  as in an emergency (`_fire_when_recovered`). The fire waits for her
  action timer in recall mode (`recall_waiting`, so nothing swings or
  casts), and counts only once the server answers "You feel a force
  starting to build up inside you." While the rod is readied, fired and
  in flight she holds where she stands, as recovery's own hold does:
  recall mode first (`recall_pending_step`). Under contact she then heals,
  takes the low-health retreat or defends as on any walk, except that no
  passer-by is left alone while she holds (`passers=False`): the force
  lands however she moves or is hit. Otherwise her safety policy runs.

  A recall in flight holds off an emergency one for
  `RECALL_IN_FLIGHT_SECONDS` (30 s), since that would bring her to the
  same bed. Its confirmation is not an `emergency-recall` decision, so the
  failure review never sees it. When the emergency recall's own
  bookkeeping expires the trip home's recall, or starts one of its own,
  the trip's recall ends there (`recall-home-dropped`). That emergency
  recall counts as one.
- **Landed, the walk is done.** Back at her savebed (within 2 squares)
  the walk completes without a further step, recorded as `recall-home`
  with the map she left and the rod. Nothing of the trip holds the
  emergency recall back afterwards: its in-flight guard is cleared on
  landing. Home by a death while the force built is no trip by recall.
- **Otherwise she walks, as before.** She walks on and records
  `recall-home-dropped` with the reason when a recall:
  - is refused ("Something blocks your spell.", or a rod that "whines");
  - goes unanswered within `RECALL_CONFIRM_SECONDS`;
  - doesn't land within 30 s of building;
  - doesn't land within `RECALL_HOME_TIMEOUT_SECONDS` (45 s) in all.

  A walk fires at most one recall. A rod that whined gives way for
  `RECALL_DEVICE_RETRY_SECONDS` (20 s) only, as in an emergency. A force
  that fizzles shows only as no landing: the server checks her square
  when the force lands, and tells the force, not her.

  Recovery's ordinary walk, which follows a strict walk that found no
  route, carries on the same trip and its rod. The rod goes before that
  walk's plan probe and its rest before a hazard crossing, since there is
  no crossing to rest for if it lands. A walk that lands drops whatever
  route plan it had begun on the worker.
- **Counted against the walks.** A trip home walked counts when it
  arrives (`home-walk`), with why no recall took her: the last thing that
  stopped it, or "the recall failed". Any of these counts for nothing:
  - a walk that fails;
  - home by a death (a respawn at the bed), or by an emergency recall on
    the way or still in flight as the walk began. Rarely, a real walk
    after an emergency recall that fizzled goes uncounted too;
  - a few squares back to the bed on its own map.

  `home_trips_total{how}` counts `recall` against `walk`, so the
  owner can see the saving.
- **Not covered.** The care-crossing staging walk to her savebed, a short
  redirect inside an essential trip that waits there for full HP and SP
  (`NavigateTask._begin_care_staging`), still walks.

### Town trips home first when shorter (owner decision, 2026-12-11)

The farm circuit's town trips (the bank, junk sale, shops, smiths, the
temple, her apartment chest, and the like) are planned from where she
stands, so they never went via her savebed. The owner chose "Recall first
when shorter": before such a trip, if a rod is ready and the trip from her
savebed is the shorter, she recalls home first and walks from there.

- **Which trips.** Each maintenance trip the circuit starts as a walk
  (`RECALL_FIRST_SERVICES`, the walk to bind a bed nearer the farm
  excepted; the upgrade shopping sweep, capability uses and the ship key
  task are no walks)
  is considered once, on its first tick under way (`_arm_recall_first`,
  `recall_first_walk`). Recovery's trips run through the same path, but
  they start at her savebed, so there is nothing to compare.
- **When.** She must have a ready rod (`home_recall_rod`) and stand on the
  map the trip was armed on, off her savebed's map and off the trip's
  destination map. An essential one of them (food, the cure, depletion,
  its funding) walks at once, without waiting for a comparison. Only when
  it finds no route from where it then stands is it compared, once, before
  it fails: live, on 2026-12-25, every way out of the sewers crossed maps
  such a trip avoids, and she stayed ill for over two hours. Wands and the spell are
  never used.
- **Errands too.** The walk after something she read (`lead-errand`) goes
  home first by the same rule; before, 47 of 55 in a day and a half were
  put off, most of them begun in the sewers or another tunnel. Its check
  for recent deaths and lost fights covers the way from her savebed too.
- **The comparison.** The trip is planned and priced twice on the planner
  worker (`_recall_first_costs`): from where she stands, and from her
  savebed as if she stood there with nothing in view. Each plan uses its
  own copy of the trip and of her planning client, and each route is
  priced in steps by the walk cost route variety uses (`_walk_cost`). For
  an apartment bed the trip from home starts at her recorded return from
  it (`_recall_first_origin`, as `route_death_origin` judges): the graph
  gives an apartment an exit to every entrance in its region. Without a
  recorded return there is no comparison. She holds while it runs, as for
  a trip's own first plan, and a path the trip had already sent is
  stopped. A trip dropped meanwhile cancels it.

  She recalls first when the walk from home plus the recall's own time
  (`RECALL_FIRST_SECONDS`, 15 s, in her steps by
  `route_costs.seconds_per_tile`) is shorter than the walk from where she
  stands. She also recalls first when only her savebed has a route: a
  strict trip refused from the farm (ROUTING 1.13) may plan from town.
  The verdict is recorded as `recall-first` with both walks, and kept
  `RECALL_FIRST_VERDICT_SECONDS` (30 min) for the same start, trip
  (destination, strictness, hazard fallback), depletion state and
  savebed: her circuit goes to the same services from the same farm.
- **The recall.** It is the trip home's own (above): out of combat, held
  where she stands, the emergency recall's machinery. When the rod can't
  fire yet (a fight just ended, a threat near her), the trip waits up to
  `RECALL_FIRST_WAIT_SECONDS` (15 s), then walks. Once it lands, recorded
  as `errand-recall`, the trip plans again from her savebed. A recall that
  is refused or doesn't land leaves the trip to walk from where she
  stands. Each of these is recorded as `errand-recall-dropped`, apart from
  a walk home's `recall-home-dropped`. A trip fires at most one recall.
- **Counted.** `home_trips_total{how="errand"}` counts these recalls.
- **The cost.** A compared trip plans twice more on the worker: from
  where she stands (repeating the trip's own plan) and from home. When
  she recalls, the trip's plan from the farm is dropped and it plans once
  more from home: four whole-world searches in place of one. A kept
  verdict saves the comparison for 30 min.

## An unaffordable cure is never a blocker (owner decision, 2026-11-23)

Live, on 2026-11-23 (v1.92.0), depletion 7 held farming. The cure cost
2,865 copper, she had 2,245 with her bank balance, nothing she carried
would sell, and the chest trip that would have funded it failed
("storage container contents did not load"). The `cure-unfunded` alert
went critical and she parked at her savebed for good: the same deadlock
as the recall one above. The owner's decision: an unaffordable cure must
not block her either.

- **Farming funds it.** When the recovery phase, at her savebed, finds
  depletion due, the cure short of her wallet and known bank balance (the
  funding path's own measure, `_cure_shortfall`, with no margin), and no
  funding trip to start (identify-all, junk sale, deposit and the chest
  trip each found nothing or failed and wait their retry), it records
  `cure-funding-farm` and ends. While that runs (`cure_funding_farm`),
  `farming_unsafe_reason` lets her farm. An unknown bank balance never
  starts it: the bank visit comes first.
- **A careful farm.** It follows the analyzer's safety ranking alone,
  never the chosen objective, by the ordinary rules (quarantine, route
  deaths, kit hazard), except that when every usable spot is hazardous for
  her kit it does not farm the least dangerous one but waits (the
  2026-11-17 spiral farmed exactly that fallback). It takes only a spot
  with a safe approach (never `risky_approach`) whose analyzer danger is
  under half her maximum health (`FUNDING_FARM_DANGER_SHARE`) and under
  every ranked spot rated hazardous for her kit (the kit hazard's own
  three-failure rule), whether or not that spot is quarantined or behind
  a route death: the spot her kit just failed on still says what is too
  much. Of the spots left it takes only those that pass the encounter
  verdict, else the safest warned one that is not deadly
  ([the encounter verdict](#the-encounter-verdict-owner-decision-2026-12-05)).
  With none left, it waits. Single failures never cap anything;
  they only order the rest: the spot with the fewest recent failures
  comes first (`recent_kit_failures`: her failures in the kit window,
  24 h, with the kit hazard's kit matching, any cause, emergency recalls
  on the way included, each counted for the maps of its spot's record and
  for the map it happened on). Then the safest, then the least dangerous
  by the analyzer's own danger, not the safety view's order. That score
  is her maximum health over a spot's danger, capped at 1, so every spot
  under her health ties, and the analyzer orders the ties by its balanced
  score. The safety view is therefore kept 250 deep
  (`FarmAnalyzer.SAFETY_TOP`; the other views keep 40, at most three
  circuits of one area: see the Old Outpost stall).

  The funding farm skips the depleted strict town check
  (`town_safely_reachable`), which is statically unsatisfiable in the
  east: every way back from the eastern candidate maps crosses a content
  pack-hazard map (`_known_pack_hazard_maps`), so the check only walked
  her down the list one spot per tick before falling back to the first.
  Her strict town trips from the farm fail for the same reason; she goes
  home for them (below).

  A pack smaller than eight (`PACK_TRIVIAL_MAX`) counts only spawns
  that can hurt her. One whose authored level is at most a third of hers
  (`PACK_TRIVIAL_LEVEL_FRACTION`) does not join it, while a spawn with no
  authored level, or one whose level is rerolled from the map's
  difficulty (only its archetype's level is known), always does. While
  she is depleted to the temple cure's line (`pack_fragile`, the same
  test as `depleted_for_temple`) every spawn counts, as it does in the
  strict town-reach check the farm ranking uses; a point or two from one
  death does not wall her off from the towns again. Live, on 2026-12-07
  (v1.134.0, level 45), the level 13 to 15 crocodile and frog packs
  (three and five) on `world_6_50` and `world_5_51` closed every strict
  route to Brynknot's bank and shop, so she could neither sell nor bank
  and stayed encumbered at 123.9 of her 140 weight limit. At level 45 the
  gate drops 27 of her 128 pack-hazard maps; the dense tunnels under Fort
  Sether stay.

  Live, on 2026-11-23 (v1.96.0, level 36, 322 health), 126 of the 199
  ranked spots tied at 1, and the first 40 were all Burnt Forest
  permutations (danger 71 to 126). Each shared a map with the circuits
  where she had three or more pack and out-damaged failures that night,
  so the kit hazard rejected all 40 (the 04:08 death quarantine and the
  route deaths had expired), and she waited for a spot ("no farm spot is
  usable yet"). Equally safe spots with far lower danger, the Underground
  City's outer maps, Hemlock Cave and Eld Woods Island (danger 36 to 66),
  ranked 60th to 125th. In a replay of that state with her keys, the cap
  is 49.1 (the least dangerous hazardous Burnt Forest circuit); the orc
  pack recall at the Underground City entrance at 02:43 puts Hemlock Cave
  (35.8) ahead of the entrance (35.7), and four route recalls on
  `world_15_74` put it (31.2) behind both, so she farms
  `hemlock_cave_0102` (danger 35.8, monsters level 29 to 32). Every other
  rule still applies, so a spot that just killed her, or one hazardous
  for her kit, is never taken. The deeper view also reaches the depleted
  fallback outside the funding farm (parked, or farming by hand): safety
  spots ranked 41st to 250th are tried, in rank order and with the strict
  town check, before the chosen objective. The analyzer should break
  those ties by danger itself; until it does, this keeps the funding farm
  off the deadliest tied spots.

  It makes no optional trip (savebed rebinding, upgrade, spell, utility
  and recall shopping, the ship key, freeing cursed gear at a temple) and
  no trip of its own (docs/AUTOPLAY.md). The one
  exception is the [healing-potion restock](#healing-potion-restock),
  which otherwise waits while depletion is due: a depleted farm without
  heals is the 2026-11-17 death spiral. On the funding farm it buys only
  up to `HEAL_RESTOCK_LOW` (2), the least that makes her prepared, and
  takes only a strict route, deferred (`heal-restock-deferred`) when
  there is none. The unprepared hold and the circuit's maintenance trips
  (food, bank, identify, storage, junk sale, the chest) run as ever.
- **Home for errands.** A strict town trip that cannot start from the
  funding farm's spot (a bank deposit, junk sale, identify-all or the
  apartment chest refused for want of a strict route, or a deferred heal
  restock) sends her home (`cure-funding-farm-home`,
  `send_cure_funding_farm_home`). Meanwhile `cure_funding_farm` is false,
  so farming is unsafe ("home for errands from the cure-funding farm"):
  autoplay hands over to recovery as usual, which walks her home and runs
  its funding errands (identify-all, junk sale, deposit, the chest's
  funding trip) from her savebed. With none left to start and no trip
  under way, the same farm resumes (`cure-funding-farm-resumed`), its
  start and deaths kept. The heal restock and the apartment storage trip
  are not recovery errands, so on resuming the strict-route retries of
  the trips a break is for (heal restock, sale, deposit, identify-all,
  storage; `CURE_FUNDING_FARM_HOME_TRIPS`) are cleared: the circuit's
  first maintenance ticks run them from her savebed, where strict routes
  exist, before she walks out. Longer backoffs, such as a full chest's
  6 h or a failed trip's, are kept. A break lasts at most
  `CURE_FUNDING_FARM_HOME_SECONDS` (30 min), and another starts no sooner
  than that after one began: a refusal meanwhile keeps the trip's own
  retry. A break that completed no town errand (sale, deposit,
  identify-all, storage, or a heal restock that bought something) since
  the break before is
  fruitless; after `CURE_FUNDING_FARM_HOME_FRUITLESS` (2) fruitless
  breaks in a row she stops going home for the rest of that funding farm
  (`cure-funding-farm-home-given-up`) and farms on, with the warning
  `funding-farm-town-unreachable`. A new funding farm starts afresh. The
  break state is in memory only. Its `cure-unfunded` alert is a warning.
  Live, on 2026-11-23, no town service was strictly reachable from
  `hemlock_cave_0102`: from the farm she could never sell, bank or
  restock heals. Her other farms go home for such a trip too, through
  autoplay's errand trip home ([ROUTING.md](docs/ROUTING.md) 1.13).
- **Until she can pay.** Affordability is read live on every tick: as
  soon as the coins she carries, or they and her known bank balance, pay
  for the cure, farming is unsafe again,
  autoplay hands over to recovery as usual (essential trips and a farm
  fight finish first) and recovery takes her to the temple. Autoplay
  records `cure-funding-farm-funded`, but the farm and its deaths stay
  until the cure: should she drop short again before the temple, she
  farms on with the same count. It ends (`cure-funding-farm-ended`) once
  depletion is no longer due (the client's own depletion reset ends it
  too, even while autoplay is stopped), or
  `CURE_FUNDING_FARM_KEEP_SECONDS` (24 h) after it was funded without a
  cure. Only then is a later shortfall a fresh decision.
- **No death loop.** A death while funding is no reason to stop: depletion
  is already due, and the fee grows only with her level (65 copper a
  level, `_depletion_service_cost`), not with the points. After
  `CURE_FUNDING_FARM_DEATHS` (3) deaths since the start she stops,
  autoplay records `cure-funding-farm-backoff`, and recovery parks her
  with the critical alert again. Only after
  `CURE_FUNDING_FARM_BACKOFF_SECONDS` (24 h) may another funding farm
  start, with its deaths counted afresh.
- **Persisted, so it survives Stop and restarts.** Its state is her
  character memory (`GameState.cure_funding_farm_*`: start, deaths
  counted and up to when, when it was funded, backoff end), not the bounded
  decision history, from which a long farm's start and deaths would
  scroll out. Deaths are counted from the `death` decisions and folded
  into the persisted count every autoplay tick. The `cure-funding-farm`,
  `cure-funding-farm-funded`, `cure-funding-farm-ended` and
  `cure-funding-farm-backoff` decisions are its audit trail.
- **Alerts.** While she farms for it, `cure-unfunded` is a warning naming
  both amounts and her deaths while funding; it is critical again while
  no farm spot is usable and she waits for one (an explained wait, so no
  `stuck` alert), and while she parks after the backoff (with the time to the next try). Operator assist is
  unchanged and still offered in the text.

## Healing-potion restock

Live, on 2026-11-22, Sera died at critical health with no usable heal: no
trip bought healing items, and being unprepared only made her rest. The
farm circuit now restocks them (`FarmCircuitTask._needs_heal_restock`),
so she is rarely without a heal:

- **When.** From level 18 (`RECALL_REQUIRED_LEVEL`, where being out of
  heals and recall starts to hold her), when she carries fewer than
  `HEAL_RESTOCK_LOW` (2) usable healing consumables (`heal_consumables`):
  identified, paid, neither cursed nor damned potions and balms named like
  the heals her safety policy applies (`healing_patterns`), and scrolls
  only while she has both literacy and wizardry spells, which reading one
  needs (`types/scroll.c`). Her safety policy uses the same test
  (`usable_heal_item`) for its heals, so she is "unprepared" exactly when
  the restock sees no heal: an unreadable scroll, an unpaid, cursed or
  unidentified potion or a spellbook is no heal to either. Healing spells,
  rods and wands are not counted, on purpose: the restock is the backup
  for when her SP or charges run out. Not with depletion due (the recovery phase
  comes first), except on the cure-funding farm, not above the food trips' load limit (80 % of her carry
  weight), and only with the money for one item plus the 1,000 copper
  reserve (`HEAL_RESTOCK_RESERVE`): with a healing quote from the last day
  (`heal_restock_quote`, vendor quote `heal-restock`), its price plus the
  reserve; without one, 1,250 copper to go and look.
- **Where.** The nearest merchant that may sell her one
  (`heal_restock_vendors`): authored healing stock she can use (the
  Asteria merchant's scroll of minor healing) before stock rolled from
  `random_potion` (balms of minor or greater healing), a route over its
  budget after every other, as recall shopping ranks its vendors. When
  no route without a threat fallback reaches one, as from the Burnt
  Forest and Brynknot (Asteria lies behind the crocodile road), the same
  ranking runs over routes that need the hostile-transit fallback, which
  recall and utility shopping's trips may also take; a merchant no route
  reaches at all is never chosen. Out of heals and recall
  (`out_of_heals_and_recall`), such a hostile-road trip departs only at
  full HP and SP, checked once before it sets out (no re-wait when its
  route is re-planned). Until then the farm pulls nothing new
  (`FarmTask.rest_for_departure`, combat off once per rest; whatever is
  beside her or coming at her is still fought), the trip is re-planned
  every 30 s, and after 10 minutes without getting full she backs off for
  two hours. A rebuilt circuit keeps the 30 s re-plan pause but starts
  the ten-minute wait afresh (a recovery phase in between would otherwise
  count against it). The wait ends without a backoff once the restock is
  no longer due, and is an explained wait for the dashboard's stuck
  alert. After a fight during the rest, combat off is sent once more.
  The walk keeps the trip's safety policy (heal at 85 %, flee at 70 %).
- **What.** `BuyHealingStockTask` asks the price of every healing choice
  she can use and buys up to `HEAL_RESTOCK_TARGET` (5) of the biggest
  heal she can pay for (`heal_estimate`: the server's minor and greater
  healing rolls at the item's level), then of the most heal per copper,
  as many as the reserve leaves: greater healing before minor
  ([heals and pulls](#heals-and-pulls-2026-11-25)), spending at most half
  of her money above the reserve (`HEAL_RESTOCK_SPEND_SHARE`; always
  enough for `HEAL_RESTOCK_LOW` of the cheapest, so the cap never causes
  the day's backoff and reaching the low mark never costs more than
  that), so a later depletion cure stays affordable. On the cure-funding farm it buys the most heal per copper
  instead, with no cap. On a dangerous spot she buys up to
  `HEAL_RESTOCK_DANGER_TARGET` (10). The merchant sells at
  most what it stocks, so what arrives is counted: each purchase record
  says that many, the bank reservation for the rest is given back, and
  the next best choice she can still pay for makes up the rest. The
  cheapest price is recorded. A merchant answer that she cannot carry
  them ends it at once.
- **An optional trip, not an essential one.** It never crosses an owner
  block, keeps the errand budget and planning with the safety λ, and is
  dropped when farming turns unsafe (`DROPPED_AT_HANDOVER`). Being without
  a heal is when trips are most dangerous, so making it essential (care
  crossings and route overrides) would send her through the worst routes
  exactly when she can least afford a fight.
- **But the unprepared hold does not hold it.** It is the cure for being
  unprepared, so it is the one optional trip that may start while the
  hold holds, on stricter rules: only by a strict route (`strict_safety`,
  no hostile-transit fallback), and only from its flee threshold (70 %
  HP) up; below that the farm's unprepared rest regenerates her first.
  With no strict route she tries again after 10 minutes
  (`heal-restock-deferred`), not a day. Once the hold's ten minutes run
  out, it goes like any optional trip, ahead of the others. Prepared (a
  ready recall, SP for a healing spell, or 90 % HP), it is an ordinary
  optional trip. Never while depletion is due, except on the
  [cure-funding farm](#an-unaffordable-cure-is-never-a-blocker-owner-decision-2026-11-23).
- **No loops.** A merchant with no healing stock she can use, stock that
  ran short of the low mark, or no merchant at all backs her off for a
  day; a failed trip (she could pay for none, a route declined, a
  dialogue that did not answer) for two hours. The backoff and its reason
  are kept in her persisted state (`heal_restock_note`,
  `heal_restock_retry_until`), recorded once as `heal-restock-backoff`,
  and shown on the dashboard as the `heal-restock-unavailable` info
  alert while she still lacks heals. A purchase that reaches the low mark
  clears it, and the next restock waits at least two hours
  (`HEAL_RESTOCK_MIN_INTERVAL`), without an alert: at high level one fight
  can use all five, and restocking at once would empty the merchant's
  stock in back-to-back trips. A strict route over its budget is
  declined like any optional trip's and counts as a failed trip (two
  hours).

## Heals and pulls (2026-11-25)

Read from her post-mortems and journal on the Burnt Forest (v1.106.0):
charred treants (level 31-40, about 370-430 health, no spells, slow)
cost her about 150 of her 356 health per kill. She had bought five
scrolls of minor healing and no potion, all three recall wands were
empty, and after a kill she pulled the next treant hurt, often with
another one beside it.

- **Real heals first.** The heal restock buys the biggest heal first
  ([What](#healing-potion-restock)): a potion or balm of greater
  healing (about `2*rndm(4, 5+L)+12`) before minor healing. In content
  the only authored healing stock is the Asteria merchant's scroll of
  minor healing; balms and potions of greater healing come only from
  the `random_potion` rolls of that merchant and of Greyton's Leria, so
  a rolled one is often a single item, and the scrolls make up the rest.
  On a spot whose analyzer danger (the health one kill costs) is at
  least `DANGEROUS_SPOT_SHARE` (30%) of her maximum health she stocks up
  to `HEAL_RESTOCK_DANGER_TARGET` (10) instead of 5.
- **Potions in melee.** Her safety policy orders her heals
  (`SafetyPolicy._heal_order`). A spell, rod or wand comes first,
  saving the consumables, except when it is truly critical
  (`potions_first`): under attack (a hit or miss in the last 5 s) at or
  below the lower of her flee threshold and 60% (`POTION_FIRST_HEALTH`),
  or at or below the flee threshold with two or more attackers on her:
  monsters of a kind hitting her within 2 tiles, each counted once (three
  treants of one name are three), or two or more kinds in the hits.
  Accepted: a ranged attacker farther off counts only by its kind.
  An adapted flee threshold reaches 89%, and one treant there is what
  the spell is for; drinking from 89% would use about four potions a
  kill. Then potions, balms and scrolls come first, the biggest heal
  first: applying one
  waits for no action timer, while a cast waits for her swing
  ([heals in melee](#heals-in-melee-2026-11-23)). Under attack, a
  healing spell she lacks the SP for gives way to the next heal, so a
  carried potion is used when her SP runs out; before, the spell's place
  in her inventory decided, and an unaffordable spell first meant no
  heal at all. Out of combat it does not above the lower of her flee
  threshold and 60%: she regenerates (an adapted flee threshold can be
  89%, and a rest there must not drink her stock). Below that (broken
  away at 30% with no SP, say) the potion is used.
- **Recall charges.** Word of Recall comes only on wands and rods
  (`spellist.h`), and only the Asteria sage rolls wands; at about 96
  silver she could not afford one. The recharge spell works from a
  scroll (`types/scroll.c`, `spell_effect.c` `recharge`), and scrolls
  of recharge are rolled in `random_scroll` stock (the sage's and
  Greyton's Nuzem). With an identified recall wand known empty, and the
  skills to read a scroll, recall shopping now also buys a scroll of
  recharge, after any recall device the merchant has
  (`_empty_recall_wand`). Buying only the scroll is not buying a recall:
  it starts no daily check and keeps the recall note, and while she
  carries a usable scroll for an empty wand recall shopping waits for
  the farm to read it, for at most three hours
  (`RECHARGE_READ_WAIT_SECONDS`; on a no-magic map she cannot), and then
  looks for recall stock only. Accepted: the wait is kept by the farm
  circuit, so a new autoplay run starts without it. On a quiet farm tick, never on a square that
  blocks spells, she marks the empty wand, waits for "Marked item"
  (marking toggles, so "Unmarked item" marks it again), and reads the
  scroll (`FarmTask.recharge_recall_wand`, recorded as
  `recall-wand-recharge`). Only answers naming that wand count. A wand
  that glows has its charges read again by examine, and once it shows
  charges the recall note clears; one in six explodes, and a wand still
  empty or gone lets recall shopping run again. An attempt with no
  answer waits 1, 2, then 4 minutes, and after three the scroll is given
  up (`RECHARGE_SCROLL_ATTEMPTS`), so another may be bought. The count is
  kept per item tag for the session, so a relog starts it afresh
  (accepted). The wand's name is kept from the mark, since an exploded
  wand is gone before its answer is read. Reading and
  buying use the same test for a usable scroll (identified, paid,
  neither cursed nor damned: `usable_recharge_scroll`). Recall stays an
  opportunity, never a precondition
  ([owner decision, 2026-11-22](#a-working-recall-is-never-a-blocker-owner-decision-2026-11-22)).
- **Rest between pulls.** A kill that cost at least
  `PULL_REST_KILL_SHARE` (30%) of her maximum health, from her health
  when the fight began, is recorded as `costly-kill`. After one, and
  before every pull on a dangerous spot (the farm circuit passes the
  analyzer's danger as `FarmTask.spot_danger`), she pulls nothing new
  until she is back to `PULL_REST_HEALTH` (95%) and, with a healing
  spell, half her SP (at least three casts). She rests where she stands
  with combat off (`pull-rest`, once per rest); whatever comes at her is
  still fought, and while a rest is due (`pull_rest_due`) the circuit's
  dwell does not move her to the next leg (maintenance trips may still
  go). A rest interrupted for more than a second turns combat off and is
  logged again. `PULL_REST_LIMIT_SECONDS` (5 minutes) after the first
  rest since the last kill, interruptions or not, the rest is given up
  until the next kill, and the dwell no longer waits for it. Once she is
  rested the clock is cleared, so a later rest gets its full limit. A fight that ends without a
  kill (released, abandoned or vanished) is not measured.
- **One at a time.** When she chooses whom to pull (nothing engaged and
  nothing within two tiles of her), a target at least
  `PULL_ISOLATION_TILES` (4) from every other monster in view comes
  before a nearer one beside others (`FarmTask.isolated_target`); named
  priority targets still come first, and a farm casting Firestorm,
  which strikes a pack, keeps picking the nearest. Accepted: the walk to
  an isolated target may pass near others; the pull squares and the
  lone-pull checks still apply.

Accepted limits: the kill cost is net of the heals in the fight, so a
fight her heals kept even is not costly; a recharge scroll is a rare
roll, so recall shopping may still find nothing for a day.

## Critical escape on a walk (2026-11-22)

The death that led to the unprepared rest above, read from her post-mortem
and journal (v1.87.0): starving (food 0, nothing to eat, "no temple priest
is reachable"), with 2 of 82 SP and no recall, she was on the
mana-crystal-upgrade errand's defended walk (`NavigateThenTask`, safety
thresholds 85 % heal and 70 % flee). From 23:30:37 UTC she logged
"critical health ... and no usable heal" every 2 s while she went on
through the Old Outpost from 69 % to 1 %, hit about every 15 s. Two gaps:

- Starving with nothing to eat makes resting futile, so the walk's
  low-health hold let her walk on (`starving_without_food`). That also
  skipped its retreat: she walked on among the troll guards instead of
  away from them.
- Her last 12 s, at 7 % down to 1 %, she stood in a doorway of
  `old_outpost_0202` (17, 9) choosing two diagonal retreat steps in turn
  every half second (`navigation-retreat-choice`, directions 4 and 6),
  neither of which landed. `_retreat_step` replaced a step in flight with
  a new one before `movement_ack_timeout` (at least 1.5 s), so neither was
  ever learned as blocked.

Now, on a defended walk:

- **A retreat step waits for its answer.** While one is in flight,
  `NavigateThenTask._retreat_step` (and `_unseen_attacker_retreat`, which
  shares its bookkeeping) waits for it, as the farm's
  `retreat_ack_pending` does. A step still where she sent it at the
  acknowledgement timeout is learned as blocked, and the next choice is
  another square. Once she stands anywhere else (pushed, teleported, a
  map change) the step is forgotten, not learned. A learned square is
  tried again after `RETREAT_BLOCKED_SECONDS` (30 s), and forgotten on
  another map. This is a fix for every caller of the walk's retreat: its
  own defence (`_defend_while_navigating`, on its own walk and as the farm
  circuit's transit legs, route-death hold and failed-route escape, and the
  recovery phase's defence call it) and the circuit's failed-route escape,
  which calls `_retreat_step` directly.
- **Critical escape.** Only on a walk's own tick (`own_walk`), and not on
  a farm circuit's transit leg (a walk whose task is a `FarmTask`), which
  keeps its defence unchanged. While she has neither a usable heal nor a
  ready recall (`out_of_heals_and_recall`), from the safety's flee
  threshold, with an attacker within 4 tiles on her (a hit in the last
  3 s, or one within 2 tiles), she runs, starving or not: combat off, no
  pull, recorded once per escape as `navigation-critical-escape`. Before
  it come only the safety's heal and food (`SafetyPolicy.enforce`; a heal
  or meal just sent holds the escape for that tick) and the transit
  hold-fire release of an engagement. The step must take her farther
  from the nearest attacker (`gain_only`); among those, the usual retreat
  ranking chooses, open continuation first. An equal-distance step does
  not count: in a pocket it shuffled her between two squares beside a
  troll that stood still, combat off, never fighting.
- **No re-engaging until recovered.** The escape holds until she is above
  the safety's heal threshold, or has a heal or a ready recall again, and
  ends when the walk starts again. Until then she keeps running from an
  attacker on her, and closes no gap to a creature more than 2 tiles off.
- **Cornered keeps its defence.** With no step that gains distance the
  escape does not act, and the walk's defence decides (the cornered fight
  among them), against the closest attacker rather than a committed one
  farther off. The safety's low-health hold, whose equal-distance steps
  would shuffle her beside the attacker with combat off, stands aside
  meanwhile.

Accepted limits:

- once no attacker is on her, the walk's hold and route go on as before.
  Starving with nothing to eat she does not rest, so the route can lead
  her back past the attacker she escaped; giving up an errand to go for
  food is not part of this change;
- the escape sees only creatures within 4 tiles: a ranged attacker
  farther off, or one she cannot see, does not start it.

The farm map's own retreat (`FarmTask.low_health_retreat`, the cornered
breakout and the pursued stand) is unchanged here; an earlier attempt to
change them, during the review of
[pull request 117](https://github.com/atrinik/playtester/pull/117), spawned
edge cases and was reverted. Only the narrow
[heals-losing disengage](#heals-losing-on-the-farm-2026-11-23) and the
[caster and pocket rules](#casters-across-a-seam-2026-11-23) below touch
it.

The server hides some enclosed squares, even beside her. When the one she
fights on a farm has struck her from out of view for 10 seconds, and she is at
or above her heal line with heals keeping up, she forgets it
(`unseen-opponent-released`): she fights what she sees, or patrols on.

## Heals losing on the farm (2026-11-23)

Read from her post-mortem, decisions and journal (v1.88.0, Burnt Forest
circuit, `world_18_73`): charred treants, level 37 and slow
(`treant_evil`, speed 0.048), took her from 89% to 19% in about 10 s,
with three of them in view (`farm-pack-split`) and two at a time beside
her late on. The circuit's adapted margins (flee 89%, heal 98%) put the
whole fight below the flee threshold, where the farm heals first and
retreats only on ticks without a heal. For the last 28 s she cast minor
healing (12-26 a cast) every ~2 s and held between 19% and 39% (62-128
of 322), while three `pursued-stand`s at 38-39%, above the 35% stand
floor, turned her back into melee. `healing-outpaced` had fired once, at
90%; below the flee threshold it does nothing. Her retreat steps mostly
gained a tile (`separation=2`), but each heal and stand in between let
the treants close again; with two of them on either side the last steps
could not gain (`separation=1`). One 66-damage burst
from two treants then killed her at 52 HP; depletion went from 0 to 7.

Now, on the farm map:

- **Heals losing** (`heals_losing`, over `OUT_HEALED_WINDOW_SECONDS`,
  12 s, from the first heal in it on): three heals with the hits since the
  first at least what the later ones restored, or four heals that never
  lifted her above `OUT_HEALED_CEILING` (50%, from her vitals samples; no
  samples, no stall). It counts only from the flee threshold down and
  under hostile contact. A fight her heals win lifts her above the ceiling
  and restores more than she takes, so it never counts.
- **Disengage once** (`FarmTask.out_healed`, recorded once as
  `out-healed-disengage` with the kinds that hit her in the window). It
  holds `OUT_HEALED_HOLD_SECONDS` (8 s) past her last hostile contact
  (a hit or miss within the last 10 s, so up to about 18 s after the last
  one), and ends at once above the heal threshold. While it holds,
  with an active attacker within 2 tiles, the farm's own retreat
  (`low_health_retreat`, `gain_only`) runs before the next heal: only a
  step that takes her farther from the nearest threat counts (the gain
  rule of the walk's critical escape), taken as soon as the previous one is
  answered rather than at the fighting retreat's 2 s cadence, with combat
  off. These steps leave the pursuit count alone. With no such step it
  does nothing, touches no latch, and healing and the usual retreat
  decide, the cornered breakout among them. With no attacker within
  2 tiles she heals as usual. Running never shuts healing out: a step
  unanswered for `OUT_HEALED_ACK_WAIT_SECONDS` (0.75 s), or a usable heal
  with none landed for `OUT_HEALED_HEAL_GAP_SECONDS` (2.5 s) and none in
  flight ([heals in melee](#heals-in-melee-2026-11-23)), lets that
  tick's heal go first, whatever the attacker's distance.
- **No stand while she runs.** The gain-only retreat runs only while she
  has a usable heal (an item, or the SP for the spell). While the
  disengage holds, she has a usable heal and a gain-only retreat found a
  gaining step within `OUT_HEALED_GAIN_SECONDS` (2 s;
  `out_healed_running`), every retreat on the farm map makes no pursued
  stand or pursued cast, a stand already latched ends, and combat stays
  off on each retreat step (`emergency-disengage`). Otherwise (no heal,
  or no way out) the ordinary retreat, its pursued stand and cornered
  breakout among them, defends her as before.
- **Out of her league** (`OUT_OF_LEAGUE_SECONDS`, 10 minutes, kept on the
  client so a rebuilt farm task still knows, and cleared for another
  character): those kinds are neither pulled nor engaged, even within the
  3 tiles where she otherwise fights anything; an engagement with one is
  dropped rather than walked back to. Only one of that kind while that
  kind is hitting her (hostile contact, its name in the hits) is fought.
  A kind matches exactly, by name or visual name, ignoring case,
  underscores and word order: a mark for "rat" is not one for "pirate"
  or "giant rat". Hits are matched by the name in their message: a
  ranged or spell hit may name its missile instead, so a marked ranged
  caster may never count as hitting her and is then not fought.

Accepted limits:

- nothing here feeds the failure review or the farm adaptations: a
  disengage she survives is not a failure, and the review rebuilds the
  farm task. A death still counts as before;
- on a circuit whose only target is that kind, she pulls nothing there
  for those 10 minutes. Since 2026-11-25 she leaves a spot whose every
  resident kind is marked
  ([Learning from deaths](#learning-from-deaths-2026-11-25));
- a burst from full health that ends the fight before three heals is not
  seen; the existing flee threshold and recall handle it.

## Casters across a seam (2026-11-23)

Read from her post-mortem, decisions and journal (v1.98.0, the
Underground City circuit, `underground_city_1_3`): she died at (7, 1) to
three attackers at once, with 565 damage taken in about a minute. The orc
sorcerer did 69% of it (magic bullet 259, its own cleave 132), and she has
no protection against magic. She never fought it: she swung at the orcs
beside it. The facts:

- Orc sorcerers spawn on `underground_city_1_2`, tiled to the north of
  1_3. The room at 1_3 (0-7, 0-1) runs on into 1_2's room at (0-6,
  16-23), where they stand. The farm read caster kinds only from its own
  map's authored list, and 1_3 has none. It also left every creature off
  its own map out of its threats and targets.
- The sorcerer's magic bullet is an aimed projectile. Its hits name the
  missile ("magic bullet hit you"), not the caster. The fight record
  counted no ranged attacker (`ranged_attackers` 0).
- She fought on the room side of the doorway at (8, 1), in the
  sorcerers' line. The corridor side is behind the wall.
- Her retreat steps were clamped to 1_3, so the pocket by the seam was a
  dead end. A pursued stand turned her on three adjacent attackers while
  she was disengaging (`emergency-disengage`, `out-healed-disengage`
  soon after).

Now, on the farm map:

- **Casters across a seam count.** A caster kind is an authored caster
  (`can_cast_spell`) of the farm map or of any map tiled to its sides or
  corners (`area_caster_identities`, through `terrain.tile_directions`).
  This is used for target choice, the stationary-caster orbit and the
  fight record's ranged count (`fight_positions.ranged_attackers`).
- **Caster first** (`caster_first`). A caster is fought before any melee
  attacker, the engaged one included, when it is beside her (across a
  seam too, where it then counts as a threat). It is also fought first
  when it stands within `CASTER_FIRST_REACH` (2) on the farm map and its
  name is in a recent hit or miss, provided the step toward it puts no
  more other hostiles beside her than she has now. A missile's hit
  ("magic bullet hit you") names no caster and switches no target, so
  she does not leave the orc beside her for a caster past the pack. The
  same rank comes first when she picks one attacker among several: the
  first contact she commits to, the pursued stand, the cornered
  breakout's blocker. A breakout or stand latched on a melee attacker
  switches to a caster that comes beside her.
- **Breaking a caster's line** (`break_caster_sight`). One step that
  puts an authored wall between her and the casters she is not going
  for (`wall_covers`). The line is the server's projectile flight
  (`cover_cells`, from the caster), across seams. A wall there also takes
  away the sight a monster needs to cast at all (`monster_cast_spell`,
  `server/src/types/monster.c`). Doors do not count, because orcs open
  them. Its gates:
  - an aimed spell hit in the last `COVER_HIT_SECONDS` (12 s) that is
    newer than the one her last cover step answered, so an old hit never
    starts another;
  - `caster_first` has no caster for her;
  - her engaged or selected target is no caster she covers from: if she
    is going for it, she goes for it. Cover from her own target alternated
    with the approach to it, step by step (review of
    [pull request 131](https://github.com/atrinik/playtester/pull/131));
  - at most one threat near her (the pack-split retreat's count, within
    4 tiles): with two, that retreat decides, since cover steps between
    its steps only alternated with them;
  - above the tick's flee threshold, with no heal in flight and none due
    (a usable heal at or below the heal threshold), so it never pre-empts
    a heal (`cover_allowed`), and not while she runs from losing heals.
    A safety that tracks its sent heal (`heal_in_flight`, its retry time)
    answers for that; otherwise a heal sent within the heal cooldown is
    in flight.

  The square must have strictly fewer clear lines from the visible
  casters than hers, and no more attackers beside it. Among those squares
  she takes first the one with the fewest lines, then the one fewer melee
  attackers can reach (`terrain.features`), then the one farthest from
  the nearest other hostile. The step is recorded as `caster-cover`, and
  its square is learned as blocked if it never lands. For
  `COVER_HOLD_SECONDS` (4 s) afterwards she approaches and kites no melee
  target: it comes to her. A caster she is going for she still
  approaches, orbits or kites. In the incident pocket she steps
  through the doorway (8, 1) to the corridor side, which neither sorcerer
  can see.

  Bolts that reflect off walls (lightning, negative energy bolt) do not
  follow the straight line past a wall. For them cover rests on the sight
  check alone, which the same wall takes away.
- **A seam pocket is no dead end.** The low-health retreat may step onto
  a map tiled to the farm map, but only when every step on the farm map
  is a dead end (an escape depth under 2) or there is none. The rules:
  - The square must be walkable and unoccupied on that map.
  - From it she must be able to get at least 2 squares away from the
    seam edge (`seam_escape`), since running along the seam is no escape.
  - The step must gain distance from the nearest threat.
  - The square must have no more hostiles within 4 tiles than hers.
  - No second seam step follows within `SEAM_STEP_COOLDOWN_SECONDS`
    (20 s): off the farm map the circuit's walk brings her straight back.
  - The decision is `retreat-choice ... seam=1`.
- **No stand into a losing pack.** A pursued stand that is due, against
  two or more attackers beside her while she is losing, gives way to a
  step that sheds the nearest of them (`pursued-stand-declined`). Losing
  means the retreat's own emergency disengage (at or below the flee
  threshold, short of mana for a heal, or healing outpaced) or heals
  that no longer keep up (`healing_outpaced`). This is the gain-only rule
  of [pull request 120](https://github.com/atrinik/playtester/pull/120)
  and [pull request 124](https://github.com/atrinik/playtester/pull/124):
  an equal-distance step does not count, since it
  shuffled her between two squares beside the attackers. With no gaining
  step she stands as before, caster first, so the declined stand cannot
  ping-pong. The pursuit count goes on, and the stand floor, the
  out-healed rules and the emergency recall are unchanged.

Accepted limits:

- after a seam step she is off the farm map. The circuit's walk
  (`NavigateThenTask`) then takes her back to it, and its own defence,
  not the farm's, handles the attackers that follow; under contact it
  keeps fighting there ([retreat tactics](#retreat-tactics-2026-11-25));
- cover is judged from the authored walls and the casters in view. A
  caster out of view, a summoned or unauthored one, or a door an orc has
  closed again is not modelled. A spell hit with no caster in view
  starts no cover step;
- the failure review still counts a missile name ("magic bullet") as an
  attacker of its own. Out-of-league marks still match only the hits'
  names, as noted above;
- the farm still neither pulls nor walks to creatures across a seam. Only
  an adjacent caster there is fought. One two squares across a seam is
  not, and the cover step treats it like any other caster in view;
- cover steps are judged at their square. She does not plan a path to
  cover, and two casters may leave no square with fewer lines.

## Heals in melee (2026-11-23)

Read from her post-mortem and journal (Underground City circuit,
`underground_city_1_3`, 19:13:27 UTC): in melee with three orcs, about
8 of some 25 minor-healing casts landed and her SP stayed at 82. Each
auto-swing sets her action timer to her weapon speed (2.25 s;
`pl->action_attack`, `server/src/types/player.c`), and
`socket_command_fire` (`server/src/socket/request.c`) returns without a
word while that timer runs. The safety policy healed every
`heal_cooldown` (1.15 s) with combat on, so most casts arrived while the
timer ran, and it counted each one as a heal. Applying an item
(`socket_command_item_apply`, `player_apply`) checks no such timer:
potions and scrolls always went through.

Now (`SafetyPolicy.enforce`, `_heal`):

- **No clear after a heal.** The server drops all her queued commands on a
  clear, so a tick that sent a heal sends no clear after it. On 2026-12-23
  the walk's step away from a dangerous creature (`DANGEROUS_LEVEL_GAP`
  levels above her) still did: with one within two tiles, nearly every
  scroll and cast was dropped for 100 seconds, until she died. She now steps
  away on the next tick, as the walk's other retreats do. The way round a
  pack at an exit waits for the next tick too.
- **Casts wait for the timer.** A healing spell, rod or wand (all sent as
  FIRE) first turns combat off, repeated on each tick of the wait since a
  hit turns it back on server side. Her engine ticks every 0.25 s, two
  server ticks, so a hit just before her timer ran out drew the swing that
  restarted it, and the server dropped the cast that followed: live on
  2026-12-07, 18 minor-healing casts in an hour of pack fights went
  unanswered. So while the cast waits (`heal_waiting`) the combat guard
  (`install_caster_combat_guard`) answers each retarget's target packet
  with combat off as it arrives, keeping the heal's pending restore. That
  narrows the race, but does not close it: her countdown starts when the
  timer reaches her, and her cast goes a margin and up to one engine tick
  after it ends, so a hit from about a round trip before the server's
  timer runs out until her cast arrives still lets the swing win, and the
  dropped cast is retried (`heal-lost-to-swing`, below). The cast is sent only
  once her action timer has run out (`effective_action_time`), plus one
  server tick (`HEAL_TIMER_MARGIN`, 125 ms) since the client's countdown
  can end just before the server's, as the emergency recall does. The
  wait is at most one swing. It is not the heal's tick (`_heal_action` marks only a
  tick that sent a heal or readied its device): callers retreat and step
  away meanwhile, which no timer gates, but while `heal_waiting` holds,
  `low_health_retreat` makes no stand, cornered breakout or pursued cast,
  and the walk's defence holds even when she is starving with nothing to
  eat (which otherwise skips the safety hold), since each fight would
  restart the timer. A rod or wand not yet readied is
  applied once (it readies it; applying it again would unready it), then
  fired by its tag. A potion or scroll is applied at once, with combat
  left as it is.
- **Under attack, the spell before a rod or horn.** Firing a rod or horn
  holds her action timer for its `last_grace` (40 ticks, 5 s), and nothing
  else that waits for the timer can go meanwhile. Live on 2026-12-26 a
  minor healing horn came first in her inventory: about 28 health every
  5.8 s and no cast or swing for 25 s, beside a spell for about 43 every
  1.5 s at 4 SP. Within `QUICK_HEAL_SECONDS` (15 s, as a caster's bursts
  can be 11 s apart) of a hit or miss at her, `_heal_order` puts a spell she
  can pay for first; short of SP the inventory's order decides. After that the order is
  unchanged, so a device still saves SP out of a fight.
- **Combat comes back with the cast.** Right after the fire, combat goes
  back on as it was (with its force flag): the fire set her timer before
  the combat packet arrives, so the next swing follows the cast's
  recovery and she fights back between heals as before. A heal no longer
  needed or usable during the wait (her health over the threshold, no SP)
  also turns it back on; a recall waiting for the timer (`combat_allowed`)
  keeps it off. What to restore is kept on the client, so whichever safety
  policy runs next restores it, the engine's idle one after a task ended
  mid-wait among them. Any other combat-off (a Stop, an operator's task
  change, an autoplay handover, a retreat) drops it: whoever turned combat
  off owns it (the farm turns it on again whenever it fights), and a new
  login starts without one.
- **A heal counts once it lands** (`heal_landed`). The server answers
  every heal it runs, spell, potion, scroll, rod or wand, with "The spell
  heals you for N hp!" (or "The healing spell fails!", `cast_heal`); a
  heal that went to the friendly target she had selected says "The spell
  heals <name> for N hp!" and lands too (`HEAL_ANSWER_MESSAGE`; her own
  health counts still read only heals of her). It is recorded as
  `heal-went-to-target`, since it did not heal her. A potion or scroll is also
  counted when its quantity falls. Only then
  does the cooldown, and the out-healed heal gap, count from it
  (`_last_heal`). A refusal with a word (no mana, a blocked square, a
  device that cannot fire now) waits out the cooldown.
- **The action timer settles each cast** (`heal_timer_answer`,
  2026-12-11). The server sends her action timer only
  when it sets a new one: a FIRE it took, or an automatic swing. A FIRE it
  drops sends nothing. So the first timer update after a spell, rod or
  wand is sent says what became of it (`install_action_timer_log` keeps
  each update as it arrives, since a swing can follow a cast one server
  tick later, before her next 0.25 s tick):
  - one server tick (`HEAL_FAILED_TIMER_TICKS`): the server took a
    healing spell, but it healed no one without a refusal she reads (no
    SP spent, so no spell time). It waits out the cooldown, like a
    refusal (`heal-failed`). A rod or wand adds its own delay whether or
    not its spell ran, so it never answers so: a device that fails
    without a refusal counts as taken;
  - her swing's timer (her `weapon_speed` stat in whole server ticks,
    `swing_timer`): the cast was dropped and her swing answered instead.
    Usually this is the melee race above, accepted with combat on between
    heals: the swing took the server tick her timer ran out, and the cast
    that followed found the timer running again. It is recorded and
    counted as `heal-lost-to-swing` and sent again at the next allowed
    moment, without a cooldown, and is not feedback. In melee a cast
    dropped for another reason (no such spell, a failed skill check) is
    followed by her swing too, combat being back on, and reads the same.
    Those drops do not depend on melee: out of it no swing follows, and
    they show as true drops (below);
  - any other timer, the cast's own (about 9 ticks for minor healing):
    the server took it, and it counts as landed.
  A heal's message comes before its timer (the server sends both in the
  tick that ran it, the message first), so a heal that healed is never
  taken for a swing of the same length. Without her weapon speed a swing
  cannot be told from the cast, and the cast waits for the server's word.
  Only an update within `heal_confirm_seconds` of the send answers it: a
  later one is another action's (her next cast, or a swing after a drop),
  so a heal settled late is never taken for one; nor is an update from
  before the send. While a cast waits for its answer, a fielded cone
  caster's next cone waits too, for up to `heal_confirm_seconds`
  (`cast_timer_ready`), so the cone's timer never answers for the heal.
- **The server says why it drops a cast** (2026-12-21,
  https://github.com/atrinik/classic/pull/702; an older server says
  nothing, and all of the above holds as it was). `fire_refusal` reads its
  words as the cast's answer:
  - "You are still recovering.": her action timer still ran on the server.
    If her swing's timer answered too it is the race above
    (`heal-lost-to-swing`). Otherwise the client's countdown ended before
    the server's: it is recorded as `heal-recovering` and sent again after
    two server ticks (`HEAL_RECOVERING_RETRY_SECONDS`), not after a second
    of waiting for an answer. Combat stays off for those ticks, or her
    swing would take the timer as it runs out. If the heal's own timer came
    too, the word was for an earlier cast and the heal counts as taken;
  - "You don't have that spell or skill." or "You lack the skill to use
    that.": recorded as `heal-refused`, and that heal gives way to her
    others for 20 s, as a refused device does (below).

  The server says it once per action timer, and at most once a second, so
  a cast it drops just after gets no word, whichever cast was told
  (`note_fire_told`, on each server line). After "You are still
  recovering." such a heal (`fire_told_recently`) is recorded as
  `heal-recovering` too, once it has no answer for
  `HEAL_TOLD_WAIT_SECONDS` (0.5 s, longer than a slow round trip), and sent
  again. None of these counts as a silent drop: they count neither towards the `heal_unanswered`
  draft nor towards the server-silence draft, and nor does a dropped cone
  the server said a word about.
- **Only a true drop is feedback.** A heal with no answer, and for a cast
  no timer either, for `heal_confirm_seconds` (1 s) was dropped with no
  swing of hers in the way (an unknown item, a failed skill check, or a
  timer the server still ran): it is recorded as `heal-unconfirmed`, sent
  again at the next allowed moment, without waiting out a cooldown, and
  counted towards the playtester's `heal_unanswered` draft
  (`feedback_producers.py`, five in a UTC day). Swing losses and failed
  casts never count towards it; their counts are in her metrics
  (`actions_total`).
- **Refused devices give way.** A healing rod or wand that "whines for a
  while, but nothing happens" or "is impossible to handle for you" is
  backed off for `RECALL_DEVICE_RETRY_SECONDS` (20 s, the recall's own
  back-off, shared with it), and a wand that "says poof" is known empty
  (`wand_known_empty`; the name in the message must be the wand's). Neither counts as a usable heal meanwhile, so the
  next heal in her pack, her spell among them, heals instead of the
  combat-off wait repeating on a device that cannot fire.

`healing_outpaced` and `heals_losing` (the
[heals-losing disengage](#heals-losing-on-the-farm-2026-11-23)) already
count only the server's heal messages, that is landed heals. The walk's
[critical escape](#critical-escape-on-a-walk-2026-11-22) runs only with
no usable heal, and reads `_heal_action` only to leave the tick of a heal
to it. Accepted limit: casts and swings alternate, so in melee a heal
lands about every swing plus one cast (about 3.3 s with a 2.25 s weapon),
not every 1.15 s; a fight that needs more is for the disengage and the
recall.

## The Old Outpost stall (2026-11-24)

Read from her journal and dashboard state (v1.101.0): a failed
mana-crystal errand left Sera (level 37, 330 health) in the Old Outpost's
`old_outpost_0202`, and autoplay sent her from there to the Burnt Forest
(`world_16_74`), 49 map transitions away. Her way out of the map was the
seam at (4, 24), through the exit room (x 1-8, y 15-23), where four lava
golems stood. Retreating from them, she walked 8,13 -> 9,9 -> 16,6,
deeper into the upper middle room: each step was the most open square,
whatever its direction. The last one had an escape depth of 0, the room's
north-east corner, walled on five sides, and she shuffled there for 14
minutes. Separately, the XP view she chose from held 40 Burnt Forest
circuit permutations, every one rated hazardous for her kit, so she got
the least dangerous of them (#39, danger 70.6). The Underground City's
outer maps, Hemlock Cave and Eld Woods Island ranked from 60th.

Now:

- **Retreat towards the way out.** `NavigateThenTask._retreat_step` keeps
  its order (a step never brings her closer to an attacker; `gain_only`
  takes only a step that separates her farther; a continuing escape,
  depth 2 or more, outranks separation), and then ranks progress towards
  where her route leaves the map (`_way_out`) above escape depth and area:
  of the steps that separate her as far, the one that gets closer to the
  way out first, then one that holds its distance, then one that loses
  ground. The way out is the next route edge's square on this map, or her
  destination square on the destination map (not on a farm's own map), and
  it is kept for the map while a pack avoidance or a failed plan clears
  the route, and forgotten once its edge is excluded (a pack-blocked exit
  bypassed, a failed click or seam). With `avoid_backtrack`, a step that
  undoes her last one (her previous trail square, or where a retreat step
  was sent from in the last `RETREAT_REVERSAL_SECONDS`, 10 s, since the
  trail collapses a step back) never counts as progress and is the
  backtrack it penalizes, so the penalty still holds: in a one-wide corridor a step back towards the
  exit otherwise beat it and she shuffled between two squares. Progress is the 8-way walking distance on the authored map
  (`_way_out_distances`); a seam square beyond the map's bounds is measured
  from the square inside. Without a known way out the key is 0 and the
  choice is the old one. `navigation-retreat-choice` records `progress=`.
- **No dead-end square while another is open.** A candidate with escape
  depth 0 (no onward step at all) is taken only when no other candidate
  exists.
- **A few circuits per area.** Each analyzer view but safety keeps its
  first 40 spots with at most `FarmAnalyzer.AREA_CIRCUITS` (3) circuits of
  one area (the analyzer's region and name); single-map spots are their
  own area. The safety view keeps its 250.
- **Comparable spots go nearest first.** In `_analyzer_farm_choice`, among
  the safe spots of one ranking (neither `risky_approach` nor `risky_spot`),
  those whose objective measure (`xp_hour`, `money_hour`, `loot_hour`,
  `score`, `safety_score`) is at least `FARM_COMPARABLE_SHARE` (80 %) of
  the first-ranked one's are taken by fewest map transitions from where
  she stands to the circuit's first map (`map_hops`, the authored edges
  alone), then by rank; the rest follow by rank. The circuit she is on
  stays first while it is comparable: the circuit re-chooses on every farm
  tick from wherever her walk has got to (`_upgrade_progression`), and a
  comparable circuit starting on a map she passes must not replace it
  mid-trip. Risky spots, the hazardous fallback and the cure-funding farm
  keep their orders.
- **Home first from deep in a dungeon.** Off the surface grid and more
  than `FARM_HOME_FIRST_HOPS` (3) map transitions from both her savebed and
  the chosen circuit's first map (`farm_home_first`), autoplay walks to her
  savebed first (phase `farm-home-first`, `farm-home-first` decision; the
  recovery phase's ordinary walk home), then chooses again from there,
  where the analyzer judged every approach. A failed walk lets her farm
  from where she stands for `FARM_HOME_FIRST_RETRY` (15 minutes).

A replay of the incident's ranking (her profile, approach origin
`world_7_79`, the three Burnt Forest failures of the day counted for every
Burnt Forest map) keeps 29 spots in the XP view: 3 Burnt Forest circuits,
then single maps. Before, she got the Burnt Forest circuit
`world_16_74 + world_17_74 + world_18_73 + world_18_74` (hazardous,
danger 70.6) from anywhere. Now, from `world_4_58` and from her savebed
alike, she gets Hemlock Cave's `hemlock_cave_0202` (danger 46.9, safe,
not hazardous; 12 and 11 map transitions), and from `old_outpost_0202`
she first walks home (11 transitions).

The overwhelmed-and-cornered decision in `_defend_while_navigating`
(fighting back once no retreat step is left) is a separate fix.

## The temple-ranking stall (2026-11-24/25)

Read from her journal and dashboard state, and replayed offline: hungry
with nothing to eat on `world_7_79`, Sera ranked the 23 temple priests by
planning a route to each, on the event loop that also runs her connection,
safety and combat. It took about 45 s live (23 s offline; each unreachable
priest also rebuilt the component cache, 1.1 to 1.3 s). The QUIC
connection went quiet past its idle timeout and the server dropped her.
The reconnect dropped the idle food trip, so the next tick ranked again:
about 1,000 disconnect cycles, heals retried on a dead connection, and she
starved six times. The hunger policy itself is unchanged (the server
change that removes starvation is separate).

Now (ROUTING.md 1.12):

- **Rankings never run on a tick.** The temple ranking, and the farm
  circuit's food, heal and recall merchant rankings, run on the planner
  worker thread against a snapshot of her state. Until one is done the
  tick carries on: idle safety heals and eats, the circuit keeps fighting,
  autoplay keeps ticking its current phase. Autoplay's fallback to another
  priest after a failed trip starts its ranking at once and the trip once
  it is done.
- **One cache refresh per ranking.** The ranking from `world_7_79` takes
  about 15 s offline instead of 23 s, off the loop.
- **A reconnect keeps the priest, on the same map.** The trip a
  disconnect dropped goes to the same priest at once, with one route plan,
  for 10 minutes while she is still on the map the ranking started from,
  unless that priest's trip failed; elsewhere she ranks again, off the
  loop. Autoplay's circuits share that memory, and a task taking over ends
  it. A ranking under way finishes wherever she walks meanwhile.
- **Survival trips keep their priority.** While the food or heal ranking
  runs, the circuit starts no lesser errand in its place. Food rankings
  run first on the planner worker, then the heal restock's. A ranking
  that has run 5 minutes is given up (`planner-timeout`) so the usual
  retry and alert run, and a stuck worker is replaced
  (`planner-replaced`).
- **The `loop-stall` alert.** Any stall of the event loop over 1 s is
  logged and recorded (`event-loop-stall`, with what was running) and
  raises a dashboard warning for 15 minutes.

## Learning from deaths (2026-11-25)

Live, in the Burnt Forest on 2026-11-25, she died five times in 90 minutes
and learned too little from them. Three changes:

- **Failures across a seam count for the spot.** A death or emergency
  recall off the spot's maps counts for it when she was on one of its
  maps within
  `FARM_SEAM_FAILURE_SECONDS` (30 s) before it, or when it happened on a
  map tiled to one of them or in the same bounded area within
  `FARM_AREA_FAILURE_SECONDS` (2 minutes) of her leaving the spot
  (`FarmCircuitTask._seam_failure_leg`). This holds whether her farm walk
  reads complete or running again: off the destination, the walk's zone
  containment restarts it, and this rule is judged before the one for a
  death on the way. It never counts during a maintenance trip, and never
  on her first walk to the spot, since she has not been on a leg map yet.
  Only a leg she was on since her last death or emergency recall counts:
  after either one, the walk back is a walk to the spot. The seam rule is also skipped
  while her walk heads to a different leg from the one she left. That
  covers a walk between a circuit's legs and a first walk whose route
  crossed a leg map. A death there stays a death on the way (cause
  `route`, with a route hazard on that transit map), so she routes around
  it afterwards.
  The review then judges its cause
  as on the spot (pack, out-damaged and so on), not as a death on the way,
  so it records the farm-failure review, the kit failure and the
  adaptation, and teaches no route hazard on the seam map. Live, a
  retreat from world_16_74 crossed the seam onto world_17_74 and she
  died there at 16:15:19, with the walk running (its transit hold-fire
  fired 13 s before). No farm-failure review appeared for it. Under the
  old rules it could only count as a death on the way to the spot (cause
  `route`, with a route hazard on the spot's own neighbour), never as the
  pack fight on the spot that it was.
- **Kit hazards count by area.** An area is a map header's region and
  name (`MapNode.region` and `.name`, which the analyzer's `circuit_area`
  also uses for a circuit of one area), such as
  `eld_woods_island|Burnt Forest`. A map without a region or with an
  unnamed header has no area. Each kit failure keeps the area of the leg
  it counts for, and the record keeps all of its failures' areas. A
  candidate that shares only an area with a record counts only that
  record's failures in that area. So two failures in one area and one in
  the other, on a circuit that spans two areas, leave neither area
  hazardous. Failures stored before they kept an area take their
  record's. `kit_hazard` counts a
  record for every candidate with a map or a leg's area in common with it. Three qualifying failures in
  24 hours anywhere in the Burnt Forest now mark every Burnt Forest circuit
  and single map hazardous for that kit, the southern L27-30 maps
  included. Live, moving from the world_17_72 circuits to world_16_74 (no
  shared map) restarted the count. Only an area of at most
  `AREA_HAZARD_MAX_MAPS` (30) maps counts this way (`map_areas`); the
  Burnt Forest has 25. Larger names cover a whole island or sea (Eld
  Woods Island 42 maps, Strakewood Island 190, World 2115), and those
  still count by shared maps only. The last-resort pause (three failures
  within an hour at adaptation level 4) now quarantines every map of the
  failure leg's bounded area for that hour, not only the leg map itself
  (`farm-area-quarantine`). The cure-funding farm's danger cap
  ([Safer spot choice](#safer-spot-choice-2026-11-23)) still comes only
  from spots hazardous by their own maps. An area hazard would let an
  easy southern Burnt Forest map she never failed on lower the cap for
  every spot.
- **She leaves a spot with nothing left to pull.** Once every resident
  kind of the spot is out of her league
  ([heals losing](#heals-losing-on-the-farm-2026-11-23)) while she is
  there, the spot's maps are quarantined for an hour
  (`FARM_OUT_OF_LEAGUE_QUARANTINE_SECONDS`, `farm-out-of-league`). A
  resident kind is one of the authored, non-peaceful spawns on its maps,
  and a spawn that can roll several kinds counts only once all of them
  are marked. The analyzer choice then picks another spot, and her
  ordinary walk takes her off the map along its route. With no spot left,
  the circuit ends, as for any quarantined spot. While the marks last the
  analyzer choice never picks such a spot to begin with
  (`residents_out_of_league`): picked, it was quarantined as soon as she
  arrived. Live, she stayed on
  world_16_74 with every kind there marked, ran along its edges away from
  slow treants and was cornered at (19,23).

Accepted limits:

- the choice still waits until a fight or loot is finished
  (`_busy_finishing_fight_or_loot`), so a pack that is already on her
  still has to be shaken off first. Live, she died 21 s after the
  out-healed disengage at 16:20; by then the pack had already formed;
- at 16:20 the disengage marked the treant, deer and sapling but not the
  bear, so this rule would not have fired then;
- an area hazard also covers the area's easier maps. Kit matching, time
  and the fallback that farms the least dangerous hazardous spot when
  every usable spot is hazardous still apply;
- an area is grouped by header alone, not by tiled connection, so a
  bounded name reused by maps apart from each other is still one area;
- out-of-league marks hold for 10 minutes wherever she is, so a spot
  reached in that time whose every resident kind is marked is left on
  arrival.

## Recall for real danger (2026-12-18)

Live (v1.170.0, `underground_city_4_1`, on a farm circuit's walk to
`underground_city_4_3`): blocked by creatures well below her level, at
456 of 522 hit points (87%), she fired her emergency recall instead of
fighting her way out. Four lessons at that spot had raised her flee line
to 87% (`self_improvement.margins`), and the rule asked only how many
threats were near and whether her heals kept up, never whether those
threats could hurt her. Each such recall was learned as a new lesson,
which raised the lines again. Three changes (`FarmTask.emergency_recall`,
shared by the farm map and the walk's recall):

- **The hard floor stays.** At or below `RECALL_HARD_FLOOR` (35%) under
  hostile contact she recalls, whoever is near.
- **Above it, only real danger.** The flee line with two or more threats
  near, or with no mana for the next heal, and the heal line with healing
  outpaced, call a recall only when the danger is real:
  - **fast damage:** the damage hits did to her in the last
    `RECALL_DAMAGE_WINDOW_SECONDS` (8 s), kept up for
    `RECALL_DAMAGE_HORIZON_SECONDS` (12 s: a level-17 wand's force takes
    about 9 s to land, after her action timer allows the fire) with no
    heal counted, would take her to the hard floor; or
  - **a threat not clearly weaker:** some threat near her is not
    outclassed (`FarmTask.weak_threat_count`: its authored level more
    than `OUTCLASSED_LEVEL_GAP`, 10, below hers, judged one by one; a
    rerolled level counts as the highest it can roll,
    `WorldGraph.highest_level`; an unknown level, or a caster of the map,
    is never weaker).
    The walk's pack rule (three outclassed count again) does not apply
    here: the damage they do judges them.

  A recall held this way is recorded as `emergency-recall-held` (at most
  every 10 s), with her health, the counts and the damage. Weak creatures
  never hold back a recall while she loses health that fast, so the
  crossing deaths the transit recall was added for stay covered.
- **Weak blockers are fought, not fled.** On a walk, under hostile
  contact, above the hard floor, with no fast damage, and with every
  threat near her (at least one) clearly weaker
  (`FarmTask.only_weak_blockers`, judged where the walk decides the
  low-health retreat), the retreat is skipped that tick, whether or not
  a recall line called: the lesson-raised flee line would otherwise keep
  her stepping away from the blockers between heals. Heals still run,
  and the walk's defence fights the one in her way.
- **Lessons decay, and a margin recall is no spot lesson.** A spot's
  adaptation level drops by one for every `self_improvement.DECAY_SECONDS`
  (30 minutes) since its last lesson (`effective_level`, from the
  record's `updated_at`; nothing new is stored). Her lines there, the
  next lesson and the dashboard's Farming tab use that level. A farm
  trip reads it once, when the circuit builds the trip's farm task
  (`_farm_trip`): a level that decays during a trip applies from the
  next one. Each
  emergency recall records its trigger (`emergency-recall` detail
  `trigger=`): `floor`, `damage`, `threat`, or `margin` when only
  lines above the spot's base lines (`FarmTask.margin_base`) called it,
  with no fast damage: lines her lessons raised, or an owner threshold
  override from chat that raised them. Either way it was a precaution,
  not the spot's danger, so it teaches nothing; an owner-lowered line
  only means fewer recalls, and the base lines still class the rest. The trigger is judged
  again when the server confirms the recall: fast damage taken while she
  waited to fire makes a `margin` recall a `damage` one. A `margin`
  recall skips only the spot lesson (`farm-failure-review-skipped`; the
  level stays) and is no route-event recall signal (`route_events`). It
  is still an emergency recall everywhere else: its fight row ends
  `recalled` (`terrain.FightRecorder`), the recall metrics count it, and
  its 30 s in-flight guard holds.

With weak blockers no longer calling a recall, the walk's existing
passer-by rules fight the one in her way
([passers-by](#passers-by-on-the-way-owner-decisions-2026-12-11)).

Accepted limits: the decay runs on time alone, wherever she is, not on
kills at the spot, so a spot that hurts her once every 30-60 minutes
now keeps only that time-based protection, plus the kit and route
hazards, which still count every failure; the damage rate is the raw
hits, so a fight her heals win still recalls when the hits alone would
reach the floor; a strong attacker she cannot see as a threat beside
her (ranged from beyond 4 tiles, or out of view) next to a weak
blocker is judged by its damage alone, and, with the retreat skipped,
is fought through until its damage counts as fast; the `margin`
re-judge covers only the wait before the server confirms the recall,
so damage during the force's build-up after that is not judged again,
and a death there is still learned; three or
more outclassed creatures within 4 tiles remain a pack for the walk's
held fire and pack avoidance, so a crowd of weak blockers is still
avoided rather than fought, though it calls no recall unless it hurts
her; the weak-blocker retreat skip also applies below an owner-raised
flee line, so with only weak creatures hurting her, no fast damage and
health above the floor she fights the blocker even when the owner asked
for more caution (the floor and the fast-damage gate still hold).

## Graded danger (owner decisions, 2026-12-21)

Live (v1.187.0, 2026-12-21) she recalled 8 to 19 times a day with no
death since 2026-12-08. Twice in four minutes on the Underground City's
second level she recalled at 78% and 68% health with 125 to 219 SP: one
spell burst of about 190 damage, counted over 8 s and projected over 12 s
as a rate, read as fast damage. Three minutes later she walked back to
the same maps. She also split packs she could have cleared with
Firestorm (`farm-pack-split` `caster`, `pack-of-5`, `pack-of-6`) with
most of her SP and a charged crystal unused.

What the server does (atrinik/classic, read in the code):

- **Monster spells come in bursts.** A monster casts on its move with a
  chance set by its Dex, then waits its casting delay (`op->magic` plus
  the spell's `last_grace` move turns), and each cast spends its own mana
  (`types/monster.c`, `monster_cast_spell`). Damage from a caster is a
  series of separate bursts, not a steady rate.
- **The recall force** (`cast_wor`, `server/spell_effect.c`) is a force
  with speed `0.002 * (duration + level adjustment)` that starts at
  `speed_left -1`; nothing in `types/word_of_recall.c` cancels it on
  damage or movement.
- **The mana crystal** (`types/power_crystal.c`) gives `min(missing,
  stored)` when applied below full mana.

The rules (`danger.py`, `tasks.FarmTask`):

- **Her outlook** (`danger_outlook`; owner decision "Survive the next
  burst"). The worst burst is the most damage within `BURST_SECONDS`
  (1.5 s) of the last `BURST_MEMORY_SECONDS` (30 s). The steady rate is
  the hits of `RECALL_DAMAGE_WINDOW_SECONDS` (8 s) less that burst. Blows
  of the creatures in view (by plain name) are steady damage rather than
  summed into the burst, but each one's single biggest blow is still a
  burst, so a heavy hitter in view is never spread thin. Her
  heal credit is the healing casts her timer allows and her SP pays for
  within `RECALL_DAMAGE_HORIZON_SECONDS` (12 s), at her measured heal (the
  median of her heal lines of the last 10 minutes, else the analyzer's),
  plus at most two potions or scrolls (`heal_estimate`); no spell credit
  where magic is blocked. The outlook holds when her health less one more
  burst, less the steady rate over the horizon, plus the credit stays
  above `RECALL_HARD_FLOOR` (35%), and the burst itself, with the steady
  rate until her first heal lands, leaves her at least `BURST_MARGIN`
  (10%) of her health: no heal follows a burst that kills her.
- **Bursts that keep coming** (`repeated_bursts`; owner decision,
  2026-12-26). One more burst was all the outlook ever expected. Live that
  day a fire burst of about 115 came every 5 to 11 s while she healed
  slowly, and the recall was held at 62, 58 and 42%, until the floor took
  over at 19%. Two or more bursts of the last 30 s, each at least half the worst,
  now give a pace (their mean spacing, or the time since the last one if
  longer, so it fades once they stop; never under `BURST_PACE_LEAST`, 5 s), and as many more as fit the
  horizon at that pace count as well, at their mean size. This only ever
  adds to the damage expected (`repeated=` in the recorded outlook), and
  a single burst counts as before.
- **Recall only for real danger.** At or below the floor under hostile
  contact she recalls, as before. Above it, at or below her flee line, or
  the heal line with healing outpaced, she recalls only when the outlook
  fails (`trigger=damage`), counting only the heals that fit beside a
  recall: for `RECALL_BUSY_SECONDS` (7 s) her timer is the recall's, so no
  spell heals (since 2026-12-26; of 97 holds in three days this calls 6,
  five of them within 70 s of a recall she made anyway). Her fights'
  outlook still counts every heal. Otherwise `emergency-recall-held` records the
  outlook (at most every 10 s) and the retreat, heals and potions run on:
  she steps back, heals and rejoins. Weak creatures, and a strong one
  that does not hurt her fast, no longer call a recall alone; the
  `threat` and `margin` triggers are gone.
- **Leave a crowd** (`crowded`, `trigger=crowd`; owner go, 2026-12-26).
  More than `CROWD_LIMIT` (6, the owner's pull limit) attackers near her
  that are not clearly weaker, under hostile contact, call a recall at any
  health once she is at or below `CROWD_HEALTH` (70%, a fixed share: lessons
  raise her heal line, and a crowd recall teaches one) or below
  `CROWD_SP_SHARE` (30%) of her SP. Above both, her cone may still win. Live, eleven stood
  around her at 86% health and 73 of 290 SP; the bursts so far let the
  outlook hold at 69%, four seconds later she was at 40%, and the recall
  landed too late. Seven or more came near her five times in three days.
- **Heal before the next burst** (`heal_first`). When the next burst
  would leave her at or below the floor before any heal, a fielded cone
  caster under hostile contact raises her heal line for that tick
  (`SafetyPolicy.enforce` `heal_to`) to where it would not, plus 5%, at
  most 98%, or to 85% when a `heal_first` lesson applies; the heal takes
  the tick, so the cast waits (`cone_fighting` returns False). Only with
  a timed heal she can use now (a healing spell she can afford, a rod
  or a wand): waiting for SP keeps her usual lines, so she never stands
  idle mid-fight for a heal she cannot pay, and her potions and scrolls
  stay for the flee line.
- **Clear packs she wins** (`cone_pack_hopeless`). A pack of up to
  `PACK_CAST_STRONG_MAX` (6), authored casters within her cone's reach
  included, is fought with the cone instead of split when her outlook
  holds with room for the next burst (its learned bursts counted, heals
  paid only from the healing reserve) and her SP beyond that reserve plus
  her crystal's charge (at most one full bar: a draw gives what she is
  missing) pay a cast for every member (at least three). An `engage`
  lesson lets a pack of up to `PACK_CAST_MAX_PACK` (4), casters or not,
  be fought on three casts; a larger pack always needs one a member. A
  `split` lesson splits the pack (`reason=lesson-split`), but not one whose
  every member is clearly weaker than her by authored level while her
  outlook holds (`lesson_splits`; live on 2026-12-23 she backed away from
  every pair of level 40 creatures at level 66). Out-of-league
  kinds, futile casts and low SP still split it.
- **Bursts she learned** (`learn_from_fight`, `GameState.combat_kinds`).
  When a fight ends, each authored hitter name whose own burst reached
  `KIND_BURST_SHARE` (20%) of her maximum health keeps its worst burst
  for a day, and so does the map (`danger.map_key`) for the fight's worst
  burst by one hitter (a pack's blows landing together, of one kind or
  several, are not summed: one name's blows within 0.06 s, half a server
  tick, are one tick's, kept as the biggest, for kinds and the map
  alike; after a lag stall several ticks may collapse, but a learned
  burst only adds to the live one, never lowers it): a spell's hit line
  names the spell, not its caster (classic `send_attack_msg` prints the
  hitter, the spell object). Lookups use the
  plain names of the creatures near her, what hit her in the last 30 s
  and her map (`danger_names`), so on that map, or near that creature,
  the burst counts in her outlook before it lands and she meets it topped
  up. Player names are never kept.
- **Not the same trip again** (`self_improvement.repulse`). Each emergency
  recall now keeps its trigger with the kit failure. Two `floor` or
  `damage` recalls in one area within 24 hours with the same kit
  (`REPULSE_FAILURES`), on the spot or on the way, make the area
  hazardous for her kit (`farm-kit-hazard`): she leaves it until she is
  stronger (the kit test of the hazard rule). Recalls stored before this
  change have no trigger and count as before.
- **Lessons between fights** (`danger.LessonReader`; owner decision
  "Tactics auto, lines suggest"). With the interpreter configured, a
  daemon thread (`sera-lessons`) sends her last 40 fight notes (place,
  outcome, seconds, peak attackers, damage, and per creature kind its
  hits, damage and worst burst, also as a share of her full health; her
  mana) to the interpreter's endpoint
  and model at most every 5 minutes, only after a new fight. The strict
  JSON answer may name per-kind tactics, `split`, `engage` or
  `heal_first`, for the creatures in the notes, never for a spell, a
  trap, a hazard or an illness ("What hit her" below); each applies at once and expires
  after 6 hours (`combat-lesson`). `split` and `heal_first` are refused for
  a kind whose bursts all took under 10% of her health, and under 25% times
  all who attacked at once, with no recall or death (`harmless`). A flee or heal line change within
  ±0.05 is only a suggestion (`combat-lesson-suggestion`, "owner to
  confirm"), stored and shown in her decisions; it applies only as an
  owner override from the Sera chat. No answer, an invalid one or a down
  endpoint changes nothing; errors back off from 1 to 30 minutes. The
  game only queues notes and reads a dictionary; records of a lesson are
  made on the loop at the next fight's end.
- **What hit her** (`damage_sources.py`). A hit line names what struck:
  the flame of a spell, an arrow, a trap or a disease, not who sent it. The
  content says which each name is, and each map's creatures say what they
  cast and shoot (`MapNode.damage_sources`: their abilities' spells and
  their missiles). A fight's note, a failure review and a post-mortem tell
  a spell or missile under the creature that can have sent it: one she saw
  in that fight, else one of that map or the maps tiled to it. With several
  candidates the note names them (`other_damage`, `from`), and any may get
  a tactic. A trap or rune, on a square, a door or a container such as a
  corpse, is told as a trap. This changes only what she tells and learns
  tactics from: her health lines, outlook, learned bursts, hostile contact
  and the cause a failure is filed under still count every hit as before.

Accepted limits: the heal credit assumes she heals rather than casts
during the horizon (the outlook decides whether she recalls, not what
she does next); a recall waiting on her action timer casts no healing
spell (`recall_waiting`), so a recall the outlook calls has only potions
and scrolls until her timer is free again; the burst slice groups hits by
time, so two casters
bursting in the same 1.5 s read as one larger burst; the caster rule now
lets a pack with an authored caster be fought, though the cone's target
choice still ranks by hits, not by the caster; with no heal spell and no
potions the outlook is the raw damage, as before.

### Every build (2026-12-21, after v1.190.0)

Live, v1.190.0 changed nothing for her: the farm circuit had chosen a
melee build for the Underground City's second level, and every rule
above but the recall was a fielded cone caster's. In one pack fight she
logged `safety heal` about forty times in two minutes at 64-82% health
(her lessons had set her lines to 0.83/0.97, and three threats within
four tiles raise the flee line to 0.94), lost two minor heals to her own
swing, split a two-member pack thirteen times at full health and never
cast the Firestorm she knows. Now, for any build that is not a fielded
caster (dry or not) or spell-only training (`graded_build`):

- **The graded line** (`graded_fight_line`). In a fight her outlook holds,
  her flee line is the lower of the fixed one and what the next burst
  needs: the floor plus that burst, or `BURST_MARGIN` plus the burst and
  the steady damage until her first heal, plus 5%, never below
  `GRADED_FLEE_MIN` (50%) (`enforce` `line`). Her heal line is
  `GRADED_HEAL_BAND` (10%) above it (`enforce` `heal_line`), higher for
  the next burst (`heal_first`): a heal in that band holds her square
  while it waits for her timer, as before, instead of a retreat step.
  Heals that lose (`healing-outpaced`) still disengage her at her fixed
  lines: a fight her heals do not keep up with is not one she wins. When the outlook fails, the fixed lines decide as before, and the
  recall rules after them.
- **Her cone at the adds** (`attack_now`, `pack_cone_spell`; on every
  walk too, and at one enemy: [Fighting on the way](#fighting-on-the-way-owner-request-2026-12-22)). With
  a cone spell she knows (Firestorm before Icestorm) and a pack the cone
  rules would fight (`cone_pack_hopeless` is empty: up to 6 with SP for a
  cast a member, casters in reach included), she casts it when her SP
  beyond the healing reserve pays it and her timer allows, at the shot
  covering the most adds (`best_cone_shot` `adds_first`: an authored
  caster is never preferred as the target), covering at least two of
  the fight, while the cone does more damage a second than her weapon
  (`cone_outpaces_weapon`). While such a cast is due (her SP pays it and the shot
  exists) she holds combat off between casts, as a fielded caster does
  (`hold_caster_combat_off`: a hit's retarget is answered at once and a
  heal does not turn combat back on): her own swing would take the
  action timer and the server would drop the cast. A cast that fails
  otherwise (an unselectable target) falls to the weapon rule below. Without SP for it, or without such a shot, her weapon fights.
- **Her weapon on the adds** (`pack_add_first`). She fights the pack
  rather than split it while her outlook holds, when all but at most one
  member are clearly weaker than her by authored level
  (`weak_threat_count`; up to 4): the add she is on
  while it stands beside her, else an add before a caster or an
  out-of-league kind, beside her first, then the most wounded. That
  overrides `caster_first` in a pack fight. A blind outlook (no hits yet)
  with stronger members and no cone is no evidence: she splits
  (`reason=no-cone`, `low-sp`, `no-shot` or the cone's reason). A
  `split` lesson (unless every member is clearly weaker,
  `lesson_splits`), an out-of-league kind, a set-aside pull among them
  (`reason=set-aside`), a larger pack or a failing outlook
  (`reason=outlook`) still split it. A `heal_first` lesson (owner
  decision "Tactics auto") no longer raises her heal line in a fight
  her graded line holds ("Bounded lessons", below).
- **Visible** (`/api/state` `internals.combat`). `danger` shows her
  outlook now (survives, headroom, burst, projected, floor), her last
  graded line, how she last fought a pack (`cast`, `hold` or `melee`,
  its size),
  her pack cone and her worst learned bursts; `lessons` shows the lesson
  thread's counters, notes queued, next turn, tactics and line
  suggestions (`{"active": false}` when off).

Accepted limits: cone hits give Wizardry its share of the kill XP on a
weapon circuit; the cone and the weapon share her action timer, so a cast
waits for the swing before it; a fielded cone caster keeps the rules
above unchanged.

### Bounded lessons (2026-12-21, after v1.192.0)

Live, on v1.192.0, her lines on the Underground City's second level read
heal 0.95 and flee 0.80: the analyzer's lines for a spot with aggressive
residents, before any lesson. On v1.190.0 one spot lesson had raised them
to 0.83/0.97, and she healed again and again at 64-82% health instead of
killing the pack. Once the lesson model answered every time, it also
kept `heal_first` tactics for small kinds, each topping her up to 90%
mid-fight, and suggested raising both lines on almost every turn. Now:

- **Base lines.** A spot with aggressive residents starts at flee 80%,
  heal 86% (`FarmCircuitTask.AGGRESSIVE_SAFETY`); the others at 75% and
  84% (`PASSIVE_SAFETY`).
- **Spot lessons are bounded** (`self_improvement.margins`). Each level
  still adds 3% to the flee line and 2% to the heal line, but all levels
  together at most `FLEE_DRIFT` (6%) and `HEAL_DRIFT` (4%), and never
  above `FLEE_CAP` (80%) and `HEAL_CAP` (88%); a base line above its cap
  is lowered to it. The bounds apply each time a farm trip reads its
  spot's level, so a level stored before them is clamped too; it still
  decays as before (`effective_level`).
- **No lesson over the graded line.** In a fight her graded line holds
  (`graded_fight_line`), a `heal_first` lesson no longer raises her heal
  line (`heal_first` `lesson=False`): she heals only in the graded band,
  or higher for the next burst's own top-up. A fielded cone caster's
  top-up still heeds it, to `HEAL_FIRST_RATIO` (85%), under the heal cap;
  other builds raise their heal line for the next burst only in a graded
  fight, so the lesson no longer moves their lines at all.
- **Heal at the flee line.** At or below her flee line the farm tick
  heals up to that line before it steps away (`enforce` `heal_to`): a
  pack's raised flee line (80% with two near, 94% with three, the cone
  pack's 85%) can sit above her heal line now, and she would otherwise
  step away from the pack unhealed. Heals that lose (`healing-outpaced`)
  still disengage her first, up to the highest of her heal line, the
  pack's raised flee line and the next burst's top-up (`heal_first`).
- **Line suggestions stay suggestions.** The lesson model's flee and
  heal changes are still only shown to the owner (`line_suggestions`);
  nothing adds them up or applies them. An owner threshold override from
  chat is the owner's line and is not capped here (it stays 0 to 0.95).

Accepted limits: the flee line on an aggressive spot already sits at its
cap, so spot lessons there raise only the heal line; `PULL_REST_HEALTH`
(95%, the rest between pulls on a dangerous spot) is a rest target, not a
fight line, and is unchanged.

## Operator assist: a held, idle square (owner decision, 2026-11-16)

Sera needed 2,865 copper for the temple's remove-depletion prayer and had
1,038 banked. The owner's answer is the owner-only `operator-assist` command
([README](README.md#operator-assist)): an operator character on her account
drops one gold coin on her square, at most once a day, and she picks it up.
On 2026-12-03 the owner raised the cap to 10 gold coins a run, with no wait
between runs, to fund her Firestorm build.
It never runs from autoplay or a task, and while it runs nothing of hers
fights or moves:

- it refuses unless she is idle at a safe square: no task, no idle food
  trip, no target, combat off, no hit on her in the last 10 seconds, health
  at least 90% and food at least 300. Stop autoplay first;
- during the run `TaskEngine.operator_hold` skips every engine tick: no
  task, no idle survival (#97) and no idle safety policy, so the food-trip
  guard cannot walk her off the square the coin lands on. The hold usually
  lasts seconds; the step timeouts bound it to under three minutes (a
  food loss of about 40), and it is always released, also when a step
  fails or the run is cancelled;
- the run aborts, and releases her at once, if she gets a target, combat
  turns on, something hits her or her health falls below 90%;
- dashboard task requests other than Stop, and manual actions, are refused
  while it holds her.

The money still pays for the depletion removal through the ordinary temple
service. Her dashboard and metrics keep an `operator-assisted` marker from
then on, so later progress is not counted as earned.

## Safer spot choice (2026-11-23)

At 19:13:27 UTC she died at the Underground City circuit of
`underground_city_1_3`, `2_2`, `2_3` and `3_2`, the XP view's first spot
(v1.98.0, level 37, 330 health). The analyzer rated it danger 115.6,
safety 0.95, pack 3, with casters only from `3_2`. Of the 565 damage in
her last minute, an orc sorcerer's magic bullet did 259: three sorcerers
spawn on `underground_city_1_2`, seamlessly north of `1_3`, about seven
tiles from the doorway she fought in. The analyzer scores a spot from its
own maps alone and judges its pack per map, so it never saw them. Its
profile allowed any pack (`max_aggro_pack` 0), and the orc recall at the
entrance `underground_city_0_0` at 02:43 (three orcs at once) had not
counted toward the spot's kit hazard. Three changes:

- **Seam exposure** (`WorldGraph.seam_exposure`,
  `farm_analyzer.seam_adjusted`, `navigation.seam_ranking`). Bot-side,
  from her own world graph and the authored spawns, until the analyzer
  models it (the fix belongs there; see below). A neighbour is a map tiled
  to one of the spot's maps, side or diagonal, outside the spot; the
  circuit never clears it. At each of the spot's spawns, the pack counts
  every aggressive spawn within its own detection radius, the analyzer's
  rule now across every seam, the circuit's own interior seams included
  (the analyzer judges each map alone), plus each neighbour caster within
  `SEAM_REACH_TILES` (10) of her pull square (the spawn's detection
  radius from it). A spawn behind walls is left out, since 2026-12-23: it
  counts only when it can walk to the fight within `SEAM_WALK_STEPS` (20)
  steps, every door and gate counted as open, or has a clear line to a
  square where she can stand within the pull's radius (`PullReach`;
  `MapNode.opaque` holds the squares that block sight). The server's
  monsters notice, shoot and cast only in clear sight, and once roused
  they path to her. Counting
  every melee spawn that near too would put the open Burnt Forest at a
  pack of three to eight and leave almost no overworld spot under the cap
  below. Every ranked spot (each objective, the cure-funding farm's
  safety view, the farm-score shadow and the dashboard's Farming tab
  and a farm task from chat or MCP alike) keeps the analyzer's order and
  gets: `max_aggro_pack` the larger of the two packs; seam casters in
  `danger_flags` (`seam caster×N`), with `seam_casters`,
  `seam_aggressive_spawns` (neighbour spawns within 10 tiles) and
  `seam_maps`; and a spot safety of at most her maximum health over the
  spot's danger per monster times that pack, plus 20 per seam caster (the
  analyzer's caster bonus). A spot whose pack, seam included, exceeds
  the ranked profile's `max_aggro_pack` is left out, as the analyzer
  leaves out its own. That circuit: pack 4, three seam casters (on `1_2`
  and beyond), spot safety 0.63. `1_3` alone: pack 3, two seam casters.
- **A risky spot comes after a safe one.** `farm_analyzer.risky_spot`: a
  spot whose own safety (`spot_safety_score`, seam exposure included) is
  under 1 expects one encounter to cost more than her whole health bar.
  Autoplay farms spots that are neither that nor a risky approach first,
  in rank order, as for approaches; the risky ones after them, the safest
  first, and on a safety tie (one approach capping them all) by their own
  safety. The cure-funding farm never takes a risky spot, and the
  every-spot-hazardous fallback takes the least dangerous spot that is
  not risky before any that is. The funding farm's danger cap still reads
  every hazardous spot of the raw ranking, those seam exposure leaves out
  included.
- **A pack she can hold.** Outside Wizardry training (pack 1, unchanged),
  `combat_profile` now ranks for `max_aggro_pack`
  `SINGLE_TARGET_MAX_AGGRO_PACK` (2): her ordinary kit fights one target at
  a time (a fielded AoE build's pack cap is its own encounter profile's,
  see "Combat builds per spot"). The analyzer drops a map whose pack exceeds it
  before it builds circuits, so `2_3`, `3_2`, `1_4` and the other
  Underground City maps of pack 3 or more leave every circuit.
- **Pack recalls on the way count** toward the spot's kit hazard
  (`hazard_failure`): an emergency recall on the way with
  `ROUTE_PACK_ATTACKERS` (3) or more individual attackers at once
  (`peak_individuals`). The hit text names no individual, so three orc
  warriors are one name. Within any 8 s:
  - one name's lines within one server tick (`SWING_SECONDS`, 0.125 s)
    are one swing, since the server sends a line per attack type of a
    swing (`server/src/server/attack.c`, the `NROFATTACKS` loop; a ghoul,
    wraith or lost soul has two or three types), unless two lines name the
    same type;
  - each name counts as many attackers as its most swings less than
    `BURST_SECONDS` (1 s) apart, at least one. One monster swings far less
    often: an orc's `weapon_speed` 0.035 a tick at 8 ticks a second is a
    swing about every 3.6 s;
  - only names of authored monster kinds count (`WorldGraph.is_monster`:
    a monster archetype, or a monster placed on a map). A hit named for a
    spell projectile ("magic bullet", or a firestorm's "fire", which a
    cone sends every tick it lives), an effect or a trap is its caster's
    or nobody's: one sorcerer and its bullet are one;
  - the names are summed.

  It is an estimate: same-named attackers that never hit within a second
  of each other, or that swing in one tick with the same attack types,
  count as one, and a caster seen only through its spell does not count. Each
  kit failure now keeps it; one stored before reads it from the review of
  the same time, or that review's distinct names when it predates this. The 02:43 recall and the 19:13 death make two;
  `KIT_HAZARD_FAILURES` stays 3. Route deaths counted already. Recalls
  with fewer attackers, and the route-death map rule, are unchanged.

A replay of her live state, with the locked analyzer (v3.10.0) and
content (v1.14.0) at her profile, from her savebed `world_7_79` and from
the default origins: allowing any pack, as live, the death circuit is still
the XP view's first spot, now risky (pack 4, safety 0.62), and every
non-risky spot is a Burnt Forest circuit hazardous for her kit; so she
would farm the least exposed Underground City circuit instead
(`0_4 + 1_2 + 1_3 + 1_4`, sorcerers inside it). Allowing any pack is not
enough, and a cap of 3 is not either (she would farm the risky
`1_2 + 1_3 + 2_2 + 3_2`), so the cap stays 2. Ranked at pack 2, no
Underground City circuit is left, and seam exposure removes `1_3` alone
(pack 3), `world_4_73`, `world_7_71` and two Hemlock Cave maps from the
safety view. Her XP view is then all Burnt Forest circuits; with her kit
failures there (rebuilt from the dashboard's self-improvement summary)
every one is hazardous, so she farms the least dangerous of them,
`world_17_72 + world_17_73 + world_17_74 + world_17_75` (danger 74.9,
pack 1, no casters). Without those failures she would farm the XP view's
first, `world_17_72 + world_17_73 + world_18_73 + world_19_73` (pack 2).

Accepted limits: a spot's own pack, as the analyzer reports it, still
ignores walls; a monster of several squares is judged by its anchor, and a
diagonal map its map does not link to is no way round; neighbour melee
spawns farther than their detection radius do not join the pack, although
orcs pursue about nine tiles; vertical links are not neighbours.

The fix belongs in the analyzer (atrinik/tools `farming_analyzer`):
judge a map's and a circuit's pack, and its casters, in one coordinate
frame with its tiled neighbours, the neighbours' spawns counted as
uncleared, so its danger, pack filter and safety score agree with this.
Then this post-adjustment goes.
Analyzer v3.11.0's encounter model counts those neighbours, and since
2026-12-05 its verdict gates the spot choice
([below](#the-encounter-verdict-owner-decision-2026-12-05)), but the
ranking she reads it with is still the unstyled one, so this
post-adjustment stays.

## Encounter warnings (2026-11-25)

On 2026-11-25 she died four times in the Burnt Forest (level 37, 333
health, a slash weapon, minor healing). Every Burnt Forest spot rated
safety 1.0 and direct pack 1: authored spawns there stand more than three
tiles apart, while packs of three to eight formed from wanderers, engaged
radii, chases and her own retreats. The analyzer locked then was
atrinik/tools v3.11.0 (https://github.com/atrinik/tools/pull/35), whose
encounter model rates a map by the packs a pull really brings, for a
combat style, against her health and healing.

Owner decision (2026-11-25), shown that ranking by it would cut her
estimated XP from 6.1 to 0.76 million an hour: **keep the XP choice, warn
only.** (Superseded on 2026-12-05: the warning is now the spot choice's
verdict, [below](#the-encounter-verdict-owner-decision-2026-12-05).) Her spot choice, risky floor, #130 pack cap and seam exposure are
unchanged.

- **Two runs.** With `--combat-style` the analyzer lowers
  `spot_safety_score` to the lower of its older estimate and the encounter
  safety, and with it `safety_score`, the balanced and safety scores and
  those views' order; the older estimate is not reported separately. So
  the ranking run (`FarmAnalyzer._run`), which she chooses by, passes no
  style and is re-run only when main would re-run it (`materially_differs`,
  her savebed, six hours). Once it is in, a separate encounter run
  (`_run_encounters`, its own task and process) passes:
  - `--combat-style`: `melee` with a weapon, since she fights one target in
    place and `melee_kite` steps away only from a lone pursuer, standing when
    another hostile is close; `ranged-kite` while Wizardry trains with
    spells only (`caster_kite` holds one target at range; as
    `FarmTask.spell_only_training`, once the spell fits beyond her healing
    reserve). The runs for the builds she can field use each build's own
    profile ([combat builds](#combat-builds-per-spot-2026-11-26)).
  - `--healing-per-second` (`healing_rate`): the mean HP of her landed
    heal-spell casts (`FarmAnalyzer.heal_samples`, from "The spell heals
    you for N hp!" within 2 s of her FIRE of a healing spell she knows; an
    applied potion or scroll does not count, as it runs out), over one
    swing (her weapon speed, or one second while she trains with spells)
    plus a one-second cast, since a cast waits for her action timer
    ([heals in melee](#heals-in-melee-2026-11-23)). That is an upper bound:
    casts also wait out other actions, and while she trains with spells
    the same SP pays for her damage casts. It is also capped by her SP
    regeneration at her cheapest heal spell's cost, which overstates it
    when a dearer spell is the one that lands. Her live heals had a median
    of 12 HP (8 to 26), so with a 3 s weapon she passes 3 HP/s. The ranking
    run passes it too; without a style it changes no field she ranks by.
  - `--character-speed`: her displayed speed, as the ranking run does.
  - `--top` `ENCOUNTER_TOP` (5000), so its `results` hold every scored
    candidate and every ranked spot finds its rating.

  It runs only once a heal has landed (her last 30 are kept in her
  character memory, so right after a restart too; with 0 HP/s every pull
  would rate as unhealed and nearly every spot would warn), then for each new ranking,
  and for another style or a 15% change in her healing at most every ten
  minutes (`encounter_due`, `encounters_differ`): none of these re-runs the
  ranking. Her ranking never waits for it. Its `ENCOUNTER_FIELDS` are copied
  onto the ranking's spots of the same identity (`spot_key`: the path,
  which for a circuit names only its maps' basenames, and the map paths)
  and stamped with its `schema_version` (`analyzer_schema_version`); an
  identity it rates two ways is skipped. A ranking that falls due waits
  for a running encounter run up to `ENCOUNTER_GRACE_SECONDS` (since
  2026-12-05), then kills it (`_cancel_encounters`), so the two never
  share her host's cores, and a result that outlives its ranking is
  dropped. A failed encounter run is logged, shown on the Farming tab
  and retried after `RETRY_SECONDS` (15 minutes). Each run takes about one
  to one and a half minutes.
- **Warnings** (warn only until 2026-12-05; since then also the spot
  choice's verdict, below). The farm circuit
  (`FarmCircuitTask._note_encounter`) records a `farm-spot-encounter`
  decision with the style, encounter safety, expected and bad pull's packs
  and the first three `encounter_reasons` whenever that rating changes: for
  the spot it starts on, after a switch, and when a new analysis re-rates
  the same spot (a spot left unrated keeps what was noted for it). When her
  spot's encounter safety is under `ENCOUNTER_WARN_SAFETY` (0.8) or its bad
  pull (`worst_pack`) over `ENCOUNTER_WARN_WORST_PACK` (6),
  `encounter_warning` names it, the causes and its first two reasons in a
  `farm-spot-encounter-warning` decision, and keeps it on the client
  (`farm_encounter_warning`) with the circuit. The dashboard raises a
  `farm-encounter` warning alert from that state only while autoplay's
  child is that circuit, so it ends when autoplay farms another circuit,
  leaves farming or stops, and does not depend on the decision history. A
  `farm-spot-encounter-clear` records a warned spot re-rated safe. The
  Farming tab adds an "Encounters" line to each spot, flagged when it
  warns, with the reasons in its tooltip. Every map she died on rated 0.40
  to 0.77 with bad pulls of 7 and 8; the maps whose bad pull stays under
  four health bars rated 0.80 and up.

A replay of her live state (savebed `world_7_79`, content v1.14.0, her kit
at 3 HP/s) with the encounter model:

- The Burnt Forest circuits she farms rate 0.40 to 0.46 with bad pulls of
  3 to 8.
- `world_17_72` rates 0.40 with a bad pull of 8, and `world_16_74` 0.77
  with a bad pull of 8.
- The best-rated XP spots, `world_19_76` (0.80, bad pull 3) and
  `world_15_73` (0.81, bad pull 5), earn a fraction of the circuits' XP.

She keeps farming the circuits, now with the warning.

Accepted limits:

- The encounter run is a second `nice`d analyzer process (about 60 to 90
  s) after each ranking and on healing or style changes.
- The thresholds are calibrated on one character and one zone, as is the
  analyzer's model.
- A heal near full health reports what it healed, not what it could, so
  the median understates her healing.

## Combat builds per spot (2026-11-26)

Live on 2026-11-26 she fought several monsters at once in melee on a spot
better suited to an area spell. The owner asked for a build per location,
chosen automatically or by the operator, with the matching gear set worn.
`builds.py` holds the builds; `FarmCircuitTask._choose_build` picks one for
the spot autoplay farms. The build is chosen for the spot, never the spot
for a build; only a caster build the operator fields on every spot changes
what the ranking rates
([the encounter verdict](#the-encounter-verdict-owner-decision-2026-12-05)).

| Build | Requirement | Routine (FarmTask) | Gear style | Encounter profile |
| --- | --- | --- | --- | --- |
| Melee | a weapon and a weapon school | her weapon, with the automatic Wizardry training plan | melee | her ordinary profile, `melee` |
| AoE caster | a known area spell (firestorm, icestorm, ...) her Wizardry can cast | its spell with spells only (the Wizardry kite; `casts_firestorm` covers every area spell) | caster | the spell's damage (sampled, else estimated), cost and her SP; up to 6 monsters, `--aoe-radius` half the spell's base range; `aoe-kite` |
| Single-target caster | a known damage spell (magic bullet, ...) her Wizardry can cast | its spell with spells only, one target | caster | the spell's damage (sampled, else estimated), cost and her SP, pack 1, `ranged-kite` |
| Bow | a launcher, its archery skill and 20 ammunition | the launcher pull, then her weapon | bow | the shot's damage at her archery level (an arrow that reaches its target always hits), the launcher's and arrow's delay, no shield, `melee`: bow training's whole kills (docs/AUTOPLAY.md, "Bow training"). Auto never picks this build |

The server refuses a spell above her Wizardry level
(`types/common/apply.c`), so a spell's level is its archetype's. A wand or
rod of an area spell is carried with the AoE set as a consumable but
fields no build: the farm casts, it does not fire wands (her firestorm L2
and icestorm L5 wands with Magic Devices 1 would be weak anyway), and the
gap says so.

- **Fielding is not training.** A fielded caster build makes the farm
  child cast its spell with spells only (`FarmCircuitTask._build_spell`,
  `FarmTask.fielded_caster`); the circuit's training plan and its until
  levels stay as they were, and leaving the build ends it. A fielded
  caster who cannot afford a cast above her healing reserve, with no
  charged mana crystal to draw from, fights with her wielded weapon by the
  ordinary melee rules (pack split with the melee pack cap, heals,
  retreat, flee and recall). Dry stays latched while there is recent
  hostile contact or the target she ran dry on is engaged, short of a full
  bar: that may span back-to-back pulls under continuous contact. While
  latched she casts no fight spell (no spell pressure, no finisher, its
  kite or neutral buffer), so one regenerated cast does not send her back
  to kiting. An opening ranged pull at a creature three or more tiles off
  may still spend a regenerated cast before she melees it. Out of a fight she rests for mana as the spell routine does,
  rather than pulling with her weapon, while her SP rises: after 60 s of
  quiet rest without a point gained she stops resting and the ordinary
  farm goes on. Without regeneration (no food, say) that costs up to 60 s
  of rest between fights. Before her stats arrive she is not dry. A
  `caster-out-of-mana` decision is recorded at most once a minute.
  Without a weapon she keeps the spell-only routine. The spot was rated
  for the caster build (owner decision, 2026-11-26): her melee fallback
  there is judged by the melee rules alone, not by that rating.
- **Spell damage.** A caster build's damage per hit is the mean of her
  sampled hits with its spell (one hit line per hit: an analyzer with the
  server spell model counts the hits a cast lands), kept per spell (a
  fielded spell never resets her training spell's) and saved in her
  character memory (at most 20 spells of 30 hits, with up to 60 cadence
  gaps each, once a minute). Before a hit is sampled it is
  the server's formula (`server/spell_util.c` `SP_level_dam_adjust`): the
  spell's base damage from the pinned server's `include/spellist.h` x
  (0.75 + Wizardry / 4) x (1 + the Pow bonus), rolled between the whole
  parts of 80% (plus a half) and all of it (Firestorm at Wizardry 15 and
  Pow 15: 12 on average), the rating marked `damage_estimated`; her spell
  path is taken as neutral. Swarms (bullet storm and swarm, meteor swarm,
  frost nova) fire copies of a child spell and get no estimate: they are
  rated only from sampled hits, with a reach of 3. No estimate is made
  before her stats arrive, and without the server's table an area spell
  is not rated at all.
- **One bar must kill.** A caster build is rated on a spot only when one
  kill there (the rating's average kill time over her cast delay, rounded
  up; an area cast hits the whole pack, so the same for a pack) takes no
  more casts than her bar beyond the healing reserve and her mana
  crystal's capacity pay (she draws the crystal mid-fight and banks it
  before each pull), plus what her SP regenerates between them
  (`spot_affordable`). Only the caster builds
  are gated: melee never is, even with her Wizardry training's spell
  model. The analyzer reports the
  average monster's kill, not the toughest's.
- **Choosing.** She plays on auto. The owner may pin a build for a spot she
  knows or for every spot in the Sera chat or over MCP (`set_build_choice`),
  kept in her character memory until the next Start (`GameState.build_choices`, at most 200 spots; "auto"
  for a spot clears its own choice); it applies at once. On auto, the
  analyzer rates her spot for every build she can field with that build's
  own profile (`farm_analyzer.build_profile`, `FarmAnalyzer.style_ratings`
  by build: after the merged run of the build she fields, one run per
  other build, once per ranking, kept apart from the ranking). A build
  whose profile her real numbers cannot give (a spell never sampled, a
  launcher not examined, a bar that cannot pay the spell beyond the
  healing reserve) is not rated, even while she fields it (its warn-only
  run then uses her ordinary profile, kept as melee's), and only a rating
  `encounter_rated` accepts counts. Fielding another build re-runs the
  merged run for it. She fields the safest: a build without an encounter
  warning before one with, then the most XP; among warned builds the
  highest encounter safety. She keeps the build she fields unless another
  is safer (hers warns and the other does not, or both warn and it is
  0.10 safer: at once) or earns 20% more XP an hour (not within an hour
  of taking hers up). The build she fields, since when and a pending swap
  are kept in her character memory, so a restart keeps the hold and the
  swap. Unrated, she keeps the
  build she fields (a new circuit takes it over), else her default plan
  (melee); a new ranking keeps each build's earlier ratings until it is
  re-run. An explicit (non-analyzer) circuit fields no build.
- **Unmet requirement.** An operator's build she cannot field falls back to
  the auto choice among those she can, with a `build-gap` decision and a
  "Build gap" warning alert. The "get this build" errand works towards the
  operator's unmet build here, else the AoE build while she cannot field
  it and auto (or an operator's AoE choice somewhere) wants it; with every
  spot set to another build, none (the gap still shows).
- **Learning a spell** (`LearnSpellTask`). Spell sellers and their spells
  are indexed from content at graph build (`WorldGraph.spell_offers`: each
  `generic/spell_seller.py` event's `slaying` list, with each spell's level
  and price from its archetype). The first target is Firestorm from
  Dunowen (`world_17_2_2` (5,9), level 15, 5 gold). She greets the seller,
  follows the spell's link, reads "X requires level N to use. Your wizardry
  spells skill is level M." and "X will cost you P. Is that okay?"
  (`Merchant.py` `SpellSeller`), and confirms only when she can cast it and
  pay it from true surplus (`_spending_reserve`: her cure reserve plus the
  heal restock, recall and identify-all reserves, and while unknown gear
  or valuables wait the identify-all fee itself, `pending_identify_fee`:
  the owner's order of 2026-12-07 is identify first; the same fee raises
  her cash buffer, so sales sell her valuables to fund identifying first,
  and the dashboard's "above her N reserves" includes it). Short, she does
  not go:
  the dashboard shows "Get this build: need 5g for Firestorm from Dunowen"
  (and a `build-errand-funds` decision) until the owner drops gold on her.
  "You don't have enough money..." is handled the same way. The trip uses
  the strict route policy of the other optional errands. A failed trip
  waits on its spell's own backoff (30 minutes, longer for a refused strict
  route);
  after three failed trips for one spell the errand gives that spell up
  (another that fields the build may still be learnt), with a "Learn
  errand failed" alert until the next Start or MCP's
  `retry_learn` (refused when nothing gave up; it ends the retried spells' route
  or dialogue backoff only, never a seller's money refusal) or the process restarts.
- **Swapping sets.** A build change that changes the gear style makes one
  apartment trip (`SwapSetTask`) when her chest holds, as her index knows
  it, a piece of the new style's set that beats what she wears, or the new
  build's consumables (ammunition for her launcher, area-spell wands): take
  them out, wear the pieces (the server takes off what each slot held),
  then deposit what is no longer her active set. The AoE and single-target
  casters share the caster set, so a change between them makes no trip,
  and stored area wands are not fetched for it (the farm does not fire
  wands).
  Items deposited earlier in the session may come back on that trip. The
  trip skips the routine 30-minute wait between storage visits, never a
  failed trip's backoff.
- **Suggestion.** The Farming tab lists the best set for the spot's build
  from what she owns: per slot what she wears or carries first (the gear
  scorer's best), then what her chest holds for that build, and the stored
  consumables.

Not done: shop items that would improve the set (no examined shop stock is
cached), choosing icestorm or another element per spot by monster
protections, and fighting with wands.

## The encounter verdict (owner decision, 2026-12-05)

From 2 to 5 December (level 41, 362 health, slash 40, Wizardry 15 with
Firestorm, the operator's AoE build on every spot) she died about ten
times to packs in the Burnt Forest (`world_17_72` to `world_19_73`:
charred treants, singed saplings, burnt drows; "2 attackers at once:
charred treant, singed sapling"). The encounter model rated those
circuits 0.003 with a bad pull of 18, yet they ranked first to fifth and
she farmed them, since the rating only warned. After a death left
depletion 7, the cure (31s 90c) was short of her 12s 40c with nothing to
sell; the cure-funding farm started at 20:01 and she then waited 13 hours
("no farm spot is usable yet"). The owner approved three fixes.

- **The verdict gates the choice** (`farm_analyzer.encounter_passes`,
  `navigation._analyzer_farm_choice`). A spot the encounter model warns
  about (encounter safety under 0.8 or a bad pull over 6) is not farmed
  while another passes. The choice looks in the objectives' own rankings
  first; outside depletion, when none of theirs passes, the safety
  ranking's passing spots are next (in its order). Until any rating is
  known (an older analyzer, or right after a start) an unrated spot
  passes, so nothing changes until a rating arrives; a new ranking keeps
  the previous one's ratings by spot identity until its own encounter run
  succeeds (`_carry_encounters`; while merged runs fail or are cancelled
  the ratings carry on); a carried rating that run does not replace
  lapses. Once any rating is known (`FarmAnalyzer.ratings_known`, since
  she started), an unrated spot no longer passes: it joins the fallback
  as if rated just at the deadly boundary (0.40; recent failures still
  come first). A circuit whose spot is re-rated
  deadly while nothing else is usable is left (`farm-spots-exhausted`), as
  a quarantined one is. When nothing passes
  anywhere, the warned spots whose encounter safety is at least 0.40 are
  the fallback, the fewest recent failures (`recent_kit_failures`, as on
  the funding farm) and then the highest encounter safety first; then the kit-hazard
  fallback, also without a deadly spot. A spot under 0.40
  (`ENCOUNTER_DEADLY_SAFETY`, the analyzer's own "deadly" band: an
  expected pull costs at least two thirds of her health) is never farmed,
  fallback or not; with nothing else she waits. The warning, its alert and
  decisions are unchanged.
- **The cure-funding farm** keeps every rule above (safe approach, safe
  spot, the danger cap, no kit-hazard fallback, three deaths and the
  24-hour backoff) and applies the same verdict to the spots they leave.
- **Lower-level spots are ranked** (`MIN_XP_FRACTION`). Both analyzer runs
  pass `--min-xp-fraction 0`. With its default (0.35 then), the analyzer
  hid every spot whose XP per kill is under that share of her kill cap:
  for her slash 40 it ranked 15 spots (monster level 39 to 46), each a
  Burnt Forest map her kit had failed on or a spot behind an unmodelled
  approach (Hemlock Cave, the Underground City, Dragons Island), so the
  funding farm had nothing. A replay of her state at 0 ranks 309: 96 with a
  known approach, danger under 71 and no encounter warning, 58 of them
  earning over 2,000 copper an hour (the Eld Woods and Strakewood
  islands). Runs take longer: in the replay, one at a time, her melee
  ranking and encounter runs took 50 and 58 s (live: 18 s for the
  ranking), the Firestorm build's 273 and 275 s. So a new ranking waits up
  to ten minutes (`ENCOUNTER_GRACE_SECONDS`) for a running encounter run
  before it cancels it, instead of cancelling it at once: re-rankings at
  most every ten minutes can no longer cancel every encounter run.
- **The ranking rates the operator's caster build**
  (`FarmAnalyzer.ranking_profile`). While the operator fields the AoE or
  single-target build on every spot (`build_choices["*"]`) and she can
  field it, the ranking run uses that build's own profile (`build_profile`:
  its spell's sampled or estimated damage, cost, her SP beyond the healing
  reserve and regeneration, pack cap and reach), and the Farming tab
  shows it. Before, the ranking always rated her weapon: the tab read
  "melee", spell damage 0, max mana 0. Auto, a melee or bow choice, a
  per-spot choice or a build she cannot field keep her ordinary profile.
  The merged (verdict) encounter run then rates that same build, even
  before the circuit fields it; the per-build runs still derive every
  build from her ordinary profile.
  This is not why the Burnt Forest rated near zero: its merged rating was
  already the Firestorm build's (`encounter_style` "aoe-kite"). Firestorm
  at Wizardry 15 hits for about 11 (estimate 12) on a 13 SP cast, five
  casts a bar beyond the healing reserve, and her melee rates the same
  circuits 0.045 in a replay. Ranked for that build, the spots it handles
  (monster level 11 to 25: Slime Tunnels, the Strakewood and Eld Woods
  islands) rate 0.84 to 1.

Since analyzer v4.3.0 (https://github.com/atrinik/tools/pull/49) the verdict
sees casters and archers. v3.11.0 charged them a flat 20 or 12 health a pull,
while one icestorm of an Underground City II sorcerer hits for about 100. On
2026-12-23 it rated `underground_city_4_2_-1` 0.96 with a bad pull of 6, a
pass, and she recalled out of every fight there within minutes; with her kit
of that day v4.3.0 rates it 0.62. `underground_city_3_4_-1` (0.95, now 0.72)
already failed on its bad pull of 7: she went there because nothing was rated
yet after a restart. Her Burnt Forest farm `world_17_72` stays at 1.00. The
limits are unchanged.

Accepted limits: the thresholds are the warning's, calibrated on one
character and one zone. Until the first encounter run since she started
has rated a spot, unrated spots pass: for a minute or two after a
restart's first ranking, until its encounter run is done, or while her
memory holds no landed heal, she may start towards a spot the rating then
rules out (until her heals were kept, 2026-12-23, every restart lasted until
she landed one; the first restart onto that version still does). The kept
heals are of every heal spell she casts, so a much better one is underrated
until about 30 new heals have landed; the next farm tick re-chooses, and a deadly one is left. While
merged runs keep failing, carried ratings may be stale, from another build
too. A caster ranking
profile is judged from her own state and the world graph's spell levels,
so it applies from the first ranking after a restart. A caster ranking profile that her
bar stops paying (depletion lowers her SP) switches the ranking back to her
ordinary profile, a re-ranking at most every ten minutes. When every spot
is deadly outside the funding farm she waits with the
`awaiting-farm-ranking` decision and no dedicated alert. The farm score's
shadow (`farm_shadow_snapshot`) does not apply the verdict.

### Spots worth no XP (owner decision, 2026-12-10)

On 10 December (character level 52, slash and Wizardry 41) the verdict
warned about the top Balanced spots, the Underground City circuits (bad
pull 11 > 6, encounter safety 0.91). The choice then took the safety
view's passing spots. That view is ordered by safety and, with
`MIN_XP_FRACTION` at 0, holds spots below her experience range: from
17:51 every kill was "not worth any experience" (killer bees of level 12
and 13, among others). The 10-minute no-XP check quarantined each map and
the next pick was another such spot, nine maps by 19:43. In the six
minutes before, those circuits had paid her about 143,000 XP.

While she farms for XP (the xp and balanced objectives, outside depletion
and the cure-funding farm), a spot the ranking expects to pay her no XP
(`farm_analyzer.pays_no_xp`: its `xp_hour` is a number at or under 0)
comes after every other choice of the verdict
(`navigation._analyzer_farm_choice`). The verdict and its fallback choose
among the spots that pay first: a passing spot that pays, the objectives'
own and then the safety view's; else a rated, warned spot that pays and
is not deadly (an unrated spot, its danger unknown, only while it
passes). Only with none of those does the choice run over every spot as
before, so a passing spot worth nothing still beats waiting. A spot
without an `xp_hour` is not known to pay nothing. Deadly spots stay
barred; the kit-hazard fallback, the money, loot and safety objectives,
depletion and the funding farm are unchanged.

Accepted limits: the ranking's `xp_hour` is rated for one profile
(`FarmAnalyzer.ranking_profile`): the operator's caster build when it is
chosen for every spot and she can field it (as live on 10 December: the
Farming tab's profile was Wizardry with Firestorm), else her weapon.
With the auto build choice, a spot that pays only another build she
might field there (`builds.choose`) counts as paying nothing, so she
prefers spots that pay the ranked profile. That can cost XP, but never
sends her to a spot the ranked profile earns nothing on while a usable
spot that pays it is one the verdict lets her farm (a passing one, or a
rated, warned one that is not deadly). Matching the build she would
actually field means repeating `builds.choose` (operator choices,
affordability, its own verdict, the one-hour hold), which this rule does
not. A spot that pays very little still counts as paying. The
dashboard's objective override reads "depletion" whenever the farmed
objective differs from the chosen one, this fallback included.

## Measured farm yield (2026-12-17)

Live, on 2026-12-17, at level 60 (Wizardry 50 AoE caster, slash weapons
45), the analyzer expected about 1.5 to 1.7M XP/h from the Underground City
level-1 circuits; she made 80k to 220k XP/h (580k at level 59). A
monster-mix investigation the same day found the analyzer's XP per kill
right for her maps: orcs of level 36 to 40 pay about 9 to 11k a kill,
exactly what the server pays, and single-skill awards dominate. The gap
is the kill rate, about 87 to 90 kills an hour assumed against about 21
real ones once travel, rests, recalls and quarantines count, and about
40% of her kills paying no XP on the approach (the overworld ogres, the
entrance orcs of level 30 to 35). So the xp ranking ordered spots by
inflated, uncalibrated rates. The playtester calibrates its ranking with
what she measured; the analyzer's rating itself is fixed separately in
`atrinik/tools`. Her measured rate captures her real kill rate and rests
on the spot's maps; the walks to and between them, with their zero-XP
approach kills, are outside it (below), so it still reads somewhat high
for a spot with a long approach.

- **Measured.** The live-XP window of the underperforming check
  (`FarmCircuitTask._observe_underperforming_spot`) also adds each
  observation (time on the current leg's map, XP gained and her kills, the
  "You killed ..." lines) to the spot's measured yield for her current
  level band of five character levels (`navigation.yield_level_band`).
  Unlike the 30-minute window it is never reset. The same rules apply:
  only on analyzer spots farmed for an XP objective (`xp`, `balanced`).
  Time off the leg's map (service trips, walks between legs) and any gap
  over 60 s between observations (most reconnects) does not count; a
  shorter gap on the same map, a quick reconnect included, counts as
  farming time.
- **Guarded.** No observation starts before her XP is known (her stats).
  One observation that gains more than 250,000 XP and more than half an
  hour of the spot's predicted rate (`_implausible_gain`) is dropped, from
  the window too: a stats glitch can put her whole XP total into one
  observation, and the measured yield is never reset. A record above
  four times the analyzer's `xp_hour` (`MEASURED_YIELD_MAX_RATIO`; the
  analyzer over-predicts) is implausible and never used.
- **Persisted.** In `GameState.farm_xp_yield[spot]["bands"][band]`
  (`seconds`, `exp`, `kills`), saved in her memory with the rest of the
  record at most every 60 s (a restart can lose the last minute), at most
  four valid bands per spot, the newest kept, each number capped
  (`client.load_xp_yield`).
- **Used.** A spot's record counts once it holds at least an hour
  (`MEASURED_YIELD_MIN_SECONDS`) and is plausible. The calibration factor
  is the median measured/expected ratio of at least three such spots
  (`MEASURED_YIELD_MIN_FACTOR_SPOTS`) at her current band, else at the
  newest earlier band that has three (bounded to 0.01 to 10). With a
  factor, `seam_ranking` orders the xp ranking by calibrated rates
  (`calibrated_xp_ranking`): a spot measured at her current band by its
  measured rate; else one measured at an earlier band by its `xp_hour`
  times its own ratio there; every other spot by its `xp_hour` times the
  factor. Spots with their own rate are merged into the scaled ones, which
  keep the analyzer's order. The comparable-spot rule (nearest first among
  spots measuring at least 80% of the tier's first) and the route shadow's
  farm score (`route_costs.spot_rate`) read the calibrated rate too, but
  only when a factor exists: without one, measured rates and the
  analyzer's unscaled ones are never compared.
  Without a factor (fewer than three measured spots at any band) the
  order is the analyzer's: one or two real rates against inflated ones
  would not compare fairly. Without any record it is the analyzer's
  ranking, unchanged.
- **Unchanged.** The analyzer's `xp_hour` stays on each spot
  (`xp_hour_expected` repeats it), so the encounter verdict, `pays_no_xp`,
  the kit hazard, quarantines and the underperforming check judge as
  before; only the order among spots the choice already allows changes.
  The money, loot, balanced and safety rankings are not calibrated.
- **Shown.** `/api/state` `farming_analysis.measured_yield` lists her
  level band, the thresholds, the factor and the band it comes from and,
  per spot measured at her band, `xp_hour_expected`, `xp_hour_measured`,
  `xp_kill_measured`, `kills_hour_measured`, `measured_hours`,
  `measured_ratio` and `measured_used`; the ranking rows carry the same
  fields plus `xp_hour_calibrated` and `xp_calibration` ("measured",
  "earlier", "scaled" or "unscaled"). Every number is finite.

Accepted limits: until three spots are measured for an hour the order is
the analyzer's. An earlier band's per-spot rate is an approximation: its
ratio divides the old measurement by the analyzer's current `xp_hour`, so
times that `xp_hour` it is in effect the rate she measured at the earlier
band, not rescaled for her new level (the band's factor, for unmeasured
spots, is computed the same way). Spots she never farms are
only scaled, so a spot the analyzer over-rates less than the median still
looks worse than it is. The `balanced` objective's score mixes XP and
money inside the analyzer and is not calibrated.

## Packs on a walk: cornered and outclassed (2026-11-24)

Live (v1.101.0, the Old Outpost on the mana-crystal errand) Sera at level
37 stood 14 minutes among the Outpost's level 12-24 residents without
fighting: four level 16 lava golems in the exit room, then boxed in at
(16, 6) by walls on five sides, two level 17 stone giant master guards
and a lava golem. Two hostiles within 4 tiles made the walk's defence
(`NavigateThenTask._defend_while_navigating`, which the farm circuit's
legs also use) split the pack: clear, combat off and a retreat step,
twice a second. With no retreat square it did nothing else, so the fight
below it was never reached; 100 of the 102 attacks on her missed.

- **Outclassed creatures are no pack.** A hostile whose authored level
  (the world graph's, for this map and the maps tiled to it on the same
  floor, `WorldGraph.floor_maps`) is more than
  `OUTCLASSED_LEVEL_GAP` (10) below hers counts toward neither the
  pack split (two within 4 tiles) nor the pack avoidance and pack pull
  (two within 6). One she is not there for is a passer-by she leaves
  alone unless it blocks her way (below, "Passers-by on the way"); it
  still counts as a threat for retreats and the critical escape. Never
  outclassed: a creature of unknown level, and an authored caster of the map
  or of a map tiled to it (`area_caster_identities`). A monster whose spawn
  rerolls its level from the map's difficulty (`item_condition`, server
  `spawn_point.c`; `WorldGraph.level_rerolled`) counts at the highest level
  it can roll there (`WorldGraph.highest_level`: a quarter and 4 above the
  difficulty): the difficulty 60 world_2_67_-2 spawns ghouls authored at a
  low level, while the big rats of a difficulty 3 map stay under level 8
  (live, on 2026-12-23, two of them held her at level 66).
  `OUTCLASSED_PACK` (3) or more outclassed creatures within 4 tiles are a
  pack again: then none is outclassed (unless her farm's cone can hurt
  none of them: below). The protections against dangerous
  packs stand: creatures 4 or more levels above her are avoided as before,
  and two within the gap still split.
- **A pack that closes her only way is fought in the end.** The avoidance
  of a pack at range (two or more within 6, two squares round each) had no
  end: live, on 2026-12-23, two ghouls on the corridor between two maps of
  her own farm held her for six minutes. Once it alone has closed her way
  for `PACK_WAY_SECONDS` (20), she goes on as on her destination map and
  fights them in reach (`navigation-pack-in-way`) without splitting them,
  until none is in reach or she is at her flee line. Only a pack of at most
  `PACK_WAY_MOST` (3), and only while of all within 6 none is a caster of
  the map, of unknown level, `DANGEROUS_LEVEL_GAP` above her by its authored
  level or of a kind that out-healed her. It starts only above her heal
  line, and never on care crossings or critical escapes.
- **Cornered, she fights.** Cornered is a pack split with no retreat step
  that gains distance from the nearest attacker (`_retreat_step` with
  `probe` and `gain_only`, which sends nothing): an equal-distance step
  only shuffles her beside the pack with combat off. The split's own
  step is likewise one that gains distance, even into an alcove over an
  open square to the side. Without one she fights the
  closest attacker (`_cornered_split`, recorded once per creature as
  `navigation-cornered-fight`), as the farm's cornered breakout does: one
  beside her, or one farther off only while she is being hit (else she
  holds, combat off, and lets them come, for at most
  `CORNERED_HOLD_SECONDS` (8 s) of such a hold, after which she fights
  the nearest and goes on fighting while she stays cornered and
  overwhelmed; the hold's clock restarts only when a gaining step
  appears, when she is no longer overwhelmed, and on a new walk). The attacker she fights stays
  her target until it dies or is more than 4 tiles off, so a square
  opening mid-fight, or her step toward one farther off, does not turn her
  back into a combat-off retreat. Off her side it stays her target only
  while no other attacker is beside her and hit text of the last 3 s names
  its kind, by name or visual name, case, underscores and word order
  aside (hit text names no individual, so another of the same kind
  hitting her also holds it; with no name in the text any hit does). The
  target is dropped as soon as she is no longer overwhelmed or it is not
  within 4 tiles; until then the pack avoidance (combat off and a replan)
  does not interrupt that fight. A heal, and the critical escape, still
  come first.
- **Boxed in by dangerous ones, she fights too.** She steps away, combat
  off, from a creature `DANGEROUS_LEVEL_GAP` or more levels above her
  within two tiles. Live, on 2026-12-24, six of them held her in a corner
  for ten minutes, combat off three times a second at full mana. With no
  step that gains distance from them (the same probe), a hit or miss at her in
  the last 3 s and where the last resort may fight (no hold-fire), the
  dangerous ones that attack her (`_hit_by`: by their kind) count as any
  other attacker and the cornered rules above decide. One that leaves her
  alone is left alone, as a passer-by is, while she fights the others; when
  the hit text names no creature in view (a spell's), any of them counts.
  The low-health hold stands aside meanwhile: heals go first, and between
  them she fights; a tick that sent a heal, or waits for her action timer to
  cast one, starts no fight. While her health is safe, the one she fights so
  stays her fight as long as it hits her within two tiles: the square she
  closed in from is no way out. At low health, or after that, a step that
  gains distance is taken again.
  A key hunt of the farm circuit also asks for the emergency recall on its
  walk, as a farm walk does.
- **Cornered by ordinary attackers at low health, she fights too**
  (2026-12-26). Below her heal line the safety's hold sent a clear and
  combat off every tick, with no square to step to. With no step that
  gains distance from the attackers within four tiles, one that hits or
  misses her beside her, and no hold-fire, the hold now stands aside. One
  farther off does not count: closing in would open a way back, and she
  would step to and fro. She fights the one beside her, whatever she was
  committed to: her heal goes first, a tick that sent one or waits for her action
  timer starts no fight, and otherwise the pack rules below go first
  above the pack's flee line, her weapon only at those beside her, and then
  the cornered rules, her cone before her weapon. A step that gains distance is still taken instead.
- **No resent hold.** A pack split that repeats the last tick's (same
  square, same creatures within 4 tiles) sends neither its clear nor
  combat off again, unless combat was turned back on meanwhile; a retreat
  step in flight is waited for, as before.
- **Firestorm before the split** (owner decision, 2026-12-18). Most of
  her fights happen on walks, and a farm circuit's walk had only the
  cone finisher: a pack on the way was split with combat off, and
  cornered she swung the sword. Now the walk's
  defence (`_defend_while_navigating`, `_attack_task`) fights a pack
  as the farm does ([Firestorm pack tactics](#firestorm-pack-tactics-2026-12-06))
  before it would split it. It does so when she is overwhelmed (two or
  more within 4 tiles), with no hold-fire, no safety hold, no critical
  escape and no heal or meal sent this tick, and with her health above the
  farm's flee line for the pack (`_fight_line`: `pack_flee_line`, or the
  graded line of a fight her outlook holds): the walk's fight
  threats within `CONE_MAX_RANGE`, passers-by left out, and on the farm
  map only the farm's active threats (`FarmTask.is_active_threat`: hitting
  her, engaged, or within their detection radius), so she never opens on
  an idle group the farm would leave. Off the farm map every such threat
  counts: there she fights only pressed, cornered, in an approach stand or
  under seam contact. Then, for a fielded cone caster, the farm's
  combat guard holds (`hold_caster_combat_off`), the last cone is judged
  (`_settle_cone_effect`), and she casts at the pack (`pack_cast`, the
  shot covering at least two of it, waking no bystander: only the pack
  and her committed target are in the fight). Between casts she holds,
  or takes one gaining retreat step of her own from one beside her
  (`cone_pack_hold` with the walk's `_retreat_step`: the farm's retreat
  knows only the farm map), but none off a defensible square an approach
  stand holds. Entering the hold without a cast, she sends one clear, so
  a walk step in flight does not carry her into the pack (a cast sends
  its own). A pack she cannot win (`cone_pack_hopeless`:
  more than 4, an authored caster, an out-of-league kind, none she can
  hurt, low SP) or with no such shot is split as before, recorded once
  per pack and reason as `navigation-pack-split targets=... reason=...`
  (`cannot-cast` when she can no longer cast it at all).
  The walk's ranged pack pull stays out of it. Not on a neutral farm.
  Hold-fire keeps its meaning: on a transit map she still walks past a
  pack that leaves her alone. She casts only where she would fight it:
  pressed, cornered, an approach stand, seam contact, or the farm's own map.
- **Every walk, every build.** A walk that is not a farm's (home, a
  vendor, storage, the apartment, a quest step, exploring) fights the same
  way: its attack helper is a `FarmTask` with no farm map, used only for
  its attack rules, with the walk's safety (`_attack_task`). It fields the
  cone of a cone caster build (the client's `active_build`,
  `builds.build_spell`); on any other build it casts the cone she knows
  (`pack_cone_spell`).
- **Cornered, the cone first.** A cornered fight (above) with attackers
  beside her casts the cone at them first (`FarmTask.cone_stand`, recorded
  `navigation-cornered-cast`; any bystander but a dangerous one), holding
  between casts with combat off, at any health, as the farm's cornered
  breakout does. Without SP and crystal charge, or with no cone that
  reaches one of them, she fights with the sword as before, and the
  combat guard stands aside (`_note_melee_fallback`).
- **XP.** Kill XP is split by each skill's share of the damage
  (`award_kill_exp`), so a walk's pack kills now feed Wizardry rather
  than her weapon's skill (owner accepted, 2026-12-18).

Accepted limits: the level gap reads authored levels only, not her
equipment or theirs; a pack split (one she does not cast into) that
does find a gaining step still retreats with combat off, stepping again each time the pack closes in;
the farm map's own pack split (`farm-pack-split` in `FarmTask`) counts
every active threat but its passers-by (its walk hands the farm the
authored levels: `outclassed_ids`), with its cornered breakout
unchanged. A walk's cone fight casts at the walk's tick (the engine's
cone wake is the farm tick's), and after it the walk's usual recovery
hold waits for 80% SP (50% unless she fields a caster build).

## Fighting on the way (owner request, 2026-12-22)

The owner: "I even saw her not really fighting much at all when moving to
her farm or her current target, even if a few firestorm casts would kill
off her enemies quicker." On her farm a melee build already cast at packs
("Every build" above). Its walks never did: the walk's cone was a fielded
caster build's only, and off the destination map she held fire and walked on
under every attack until she had not moved for 4 s. Measured on her at
level 64 (Wizardry 52), a Firestorm did about 94 damage a second to each
enemy it covered and her sword about 21, so the cone was the better attack
even at one enemy.

- **One decision** (`FarmTask.attack_plan`, carried out by `attack_now`),
  asked by the farm's tick and by every walk's defence, on every build. It
  answers "cone" (cast, or hold combat off until her timer allows it),
  "melee", or nothing: the caller splits the pack. A fielded cone caster's
  packs keep their own rules (`pack_cast`, `cone_pack_hold`).
- **The faster attack** (`cone_outpaces_weapon`). The cone's hits on
  everyone it covers, at her Wizardry level and less their authored
  protection, over its 1.125 s timer, against her `dam` over her
  `weapon_speed`. Two enemies in the cone double it.
- **One enemy** (`lone_cone_shot`, recorded `lone-cast`). The cone when it
  is the faster attack, wakes nobody and, on a build that is not a
  caster's, leaves half her SP (`LONE_CAST_SP_SHARE`) for a pack, a heal
  and an escape. Else her weapon. Not on a neutral farm, nor while the
  farm trains her weapon's skill (kill XP goes by damage).
- **Pulls** (`pull_spell_item`). A farm without a spell of its own never
  picks a cone to pull with: it reaches four tiles, and pulls start up to
  seven away. In a row pulled
  [in turn](#pulling-a-row-in-turn-owner-decision-2026-12-22) her cone wakes
  no neighbour, unless she is cornered (`cone_stand`); one after another
  they cost her no more than half her SP, and two at once never the healing
  reserve.
- **Pressed on her way** (`_pressing`, recorded `navigation-pressed`). On
  a transit map she still walks past whoever leaves her alone, and past one
  she outruns or that does her no harm. She stops for attackers within 4
  tiles whose kind has gone on hitting or missing her for 2 s
  (`PRESSED_SECONDS`) while she lost 2% of her health in 5 s
  (`PRESSED_DAMAGE`), when the decision above has an attack for them and
  her health is above that fight's flee line. Whoever stands within those 4
  tiles is then in the fight. With her weapon she stops only for one beside
  her: a shooter she cannot get at stops no walk. Never with an
  out-of-league creature that near or a dangerous one within 5 tiles, on a
  care crossing, in a critical escape or starving, while her heals lose
  (`healing_outpaced`), or on a neutral farm's own map. Once she has
  stood in such fights for 10 s without doing damage
  (`PRESSED_STALL_SECONDS`) or 60 s without a kill, gaps between them aside,
  she walks on and stops for none for 30 s; standing to heal meanwhile does
  not count as cornered. When a fight ends so, or is no longer
  one she takes, she walks on, without resting under their hits.
  A creature far below her is fought only with the cone, or to finish one
  she has begun; otherwise it stays a passer-by (below).
- **Mana.** Every cast leaves the healing reserve. After a fight she walks
  on with half her SP (`RESUME_SP_SHARE`; a caster build waits for 80%).
  A trip that is neither a farm walk (a key hunt's is one) nor urgent, so a
  quest or exploring, rests to `TRIP_SP_SHARE` (80%) once nothing hits her
  or is in view (creatures far below her aside), for at most `TRIP_REST_SECONDS` (120), also after a fight she walked out
  of (`_rest_due`): each fight on the way owes one rest.
- **Lines.** In a walk's fight whose outlook holds, a build that is not a
  caster's heals and flees by the graded line, topping up before the next
  burst (`heal_first`), as on the farm; not while her heals lose, nor on a
  careful walk home (`RecoveryTask._careful`), which keeps its early lines.
  Retreats, the critical escape, recalls and heals still come first.
- **Never burnt** (`FarmTask.spared`). Another player (a party member
  included) is never a target of the farm or a walk (`other_player`: by
  her authored names, or a white name without them), and no cone is aimed
  at or covers one, nor a peaceful creature she is not here for. A player who hits her still
  counts for the critical escape.
- **Where magic is refused** (`harmful_magic_refused`) no cone is cast: a
  map authored `no_magic` or `no_harm` (towns), or a square or map whose
  refusal the server has sent her within the hour.
- **Cornered** on any build, the cone goes first at those beside her when it
  is the faster attack (`cone_stand`).

Accepted limits: the comparison takes every swing to hit and every cone to
do its average, so it favours the weapon. A kind is known by its name in
the hit text: of two alike, both count as hitting her. The contact test
sees only hits and misses, so a caster beyond 4 tiles stops no walk; her
way out of its reach is the answer to it.

## Passers-by on the way (owner decisions, 2026-12-11)

Live (2026-12-11, `old_outpost_0202`): Sera, level 54 and fielding the
Wizardry cone build, was on Galann's Revenge's kill step for Torathog
(stone giant, level 19, at (12, 20)) and circled the map's level 16 lava
golems instead, never killing them. Firestorm does not hurt them; the
spells-only farm kited one or two of them (`targets` took every threat
within 3 tiles, and a hit committed her to its attacker), and split from
three as a pack (`farm-pack-split reason=futile`). The owner's rule: on
the way to an objective, a monster far below her that does not block her
way is left alone. It holds on every walk with a defence (quest and farm
trips, errands, the recovery phase's walk home), on the maps she crosses
and on the objective's own map. A walk home that holds while its rod's
recall is under way is an exception: she holds rather than walks
(below).

- **Passer-by.** Outclassed (as above) and not one she is there for: on a
  farm's own map its species (`target_pattern`; a farm naming none is
  there for every creature), a priority spawn's named creature
  (Torathog), any creature on or beside a priority spawn, and a peaceful
  occupant of one (`FarmTask.hunts`); anywhere else none. A pack (3 or
  more within 4 tiles) has no passers-by, unless her farm's cone can hurt
  none of them (owner decision: `FarmTask.spell_cannot_hurt`, immune to
  its element or her casts did nothing; `outclassed_in(futile=...)`).
- **Left alone.** Passers-by are left out of every fight she chooses (the
  farm drops them from its threats as it does unrequested peaceful
  creatures, `FarmTask.passers_by`; the walk from its fight choices,
  `NavigateThenTask._passers_by`), get no held-fire halo, and an
  engagement with one is dropped (`passer-left`,
  `navigation-passer-left`). Their hits start no fight (`passer_contact`:
  hit text names only their kinds, or only they stand beside her): no
  contact commit, no off-screen-contact retreat, no cornered last resort.
  A hit while combat is off makes the server select the attacker and
  turn combat on (`attack_player_retarget`); after safety she turns it off
  and clears the target, and the tick ends there, as a clear in the same
  server tick would drop them (`socket_server_command_queue_reset`).
- **One that presses her** is fought when her cone goes at it
  ([Fighting on the way](#fighting-on-the-way-owner-request-2026-12-22)).
- **Safety is unchanged.** Heals, the flee line and its attacker count
  (neutral farms too), out-healed retreats, emergency recall and retreat
  steps count passers-by. Alone, outclassed creatures call an emergency
  recall above the hard floor only by the damage they do
  ([recall for real danger](#recall-for-real-danger-2026-12-18)), so a
  walk blocked by them fights the one in her way instead. In a critical escape their hits corner her as
  anyone's do and she fights whoever is beside her; a pack split's
  cornered probe steps from them too, though it fights only the pack.
- **One that blocks her way is fought**, judged by her own movement, not
  a second search: on the farm, her patrol step goes round passers-by
  where a way goes round them, else steps on into them, and such a step
  that does not land on a passer-by's square makes it the one in her way
  (`passer-in-way`; one that steps into a step going round them is an
  ordinary failed step); on a walk, once her own plan finds no way on
  (NavigateTask's `_no_route_since`), and no way goes round the live
  occupants in view now (her goal square, an NPC's say, left open unless
  a passer-by within reach stands on it), the
  first passer-by within `PASSER_REACH` (4, the gap the walk closes to
  fight) along the way that opens with their squares open is in her way
  (`navigation-passer-in-way`, `_blocking_passer`). Hit or not, held
  fire or not.
- **One that pesters her is fought** (owner decision). After
  `PASSER_PEST_SECONDS` (60 s) with no step of hers in which passers-by
  alone hit or missed her (`PasserPest`; a step, a 10 s gap or a fight
  of hers starts it again), the nearest of the named kind is fought
  (`passer-pest`, `navigation-passer-pest`), ending the contact that held
  the circuit's errands. Their hits keep no rest from her on the farm
  (pull rest, training rest): she stands, so the count can run. On a walk
  it counts only while she is committed to nothing else in view.
- **With her weapon when her spell cannot hurt it** (`cone_useless`) and
  she wields one: the ordinary melee rules for that engagement only
  (`FarmTask.engage_blocker`, `passer-weapon`, the `no_shot_melee` switch
  a target with no shot gets). The spells-only rule stands for the rest.
  The passer-by she fights stays her fight, in her way or pest, across
  the walk's hand-over and out of league or not: on the farm while she is
  engaged with it within `CASTER_MAX_RANGE`, on a walk while it is within
  `PASSER_REACH` and nothing else comes first (which lets it go).
- **Something else first.** A walk fights no passer-by while she is
  committed to anything else in view or hit by it, and looks for one in
  her way only with nothing else (not a passer-by) within `PASSER_CLEAR`
  (6, her pack pull's reach). Her targets are fought however far below
  her.
- **Nothing under way, no passers-by.** A walk whose navigation failed,
  the farm circuit's escape from a failed route (and the walk's own
  defence for `ROUTE_FAILURE_ESCAPE_GAP_SECONDS` after it,
  `_passers_off_until`), the recovery phase's defence, and a walk home's
  hold while its rod's recall is under way
  ([home by rod](#home-by-rod-of-recall-owner-decision-2026-12-11)) fight
  every attacker as before (`_defend_while_navigating(passers=False)`).

Accepted limits: on the farm her way is her patrol only, so a passer-by
between her and a target she is engaged with is not judged; a walk's
passer-by blocking her way farther than `PASSER_REACH` off is left as any
creature that far, and one with something else within `PASSER_CLEAR` (a
bat over water beside her) waits on it, unless its hits make it a pest;
whether her spell can hurt a
creature is known only for cone elements and cone casts; a cone at her
target still burns a passer-by inside it (a pack cast wakes none, as for
any bystander); a passer-by's hits hold the circuit's errands while they
last: for up to a minute while she stands, longer if it follows her as
she moves; a dry caster's rest under them is not cut short by its stall
clock (`_dry_rest_rising`), only by the minute; safety still counts a
passed pack, so three golems near her set
the farm's flee line to 94% (`pack_flee`) and a hit among them still
sends her into the low-health retreat; and her own target counts toward
`OUTCLASSED_PACK`, so Torathog and the two stone giant captains beside
his spawn ((12, 17), (13, 22)) are a pack her cone can hurt.

## Retreat tactics (2026-11-25)

Live (v1.106.0, the Burnt Forest, level 31-40 charred treants, singed
bears, deer and saplings, all melee) she died five times in 90 minutes,
never with a recall. On `world_16_74` a `farm-pack-split`
from two treants turned into a pack of eight within 23 s of retreating:
her steps ran past the other spawns, which acquire her within 3 tiles.
`healing-outpaced` at 90% then made each retreat an `emergency-disengage`
(combat off), and her retreat ran a loop around the map with the treants
following until she was cornered at a map edge. At 16:15 a retreat's seam
step onto `world_17_74` put her under the walk's transit hold-fire
(`navigation-transit-hold-fire`): combat off and target dropped with three
attackers on her, and two corpse probes were queued mid-fight.

- **A retreat wakes nothing new** (`FarmTask.retreat_hazards`). The
  farm's retreat (`low_health_retreat`, which the pack split, the
  out-healed run and the emergency disengage all use) counts, for each
  step, the hazards whose radius it enters:
  - each visible hostile not in the fight, with its detection radius;
  - each unengaged known spawn of the farm map, with its authored radius
    (`resident_spawns`, every aggressive resident's spawn, as the pull
    squares use).

  In the fight are the engaged target, the attackers of the current
  pursuit (within `PURSUIT_WINDOW_SECONDS`), and anything within 2 tiles
  of her.
  A spawn with a hostile in view within a tile of it is that hostile's,
  one within its radius of a creature in the fight is taken to be that
  creature's, and one whose own square is in view with nobody near it,
  and whose radius held a cleared-trail square within
  `TRAIL_QUIET_SECONDS` (60 s), is taken to be empty or asleep. A spawn
  out of view always counts. On a neutral farm
  visible creatures are no hazard. Steps are ranked by:
  1. a continuation (escape depth 2 or more);
  2. getting clear of every threat's side: at once (separation 2), or by
     a walkable, unoccupied, hazard-free square beside the step (not her
     own) that is. A step that can do neither only circles an attacker
     with combat off;
  3. fewest hazards;
  4. off every threat's side now;
  5. the cleared trail;
  6. then separation and escape room as before.

  So a step into a hazard is taken only when no hazard-free step gets
  her clear or continues. The decision adds `hazards=N` and `trail=1`
  when they apply.
- **Back out along the trail** (`note_trail`, `_cleared_trail`). Each
  square she stands on with nothing on her (no unresolved hit or miss in
  the last 3 s, no attacker beside her), on her walk in and on the farm,
  is cleared trail, kept `TRAIL_SECONDS` (5 minutes), at most
  `TRAIL_SQUARES` (200). The retreat prefers a trail step over another
  equally safe one.
- **The disengage decisions are unchanged.** When she disengages is
  still decided as on main: healing outpaced ([pull request
  86](https://github.com/atrinik/playtester/pull/86)), heals losing
  ([pull request 124](https://github.com/atrinik/playtester/pull/124)),
  the flee thresholds and the pursued-stand rules. Only where she steps
  changed. Two attempts to keep her fighting at high health, first on
  authored monster speed and then on a kill-time estimate, kept
  spawning edge cases and were dropped. Nearly every melee archetype is
  authored as slow, and her damage samples count landed hits only.
- **Seam steps come last, and the fight is not dropped across the
  seam.** A seam step is still only a last resort (every farm step a
  dead end). Off the farm map, the seam contact
  (`NavigateThenTask._seam_retreat_contact`) holds while she is under
  contact (an unresolved hit or miss in the last 3 s, or an attacker
  beside her). It starts within `SEAM_RETREAT_FIGHT_SECONDS` (20 s) of
  the farm's seam step, lasts as long as the contact does, and ends
  `SEAM_RETREAT_FIGHT_CAP_SECONDS` (90 s) after the step at the latest.
  While it holds:
  - there is no transit hold-fire, so her engagement and target are not
    dropped, and the walk's return to the farm map sends no combat off;
  - with nobody beside her, the walk's pack split and pack avoidance run
    as before, so she does not close in on a pack at range;
  - with an attacker beside her, above the farm's own pack flee line
    (`FarmTask.pack_flee`: the flee threshold, at least 80% with two
    within 4 tiles, 94% with three), she fights it, combat on, healing
    first. She fights the committed target if it is beside her, otherwise
    the weakest attacker beside her. With two or more beside her she
    stands there where the farm map would split them. That is intended
    and bounded by the line: with two near, the line is at least 80%, so
    the stand costs at most the share between her health when it starts
    and that line before she steps away;
  - at or below that line she takes a step that gains distance, combat
    off, as the farm's retreat would. With none she is cornered and
    fights the attacker beside her.

  A care crossing still holds fire. At 16:15 this mainly means the
  walk's hold-fire no longer drops her target or turns combat off above
  the flee line. At about 130 of 356 with three attackers on her she was
  below the line, so she would now step away, or fight cornered as she
  did, rather than walk on with combat off. It would not by itself have
  saved her.
- **No corpse probe under contact.** `loot_nearby` does nothing while
  something is on her (`under_hostile_contact`), the walk's corpse
  detour waits too, and a target that vanishes under contact without a
  kill queues no probe (`corpse-probe-skip ... under hostile contact`).

Accepted limits: a spawn out of view whose resident is dead is avoided
needlessly; she still disengages at high health when heals are outpaced,
now along safer steps; the trail is per farm task and starts again on a
new leg; transit hold-fire after anything other than the farm's own seam
step is unchanged.

## A patrol hold and a retreat that never end (2026-12-21, after v1.194.0)

Live on `underground_city_4_5_-1` (Underground City II), farming its
ghouls, lost souls and skeletons at 598/598, she made no kill for about
six minutes. Every two minutes she took five `retreat-choice` steps between
(20, 2) and (20, 3) (`separation=8 continuation=1 trail=1`), and once a
minute she recorded `patrol-hold goal=22,2 reason=no-step`. The dashboard
showed her waiting for a patrol to pass. Resending the task started a new
farm, and a respawn reached her soon after.

- **Why she retreated.** Each burst began with `tapeworms hit you for 1 (0)
  internal damage.`, a parasite's tick. No creature deals internal damage:
  her own forces do, and so do authored map hazards such as lava squares
  (attack.c names the hitter). The contact checks read it as an attack. Seeing no creature of
  the farm map, the unseen-contact retreat stepped her away from the only
  hostile in view: a skeleton priest standing eight squares east, on the
  next map, which she does not farm. No step gained on it, so each step
  only shuffled her sideways, ten seconds at a time.
- **Why the patrol had no step.** The pull plan keeps her patrol out of the
  radius of every targeted spawn (`pull_avoidance`), the pulled spawn's own
  included. The square (22, 2), from which she pulls the lost soul at
  (19, 1), lies in a three-square corridor, and the radii fill every
  column of it from x 15 to 22. From the west she has no way to it, and
  none to (9, 2) either.

What she does now:

- **Ailments are no contact** (`ailment_hit`). A "`<who>` hit you" line
  for internal damage, or one whose hitter is a force she carries or an
  authored disease (`own_force_names`), counts as neither hostile contact
  nor an attacker (`recent_hostile_contact`,
  `unresolved_hostile_contact`, `recent_hostile_attackers`). The fight
  recorder already ignored such lines. A hazard square's tick no longer
  counts as contact either; her health lines still see its damage.
- **A retreat at full health holds rather than shuffles**
  (`low_health_retreat`). A step that gains nothing on the nearest threat
  is not taken when she is at or above her heal line, that threat is
  farther than `RETREAT_HOLD_DISTANCE` (4), every creature that hit her in
  the last 10 s is in view (an unseen attacker keeps the retreat), she is
  not walking to a safe square, and her heals are keeping up. She holds her square and records
  `retreat-hold` (`nearest=`, `hp=`, `reason=no-gain`), at most once every
  30 s. Healing, the flee line and the fight rules run as before, and the
  retreat steps again once a threat comes within 4 squares or her health
  falls below the heal line.
- **A spawn square is no wall** (`FarmTask.patrol_step_direction`). She goes
  round the squares creatures spawn on where a way goes round them, else
  over them; kept-out squares and walk-on exits still close her way. A hostile
  creature standing on such a square she fights by the usual rules, hunted or
  not, unless its kind has out-healed her. What she does not fight (a friendly
  or peaceful creature) stops her step: after `SPAWN_WALL_BUMPS` (2) failed
  steps the square is a wall until she gains experience, so the stall below
  still ends the patrol. A step that lands on it clears its count. A spawn square within reach of a creature that
  out-healed her is such a wall at once, also after that creature leaves. Live
  on 2026-12-22 a guard's spawn square in a corridor one square wide cut her
  off from a quest's boss until the step failed. Of the authored maps with a
  farm patrol, 16 of 314 had a square cut off this way.
- **A patrol hold is bounded** (`FarmTask.patrol_stall`). The stall clock
  starts at the first hold with no step to a patrol square she is not on.
  A patrol step that lands (one only sent is not: a wall learned square by
  square stays one stall), a hold beside a pull square (`patrol_holds`), a
  fight with her engaged target, experience gained, a gap of more than
  `PATROL_STALL_GAP_SECONDS` (15 s) in the patrol (a rest, loot or a detour)
  or standing on a patrol square of her own (she farms from it) starts it
  over; a retreat burst of ten seconds does not. After
  `PATROL_STALL_SECONDS` (180 s) she takes the first patrol square, from
  the current one on, that has a way to it once the kept-out squares are
  let in. She routes to that square that way for the rest of this farm and
  records `patrol-stall decision=route-through goal=x,y held=Ns
  reason=kept-out-squares`. A resident she wakes on the way is one of the
  kinds she farms, and she fights it under her danger, graded-line and pack
  rules. Learned blocked squares do not count against that route: any that
  still cut it are cleared by the patrol's own reset
  (`patrol-blocks-reset`). If no patrol square has a way to it even then,
  she records
  `patrol-stall decision=move-on held=Ns reason=no-route` and gives up the
  patrol (`patrol_stalled`). The circuit then moves on
  (`_leave_stalled_patrol`, `patrol-stall-leave`): to the next ready leg
  on another map (`decision=next-leg`). On an analyzer-driven circuit with no next leg,
  the map is quarantined (reason `patrol stalled`) and she moves to another
  spot (`decision=next-spot`). Otherwise the circuit ends with
  `patrol stalled on <map>: no way to any patrol square`
  (`decision=end`). When the map's own walls part her from every patrol
  square (`walled_off`: no creature, kept-out square or learned block
  counts), waiting opens nothing: she gives up the patrol after
  `PATROL_WALLED_SECONDS` (10 s, `reason=walled-off`), and an analyzer
  circuit with no next leg quarantines the map for 30 minutes only, since
  most likely just her way in was wrong; after three short pauses of any kind in a day
  it is quarantined as for any other stall. A closed gate or any lock
  counts as a wall. Such a stall is taken back once she stands where the
  walls no longer part her from the patrol. Live on 2026-12-24 a
  fight took her over a map border into such a pocket. As the dwell exit, it never moves on mid-fight,
  mid-loot or mid-rest; an attacker she cannot see and may farm on under
  (`unseen_farm_on`) is no such fight (`_only_the_unseen_fights`). Live on
  2026-12-27 one held her on a map border for 64 minutes. Nor is what she
  leaves in a corpse, such as obsolete food, loot to finish
  (`CorpseLooter.unfinished`): up to ten minutes on such a corpse, 20 times
  in three days. What does hold a circuit on a given-up patrol is recorded
  once a minute (`patrol-stall-held`; not on a visit to a neighbouring map or
  a quest step). A quest's farm or kill step fails with the same
  reason; any other farm task outside a circuit only records the stall and
  holds. A patrol step that lands takes the stall back.
- **Posted legs with an analyzer spot.** `/api/task` `farm_circuit` with
  `analyzer_spot` always farms the spot's own ranked legs, as before. A
  `legs` list that differs from them used to be dropped without a word.
  Now the answer carries `legs_ignored: true` and a note, and her decisions
  record `farm-circuit-legs-ignored`. To farm other targets, post `legs`
  without `analyzer_spot`. The MCP tool already refuses both together.

Since then she no longer waits those three minutes where it is safe to walk
on ("Patrols in her way", below).

Accepted limits: a real unseen
attacker at full health with a far, non-attacking hostile in view now gets
a hold, not a sideways step; the unseen-contact retreat and the heal line
still apply.

## Pulling a row in turn (owner decision, 2026-12-22)

Live, on 2026-12-22, she stood still for minutes at a time on
`underground_city_4_5_-1`, a corridor three squares wide with five residents
about four squares apart, each sensing her within three. Only the last one
has a pull square clear of its neighbours. She stood on that square, the
other four up and one of them in view, until its resident came back and the
fight carried her down the corridor. Creatures seen there had been up for 5
to 32 minutes.

`farm_spawn_plan(in_turn=True)`, which only a circuit's own farm asks for,
adds in-turn squares for spawns with no clear square. Such a square is in the
reach of at most one neighbour's spawn, and that neighbour is one she can
already pull (from a clear square, or in turn before it) and neither shoots
nor casts. In the corridor each square opens once the resident before it is
down: 19, 14, 10, 6, 0. The way there may cross the ground of the residents
pulled before it, never that of the ones still to come. Only her melee build
pulls in turn, whose spots allow a pack of two; key hunts, quests, storm
pulls, the bow and skill training plan as before.

The plan only knows spawns, so `FarmTask.turn_patrol_skip` checks what is up.
The patrol takes each in-turn square from its neighbour's own pull square,
coming back to that before each branch of the row, and passes one

- while the neighbour's spawn square is out of her view as she sets out, and
- while two or more creatures in view would sense her on it.

So at most two come at once: the one she pulls, and a neighbour that comes
back during the fight. Danger rules, rests and margins are unchanged. A map
with in-turn squares counts as swept once she has stood on every patrol
square since she last saw something to fight, or gone round them all twice:
a square she cannot get to holds up no sweep (`FarmTask.patrol_swept`).

## Farms behind a door she has the key to

The analyzer follows exits and seams only and knows no keys, so it calls
every farm behind a locked door "unreachable", and the spot choice took such
a one only with nothing else left. For a spot that passes the encounter
verdict, her own route search now decides (`with_own_approach`): its approach
is safe when she can get to all of its maps from her savebed with what she
carries, through no other map with a resident at or above the level she fights
at or with a recent route death. Pack sizes do not count, and neither does a
door inside a map. When she comes to open a new lock, a farm map it leads to
that is quarantined as unreachable, and for nothing else on record, is let go
at once (`farm-quarantine-lifted`). The locks she has had a key to are kept in her
memory, so a key got before a restart still counts. The first farm choice on a new
release lets such maps go too, once (`lift_release_quarantines`): the fault may
have been in her own walking.

With someone in the way at a border she may cross at another square, or after a
rejected step try one, but only where the next map leads on as from the planned
square (`NavigateTask._goes_on`). With no such square she tries the planned one
again for `SEAM_WAIT_SECONDS` before the border is left out. A corridor along the
border that holds her up short of the crossing is no rejection of it.

## Visits while a farm map respawns (owner decision, 2026-12-22)

With every resident down, a small map gives her nothing for minutes: a spawn
point runs once in `1 / speed` server ticks and then spawns with a chance of
1 in `last_grace` (server `spawn_point.c`), 315 s on average for the
content's ordinary one (`spawn_point_seconds`, `NamedSpawn.respawn_seconds`).
When her farm is swept and no other leg is ready, the circuit looks for a
short visit next door (`FarmCircuitTask._start_visit`, `farm_visits.py`).

**Which map.** One tiled to her farm map and outside her circuit, which
passes every rule of the spot choice with no fallback (`_visit_rating`): not
quarantined, held for low measured XP, a route hazard or behind a route
death; no resident out of her
league; rated by the encounter model for the build she fields, without a
warning; within her pack size with the seams counted, no caster across a
seam, not hazardous for her kit, and worth XP. The analyzer rates only maps
of three spawns or more, so a smaller neighbour is unrated and refused. With
no such map she waits; `farm-visit-none` says why for each neighbour, once
per change.

**When.** The first pull square is at most 60 s away over the two maps, at
least half a creature is expected up there, and at least as many as her own
map will bring back in the meantime. While she farms for XP, a creature there
counts for the share its kill pays of one on her farm (`kill_pay`), and under
half (`MIN_KILL_SHARE`) the map is refused (`pays-little`). A map she has just cleared is expected
empty, so she does not pace between two empty maps.

**How.** The visit is an ordinary farm trip with her farm's lessons and
margins (`farm-visit-start`). Her own farm child is set aside and resumed as
it was, and the neighbour's is kept for the next visit, so both remember
corpses and blocked tiles. The leg, the spot and its measured yield do not
change, and time next door does not count for them. She goes back once the
neighbour is swept, quiet for 45 s, after 240 s there or 600 s in all, once
three kills there paid under a quarter of three on her farm (`pays-little`,
then left alone for 30 minutes), or
when anything takes her off the two maps (`farm-visit-end reason=...`),
never mid-fight, mid-loot or mid-rest: a fight she takes over the
neighbour's other seam, or hits she takes further off, are finished first. A neighbour she cannot reach or
patrol is left alone for 30 minutes. A death or emergency recall there, or
over that seam up to 30 s after the visit, ends it, quarantines the neighbour
and teaches her farm, as one across a seam does; a recall in flight goes on.
On a maintenance trip neither is the visit's.

**What shows.** While nothing is up the dashboard's circuit reads `waiting
for respawns`, and `state_seconds_total` counts `waiting`. The analyzer's
XP rate already includes respawn time: it takes each spawn point's attempt
rate, so a five-spawn map is capped near 57 kills an hour. The gauge looked
wrong for another reason: it showed the spot autoplay would choose, not the
one she farmed. It, and the farmed spot on the dashboard, now follow the
running circuit (`DashboardState._farmed_choice`).

## Ailments (owner request, 2026-12-21)

Live she had tapeworms for hours, a potion of cure illness in her pack: her
disease check knew a few messages by heart, and theirs was not one. A
disease never ends by itself; only a cure removes it (server `disease.c`).

- **Told apart by the server** (`ailments.py`). PLAYER_STATUS names each
  effect on her: a disease, poison, confusion, blindness, slowness,
  paralysis, and the seconds it has left. Its snapshot at login makes it the
  authority (`GameState.statuses_known`). Before that, or after a malformed
  packet (ignored, the connection kept), her messages stand in: any authored
  disease's symptom ("tapeworms hit you ...") counts.
- **What it costs** (`disease_costs`), from the authored disease: food,
  mana, stats or health. One that costs next to nothing (warts) is harmless;
  one the content does not name counts as a cost. Lost food is no cost
  where food never drains (`food_obsolete`): tapeworms are then harmless,
  cured with what she carries but not worth a trip.
- **The cure she has comes first**, on the farm between fights and loot
  (`InventoryCapabilityTask`): spell, rod, wand, scroll, then potion. The
  content's potions are cure illness for a disease and cure sickness for
  poison. Any disease is cured that way, harmless or not; poison only with
  `POISON_CURE_SECONDS` (15 s) or more left. Blindness, slowness and
  paralysis have no cure and wear off.
- **A source that does nothing gives way** (`InventoryCapabilityTask`; the
  same for identify and depletion). A wand that says poof is left out until
  it is recharged, or for `EMPTY_WAND_RECHECK_SECONDS` (24 h). Any other source
  without effect comes after the rest for `MISS_SECONDS` (2 h; a rod out
  of charge only for `RECALL_DEVICE_RETRY_SECONDS`). After a spell or
  device the next source follows at once, after a scroll or potion only
  when the 30-minute back-off is over, so sources that all fail cost one
  consumable per back-off. An identify that names her items too powerful
  rules out every source of that level or lower until she carries another
  unknown item (or for 24 h). A cast waits for her action timer: the
  server drops an earlier device FIRE without a word. All of this is kept
  by item name, because each reconnect changes the tags; only the empty
  wands are kept across a restart, while she gets no other of that name,
  and one that is no recall wand is sold on her next junk sale. Two wands of the
  same name, only one of them empty, cannot be told apart after a
  reconnect: that costs a try as well. Likewise a wand or unknown item
  that took the place of one with the same name (and weight) may wait out
  the 24 h. Scrolls of recharge go to her
  recall wand alone.
- **Else a trip, for a disease that costs her** (`_disease_cure_trip`), with
  3,000 copper or more: the nearest priest she can reach (cure disease,
  1,000 copper), ranked off the loop while she farms on; if none, or that
  trip failed, the shop's potion of cure illness. After a temple cure no new
  trip for `DISEASE_TRIP_SECONDS` (2 h): what infected her may do so again.
  A priest she paid for nothing is not paid again for 6 h, a restart
  included.
  Poison is over before any trip would end.
- **Recorded** as `ailment` (what, its cost, `decision=cure via=...`,
  `trip` or `carry-on reason=...`) whenever one of these changes, the same
  note at most once in `AILMENT_NOTE_SECONDS` (10 min), and `ailment-trip`
  (the priest or the shop). `/api/state` lists them under `conditions.ailments`.

On a trip of her own (a quest step, a key, exploring) the farm circuit does
not run, so autoplay uses the cures she carries itself (`TripCures`,
`trip-cure`): a disease, poison or confusion, by the server's list only, once
no enemy hit her for 5 s, none is within 8 squares and no corpse lies open.
The trip then goes on, and at once when an enemy hits her.
A cure that needs a priest or a shop waits until she farms again.

Accepted limit: she drinks none mid-fight.

## Patrols in her way (owner request, 2026-12-21)

She waited for things to leave. Where she is in no other danger she now acts.

- **Squares only the pull plan keeps shut** (`FarmTask.press_on`). No
  waiting opens them. A patrol square with no way round them is passed over
  once, so squares with an open way get their turn, and then walked to
  through them (`patrol-press-on`, once per square and farm), while she is
  at or above her heal line with nothing hitting her or awake to her. She
  keeps out of any square where `PATROL_CROWD` (3) spawns would wake at
  once. What wakes is fought under her danger, graded-line and pack rules.
  This also ends the endless wait on a patrol square of her own whose
  neighbours were shut. When it does not apply, the 180 s stall bound stands.
- **An attacker far off** (`retreat-hold`, on the unseen-contact path): she
  goes on with her patrol instead of standing until it leaves
  (`far_contact`), and asks for no retreat while it stays farther than
  `RETREAT_HOLD_DISTANCE`: one step toward it would make the step back a
  gain, and she would pace between the two. Her patrol stays out of that
  distance (`far_attackers`). Her health lines still turn her back.
- **An attacker that stays out of view** (`unseen_farm_on`): after
  `UNSEEN_CONTACT_SECONDS` (10 s) of hits on one map she goes on with her
  patrol instead of backing away, while she is at or above her heal line and
  her heals keep up. A hostile in view that has the name of a recent attacker,
  or is within `RETREAT_HOLD_DISTANCE`, keeps the retreat; so does any hostile
  in view while the hits name no authored creature (an arrow, a spell). The unseen-contact
  retreat takes another way when its remembered one is closed.
- **A kind that out-healed her** is not fought; her patrol goes round its
  detection radius where a way does, and keeps out of it for `WARY_SECONDS`
  (60) after she last saw it (`wary_squares`): one that trees hid from every
  other square had her step to and fro between two.
- **On a walk, one she outruns** (`_slips_by`, `tasks.outruns`). When a lone
  creature's halo alone closes her way, she runs past at once
  (`navigation-halo-yield`) rather than wait `HALO_YIELD_SECONDS`, if her
  live speed is `OUTRUN_MARGIN` (1.25) times its chase speed: four times the
  authored one (server `set_mobile_speed`). An unknown speed waits.
- **A walk back and forth** (`_back_and_forth`). A creature she walks round
  can turn her into a square from which a wall hides it, and there the way
  past it is the shorter again: live, on 2026-12-25, two squares of a sewer
  held her for hours a day. On at most `BACK_FORTH_SQUARES` (12) squares,
  each stepped on three times on average, with no hit taken and no XP
  gained, the creatures avoided there count after `TURNED_SECONDS` (5) as
  closing her way (`navigation-turned-round`) for `LET_GO_SECONDS` (30). One
  that keeps no company gets no halo; a pack fit to fight is fought
  (`navigation-pack-in-way`) when all of it is near. Creatures seen within
  `COMPANY_SQUARES` (4) of each other keep company, also while a wall hides
  some of them (`_company`). On a care crossing none are let go of. After `BACK_FORTH_SECONDS`
  (60) the walk fails (`navigation-back-and-forth`), essential and critical
  trips aside. A farm round then leaves that map for half an hour and
  chooses again.
- **On a walk, one that stands in her way** (`_hostile_in_way`,
  `navigation-hostile-in-way`). No way goes round it: she fights it, hit or
  not, as she does a passer-by in her way. Only one in her league (its
  level known (`WorldGraph.highest_level`) and under `DANGEROUS_LEVEL_GAP` (4) above hers, not a
  kind that out-healed her), with nothing else but passers-by within
  `PASSER_CLEAR`, at or above her heal line, and on no care crossing or
  critical escape. It stays her fight while alone and in reach, down to her
  flee line.
- **On a walk, one farther off that closes her only way**
  (`_way_blocker_ahead`, `navigation-way-approach`). She walks up to it, a
  step at a time, and fights it once it is within `PASSER_REACH`. Only one
  she would fight there, by the conditions above; any other is waited for.
  Live, on 2026-12-24: a slug that never moved closed a corridor eight
  squares ahead, and she waited for it until she was stopped.
  Its kind is unaggressive on other maps, so it was no threat to her at all:
  a kind that a spawn of the map she is on has hunting there is now a
  hostile there (`peaceful_on`).

Accepted limits: on the farm she does not run past a kind that out-healed
her, as she would stay on its map with it behind her. While a far attacker's
reach covers every other patrol square and she stands on one, she holds
there; on a spot the analyzer chose, the no-XP check ends that farm.

## Safe squares and approach discipline (2026-11-26)

On the Burnt Forest (2026-11-25) her retreats ended cornered at map edges
or took a seam into a map whose walk held fire; on 2026-11-26 the owner saw
her reach her spot with about 15 slow followers and get overwhelmed.
Server facts (`include/global.h`, `types/monster.c`): a monster acquires
her within its `item_power` (3 here, 3 more once engaged) and keeps her
until she is `MAX_AGGRO_RANGE` (9) tiles away for more than
`MAX_AGGRO_TIME` (12) of its moves.

- **Safe squares, per trip** (`FarmTask.note_safe_square`). A square she
  holds for `SAFE_HOLD_SECONDS` (10 s) with nothing on her and no hostile
  in view within its detection radius is safe: a rest between pulls, a
  wait for a spawn, a quiet stretch of her walk in. A trip keeps at most
  `SAFE_SQUARES` (64). Also known: the first farm-map square she stood on
  (`way_in`) and the farm map's edge squares on each side tiled to a map
  with no aggressive spawn (`safe_seam_squares`).
- **A longer retreat** (`safe_retreat_choice`). When the farm's retreat
  (`low_health_retreat`, which the pack split also uses) finds no step
  that gains distance and continues, or its best step crosses a seam, it
  takes the first step of the walk to the nearest remembered safe square
  of this map; only with none in reach, to the way in or a safe seam
  square. The walk (`safe_square_route`, a bounded Dijkstra over walkable
  squares) never enters a hazard radius from `retreat_hazards` unless she
  stands in it, never steps onto a threat, pays 4 extra for each square
  beside one, and never ends within 2 tiles of one. Its step never brings
  her nearer the nearest threat, and none is taken while she already
  stands on a safe or exit square. `retreat-choice` adds `safe=x,y
  steps=N` or `exit=x,y steps=N`. With a gaining step the #138 ranking
  decides, unchanged; so do the pursued stand and the cornered breakout.
- **Cost on the event loop.** Every safe-square search settles at most
  1,200 squares within 24 tiles; a retreat or a lead-away step runs one
  search, and no tick runs both (the retreat's runs only on the farm map,
  the lead-away only off it). Measured worst cases on an open 100x100 map with 15 spawns and 5
  threats: about 5 ms for the retreat, 6 to 8 ms for a lead-away step.
- **Spawn-radius cost on the way in** (docs/ROUTING.md 1.6): on an
  optional trip her walk skirts aggressive spawns on the farm map and the
  maps tiled to it when a route about as short goes round. Route
  variety (docs/ROUTING.md 4.11) prices its candidates with that cost, so
  a less-used way in never trades it away.
- **Pursuers** (`NavigateThenTask._track_pursuers`). Each creature in
  view is sampled every defence tick for 12 s, on the map she is on (a
  map change starts afresh). It qualifies when it is beside her and
  hitting her, or when its own movement since its oldest sample at least
  2 s old took it 2 or more tiles nearer where she stands now, so her own
  walk towards a creature that stands or wanders makes none. It stays a
  pursuer while in view within 9 tiles, for 12 s after it last
  qualified. A member of a stand against three or more stays one
  without that lapse while in view within 9 tiles, as the server keeps
  her as its enemy within `MAX_AGGRO_RANGE`, so a train holding off at
  range keeps her stand going; out of view it still counts for 3 s, so
  a one-tick gap in the view does not break the train, and out of view
  longer it leaves (her view reaches about 8 tiles, so leaving view is
  how one leaves; one seen beyond 9 tiles in a larger view leaves at
  once). A member that comes back is counted again as soon as it
  qualifies. When the train shrinks to two, those two stay latched until
  the stand resets, and their stand's 45 s limit starts when it shrank.
  A map change (a seam, an exit, a recall) ends the stand, every latch
  and the stand count below.
  Outclassed creatures do not count. Because a map change starts the
  samples afresh, a
  creature that follows her over a seam qualifies again only after about
  2 s of closing (or on contact); approach discipline does not run on
  the farm map itself, so this gap only delays a stand on the map before
  it.
- **Before arrival** (`_approach_mode`), only on a farm trip and off the
  farm map, on the last leg or within about 25 tiles of the farm map
  along her route (`_near_spot`), and never under the seam contact after
  the farm's own seam retreat:
  - with 2 or more pursuers she **stands** (`approach-stand`): no transit
    hold-fire (a care crossing still holds), the walk waits, and she holds
    a defensible square, stepping to the nearest one within 6 tiles that
    keeps 2 tiles from every threat. Defensible is a corridor or doorway
    (the fight records' `terrain.features`) that a walking monster reaches
    from at most 3 of her 8 neighbours (so a gap in a one-thick wall, open
    on its diagonals, is not one), or a safe square. She closes no gap:
    each pursuer is fought as it reaches her, with the walk's defence
    (heals first). On a defensible square, with at most 2 beside her and
    heals keeping up, the pack split's retreat step is skipped so two
    closing in do not move her off it; otherwise the split and cornered
    rules decide as anywhere. A stand against two lasts at most 45 s (a
    pursuer reaching her restarts it), then the walk goes on for at least
    30 s, so wanderers cannot hold her. Against three or more it has no
    such limit. Two bounds cover every stand of the walk, against two or
    more alike, whatever the train and however often it shrank and
    regrew, reset only by a new walk or a map change: the seconds she has
    stood with no pursuer beside her (`_stand_total`, at most 1 s a tick;
    only the intervals with a pursuer beside her, fighting, are left out,
    so contact that comes and goes does not stop the count) reaching
    180 s, or all her stand seconds, fighting included (`_stand_all`),
    reaching 600 s, so a fight against something she cannot hurt ends
    too. Either fails the trip (`approach-train-held`, latched;
    `approach-stand` and it log the same pursuer count). Two pursuers'
    repeated stands can reach these bounds as well. The farm circuit, on its transit or
    its farm branch, then quarantines that leg's map, its area and the
    map she stood on (`farm-zone-quarantine`, never shortening a longer
    one) for 30 minutes, 2 hours on the second such hold there within a
    day and 6 hours from the third (`farm_train_holds`, in her memory;
    non-finite and future times are never kept).
    The analyzer, which skips a spot with any leg quarantined, then
    chooses again; with every ranked spot quarantined it records
    `farm-spots-exhausted` and the circuit completes, and autoplay holds
    until a spot is usable. With no ranking to follow the circuit fails
    and autoplay chooses from the ranking;
  - with more than 2 (the pack cap), or heals outpaced, she **leads them
    away** (`approach-lead-away`), combat off, on this map: to the square
    in reach farthest from them, the nearest of those beyond 9 tiles, a
    cleared-trail square first among those. The walk keeps out of the
    detection radius of every spawn none of the train came from (a train
    member first seen, this trip, within a spawn's radius makes it
    theirs; up to 256 first sightings are kept a trip) and pays 6
    a square to cross any spawn's radius plus margin, so a dense map does
    not wall it in. It ends
    (`approach-lead-done`) once none of the train is in view within 9
    tiles, or after 90 s; then the walk plans its route again and
    re-approaches. A step that finds nothing to gain tries again after
    1 s (she stands meanwhile); 5 misses in a row end it as stuck, and
    she has no more lead-aways that trip. At most 3 a trip; caught (one
    beside her) she fights as in a stand.

  So she never walks onto the farm map with three or more in tow, and
  with two only after a 45 s stand. Other trips keep the transit
  hold-fire, fighting back only when hit and not moving, as before (a
  passer-by's hits excepted: "Passers-by on the way").

Accepted limits: a lead-away stays on the map she is on, so a small map
can leave her standing; a safe square is per trip and per map; the walk's
own pack split (`_cornered_split`) still fights when cornered and does not
route to safe squares; pursuit is judged from what she sees, so one that
follows out of view does not count.

## She loots every kill (2026-12-02)

The owner asked that she always loot. Before, only a farm looted: on
2026-12-02 she left three orcs she killed on a mana-crystal errand, and
on 2026-11-26..28 she stood idle about 42 hours killing respawning orcs
without looting one.

- **One looter.** `CorpseLooter` (tasks.py) opens and empties the corpse
  under her or steps onto one beside her. There is one per client
  (`corpse_looter`), so a corpse a farm began is finished on the walk
  after it and one searched on a walk is not reopened by the next farm.
  FarmTask's corpse attributes (`_opened_corpses`, `_ignored_corpse_tiles`,
  `_corpse_take_all` and the rest) are views of it. The hidden corpses a
  farm infers from its own engagement (`_suspected_corpse_tiles`) stay the
  farm's, and only the farm walks to them: on her map, within 7 tiles,
  for at most five tries. Only those count as loot still being finished
  (`FarmTask.corpse_probe_pending`). One on another map or farther away
  holds nothing, so it never keeps the circuit from leaving or from its
  no-XP check. A farm binds to the shared
  looter at its first tick. Ignored tiles now outlive a task; they stay
  bounded (`TILE_LIMIT`, then only the current map's are kept) and expire
  once the tile is seen without a corpse.
- **Interrupted corpses.** A `/take all` phase whose corpse has not been
  under her for 10 s (`CorpseLooter.STALE_SECONDS`), or a step that old,
  is abandoned and the corpse counts as unopened again. Only a corpse
  under her counts as loot under way (`CorpseLooter.busy`), so one she
  was driven off never holds a later farm's skill-cap completion.
- **Same rules everywhere.** Nothing while something is on her, a hostile
  within two squares, or below half health (server trap handling on a
  failed disarm), unless what is on her cannot hurt her
  (`harmless_contact`, 2026-12-20): she has at least 75% of her health,
  hits of the last 10 s took at most 5% of her maximum, every hostile
  within four squares is outclassed by the walks' rule
  (`NavigateThenTask.outclassed_in`: more than 10 levels below her, never
  a caster or three within four tiles), one is within
  two, and whatever hit or missed her in those 10 s is one of them. Then
  only the corpse under or beside her: no farm detour, probe or ground
  walk; empty and searched
  corpses, ignored tiles, unsafe
  corpses and water or blocked squares are skipped; the `LootPolicy`
  decides what moves to her inventory (default: everything but corpses).
- **Farm.** Unchanged, but on a farm walk's transit maps its corpse
  steps and hidden-corpse probes go by the map she is on
  (`FarmTask.loot_step_square`, the walk's `_loot_nearby` lending it),
  never the farm map's grid: live, on 2026-12-20, every kill on the maps
  she crossed to her farm queued a probe that never stepped. A farm for
  loot, money or safety (not the xp or balanced objectives) counts her
  kills as progress for the 10-minute no-XP check
  (`FarmCircuitTask._observe_stalled_farm`): weak creatures farmed for
  their loot pay no XP.
- **Any other walk** (`NavigateThenTask._transit_loot_host`): an errand, a
  shop, sell or bank trip, a quest step loots only the corpse under her
  or one beside her. The farm walk's detour to a corpse up to 6 squares
  away is the farm's alone: it walks past whatever stands between. Only
  while a kill of hers is fresh (`FRESH_KILL_LOOT_SECONDS`, 120 s) is a
  new corpse opened or stepped onto; one under way is finished. Never on an
  urgent trip: an essential one (food, cure, depletion, savebed, funding,
  home, which covers recovery's errands), a critical one (an aborted
  expedition's retreat), one staging for or crossing with care, while an
  approach stand or lead-away holds her or the walk is train-held, nor
  while she is hungry or starving. Heal-restock and recall-wand trips are
  not urgent and do loot.
- **Steps and weight outside a farm** (`CorpseLootHost`): a step onto a
  corpse needs the authored node of her map; the square must be on it,
  walkable, and no exit, door or automatic exit, so a loot step never
  leaves the map or takes an exit. Nothing new is opened at or above
  80% of her weight limit (`LOOT_BURDEN_RATIO`): an errand or an idle
  stand has no sell trip to unload it. Without a known weight limit she
  counts as unburdened.
- **Idle** (`TaskEngine._loot_idle`, no task, also after the owner's
  Stop): only after idle safety has nothing to do, and only her fresh
  kills. She opens the corpse under her, or steps onto one beside her,
  loots it and steps back to the square she stood on: never further.
  While she is off her square only the corpses on the square she stepped
  onto are opened, and no second step is taken before she is back, so
  she never drifts across the field.
  Stop means "no tasks except survival"; looting a kill where she stands
  is part of defending herself there, and the step back keeps her where
  the owner left her. The operator assist hold (`operator_hold`) stops the
  whole engine step, looting included.

## Approach danger: known limitations

Since analyzer v3.10.0, autoplay prefers spots whose approach from her
savebed is known and fully safe (see the README's "Farming analyzer").

- **Navigation does not follow the analyzer's approach.** The analyzer
  charges the maps on its own least-dangerous path (`approach_maps`), but
  `NavigateTask` plans its own shortest route around known hazards. Checked
  on the real graph from her savebed on `world_7_79` (16, 3) to the ten
  Burnt Forest circuits she now prefers: every route crosses 1 to 6 surface
  maps outside `approach_maps`. Most are harmless (`world_7_78` has no spawns;
  `world_15_75` and `world_15_76` are weaker than the charged maps), but some
  are stronger than the charged worst map. For example, the route to the
  `world_17_73` circuits crosses `world_16_73` (spot danger 81) and
  `world_15_73` (47) instead of the charged `world_16_74` (56). All of these
  stay within one health bar at 197 HP, so the preference still holds there,
  but in general the approach safety describes a path she may not walk.
  Following `approach_maps` in navigation is not built yet.
- **Bed rebinding can re-rank in a loop.** Autoplay moves her savebed toward
  the chosen circuit, the move changes the approach origin, and the new
  origin starts a new analysis that may prefer another circuit, whose bed
  the next trip moves to. Runs stay at least ten minutes apart, and an
  entrance pack like the Underground City's is charged from every origin,
  but the loop is not otherwise damped.

## Next phase: storm farming (owner decisions, 2026-10-22)

At Wizardry 15 the single-target restriction should give way to area spells.

- **Purchase.** Buy both firestorm and icestorm from Dunowen in the Wizards'
  Tower (Daffodil, `world_17_2_2` at (5,9)), 5 gold each. Firestorm is now
  learnt by the "get this build" errand
  ([combat builds](#combat-builds-per-spot-2026-11-26)).
- **Element choice.** Cast whichever spell the monsters are not immune to.
  Ice golems are cold-immune and fire-weak; lava golems are the reverse.
  Firestorm is the default.
- **Play style.** Pure caster: rest to full mana between packs.
- **Spell facts.** A 90° cone about 5 tiles deep, aimed at the exact selected
  target. 13 SP at Wizardry 15, about 1 s to cast, about 11-13 damage per
  monster at Wizardry 15 with Pow 13.
- **Analyzer AoE profile.** Inputs: `--damage-per-attack`, `--attack-delay`,
  `--mana-cost`, `--mana-regen`, `--max-mana`, `--aoe-radius`,
  `--attack-type` and `--simulate-multiple-enemies`.
- **Candidate area.** The Old Outpost. `old_outpost_0101` has 10 ice golems
  (L12) and 11 lava golems (L13); deeper maps go to L27-30.

Open questions:

- The route to Lyondale.
- Storm damage against golem HP: how many casts a pack needs, and whether
  she can afford them from one mana bar. The
  [storm pull planner](#storm-pull-planner-2026-12-06) counts it per group
  from the authored health.
- Whether one cone can hit the same monster more than once. Answered: yes,
  three times at one or two tiles, twice at three or four, once at five
  ([Firestorm pack tactics](#firestorm-pack-tactics-2026-12-06)).

## Non-goals

- No change to melee kiting against a target that was not pulled. While
  Wizardry trains, the pack-split retreat and emergency recall changed as
  described under "Caster kiting".
- No path-level avoidance of archer ranges. The extended radius applies to
  pull-square clearance and the lone-pull check only; patrol avoidance and
  threat detection still use authored radii.
- No AoE pulls yet. Firestorm lifts the single-target Wizardry filter once
  she casts it, and a fielded cone caster casts at the packs that come at
  her ([Firestorm pack tactics](#firestorm-pack-tactics-2026-12-06)), on
  her walks too where they would fight, but pulls still require a lone
  target.
- No hiding of set-aside monsters from threat handling. A pull set-aside
  hides a monster from target choice only; it stays a threat and is released
  only when it expires or the monster arrives within 2 tiles of her.
