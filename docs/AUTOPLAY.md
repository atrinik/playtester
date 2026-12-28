# Autoplay: what she does next

Owner decisions, 2026-12-22: "everything should be pretty much on auto, she
should try doing more quests, exploring more of the world, etc. [...] she
should be learning and exploring much more on her own, solving puzzles, trying
to do all the quests available to her".

- **Quests first.** Do every quest she is strong enough for, then mix farming
  and exploring. XP may drop for a while.
- **Learn from deaths.** Try places near her strength. After a death, come
  back later, better prepared or by another route, waiting longer each time.
- Autoplay needs no settings. It is the one task that runs her.
- "We don't need all these knobs": the dashboard has **Start**, **Stop** and
  **Go here**, and nothing else to set ([DASHBOARD.md](DASHBOARD.md)).

## Start, Stop and Go here

- **Start** starts autoplay with built-in values. It also puts back on auto
  what an earlier choice pinned (the farming objective, combat builds) and
  makes a learn errand that gave up due again. So does every other posted
  `autoplay` task (chat, MCP, a deploy), but not the return after a trip.
- **Stop** ends everything but keeping her alive, across restarts too.
- **Go here** is one defended walk (`web_server.GoHereTask`), then autoplay.
  Autoplay also takes over when the walk fails, after a death or an emergency
  recall on the way, or after 90 minutes. Only a Stop or another task ends that.
  A square with a walk-on exit means the map beyond it. When someone stands on
  the square she ends next to it, or up to 3 squares off when others stand
  there too. A square behind a counter has no route, so the walk ends at once.
- A restart never brings a task back: she starts on autoplay, or stays idle
  after a Stop. A farm someone asked for ends with the process.
- `AutoplayTask.detail()` is the sentence the dashboard shows: what she does and
  why.

## The order

`AutoplayTask` (`autoplay.py`) keeps her alive and owns one child task.
`Agenda` (`agenda.py`) chooses her next trip. It is one ordered list, and each
choice carries its reason:

1. **An owner hint** (`guidance.py`).
2. **A quest step** (`QuestStepTask`): a quest she has started first, then
   `RECOMMENDED_QUEST_ORDER`.
3. **A key** for a quest behind a locked door (`quest_keys.py`).
4. **A dragon hunt** (`hunts.HuntTask`) **or exploring**
   (`reading.ExploreTask`), in turns, once she has farmed for
   `FARM_STRETCH_SECONDS` (45 minutes) since the last trip.
5. **A lead or a short curious outing** (`curiosity.py`).
6. **Farming**, whenever none of these is due.

Food, the recovery phase and the walk home for errands come before all of
them, as before.

## When a trip may start

The farm circuit runs first, for at least `CIRCUIT_FIRST_SECONDS`, so she
sells, banks and restocks between trips. A trip then starts only between pulls
and while no town trip is running; until then she says that her errands come
first. If no farm spot is usable, it starts
directly.

Her routine errands share their trips to town: storing loot, a routine
identify-all, a junk sale and a bank deposit leave her farm at the earliest
`ERRAND_SPACING_SECONDS` (an hour) after her last town trip ended, and what
else is due then goes while she is still in town. What is due when a circuit
starts, before she has reached her farm, goes at once: she is at home or on
her way. A load that slows her, a sale's own proceeds and the cure's money do
not wait. A valuable does.

An unseen map counts as something to read only while it has a stop left for
her: an NPC she has not heard this week, an unread sign or a bookcase. An
exploring walk of `EXPLORE_WALK_SECONDS` (ten minutes) gives up the maps left
on that trip.

After a trip that ended well deep in a dungeon, far from her savebed and from
the farm spot, she looks for her next open quest before she recalls home to
farm (owner decision, 2026-12-22); an owner hint still comes first. She takes
the quest from there when its next place is no farther by map changes than
from her savebed and she last started farming, with its town errands, within
`ERRANDS_FRESH_SECONDS` (45 minutes). She waits at most `NEXT_CHOICE_SECONDS`
(30 s) for the choice, and not in a fight. Otherwise she recalls home as
before. The rules below hold there too.

No trip starts while she

- is unprepared (`unprepared_for_trips`),
- farms to pay for a cure, or
- has no ready recall, from `RECALL_REQUIRED_LEVEL` up.

## Which quest

A quest is tried when nothing below postpones it. Every postponement is
recorded once (`quest-postponed`) and shown with the quest on the dashboard.

