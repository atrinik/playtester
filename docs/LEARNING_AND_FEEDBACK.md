# Learning from the world and playtester feedback

Status: design proposal. Phases F1 (the observation ledger), F2 (fact
parsers and tile facts), F3 (effective item stats), F4 (scoring gear by
effective stats), F5 (the draft feedback queue), F6 (GitHub filing, automatic since 2026-12-11),
F7 (safe lock and lever trials, behind a flag that is off by default), F9's
key-door part (key doors that print only a default lock message, owner
request 2026-12-17), F10 (fights by
terrain), F17 (the optional offline interpreter, off unless configured),
model-made choices within safe bounds (4.15, off unless configured),
text embeddings (4.16, off unless configured)
and W1 (watching the owner, recording only, behind a flag) are
implemented; "F1 as built", "F2 as built", "F3 as built", "F4 as built", "F5 as built",
"F6 as built", "F7 as built", "F9 as built", "F10 as built" and "W1 as built" in section 6, and
"F17 as built" in 4.3.3, record where they differ from this text. Nothing else here is
implemented, and nothing here changes behaviour until the phased pull
requests at the end land.

The owner wants Sera to learn from what she reads and does in the world, and
to turn what confuses her into feedback that improves the game. She chose
all of the following:

1. **Doors and hints.** Sera tries doors and levers as she meets them,
   safely. She reads the hint text on locked doors, signs, NPC dialogue and
   magic mouths to work out which key or quest opens them, and remembers the
   outcomes as unlock knowledge.
2. **Books and facts.** She reads the books and scrolls she finds and pulls
   out facts (key locations, passwords, monster weaknesses, directions) into
   a persistent fact memory that the planner and combat use.
3. **Terrain tactics.** She learns from her fights which positions work:
   corridors and doorways to take packs one at a time, chokepoints for
   kiting, and no open ground near ranged or caster monsters.
4. **Unclear hints become feedback.** A door or quest she cannot work out
   from its hints becomes a feedback item, so the map can be fixed.
5. **A playtester feedback queue.** Sera collects deduplicated findings
   with evidence in a draft queue on her dashboard and files them as GitHub
   issues: on
   `atrinik/content` for content, on `atrinik/classic` for engine and client
   bugs, and on `atrinik/playtester` for findings about the bot itself. The
   owner first chose to approve each item with the CLI on CT130; since
   2026-12-11 (owner decision) every item that passes the privacy screen is
   filed without approval and its issue kept up to date (4.10.6). The
   only credential is a small GitHub App with Issues write, whose key only
   the separate filer reads.
6. **Anything else her history shows,** including equipment comparison,
   clearer item examination (what "+N" really does), and evidence-based
   balance comparisons. She does not duplicate the balance issues that
   already exist.

Related work, which this design does not duplicate:

- **Routing** ([`docs/ROUTING.md`](ROUTING.md), merged in
  [PR #95](https://github.com/atrinik/playtester/pull/95)). It owns the edge
  model, `UnlockState` (its 4.3, phase P2), dialogue and quest-gated edges
  (4.2, P4), owner blocks and care crossings (4.7, P3), the route tables
  including `route_requirements` (4.4, P5), the cost model (P6) and the
  probe limits (4.6). Unlock knowledge from this design is an input to P2,
  P4 and P5 (4.5 below); it never decides routes itself.
- **Idle survival** ([PR #97](https://github.com/atrinik/playtester/pull/97),
  `IdleSurvival` and `spell_blocked_here`). It fixes the starvation loop and
  the futile casting described in section 2. This design builds on it and
  does not redesign it.
- **Resident-mode issues**
  [#15](https://github.com/atrinik/playtester/issues/15) (observation and
  knowledge memory),
  [#17](https://github.com/atrinik/playtester/issues/17) (NPC dialogue and
  books),
  [#21](https://github.com/atrinik/playtester/issues/21) (signs and
  notifications) and
  [#22](https://github.com/atrinik/playtester/issues/22) (claims from prose).
  Those issues describe a general, source-attributed lore memory for a
  resident character. This design is the narrow, campaign-useful slice of
  it: unlocks, facts that planning and combat consume, and feedback. Its
  tables are built so that #15 can grow from them rather than replace them
  (4.2), and its dialogue sweep (F13) is the first piece of #17.
- **Combat** ([`COMBAT.md`](../COMBAT.md)). Terrain tactics (4.7) are
  tie-breakers inside the existing pull, kite and retreat logic, not a new
  fight loop.

## How the evidence was gathered

- Source: this repository at `9c61751` (origin/main, after #94 and #95).
  Line numbers refer to that revision.
- Content: the local `atrinik/content` checkout at `b9657299a`. An
  independent review confirmed that its maps match the locked content input
  (v1.14.0, `49f5aab`). All maps were scanned offline with a small parser
  for doors (type 20), keys (21), inventory checkers (64), handles (93),
  signs and magic mouths (98), books (8), scrolls (111) and the objects
  each handle's `connected` value drives, including objects nested in
  monster inventories.
- Classic server and client: the `classic` worktree at `f2273c85f`
  (`server/src`, `client/src`).
- Live state: one `GET /api/state` and one `GET /metrics` of the running bot
  (build v1.64.0, `479efb5`, uptime 20.9 h) on 2026-11-15 at about
  16:23 UTC. Nothing was posted to the bot. Her service has been stopped
  since.
- GitHub: read-only searches of `atrinik/classic` and `atrinik/content`
  issues and labels, and of the playtester's own issue list.
- The "+N", book experience and content claims were checked by an
  independent reviewer.

The probe scripts are not part of this change. Where something is
unverified, the text says so.

## 1. Inventory: what exists today

### 1.1 Server text (`messages`)

- Every DRAWINFO line goes into `GameState.messages` as
  `(time, type, color, text)`, bounded to the last 500
  (`model.py:308-313`), with a monotonic position counter so watchers can
  read "messages since" (`model.py:315-332`). `messages_since` drops player
  chat types and any line carrying the player-name link
  `PLAYER_NAME_LINK` (`[a=#charname]`, `model.py:104`, `model.py:331`)
  unless asked, so other players cannot forge server feedback.
- `_handle_drawinfo` (`client.py:1415-1511`) parses a fixed set of lines:
  bank balances, party setup, the savebed notice, deaths, depletion stat
  losses and heals. It also feeds the post-mortem review buffer
  (`review_messages`, bounded to the review window and to
  `post_mortem.MAX_TEXT` characters a line).
- Nothing records which object a line came from. DRAWINFO carries no source
  object. Hint text arrives as an ordinary game line: a locked door's `msg`
  in navy (`00ffff`, `door.c:246`, `door.c:297`), a sign's or magic mouth's
  `msg` in navy (`sign.c:107`), a lever's `msg` or "You turn the big lever."
  in white (`handle.c:64-71`). A sign or magic mouth fired by a connection
  broadcasts its text to everyone near it (`draw_info_map`,
  `sign.c:189-199`), so she can receive text that another player or a lever
  caused.
- Typed notifications (`CLIENT_CMD_NOTIFICATION`, which a sign can send,
  `sign.c:110-145`) are not dispatched at all
  ([#21](https://github.com/atrinik/playtester/issues/21) records this too).

### 1.2 Interfaces and NPC dialogue (`interface`)

- `_handle_interface` (`client.py:2318-2362`) decodes the interface packet
  into `InterfaceState` (`model.py:190-198`): title, joined text, links,
  input metadata and objects. Each new interface replaces the previous one;
  no dialogue page is kept. The server has already substituted
  `{activator.name}` with her character name in the text she receives.
- `choose_interface_link` (`client.py:2538-2565`) follows a link.
  `DialogTask` (`quest_tasks.py:13-112`) says `hello` and follows reviewed
  choices; quest executors in `catalog_quest_tasks.py` drive scripted
  dialogue. Vendors are found from interface XML (`navigation.py:144`).
- Dialogue text is used only by the task that opened it, and for the bank
  balance (`client.py:2360`). Nothing is parsed for keys, places or
  passwords.

### 1.3 Books and scrolls

- Book packets (`CLIENT_CMD_BOOK`) are appended raw to `GameState.books`,
  last 20 kept, in memory only (`client.py:2364-2375`, `model.py:287`). Only
  the quest book is parsed (`quests.parse_quest_book`, `quests.py:143-182`).
  A book a player wrote and signed carries the signer's name and date after
  its text (`book.c:136-142`; signing sets them in `book_edit.c:476-486`).
- `FarmTask.maintain_inventory` applies each unread inventory book once for
  Literacy experience (`tasks.py:3196-3217`). Attempts persist as
  `lore_attempt_counts`, keyed by Literacy level, face, type and name
  (`client.py:776-813`). The text she then receives is discarded.
- Books are then sold as junk once identified
  (`InventoryPolicy.sellable_junk`, `tasks.py:787-800`). Map books on
  shelves or corpses are never picked up for reading.
- Scrolls (type 111) are identified and used only as spell scrolls; none of
  the four authored scrolls is read for text.
- Players can rename items (`commands/player/rename.c`); examine then says
  "You name it ..." (`types/player.c`, `examine`). Nothing in the
  playtester notices this.

### 1.4 Quest journal

`request_quests` asks for the quest book; `parse_quest_book` turns it into
`QuestProgress` with parts, descriptions, status and kill counts
(`quests.py:143-182`). The dashboard shows it (`web_server.py:260`). The
catalog (`quests.load_catalog`, `quests.py:119`) reads `quest.xml` for
formal quest executors. Part descriptions are not mined for facts, and
nothing ties a journal part to a door (ROUTING 1.3 says the same for
routing).

### 1.5 What `memory.py` persists

`BotMemory` is one SQLite file with three tables (`memory.py:30-68`):

- `memory`: one JSON value per (server, account, character, kind). Kinds in
  use: `state`, `decisions`, `post_mortems`, `trends`
  (`client.py:289-527`). `state` holds the scalar and dictionary facts
  listed in `load_character_memory`: shop sweep cursors, vendor quotes,
  route hazards, farm quarantine and adaptations, savebed, apartment
  returns, `lore_attempt_counts`, bank balance and more. It is rewritten
  whole on each save.
- `metadata`: import markers.
- `chat_log`: player chat she saw and her replies, a year and 300,000 rows
  at most (`memory.py:13-20`, `memory.py:119-145`).
- `decision_log`: her long decision record, one row each with her
  experience and health then, 30 days and about 2 million rows at most
  (`BotMemory.save_decision`). It is read with `GET /api/decisions`: the
  newest `limit` rows (up to 2,000), `before` a row's id for the page before,
  `since` and `until` (Unix times), `action` and `text`. A decision whose
  save fails is stored with the next one (the newest 500 wait, until a
  character switch). Decisions before login get no row, and up to 4 last
  repeats are lost when the bot stops or reconnects. Her rules read only
  the ledger of the newest 2,000 (kind `decisions`), as before.

There is no observation table, no fact table, and no table keyed by a map
object. The decision ledger keeps the last 2,000 decisions
(`client.py:862-907`); action history keeps 500 in memory. ROUTING P5 adds
`route_events`, `route_traversals`, `route_blocks` and `route_requirements`
(ROUTING 4.4); none exists yet.

### 1.6 Doors, gates, levers and signs

- **Graph.** `WorldGraph.build` marks authored locked doors and blocking
  inventory checkers as locked *tiles* with a requirement or exclusion
  (`navigation.py:699-722`); `access_item_names` maps lock ids to key names
  (`navigation.py:723-732`); one conditional magic mouth carries a gate's
  key id (`navigation.py:516-532`). `MapNode.lock_allowed` checks one tile
  (`navigation.py:256-270`). Locked doors are not edges; ROUTING 1.2
  inventories this in full.
- **Ordinary doors** are left to the server's click path, which opens them
  (`navigation.py:557-559` comment). `_escape_closed_door`
  (`navigation.py:2399-2450`) and `_bump_boundary_door`
  (`navigation.py:2452`) bump a closed door when the click path stalls.
- **Locked doors** are avoided by the planner unless her inventory carries a
  matching key name (`_allow_locked`, `navigation.py:1734-1742`). She never
  bumps one to read its message, and never records the outcome.
- **Levers and switches** (type 93): no code applies one. The only map-object
  applies are exits (`navigation.py:2719-2727`) and two scripted quest
  steps (`catalog_quest_tasks.py:139`, `catalog_quest_tasks.py:293`).
- **Signs and magic mouths**: magic mouths fire when she walks over them,
  and their text lands unattributed in `messages`. Signs are never applied.

### 1.7 Item examination

- `AtrinikClient.examine(tag)` sends ITEM_EXAMINE (`client.py:2458`). The
  answer is a set of ordinary game lines; the Classic client shows them in
  the message window and nothing else
  (`client/src/gui/widgets/inventory.c:1112-1123`). The client's inventory
  row shows only name, `Con: c/q`, required level and weight
  (`inventory.c:285-331`).
- Three examine readers exist, each for one purpose:
  - recall-wand charges, "It has N charges left." (`tasks.py:348-370`,
    `tasks.py:4552-4586`);
  - the mana crystal's capacity and charge (`ManaCrystal.read_examine`,
    `tasks.py:1033-1048`);
  - shop stock, where `_apply_examine_metadata` (`tasks.py:5816-5904`)
    reads `(wc+N)(dam+N)(ac+N)(block+N)(absorb+N%)`, weapon delay,
    protections, attacks, stats and caster bonuses into
    `examined_gear_score`.
- Carried gear is scored from its *name* alone
  (`InventoryPolicy.gear_score`, `tasks.py:876-897`): quality, condition,
  `named_bonus * 8` for every "+N" in the name, 120 if magical, and the
  caster bonuses. `worthless_plus` (`tasks.py:776-785`) knows that "+N" does
  nothing on a light source, and nothing else.

### 1.8 Fight review and positions

`self_improvement.review_failure` (`self_improvement.py:106-173`) classifies
a death or recall as pack, resources, damage type, out-damaged or route, and
`FarmCircuitTask._learn_from_failure` (`navigation.py:5074`) raises the
spot's adaptation level. The level decays by one every 30 minutes since
the last lesson (`self_improvement.effective_level`, read once per farm
trip), and a recall that only the raised margins called skips the spot
lesson (COMBAT.md, "Recall for real danger"). All levels together raise the
lines by at most 6% (flee) and 4% (heal), never above 80% and 88%, and a
`heal_first` lesson never lifts the graded line (COMBAT.md, "Bounded
lessons"). Pull squares are chosen from authored aggro radii
in `FarmCircuitTask._new_child` (`navigation.py:5452`, the pull-square
search through about line 5543; COMBAT.md). Position quality is not
recorded: nothing knows whether she stood in a corridor, a doorway or the
open when she won or lost a fight. `low_health_retreat` (`tasks.py:4068`)
scores steps by separation and escape area, not by how many attackers can
reach a square.

### 1.9 Dashboard and metrics

- `GET /api/state`, `GET /metrics`, `GET /api/chat`, `GET /api/face/*` and
  `POST /api/task`, `POST /api/action` (`web_server.py:842-899`). The
  listener must be loopback (`web_server.py:730-772`). A POST is refused only
  when it carries a cross-origin `Origin` header (`web_server.py:819-822`);
  a request with no `Origin` is accepted.
- The live dashboard is reachable from the home lab at
  `playtester.atrinik.orion.milkyway`, so a reverse proxy forwards to the
  loopback listener with a loopback `Host`. Whether that proxy
  authenticates, and whether it forwards, strips or rewrites `Origin`, was
  not checked: the bot is stopped and contact was limited to GET. The
  check is a single owner-run request (open question 1). The design does
  not depend on the answer: since 2026-11-19 the owner decides only with
  the CLI and the dashboard has no feedback write route (4.10.5).
- The page builds HTML with template strings and an `esc` helper
  (`web_static/app.js:8`). Responses send `X-Content-Type-Options: nosniff`
  (`web_server.py:795`) but no Content-Security-Policy.

## 2. What her history shows

The snapshot on 2026-11-15 is a poor day, and it is the most useful evidence
in this document.

**An idle starvation loop.** The operator stopped `autoplay:level-115` at
20:54 UTC on 2026-11-14. Since then Sera had no task. She starved to death
every 51 to 54 minutes, the first time on `world_12_76` and from then on
at her Clearhaven savebed (`world_7_79` (16,3)): 22 starvation deaths in
the process lifetime (`deaths_total{cause="starvation"}`), all of them in
the decision ledger. Each respawn restores 500 food
(`types/player.c:1226-1229`) and each death drains stats. Her depletion
count reached 66, and the stats the dashboard reported were Str 3, Dex 3,
Con 3, Int 1, Pow 1, with max mana 20. She carried no food and no money.
The service has been stopped since, and
[PR #97](https://github.com/atrinik/playtester/pull/97) fixes the loop
(`IdleSurvival`: eat, else the temple food trip, with back-off and an
alert).

**Futile casting.** The bed square is `no_magic`
(`world_7_79` lines 2392-2398: `bed_1b.111`, `no_magic 1`). The server
answers every cast there with "Something blocks your spellcasting."
(`spell_util.c:423-429`). She ordered 11,641 minor healing casts
(`spells_cast_total`), and 135 of her last 150 messages were that line.
PR #97's `spell_blocked_here` marks the square for an hour and heals there
with items only. This design makes that a persistent tile fact (4.11.1).

**Before the stop.** The last 500 decisions hold 25 deaths. 22 are the
starvation loop; the other three were route deaths in the Underground City
(`underground_city_0_0` and `_0_2`), followed by an out-damaged recall from
a charred treant on the Burnt Forest circuit. The process counters add 5
pack deaths and 1 resources death. ROUTING section 2 covers the Underground
City incident. `navigation-occupant-blocked` is the commonest decision (165
of 500), mostly on `world_7_64`; `retreat-choice` (98) and
`emergency-disengage` (80) follow.

**Combat totals in this process.** Slash dealt 12,201 damage in 260 hits
(47 a hit, `damage_dealt_total{attack="slash"}`); magic bullet 3 hits.
Damage taken was mostly impact (1,914) and fire (1,384). These are the raw
inputs a balance comparison would use (4.11.3); one day of one character is
not yet a comparison.

**Her kit.** She carries several unworn pieces that her name-only scoring
cannot compare with what she wears: `black iron ring mail +2` against a
worn `silksteel chain mail +1`, `forged meteoric steel shootingstar +3`
against a wielded `shear steel falchion +2`, a `chimera leather cloak`
against a worn `silk cape +2`, and `gargoyle leather combat boots of acid
protection` against worn `manticore leather combat boots +2`. The cape is
the clearest case: the cape archetype has no AC
(`arch/items/armour/cloak/cape.arc`), so its "+2" adds nothing to combat
(4.8), yet `gear_score` gives it 16 points for the "+2".

**Keys she holds.** `Morg'eean's Ship Key`, `Forgotten Tunnels Kobold Key`,
`Incuna Western Gate Key`, `Incuna Tavern Barn Key` and a `forged meteoric
steel key ring` container. Whether the client sees the key ring's contents
is unverified (ROUTING section 7).

## 3. Gaps

- **G1. No attribution.** A hint line cannot be tied to the door, sign,
  magic mouth or lever that produced it, so nothing can learn from it.
- **G2. No durable reading.** Books, dialogue pages, signs and examine text
  are discarded after use.
- **G3. No facts.** Nothing extracts a key name, a holder, a colour, a
  password, a direction, a weakness or a warning from any text.
- **G4. Locks are binary.** A lock tile is open only with a matching key
  name in inventory. Quest-granted forces, NPC-held keys and "this one never
  opens" are not known; ROUTING P2 and P4 add the content side, but not what
  she learned by trying.
- **G5. No safe trial.** She never bumps a locked door or applies a lever to
  find out, and has no rules for doing so safely.
- **G6. Tile facts are short-lived.** PR #97 remembers a magic-blocking
  square for an hour; trap squares and other refusals are not remembered.
- **G7. No position learning.** Fights are not recorded by terrain, so
  corridors and doorways cannot be preferred on evidence.
- **G8. "+N" is a guess.** Gear scoring counts every "+N" as 8 points,
  whatever the item type; carried gear is never examined.
- **G9. No feedback channel.** Confusing hints, typos, impossible doors and
  engine oddities she meets go nowhere.
- **G10. Book experience is wasted at low Int** (4.11.2), and she reads
  books without checking.
- **G11. Other players' text is not separated** from the world's: signed
  books, renamed items and player names in dialogue would flow into any
  store built naively.

## 4. Design

### 4.1 Principles

1. **Her own observations only.** Every stored fact is something her client
   saw or did: a line she received, a page she read, an outcome she caused.
   No other player's text, name or actions are stored. That excludes chat,
   lines with a player-name link, books a player signed, items a player
   renamed, and anything from a player's corpse (4.3.1, 4.10.4). This
   matches the repository's ordinary-player rule.
2. **Two kinds of knowledge, kept apart.** The playtester already plans from
   content-derived data (the world graph, quest catalog, analyzer). That
   *content truth* may keep guiding routes, as ROUTING does, and it is
   **required for safety**: before she touches a lever or a scripted sign,
   what it is connected to is resolved from authored content (4.4).
   *Player-visible knowledge* is what the hints, books and outcomes told
   her. Hint clarity is judged only from player-visible knowledge; content
   truth is used only to score whether her reading was right and as
   evidence in a report. Otherwise she could never find a hint unclear.
3. **Deterministic first.** Parsers are regular expressions and small
   grammars over known server phrasings and authored text, with fixtures
   from real content. An LLM is optional, offline-capable, out of process
   and never required (4.3.3).
4. **Hypotheses are not unlocks.** A fact read from a book or sign is a
   candidate until an outcome confirms it. Only a confirmed outcome becomes
   learned access for routing (4.5), and none ever satisfies a `Consumes`
   atom.
5. **Shadow before switch.** Each behaviour change (trying locks, persistent
   tile facts, terrain tie-breakers, new gear scoring, gear measurement)
   first runs as "would do" decisions, behind a flag that the owner sets in
   the bot's configuration on CT130. Recording and the draft queue change no
   behaviour.
6. **Nothing leaves the machine unscreened.** Drafts stay local until the
   running bot has screened them with her full private terms; it then
   queues them for filing without waiting on anyone (owner decision,
   2026-12-11; before, the owner approved each item). No GitHub request of
   any kind, searches included, happens for an item before it is queued,
   and an issue is updated only with text the running bot screened in the
   last 15 minutes. A withheld item is never filed or updated. The owner
   can still reject or edit an item, only with the CLI on CT130, never on
   the dashboard (4.10.5). The GitHub App key is read only by the filer
   (4.10.6).
7. **The world is shared.** She never changes the world in a way another
   player would notice and could not undo: no one-shot levers, no using up a
   sign's limited readings, no marking a shared book as read (4.4, 4.6).

### 4.2 Storage

New tables in the same `memory.sqlite3`, created by `BotMemory.__init__`
with `CREATE TABLE IF NOT EXISTS`, all scoped by (server, account,
character) like `chat_log`. Each table has row caps and retention so a
flood cannot grow the file without bound. Unlike `state`, rows are
appended or upserted, never rewritten whole. Saves are best effort with a
short lock timeout, like post-mortems: a locked database never stalls a
tick.

```sql
-- What she read or was told, attributed where possible (G1, G2).
CREATE TABLE observations (
  id INTEGER PRIMARY KEY,
  server TEXT NOT NULL, account TEXT NOT NULL, character TEXT NOT NULL,
  first_at REAL NOT NULL, last_at REAL NOT NULL,
  seen INTEGER NOT NULL DEFAULT 1,  -- times the same text came from it
  map TEXT, x INTEGER, y INTEGER,   -- where she stood the first time
  source_kind TEXT NOT NULL,   -- door | gate | lever | sign | magic_mouth |
                               -- npc | book | scroll | examine | journal |
                               -- system
  source_key TEXT NOT NULL,    -- stable id, see below; never NULL
  source_name TEXT,            -- "big lever", "Warden Argoth", book title
  attribution TEXT NOT NULL,   -- exact | timing | content-match | none
  authored INTEGER NOT NULL,   -- 1 when the text equals authored content
  text_hash TEXT NOT NULL,     -- sha256 of normalized text
  text TEXT NOT NULL,          -- bounded to 4000 characters
  color TEXT, msg_type INTEGER
);
CREATE UNIQUE INDEX observations_dedup ON observations
  (server, account, character, source_key, text_hash);
```

`source_key` is never NULL, because SQLite treats NULLs as distinct and the
unique index would not deduplicate them. Keys are stable across restarts:
`door:/map:x,y`, `lever:/map:x,y`, `sign:/map:x,y`, `npc:/map:Name`,
`book:Title:text_hash`, and `system:<map>` for an unattributed line. A
repeat of the same text from the same source is an upsert that raises
`seen` and `last_at`.

```sql
-- Facts extracted from observations (G3); candidates until confirmed.
CREATE TABLE facts (
  id INTEGER PRIMARY KEY,
  server TEXT, account TEXT, character TEXT,
  kind TEXT NOT NULL,      -- key-name | key-holder | lock-colour | password |
                           -- direction | weakness | immunity | trap-warning |
                           -- tile-property | quest-gate | unopenable
  subject TEXT NOT NULL,   -- a source_key, map cell, monster or item name
  value TEXT NOT NULL,     -- "orange stone giant key", "fire", "no_magic"
  confidence REAL NOT NULL,-- 0..1, parser-assigned, raised by outcomes
  status TEXT NOT NULL,    -- candidate | confirmed | refuted | expired
  observation_id INTEGER,  -- the observation it came from
  parser TEXT NOT NULL,    -- parser id and version, e.g. "key-name/1"
  created_at REAL, updated_at REAL, expires_at REAL
);

-- One row per lock-like object she has met (G4, G5).
CREATE TABLE locks (
  server TEXT, account TEXT, character TEXT,
  source_key TEXT NOT NULL,   -- door:/map:x,y | lever:... | mouth:...
  kind TEXT NOT NULL,         -- door | gate | force-field | lever | checker
  first_seen REAL, last_seen REAL,
  hint_observation_id INTEGER, -- the text it showed her when refused
  state TEXT NOT NULL,        -- unknown | refused | opened | toggled |
                              -- suspected-unopenable | forbidden
  opened_with TEXT,           -- item name, "force", "none"
  attempts INTEGER, refusals INTEGER, last_attempt REAL,
  hypotheses_json TEXT,       -- ranked fact ids and her verdict on each
  clarity TEXT,               -- see 4.9
  PRIMARY KEY (server, account, character, source_key)
);

-- Each deliberate trial and what it caused (G5).
CREATE TABLE interactions (
  id INTEGER PRIMARY KEY,
  server TEXT, account TEXT, character TEXT,
  at REAL, map TEXT, x INTEGER, y INTEGER,
  source_key TEXT, action TEXT,   -- bump | apply | restore | read | examine
  preconditions_json TEXT,        -- hp, sp, threats, recall, keys, players
  resolved_targets_json TEXT,     -- the lever's connected objects (4.4)
  outcome TEXT,                   -- opened | refused | toggled | no-effect |
                                  -- spawned | trap | teleported | damaged |
                                  -- unknown
  effects_json TEXT,              -- tiles changed, monsters appeared, hp delta
  observation_ids TEXT            -- the lines in its window
);

-- Fights by terrain (G7), section 4.7.
CREATE TABLE fight_positions (
  id INTEGER PRIMARY KEY,
  server TEXT, account TEXT, character TEXT,
  started REAL, ended REAL, map TEXT, cell TEXT,   -- 8x8 cell, as ROUTING
  feature TEXT,            -- corridor | doorway | room | open
  reach INTEGER,           -- squares from which a melee attacker reaches her
  peak_attackers INTEGER, ranged_attackers INTEGER,
  damage_taken INTEGER, seconds REAL,
  outcome TEXT             -- won | retreated | recalled | died
);

-- The draft feedback queue (G9), section 4.10.
CREATE TABLE feedback_items (
  id INTEGER PRIMARY KEY,
  server TEXT, account TEXT, character TEXT,
  fingerprint TEXT NOT NULL,  -- dedup key, 4.10.2
  repo TEXT NOT NULL,         -- atrinik/content | atrinik/classic
  kind TEXT NOT NULL,         -- bug | hint | balance | qol | clarity
  target TEXT NOT NULL,       -- new-issue | comment:<issue url>
  title TEXT NOT NULL, body_md TEXT NOT NULL,
  labels_json TEXT NOT NULL, issue_type TEXT,
  evidence_json TEXT NOT NULL,
  status TEXT NOT NULL,       -- draft | approved | checking | needs-review |
                              -- filing | filed | filed-unlabelled |
                              -- fixed | closed |
                              -- rejected | duplicate | snoozed | failed |
                              -- withdrawn
  occurrences INTEGER NOT NULL,
  first_seen REAL, last_seen REAL,
  remote_candidates_json TEXT,-- related existing issues, once queued
  decided_at REAL, decided_via TEXT,  -- auto | cli | merged (4.10.5)
  issue_url TEXT, error TEXT,
  synced_at REAL, synced_updated_at REAL,  -- the last issue update (4.10.6)
  synced_version TEXT,        -- the component version it sent
  issue_body_sha TEXT,        -- sha256 of the issue as she last wrote it
  previous_issue_url TEXT,    -- the closed issue a recurrence came back after
  fixed_version TEXT,         -- the version an issue closed as completed had
  UNIQUE (server, account, character, fingerprint)
);
CREATE TABLE feedback_filings (          -- append-only audit
  id INTEGER PRIMARY KEY, item_id INTEGER, at REAL, request TEXT,
  repo TEXT, http_status INTEGER, issue_url TEXT, error TEXT,
  retry_at REAL                           -- when GitHub said to come back
);
```

Locks also write into ROUTING's `route_requirements` (4.5), which stays the
only table the planner reads for requirement outcomes. Its columns keep
ROUTING's meaning: `inputs` is ROUTING's fingerprint of the related quest and
item state, and the key's name goes in `evidence`.

Caps (starting points): observations 50,000 rows a character, oldest
unreferenced first; interactions 20,000; fight positions 20,000; facts and
locks capped at 20,000 each (one per object met in practice); filed and
rejected feedback kept, drafts capped at 500 with the lowest-occurrence
drafts dropped first.

These tables are a subset of what
[#15](https://github.com/atrinik/playtester/issues/15) asks for:
`observations` is its source ledger and `facts` its claim store, with the
narrower kinds above. #15 can add kinds, contradictions and provenance
queries without migrating these rows.

### 4.3 Text understanding

#### 4.3.1 Ingestion and attribution

Text passes an ingestion filter before anything else sees it:

- **Player text is dropped.** Player chat types never enter
  `observations`, however they are phrased (`c.PLAYER_CHAT_TYPES`, as in
  `_handle_drawinfo`). Any line carrying `PLAYER_NAME_LINK` is dropped, the
  rule `messages_since` already applies (`model.py:331`).
- **Player books are dropped.** A book packet with a signer and date after
  its text (`book.c:136-142`), or whose examine shows "(signed; permanently
  finalized)" (`item.c:840`), was written by a player and is not stored.
  An unsigned book whose text matches no authored or generated text may be
  player-edited, so it is dropped too.
- **Renamed items are dropped.** An item whose examine says "You name it
  ..." keeps only its base archetype name in any record.
- **Her name and other players' names are replaced.** Her own character
  name in dialogue (the server's `{activator.name}`) becomes the literal
  `{activator.name}`, so dialogue matches its authored form and her name
  never reaches a draft. Names of other characters she has seen (chat
  senders, party members, player objects in view) cause the line to be
  dropped (4.10.4).

Then attribution. DRAWINFO has no source, so it uses what she just did, in
order of strength:

1. **Exact.** Book packets, interface pages and quest books carry their own
   identity (book title, interface title = NPC name, journal).
2. **Timing, only for her own action.** After she bumps a door, applies a
   lever or sign, or steps on a square, the server's answer arrives in the
   same tick or the next. The first non-chat line within 1.5 s whose colour
   matches the source type (navy for door, sign and magic-mouth text, white
   for levers and "You open the ... with the ...") is attributed to that
   object. Fixed server phrasings ("The %s is locked.", "The %s won't
   budge.", "You turn the %s.", "Nothing is written on it.", "You are unable
   to decipher the strange symbols.", "You open the %s with the %s.")
   confirm the kind.
3. **Content match.** When she is on or next to a square whose authored
   object has a `msg` equal to the received text (normalized), that object
   is the source. This uses content only to name the source, not to decide
   whether the hint was clear. It also attributes magic mouths she walked
   over.
4. **None.** The line is stored as `system:<map>` only if a parser finds a
   fact in it; otherwise it is not stored.

Sign and magic-mouth text can be *broadcast* by a connection that someone
else fired (1.1). Such a line is attributed only when she caused the
trigger herself in its window, or when content match names a source next to
her and no other player was in view. Otherwise it is `none` and never used
as a lock hint.

#### 4.3.2 Deterministic parsers

Each parser is a pure function `(observation) -> list[fact]` with a
version, unit fixtures from real content (section 5) and no network. The
first set:

| Parser | Finds | Example input (real) |
| --- | --- | --- |
| `key-name` | an item name a lock asks for | "You need Asteria Dungeon Key 2 to pass." |
| `key-holder` | a creature or NPC named as the key's keeper | "[i]Xuhrexal, the stone giant[/i] is engraved on the door." |
| `lock-colour` | a colour word tied to a force field or key | "The orange force field prevents you from reaching the door." |
| `npc-key` | an NPC who mentions a key in dialogue | "I don't suppose you've come about the key." |
| `password` | a quoted or stressed word after "password", "say", "speak" | the drow intelligence report mentions a password, and gives none |
| `direction` | a compass direction tied to a place or action | "It must be cast northwest from a special location." |
| `trap-warning` | a place to avoid | "STAY OFF THE BRIDGE, IT IS A TRAP" |
| `weakness` / `immunity` | an attack type a creature is weak or immune to | `(monster) ... weak to fire`, "cold-immune" |
| `tile-property` | a fixed server refusal tied to her square | "Something blocks your spellcasting." gives `no_magic` at her square |
| `unopenable` | lock text that says it does not open from here | "It seems like the door is not possible to open from this side..." |
| `generic-lock` | the archetype's default text, which names nothing | "You need a special key to open this door." |
| `quest-part` | journal part text naming a place, item or NPC | "...his outpost is at the very peak of the mountains" |

Names found in text are matched against the names she can see
(inventory, ground, visible creatures, NPCs she has talked to) and against
the names the world graph knows (`landmarks`, monster names), so "Xuhrexal"
becomes a creature fact rather than an unknown word. Matching is
case-folded and markup-stripped (`[i]`, `[b]`, `[title]`).

#### 4.3.3 An LLM, optionally

An LLM can help with free prose that the parsers miss: long books, NPC
monologues, quest descriptions. It is **optional and off by default**:

- It is an `Interpreter` behind a narrow interface: input one observation's
  text and the names she knows, output candidate facts in the same `facts`
  schema with `parser = "llm/<model>/<prompt version>"` and confidence at
  most 0.5.
- It runs out of process, like the farming analyzer, on a bounded queue of
  observations no parser explained, never in the tick loop. Its results
  arrive minutes later and nothing waits for them.
- **Offline-capable:** the default implementation is a no-op. A local model
  endpoint (on the same host or the lab) can be configured by the owner. No
  text leaves the machine unless she configures an endpoint that sends it
  elsewhere, and the dashboard says which interpreter is active. Only
  `authored = 1` observations and her screened NPC talk are ever sent to it.
- LLM facts are hypotheses only. They can rank which lock to try, never
  open an edge, file feedback or decide a fight on their own. A hint-clarity
  verdict (4.9) never counts an LLM fact as "the hint was clear".

**F17 as built** (`interpreter.py`, owner decisions 2026-12-18):

- **Off by default.** The client holds `NullInterpreter` (no thread, no
  queue, nothing sent) unless the owner sets an endpoint. With one set,
  `LocalInterpreter` talks to an OpenAI-compatible local endpoint the
  owner configures: `POST {URL}/v1/chat/completions` (a URL that already
  ends in `/v1` or in `/chat/completions` is kept), with
  `Authorization: Bearer <key>` when a key file is given. It runs only in
  the `web` and `autoplay` modes, which load the authored-text index.
- **Local only, by configuration.** The owner must point the URL at a
  local or lab host: whatever host it names receives her readings and the
  key. The bot does not resolve names to check this (resolution varies),
  but a URL whose host is a public IP literal logs a warning at start.
- **Configuration** (CLI flag, or the environment variable as its
  default):

  | Flag | Environment | Default |
  | --- | --- | --- |
  | `--interpreter-url` | `ATRINIK_BOT_INTERPRETER_URL` | empty: off |
  | `--interpreter-model` | `ATRINIK_BOT_INTERPRETER_MODEL` | `medium` |
  | `--interpreter-key-file` | `ATRINIK_BOT_INTERPRETER_KEY_FILE` | none: no key |

  The key is never taken on the command line. The key file must be a
  regular file the bot's user owns, mode 0600 or 0400, of at most 4 KiB,
  holding one key; it is read once at start, sent only in the header, and
  never logged, shown or stored. No proxy is used (the environment's
  `http_proxy` and `https_proxy` are ignored) and no redirect is followed,
  so the key never reaches another host. A bad URL or key file leaves the interpreter off
  with one error line, and play goes on.
- **Input.** Her stored readings that are `authored = 1`, of the reading
  kinds (`book`, `scroll`, `npc`, `journal`; today only books and scrolls
  are stored as observations, since dialogue and journal readings wait for
  F13), read by the current parser set
  (`facts.VERSION`) and cited by no deterministic fact. Each is answered at
  most once per model and prompt version (`observations.interpreted_by`
  holds the tag). The text is cut to 12,000 characters for the 16k-token
  model; stored readings are at most 4,000 anyway.
- **NPC talk** (owner request, 2026-12-22) comes from her world knowledge
  (4.17: the dialog pages the server sent, screened with her private
  terms; the lead reader sends the same rows to the same endpoint), not
  from observations, so no deterministic parser, hint verdict or feedback
  producer sees it. Each row is answered at most once per model and prompt
  version (`knowledge.interpreted_by`). It is backlog only: the thread
  queues it from her memory in the room the readings leave, at the
  backlog's pace and behind the background readers' shared gate (4.17),
  never from the game. Its hypotheses cite the row
  (`facts.knowledge_id`).
- **Off the event loop.** `_observe` only offers the stored row's id: a
  lock and a deque append. One daemon thread (`sera-interpreter`) re-checks
  the row in her memory, sends one request at a time (120 s timeout) and
  writes through `BotMemory`, one connection per call. The queue holds 50
  ids and drops the oldest; when it is empty the thread refills it from
  her memory at most once a minute, so a dropped or failed reading comes
  back.
- **Retries.** Anything that says more about the endpoint than about the
  reading backs off from 15 s, doubling, to 10 minutes, and leaves the
  reading unanswered: no connection, a timeout, a broken HTTP response,
  any 3xx, HTTP 401, 403, 404, 405, 408, 415, 429 or 5xx, and a 200 that
  is not a chat completion. Another 4xx (a 400, say) and an answer cut at
  the token limit (`finish_reason` "length") are refusals of that reading:
  they back off too. Only once some reading has been answered through this
  endpoint since start does a reading refused three times count as
  answered (skipped), so a gateway that refuses `think`, `response_format` or the
  schema only backs off and never burns her backlog. A skip clears that
  state again, so each skip needs a fresh real answer first. Refusals count per
  character and reading. The back-off resets only on a real answer.
- **Output.** The request sends `temperature` 0, `max_tokens` 2,560 (the
  answer plus room for qwen3's reasoning) and `response_format` with a
  strict JSON schema:
  `{"facts": [{"kind", "name", "attack", "quote", "confidence"}]}`. It
  sends no `think` field: through the owner's gateway `"think": false`
  does not stop qwen3 reasoning, it only moves the reasoning into the
  content with a bare `</think>`; without it the reasoning comes in
  `reasoning_content`. The answer is validated anyway: reasoning
  (`local_model.split_message`: a `reasoning_content` or `reasoning`
  field, a paired or unclosed `<think>` block, or text that only a
  `</think>` ends) and a code fence are stripped first. An answer cut at
  the token limit with no JSON in it (reasoning took the budget) is no
  answer, as is an answer with reasoning only (`content` null or empty):
  the reading is answered with nothing (`no-answer` on the dashboard,
  counted in `no_answer`, not as a discard), with no back-off and no
  error. Prompt version `p2` came with this budget: every reading is read
  once more, so those the old 1,024-token budget cut and skipped as
  answered under `p1` get a real answer (GPU time is plentiful, owner).
  The backlog is paced: after each backlog reading it answers (one the
  thread queued from her memory, not a live offer), the next backlog
  reading waits 5 s (`BACKLOG_PACE_SECONDS`), so the re-read never holds
  the gateway and model the chat and choices share for hours back to
  back. Live readings go before backlog ones, at once. The status shows
  `backlog_queued`, `backlog_pace` and `paced_until`. A fact is kept only if its kind is `key-name`,
  `key-holder`, `weakness`, `immunity` or `quest-part`, its name appears in
  the text and is one she knows (the names `facts.parse` matches,
  `AuthoredContent.names`), it is not a generic name (`key`, `special key`,
  `door`, `gate`, `lever`, `lock` and their plurals), and a weakness or
  immunity names an attack type the server knows. A plural names its
  singular: the last word's `-ies`, `-ves`, `-es` and `-s` endings and a
  few irregular plurals (`men`, `children`, `mice`, `teeth`, ...) are
  tried, the plainest first (a cave before a cafe). The name is matched
  casefolded but stored as the text spells it (the singular of a plural
  keeps the text's case: "Wolves" is stored "Wolf"), as the key-name and
  key-holder parsers store it, so the same fact from a parser is one row;
  a weakness or immunity's creature is stored casefolded, as its parser
  stores it. Its detail is the quote only when
  the quote is in the text. At most ten a reading. Everything else is
  discarded and counted. Kept facts have
  `parser = "llm/<model>/p2"`, status `candidate` and confidence at most
  0.5.
- **Hypotheses, enforced in code.** `facts.is_hypothesis` and
  `facts.HYPOTHESIS_PREFIX` name them. The store caps them at 0.5, never
  confirms one, never lets one relabel a fact a deterministic parser
  stated (checked before the write and again inside the SQL upsert), and
  lets a deterministic fact replace one's confidence, source and detail.
  Over the fact cap, hypotheses are evicted before any deterministic
  candidate. `fact_counts` counts deterministic facts unless asked for
  hypotheses, and the Knowledge tab counts the two apart. `BotMemory.facts`
  leaves them out unless `include_hypotheses=True` (only the dashboard
  asks), `tile_facts` never returns one and `lock_clarity.generic` skips
  them. `BotMemory.hypotheses(character, kind=, subject=)` is the reader
  meant for the lock-trial ranking (F7): there they may add a small capped
  weight below any deterministic fact to the order she tries locks,
  levers and doors in. F7 is not on main, so nothing ranks with them yet:
  they are stored and shown only.
- **Dashboard.** `/api/state` has `interpreter`: `active`, `model`,
  `parser`, `queue` and `queue_limit`, `sent`, `answered`, `facts`
  (hypotheses produced), `discarded` (claims validation turned down,
  plus readings skipped after refusals), `discard_reasons` (each of those
  counted by reason: not the schema's JSON, malformed claim, name not in
  the text, name she does not know, name too generic, no known attack
  type, over the per-reading limit; her names not loaded and reading has
  no subject, which are her side, not the model's; reading skipped after
  refusals), `rejected` (answers that kept nothing: no claim passed, or
  not the schema's JSON) with
  `last_reject` (that answer's reasons) and `last_reject_at`, `dropped`,
  `errors` (no usable answer: connection, HTTP, a cut or malformed
  reply, a reading skipped, her memory unavailable), `last_error` (a
  short reason, never a response body), `last_error_at` and
  `backoff_until`, from in-memory counters (the discard reasons and
  rejects are counted once the reading is stored). A rejected answer is
  validation working, so it is never an error and never backs off. The Knowledge tab shows it above the facts,
  with rejects and the last one's reasons apart from errors (every reason
  on hover), and marks each hypothesis. `recent` holds the last 20
  answered readings, newest first, each with its source kind and name,
  outcome (kept, rejected: no fact validated, skipped: refused too often,
  or none), the facts kept (kind and name, at most 5), how many were new
  and how many discarded; never the text. The Internals tab lists them.

### 4.4 Trying doors, levers, signs and magic mouths safely

A trial is a `LockTrialTask`, offered by navigation and farming when she
passes within a few tiles of an untried object. Behind the flag
`try_locks`, default off; with it off, it logs `lock-trial-shadow`
decisions saying what it would have tried and why it would or would not.

#### 4.4.1 Resolve before touching

Before the first trial of any lever, switch, button or scripted sign, the
object's effect is resolved from authored content (principle 2):

- **Connections.** Every object on the same map with the same `connected`
  value is a target. The trial is refused, and the lock marked `forbidden`,
  unless every target is a gate, door, plain sign or handle, and when the
  map's difficulty or any spawned resident is above her level. The rule
  fails closed: an unknown target type refuses too. In the content, 8
  handles drive refused targets (spawn points, firewalls, creators, exits,
  a duplicator). The Altar of Loki (`tol_0101` (11,8)) drives 8 spawn
  points of level 93-95 monsters, and its twin (11,10) drives two
  firewalls. Zechna's temple lever drives 4 firewalls; a Greyton jail
  switch drives a creator; the other four are on the editor demonstration
  map `/planes/creation/creation_0801`: (4,19) a creator, (6,1) an exit,
  (10,7) a duplicator and (21,7) an exit.
- **One-shot levers.** A handle with `exp -1` stays down once pulled ("won't
  budge" afterwards, `handle.c:50-58`); in the content there is one. It is
  never tried: the change cannot be undone for other players.
- **Scripts.** A sign, magic mouth or handle with an event script (65 signs
  and mouths: 55 `trigger`, 8 `apply` and 2 `say` events, for example
  `start_lost_memories.py`) is never applied by a trial. Quest policy can
  use it on purpose, as it does today.
- **Allowed** targets are therefore only gates, doors, plain signs and
  other handles (37 handles drive gates), on maps at or below her level.

The 10 s watch after a pull (4.4.4) stays as a backstop, not as the safety
rule: by the time a level-94 monster appears it is too late.

#### 4.4.2 What she tries

- *Locked door or gate* (a door on a locked tile, or a closed door whose
  bump the server refused): bump it once from an adjacent square. The
  refusal text is its hint. If she holds a candidate key she has not tried,
  the bump itself tests it: the server searches her whole inventory,
  containers included (`key.c:48-66`).
- *Plain sign* (no event script, no read limit): apply it.
- *Magic mouth*: nothing to try; its text is recorded when she walks over
  it. A mouth with a read limit (`stats.food`, shared by all players,
  `sign.c:59-68`; one in the content) is never walked over twice on
  purpose.
- *Allowed lever or switch*: apply once, watch, then restore (4.4.4).
- *Inventory checker*: nothing to try; ROUTING owns checkers.
- *Any other appliable object* (owner decision, 2026-11-18): every 4.4.1
  resolution and refusal applies to it as well, so an object with a
  connection to a refused target, an event script or a one-shot effect is
  never tried. In addition to that offline resolution, she examines it in
  game first, and reads plain signs nearby and only those books that
  4.6 allows (never an unread world book). She records what they say. She
  applies it only when the examine text or a hint positively states that
  its only effect is opening or closing a gate or door, or showing text;
  one that toggles a gate or door counts as a lever for 4.4.3 and 4.4.4.
  She records what happened.
  Everything else is shadow-only: a `lock-trial-shadow` decision with what
  she read, until a supervised session.

#### 4.4.3 Preconditions, all required

- **ROUTING's probe limits** (ROUTING 4.6): full HP and SP; every map and
  cell on the approach below `PROBE_MAX_DANGER_SECONDS` (300 s); at most
  `PROBES_PER_DAY = 3` trials a day and once per subject a day; and the
  day's trials stop at the first failure (damage, a spawn, a trap or a
  recall). ROUTING ships that budget with its probes in P10, so F7 defines
  the shared daily counter itself and P10 reuses it, whichever lands first.
  A door's refusal is not a failure here: it does not stop the day's
  trials. Before F8 it is recorded only as this lock's hint and refusal
  count; from F8 on it also writes ROUTING's `rejected` row (4.5).
- No hostile within its detection radius of her or of the object (the
  `_lone_target` radii, COMBAT.md), and no unseen-contact hit in the last
  10 s.
- Food above the hunger warning (PR #97's threshold) and a ready recall
  source with known charges (`known_charge`, COMBAT.md "Safety").
- Not inside an owner block or a hazard cell (ROUTING 4.7, 4.4).
- **For anything that changes the world** (a lever, switch or button, or
  any other object that toggles a gate or door, 4.4.2): no
  other player on the map. She cannot see a whole map, and `/who` does not
  say where players are (`commands/player/who.c:40-81`), so this means
  `/who` reports her as the only player online ("There is 1 player
  online."). Only that count line is parsed; the ingestion filter (4.3.1)
  drops `/who`'s per-player lines unread, because each names a player. A
  door bump changes nothing for others and needs only "no other player in
  view".
- Not on a map whose region is an apartment or house other than her own
  (player housing), and not a shop's staff door.
- She has spent no consumable to get here and will spend none: she never
  drops, gives, burns or uses an item to test a hypothesis. Keys are tested
  only by carrying them. A checker that consumes its key
  (ROUTING's `Consumes`) is never "tried".
- Nothing is retried within 7 days once `opened`, `toggled`,
  `suspected-unopenable` or `forbidden`.

#### 4.4.4 Traps, watching and restoring

- **Traps.** Opening a door springs any rune in its inventory
  (`door.c:119-124`). Before her first trial of a door, chest or lever she
  uses Find Traps if she has it (she does, level 5). Its roll is stable per
  trap (`rune.c:99-116`), so repeating it never helps, and "nothing found"
  does not mean "no trap". A found trap marks the object `trapped`. She uses
  Remove Traps only when the trap's level is at or below her Remove Traps
  level, because a failed attempt sets the trap off with a chance of at
  least 50% (55% plus 5% a level of difference, capped at 90%,
  `rune.c:195-199`). Otherwise she leaves the object alone.
- **Watching.** For 10 s after a lever, she records: monsters that appear
  within 8 tiles that were not in view before (`spawned`), any HP loss
  (`damaged`), a map change (`teleported`), tiles in view whose objects
  changed (a gate opening or closing, `toggled`), and the lever's own text.
  She does not walk into a newly opened passage as part of the trial;
  navigation sees the change on its next plan. On `spawned` or `damaged` she
  leaves at once with the existing retreat and recall, and the lever is
  marked `forbidden`.
- **Restoring.** A lever with `exp` > 0 resets itself after `exp` ticks
  (`handle.c:76-81`, `handle.c:104-120`). Any other allowed lever is pulled
  again after the watch, so the shared world is as she found it, and the
  second pull is recorded as `restore`. Any other object that toggled a gate
  or door (4.4.2) is restored the same way, by applying it again. A lever she
  cannot restore (refused, or a threat arrived) raises an alert.

**What a trial writes.** One `interactions` row with the resolved targets;
the `locks` row's state, attempts and hint; the hint observation; and, for a
lever, which tiles changed. A lever whose effect was seen becomes a
candidate `lever-opens:<tile>` fact, confirmed when a later trial repeats it.

### 4.5 Unlock knowledge into routing

This design produces knowledge; ROUTING consumes it. The plug points are
ROUTING's P2 (`UnlockState`, 4.3 there), P4 (dialogue and quest-gated
edges, 4.2 there) and P5 (`route_requirements`, 4.4 there):

- **Tile-level learned access.** Locked doors and checkers are tiles in
  `MapNode`, not edges, so ROUTING's edge-keyed `Learned` atom does not
  reach them. `UnlockState` gains `learned_tiles`, a map from
  `(path, x, y)` to `passed` or `rejected`, read by `lock_allowed` in
  addition to the item-name access set. Its source is `route_requirements`
  rows whose subject is `lock:{path}:{x},{y}` in the table's `edge` column.
  ROUTING's own edge keys are unchanged. This is a new contract: ROUTING
  4.4's loader ignores subjects that are not edges in the current content,
  and its 4.3 knows only edge-keyed `Learned` atoms. F8 therefore amends
  ROUTING.md (4.3 for `learned_tiles` and `lock_allowed`, 4.4 for `lock:`
  subjects, which the loader keeps while the tile is still a locked tile)
  in the same pull request.
- **Confirmed openings.** A trial that opens a door writes a `passed`
  `route_requirements` row for its lock subject, with the server's "You open
  the ... with the ..." line, which names the key, as `evidence`, and
  ROUTING's quest and item state fingerprint as `inputs`. An opening "for
  you" (a force, `door.c:259-260`) writes the same with "The ... is opened
  for you." as `evidence`. A `passed` row never satisfies a `Consumes`
  atom.
- **Refusals.** A refusal writes `rejected` with the door's own text as the
  message evidence ROUTING 4.3 requires, and lasts as ROUTING says: until a
  related input changes (a matching item arrives, a quest part completes),
  and at most 24 h.
- **Hypotheses.** Candidate `key-name`, `key-holder` and `npc-key` facts do
  not open anything. They give the unlock-acquisition planner (which ROUTING
  leaves out of scope) and the quest policy a ranked list: "the orange
  stone giant key is held by Xuhrexal on `old_outpost_a_0203`".
- **Quest gates.** A `quest-gate` fact (a door or portal whose text or
  outcome ties it to a quest part) is offered to P4 as a hint for which
  journal part the edge's `Quest` atom should read. P4's own parsing of
  interface XML stays authoritative.
- **Unopenable.** `suspected-unopenable` (refused 3 times on 3 days while
  she held every candidate she knew) changes nothing in routing by itself;
  it is a feedback input (4.9) and stops further trials.

None of this lets a learned fact override a fail-closed `Unknown` atom
without a confirmed outcome, per ROUTING 4.1.

### 4.6 Books and facts for planning and combat

**One rule for low Int.** Book experience is lost below Int 11 (4.11.2).
So while her Int is 10 or less she does not read unread books at all. She
keeps them unsold (stored in her apartment when weight requires) until her
Int is 11 or more, then reads them for experience and facts together. A
book is readable at all only when its level is at most Literacy + 12 +
`book_level_mod[Int]` (`BOOK_LEVEL_DIFF`, `book.c:50`, `book.c:63-65`,
`book.c:104-106`): with Literacy 3 that is level 15 at Int 11-15, but only
level 7 at her depleted Int 1.

**Where books come from.**

- *Inventory books*: `maintain_inventory` already applies them (subject to
  the Int rule). The book packet that follows passes the ingestion filter
  (4.3.1) and is stored as an observation with `source_kind = book`.
- *World books* (on shelves, desks and map-placed corpses) are shared:
  reading one sets `FLAG_NO_SKILL_IDENT` on the object itself
  (`book.c:175`), so the next player gets no experience from it until the
  map resets. She reads a world book only when its examine already says
  "(read)" (`item.c:1059`); an unread world book is recorded as seen and
  left alone (open question 11). She never takes an unpaid item.
- *Player corpses and player-dropped items*: never taken, opened or read. A
  corpse named for a character, or any container on a square where another
  player dropped things, is out of bounds.
- *Scrolls*: only text scrolls (no spell) are read; spell scrolls stay
  untouched, because reading one casts it.
- *Beyond comprehension*: "This book is ... beyond your comprehension"
  keeps the book unread; she stores the attempt and its level gap.

**Using the facts.**

- *Planner.* `trap-warning` facts mark a cell as hazardous in ROUTING's
  learned-cost terms, as a prior, not a wall ("STAY OFF THE BRIDGE" on
  `underground_city_2_3_-2`). `direction` and `key-holder` facts feed the
  quest policy's hints, never its required steps.
- *Combat.* `weakness` and `immunity` facts join the element choice for
  storm farming (COMBAT.md "Next phase"): a confirmed immunity (her hits
  show 0 damage of that type) outranks a read one, and both outrank the
  default. `tile-property` facts extend PR #97's one-hour
  `spell_blocked_here` mark into a persistent fact (4.11.1).
- *Passwords.* A `password` fact is said only to an NPC, in a dialogue the
  quest policy chose, never in public chat.

### 4.7 Terrain tactics

**Features.** For each square she fights from, a terrain feature is computed
from the authored walkability she already plans with (`MapNode.blocked`,
doors), over a 5x5 window:

- `reach`: how many of the 8 neighbours a walking monster could stand on.
  1 or 2 means only one or two attackers can reach her at once.
- `corridor`: `reach` at most 2, and those squares are opposite each other.
- `doorway`: she stands on or beside a door or a one-wide gap between walls,
  with a room on one side.
- `open`: `reach` 7 or 8 and at least 20 walkable squares in the window.
- `room`: anything else.
- `cover`: whether a wall blocks the straight line to each ranged or caster
  monster in view, using the same ray cells as `bullet_ray_clear`
  (COMBAT.md "Aimed bullets").

A monster attacks diagonally past a wall corner: the server's `can_hit`
checks only distance (F10 as built).

**Recording.** Each engagement writes one `fight_positions` row: the
feature at the moment the second attacker arrived (or at the start, for one),
the peak simultaneous attackers from the same 8 s window that
`review_failure` uses, ranged attackers, damage taken and outcome.
Aggregates per (feature, attackers in view, ranged present) give her a
learned damage rate and death rate, decayed with a 7-day half-life.

**Using it,** behind the flag `terrain_tactics`, after a shadow soak:

- *Packs of melee attackers.* When two or more are coming, `melee_kite`,
  `pack-split` retreat and `low_health_retreat` prefer a step toward a
  `corridor` or `doorway` square within 4 steps whose learned peak attackers
  is lower, as a tie-breaker after separation and before the pull anchor.
- *Ranged or caster monsters in view.* Prefer squares with `cover` from them
  and avoid `open` squares, again as a tie-breaker. This is the first
  path-level use of ranged positions, which COMBAT.md lists as a non-goal
  today; it stays a tie-breaker, never a reason to walk into a pack.
- *Pull squares.* `FarmCircuitTask._new_child` already chooses pull squares
  by clearance; among equally clear squares it prefers the one with the
  lowest learned peak attackers.
- *Caster kiting.* `caster_kite` keeps its 4 to 8 tile band; a corridor
  behind her also lengthens the time a pack needs to reach her, which the
  shadow data can measure.

**Acceptance evidence before the switch**: the shadow log shows how often
the tie-breaker would have changed a step, and the replay of the 2026-11-14
Underground City deaths (ROUTING section 2) shows whether a corridor was
within reach.

### 4.8 Item examination and equipment comparison

#### 4.8.1 What "+N" does, per item type

Server facts, from `server/living.c`, `server/item.c`, `server/treasure.c`
and `types/arrow.c`:

| Item | What +N (`magic`) adds | Where |
| --- | --- | --- |
| Any worn item with base AC ≠ 0 | +N AC | `living.c:565-567` |
| Any worn item with base block ≠ 0 | +N block | `living.c:569-571` |
| Any worn item with base absorb ≠ 0 | +N absorb (percent) | `living.c:573-575` |
| Non-ranged worn item with base WC ≠ 0 | +N WC | `living.c:578-582` |
| Non-ranged worn item with base damage ≠ 0 | +N damage (and damage bonus if not a weapon) | `living.c:586-593` |
| Bow | +N to the fired missile's WC and damage | `arrow.c:205`, `arrow.c:240-241` |
| Arrow | +N damage and WC when it is fired | `arrow.c:96-98` |
| Body armour (type 16) | speed cap ×(1 + N/10) | `treasure.c:846-847` |
| Every item with +N | weight −10% a point, shop value +5,300 / +12,300 / +24,300 / +52,300 / +88,300 copper for +1 to +5 | `treasure.c:833-854` |
| Negative N | cursed | `treasure.c:829-830` |
| Rings, amulets, trinkets | N is never shown in the name (the description is shown instead) | `item.c:210-228` |

So "+N" adds nothing to combat on an item whose archetype has no AC, WC,
damage, block or absorb. In the locked content those are: capes and robes,
plain girdles, sandals and low boots, feathered and blue hats and the
generic crown, cloth trousers, shorts and skirts (not chain pants, chaps or
chausses, which have AC), plain gloves, and every light source
(`arch/items/armour/...`, `arch/items/light/...`). Artifacts can add base
stats to such an item; then "+N" works again.

**From Classic v5.128.0** (https://github.com/atrinik/classic/pull/673,
an accepted balance change for https://github.com/atrinik/classic/issues/672)
every worn armour piece (body armour, shield, helmet, legwear, cloak,
boots, gloves, bracers and girdle) adds its "+N" to AC even with no base
AC, players and monsters alike, so the cape's "+2" is AC 2 and a curse
lowers it. Block, absorb, WC and damage keep the rows above. A light's
"+N" raises the strength it glows with when lit: its authored `last_sp`
plus N, at most 13, and a curse dims it to no less than 1; a darkness
source keeps its strength (`types/light_apply.c`
`light_apply_lit_glow`). A light still adds no stats. The playtester
follows this rule only once her live server says so: after each login
she asks the ordinary `/version` ("This is Atrinik vX.Y.Z") and keeps
the release on her state (`server_release` on `/api/state`, the
`server_release_info` metric). After a reconnect her gear keeps her
last answer until the new one arrives, while the "+N with no effect"
draft waits for it (4.8.3). An unknown or unparsed release, or a
development build (v5.1.0), keeps the old rule. Issue versions and
recurrence still use the lock (`feedback_producers.versions`; owner
decision, 2026-12-11).

The examine text shows base `(wc+N)(dam+N)(ac+N)(block+N)(absorb+N%)`
values (`item.c:1003-1011`, `item.c:1102-1107`), **without** the magic,
while the name shows the "+N" separately. A `forged silksteel ball and
chain +2` (a shield: base AC 2, WC 1, block 2, absorb 5,
`ball_and_chain.arc`) examines as `(wc+1)(ac+2)(block+2)(absorb+5%)` and
actually gives AC 4, WC 3, block 4 and absorb 7%. A `silk cape +2` examines
with no stats at all and gives only protections and a lighter weight
(before v5.128.0; from it, AC 2 as well).
Item condition scales weapon damage (`living.c:1173`) and every protection
(`living.c:596`); the client shows it only as `Con: c/q` with no meaning
attached (`inventory.c:302`).

#### 4.8.2 Equipment comparison

- **Examine carried gear once.** On a quiet tick (the wand-examine rule) she
  examines every carried, identified, unworn equipment item she has not
  examined at its current tag, and every worn item once a session, and parses
  the answer with the shop parser generalized from `_apply_examine_metadata`.
- **Effective stats.** An `EffectiveStats` model computes, per item, what it
  adds when worn, from the examine values, the "+N" rules above and the
  condition: AC, WC, damage, block, absorb, protections, attacks, stats,
  mana and regeneration (COMBAT.md "Caster gear scoring"), weight and speed
  cap.
- **Comparison.** For each slot, the difference between the best candidate
  and what she wears, valued at her current stats: protections against the
  damage types she has taken recently (`damage_taken_total` by type: impact
  and fire in section 2), AC and block against her recent hit rate, and
  caster value while Wizardry trains. `gear_score` is replaced by this model
  only after a shadow phase in which both scores are logged (F4).
- **Dashboard.** An Equipment panel lists each slot: worn item, best
  candidate, per-stat deltas, and why ("+2 on a cape adds no AC" before
  v5.128.0).

#### 4.8.3 Feedback from examination

Two kinds of item finding are drafted, both aimed at `atrinik/classic`
(server item description or client):

- **"+N with no effect"**: an item she carries or sees in a shop whose name
  shows "+N" and whose type and base stats give it no combat effect. One
  item per archetype family, aggregated into a single draft listing the
  families she has met. It judges by her live server's rule (4.8.1): after
  each login it waits for her `/version` answer (at most 30 s), and from
  v5.128.0 armour and lights no longer qualify.
- **"Examine omits magic"**: an examined item whose base `(ac/wc/…)` differ
  from what wearing it changed on her player doll. The measurement reads
  the stats packet's AC, WC and damage before and after she applies it. It
  runs behind the flag `measure_gear`, default off, only for identified,
  uncursed items she would wear anyway (the upgrade the gear policy already
  chose, or the item she already wears, re-applied), and only at a safe spot
  with no threat in view. She never puts on an unidentified or cursed item
  to measure it.

Whether these are bugs or intended presentation is the owner's call; the
draft says "confusing", not "wrong".

### 4.9 Hint clarity, and when it becomes feedback

A lock or quest step gets a clarity verdict once she has had a fair chance:
she has met it at least twice on different days, read every plain sign and
magic mouth within 8 tiles of it, and talked to every NPC with dialogue on
its map and the maps next to it. The NPC part needs the dialogue sweep in
F13.

Verdicts, from player-visible knowledge only (4.1 principle 2):

- `clear`: a deterministic fact named the requirement (key name, holder or
  quest part) and the outcome confirmed it.
- `generic`: the only text was the archetype's default ("You need a special
  key to open this door/gate."), no other source named a key, and a key
  exists.
- `false-promise`: the text tells her to find a key, but the lock is one no
  key opens (`slaying no_entry`). This uses content truth and is marked so
  in the draft.
- `misleading`: a fact named something the content truth contradicts (the
  yellow force field that needs an orange key, section 5.3).
- `no-source`: the text implies it opens ("You need a ... key") but the
  content has no key, archetype, artifact, quest reward or script that
  provides the lock id (section 5.2). Uses content truth, marked so.
- `unexplained`: she found no fact at all and is not `generic`.

`misleading`, `no-source` and `unexplained` become drafts on their own, one
per lock. `generic` and `false-promise` locks are aggregated: one draft per
region listing its locks with coordinates, because 86 openable locks and 21
`no_entry` locks use the default text (section 5.1), and one issue per door
would swamp the queue. Many are staff doors and vaults that are meant to
stay shut; the owner can reject an aggregate, and a rejected aggregate is
not redrafted for that region.

Quests get the same treatment at the part level: a part whose journal text
and dialogue gave her no fact that led to the place, item or NPC that
completed it (as recorded by the quest executor) is `unexplained`.

**Implemented for key doors, `generic` only** (`lock_clarity.py`, owner
request 2026-12-17, narrowed after review of #197): key doors whose
message is only the default lock text, and whose key she can most likely
get (an internal filter only), are listed in one draft a region. `clear`, `misleading`, `unexplained`, `no-source`
and `false-promise` need a judgement of what a text means and are not
built. The fair-chance rule lacks its NPC part (F13) and reads signs and
magic mouths on the door's own map only (not the maps tiled to it), and
the door's message is taken from the content because she never tries a
locked door (F7). "F9 as built" in section 6 has the details and the
gaps.

### 4.10 The feedback queue

#### 4.10.1 Kinds

| Kind | Meaning | Usual repo | Examples |
| --- | --- | --- | --- |
| `bug` | something that cannot work as written | content or classic | a door whose key exists nowhere; book experience lost at low Int |
| `hint` | an unclear or misleading hint or quest text | content | yellow field, orange key; aggregated default lock texts |
| `balance` | evidence on a balance question | classic or content | melee vs. spells (as evidence on the existing issue) |
| `qol` | a quality-of-life improvement | classic or content | an NPC parked on a one-tile path; no message for a `no_magic` savebed |
| `clarity` | text or presentation that misleads | classic or content | "+N" with no effect; examine without magic; typos |

Routing to a repo is by producer: lock, sign, book, dialogue and quest
findings go to `atrinik/content`; item presentation, client display and
server formulas go to `atrinik/classic`; findings about the playtester
itself (section 2's starvation loop, futile casts) go to
`atrinik/playtester` through the same queue (owner decision,
2026-11-18); evidence for the farming analyzer's model goes to
`atrinik/tools` (owner decision, 2026-12-17). The owner can change the repo before an item is filed.

#### 4.10.2 Deduplication

- **Local.** `fingerprint` = sha256 of (kind, repo, subject, normalized
  claim), shown as `pt-` plus its first 12 hex digits. Subjects are stable:
  `lock:/map:x,y`, `region-generic:<region>`, `item-family:<archetype>`,
  `formula:book_exp_mod`. A new occurrence of an existing fingerprint
  increments `occurrences` and `last_seen`; it never creates a second
  draft. A rejected fingerprint stays rejected; a filed one keeps its
  issue, which the filer updates with new occurrences (4.10.6). The local
  record of filed items (`issue_url`) is the authoritative dedup source, so
  remote search is a second check only.
- **By meaning, with embeddings only** (4.16). Before her screen queues
  a draft, it is compared with the open public issues of the
  same repository. A near-duplicate (similarity 0.92 or more) of an open
  public issue stays a draft, held with the matched item's id in its
  `error`, until that issue is no longer open. Without `--embed-url`
  this step does nothing.
- **Remote, once queued only.** Nothing is searched before the running bot
  has screened and queued an item (principle 6). Then the filer searches
  the target repo, with its installation token, for the fingerprint and
  for the subject's map path, object or item name in titles. The fingerprint is a visible line in the issue footer
  (`Playtester fingerprint: pt-4f1c2a9b0d3e`), because whether GitHub
  search indexes HTML comments was not verified. Nothing waits on a person
  (owner decision, 2026-12-11): an open issue that this App wrote and that
  shows the fingerprint outside a code block is adopted, and the item is
  filed with it (its updates are comments: a person may have edited it);
  any other match, a closed issue, a person's or another App's showing the
  fingerprint or a title match, is related, and the item is filed anyway
  with a "Possibly related:" line naming those issues. The
  owner can still mark an item not yet filed a duplicate (`feedback reject
  --duplicate URL`).
- **Existing balance issues.** A `balance` item whose subject matches an
  existing issue (for example
  [atrinik/classic#628](https://github.com/atrinik/classic/issues/628),
  "magic cannot miss") is drafted as an evidence *comment* on that issue
  (`target = comment:<url>`), not a new issue (4.11.3).

#### 4.10.3 Evidence format

Every draft body is generated from `evidence_json` with one template. Text
from the game is never pasted as Markdown: excerpts are fenced code blocks
whose fence is longer than any backtick run in them, with `<!--` and `-->`
removed. Inside a code block, `@name` and `#123` neither notify nor link,
and a forged fingerprint line is ignored, because the filer reads
fingerprints only outside code blocks. Item, NPC and map names outside
excerpts are wrapped in inline code for the same reason.

````markdown
### What happened
The force field on the well says it is yellow, and the key that opens it
is the orange stone giant key.

### Where
Map `/shattered_islands/world_5_57_-2` (13,14) and (14,14), content v1.14.0,
server build v5.99.0, playtester v1.64.0 (479efb5).

### What she tried
- 2026-11-18 14:02 UTC: walked onto (13,14) without a stone giant key.
- 2026-11-20 09:40 UTC: walked onto (13,14) carrying `orange stone giant key`;
  no message, and she passed (14,14).

### What she saw
```
The yellow force field is preventing you from reaching the well bucket...
```
The square (14,14) shows an object named `yellow force field`.

### What she expected
A field and hint that name the key colour that opens it.

### Her state
Level 36; Slash 34, Wizardry 15, Literacy 3; HP 275/275.

### Occurrences
2 times on 2 days; first 2026-11-18, last 2026-11-20.

---
Playtester fingerprint: pt-4f1c2a9b0d3e
Filed by the Atrinik playtester, which keeps this issue up to date.
````

(The magic mouth has `last_sp 1`, so it speaks only to a player without the
key, `sign.c:79-85`: she sees the yellow text while she lacks the key and
silence once she has it. The arch at (14,14) is `forcefield_yellow_0`,
named "yellow force field", so the fix may be the field's arch rather than
the text; the draft says what she saw and leaves the fix open.)

Message excerpts are server and NPC lines only, at most 10 lines and 1,500
characters, and only from `authored = 1` observations. Content truth, when
used (`false-promise`, `no-source`, `misleading`), is in its own "What the
content says" section with file paths, so a reader can tell what she saw
from what the maps say.

#### 4.10.4 Privacy

- The ingestion filter (4.3.1) already excludes chat, player-name links,
  signed books and renamed items, and replaces her own name.
- Every excerpt line is checked again against the names of other characters
  she has seen (chat senders, party members, player objects in view, PvP
  kill lines), case-folded; a line containing one is dropped, not masked.
- No account name, server address, invite code, certificate or token ever
  appears in a draft. Her character name appears only as "she" or
  "the playtester".
- A draft from a PvP or shared area records only that other players were
  present, as a count.
- The owner sees the exact body that will be filed and can edit it.

#### 4.10.5 Owner actions and dashboard security

No item needs the owner: the running bot queues every item it has screened
(owner decision, 2026-12-11). What the owner can still do (reject, edit,
queue at once) is CLI-only (owner decision, 2026-11-19, question 1). The
dashboard shows the queue and never changes it.

- **The Feedback tab** lists the items with filters by kind and repo and a
  count by status (`fixed` and `closed` included), each body as the plain
  Markdown text that would be filed (the copy to file by hand), the issue
  URL once filed, when the filer last updated it, the closed issue a
  recurrence came back after, the filer's error, and the related issues the
  filer found. It has no buttons that change anything.
- **Rendering.** All game-derived text is escaped with `esc`
  (`web_static/app.js:8`) or built as text nodes; bodies are never
  rendered as Markdown. Every response gains a Content-Security-Policy
  (`default-src 'self'; script-src 'self' 'wasm-unsafe-eval'; object-src 'none';
  frame-ancestors 'none'`). Its default `style-src` blocks inline `style=`
  attributes, which existing panels use (`app.js:83`, `:280`, `:294`,
  `:488`), so F1 converts them to CSSOM assignments as `app.js:101` already
  does, rather than allowing inline styles.
- **Endpoints.** `GET /api/feedback` only, under the existing loopback and
  Origin rules (`web_server.py:800-822`). There is no feedback write route
  of any method, so neither the lab proxy's handling of `Origin` (1.9) nor
  any header can approve, edit or reject an item from the dashboard, and no
  approval key exists.
- **The queue.** Every minute the running bot screens the queue with its
  full private terms and moves each clean draft to `approved` with
  `decided_via = auto` (a `failed` item a day after its last attempt). The
  filer files an item only after the running bot has screened it since it
  was queued.
- **The CLI.** `atrinik-playtester feedback list|show|approve|reject|edit`
  runs on CT130 as the bot's service user and writes the same SQLite rows
  directly through `BotMemory` (WAL, short lock timeout), with
  `decided_via = cli`. It works whether or not the bot is running. `reject`
  also stops the updates of a filed or fixed item; `edit` takes only an item
  not yet filed; `approve` is optional and queues an item at once. It
  changes text only of an item the running bot has screened with its full
  private terms since the item last changed.
- **Behaviour flags are not dashboard-controlled.** `try_locks`,
  `persist_tile_facts`, `terrain_tactics`, `effective_gear_scoring` and
  `measure_gear` are read from the bot's configuration on CT130 at start.
  The dashboard shows them read-only; no POST, with or without an Origin,
  changes them.

#### 4.10.6 Filing and the credential

- **A separate process.** The filer is `atrinik-playtester feedback file`,
  run by its own systemd unit (a oneshot on a timer, or by hand). It is the
  only process that can read the credential: the game process never has it
  in its environment, files or memory.
- **Credential.** A small GitHub App (owner decision, 2026-11-18) installed
  on `atrinik/content`, `atrinik/classic`, `atrinik/playtester` and
  `atrinik/tools` (farm balance evidence only; see *Pattern producers*)
  with Issues read and write and Metadata read, nothing else. Its private key is
  a systemd credential of the filer unit only (`LoadCredential=`), or a file
  such as `/etc/atrinik-playtester/feedback-app.pem` (mode 0400, owned by
  the filer's user). At start the filer signs a short-lived JWT with it,
  mints an installation token for the one repository it is filing to,
  limited to `issues: write`, uses that token, and exits. Neither the key,
  the JWT nor a token is ever in dashboard state, logs, checkpoints,
  metrics, decisions or `doctor` output. The existing `GITHUB_TOKEN` for
  dependency downloads is a different credential and is not used.
- **Steps.** For each `approved` item, one at a time: set `checking`; run
  the remote dedup (4.10.2); adopt her own open issue, or set `filing`,
  then `POST /repos/{repo}/issues` (or `/issues/{n}/comments` for a comment
  target) with title, body (with the related issues), labels and type.
  Record the URL, a hash of the issue's title and body as sent, and a
  `feedback_filings` row. On failure, `failed` with the error; the bot
  queues it again after a day.
- **Updates** (owner decision, 2026-12-11). After filing, the same run
  reads each filed new issue whose text changed since she last sent it, at
  most once a day an issue. Open and unchanged since she last wrote it
  (the hash matches), its title and body are replaced in place, which
  notifies nobody; edited by a person since, or adopted (whether a person
  edited it is unknown), her updated report is posted as a comment
  instead. Closed as completed, the item is `fixed`: when the
  problem recurs in a newer version of the component the repository is
  about (content, the Classic server or the playtester) than the one in
  the issue as she last wrote it, the item starts over and a new issue
  links the old one. Closed any other way (not planned, a duplicate), the
  item is `closed` and never touched again; it only counts.
- **Labels and types.** The filer never creates labels; it uses only labels
  that already exist. `atrinik/content` has `bug`, `enhancement`, `maps`,
  `question`; `atrinik/classic` has `bug`, `enhancement`, `component: server`,
  `component: client`; the labels of `atrinik/playtester` are read when the
  filer starts. The organization has issue types `Bug`, `Feature` and `Task`.
  GitHub's REST API documents that labels set by a caller without push access
  are dropped silently rather than refused, and other triage fields such as
  the type may behave the same way, so the filer reads the issue back after
  creating it. If labels or type are missing, it marks the item
  `filed-unlabelled` and the dashboard shows an alert; it does not retry. A
  Every issue also gets the `playtester` label, which the owner creates by
  hand in all of its repositories (owner decision, 2026-11-19, question 3;
  created in `atrinik/tools` on 2026-12-17);
  the App has no right to create labels. Issue types are the
  organization's `Bug`, `Feature` and `Task`.
- **Rate limits.** At most 5 filings an hour and 20 a day (an update
  posted as a comment counts as one), at least 60 s apart; at most 10 issue
  updates a run and 100 body edits a day; and no request while GitHub's
  `x-ratelimit-remaining` is under 50.
  A 403 or 429 honours `Retry-After` and backs off exponentially from 10
  minutes. These limits are well inside GitHub's secondary limits for
  content creation.
- **Dry run.** Without the App key, a queued item stays `approved` and the
  dashboard and CLI offer "copy as Markdown" so the owner can file it
  herself.

### 4.11 Other pain points from her history

#### 4.11.1 Tile facts

PR #97's `spell_blocked_here` already marks a square for an hour after
"Something blocks your spellcasting." This design keeps the same signal as
a persistent `tile-property: no_magic` fact, confirmed on first sight, so a
savebed or quest square she returns to days later is known at once. The
same treatment covers the server's no-prayer and no-harm refusals. Behind
the flag `persist_tile_facts`: with it off, the persistent fact is written
and shown, and PR #97's one-hour mark alone decides; with it on, casting
code also reads the fact. A `qol` draft is offered for savebeds that block
magic with no message explaining why, as a low-priority item the owner may
reject.

#### 4.11.2 Book experience at low Int

`book_exp_mod` (`types/book.c:73-76`) is -3.00 at Int 0 and -2.00 at Int 1,
rising to -1.10 at Int 10, then 1.00 from Int 11. The book's experience is
multiplied by it (`book.c:163`), so it becomes negative; `calc_skill_exp`
returns 0 for negative experience (`server/skill_util.c:192-194`); and the
book is still marked read, so its one-time experience is gone
(`book.c:175`). At Int 10, a "below average" character gets nothing from any
book, ever. The values read as if the sign is wrong (0.9 down to 0.0 would
match the comment "less experience"). This is drafted as a `bug` for
`atrinik/classic`, and the playtester holds unread books until Int 11 (4.6).

#### 4.11.3 Balance evidence

The owner noted that issues already cover melee against spells; the one
found is [atrinik/classic#628](https://github.com/atrinik/classic/issues/628).
Sera's job is evidence, not opinions:

- A comparison report per level band and mode (melee, single-target spell,
  area spell): damage per second, damage per mana, kills per hour, damage
  taken per kill and deaths per hour, from her own hit lines and the
  existing counters (`damage_dealt_total` by attack, `spells_cast_total`,
  `kills_total`, `deaths_total`), over windows of at least 2 hours of
  fighting per mode against the same monster set.
- Firestorm and icestorm numbers come once storm farming runs (COMBAT.md
  "Next phase"); until then the report says so.
- It is drafted as a comment on the matching existing issue, with the table
  and its windows, and refreshed at most once a week.

#### 4.11.4 Recurring navigation friction

`navigation-occupant-blocked` was a third of her recent decisions, mostly
on `world_7_64`. When the same square blocks her 10 times in a day and the
occupant is a named NPC, a `qol` draft for content lists the square and NPC
("an NPC stands on a one-tile path"). Monsters and players are not
reported.

#### 4.11.5 Feedback producers

From the above, the producers and the phase that ships each: "+N with no
effect", the book experience formula and typos in lock and sign text,
using a small dictionary of common slips such as "a the" (F5); "examine
omits magic" (F11b); default key-door messages (F9, built) and other lock
and quest-part clarity (F9, not built); magic-blocking
savebeds (F14); path-blocking NPCs (F15); balance evidence (F16). Built
since, outside those phases: the friction drafts (a strict errand with no
route, unanswered heals) and, on 2026-12-17, the pattern producers for
silent server refusals, farm balance evidence and her own bugs (see
*Pattern producers* under F6).

### 4.12 Metrics and dashboard

New Prometheus series (same labels and caps as today):

| Metric | Labels | Counts |
| --- | --- | --- |
| `observations_total` | `source` | observations stored, by source kind |
| `observations_dropped_total` | `reason` | chat, player link, signed book, renamed item, player name |
| `facts_total` | `kind`, `status` | facts created and their status changes |
| `lock_trials_total` | `kind`, `outcome` | doors, levers and signs tried |
| `lock_trials_refused_total` | `reason` | trials refused by 4.4.1 or 4.4.3 |
| `locks_known` (gauge) | `state` | locks by state |
| `fight_positions_total` | `feature`, `outcome` | engagements by terrain |
| `feedback_items` (gauge) | `status`, `kind` | queue size |
| `futile_actions_total` | `reason` | casts refused by a tile property, reads beyond comprehension |

The filer reports its own results in `feedback_filings`, not in the game
process's metrics. An alert fires when `futile_actions_total` passes 20 in
10 minutes.

Dashboard tabs: **Knowledge** (recent readings, facts by kind, locks with
state and hints, lever outcomes and refusals), **Equipment** (4.8.2),
**Feedback** (4.10.5) and a **Terrain** panel on the Farming tab (learned
rates by feature).

### 4.13 Tests

- Parser fixtures from every real text quoted in section 5, with expected
  facts, and negative fixtures (player chat that quotes a door message, a
  line with `[a=#charname]`, a signed book and a renamed item never become
  observations).
- Attribution: a recorded message stream after a bump attributes the navy
  line to the door; a magic mouth line on the square is attributed by
  content match; a broadcast she did not cause is not attributed.
- Trial safety: the Altar of Loki fixture is refused for its spawn points
  before any apply; a one-shot lever is refused; a scripted sign is
  refused; each precondition alone prevents a trial; `/who` with two
  players blocks a lever but not a door; a spawned monster ends the trial
  with a retreat and marks the lever forbidden; a non-resetting lever is
  restored.
- "+N" model: table-driven against archetype fixtures (cape, cloak, chain
  pants, ball and chain, bow, arrow, torch); a stats-packet before/after
  fixture for the measured mismatch.
- Feedback: fingerprints are stable across restarts; redaction drops a line
  naming a seen player; an excerpt containing a backtick fence, `<!--`,
  `@someone` and a fingerprint line renders inert; no network call happens
  before the running bot queues an item; mocked GitHub for related issues,
  adoption, updates, closed issues, success, labels dropped, 403
  with `Retry-After` and the hourly cap; neither the App key, its file path, a
  JWT nor a token appears in any state the game process serializes (a test
  serializes all of it and searches); the dashboard has no feedback write
  route; no POST changes a behaviour flag.

### 4.14 Watch the owner

The owner asked on 2026-11-23 whether Sera could watch her play for a
while to learn some tricks. This section is the design. Phase W1 below
records only, and nothing she does depends on it. Following the owner
(W2) and turning what she saw into rules (W3) come later, each behind its
own owner decision.

**Goals.** Learn from the owner's fights what Sera's own records
(`fight_positions`, 4.7) cannot show her, because she does not do these
things yet:

- which monster in a mixed pack the owner hits first (casters first?);
- where the owner stands to take a pack (doorways and corridors, against
  the room behind);
- how many attackers the owner lets reach her at once;
- whether the owner steps out of a ranged or caster monster's line after
  its first hit;
- how much health the owner has before the next pull, and how long she
  rests;
- which places the owner leaves alone.

The last death in the Underground City (2026-11-23) shows why. Sera
fought on the room side of a doorway, in an orc sorcerer's line of sight,
never targeted the sorcerer, and kept fighting three adjacent attackers
while her heals failed. An owner who takes the same room from the
corridor, kills the sorcerer first and rests to full is the example she
lacks.

**What the Classic protocol lets her observe.** Checked in
`server/src`:

- **Every visible living object on every map frame** (`socket/request.c`,
  the MAP2 living layer): name and name colour (`MAP2_FLAG_NAME` for
  players and every live creature), and facing and animation state
  (`MAP2_FLAG_ANIMATION`). A player's map name is
  `generate_quick_name`: the character name, its bracketed permission tags
  and " [AFK]". A creature's name colour is its level against hers
  (`get_living_level_color`: gray, green, blue, yellow, orange, red,
  purple). A player's is white, green in her party, or red in a PvP area
  (`get_playername_color`). The owner's square and steps are therefore
  visible whenever the owner is in view.
- **Damage numbers and kill markers on tiles** (`MAP_EXT_ANIM`). A living
  object hit this round carries `ANIM_DAMAGE` with the damage dealt
  (`last_damage`, `request.c:2764-2771`). A square where something died
  carries `ANIM_KILL` (the map's damage round tag, `request.c:3093-3104`).
  The client used to parse these and drop them. They do not say who struck
  the blow, only where it landed. One animation per sub-layer and round
  is sent: a kill marker replaces the killing blow's damage number on its
  square, so the last blow's damage is not seen.
- **Spell projectiles as objects.** A magic bullet is an effect-layer
  object (`arch/magic/bullet`: layer 7, animated, turnable) that moves
  square by square with a face and a facing. It carries no name.
- **Sounds at a square** (`play_sound_map`, `socket/sounds.c`): weapon,
  spell and death sounds near her, with the square they came from.
- **Health and mana percent, for party members only.**
  `CMD_PARTY_UPDATE` (`server/party.c:785`, `party_update_who`) sends a
  member's name with health and mana percent (clamped 1 to 100) to every
  member whenever either changes. `/party who` (`CMD_PARTY_WHO`) sends the
  whole roster. The owner's health is known only while the owner shares
  her party.

**What is not observable:** the owner's target (`CLIENT_CMD_TARGET` goes
to the owner only), the owner's combat text (draw_info to the owner),
which consumables the owner uses, the owner's stats, protections and
equipment beyond the visible face, and who dealt a damage number. A hit
on a monster next to the owner is taken as the owner's. A hit on the
owner's own square with no monster next to it is taken as ranged.

**Privacy.**

- Only the exact operator character is watched: the name in
  `ATRINIK_BOT_OPERATOR_CHARACTER` (`ClientConfig.operator_character`).
  The map name, less the server's trailing bracketed tags, must equal it
  exactly, and its name colour must be a player's (`observations.is_player`).
  A creature of the same name, a longer name or a different case is not
  the owner.
- No other player is ever recorded, followed or stored. Other players are
  read only as squares. While any of them is in her view, at any distance
  and on any level she sees, the engagement is *shared* and is dropped
  whole: an archer or caster hits from afar. A player she cannot see (out
  of her view, in fog, invisible) is not detected; an engagement with one
  could count that player's hits as the owner's, but stores no trace of
  who they were. Green and red are both player colours (her party, a PvP
  area) and creature level bands, so an authored name in them counts as a
  player too when it could be one: green when the server marks it her
  friend (outside PvP every player is, `is_friend_of`), red on a PvP map
  or one she does not know. Such a possible player is never a creature
  and makes the engagement shared within 6 squares of the owner, so a
  friendly green NPC or pet farther off does not drop every fight; a
  certain player does anywhere in view. A hostile green or red creature
  keeps its kind. Of the party packets the client keeps only the
  operator character's vitals. Other members' numbers are discarded as
  they are parsed, and their names are kept only as in-memory SHA-256
  digests, so that a green creature name a party member carries is
  treated as a possible player even when the server does not mark it
  her friend (she may be berserk). The digests are never stored.
- No name is stored. A row belongs to her own character. A monster kind
  is kept only when it is an authored creature name from the content
  index (`unknown` otherwise, and always without the index). The
  operator character's name is never written to a row or sent by the
  dashboard.
- The flag `watch_owner` (`--watch-owner`, `ATRINIK_BOT_WATCH_OWNER=1`)
  is off by default. With it off the recorder reads and records nothing.
  The client still parses the tile animations and keeps the operator
  character's party vitals in memory, whatever the flag.

**Phases.**

- **W1, passive parsing and recording** (this design's first pull
  request). Parse the tile animations and the party vitals into client
  state. While the operator character is in view on her map and she is
  not fighting herself, record one `owner_observations` row per owner
  engagement: map, square and cell, terrain feature and reach (4.7's
  `terrain.features`), the monster kinds and level bands hit in order,
  the most monsters next to the owner at once, hits and damage both ways,
  ranged hits and whether the owner stepped within 3 seconds after one,
  health before the pull, at its lowest and after (party only), seconds
  since the previous engagement while the owner stayed in view (the
  rest), kills, the owner's death and duration. A read-only dashboard
  section lists them.
- **W2, following at a safe distance** (later, owner decision). The
  owner starts it from the dashboard. Sera walks after the operator
  character on the same map and keeps 4 to 8 squares back, out of the
  pack's detection radius, with combat off. She stops when the owner
  leaves the map or the dashboard says stop, and she never follows anyone
  else. Her own safety (heals, recall, idle survival) still runs. It
  needs the navigation and safety owners' review.
- **W3, distilling rules** (later, owner decision). Turn enough W1 rows
  into rules her combat and spot choice can use:
  - caster priority: which kinds the owner hits first in a mixed pack;
  - doorway and corridor stands: the features the owner fights from,
    against the room;
  - the most simultaneous attackers the owner accepts;
  - the health the owner rests to before a pull;
  - avoid-zones: cells the owner leaves alone or leaves quickly.

  They become tie-breakers next to 4.7's (F11) and inputs to the farm
  spot choice, each shadow-logged before a flag turns it on.

### 4.15 Model-made choices within safe bounds

Owner decisions, 2026-12-18: "Decides within safe bounds", then
Revision 3 ("the chat should be able to control all her decisions, even
if they violate the safe constraints"). `choices.py` (with the endpoint
client it shares with the interpreter, `local_model.py`) is off unless
the owner configures an endpoint, and then a small local model (the
gateway's `medium` group, qwen3:4b, 16k context) makes some of her
choices. **Her rules produce the allowed set; the model picks one item
in it.** Safety never yields to the model: heal, flee, recall, food,
never selling or dropping a worn or protected item, never fighting past
her limits, and every existing refusal are her rules', before and after
any choice, and no model answer outside the allowed set is taken.

**The choices routed**, each with its call site, where its allowed set
comes from, and how its latency is handled:

| Kind | Call site | Allowed set | Latency |
| --- | --- | --- | --- |
| `examine` | `GearExaminer._routed_examine` (`equipment.py`) | the items `GearExaminer.wanted` would examine now, at most 8, worn first (her rules' pick) | waits up to 10 s; nothing is examined meanwhile, and the examiner only runs on quiet farm ticks |
| `conclusion` | `GearExaminer._ask_conclusion`, `settle_conclusions`; read by `tasks.JunkPolicy.junk` | keep (always), sell only when `sellable_junk` already sells it (bound `protected-item` when `preserve` or `should_lock` keeps it, `not-junk` otherwise), keep as an equip candidate only for gear she could wear; nothing for a worn or unpaid item. A verdict is written only where it changes her rules: a keep of identified junk spares it from the `sell_identified_junk` branch alone, never from `sell_tags`, `tags`, patterns or an operator's sale; an override's sell sells an item she would keep | asked when the examine answer is read, settled up to 120 s later; it only matters at her next sale, so her rules hold until it lands (a prefetch) |
| `gear` | `FarmTask._routed_gear` in `maintain_inventory` (`tasks.py`) | the clear upgrades of the slot family of her rules' best upgrade (`GearScorer.beats`, the same filters as before); `tried`, `unidentified`, `cursed`, `school-switch` and `not-upgrade` items are bound | waits up to 15 s; nothing is worn meanwhile |
| `farm` | `routed_farm_choice` (`navigation.py`) from `FarmCircuitTask._upgrade_progression` and autoplay's `analyzer_farm_selection` | `_analyzer_farm_choice`'s equals of its pick: same objective, safe approach and spot, passing the encounter verdict, no recent failure, comparable by measure (`travel`), at most 6; none on the cure-funding farm, the encounter fallback or while depleted | never waited for: asked when the choice is made and applied while she is still on her way (before `_farm_started_at`), never mid-fight or mid-loot; once she farms a comparable circuit her rules keep it and the choice without it is asked ahead (`prefetch`); a model's pick stays hers for the same spots, and an owner's pick holds while she farms that circuit, after a one-shot is used up, until she leaves it or the override's expiry passes, whichever comes first, then her rules' choice applies; while it holds, the spot is read from the current ranking (the held copy if it dropped out) (`farm_choice_pick`) |
| `build` | `FarmCircuitTask._routed_build` from `_choose_build` (`navigation.py`), `builds.choice_options` | on auto only: the builds she can field that the analyzer rated without a warning; within `HOLD_SECONDS` of a switch the others are bound `build-hold`; warned and unrated builds are bound, and the bow always is (`unfinished-build`: it only pulls); the operator's dashboard choice is never routed | she keeps the build she fields up to 30 s while asked if it is allowed, else takes her rules' pick at once |

**What the model sees** (`choices.build_request`): the kind, her level,
stats (hp, sp, Str to Pow, wc, ac, dam), fielded build and current task
(`TaskEngine.running_context`), her rules' pick, the allowed options
(ids, names and the stats her scorer used: score, required level,
effective stat lines; a spot's XP, money, danger and safety; a build's
XP and encounter safety), and the owner's active goals (`goals`, from
`client.owner_goals`: empty until the chat guidance store feeds it). It
answers `{"pick": id, "reason": text}` under a strict JSON schema whose
`pick` is an enum of the allowed ids, with no `think` field (see the
interpreter's output above), temperature 0 and 1,600 tokens (room for
qwen3's reasoning before the short answer). Measured on the owner's
gateway (2026-12-18, model `medium`, about 117 tokens/s): with
`"think": false` the answer was clean JSON in 98 tokens and 1 to 4 s but
the wrong pick (a level-120 dragon spot for a level 61 fighter); with no
`think` field it was clean JSON, the reasoning in `reasoning_content`,
645 tokens in 5.5 s, and the right pick. So the reasoning stays on and
the budget pays for it; the answer is validated again (an id outside the set
is "out-of-set", anything else "invalid").

**Off the tick loop.** `ChoiceBroker.decide` is a dictionary lookup and a
deque append under a lock. One daemon thread (`sera-choices`) sends one
request at a time (45 s timeout) from a queue of 8 (the oldest dropped
and asked again later), drops a question older than 2 minutes as stale,
and backs off from 15 s, doubling, to 10 minutes on what says the
endpoint is wrong or down (as the interpreter, `local_model.send`); in
the back-off every new decision is her rules' at once ("endpoint-down").
An answer is reused for the same decision (kind, key, options, rules'
pick) for 30 minutes. A call site's wait counts from the first time that
decision was seen: a question asked again (dropped, stale, refused, the
endpoint back) never restarts it.

**Fallback causes** (`choices.CAUSES`): `off`, `kind-off`, `pending`
(asked, applied next time), `timeout` (the call site's wait ended),
`invalid`, `out-of-set`, `refused`, `endpoint-down`, `dropped`, `stale`,
`no-answer` (reasoning took the whole token budget: no back-off, no
error, reused like an answer).

**Owner overrides** (Revision 3, `OwnerOverride`, the `OwnerOverrides`
protocol; `NoOverrides` until the chat PR's store supplies one through
`client.choices.overrides`; `OverrideStore` is a small in-memory one).
An override is explicit and scoped: a kind, a decision key or `*`, an
expiry, optionally one-shot. A one-shot pick or lift is used up only when
a call site applies a decision it changed (`ChoiceBroker.done`): a pick
equal to her rules' pick, or one the call site could not apply, leaves
it. It either picks an option id, which may be
an option her rules exclude (a bound option: the cursed boots, a refused
farm spot, a warned build, selling a protected item), or lifts a bound,
which widens the set the model picks from. A `threshold` override sets
her heal or flee line (`heal_below`, `flee_below`, clamped to 0 to 0.95)
on the task and its children each engine step while it lasts, and her
own lines return when it ends on every policy it changed, in the task
tree then or not, line by line: an ended flee override restores flee
while a live heal override keeps heal (`apply_threshold_overrides`, the
engine's record of the policies changed). A worn item
is still never sold (the server takes no worn item) and a locked one
needs its lock lifted first. Overrides relax gameplay safety only, never
ordinary-player-only, operator assist, the feedback screening or the
credentials, none of which a choice reaches. The model never sets one:
its answer has only `pick` and `reason`. Every overridden decision is
recorded as such.

**Records.** Each settled choice (kind, key, options with their bounds,
her rules' pick, the model's pick and reason, the pick and its source,
what she did, the answer's latency, the fallback cause, whether and by
which override it was overridden) goes to a ring of 200 in memory and,
with an endpoint, to the `choices` table of memory.sqlite3 (5,000 rows a
character, the oldest dropped), written only by the choices thread; a
memory that cannot be written never stops the answers. The same outcome
of the same decision is recorded once. A kind switched off is only
counted (`causes`), never recorded.

**Configuration** (off unless set):

| Flag | Environment | Default |
| --- | --- | --- |
| `--choices-url` | `ATRINIK_BOT_CHOICES_URL` | empty: off |
| `--choices-enabled` | `ATRINIK_BOT_CHOICES_ENABLED` | off; on, with no URL, uses the interpreter's URL and key file |
| `--choices-model` | `ATRINIK_BOT_CHOICES_MODEL` | `medium` |
| `--choices-key-file` | `ATRINIK_BOT_CHOICES_KEY_FILE` | none (with `--choices-enabled`, the interpreter's) |
| `--choices-kinds` | `ATRINIK_BOT_CHOICES_KINDS` | `all`; a comma list of `examine`, `conclusion`, `gear`, `farm`, `build` |

The key file follows the interpreter's rules (an owner-only regular
file, mode 0600 or 0400, one key, never logged, shown or stored; no
proxy, no redirect). A bad URL, key file or kind list leaves the choices
off with one error line.

**Dashboard.** `/api/state` has `choices` in the slow poll: `active`,
`model`, `kinds`, `queue`, `queue_limit`, `sent`, `answered`, `errors`,
`dropped`, `last_error`, `last_error_at`, `backoff_until`, `counts` (per
kind and source), `causes` (per kind and fallback cause), `overrides`
(live ones) and `recent` (the 20 newest records). The Knowledge tab shows
one line under the interpreter's. That line is the only readout for now;
the Internals tab does not show choices yet.

Interpreter hypotheses (`BotMemory.hypotheses`) are never read by a
choice.

### 4.16 Text embeddings: recall, search, dedupe and similar situations

`embeddings.py` is off unless the owner sets `--embed-url`. Then one
worker turns her text into vectors through a local OpenAI-compatible
endpoint (`POST {url}/v1/embeddings`, default model
`nomic-embed-text:v1.5`). It uses the same HTTP client as the interpreter
and the choices (`local_model.post`: no proxy, no redirect, the key only
in the `Authorization` header). Four features read the vectors, and the lead
reader asks for the names closest to a lead (`nearest`, 4.17). **Without
a URL each of them behaves exactly as it did before**: no thread starts,
nothing is sent, no request changes, and every draft is queued as before.

| Feature | What is embedded | Where it is read |
| --- | --- | --- |
| Chat memory recall | her chat turns (owner, Sera, events), active guidance, candidate and confirmed facts (never `password` facts or hypotheses) | each Sera chat turn: up to 6 related earlier notes (similarity 0.5 or more, 2,000 characters in all, at most 3 s of waiting), as a `[dashboard] Related notes` message under the untrusted-text notice, beside the rolling summary; turns already in the history and the current turn are left out |
| Lore and NPC search | authored book, scroll and journal readings (up to 4 pieces of 1,500 characters each), and dialog text from NPCs she talked to (captured live when a dialog with a title opens) | the `search_knowledge(query)` read tool (chat and MCP), and up to 3 related texts in an interpreter request and a choice request (context only: the interpreter still lists facts only from the reading itself, and a choice's pick is still an enum of the allowed ids) |
| Feedback dedupe | each report's title and evidence excerpts (never the body) | her screen (`client.screen_feedback_queue`) before it queues a draft of one of her producers; the chat's `file_feedback` result only names a match |
| Similar situations | her fights, her deaths, emergency recalls and disengages (the `decisions` ledger), and route failures (`route_events` signals `death`, `recall`, `blocked`, `crossing_failed`), from the last 60 days | the `find_similar_situations` read tool (chat and MCP) and the Internals tab; **read and inform only**: nothing that plays reads it |

**Off the tick loop.** The loop only queues work and reads results that
are ready. It calls `offer` (an NPC text), `submit` and `search_async` (a
query, awaited with a timeout), `feedback_verdicts`, `watch_situation`
and `status`. None of them waits on the endpoint or the database. The
blocking calls (`search`, `related`, `check_feedback`) refuse to run on a
loop thread. One daemon thread (`sera-embeddings`) answers queries first
(a queue of 16, the oldest dropped), then feedback checks, then a sweep
every 60 s. A query whose caller has stopped waiting (its timeout passed,
or it was cancelled) is dropped and never sent. No future is resolved
while the service's lock is held, and no future's callback takes that
lock. A sweep sends at most 256 new texts in batches of 32, with a
30 s timeout per request (10 s for a query). An endpoint error backs off
from 15 s, doubling, to 10 minutes. While it backs off, every query
answers None at once, and each feature does what it did without
embeddings.

**Storage.** Vectors live in the `embeddings` table of memory.sqlite3 as
normalised float32 blobs, one row per (character, kind, item). Each row
keeps the model, the hash of the exact text sent, and the screened text.
Each kind has a row cap: chat 3,000, guidance 500, fact 2,000, lore
3,000, npc 2,000, feedback 2,000, situation 3,000. The cap prunes another
model's rows first, then the oldest. Each sweep also deletes the rows
whose source is gone: a deleted fact, ended guidance, a withdrawn report,
or a reading or fight past what the sweep reads. Without that, stale rows
could evict current ones. NPC text has no source except the live offers,
so it is only capped. Live NPC offers that a failed sweep did not index
(an endpoint error, or her memory unavailable) are queued again. A search
is pure Python: cosine over at most 3,000 of the newest current-model rows
of the kinds asked for.

**Re-embedding** is keyed by model and content hash. A row whose model
and hash match is never sent again. Text already embedded under another
item reuses its vector. A model change re-embeds each row once. Searches
read only the current model's rows. When the endpoint refuses a batch,
its texts are tried again one at a time, once. Only a text refused on
its own is not sent again in that run.

**Privacy.** Before any text is embedded, stored or used as a query, it
is screened with her full private-term set
(`client.feedback_private_terms`: account, password, access code, host,
certificate pin, character, party and every player she has seen; read
again every 5 s). Each term becomes `<player>`, as in `controls.Screen`,
but the persona "Sera" is kept. The endpoint key is screened too. Any run
of 32 or more key-like characters with 4 digits and 4 letters becomes
`<secret>`, unless a map path of the world graph holds exactly that run
(until 2026-12-24 nearly half of the situation texts said `<secret>` for their
map; they are embedded again by themselves, within the sweep's budget). A
text the screen cannot clean, or one shorter than 12 characters, is never embedded. A stored name (a book's title, an NPC's
name) is screened in the same way. When the terms cannot be read,
nothing is sent. Every hit (recall, `related` for the interpreter and the
choices, and `/api/search`) is screened again with her current terms
before it is returned, so a player seen since a text was stored still
reads `<player>`. A hit whose text no longer screens clean is left out.
Results are returned under `untrusted_game_text`.

**Feedback dedupe.** Only real public issues are matched. A `draft` or
`needs-review` report of one of her producers is compared only with
issues that are still open: status `filed` or `filed-unlabelled`, with
an issue URL. The issue must be in the same repository, be of the same
kind, and come from another producer. Queued items (`approved`,
`checking`, `filing`), other drafts, and fixed or closed issues are
never matched. A producer is told apart by its producer key
(`feedback.producer_key`, a hash of kind, repo and claim, stored as
`feedback_items.producer`); subjects are not read for this. Each
producer fixes its own claim. The owner chat's claim is the owner's
message. So two reports of one producer are never compared: their
subjects (a sign, a door, a region) already tell them apart exactly,
and their templated titles look alike. A report without a producer key
(one stored before this) is never compared.

At similarity 0.92 or more, the draft is **held**. It stays a draft, and
its `error` says `held: near-duplicate of feedback #N (issue URL,
similarity S, model)`. The Internals tab lists the 20 newest holds.
Holding is reversible. Each screen pass checks the match again, and once
it is no longer an open filed issue (closed, fixed, or no longer filed)
the draft is judged afresh. When nothing open matches, it is queued as
usual and its note is cleared. A repeat of a held report is another
occurrence of the same draft, which stays held while the match is open.
It is never absorbed into a terminal status. The exact fingerprint
dedupe is unchanged and runs first. A draft with no verdict yet waits
for its check (at most 600 s) and is then queued. A down endpoint never
holds a draft.

The owner's own chat reports are never held. `file_feedback` waits up
to 5 s for the check. On a match it tells the model `near_duplicate_of`,
the similarity and a note ("this looks like report #N"), so the reply
can say so, and the report is filed anyway.

**Dashboard.** `/api/state` has `embeddings` in the slow poll: `active`,
`model`, `queue`, `checks`, `offers`, `sent`, `embedded`, `reused`,
`searches`, `withheld`, `dropped`, `errors`, `duplicates` (holds),
`last_error`,
`backoff_until`, `last_sweep_at`, `counts` (current and stale rows per
kind), `caps`, `threshold` and `skips` (the holds). It never shows the
URL or the key. The Internals tab shows that status and the situations
most like her current one. Her current situation is the map, the
creatures in view and her task, never her health or target, so the
lookup is not repeated on every change of those. It is looked up again
when it changes, or every 5 minutes, and never awaited. `GET /api/search?scope=
knowledge|situations&query=...&limit=...` is a read route: on the controls
socket, it is in `controls.ROUTES`.

**Configuration** (off unless set):

| Flag | Environment | Default |
| --- | --- | --- |
| `--embed-url` | `ATRINIK_BOT_EMBED_URL` | empty: off |
| `--embed-model` | `ATRINIK_BOT_EMBED_MODEL` | `nomic-embed-text:v1.5` |
| `--embed-key-file` | `ATRINIK_BOT_EMBED_KEY_FILE` | none |

The key file follows the interpreter's rules: an owner-only regular file
(mode 0600 or 0400), at most 4 KiB, holding one key that is never logged,
shown or stored. A bad URL or key file leaves embeddings off and logs one
error line. With an `nomic-embed` model, documents are sent with the
`search_document: ` prefix and queries with `search_query: `; other
models get the text as it is.

**Known risks, to tune with real data.** The thresholds (0.92 for a
near-duplicate, 0.5 for recall, 0.3 for related texts) are untuned
guesses, not tested against the real model. Too low a near-duplicate
threshold holds a real, separate report while an unrelated issue stays
open. Too high a one makes the dedupe do nothing. Situation texts are templated, so the map dominates
their similarity. NPC dialogue is captured only from the dialogs she
opens while embeddings are on.

### 4.17 World knowledge, leads and curiosity

Owner request, 2026-12-20: she should learn the world from what NPCs say,
from books, signs, paintings and item descriptions, with the local models
helping her understand it and make more varied choices. Owner decisions in
the question UI the same day: capture all four kinds; "Moderate" model
time (about one medium call a minute for new text, plus a daily large
digest); "Short errands" (when idle, safe and within her level; her rules
overrule); "Short detours" (up to about 15 squares off her way).

**What she measured before.** In two days of her journal: hundreds of
lore books read but only a handful kept as observations; NPC recall held
a few NPCs' dialogue; no signs; paintings never looked at; and about 190
gear examinations "got no answer". That last one was a bug: the server
runs buffered commands only while her speed allows, and a cleared command
buffer drops a queued examine. `equipment.GearExaminer` now counts no
attempt when she cleared the buffer after sending, and keeps listening
for a late answer (`LATE_WINDOW`) instead of re-examining at once.

**The store (`knowledge.py`, memory table `knowledge`).** One row per
source and text: NPC dialogue (`npc:{map}:{name}`), books (authored ones,
and the generated bestiary-style books; signed and player-written books
are dropped), signs and magic mouths (from the attributed observation),
paintings (`C_PAINTING`, only once deciphered), item stories from her
examinations, and what she saw on maps she explored (`sight`, `looking.py`;
the lead reader skips it, since nobody said it). Each row keeps the map and square, first and last seen, a
seen count and a hash of the text, so the same text again only raises
the count. Text is cleaned as her recorder does (her name becomes
`{activator.name}`, text naming another player is dropped) and screened
with her private terms (`<player>`). Each kind is capped (`CAPS`; the
oldest by last seen go first). The store is private: the feedback filer
and its producers never read it (a test checks), and it reaches only her
dashboard, `/api/knowledge` (`world`, `world_counts`, `leads`), the
embeddings' lore recall and Sera's chat and MCP `get_knowledge`.

**What belongs to a place (owner request, 2026-12-22: "the books she
reads or items she learns about in books or even examines in her inventory
often have no ties to the actual map she found them in").** Every row
stores the map she was on, but that says where a thing belongs only when
the thing stands there. `knowledge.placed` decides it:

| Source | Belongs to |
| --- | --- |
| NPCs, signs, magic mouths, doors, gates, levers, server lines about a map | The map she met them on |
| A key or special drop | The one map the content places it on (on the ground, in a container or on a creature), wherever she examined it (`AuthoredContent.item_home`): a key, a quest's item, or an item under a name of the map's own |
| Books, scrolls, paintings | Nothing |
| Any other item: looted, bought, carried; under an archetype's name, on several maps, in a treasure list or in a shop's stock | Nothing (when unsure, no tie) |
| A lead or a fact | Where the text or reading it came from belongs; nothing once that is no longer kept |

The rule runs when rows are read, never when they are written, so it also
covers what she learned before it, and nothing stored changes. A row then
has `map` (where it belongs, or empty) and, when she was somewhere else,
`read_on` (map, x, y: where she was). `/api/knowledge`, and so Sera's chat
and MCP `get_knowledge`, and `/api/search` answer this way. The stored map
never took part in what recall finds: a vector is made from a text's name
and words only. But each hit named that map, so a book looked like
knowledge about the library it was read in.

**Leads (`leads.py`, memory table `knowledge_leads`).** A `sera-leads`
thread reads each new knowledge row once with the interpreter's endpoint,
model and key, at most one call a minute, and asks for a summary and up to
three leads: a place, a quest or an item worth having. The model only picks
the subject; the lead's detail is the text's own sentence about it (or an
artifact's listed properties), so a lead cannot promise what the text does
not say. Dropped are subjects that are not in the text, whole sentences,
prices, pronouns and "this place", a subject the text says nothing more
about, and artifacts that raise nothing. Lists of creatures or spells, and
the lines of shops and paid services, get a summary and no lead. A new
prompt version reads every text again, and a usable answer replaces that
text's older leads, except those she already took up; leads of a text no
longer stored stay. (Until prompt `l1`, 2026-12-22, there was
also an "NPC's need" kind: live, nearly every one was a shop's payment line
or a greeting.) The request carries a strict JSON schema
and no thinking field (the gateway's rule), at most 6,000 input
characters and `local_model.BACKGROUND_MAX_TOKENS` (12,288) output
tokens at temperature 0.6, within the medium group's 16k context. After
each request the next waits at least twice as long as it took, and the
combat lesson reader, which shares the node, waits as long too
(`local_model.BackgroundGate`: one background request at a time). Until 2026-12-24
a daily digest of the newest knowledge was kept too (kind `digest`); her
diary (4.18) replaced it and still shows the old ones. Errors back off (15 s doubling to 10 minutes); a
text refused three times is marked read. The thread never touches the
tick loop, so no model call blocks movement or combat. Without
`--interpreter-url` there are no leads.
It uses the existing keys, so it needs no new gateway key.

**What a lead means.** A text seldom names a place as the game does. First a
rule reads the subject (`curiosity.Places.name_in`): it may hold one known
name with a title or where it lies ("Mira the weaver", "Fern, Moss Island",
"a letter for Mira"). A name that is only part of another thing ("Fern sewer
system"), beside the place ("north of Fern") or shared by several people or
places apart is refused. What stays `unresolved` the lead reader asks about
once, when no text waits: embeddings (4.16) give the 5 names closest to the
subject and its sentence, among the maps and NPCs that can be walked to from
where she read it, and the model picks one or "none" under a strict JSON
schema. A small model picks too eagerly, so the pick counts only when the
lead's own words hold the name (`leads.holds_name`): a person's first or last
name, or every word of a place's. The result is kept with the lead (`read_as`;
empty for none) and the dashboard shows it. The lead is then open again, and
its errand passes every check below. Without embeddings or the lead reader
only the rule runs. A replay of her 126 unresolved leads on 2026-12-24: the
rule read 11, all right; the model 14, one wrong; 101 ended as none, most of
them things, tasks and phrases, about 17 of them arguably a place she knows.

**Curiosity (`curiosity.py`).** At the safe point between pulls where
owner hints may run, between tasks, and where a town trip of her farm
circuit (a bank, a shop, a smith) just ended before she walks back, at
most one short outing every ten minutes (`--no-curiosity`,
`ATRINIK_BOT_CURIOSITY=0`, turns it off):

- look at a painting she carries (her combat and target stay, and an
  attack does not end the look);
- walk to an NPC on her map within 15 squares whom she has not talked to
  for a week, say hello and follow at most four topic links, then close
  the dialog. Only an NPC whose authored interface answers hello with a
  plain page qualifies (in the current content, 54 of the 130 NPCs with
  interfaces), and only plain pages are followed: a page with any action,
  code, check or inheritance is never asked for, so a curious talk cannot
  start a quest, take an item or move her;
- walk onto an authored sign within 15 squares that she has not read,
  and apply it where it lies: an ordinary sign is read only when applied
  (types/sign.c; stepping on reads only a walk-on one, a magic mouth).
  Until 2026-12-22 she bumped signs and counted them read, and no sign
  she bumped reached her knowledge (her sign rows were magic mouths she
  walked over, which speak on their own); a sign whose authored text
  does not come within 2 s is now a failed outing, not a read.

An outing gives up after 90 seconds and never retries a target in the
same process. `/api/knowledge` `curiosity` counts how often she looked,
found nothing new near, went, finished and failed (with the reasons).

**Errands.** A lead of kind place or quest (or an older NPC need) that names or means
one map of her world graph, one place or one NPC with an interface, may
become one walk there, at most one an hour, under the owner hints' trip
rules and only to a map whose difficulty is at most her level. A town or a
region is many maps with one name: a proper name (written with a capital)
names them together when the ways between them join them all, and she walks
to the one she would enter it by: the first her walk reaches over ground she
can stand on, by the gates she can open and the voyages offered to her
(`navigation.way_into`, on the planner worker, so the look goes on a moment
later; when that one is above her level the lead waits). The same answer
gives the maps the walk would cross, from where she is and from her savebed
when a ready rod may take her there first, and those are checked for recent
deaths and lost fights. Counted in map changes alone, as before 2026-12-25,
the way to an island town led to a map of nothing but water, 18 times in a
day and a half. Maps apart that share a name
("Caverns") are different places, so the lead stays unresolved. "Greyton"
also finds "The City of Greyton" (a leading "The", "City of", "Town of" or
"Village of" may differ). A lead for a place she stands in is visited, and
so is every other open one that names it when an errand arrives. Each lead
is tried once (status `errand`, then `visited` or `failed`; `unresolved`
when it names nothing she can walk to; the first look after a start reads
those again, since a newer version or content may know the place). When no
way an optional trip may take leads there from where she is, nor from her
savebed by a ready rod of word of recall (`recall_first_walk`), the lead stays
open (`lead-errand-later`) and is looked at again after six hours. When the
recall was chosen but never took her home (a threat stayed near her, or the
spell failed) and she is still on the map she started from, the errand goes
again after five minutes at the earliest, up to three times in a row. Leads
that failed for want of a way in earlier versions are opened again at a start.
Any of her safety rules ends the walk as it ends any other, and so do ten
minutes (`ERRAND_WALK_SECONDS`).

**Exploring on her own (`reading.ExploreTask`; owner decision,
2026-12-22).** Between farming stretches autoplay picks a map she has not
seen, near her strength, and up to two unseen neighbours
([AUTOPLAY.md](AUTOPLAY.md)). She goes there with or without something to
read, and reads and talks by the reading trips' rules below.

**Reading trips (`reading.py`; owner request, 2026-12-21, "Send her to
town to read some NPCs. There's also libraries ...").** Her outings read
little, so the owner can send her to read: `/api/task` `reading_trip`
with a destination, one of `reading.READING_SPOTS` (four towns, six
libraries; MCP's `get_routes` lists them for
`task_reading_trip`, and she can be asked in the Sera chat) or any authored map path. A map above her level is
refused. On each of the destination's maps she talks to every NPC whose
interface answers hello with a plain page and whom she has not talked to
this week (curiosity's talk: plain pages only, so no quest, item, money
or move), applies every unread authored sign where it lies, and reads every library
bookcase she can stand on. A library bookcase is a container whose
authored inventory holds a `random_read` treasure (arch/treasures.trs),
so the server fills it with random books (readable.c: the message file,
a bestiary, an artifact or a spell path) when the map loads
(`AuthoredContent.libraries`). She stands on it, opens it, and applies
each book inside where it lies: types/book.c reads a book in an open
container on her square, so she takes nothing. A book above her literacy
("beyond your comprehension") is counted, not read; her literacy is low,
so the town libraries' books suit her best. The pages and books land in
`knowledge` as any she meets (the client keeps every dialog page and
every authored or server-written book), and each new row wakes the lead
reader. Her safety policy runs between stops, every walk defends, heals
and flees as any walk, an attack where she stands ends that stop and
three end the trip; a trip ends after 45 minutes and a stop after 150 s.
Each walk to the next map goes home first by a ready rod of word of
recall when the walk from her savebed is the shorter or the only one
(`navigation.recall_first_walk`, as a farm circuit's town trip): live,
v1.197.0, trips posted while she farmed a deep underground city map ended
in seconds with no walking route out. A trip that reached none of its
maps fails with the reason (kept up to 240 characters, so the part after
a long map path stays), so no caller reads it as done.
A stop's walk may take her off its map and back (`reading.MAP_LEAVES`,
3 times; a fourth ends that stop): live, 2026-12-22, she reached
Brynknot's south map on its top row, in a pocket joined to the rest of it
only through the map above, and every stop there failed at its first
step. Her own outings still end when she leaves her map.
The trip ends with a summary (talks, pages, signs, bookcases, books by
outcome, new knowledge rows by kind, what it skipped and why), in her
actions and in `last_task.summary`, and then, unless the request says
`return_after: false`, the engine restarts the task she had before
(`TaskEngine._follow_up`, from the dashboard request that started it, or
autoplay to its level); never after the owner's Stop or a new task.

**Choices budget.** Medium answers often spent the whole 1,600-token
budget on reasoning (about 1,240 "no answer" lines in two days), so
`choices.MAX_TOKENS` is 3,072.

**Live after v1.190.0 (2026-12-21).** In the first 38 minutes every lead
and combat lesson request ran to its 3,072-token limit and gave no answer.
The gateway's `medium` is qwen3:4b in its thinking-only form: its
template always opens a reasoning block, so no request field turns the
reasoning off, and it reasons long. A probe with a made-up two-sentence
sign and the leads prompt reasoned about 5,800 tokens (57 s) at
temperature 0.6 and answered; at temperature 0 it was still reasoning at
6,000. So the background readers (leads, `danger.LessonReader`) ask for
12,288 tokens at 0.6, wait up to 240 s, send one request at a time
between them, and space requests by twice their length. Choices keep 3,072 within their 45 s wait, so most
still get no answer: a model without the long reasoning is the fix
there, a gateway decision. In the same window she read no book because
she looted none (her lore reading counts grew by 8 in two days), talked
to no NPC and read one sign: the farm-only curiosity checks found only a
painting, hence the outing after town trips.

### 4.18 Her journal

Owner request, 2026-12-23: summaries of all she knows, "a journal of a
specific city/dungeon", "a big picture of each whole island and how she sees
it, how she sees NPCs (good or bad or evil etc) and monsters", and one of the
whole world, kept up to date by the local models.

**The pages (`journals.py`, memory table `journals`).** One for each person
whose words fill a page, each creature on maps she fought on, each place with
enough texts or fights, each region, each island and the world. A few dialogue
windows have a title of their own instead of a speaker's name; the content
says which (`AuthoredContent.window_titles`), and their text goes to the page
of the place, as a scene; her diary and thoughts tell it as something that
happened (`knowledge.told`). A town whose
region has its name is one page. Each belongs to the one around it, and a
page is written from her own notes on it plus the summaries of the pages
under it: the pages grow from the bottom up and each request stays small.

| Page | Written from | Written by | At most every | How she sees it |
| --- | --- | --- | --- | --- |
| Person | what they said to her | the chat's large model | 3 h | fond, trust, admire, amused, pity, indifferent, wary, dislike |
| Creature | her fights where it lives, her deaths and lessons | a rule, no model | 3 h | easy, tough, deadly |
| Place or region she only fought in | her fights there | a rule, no model | 3 h | safe, mixed, risky |
| Other place, region | texts, leads, fights, deaths, the pages under it | the chat's large model | 3 h | safe, mixed, risky, deadly, unsure |
| Island, world | the same | the chat's large model | 8 h | the same |

A page is written again only when its notes changed (a hash of them is kept;
fight counts are rounded and texts are listed by when she first read them, so
one more fight or hearing the same words again changes nothing). A page whose
subject is gone for an hour is dropped. New pages come before rewrites. The
`sera-journals` thread sends one request at a time, 60 s apart. It needs no flag, endpoint or key
of its own and is off without the interpreter. Without a chat model the
interpreter's writes every page, through the background readers' gate, and
there is no diary.

**What she thinks of it** (owner request, 2026-12-24: "I really especially
want to see what she thinks of the game, the NPCs in the world, etc"). A page
a model writes also has an `opinion`: one to three frank sentences, apart from
the facts. The model may take any side, for reasons her notes hold. It is
shown her earlier opinion and asked to keep to it unless the notes changed
her mind. When her view does change, the earlier view and opinion are kept
with the page (the last five), so the page can say what she felt before. The
large model writes about people too: the small one had no opinions to give.

**Her diary (`diary.py`, memory table `diary`).** Pages are rewritten in
place, so nothing in them looks new. The diary is dated and only grows (the
newest 2,000 entries are kept). The same thread and model write it.

| Entry | Written from | How often |
| --- | --- | --- |
| A day | what she did, trips, deaths, stalls (activity.py), whom she spoke to and what she read since the last entry | every 6 h, after 20 minutes of play |
| What she thinks of the game: what she enjoys, what she would change, a score out of ten | the same for up to 7 days, her opinions of people and places, her last view | every 24 h, after 2 hours of play |

`diary.py` turns her records into plain lines, without paths, coordinates and
the router's words. An entry that could not be written is tried again after
an hour. Nothing that decides what she does reads it.

**What keeps them true.** The prompt allows only the notes. A sentence that
names something the notes do not (a capitalised word other than its first) is
dropped, and an
answer with too little left is no page. Where all she has is numbers (a
creature, a place she only fought in) no model writes: in trials on her real
memory both gave them moods, sounds and fights no note held. For the same
reason no page may have more words than its notes. The small one also drew wrong sums from many
notes ("no victory is possible" of a forest where she wins most fights), so
the large model writes, and the notes say in words how her fights went. A wrong claim made of known
names can still pass: the pages are her opinion, shown as such. A diary entry
passes the same check, and a sentence with a figure the notes do not have is
dropped too.

**Who reads them.** The dashboard's Mind page ("Her diary",
"People she has met", "Her journal"; docs/DASHBOARD.md), `/api/journals`, and Sera's chat and MCP `get_journal`.
Nothing that decides what she does, and nothing on the feedback path.

**Her thoughts (`thoughts.py`, memory table `thoughts`).** A line or two on what
just happened (owner request, 2026-12-24). A rule takes the weightiest event of
the last 20 minutes: a death, a narrow escape, a new level or a quest trip
that worked, a trip that failed or an errand that went wrong, someone she met,
then a book. An errand went wrong only when 15 minutes pass without it, so that
thought comes 15 to 35 minutes after: most are done from home minutes later, and
her diary leaves out one done within an hour. Signs, ordinary errands and walks
that went well get none, and nothing is told twice in a day.
There is at most one thought every 10 minutes. The interpreter's small model
gets that one note and says how she feels about it; the same checks drop a
name or a figure the note does not have. Given all notes of the last hour and
her earlier thoughts, it spun theories from its own words in a trial on her
records; with one note alone it did not. It runs wherever the interpreter does,
needs no key of its own, and shares the background readers' gate. The Mind page
shows the newest above her diary, and Sera's chat gets the last three.

### 4.19 Her pictures

Owner request, 2026-12-24: "could we use the image generation capabilities we
now have for anything at all in her mind?"

**What is drawn (`pictures.py`, memory table `pictures`).** A portrait of each
person and a view of each region and island she has an opinion of, and a moment
of each day entry in her diary of the last 24 hours. Each once. The large
model first says in one or two sentences what she pictures, from her own page;
the names of her pages are taken out of it, since an image model writes them into the picture.
Then an image model draws those words in one fixed style: a medieval world,
medieval clothes, one person alone in a portrait, and she herself always looks like her character in the game
(`HERSELF`). When these words change (`RECIPE`), every page and the last day's
entry are described and drawn once more, those without a picture first. The old
picture is shown until then. The files (PNG, 0600)
lie in `pictures/` beside the memory; of diary pictures the newest 400 stay,
and a page's picture goes with its page.

**It is her imagination.** The dashboard says so beside the pictures. Nothing
that decides what she does, and no feedback, reads the words or the files.

**It asks little.** The descriptions share the chat's one place on the large
model and give way to the chat. Up to 12 are gathered, then drawn one after
another; the next batch comes 2 hours later. An endpoint that is busy
(503, 429) ends the batch, which goes on 10 minutes later. Any other failure
shows in the model calls, waits an hour, and puts that subject behind the
others. A picture refused three times is left.

| Option | Environment | Default |
|---|---|---|
| `--pictures-url` | `ATRINIK_BOT_PICTURES_URL` | empty: off |
| `--pictures-model` | `ATRINIK_BOT_PICTURES_MODEL` | `flux2-klein-4b` |
| `--pictures-key-file` | `ATRINIK_BOT_PICTURES_KEY_FILE` | none |

It needs `--chat-url` and her journal. The endpoint must answer
`POST {URL}/v1/images/generations` with a PNG as `b64_json`. Use a local one:
the words come from her private journal.

## 5. Concrete examples from the content

All from the content maps (see "How the evidence was gathered").

### 5.1 Default lock texts and doors no key opens

152 authored locked doors and gates carry a `slaying`. 107 use the
archetype's default text: 72 "You need a special key to open this door."
and 35 "You need a special key to open this gate." 30 have the `no_entry`
lock id, which no key opens. 21 of those 30 also use the default "find a
key" text, so they are inside the 107: 86 default-text locks have a key
somewhere, and 21 promise a key that does not exist (`false-promise`,
4.9). The other 9 `no_entry` locks say what they are: "The prison cell is
locked." (`world_3_59`, three), "The Casino is currently closed."
(`world_10_45` (4,18)), "LandShare Industries is currently not open."
(`world_10_44` (2,23)), "The door appears to be blocked by something..."
(two, Underground City), "The entry way is locked." and "The door is
locked." Those are probably decoration, and her verdict would be
`suspected-unopenable`, not feedback, unless the owner wants "currently
closed" doors flagged (open question 6).

### 5.2 A door whose key exists nowhere, with a typo

`/shattered_islands/world_4_58` (Aris) (19,12), `celestial_door_bar1`,
`slaying bar_key_aris`, text "You need a the key to open this door." No map,
archetype, artifact, interface or script mentions `bar_key_aris`. Verdict
`no-source`, plus a typo. One `bug` draft for `atrinik/content`. (34 other
locks have no key source either, but most are bank, vault and staff doors,
or force-based doors that markers open, so "no source" alone is not a bug;
only the text decides.)

### 5.3 A misleading colour

`/shattered_islands/world_5_57_-2` (13,14) is a magic mouth: "The yellow
force field is preventing you from reaching the well bucket..." It has
`last_sp 1`, so only a player without the key sees it. The square (14,14)
holds `forcefield_yellow_0`, named "yellow force field", and a checker for
the **orange** stone giant key, which is what opens it. In the Old Outpost
the colours agree: `old_outpost_a_0203` (22,10) says "The orange force
field prevents you from reaching the door. [i]Xuhrexal, the stone
giant[/i] is engraved on the door.", and Xuhrexal (level 26) carries the
orange stone giant key on the same map. A player told "yellow", and shown a
yellow field, looks for a yellow key that does not exist. Verdict
`misleading`, a `hint` draft for content. The fix could be the field's arch
(an orange one) rather than the text. COMBAT.md already names the well as
needing the orange key, so the playtester knows; a human player would not.

### 5.4 Clear hints, for contrast and for facts

- `old_outpost_a_0203` (22,10) and (22,15): colour plus the holder's name
  engraved on the door. `key-holder` facts: Xuhrexal, Ksha'sha (the troll,
  on `old_outpost_a_0202`). Verdict `clear` once she opens one.
- Asteria's gate room `world_5_44_-1`: gates say "You need Asteria Dungeon
  Key 1/2/3". Key 1 is carried by Warden Argoth (level 20) on the same map
  (19,17), whose dialogue begins "I don't suppose you've come about the
  key. Sorry, I can't give that to you..." and turns him hostile after six
  insults (`interfaces/strakewood_island/asteria/warden_argoth.xml`). Key 2
  drops from the level-30 "stair guardian golem" on `world_6_44_-1`. Facts:
  `npc-key` (Argoth), `key-name` (three keys).
- The drow intelligence report (`world_1_49_-3`, on a desk) explains the
  same system from the other side: three layers of locked doors, "each guard
  in Asteria possesses the first of these keys", and keys that teleport back
  unless exchanged at an "exchange point". It also says the gates open only
  for "an, as yet, unknown password". Facts: a `quest-gate` hint and a
  `password` fact with no value, which is itself a clarity signal. It is a
  world book: she reads it only if it already shows "(read)" (4.6).

### 5.5 A lever that must never be pulled

`/shattered_islands/berri_lur/temple_loki/tol_0101` (11,8): a
`handle_lever` named "Altar of Loki", text "You appear to have company...".
Its connection 23 drives 8 spawn points at (17,4), (17,6), (17,13),
(17,15), (21,4), (21,6), (21,13) and (21,15), each holding a "living dead
girl" of level 93 to 95. The twin lever at (11,10) drives two firewalls.
Both are refused by 4.4.1 before she touches them; watching after a pull
would come too late.

Other levers carry a lock: 28 levers and switches have a `slaying`, 19 of
them Asteria's "big lever"s (`slaying asteria_walls_gate`). Without the
key they answer "The big lever is locked." (`handle.c:45-48`), with no hint
of what unlocks them. Their connections drive gates, so they pass 4.4.1.

### 5.6 A book with a useful fact

`underground_city_2_3_-2`, "note: Day 6 - 7" on a corpse (level 10, so
Literacy 3 can read it from Int 4, where 3 + 12 − 5 = 10; Int 11 matters
only for its experience): "a ---ic bul--- was needed. It must
be cast northwest from a special location. We have marked the spot with a
fake torch" and "STAY OFF THE BRIDGE, IT IS A TRAP". The map has pedestals
that react to `race bullet` at (7,2) and (7,4), and one green wall torch
among ordinary ones at (23,2). Facts: `direction` (magic bullet,
northwest, from a marked torch), `trap-warning` (the bridge). She knows
magic bullet. Whether the green torch is the marked spot was not verified.
The note is a world book on a map-placed corpse, so the shared-book rule in
4.6 applies.

The blood-stained letter on `old_outpost_a_0202` ("He is guarded by magic
doors. We will never find the keys...") gives a weaker `quest-gate` hint for
King Rhun's vault, which COMBAT.md lists as the unfinished second crystal
upgrade.

### 5.7 A confusing item stat

Her own `silk cape +2` (section 2): capes have no base AC, so "+2" adds only
lighter weight and shop value, and the examine text shows no stats. Her
`forged silksteel ball and chain +2` examines as `(wc+1)(ac+2)(block+2)
(absorb+5%)` and gives AC 4, WC 3, block 4 and absorb 7%. Both become one
`clarity` draft for `atrinik/classic`, with the measured before/after doll
stats as evidence once `measure_gear` has run.

## 6. Phased plan

Each phase is one small pull request that can ship alone, with tests, and
changes no behaviour unless it says so. Idle survival is
[PR #97](https://github.com/atrinik/playtester/pull/97) and is not
redesigned here; it should merge before any feature below is judged on her
live behaviour.

**F1. `feat(memory)`: an observation ledger.** The `observations` table,
the ingestion filter and attribution (4.3.1) for bumps, applies, walk-ons,
interfaces, inventory book packets and examines, caps, and a read-only
Knowledge tab with a CSP, with the existing inline styles converted to
CSSOM (4.10.5).
*Accept:* a recorded stream yields the expected attributed rows; chat,
player-link lines, signed books, unmatched unsigned books, renamed items and
`/who` player lines are never stored; every existing panel (vitals, skills,
task trace, messages) renders unchanged under the CSP; her
name is replaced in dialogue; book packets parse into title and body; an
unattributed fact line deduplicates; a full table evicts the oldest
unreferenced rows; no behaviour change.

*F1 as built* (`observations.py`, `memory.py`, the Knowledge tab). Where
the code and the server differ from the text above, the code follows the
server:

- Magic mouths use the key `mouth:/map:x,y` (the prefix the `locks` table
  in 4.2 already uses), and the row's `x`, `y` are where she stood; the key
  carries the source's square.
- Players in view are told from creatures by the MAP2 name colour: the
  server colours players white, green (her party) or red (PvP), and
  creatures by level (`request.c`), so a white name, or a green or red name
  that no authored object carries, is a player. MAP2 has no player flag.
- **Only what matches authored content exactly is kept.** Review showed
  that each looser rule let other players' text through, so F1 is
  narrower than 4.3.1:
  - Sign, door, magic-mouth and custom lever text must equal the authored
    message of an object on or next to her square; timing only labels
    such a match `timing`. The timing window alone never attributes a
    line: the server sends unrelated lines in it that name players
    without a link ("%s starved to death.", "%s says: ..." from NPC talk
    and `Object.Say`, "%s casts ... on you", guard shouts).
  - Fixed phrasings ("You open the %s with the %s.", "The %s is opened
    for you.", "The %s is locked.", "The %s won't budge.", "You turn the
    %s.", "Nothing is written on it.", "You are unable to decipher the
    strange symbols.") are kept only when an authored door or gate of that
    name stands at or next to her bump's target, or an authored lever of
    that name (or a sign) under her apply. Each consumes the one bump or
    ground apply of its kind in the window; with two in the window
    nothing is kept. Lines ending "and start reading." or "and find it
    empty." (`book.c`, whose book name a player sets) are never a door's,
    and the key named in "You open the %s with the %s." must be an
    authored name too.
  - Books are kept only when the body's hash is authored text, under the
    authored title from the index (the name of the map or archetype book
    carrying that message; empty for the book message file's texts),
    never the received title, which a player can set on an unsigned copy.
    The stored text is the normalized form that matched, so the received
    spacing (a possible side channel) is not kept.
  - An examine is kept only when the shown name, less count, item race,
    material, "+N" and parenthesised states, is an authored object or
    archetype name (or plural); the row and its first line use that
    authored name. A player-titled book or a guild-ranked container is
    dropped (`unauthored-item`). Examines of books are never kept
    (`book-examine`): a player can name a book anything, an authored name
    included (`book_edit.c`), and books are captured from their packets.
    Without the index, examines are dropped as `examine-unverified`.
  - **Dialogue pages are not kept in F1.** NPC scripts build pages from
    player data (post-office senders, auction sellers, guild ranks,
    jailed players), and no word-level check separates it from authored
    text. Dialogue capture moves to F13.
- The authored-text index holds the messages of maps, archetypes, artifacts
  and the book message file (`arch/messages`), authored book titles,
  object and archetype names and plurals, and material names
  (`arch/materials`). The server's other generated books (bestiary,
  artifact and spell path texts, `readable.c`) are not indexed, so they are
  dropped as unmatched, like player-edited books. The index is scanned once
  when `web` or `autoplay` starts (about 2 s); without it only
  unattributed fact lines are kept.
- "Characters she has seen" are chat senders, `/who` names and players in
  view since the process started; they are kept only in memory, so the set
  starts empty after a restart.
- Until F2's parsers exist, the only unattributed fact lines are the
  no-magic refusals "Something blocks your spellcasting." and "Something
  blocks your spell." The variant naming her item ("...the magic of your
  %s") is not kept, because a player-renamed item could carry its name.
- An examine is kept only when every line after "That is ..." is one of
  the forms `types/player.c` `examine` sends, an item's story is authored
  text, and its closing blank line arrives within 1.5 s. Any other line
  inside it drops the whole answer, as do "You name it ...", "... soulbound
  to NAME." and a signed book, because these name a player. Answers pair
  with her examines oldest first.
- Book packets answer only her own apply, so they need no timing window.
  The quest journal is not stored (`quests.parse_quest_book` reads it).
- "Oldest" for eviction means least recently seen (`last_at`); rows cited
  by `facts.observation_id` or `locks.hint_observation_id` are kept once
  those tables exist.
- The CSP adds `base-uri 'none'` to the policy in 4.10.5.

**F2. `feat(knowledge)`: deterministic fact parsers and persistent tile
facts.** The `facts` table and the parsers in 4.3.2. Tile facts persist
PR #97's `spell_blocked_here` signal behind `persist_tile_facts`, default
off (shadow: the fact is written and shown, #97 alone decides).
*Depends on* PR #97 (open at `a1f408a`).
*Accept:* every section 5 text gives its expected facts; the section 2
message stream produces one `no_magic` fact; with the flag on, a reconnect
a day later casts nothing on that square; no LLM dependency.

*F2 as built* (`facts.py`, `memory.py`, `tasks.spell_blocked_here`, the
Knowledge tab):

- `facts` has the columns of 4.2 plus `detail`, the sentence a fact came
  from (at most 300 characters of the stored observation's text, or the
  fixed refusal), so the dashboard can show why without the whole book. A
  unique index on (server, account, character, kind, subject, value) makes
  a repeat an upsert: the higher confidence wins, `candidate` can become
  `confirmed` but never the reverse, and the first observation stays the
  source. Only tile facts get an `expires_at` (below).
- Subjects are the observation's `source_key` for text facts, the folded
  creature name for `weakness` and `immunity`, and `tile:/map:x,y` or, for
  a whole map, `map:/map` for tile facts. `generic-lock` values are
  `special-key` (the archetype defaults), `unnamed-key` (5.2's "a the
  key") and `locked` ("The prison cell is locked.", "The big lever is
  locked."); `unopenable` values are `from-this-side` (0.6), `closed` and
  `blocked` (0.4, the 5.1 decoration doors). A `password` with no value is
  stored with an empty value.
- Parsers run on each observation as it is stored; a repeat stores facts
  again only when an older parser set (or none) read it, so rows F1 kept before
  this phase gain facts the next time she sees them;
  there is no bulk backfill. They read only kept observations, so dialogue
  (`npc-key`, F13) and the journal (`quest-part`, not stored) have no input
  yet; both are tested on fixtures. Lock parsers read door, gate, lever,
  sign and magic-mouth text; `quest-gate` reads books, scrolls, dialogue
  and the journal; system lines and examines give no text facts.
- `key-holder` reads only the engraved form (`[i]Name, the creature[/i] is
  engraved ...`): free prose such as "each guard in Asteria possesses the
  first of these keys" named places as holders. `weakness` and `immunity`
  need a creature name the authored index knows (so "its wearer" is no
  subject) and give nothing without the index; no authored text states one
  today, since the bestiary books are generated and not indexed.
- Tile facts come from `spell_blocked_here`'s attribution, not from the
  observation row: system lines are deduplicated per map, so a second
  no-magic square on the same map adds no observation. A refusal is kept
  only when her recent cast explains it and it certainly belongs to that
  cast: no step was sent after a map update last moved her before the
  cast (a step and a cast in one server tick move her first; a map update
  that does not change her square, sent when monsters move, does not
  count), and for a square
  she still stood on the square she cast from as the line arrived, for a
  map she was still on the cast's map. Otherwise nothing is kept. (#97's
  one-hour mark keeps its own attribution, unchanged: a heal cast just
  before an exit, then a potion on a no-magic map, still marks the first
  map for that hour, but never makes a fact.) A path walk (`S_MOVE_PATH`)
  counts as one step: a cast later in the same walk, after a map update,
  is taken as certain. Each fact cites the stored observation of the same
  line when there is one; the variant naming her item ("...the magic of
  your %s") is not stored (F1), so its fact cites none and keeps no
  detail. The countermagic lines join F1's fact lines. Classic has no
  no-prayer refusal; "Powerful countermagic cancels all harmful magic
  here!" becomes `no_harm` at the cast square (its message does not tell
  a no-harm map from a no-harm square) and changes nothing.
- Tile facts expire 7 days after the last refusal confirmed them
  (`expires_at`), and carry the locked content revision in a new `inputs`
  column (`content:<revision>`); a fact from another revision is ignored
  until a refusal confirms it again under the new one. A repeat refusal is
  written at most once an hour; a failed write waits a minute.
- **The flag only reorders healing.** This narrows the acceptance above:
  `spell_blocked_here` answers exactly as before this phase, flag or not,
  so a remembered fact never stops a cast by itself, and never the
  emergency recall. With `--persist-tile-facts` (or
  `ATRINIK_BOT_PERSIST_TILE_FACTS=1`), `SafetyPolicy._known_heal` puts a
  non-magical heal (a potion) before a spell, scroll, rod or wand on a
  remembered square or map. A reconnect a day later with a potion casts
  nothing there; with no other heal she casts, at any health, because a
  refused cast costs nothing (`cast_spell` refuses before spending mana)
  and a stale fact must not leave her without healing. Off, healing is
  unchanged and a `tile-fact-no-magic-shadow` decision records once a
  square a process where she would have put another heal first.
- **Nothing refutes a tile fact.** A cast the server drops without a word
  (her action timer, `check_skill_to_fire`, an unready device) or refuses
  for another reason first (a broken wand, a scroll she cannot read) looks
  like one that worked, so silence proves nothing. A fact is refreshed
  only by another no-magic refusal attributed to its square or map, and
  otherwise lapses 7 days after the last one, or at once when the content
  revision changes. With the flag on, a stale fact can therefore make her
  drink potions instead of casting on that square for up to 7 days; the
  flag is off by default.
- Tile-fact decisions save the decision ledger with a 0.25 s timeout and
  never raise.
- An observation records the parser set that last read it
  (`observations.facts_version`, added to F1's table where missing, a
  column another process added at the same moment being no error). Facts
  are parsed before the observation is written and stored with it in one
  transaction, inside a savepoint: a fact that fails to store loses that
  observation's facts (read again on its next sighting), never the
  observation. Eviction runs after the facts are stored, so a new row is
  cited before it could be evicted. A repeat the same parser set read
  stores no facts again.
- Facts are capped at 20,000 a character, candidates first, least recently
  updated first; `facts_total{kind,status}` counts new facts.

**F3. `feat(inventory)`: effective item stats and an Equipment panel.** The
"+N" model (4.8.1), examining carried gear once, `EffectiveStats`, the
panel, and shadow logging of old and new gear scores. No scoring change.
*Accept:* table tests for each archetype family in 4.8.1; the live
inventory in section 2 shows the cape's "+2" as no AC.

*F3 as built* (`equipment.py`, the Equipment tab). The "+N" rules were
checked again against the Classic server (`server/src` at `f2273c85f`) and
the locked content (v1.14.0). Where the server says more than 4.8.1, the
code follows the server:

- **A light adds nothing at all**, not only nothing from its "+N": the
  light slot is skipped when her stats are summed (`living.c:1007-1009`),
  so its archetype values (a torch's `maxhp`) count for nothing. So is the
  ammunition slot: an arrow's "+N" counts only when it is fired.
- **A launcher's protections, attacks and speed do not count**, and it
  adds no hit points, mana or regeneration: those are summed for
  non-ranged items only (`living.c:578-624`, `living.c:628-635`). Its base
  AC, block and absorb, and their "+N", do count; its stats (Str and so on)
  count too.
- **A weapon's base block and absorb gain its "+N" too**: the 4.8.1 rows
  for AC, block and absorb apply to every worn item, and many weapons have
  them (the falchion has block 5 and absorb 7).
- **The examine text's speed cap already includes the "+N"**: the treasure
  code stores the raised cap on the item (`treasure.c:846-847`), so only an
  unexamined armour's archetype cap would need the 4.8.1 factor; the panel
  shows the cap from examine and from the archetype as is.
- **Not modelled:** a shield gives nothing while a two-handed weapon or
  launcher is wielded (`living.c:997-1005`); the panel values the shield
  on its own. The protections of several items combine with diminishing
  returns (`living.c:596-606`); the panel shows each item's own value,
  scaled by its condition. A "(speed+N)" item's speed is not counted. An
  unexamined body armour's speed cap is its archetype's, without the
  "+N" factor (`treasure.c:846-847`). A ring's, amulet's or trinket's
  "+N" is never shown, so it is taken as 0, although the server adds it to
  any AC, WC, damage, block or absorb they have (`living.c:564-593`).

What was built:

- `EffectiveStats`, from the base stats of her examine (else the archetype
  her item's face and type name, when all archetypes sharing that face have
  the same base) and the "+N" in her item's name: AC, WC, damage, block and
  absorb, each arrow's WC and damage for launchers and arrows, protections
  and attacks scaled by condition (a wielded weapon's damage too), stats,
  hit points, mana and regeneration, delay, speed cap and special flags,
  with notes such as "+2 on a cape adds no AC: it has no base AC, WC,
  damage, block or absorb". The examine reader is a new, general parser
  (`parse_description`); the shop's `_apply_examine_metadata` is unchanged
  until F4.
- **Examining carried gear once** (`GearExaminer`): on a quiet farm tick
  (no threat in view or contact, the recall-wand rule), only after any
  recall-wand examine has its answer and while no mana-crystal examine
  waits, one identified, worn or carried gear item at a time, what she
  wears first; at least 2 seconds apart; it waits up to 5 seconds for the
  answer ("That is " and her item's shown name, followed only by its
  state flags and description) before the next. The recall wand and mana
  crystal examines in turn wait for a gear examine's answer, and the tick
  that settles it sends no new gear examine, so a waiting crystal or wand
  goes next. So normally only one examine is in flight. The one
  exception: the walk out of a farm, which holds until her wands are
  examined, abandons a waiting gear examine at once rather than wait for
  it. No attempt is counted, and the gear examiner then sends nothing for
  7 seconds (the 5-second answer wait and the 2-second spacing), so the
  abandoned answer, if it comes, arrives before her next gear examine is
  asked; nothing reads it, since each reader reads only lines after its own
  examine. F1's recorder may then pair that answer, if it is later than
  its 1.5-second window, with the wand's examine action instead. That is
  benign: the row's name comes from the answer's own line and only the
  item type is taken from the action, so the gear examine is kept under
  its authored name, or dropped, and the wand's own answer may go
  unrecorded. An item is examined again when its name changes (identification, a new "+N") or,
  with no answer, up to three times five minutes apart; a name that is not
  authored (most likely her own rename, which examine never shows) gets
  one try; the name is also tried without a title ("of Fire") or what
  follows its "+N", since the authored-name index holds no artifact titles.
  That leniency also lets a rename ending " of <anything>" after an
  authored name ("sword of Bob") have its three tries. A relog brings new
  tags, but no new examine: at the login the items she had at logout, told
  by name, type, face, quality and level, get their results back
  (`GearExaminer.carry_over`), and only the conclusion is asked again. Of
  several alike that did not all show the same, each is examined again, and
  so is an item that never answered. A restart of the bot or another server
  release starts afresh. Two of one name are never asked about at once: a
  late answer would count for both. Before, each
  checkpoint relog had her examine all she wears again, her spares were
  seldom reached, and the change of scale made her swap her armour back
  and forth.
  An item name longer than the protocol's 127 bytes is truncated in her
  inventory (`socket/item.c:56-70`, `ITEM_NAME_SIZE`), so its examine
  never matches and times out; an untitled ring's or amulet's stats past
  the cut are lost. Lights are not examined. An untitled ring's, amulet's or
  trinket's description is in its name, which examine does not repeat, so
  it is read from the name.
- **Shadow logging.** Every 30 seconds at most, on the same quiet tick, she
  compares, per gear family, what the current score (`gear_score` plus the
  archetype's base score, as the equip loop ranks) and the effective-stats
  score would put on, with the equip loop's margin of 15. Each change in
  where they disagree is a `gear-shadow` decision (in the decision ledger
  and the Activity tab) naming both items and both scores; "no
  divergence" when they agree again. The effective score uses the shop
  examine score's weights on the effective values (protections at 8 a
  percent) and the caster weights when she scores as a caster; F4 settles
  the weights, including recent damage taken, after the owner reviews the
  log. The comparison does not apply the equip loop's per-task rules: it
  compares launchers even when the farm never readies one
  (`allow_launchers`), and it does not skip items the loop already tried
  once (`_upgrade_attempts`). Girdles and lights are shown but not
  compared, since the loop never chooses them by score.
- **The Equipment tab** lists each gear family she carries: what she wears
  and the best identified, uncursed candidate she could wear, each with
  both scores, its effective stats and notes, the per-stat deltas, and
  where the scores disagree, with the recent shadow log. It is built from
  DOM nodes and text only, under the dashboard's CSP.
- No choice changes: `gear_score`, the equip loop and the shop buyer are as
  before.

**F4. `feat(inventory)`: score gear by effective stats.** Switch
`gear_score` to the model behind `effective_gear_scoring`, after the owner
reviews a day of shadow logs.
*Accept:* the shadow divergence list is attached to the PR; with the flag
off, choices are unchanged.

*F4 as built* (`equipment.GearScorer`; owner decision, 2026-11-26: one
style-aware scorer, no flag). It decides in the farm's equip loop
(`maintain_inventory`), shop upgrades (`BuyShopUpgradeTask._upgrade_score`,
which now stores the stock's examine base as carried gear's) and the
surplus sale (`_surplus_equipment`). Differences from the F4 text:

- **No flag.** Weights stay on the shop examine score's scale (AC 20, a
  special 50).
- **A protection is worth the damage it saves her** (`protection_need.py`;
  owner request, 2026-12-27: she wore rings and amulets against slow and
  force, which nothing used on her). After each fight her hits are added up
  by damage type, before her armour (`GameState.damage_seen`, kept in her
  memory; older fights fade over about a week of play), on top of what a
  week of her hits and the authored creatures of her levels showed
  (`PRIOR`). A percent of a protection is worth the share of the damage
  still getting through that it stops: 56 points for each percent of all her
  damage, so an armour piece as good against all four physical types keeps
  about the 8 a percent it had, one against a type nobody uses on her is
  worth nothing, and a harm counts against its piece. Reflect spells and
  reflect missiles count by the spells and missiles that flew at her (never
  a cone) and the 83% chance to turn one back; other specials stay at 50.
  A piece and the worn one it would replace are both valued with that one
  off, so the better one wins and two about as good never swap for ever. The name score, the shop's examine score and the caster margin
  use the same values, and an item's "(item power+2)" counts for nothing.
- **Style profiles** from her build (`gear_style`): caster while Wizardry
  trains, bow while an archery skill trains, melee otherwise. Melee damage
  is damage per second: damage × `LEVEL_DAMAGE` (her weapon skill's level)
  × (1 + `dam_bonus[Str]`/10) over the weapon delay, 10 points a damage per
  second. A caster values Int, Pow, mana and regeneration through
  `caster_value` and melee damage and WC at a quarter; anyone but an
  archer values arrow WC and damage at a quarter. Arrow damage is taken
  per second over the launcher's examine "(delay+N.Ns)" (1 second when not
  known) plus a plain arrow's delay.
- **Context terms**, valued against her worn set without what the item
  would replace: Str, Dex and Con at the `living.c` tables (`dam_bonus`,
  `wc_bonus` and `speed_bonus`, `hp_bonus` on her base hit points), plus 5
  a point toward the next step; speed recomputed with the server formula
  (`living.c:1051-1096`), so a `(speed+N)` item (now parsed) and the armour
  speed cap count by her real gain, 600 points per 1.0 speed (owner
  decision, 2026-11-26: +0.1 speed is worth +3 AC, 3 × 20 / 0.1) and half
  as much again with no working recall (`working_recall` follows a change
  only once it has held for 2 minutes); and, above half her weight limit,
  the speed an item's weight would cost her (ramping in to the real
  encumbrance at 65%). That weight is charged only where the decision
  changes what she carries (`weight_for`): the shop charges the stock (a
  purchase adds it), the surplus sale an unworn spare (selling sheds it),
  and the equip loop nothing (a swap keeps both carried).
- **A ring** is valued against her worn set without the ring it would
  replace: itself when worn, the weakest worn ring when both slots are
  full (ties to the lower tag, as the equip loop takes off), none when one
  is free. The shop's baseline for a free ring slot is her best carried
  spare ring, else 0.
- **The shield** gives nothing, speed cap included, while a two-handed
  weapon or launcher (the server's `CS_FLAG_WEAPON_2H`, `ITEM_WEAPON_2H`)
  is wielded, as the server skips it (`living.c` "No bonuses from the
  shield"); a two-handed candidate is charged the worn shield's worth
  apart from speed, and credited the speed cap it lifts.
- **Ordering:** the equip loop and the panel order a gear family on the
  effective scale only when every carried item of it has examine data,
  else on the fallback for the whole family (`GearScorer.order`), as
  `compare` compares.
- **The surplus sale** sells a spare only when it loses under every style
  she can field: her current build's, melee, caster once she knows a
  spell, bow once an archery skill is above level 1.
- **Examine data only.** The effective scale needs examine data (or a
  ring's, amulet's or trinket's description in its name); archetype values
  are context only. When either side of a comparison lacks it, both fall
  back to the name score, with the caster displacement margin; on the
  effective scale that margin is the item's condition-scaled protections.
  The shop asks for more on the fallback: its stock was just examined and
  what she wears often was not, so the stock must also win on the stats
  known for both, an archetype's included (`GearScorer.known_value`).
- **Signed values and free slots.** A value may be negative (a low speed
  cap can cost more than the armour gives), so two capped armours still
  rank. A free slot (an empty one, or the second ring slot) takes any item
  that is not a net loss, and always armour that is a net gain apart from
  speed, so a speed cap never leaves a body slot empty.
- **The shop reads only its stock's answer line** ("That is " and its
  name, on the game channel), as GearExaminer does, and stores it even with
  no stats. Arrows are paced by the launcher's "(delay+N.Ns)" (a real 0
  when it shows 0.0) plus a plain arrow's 7 ticks (bow.c).
- **Girdles** are an equipment type with the belt slot. Before, the equip
  loop gave every girdle -1, so the forged meteoric steel belt (AC +1,
  +3.2% to the four physical protections over her soft leather girdle)
  stayed in her pack.
- The shadow log and the Equipment tab now compare the old name score with
  `GearScorer`'s choice.

**F5. `feat(feedback)`: the draft queue.** `feedback_items`, fingerprints,
the evidence builder and template, excerpt quoting, redaction, the
Feedback tab (read-only drafts) and the CLI's `list` and `show`, and the
first producers: "+N with no effect", the book experience formula and
typos. No network at all.
*Accept:* drafts are deduplicated across restarts; redaction and quoting
tests pass (4.13); a test proves no socket is opened; nothing is filed.

*F5 as built* (`feedback.py`, `feedback_producers.py`, `memory.py`, the
Feedback tab, `atrinik-playtester feedback list|show`). Where the code
differs from the text above:

- **Storage.** `feedback_items` has the columns of 4.2 plus `subject` (for
  filters and the CLI), `days`, `occurrence_keys_json`, `dates_json`,
  `withheld`, `updated_at` (when its text last changed) and `screened_at`
  (when the running bot last screened it). `feedback_filings` is not created yet; F6 adds it with the
  filer. Only `draft` rows are made. At the cap of 500 drafts a new draft
  always gets in: before it is inserted, the draft with the fewest
  occurrences, then the least recently seen, is evicted (never the new one);
  other statuses are never evicted.
- **Occurrences.** A finding carries an occurrence key; a key already
  counted (the newest 200 are kept) adds nothing, so a restart, a repeated
  sighting or the login sweep never inflates the count. Typos count once a
  day a source, a low-Int book once a book, "+N" once a day. `days` is the
  number of distinct UTC dates of counted occurrences, whatever order they
  arrive in. Drafts carry dates, never times of day. A draft's
  title and body are rendered again from its merged evidence on every
  occurrence (its `tried` lines, newest 10, and an aggregate's items, newest
  50, accumulate); a rejected or filed item only gains occurrences.
- **Evidence.** Prose in `evidence_json` is a list of parts: the
  playtester's own fixed wording, or `{"code": ...}` for a name or value
  from the game, always rendered as inline code; game text is only ever an
  excerpt. Server formulas go in their own "What the server source says"
  section, beside the "What the content says" of 4.10.3. "Where" names the
  locked content release (read from the lock as JSON), this playtester's
  build and the live Classic server's release, once her `/version` told it
  (`client.feedback_versions`; until then the locked one). Recurrence uses
  the same versions (owner decision, 2026-12-27): against the lock, an issue
  closed in the locked server release could never come back while a newer
  server ran. A
  map is named only when its path is an authored one (starting
  with "/", and not a player's unique map under `/players/`); otherwise the
  draft names none, and a typo on such a map is not drafted. No rendered
  paragraph starts with a code span (the renderer refuses one).
- **Quoting.** Besides `<!--` and `-->` (removed until none is left, so
  `<!<!---->--` cannot rebuild one), C0 and C1 control characters and
  invisible formatting characters (zero-width, bidirectional and Arabic
  letter marks, the Mongolian vowel separator, tag characters) are removed
  from everything rendered. `fingerprints_outside_code` reads fingerprint
  lines only outside fenced blocks, for F6's filer; as in CommonMark, a
  backtick "fence" whose info string holds a backtick opens none.
- **Privacy.** Excerpt lines naming another character are dropped, against
  the names she has seen in this process and every chat sender her memory
  keeps for the account (so a restart does not forget them). Then the whole
  title and body are checked against every private term: her account,
  character name, the server's host, the password, the invite code, the
  certificate pin, the configured and the joined party names, the operator
  character (added wherever the dashboard server is built) and those names.
  Names are compared after NFKC folding, with game markup and invisible
  characters removed. A draft containing one is not stored, and only its
  fingerprint is logged; an existing item of that fingerprint is marked
  `withheld`, and the finding is tried again on its next sighting. A term
  that is a common word ("the", "door") is warned about once, since it
  withholds nearly every draft. Player names are never persisted for this:
  the set is what the process saw plus the chat log. The chat
  senders are read once a login and extended by each new sender. Other
  players present are recorded only as a count of those in view.
- **Screening on read.** A name can be learned after a draft was stored, and
  items past draft are never re-rendered, so every reader checks every
  field it shows or files (title, body, subject, labels, type and, for F6,
  the filing error) against the current private terms (`feedback.screen`):
  the dashboard on each request (it flags failures `withheld` in her
  memory), the CLI with the terms it knows, and F6's filer. A withheld item
  is shown with a placeholder title and no text, and is never to be filed.
  **Withholding is sticky:** the term set can shrink (names seen in a
  process are forgotten at a restart, the party changes, the chat senders
  read are the newest 5,000), so no later render or read releases it; only
  an explicit owner action, in F6, may.
- **Readers without her full terms.** A render by the running bot (which
  passes its full terms) and each dashboard read set `screened_at`. The CLI,
  and any other reader without the bot's full term set, shows an item's
  text only when it is not withheld and `screened_at >= updated_at`;
  otherwise it prints metadata and "(not yet screened by the running
  bot)".
- **"+N with no effect"** reads her own carried items: an identified item
  whose name shows "+N" counts when its effective stats come from her
  examine (an artifact can give a cape the AC its archetype lacks) and
  F3's note says the "+N" adds nothing; a light counts without an examine,
  since it adds nothing at all. A shop's item counts only once it is in her
  inventory (unpaid, after she picks it up). The family is the authored archetype name (or the
  generic family), never the shown name, which a player could have set.
  One aggregate draft, subject `presentation:plus-n-no-effect`, rather than
  one per `item-family:`. It runs on the gear examiner's quiet tick, at
  most every 30 seconds, and writes only when the set of qualifying items
  changes in a process or a day passes.
- **Book experience** is drafted when an authored book observation is
  stored while her Int is 10 or lower. Whether the server still owed her
  the book's experience (an unread copy) is not visible to the client; the
  draft states the formula, her Int and Literacy, and the factor, and
  quotes no book text.
- **Typos** read only `authored` door, gate, lever, sign and magic-mouth
  observations, one draft a source (`subject` is its `source_key`, such as
  `door:/map:x,y`). The slips are a fixed list: a repeated small word ("the
  the"), two articles ("a the") and about thirty common misspellings
  ("recieve"). Slips are looked for only in the lines that may be quoted.
  Each new observation is read as it is stored, and the newest 1,000 of each
  kind once a login.
- **Labels and types** were proposals until open question 3 was answered
  (2026-11-19, see F6): typos `bug`, `maps`; the book formula `bug`,
  `component: server`, type `Bug`; "+N" `enhancement`, `component: server`.
- **The Feedback tab** shows each draft's body as the plain Markdown text
  that would be filed, in a `pre` built with `textContent`, not rendered;
  there is no approval key and no POST route yet. The CLI needs
  `--character` and opens the database read-only (`mode=ro`): it creates,
  migrates and changes nothing, and says so when the queue's table is
  missing or of another version. It cannot flag items withheld; it hides
  them in its output.
- **Not built in F5:** the `feedback_items` gauge of 4.12, drafting from
  shop items she has not picked up, and the other producers of 4.11.5.

**F6. `feat(feedback)`: owner approval and GitHub filing.** CLI
`approve|reject|edit` (approval is CLI-only, owner decision 2026-11-19), the
separate filer unit and command, App key and installation-token handling,
post-approval dedup and `needs-review`, labels (with the `playtester` label)
and types with read-back, rate limits, dry run, comments for balance
targets and audit rows.
*Accept:* with no App key, approval leaves the item approved with a Markdown
copy; mocked GitHub tests for success, duplicate, labels dropped, 403 with
`Retry-After` and the hourly cap; the game process never reads the App key
or a token (a test serializes all of its state and searches for the key's
path, the JWT and the token); the dashboard has no feedback write route;
the filer screens every item against the private terms before filing and
refuses withheld and unscreened items.

*F6 as built* (`feedback_filer.py`, `cli.py`, `feedback.py`, `memory.py`,
`client.py`, the Feedback tab). Where the code differs from the text above:

- **Deciding.** `feedback approve ITEM [--file-anyway]`, `feedback reject
  ITEM [--duplicate ISSUE_URL]` and `feedback edit ITEM [--title]
  [--body-file FILE|-] [--labels a,b] [--type Bug|Feature|Task|default]
  [--repo] [--target new-issue|ISSUE_URL]`. Each changes one row in one
  statement, only while it is in the status and has the text it was read
  with (a concurrent change by the bot or the filer wins, and the command
  says so). Approve and edit need an item that is not withheld and that the
  running bot screened since it last changed (`feedback.readable`), and
  that passes the CLI's own screen (the configured terms and every chat
  sender); a failing item is withheld. Reject also works on a withheld
  item. Items can be decided from `draft`, `approved`, `needs-review`,
  `failed` and `snoozed`, and since automatic filing (below) a `filed`,
  `filed-unlabelled` or `fixed` item can still be rejected (without
  `--duplicate`), which stops its updates and leaves GitHub as it is.
  Approving is optional since then and `--file-anyway` does nothing.
  Approval prints the Markdown copy (`feedback show --markdown` prints it
  again).
- **Edit** cleans the new text (comment markers and invisible characters
  removed; one line and 256 characters for a title; at most ten labels
  counting the `playtester` label the filer adds),
  keeps the fingerprint footer outside any code block (adding it when the
  body lacks it, refusing a body that shows another fingerprint or leaves a
  code block open), and without `--body-file` renders the body again from
  its evidence (or keeps an earlier edited body). It is screened before it
  is stored; then the item is a `draft` again with `edited` set, needs a
  new screen by the running bot, which then queues it again, and later
  occurrences only raise its counts (its text is the owner's). A `comment:`
  target must be an issue of the item's own repository. A filed item cannot
  be edited.
- **The running bot screens the queue** every 60 s in every mode (and the
  dashboard on each read, as in F5): every approved item, every item the
  filer is checking or filing, and every open item whose text changed
  since its last screen (an edit); since automatic filing, every draft,
  `needs-review` and `failed` item and every filed issue with an update to
  send, too. Only text unchanged since it was read
  is marked screened, and as of the read, not of the write. The same pass counts `filed-unlabelled`,
  `needs-review` and `failed` items for the dashboard's alerts, so a live
  poll never reads the database for them (the dashboard shows only the
  `filed-unlabelled` and `failed` alerts since automatic filing).
- **The filer** (`atrinik-playtester feedback file [--app-id ID]
  [--app-key-file PATH] [--dry-run] [--limit N]`) takes an exclusive lock
  beside the database, resets an item a crashed run left in `checking` to
  `approved`, marks one left in `filing` `filed-unlabelled` (or `filed`,
  for a comment) when its audit shows the create succeeded, and `failed`
  otherwise (GitHub may have created it), then files approved items, oldest approval first, at most `--limit`
  (5) a run. It files an item only when it is not withheld, the running bot
  screened it since its last change *and* since its approval, and it passes
  the filer's own screen with the terms the filer knows (her account,
  character, server, party, operator character and certificate pin from its
  configuration, and every chat sender in her memory; names she saw only in
  a process are known only to that process, which is why the bot's screen
  after approval is required). A failing item is withheld and skipped.
  These conditions are checked again in the same statement that claims the
  item (`approved` to `checking`) and again for `checking` to `filing`,
  with the text unchanged, and the filer files exactly the row it claimed,
  read again after the claim: an item withheld or edited after the run
  began is never filed. An item that already has an issue URL from an
  earlier run went to `needs-review` (match `earlier-run`); since automatic
  filing it is `filed-unlabelled` with that issue, as after a crash. Any
  unexpected error fails the item with
  only its error type ("internal error (ValueError)"), never leaving it in
  `checking` or `filing`. A SIGTERM ends the run through the same cleanup,
  and one during the cleanup waits until the token is revoked and the key
  forgotten.
  The commands refuse to run as anyone but the database file's owner, and
  the lock file is opened without following links, mode 0600.
- **The credential.** The key is read from `--app-key-file` or the unit's
  systemd credential `$CREDENTIALS_DIRECTORY/feedback-app.pem`; the file
  must be owned by the filer's user or root with no group or other access.
  The JWT is RS256 (`iat` a minute back, 9 minutes valid, `iss` the App ID)
  and is signed with the `cryptography` package, which the locked `aioquic`
  dependency already requires and the QUIC transport already imports: no
  new dependency. It is used only to look up the repository's installation
  and mint a token limited to that one repository with `issues: write`;
  the token is revoked (`DELETE /installation/token`) when the run ends.
  Neither the key, its path, the JWT nor a token is printed, logged, stored
  or put in an error: GitHub's error messages are cleaned of the request's
  credential and of anything shaped like a JWT or token before they are
  shortened and stored, and transport errors keep only their type. The key
  file must be a regular file. Requests go only to `https://api.github.com`
  and never follow a redirect (urllib would resend the `Authorization`
  header to the new location); a 3xx is a failure. The App ID (not secret) comes from `--app-id` or
  `ATRINIK_PLAYTESTER_FEEDBACK_APP_ID`.
- **Remote dedup** searches `repo:R is:issue "pt-…"` (since automatic
  filing too; adoption checks that an issue is open) and, for a new issue,
  `repo:R is:issue in:title "TERM"`, where the term is the subject's map
  path (`door:/map:x,y` gives `/map`) or its name (`formula:book_exp_mod`
  gives `book_exp_mod`). A result counts when its fingerprint is outside a
  code block, or its title contains the term; pull requests and URLs
  outside the repository are ignored. For a `comment:` target the issue's
  comments are read instead. Candidates are stored as URLs and the match
  kind only.
- **Labels and types.** The filer sends the item's labels plus
  `playtester`, only those that exist in the repository (read once a run),
  and the item's type, or by kind `Bug` for `bug`, `Feature` for `qol`,
  `Task` otherwise. Typos are now type `Bug` and "+N" `Feature`. A label
  missing from the repository or from the issue read back, or a missing
  type, makes the item `filed-unlabelled` with the missing names in its
  error; it is not retried. A comment carries no labels or type.
- **Rate limits** are computed from `feedback_filings` (which has a
  `retry_at` column): at most 5 issues or comments created in an hour and
  20 in a day, at least 60 s after the last create attempt (the filer
  waits), and no request while any row's `retry_at` is ahead (except
  revoking the run's token). A 429, or a 403 with `Retry-After`, an
  exhausted quota or a "rate limit" message (GitHub's secondary limits),
  waits the longer of `Retry-After` and 10 minutes doubled for each
  throttle since the last successful create (at most a day); the item goes
  back to `approved`. A response from the `core` quota
  (`x-ratelimit-resource`) with `x-ratelimit-remaining` under 50 stops the
  run until GitHub's reset (an issue just created is still read back); the
  search quota (30 a minute) does not count against that floor. Any other
  non-2xx answer marks the item `failed`.
- **Dry run.** Without a key (or with `--dry-run`) nothing is sent and no
  audit row is written: approved items stay approved and their Markdown
  copies (repository, labels, type, title, body) are printed, with the
  issues due an update.
- **Not built in F6:** snoozing, and releasing a withheld item (it can only
  be rejected; the finding is drafted again if its fingerprint is ever
  free). The `feedback_items` gauge of 4.12 is still not built.

*Automatic filing* (owner decision, 2026-12-11; `client.py`, `memory.py`,
`feedback.py`, `feedback_filer.py`, `feedback_producers.py`, `cli.py`, the
Feedback tab). The owner dropped approval and review: the playtester files
every item and keeps its issues up to date. Her four choices:

1. **Updates** edit the issue's body in place, at most once a day an issue
   (an edit notifies nobody). If a person edited the issue's title or body
   since she last wrote it, her updated report is posted as a comment
   instead.
2. **Closed issues.** Closed as completed: when the problem recurs in a
   newer version of the relevant component than the one in the issue as
   she last wrote it, a new issue is filed that links the old one. Closed
   any other way: never touched again (counts only, locally).
3. **Look-alikes.** An open issue carrying her fingerprint outside code is
   adopted and updated instead of filed again. A title match that is not
   hers is linked from her own new issue ("Possibly related:"). Nothing
   waits on a person: `needs-review` is no longer produced.
4. **Strict-route friction** is one aggregate issue listing every map and
   errand, and the per-map drafts of before are merged into it.

As built:

- **Queueing.** The bot's 60 s screen pass reads every draft,
  `needs-review` and `failed` item (and the filer's work first), screens
  and marks them as before, then moves each clean draft or `needs-review`
  item, and each `failed` item whose `decided_at` is a day old, to
  `approved` with `decided_at` the pass's read time and `decided_via =
  auto` (`BotMemory.queue_feedback`): one statement an item, only while it
  has the status, the text (`updated_at`) the pass screened, is not
  withheld and is screened since its text changed. The filer's existing
  rule (screened since queued) holds at once. A withheld item stays a
  draft.
- **Text follows occurrences.** A new occurrence renders the text again
  for `draft`, `approved`, `needs-review`, `failed`, `filed` and
  `filed-unlabelled` new issues the owner did not edit; an item being
  checked or filed, a comment target, an edited, rejected, duplicate or
  closed item only counts. A render that produces the same title, body,
  labels and type keeps `updated_at` (and so sends no update).
- **The relevant version** is the draft's `versions` evidence for the
  repository: content for `atrinik/content`, the Classic server for
  `atrinik/classic`, the playtester's build for `atrinik/playtester`,
  compared by the first `v?MAJOR.MINOR.PATCH` in each; when either side
  has none, it is not newer. An issue closed as completed makes the item
  `fixed` with `fixed_version` the version the filer last sent (or, when
  none was recorded, the one in the item's current text). An
  occurrence in a newer version starts the item over as a draft
  (`previous_issue_url` the old issue; counts, dates, evidence and all
  filing state from this occurrence); anything else only counts.
- **Filing.** The fingerprint is searched in every state; an open issue
  this App wrote showing it outside code is adopted (`filed`, with the
  version she reports, no hash and nothing counted as sent, so the next
  update is a comment); with several, the lowest number, and the others
  are related. GitHub leaves `performed_via_github_app` empty on issues an
  App opens, so an issue is the App's when its author's login is
  `SLUG[bot]`, the slug read once a run with the JWT (`GET /app`, audited
  like every request); a comment is also the App's when its
  `performed_via_github_app.id` is the filer's App ID. When `GET /app`
  fails, nothing is adopted and every fingerprint hit is related. Any
  other issue with the fingerprint (closed, a person's or another App's),
  or a title match, is related; at most 10 are kept, never the item's own
  issue or the one it came back after (which is adopted instead when it
  was reopened; the came-back line is then left out). The same rule adopts
  only this App's comment for a `comment:` target. The body
  sent is composed at send time (and is what the Markdown copy shows): the
  stored body
  with a line "It came back after URL was closed as completed." and a
  "Possibly related:" line before the footer's `---`, and the footer
  "Filed by the Atrinik playtester after owner review." replaced by
  "Filed by the Atrinik playtester, which keeps this issue up to date."
  Only issue URLs of the item's own repository are added, so the stored
  body's screen still covers it. The related issues are stored before the
  create. The filer keeps a sha256 of the issue's title and body as GitHub
  answered (what was sent when the answer has none), with line ends and
  outer white space normalized, when it sent it, the text's `updated_at`
  and the version. Issues filed before automatic filing get that record
  once, when the bot of this version first opens her memory, from the
  stored title and body (exactly what the filer of before sent).
- **Updates** run after filing in the same run, for at most 10 issues a
  run and 100 successful body edits (`PATCH`) a day, counted from the
  audit. The filer's own caps (`CapReached`) stop only what they limit:
  past the filing caps, filing stops but edits in place go on and an
  update that needs a comment stays due; past 100 edits, an update that
  needs an edit stays due. GitHub asking to wait (a throttle, a back-off,
  the quota floor) stops the whole run. An item
  is due when it is a filed new issue not edited by the owner and not
  withheld, its text changed since it was last sent, it was last sent a
  day ago or more, the running bot screened its text since the change and
  in the last 15 minutes (the bot's pass refreshes these every minute),
  and it passes the filer's own screen. The filer reads the issue (never
  following a redirect), reads the item again right before each edit or
  comment (after the comment spacing too: a change, a withhold or a lost
  screen meanwhile waits for the next run), and then edits the title and
  body, finds it already up to date, or posts a comment that starts "This
  issue was edited since the
  playtester last wrote it, so her updated report is posted as a comment
  instead of replacing it." (a filing: the hourly and daily caps and the
  60 s spacing apply). A failed update records `update failed: …` on the
  item, keeps its status and is tried a day later; the next successful one
  clears it. Before an edit the filer stores both the issue's hash and the
  hash of the text it sends ("old,new"), in the same conditional write
  that checks the item; either counts as hers until the edit's answer
  replaces them, so an edit whose answer was lost does not make the next
  update a comment. Every write expects the status read, so a concurrent
  reject wins. An item recovered after a crash counts as sent, with the hash of
  what was sent (its text cannot change while it is being filed). One
  adopted from an earlier run's URL counts as sent with its current text
  and keeps its stored candidates (the body never links its own issue),
  but has no hash, so its next update is a comment that starts "The
  playtester cannot tell whether this issue still shows her last report,
  so her updated report is posted as a comment instead of replacing it."
- **The strict-route aggregate** has the subject
  `routing:strict-unroutable`, the same claim, an item per map and errand
  (key `MAP|ERRAND`, with the last day and up to five maps she was refused
  from that day, newest last; never a player's own map) and a tried line
  per day, errand and map (occurrence key `DAY|ERRAND|MAP`). Each screen
  pass first merges
  any per-map draft (subject `routing:strict-unroutable:/…`, status
  `draft`, `approved`, `needs-review` or `failed`): each of its tried lines
  is noted again as an occurrence of the aggregate at noon UTC of its day,
  then the old item is rejected with `decided_via = merged`. One whose
  lines cannot all be noted, or a withheld one, stays as it is; none is
  ever queued (`queue_feedback` refuses the subject) or filed (the filer
  refuses it); one already filed is left alone.
- **A failed filing** sets `decided_at` to the attempt, so the bot queues
  it again a day after its last attempt.
- **The CLI** shows `fixed` and `closed`, the issue it came back after,
  when its issue was last updated and the related issues. The dashboard
  drops the `needs-review` alert.

*Pattern producers* (owner choices and decisions, 2026-12-17;
`feedback_producers.py`, `client.py`, `tasks.py`, `navigation.py`,
`feedback.py`, `feedback_filer.py`). Three producers need several days of
evidence, so their counts are kept in her memory (kind
`feedback_patterns`): per pattern key, amounts per bucket `DAY@VERSION`
and the few fields a draft may show. A bucket's version is the one its
draft's repository is about (`feedback.relevant_version`: the locked
Classic server release for refusals, the locked farming analyzer for farm
balance, this playtester's build for her own bugs). Buckets older than 14
days and keys past 300, the oldest, are dropped; a malformed bucket (a date
that is no date, such as `2026-13-45`) is dropped on load and on every
prune, never raised on; the saved JSON is cut, oldest keys first, to fit
the 512 KiB that loading reads back. Every count is a record of hers; none
reads Prometheus, chat or another player. The bot saves changed counts on
its 60 s screen pass and runs the producers at most every 15 minutes
there.

- **Dating.** A draft's occurrence key and time are its newest qualifying
  day (noon UTC, never later than now), so a pattern that stopped does
  not show "last" today for two weeks, and a pass with unchanged counts
  costs nothing.
- **Fixed issues.** When a draft's issue was closed as completed (item
  `fixed`, with its `fixed_version`), only buckets of a newer version
  count towards it, so counts from before the fix never refile it; a
  pattern that recurs in a newer version files a new issue as 4.10.6
  says.
- **Silent server refusals** (`silent_refusals`, subject
  `server-silence:fire`, `clarity` for `atrinik/classic`, labels
  `enhancement`, `component: server`, type `Feature`). An older server's FIRE
  handler (`socket_command_fire`) returns with no message and no new
  action timer when no object matches, the skill check fails or her action
  timer still runs; a FIRE it takes always gets a new timer. Both readings
  she records are filed (owner decision): `timer`, a heal or cone cast
  followed by her automatic swing's action timer and no message
  (`heal-lost-to-swing`, and a `cast-dropped` cone whose answering timer
  is her swing's), worded as what she saw: it reads as dropped while her
  action timer ran, but in melee a FIRE dropped for no such spell or a
  failed skill check reads the same; and `unanswered`, a heal spell, rod or
  wand or a cone cast that no timer and no recognised text answered
  (`heal-unconfirmed` for a FIRE, `cast-dropped` with no update). A cone
  answered by another timer may be a cast refused with a word and never
  counts, nor does a potion or scroll. Nor does a FIRE the server said it
  dropped ("You are still recovering." and the like, since
  https://github.com/atrinik/classic/pull/702), or one dropped just after
  such a word, which it says once per action timer; a drop is counted only
  once a second brought no such word (`SILENT_REFUSAL_SECONDS`). A cone is
  judged by the first timer within `CAST_ACK_SECONDS` of its send, however
  late that is asked: a later swing says nothing about it. A cause is drafted once it counted
  5 or more on 3 or more days of the last 14: one aggregate draft, an item
  per cause with its total, days and the authored spell names (an item
  only as "a heal item"). It differs from `heal_unanswered`
  (`safety:heal-unanswered`, a `bug` for `atrinik/playtester`), which asks
  whether her own heal handling is right; this one asks the server to say
  when it drops a command, and its draft says so.
- **Farm balance evidence** (`farm_balance`, subject
  `balance:farm-analyzer-xp-rate`, `balance` for `atrinik/tools`, the
  analyzer's repository (owner decision), type `Task`, no labels). Each
  30-minute farm window of `FarmCircuitTask._observe_underperforming_spot`
  (time on the spot's map only; service trips and reconnects excluded)
  adds her XP, its seconds and the analyzer's predicted XP per hour for
  the build she fielded, by spot and build; a window whose build changed,
  or that began before this process, is skipped. A spot and build is an
  item once it holds 4 or more hours on 2 or more days of the last 14 and
  its measured rate is below 50% or above 200% of the time-weighted
  prediction; the item names the spot, build, both rates, hours, windows,
  days and her level range, and "Where" names the locked analyzer release.
  It is evidence, not a request to change the game (4.10.1).
- **Her own bugs** (`self_bugs`, subject `self:<pattern>`, `bug` for
  `atrinik/playtester`). One aggregate draft per pattern, an item per
  signature (the 20 most frequent), so at most seven drafts exist: from her
  own records (`client.record_action`, `self_pattern`):
  `event-loop-stall` by its innermost three sampled frames without line
  numbers (a record cut at the watchdog's 1600 characters still parses; its
  cut last frame is dropped; a stall with no stack samples, garbage
  collection alone or a suspended process, is not counted), 10 or more,
  shown with the last one's next eight frames, the callers, without the
  search's and plan's own;
  `autoplay-farm-stall` by authored map (the last square shown), 3 or
  more; `navigation-route-failure-escape` by authored map and error
  (numbers and a player's map path generalised), 10 or more;
  `farm-zone-quarantine` by authored map and reason (the text before any
  colon), 3 or more; all on 2 or more days of the last 14. The same item
  bought (`shop-upgrade-buy`) or dropped as obsolete
  (`obsolete-food-drop`) needs 6 or more on 3 or more days (owner
  decision); it is named by its authored archetype when her face index
  knows it, else only by a signature of its folded shown name, which her
  decision ledger resolves. Maps are checked again when a draft is made,
  so a stored player map is never named. Two more since 2026-12-27 (owner
  decision): `trip-failed`, a quest step or exploring trip that came to
  nothing (`client.note_trip_failure`), by the map its walk could not reach
  and the reason without places and numbers, 3 or more on 2 or more days (a
  trip that got there, was ended by danger or was stopped by the owner's
  block never counts); and `long-stall`, by the authored map she stalled on
  and the rule, when her stalls of `activity.LONG_STALL_MINUTES` (10) or more
  there add up to 30 minutes in the 14 days, on one day or more (a `held` one
  counts from when the blows were noticed).
- **Closed ways** (`blocked_ways`, subject `map:blocked-way`, `clarity` for
  `atrinik/content`, owner decision, 2026-12-27). A trip that failed because
  someone friendly closed the only way (`navigation.FRIEND_CLOSED`) counts
  here when an authored peaceful character, seen under his name at his
  authored square, alone closes it (`NavigateTask.closing_friend`); anyone
  else may be a player, is never named, and counts as `trip-failed`. An item
  per character with 3 or more trips on 2 or more days: name, map, square,
  and where the last trip was going.
- **atrinik/tools.** `feedback.REPOS` includes it, with the analyzer
  release as its relevant version. The feedback App has access to every
  `atrinik` repository and the `playtester` label exists there (owner,
  2026-12-17). As a safety net, should GitHub answer 404 for a
  repository's installation, the filer holds each of its queued items
  (`approved` again, `error` "held: the feedback App is not installed on
  …"), which takes no filing slot and counts no failure, makes no other
  request for the repository in that run and checks again, with one
  request, on its next run; a filed issue's update waits a day the same
  way, also without a failure.
- **A draft back after a fix.** When a fixed issue's problem comes back
  (4.10.6), the new draft keeps the version it was fixed in
  (`recur_since`), so its evidence stays events of newer versions only.

**F7. `feat(exploration)`: safe lock and lever trials.** `locks`,
`interactions`, `LockTrialTask` with connection resolution (4.4.1), the
preconditions including ROUTING's probe limits and the `/who` count,
Find Traps before first trials, the watch and restore. Flag `try_locks`,
default off; shadow decisions while off. It defines the shared
`PROBES_PER_DAY` counter if ROUTING P10 has not shipped it. *Depends on*
ROUTING P3 (blocks and care) and P5 and P6 (the route tables and the
danger costs that `PROBE_MAX_DANGER_SECONDS` is measured in).
*Accept:* the 4.13 trial-safety tests; an unknown target type is refused;
trials and ROUTING probes share one 3-a-day budget; a refusal does not
stop the day's trials and, before F8, writes no `rejected` row; another
appliable object is applied only when its examine text or a hint states
that its only effect is opening or closing a gate or door, or showing
text, and an unread world book is never read for a hint; the
owner turns the flag on after a supervised session.

*F7 as built* (`lock_trials.py`, `WorldGraph.trial_sites`, the `locks` and
`interactions` tables in `memory.py`, `TaskEngine._tick_lock_trial`, the
flag `try_locks`: `--try-locks` or `ATRINIK_BOT_TRY_LOCKS=1`, off by
default). Where the code differs from 4.4:

- **Offers.** `NavigateTask` (except essential or critical trips and
  while it plans) and `FarmTask` (while nothing is on her) offer the
  objects within 3 squares on each new square. Each is decided at once.
  With the flag off, each decision is a `lock-trial-shadow` action (once a
  subject and verdict a UTC day) saying what she would try and why she
  would or would not, and nothing is sent. With it on, the first allowed
  one becomes a `LockTrialTask`, which the engine ticks instead of the
  trip or farm until it ends; a Stop, a new task or a lost connection
  drops it, and it is never resumed (one offered and not yet started is
  only dropped). An object whose trial ended, however it
  ended, is not offered again that UTC day. A failed retreat send still
  leaves the object `forbidden` and the day stopped. Her stored
  budget, lock rows and (flag on only) facts for a map are read once in
  30 s, so offers add no database read to each step. A walk that a trial
  interrupted restarts its stall and crossing timers
  (`NavigateTask._resume_after_trial`).
- **Reaching it.** An object counts as in reach only when her map has a way
  of at most 5 steps to it (for a door, to a square beside it): one behind a
  wall is not offered. She first stops the trip's walk and stands still for
  half a second. Live, on 2026-12-22, every click was aimed while steps were
  still under way, so it ended a square too far on. A click that moves her
  nowhere is sent once more, then given up.
- **What is underfoot.** The server sends no type for things on the ground,
  so the object is known by its whole name; two things of that name refuse.
  Until 2026-12-22 the trial asked for the type, so no lever or sign could
  pass. The list gets a second to arrive.
- **What it costs a trip.** Trials that tried nothing may take about 6 s a
  UTC day in all (`FRUITLESS_SECONDS`); after that none is offered that day.
  On a quest or key trip of autoplay's, and on Go here, no lever or other object that changes
  the world is offered, since its watch takes 10 s: she tries it when she
  farms or explores there. (A quest task started by itself, without
  autoplay, does not say so and still offers them.)
- **Candidates.** Doors with a lock id (`slaying`), handles, signs that
  are not magic mouths, and other root objects with a connection or an
  event script, of a type that is not a receiver or a walk-on or drop
  trigger (`lock_trials.NOT_APPLIED`). Magic mouths and checkers are never
  candidates. In the content: 152 doors, 52 levers, 239 signs and 25 other
  objects (all of them scripted, so all refused).
- **Resolution.** A lever's targets are every root object on its map with
  the same `connected` value. A lever is refused, and marked `forbidden`,
  when any target is not a gate, door, plain sign or handle, or carries an
  event script; when it has a script itself, is one-shot (`exp -1`), or
  has `path_repelled` set (its connection reaches tiled maps, which the
  map-local resolution cannot see), when a target handle is one-shot, and
  when the map has a map event object (type 127), since a map script can
  react to anything on it. All reasons are listed, targets
  first: the Altar of Loki is refused for its spawn points. A map whose
  difficulty, or a hostile monster on it, is above her level refuses
  levers and other objects without marking them, since that changes as she
  levels. Doors and signs are not refused for level: the danger
  precondition covers them, and towns' high-level guards are peaceful.
- **Preconditions.** All of 4.4.3. Danger is the learned danger
  (`route_costs.learned_model`) of her map, and of her cell and the
  object's cell, against `PROBE_MAX_DANGER_SECONDS`; unknown danger
  refuses. A hostile is "near" within 4 squares of her or of the object,
  or 6 for a ranged kind (`tasks._lone_target`'s radii), unless it is
  authored peaceful on that map. The recall source must be ready now
  (`FarmTask.emergency_recall_candidates`). Player housing is any map
  whose path or region names an apartment or house, her own included.
  Every precondition is checked again right before the bump or pull, and
  a hostile in reach or unseen contact ends the trial in every phase
  before it (`/who`, Find Traps, examine) and before a restore.
- **The shared budget** (`ProbeBudget`, her memory's `probe_budget`
  state): 3 a UTC day across trials and, once P10 lands, ROUTING's probes,
  once a subject a day, and stopped for the day by a spawn, damage
  (a trap that went off) or a map change. Signs count too, and a sign she
  has tried waits 7 days, like a settled lock. A door's refusal does not stop it.
- **Traps.** Before the first trial of a door or lever she fires Find
  Traps when she has the skill. Only "You can't detect any trap here."
  lets the trial go on. Trap signs or a spotted trap ("You spot a ...")
  mark the object `trapped` and she leaves it; that touched nothing, so the
  day goes on. No answer ends the trial without marking anything. She
  never uses Remove Traps: she cannot know the trap's level.
- **Other objects.** She examines the object and reads the stored texts
  that speak of it: a plain sign beside it (within one square), and a
  plain sign within 8 squares or a book she has read that names it. It
  is applied only when one of them says it opens or closes a gate or door,
  or shows text, and none names any other effect (summoning, traps,
  teleports, fire, guards and the like: `states_only_safe_effect`). She
  never applies or examines a book on the ground for it. Every
  precondition is checked again between the examine and the apply.
- **Watching and restoring.** For 10 s after a pull she watches for a new
  hostile within 8 squares (not a player and not authored peaceful), any
  HP loss and a map change. A door's bump is watched for damage and a map
  change until its answer, even when it opened (what an opened door shows
  behind it was not spawned by it). A spawn or damage ends the trial at
  once: she retreats first (combat off, one step away from what came onto
  a square her map knows is walkable, never a run, and her recall source
  fired by its own tag: a word of recall spell or a readied rod or wand; an
  unreadied one is readied, by one apply), then the object is `forbidden`, the day's trials stop and
  `lock-trial-retreat` is recorded. The trip or farm that offered it goes
  on with its own retreat and recall; it does not know of this fire, so
  it may send its own. Tiles changed are read on every tick on the
  lever's connected squares in view, creatures left out, so a lever that
  resets within the watch still counts and a monster crossing a gate's
  square does not. A changed tile
  makes the lever `toggled` and a candidate `lever-opens` fact. A lever
  with `exp 0` is pulled again (`restore`).
- **A lever left pulled.** When a threat is near at the end of the watch,
  the connection is lost, or another task takes over (Go here, and autoplay
  after it), she leaves the lever (`lock-trial-restore-later`) and puts it
  back once it is safe (`PendingRestore`): within 5 minutes, from at most 12
  steps away, one try a minute, at half her health or more, alone by `/who`,
  and only while its face still shows the pull. Pulling it back is watched
  for a spawn, damage or a map change like the first pull. A face as before
  the pull means it is back already (a restarted server resets it). No other
  trial is offered meanwhile. A Stop, the time running out or a face she
  cannot read ends it as `lock-trial-unrestored`. So does a spawn or damage
  at once: she never pulls a lever again that did that.
- **Facts only order candidates** (`rank_candidates(sites, facts, *,
  origin=None)`): a deterministic fact about the site weighs its
  confidence (twice when confirmed), an LLM fact (`parser` "llm/...")
  at most 0.2 of a confidence capped at 0.5, and all of a site's LLM
  facts together at most 0.1, then the nearest first. With the flag on,
  the offer reads her facts and F17's hypotheses (`BotMemory.hypotheses`,
  which `BotMemory.facts` leaves out) and passes them to this function
  alone. No fact enters the resolution, the preconditions or the
  other-object rule, and `lock_clarity.generic` skips hypotheses
  (`facts.is_hypothesis`), so an LLM fact never counts as a clear hint. F7 writes no `route_requirements` row (F8) and drafts no
  feedback.
- **Not built:** the dashboard's Knowledge tab and the `locks_known`
  gauge, `suspected-unopenable` (it needs the candidate keys she held on
  three days), and `hint_observation_id` (the hint's text is stored in a
  `hint` column instead).

**F8. `feat(navigation)`: learned unlocks into routing.** Trial outcomes
write `route_requirements` rows for `lock:` subjects, `UnlockState` gains
`learned_tiles`, and quest-gate facts are offered to P4. *Depends on*
ROUTING P2, P4 and P5, and on F7.
It also amends ROUTING.md 4.3 (`UnlockState.learned_tiles`, read by
`lock_allowed`) and 4.4 (`lock:` subjects in `route_requirements`, kept by
the loader while the tile is still locked in the current content), so the
two documents state one contract.
*Accept:* the ROUTING.md amendment is in the PR; a door opened with a key
not in `access_item_names` becomes routable for her; a rejected trial
outcome with message evidence blocks the tile until a related input
changes or 24 h pass; `inputs` holds ROUTING's state fingerprint and the
key name is only in `evidence`; a `lock:` row survives a reload; a
candidate fact alone opens nothing; no `Consumes` atom is ever satisfied by
a learned record.

**F9. `feat(feedback)`: hint and quest clarity.** The fair-chance rule and
verdicts (4.9), regional aggregation of default texts, and quest-part
clarity. *Depends on* F13 for the NPC part of the fair-chance rule.
*Accept:* fixtures for 5.1 (`false-promise`), 5.2 (`no-source`), 5.3
(`misleading`) and 5.4 (`clear`) produce those verdicts; default-text locks
aggregate to one draft per region; rejected aggregates are not redrafted.

*F9 as built* (lock part only, key doors only, `generic` only:
`lock_clarity.py`, `feedback_producers.region_hint`,
`client.note_lock_encounters`, `WorldGraph.key_doors`, `loose_keys` and
`key_carriers`; owner request, 2026-12-17, narrowed after each review of
#197). Quest-part clarity is not built. Where the code differs from 4.9:

- **One claim, a fact.** A draft says only what the game prints: these
  key doors print a default lock message ("You need a special key to open
  this door.", "The door is locked.") or none to anyone who tries them
  without their key. Its title is "Key doors in the `<region>` region
  print only a default lock message". `clear`, `misleading`,
  `unexplained`, `no-source` and `false-promise` would need a judgement
  of what a text means (the Brynknot maze door's "symbol of Brynknot"
  matches its key's description, so calling it `unexplained` was false)
  and are not built. A default sentence is one the content or server
  actually uses (facts.py `LOCKED`: the door, gate, prison cell, entry
  way or big lever "is locked", "locked tight" or "locked shut"), not any
  noun phrase.
- **Only key doors, and only where a key can likely be had.** A key door
  is a door or gate square whose own `slaying` is its lock id
  (`WorldGraph.key_doors`) and that the graph routes as locked by keys
  alone. It is a candidate when a hostile monster drops its key from a
  one-drop quest container (`WorldGraph.key_carriers`) or the key lies
  loose (`WorldGraph.loose_keys`: on the map or in unlocked containers
  only, nothing `startequip`; a key in a creature, spawn point or
  creator is not loose). When a door would be listed, its key's square
  must also reach the open world without that door's lock, every other
  lock counted open (`lock_clarity.reaches_world`: the graph's component
  search goes past 300 components; the world has about 1,440, a pocket
  behind one lock far fewer). This is a best-effort filter for the
  verdict only; **no draft claims a key can be had.** It runs off the
  event loop: once the lock index is built, planner jobs
  (`planner.submit`, on the graph's planner view, whose caches the loop
  never shares) search the candidate lock ids, one lock id a job (about
  0.3 s), one job at a time and `brief`, so an urgent trip still plans
  on the worker; the lock ids of a region with a waiting meeting go
  first. A door judged before its region's doors are answered waits
  (the region's latest meeting, one per region), and is judged once
  they are. A rebuilt index drops the answer of a job still running for
  the old one and starts none more for it; a failed job is tried again
  after 60 s, the wait doubling to an hour. The search goes from the key outward, so a key room whose only
  way out is a one-way exit still counts (noise only: nothing public
  claims a key can be had). When unsure, out of scope. **Out of scope:** checker-only squares and force fields, doors
  without a slaying (the drow gate on `world_4_67_-1` (10,15)), locks
  only a marker's force or a script opens, squares a quest or a
  type-matching checker decides, `no_entry` and `locked` doors, and keys
  only an archetype or artifact (a quest may give it), a peaceful NPC
  (Bordok's Underground City Key 2), a monster's own inventory, a
  creator (Greyton's jail key, made behind the jail door) or a
  `startequip` key ring (Incuna's bank key) holds, or that lie behind
  their own lock.
- **No spoilers.** No draft names a key, its lock id, who drops it or
  where it lies; those are used only inside the verdict. The door's own
  location and message are shown.
- **The door's message is content truth.** She never tries a locked door
  (F7), so the door's own message is taken from the content and marked
  so in every draft. No message is ever borrowed from another square.
  Signs and magic mouths stay her own readings.
- **Meeting a door.** She meets a door when she stops for 2 seconds or
  more on a walkable square of its map beside one of its squares, not
  diagonally, and nothing she carries opens it; carrying a name that is
  an alias of more than one lock id holds the door. A door is looked at
  once a UTC day at most, whether met or held by her key. Walking past is
  no meeting. The UTC days she met each door are kept in her memory
  (`memory` kind `lock_encounters`: valid `YYYY-MM-DD` days only, the
  newest 10 a door, 2,000 doors), written at most once a door a day. A
  failed read or write of her memory (the ledger, her facts and
  observations, the stored draft) is not counted, and meetings wait 60
  seconds before trying again.
- **Fair chance.** Met on 2 different UTC days, and an observation kept
  for every authored sign and magic mouth with a message within 8
  squares on the door's own map; a draft says so ("on the door's map
  within 8 squares of it"). **Gap:** signs on maps tiled to the door's
  map are not searched (`old_outpost_a_0204`'s magic mouth at (7,17) is
  7 squares from the King Rhun vault door on `old_outpost_a_0203` (1,0),
  across the seam). She never applies plain signs, so a door with one
  near stays unjudged: stricter than 4.9, on purpose. **Gap:** the NPC
  part needs F13's dialogue sweep; every draft says an NPC who names the
  key is not counted.
- **`generic`** (`lock_clarity.generic`), judged on a new day's meeting
  once the rule holds: every message of the door and every sign and
  magic mouth on or next to it is only default sentences (or there is
  none); no sign or magic mouth on the door's map within 8 squares
  states a `key-name`,
  `key-holder`, `lock-colour` or `unopenable` fact (any key, not only
  this door's); and none of her newest 1,000 `key-name` and 1,000
  `key-holder` facts names this door's key exactly or a monster that
  drops it.
- **Drafts** (`atrinik/content`, kind `hint`): one a region (map header
  `region`; the map's folder without one), subject
  `region-generic:<region>`. When she meets a door that is `generic` now,
  or one the stored item lists, the draft is rebuilt from every door of
  the region met on 2 days that is `generic` now: its items and their
  content truth (`content_items`) replace the stored ones
  (`replace_items`). Which doors it lists never depends on the keys she
  carries. At most 50 are listed and the rest counted; a door whose item
  would name a private term is left out. One occurrence a door a day.
- **When doors drop out.** With no door left there is no claim: an item
  never filed (draft, approved, needs-review, failed, no issue) is
  withdrawn: `BotMemory.withdraw_feedback` sets the status `withdrawn`
  in one statement, only while the item is still unfiled with no issue
  (a claimed one, `checking` or `filing`, stays). Nothing files, queues,
  renders or reopens a `withdrawn` item, so it is never filed empty; the
  row keeps its fingerprint and audit. Accepted limits: a create whose
  answer was lost (`failed`, no URL, a `POST /repos/...` in the audit)
  may have made an issue; it stays on GitHub as filed, since its claim
  was true when filed, and is not updated. And a withdrawn region is not
  reported again, even if another of its doors qualifies later. A filed, open
  issue (`filed`, `filed-unlabelled`) is updated to "Key doors in the
  `<region>` region: none listed qualifies now", whose text says only "No
  door from this list currently qualifies." A new item is never made
  without a door.
- **Never reopened.** An item the filer is working on, or that is fixed,
  closed, rejected, a duplicate, snoozed or withdrawn, is left alone: no rebuild, no
  occurrence, and a fixed one never starts over on a newer content
  version (the owner may fix a hint where she cannot see it: an NPC, a
  distant sign, a book). A rejected aggregate stays rejected for its
  region (4.10.2).
- **Against the locked content** (every key door met on 2 days and every
  near source read): 55 lock ids on key doors; 19 candidate doors, of
  which 4 have their key's square in a pocket behind the door
  (`underground_city_0_1_-2` (19,23), `world_6_67_-1` (5,9),
  `world_0_71_-2` (21,22), `world_3_81_-1` (23,14)); 9 `generic` doors in
  5 regional drafts, none with a plain sign near: `underground_city_a` 1
  (the Key 1 doors on `underground_city_4_4_-1` (11,5)-(12,5)),
  `old_outpost` 1 (`old_outpost_a_0203` (1,0)), `zechna_temple` 1,
  `zechna_temple_b` 2, `zechna_temple_d` 4. Asteria's key doors name
  their keys and are not `generic`. All need two days' meetings from
  when this ships.

**F10. `feat(combat)`: record fights by terrain.** Terrain features and
`fight_positions`, the Terrain panel. No behaviour change.
*Accept:* a synthetic corridor map yields `reach` 2 and `corridor`; peak
attackers match `review_failure`'s on recorded fights.

*F10 as built* (`terrain.py`, `memory.py`, `tasks.observe_fight`, the
Terrain panel on the Farming tab). Where the code and the server differ
from 4.2 and 4.7, the code follows the server:

- **Diagonal reach is settled.** The Classic server lets a monster hit
  whatever is within one square in both axes on its own level
  (`can_hit`, `server/src/types/monster.c`) with no wall check, so a
  diagonal neighbour reaches her past a wall corner. `reach` counts all
  8 neighbours; a diagonal pair of opposite squares is a `corridor`. A
  door counts as standable: monsters that open doors
  (`BEHAVIOR_OPEN_DOORS`, `types/door.c`) stand in the open doorway.
  Locked gates and static blockers do not. Walkability is the player's
  (`MapNode.walkable`), so a flying or swimming monster on water is not
  counted. Off the map counts as standable only in a direction another
  map is tiled to (`tile_path_1` to `_8` or a coordinate neighbour, by
  the side or corner the world graph puts its edge on).
- **Features** are taken in order: `corridor` (reach 2, opposite each
  other), `doorway` (a door on or next to her square, or walls on two
  opposite sides with at least 7 of the 10 squares in the two rows beyond
  one of the openings standable), `open`, `room`; `unknown` when her map
  is not in the world graph (the CLI passes it for `web` and `autoplay`).
  A dead end has reach 1 and is a `room`.
- **A fight** starts at her first combat line (a hit or miss on her, a
  block, dodge or parry, her own hit or kill; server lines only) and ends
  10 seconds after the last, when she leaves the map other than over a
  tile seam (a map tiled to the current one continues the fight), or 2
  seconds after her `death` decision: hits until then count, as in
  `review_failure`'s window, and the row ends at the death. The outcome is
  `died`, `recalled` after an `emergency-recall` decision in the fight,
  `won` when she killed something, else `retreated`; leaving the map
  follows the same rule. A fight is cut after 15 minutes.
- **Damage over time is no attacker.** A poisoning pulse ("poison hit you
  for N (M) poison damage.", `types/poisoning.c` through `attack.c`, under
  the poisoning archetype's name) and a disease symptom
  (`types/symptom.c`) name the force as the hitter, and the server names
  each symptom after its disease (`disease.c`): "flu hit you ...",
  "pneumonic plague hit you ...". Diseases and symptoms are system
  objects the client is never sent, so the names come from the locked
  content: every authored disease archetype's name and plural (type 158;
  no artifact is a disease), loaded once at start-up
  (`tasks.disease_names`), plus `poison` and the names of the poisoning
  and force objects she carries. Both sides are compared folded
  (`observations.plain`). Such a line neither starts a fight nor counts
  as an attacker or damage. A disease a map renames is not covered.
  `review_failure` is unchanged and still counts them, so a fatal fight
  with such a pulse can show more peak attackers there than in its row.
- **The feature is read** when the fight starts and again, with her
  square, when a second distinct attacker hits her within 8 seconds.
  `peak_attackers` uses `review_failure`'s own count
  (`self_improvement.peak_attackers`, now shared) over the fight's hits,
  so on a fatal fight within the review's 60-second window both agree
  (damage over time aside, above); a longer fight counts all its hits.
- **More columns than 4.2:** `x`, `y` (her square at the snapshot),
  `ranged_covered` (ranged or caster monsters in view at the snapshot
  with a wall or door on a cell an aimed bullet crosses before them:
  `tasks.cover_cells`, the same cells `bullet_ray_clear` tests, so a
  corner cell covers a diagonal neighbour), `hostiles_in_view` and `players_in_view` (the most at once),
  and `kills`. Ranged means a name marker (`RANGED_RESIDENT_MARKERS`) or
  an authored caster on the map. `ranged_attackers` is the most ranged
  monsters in view, not attackers proven by combat text, which names
  only species.
- **Privacy:** only counts are stored. Attacker names (combat text, which
  can name a player in a PvP area) stay in memory for the pack count and
  are dropped with the fight; players in view are only counted.
- **Bounds:** the engine feeds the recorder once a step, before the
  task's tick; it reads only new server lines, scans the creatures in
  view only during a fight, keeps at most 2,000 hits a fight and 16
  pending decisions, and never raises (an error forgets the fight, and
  is logged once, then counted every 10 minutes; the next step that
  works reports the count and re-arms the full log). A row waits at most 0.25 s for a locked database and is
  otherwise dropped. Rows are capped at 20,000 a character, oldest
  evicted first, checked every 100 rows; there is no time retention.
- **Rates** on the panel are summed in SQLite per feature, peak attackers
  (0, 1, 2, 3+), ranged in view and whole day of age over the last 60
  days, then weighted with the 7-day half-life at the middle of each day.
  `fight_positions_total{feature,outcome}` counts stored rows.

**F11. `feat(combat)`: terrain-aware tie-breakers.** The rules in 4.7 behind
`terrain_tactics`, after a shadow soak and the owner's approval.
*Accept:* in a synthetic map, a two-monster pack retreat picks the corridor
when separation ties; with ranged monsters in view, a covered square wins a
tie; separation still wins over terrain; with the flag off, steps are
unchanged.

**F11b. `feat(inventory)`: measure what gear really adds.** The
before/after doll measurement behind `measure_gear`, and the "examine omits
magic" producer.
*Accept:* only identified, uncursed items the gear policy chose are
measured, only with no threat in view; the ball and chain fixture yields
the measured AC 4, WC 3, block 4, absorb 7%.

**F12. `feat(knowledge)`: world books and text scrolls.** Reading map books
under the shared-book rule (only already-read ones), text scrolls, the
player-corpse ban, and holding unread inventory books until Int 11.
*Accept:* an unread world book is recorded and left; a read one is read and
put back; a spell scroll is never read; at Int 10 no inventory book is
applied or sold.

**F13. `feat(exploration)`: an NPC dialogue sweep.** Say `hello` to each
unfamiliar NPC with dialogue on maps she visits, and follow only
non-consequential links, in coordination with
[#17](https://github.com/atrinik/playtester/issues/17): never a link whose
interface action is `teleport`, `enemy`, a quest start or turn-in, a
purchase, or free text. Records pages as observations, but only pages of
an explicit allowlist of NPC scripts whose text is literal authored
strings: the index gains the hashes of those scripts' string literals
(with `{activator.name}` and other substitutions resolved to fixed forms),
and a page is kept only when it matches them exactly. F1 keeps no
dialogue, because scripts build pages from player data (4.10.4).
*Accept:* Warden Argoth's fixture records the "key" page and never follows
the insult chain (its last step sets `enemy="player"`); a teleporting link
is never followed.

**F14. `feat(feedback)`: magic-blocking savebeds.** The `qol` producer from
4.11.1, using F2's persistent facts. *Depends on* F2, F5 and PR #97.
*Accept:* the Clearhaven bed yields one draft; a non-savebed `no_magic`
square yields none.

**F15. `feat(feedback)`: path-blocking NPCs.** The producer from 4.11.4.
*Depends on* F5.
*Accept:* ten blocks by one named NPC on one square in a day yield one
draft; monsters and players yield none.

**F16. `feat(feedback)`: balance comparison reports.** The report in
4.11.3, drafted as comments on matching issues. *Depends on* F5, and on F6
for the comment target.
*Accept:* a recorded two-hour fixture per mode produces the table; fewer
than two hours of a mode says "not enough data"; at most one refresh a week.

**F17. `feat(knowledge)`: optional offline interpreter.** The
`Interpreter` interface, the no-op default, an out-of-process local-model
adapter, queueing and the dashboard indicator.
*Accept:* with no endpoint configured, nothing runs and no text leaves the
process; only authored observations and screened NPC talk are sent; LLM facts are capped at 0.5
confidence and never produce a clarity verdict, unlock or draft by
themselves.
*As built* (4.3.3, "F17 as built"): `interpreter.py`, off unless
`--interpreter-url` is set; one daemon thread, a 50-id drop-oldest queue,
one request at a time, back-off to 10 minutes; hypotheses with parser
`llm/<model>/p2`, read only by the dashboard and by F7's lock ranking
through `BotMemory.hypotheses`.

**W1. `feat(learning)`: watch the owner, passive.** The tile animation
and party vitals parsers, the recorder and `owner_observations` (4.14),
and a read-only dashboard section, behind `watch_owner`. No behaviour
change.
*Accept:* MAP2 damage and kill animations arrive as world squares on her
map; only the operator character's party vitals are kept; an owner
engagement next to an orc becomes one row with counts and the authored
kind; another player's fight, a shared fight and her own fight are never
recorded; with the flag off the recorder reads nothing; rows are capped
and expire.

*W1 as built* (`owner_watch.py`, `client.py`, `model.py`, `memory.py`,
the Farming tab's **Watching the owner** section):

- **Parsing.** Each MAP2 generation collects its tile animations and
  publishes them with the generation as `GameState.tile_animations` (at
  most 512, positions counted like `messages`), in world squares of her
  map: the view's centre is her square. A rejected or unfinished
  generation publishes none. `CMD_PARTY_UPDATE` and `CMD_PARTY_WHO`
  parse into name, health and mana. Only the operator character's entry
  is kept, as `GameState.operator_vitals`, and only while it is not her
  own name. A roster without it, `CMD_PARTY_REMOVE_MEMBER` for it, her
  leaving or joining a party or a new login clears it, and the watch
  ignores a reading older than 30 seconds. A truncated record or
  trailing bytes are a protocol error, like the other party commands.
- **Frames.** Each published MAP2 generation becomes one frame for the
  watch, taken as the client publishes it (`owner_watch.capture`, only
  behind the flag). A frame records the operator character's square,
  the monsters in view, whether another (possible) player was in view,
  whether she was fighting herself, and that generation's animations.
  "Fighting herself" means her combat mode, an active fight record, an
  animation on her own square, or one of her own contact lines in the
  last 10 seconds. The engine step scores every frame since the last
  step in order, each animation against its own frame. So a player who
  walks in, strikes and leaves between two steps still makes the
  engagement shared, and an owner who moved between generations is
  credited on the square it stood on then. If more than 256 frames
  arrive between steps, the oldest are lost. Every engagement from then
  until a frame with none is then shared, including one that began in
  the lost frames.
- **An engagement** starts at the first damage number on the operator
  character's square, damage number on a monster next to it, or kill
  marker next to it. A kill marker counts only where a monster stood
  next to the owner in that frame or the one before: a kill by position
  alone could be anyone's. The marker replaces the killing blow's damage
  number, so it also counts as a dealt hit with its value. A kill marker
  on the owner's own square is its death (`owner_died`). It ends 10 seconds after the last one, when the
  operator character leaves her view or her map's bounds (the row is
  kept), or after 15 minutes. It is dropped, never kept, when she starts
  fighting herself (her combat mode or an active fight record), when she
  changes map, or when another player was in view during it.
- **Columns:** `map`, `x`, `y`, `cell`, `feature` and `reach` (the owner's
  square at the start, `terrain.features`), `kinds_json` (up to 12
  `[kind, level band]` pairs in order of the first hit), `peak_adjacent`,
  `hits_dealt`, `damage_dealt`, `hits_taken`, `damage_taken`,
  `ranged_hits`, `stepped_after_ranged`, `hp_before` (the operator
  character's health at the step before the first contact), `hp_low`,
  `hp_after` (at the end, so 10 quiet seconds of regeneration included),
  `gap_seconds` (since the previous engagement ended, only while the
  owner stayed in view on the same map and that one was not cut at 15
  minutes, so a rest is measured), `kills`, `owner_died`, `seconds`.
  `character` is hers.
- **Bounds:** with the flag off, or without an operator character, no
  frame is taken and the step reads nothing. Otherwise each published
  generation costs one pass over the living objects in view and at most
  the 100 newest messages, and the engine scores the held frames once a
  step, after the fight recorder. It never
  raises: an error forgets the engagement and is logged once, then
  counted every 10 minutes. A row waits at most 0.25 s for a locked
  database. Rows are capped at 5,000 a character, oldest evicted first,
  and rows older than 90 days are deleted, both checked every 50 rows.
- **Dashboard:** `GET /api/owner-watch?limit=N` (up to 200) gives the
  flag, whether an operator character is configured, whether it is in
  view or engaged now, the shared engagements dropped since start, and
  the newest rows. It never includes a name. The section is built from
  DOM nodes under the dashboard's CSP.

**W2. `feat(learning)`: follow the owner at a safe distance.** 4.14's W2,
started from the dashboard, combat off. *Depends on* W1 and an owner
decision.

**W3. `feat(combat)`: rules from watching the owner.** 4.14's W3, as
tie-breakers behind their own flag after a shadow soak. *Depends on* W1,
F11 and an owner decision.

## 7. Open questions for the owner

Settled on 2026-11-18. These answers override the questions below and are
folded into the sections cited:

- **Token form (question 2).** A small GitHub App with Issues write only,
  installed on `atrinik/content`, `atrinik/classic` and `atrinik/playtester`.
  Only the separate filer process reads its key; the game process never
  does (4.10.6). The filer still reads every issue back and keeps
  `filed-unlabelled`, since dropped labels and types are unverified (section
  8).
- **Findings about the playtester itself (question 4).** Drafted like any
  other feedback and, once the owner approves them, filed to
  `atrinik/playtester` through the same queue (4.10.1).
- **Trial scope (question 8).** All of these are allowed, under 4.4.1 and
  the preconditions in 4.4.3:
  - door trials in the wild and in dungeons;
  - door trials in towns and quest maps;
  - lever trials only while she is the only player online, restoring the
    lever afterwards (4.4.3, 4.4.4).

  Other appliable objects she meets are in scope too (4.4.2, F7). Every
  4.4.1 refusal still applies. She examines the object and reads nearby
  plain signs and books (only those that 4.6 allows) before applying it.
  She applies it only when they positively state that its only effect is
  opening or closing a gate or door, or showing text; anything else stays
  shadow-only.
- **LLM (question 9).** Allowed, local only: an offline model on a lab
  host, so no game text leaves the lab. Every limit in 4.3.3 still
  applies. Decided 2026-12-18: a local OpenAI-compatible endpoint the
  owner configures, its "medium" model (a 4B model with a 16k context),
  and hypotheses may rank lock, lever and door trials (not shadow-only),
  below any deterministic fact.
- **Live character (question 10).** Overtaken by events: on 2026-11-18,
  after an owner-triggered operator assist gave her one gold coin, Sera paid
  the temple and was cured of depletion; she was not restarted. Her
  dashboard and metrics already mark her operator-assisted (the operator
  assist's own `operator-assist` alert and `operator_assisted` metric),
  which matters when these features are evaluated.

Settled on 2026-11-19, before F6:

- **Approval security (question 1).** CLI only: `atrinik-playtester
  feedback approve|reject|edit` on CT130, run as the bot's service user.
  The dashboard stays read-only for feedback: no approval key and no
  feedback POST route, so the proxy's `Origin` handling no longer matters
  for approval (4.10.5).
- **Labels and types (question 3).** A `playtester` label in
  `atrinik/content`, `atrinik/classic` and `atrinik/playtester`, created by
  hand when F6 lands (the App has no label rights and the filer never
  creates labels), and the organization's issue types `Bug`, `Feature` and
  `Task` (4.10.6).

Settled on 2026-12-11, after F6:

- **Approval (question 1, again).** None: the playtester files every item
  that passes the privacy screen and keeps its issues up to date; the owner
  can still reject or edit with the CLI ("Automatic filing" in section 6).

Questions 5, 6, 7 and 11 remain open. Each is asked before the phase that
needs it: questions 5 and 6 before F9, question 7 before F16, and question
11 before F12.

1. **Approval security** (settled 2026-11-19: CLI only). Does the lab proxy in front of
   `playtester.atrinik.orion.milkyway` authenticate, and does it forward,
   strip or rewrite `Origin`? One request answers the second part without
   changing anything: a POST to a path that does not exist, with
   `Origin: http://example.invalid`, returns 403 if `Origin` reaches the bot
   and 404 if it is stripped. The approval key (4.10.5) is needed either
   way; is the owner-only file acceptable, or should approval be CLI-only?
2. **Token form.** A fine-grained personal token, or a small GitHub App
   installed on `atrinik/content` and `atrinik/classic` with Issues write?
   Whose account files the issues? (A token without push access may get its
   labels and type dropped, 4.10.6.)
3. **Labels and types** (settled 2026-11-19: yes, both). Create a `playtester` label in all three repositories,
   and use the organization issue types (`Bug`, `Feature`, `Task`)?
4. **Findings about the playtester itself** (the starvation loop, futile
   casts): dashboard-only, or also filed to `atrinik/playtester` through the
   same approval?
5. **Default lock texts.** One aggregated draft per region, a single global
   one, or none (they are intended)? Should the 21 `false-promise` locks be
   reported separately from the 86 with a key?
6. **"Currently closed" doors** (`no_entry` locks with their own text):
   report, or treat as decoration?
7. **Balance evidence.** Comments on existing issues such as
   [atrinik/classic#628](https://github.com/atrinik/classic/issues/628),
   or a separate report artifact?
8. **Trial scope.** Lever trials need her to be the only player online. Is
   that acceptable, or should levers be left out entirely? Are door trials
   allowed in towns and quest maps?
9. **LLM.** Allowed at all? If so, local only, and on which host?
10. **Live character.** After PR #97, should Sera (66 depletion points) be
    restored or restarted before the new features are evaluated?
11. **Shared world books.** Reading an unread world book takes its one-time
    experience from the next player until the map resets. Leave unread world
    books alone (the default here), or read them when she is the only player
    online?

## 8. Known uncertainties

- Monster diagonal attacks past wall corners: checked for F10. The
  server's `can_hit` has no wall test, so they happen and `reach` counts
  all 8 neighbours. Whether a monster's *path* can get to a diagonal
  square past a corner was not checked; her fights confirm it.
- Whether the client sees the contents of her closed key ring was not
  verified (ROUTING section 7). Key trials rely on the server searching
  containers (`key.c:52-62`), which it does.
- Attribution by timing assumes the server answers a bump or apply in the
  same or next tick; heavy lag could misattribute a line. Content matching
  backs it up only where authored text exists.
- Whether the client can tell an unsigned, player-edited book from an
  authored one is unknown; such books are dropped because their text
  matches nothing authored, not detected as player-written.
- Whether GitHub search indexes HTML comments, and exactly which fields the
  issue API drops for a token without push access, were not verified; the
  design reads back every created issue instead of relying on either.
- The green torch in 5.6 being the "fake torch" is an inference.
- The stats the dashboard reported (Str 3, Int 1) were read from
  `/api/state` and not cross-checked against the server.
- The proxy's authentication and `Origin` handling (1.9) were not checked;
  since approval is CLI-only, nothing depends on them.
- 4.11.2 reads the book experience table as a sign error; the original
  intent was not checked in Classic history.
