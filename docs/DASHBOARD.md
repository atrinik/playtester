# The dashboard: Mind and Live views

The web dashboard (`web_server.py`, `web_static/`) has two views. A switch
in the top bar moves between them, and each device remembers its choice.

- **Mind** (the default): a read-only overview of who she is and what she
  knows. It has no control that changes her play.
- **Live & controls**: the map with its drawers and every panel and
  control as before (PR #226). Nothing there changed behaviour; it only
  moved behind the switch.

## Owner decisions (2026-12-21)

The owner asked for one easy-to-read view of her decisions, knowledge,
lore and status, ideally with a graph of nodes connecting things. The
Live view had too many controls, and the guidance list in the Sera tab
took room from the chat. The owner then chose:

| Question | Choice |
| --- | --- |
| What the page opens on | The Mind overview; the map and controls sit behind a "Live & controls" switch |
| How knowledge is drawn | A small node graph (no library) above grouped, searchable cards |
| The Sera tab's guidance block | A collapsible strip, closed by default, with ended items folded away |
| The map on the Mind page | A small live map card; tapping it opens the Live view |

## The Mind page

It is laid out as cards in a responsive grid: three columns on desktop,
two on tablets and one on phones. The cards, in reading order:

1. **Now**: her level and experience, HP, SP and food, where she is,
   her task and current step, her speed and her load (the weight she
   carries against her limit), and a small live map card.
2. **Decisions**: her model's choices, each with its options and the
   reason it gave, and the recent entries of her decision ledger in plain
   words. Repetitive steps (a creature in the way, a door step, kiting)
   are folded behind "Show routine".
3. **Knowledge graph**: grouped by region and place (see "The knowledge
   graph" below). Tap a bubble to open it and a node to see its text and
   its links; arrow keys move between nodes. Kind chips hide or show each
   kind (facts and readings start hidden).
4. **Knowledge and lore**: the same knowledge as cards grouped by kind
   (leads, journal, quests, NPC dialogue, books, paintings, signs, items,
   combat lessons, facts and readings), with one search box over all of
   them. Each card says where it was read as "Region · Place".
5. **Combat**: her danger outlook, the hostiles she rates, her combat
   lessons (tactic, reason and how long it lasts) and her recent deaths.
6. **Model calls**: one row for each model user (interpreter, choices,
   leads, lessons, chat and embeddings), with its sent, answered and error
   counts and its last error.
7. **Feedback**: what she queued or filed, with its status and issue link.
8. **Guidance**: the owner's hints, goals, told facts and overrides
   (read-only here; remove them in the Sera tab). Guidance in force (active,
   or a used one-shot override until it expires) comes first.

## The knowledge graph (owner decisions, 2026-12-22)

The first graph linked texts only to the map they were read on, so many
nodes stood alone. The owner chose:

| Question | Choice |
| --- | --- |
| How to group | Region, then place, then what she learned there; a "By topic" switch regroups the same nodes |
| How to stay readable | Collapsed bubbles that open in place on a tap; where she is starts open; "Collapse all" resets |
| What a text links to | Names already in her mind and the authored place and region names; "belongs here" solid, "about this" dashed |
| What books, paintings and carried items hang off | What they are about, not where she read them; keys and special drops keep their place |

**Regions and places.** A place is every map of one name in one region,
so a library's floors or a town's maps are one place. Its region is the
nearest region of the game's `regions.reg` with a name of its own: an
unnamed sub-region (a dungeon's lower levels) folds into the region above.
Each region links to the region it lies in, and the regions above a region
shown are drawn too, so a town hangs off its island. Maps in no region go
under "Elsewhere"; there a place is one name in one folder (the
overworld's tiles, all "World", are one place; a "Cellar" in another
folder is another). So a dungeon in no named region, spread over many maps
of one name in one folder, is one place, and its name a place name to link
by. The journal, quests, combat lessons and leads without a place have their
own groups.

**What belongs to a place.** NPCs, signs, magic mouths, doors, gates,
levers and the server's lines about a map belong to the map she met them
on. A key or special drop belongs to the one map the game's content puts
it on, wherever she examined it. Books, paintings and every other item
belong to none: they sit in the groups Books, Paintings and Items, and
reach places, creatures, quests and items only by what their text names. A
lead or a fact belongs where its source does. The details of such a node
say "Read at" and the place; that is never a link. The rule and its
reasons are in [LEARNING_AND_FEEDBACK.md](LEARNING_AND_FEEDBACK.md), 4.17.

The page marks where she is only once the server has placed her map (in
its next answer); until then her mark stays where she was. Without that
answer (no map graph yet, or the links failed) there is no mark, and with
no map at all neither.

**About links** (`knowledge_links.py`). The server matches each text's
full content (not the 400-character excerpt the page gets) against:

- authored place and region names (a leading "The" optional);
- the NPCs she spoke to (proper names only), her quests, the creatures of
  her combat lessons (plural allowed) and the items of her item leads.

To keep false links rare: names match as whole words (across a line
break), and single words only as written (capitalised), of four letters
or more and not a common word ("Tower", "Shop") or a role ("Guard",
"Shopkeeper"). A place name used by more than three places names none of
them. A region of the same name as a place wins. An NPC is linked once, to
their most recently seen row. A lesson whose kind ends in an attack or a
spell ("rune of fire", "poison cloud") is no creature ("fire ant" is), and
coins are no item. A text gets no link to itself, to where it
belongs (its place and the regions above it), to its NPC's other rows, or to an
item lead that came from it. Each text keeps at most eight about links.

The route works these out only when asked (`links=1`, which the Mind page
sends; Sera's chat tool reads the same route without them). The answer is
kept for the same rows, and a new one is worked out off the event loop.

**Drawing.** A closed bubble shows how many things it holds and grows with
them. A link between hidden things is drawn between the bubbles that
stand for them, once. Solid lines are "belongs here" (or one inside the
other); dashed lines are "about this". "By topic" groups the same nodes as
people, places, items, creatures, quests and texts. "Expand all" opens
every bubble; at most 180 nodes are drawn (where she is and the chosen
node always, then the groups and the newest), and the count above the
graph says when some are not drawn. Her mark moves to the bubble that
stands for her place, and her place's groups open again when she moves.

**Bounds.** The page asks for up to 500 texts and 500 leads (the server's
`WORLD_LIMIT`), 200 facts and 100 readings. When she has more, a line
under the graph says how many of each it shows.

On her live data of 2026-12-22 (42 texts, 42 leads, 8 quests, 22
lessons; facts and readings hidden as at load), the graph has 127 nodes.
Before, they fell into 21 unlinked clusters (the largest 24 nodes), with
one node linked to nothing, and all 127 were drawn at once. Now they form
two clusters (104 nodes, and the 23 of the combat lessons, as no text she
read names those creatures yet), no node is linked to nothing, and the
page opens on 14 bubbles.

Those counts are from before books, paintings and items left the maps she
read them on (2026-12-22, `app.js?v=61`). On her live data that evening 52
of 83 leads hung off a library or wherever else she had read their book;
now they sit under Books. The Items group links to nothing else until a
text names an item in it.

## Data and polling

The page uses only the existing read-only endpoints. There is no new
route; `/api/knowledge?links=1` also answers `places`, `regions` and
`about` for the graph.

- The live slice (`/api/state?include=…`, once a second) and the pulse
  (`/api/live`, four times a second) feed **Now** and the map card.
- The slow slice (`/api/state` slow keys, every 5 s) feeds Decisions,
  Combat and Model calls.
- `/api/knowledge` (with `world_limit` and `lead_limit`) and
  `/api/feedback` are polled every 15 s, and only while the Mind view
  shows. `/api/sera` is already polled every 5 s for the proposal badge.

Everything the page shows from her memory is built as DOM nodes with
`textContent`, never as HTML. The graph is SVG made with
`createElementNS`. Its layout is a fixed number of steps of a small
force simulation, run when the nodes shown or the graph's size change.
Each node keeps its position across refreshes: when most nodes are
already placed, a short run settles the new ones while the rest barely
move. Selecting a node only redraws.

## Constraints kept

- No framework, no CDN and no inline style or script: the
  Content-Security-Policy is unchanged.
- Every control keeps its id, handler and behaviour. Stop is still one
  tap away in the Live view's HUD.
- Asset versions: `app.js?v=61`, `style.css?v=28`. The home-lab role pins
  these exact versions.