| Check | Reason she gives |
|---|---|
| Her combat level is more than `NEAR_LEVELS` (5) below the step's level | "wants about level N; she fights at M" |
| It waits after a failure or a death | "tries again after TIME: REASON" |
| The step needs another quest's item | "needs QUEST first" |
| The step's place, or the room it is in on a map she can reach, is out of reach with her keys | "no way to MAP with the keys she has" |
| The owner blocked its map, or its residents are out of her league | says so |

A quest's level is the first number of `SUGGESTED_LEVELS`; a harder step has
its own (`PartPolicy.level`). A step that buys something walks
to the square its stock lies on, reads the price, and pays by crossing the shop
mat. When she cannot pay, it waits with the price as its reason.

A trip ends when the quest journal changes, so the survival checks, the shops
and the chooser get their turn between steps. The journal is the only progress
kept, so a restart resumes where she was.

A map can hold rooms that are not joined inside it. The walk to a quest's farm
or kill step therefore ends in the room with most of the step's patrol
squares, going round through other maps if it must, and she patrols that room
only. With no way into it the step fails with that reason. So does a step
whose patrol finds no way to any of its squares for `PATROL_STALL_SECONDS`
(3 minutes), once no fight, loot or rest is under way.

## Keys for locked quest doors

When a quest's place is out of reach, `quest_keys.next_key` looks for keys that
open a way. It considers every named monster that hands its key to whoever
kills it (`WorldGraph.key_carriers`) and is no stronger than her combat level, as her
defence rates it (`WorldGraph.carrier_level`).
From these it drops every key the way opens without, the strongest carrier's
first, and picks one whose carrier she can walk up to now. It is not fetched
from a map with creatures she steps away from (`navigation.dangerous_residents`). A
key behind another key's door is therefore fetched second. Doors that ask for a
key by its name count too.

The search takes several whole-world passes, so it runs on the planner worker,
once per set of keys she holds. The trip itself is the farm's key hunt
(`navigation.KeyHuntTask`), fought with her farming build, so it starts only from
a running farm circuit. Its walk may cross hazard maps as a quest's walk does. A
failed hunt waits like any other trip, but never less than the farm's own 6 hours:
the two share that back-off (`note_key_hunt`).

A gate that a switch opens for a short while is part of her routes where the
owner approved it (ROUTING.md 1.8, `gate_passages.py`).

Not covered yet: other levers, buttons and doors opened by what a sign says. She
records what she would try at each one, and tries them only with the owner's
`try_locks` flag (LEARNING_AND_FEEDBACK.md 4.4).

## Places with no way back

Some places can only be left by a key found there, or not on foot at all.
`agenda.round_trip_maps` finds the maps she can walk to from her savebed and
back; every other map in reach is one of these. She goes there only with a ready rod of recall, which her walk
home uses, and does such a quest in one go: the walk out may need its reward.
The search runs on the planner worker, once per set of keys.

## Exploring

A candidate is a map she can reach from her savebed, has not seen, and that is
at most `NEAR_LEVELS` above her combat level (map difficulty and strongest
resident). Player-killing maps, apartments, blocked or quarantined maps and
maps out of her league are left out. The order is:

1. a region she has never been to,
2. a map with someone to talk to or something to read,
3. the nearest.

One trip covers the map and up to two unseen neighbours. She walks there,
talks to the NPCs whose pages are plain, and reads the signs and bookcases.
What she reads goes into her knowledge, as on an owner's reading trip.

Then she looks around the map (`looking.py`): she walks to up to `SPOTS`
squares she has not been near, for at most `LOOK_SECONDS`, and notes the
creatures, the people and the landmarks she saw as a `sight` in her knowledge.
She goes no further once her health is under `MIN_HEALTH`, a hostile that is
not far below her or a hostile player is in view, or something out of sight
attacks her. Hurt or attacked, she ends the trip there. A trip that
autoplay itself ends keeps what she saw until then.

## Dragon hunts

A dragon (authored race `dragon`) is far below her level, but it breathes five
squares far and stands among others. So she shoots one from a doorway
(`hunts.py`): she steps in by a walk-on exit beside it, fires magic bullets
from six or seven squares away, steps out when it comes close, waits outside
and goes in again. A dragon does not heal, and rests about five seconds after
each spell.

- **Doors.** `hunts.doors` looks for them once, on the planner worker: nothing
  hostile outside, a square at most `STEPS` (8) from the exit with a clear line
  to all of its body and crossing nobody else's, and no other creature's notice
  radius on the way.
- **When.** Only between farm pulls, with a ready rod of recall, at a speed of
  at least `SPEED_LEAST` (0.5), for a dragon at most `LEVELS_ABOVE` (3) above
  her combat level, and rated at least `SAFETY` (0.80, the owner's limit). The
  rating counts one breath a visit, and two when a second dragon wakes, against
  the lower of her fire and cold protection. An island that nearly killed her
  on foot does not count against it: a hunt has records of its own.
- **A visit ends** when the dragon is within five squares, another strong one
  wakes or is within `CLOSE` (3), she is at 80% health, or her mana would go
  below three heals. On the way out she only steps, as a heal would cancel the
  step (the emergency recall still watches); blocked for `STUCK_SECONDS` (6),
  she gives the hunt up, and her usual walks fight or recall her out.
- **Outside** she stands still (the cave there is full of other exits) for at
  least 12 seconds, until she has 95% health and mana for two bolts.
- **The hunt ends** when it is dead or not there: that dragon waits a day. It
  fails, once she is outside, after three visits that did not hurt it, one that
  cost more than its rating allows, a minute without a clear shot, or 15
  minutes at the door.
- **Bullet swarm** (Wizardry 65, her spell goal after firebolt) takes the
  bullet's place once she knows it: five bullets for one cast, and nothing
  resists them. Its timer holds her other spells and her rod for eleven
  seconds, so she leaves at once. The bullets start beside her within 0.6 s
  (the last may miss when a rock hides the dragon on her way out);
  she fires in the direction that starts the fewest in a rock. Outside she waits
  `LANDED_SECONDS` (3) before she judges the visit. Meteor swarm and frost nova
  burst five squares wide and would wake the next dragon.
- She takes no loot, and uses no bow, yet (her bow training is on farms only).

Decisions: `lone-bolt`, `hunt-leave`, and `hunt-end` with what it cost.

## Bow training

A trial (owner decision, 2026-12-27): on an ordinary farm she makes whole
kills with a short bow, for the archery experience, until bow archery 40
(`FarmTask.bow_training_shot`, `bow_training_step`). It is automatic and has
no control of its own. A bow kill is slow: at archery 1 about three minutes.

- **When she shoots.** All of this must hold, checked every tick: exactly one
  hostile in view, no caster and not above her level at the highest its spawn
  can roll (owner decision, 2026-12-27; at more than 10 levels below her, no
  farm she had was open to it), within 9 squares with a clear flight path; her health above her heal line (by 8
  points of a hundred to take the bow out) and what the next burst needs; her rod of
  recall ready and no recall readied, sent or on its way; a short bow and at
  least 20 arrows she carries, identified, paid for, neither cursed nor damned
  and within her archery level; and her spot within the encounter limits
  (safety 0.80, bad pull 6) when the analyzer rates it with her bow's damage
  and **without her shield**, which a two-handed bow switches off. An unrated
  spot is a no. Only on her own farm spot, with her weapon's build: never on a
  visit next door, a key hunt or a dragon hunt.
- **When any of it stops**, the bow goes away that tick, before she heals or
  steps back, and she fights as usual.
- **Giving up.** A kill has no time limit while the target's health keeps
  falling, and may use her last arrow: the 20 are needed only to start one.
  What two hundred arrows do not finish is left to her weapon. After 45 seconds without a new low she fights it with her weapon.
  An apply of the bow or arrows not answered within 3 seconds counts as
  refused, is not sent again, and she leaves the bow alone for 10 minutes.
- **The next arrow** goes as soon as the server's timer allows: the engine
  is woken for it instead of waiting for its next regular tick.
- **Her arrows come back.** Arrows that hit lie in the corpse. Every confirmed
  kill queues its corpse, also on a square she had given up before, and she
  starts no kill on another target until the last one's arrows are back, its
  corpse has nothing more for her, or 60 seconds have passed. For that corpse
  she walks up to 15 squares instead of 7. A target killed while she fights
  another (by a storm) counts too, once its corpse is in view.
- **Arrows of returning** fly back to her pack, hit or miss, and break one
  time in 50 (greater returning: 100). She shoots them first once three or
  more lie in one stack, and then to the last.
- **The kit.** An ordinary chest visit takes her best short bow and tops her
  arrows up to 200, only as a whole kit and under 65% of her weight limit; no
  trip is made for it. When they lie in another container than the one a visit
  opened, she steps over to it before she leaves the apartment, once for the bow
  and once for the arrows, and only takes out there. So she does after a visit
  that ended at a full chest and after a build swap, but not while all her
  arrows together are under 20. Stock taken out for sale leaves room for it.
  Stacks of fewer than 10 stay in the chest, unless they return. Of looted
  arrows she keeps only what makes up the 200. While training goes on, the bow
  and arrows stay with her, also when they are too few to shoot. At archery 40
  the next visit puts them away (a plain bow no build needs may be sold
  instead), and so it does with too few arrows once another build takes over.
- **Buying.** When her pack and chest together are 50 or more short of the
  200, she buys plain arrows in the Brynknot shop on her way to the chest
  (`_arrows_due`; owner request, 2026-12-27), above her spending reserve and
  at most once in half an hour.
- **Recall first.** Every recall by rod or wand is fired by the device's own
  tag, so a readied bow can never answer it with an arrow, and an apply of the
  device is never repeated while the first is unanswered (a second would put
  it away).

Carrying the kit never makes automatic play choose the bow build, whose
routine only pulls with the bow. A kill her arrows began does not count towards
the spot's measured XP, whatever ends it.

Decisions: one `bow-training` record per kill or give-up, with the result
(`killed` only by an arrow, else `finished without the bow`), the target, her
archery level, shots, seconds, health lost, distance and the target's lowest
health. `bow-arrows` follows once the arrows are back or given up: how many
were lost, the archery experience gained and, with a loss, her load.
`bow-arrows-bought` and `bow-arrows-not-bought` record a purchase. With a lone
hostile in range, `bow-training-no` says why she does not shoot: no bow or too
few arrows with her, its level or spells, no recall by rod, or a spot not rated
safe with the bow; each reason at most every half hour.

## Failures and deaths

One record per quest or map (`GameState.outing_tries`), kept across restarts,
replaces the mana-crystal timers and the flat seven-day block.

| End | First wait | Then | At most |
|---|---|---|---|
| Death or emergency recall, also a lock trial's | 6 hours | doubles | 7 days |
| Any other failure | 1 hour | doubles | 1 day |

- After a death or an emergency recall the wait ends early once her combat
  level has risen by `STRONGER_LEVELS` (2), times her deaths and emergency
  recalls on it. After any other failure it does not: levels open no way that
  is shut.
- A way that was shut on `BLOCKED_TRIES` (3) tries, because someone friendly
  closes it or her world has no route (`agenda.way_shut`; not one closed by the
  owner's block, by hazards, or by exits she leaves out for a while), waits
  `BLOCKED_WAIT_SECONDS` (7 days); behind a friend, so do the trip's other maps. The wait
  ends early, but no sooner than the usual one, once something changed that may
  open it: her keys or quests (`unlocks.unlock_state`), the content her world
  is planned from, or `BLOCKED_LEVELS` (5) combat levels. Shut still, it waits
  again at once.
- Danger on an exploring trip, at a place the trip went to, makes all of that
  place wait: every map of its name (`navigation.area_maps`; for a name that
  covers a whole island or sea, only the map she was on). The place has one
  record of its own, so each danger there doubles the wait, on whichever of its
  maps. After the wait she goes only to those of its maps that are not above
  her combat level, without the `NEAR_LEVELS`, until the record is forgotten
  two weeks later; a trip there that went well does not clear it. Danger on the
  way holds up only the map she was going to.
- On a trip she recalls by the farm's own emergency rule (`_trip_recall`): at
  35% health or less, or when the next burst would take her there. The recall
  ends the trip, and until it lands she only defends herself.
- A quest's wait is for the part that failed: once the quest has moved on, the
  next part may go at once, and counts its own failures.
- The map she died on becomes a route hazard for the wait, so the next try
  takes another way when there is one. The trip's own goal is never one.
- After a death she starts again only with full health and mana.
- Any other record a success clears. One quest's wait never holds up another.
- A trip ends after `TRIP_SECONDS` (90 minutes).
- A trip that hunger, recovery or a lost connection cuts short costs no wait.

## What this replaced

The mana-crystal starter, recovery and upgrade errands and the Galann errand
had their own gates, route checks, timers and tasks. They are ordinary quests
now. The crystal's pool step still checks the crystal's capacity
(`PartPolicy.capacity`), since the old and the new crystal share a name. A lost
crystal needs no search of the chest: the pool makes a new one.
