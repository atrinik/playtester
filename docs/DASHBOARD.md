# The dashboard: Mind and Live views

The web dashboard (`web_server.py`, `web_static/`) has two views. A switch
in the top bar moves between them, and each device remembers its choice.

- **Mind** (the default): a read-only overview of who she is and what she
  knows.
- **Live**: the map with its drawers and every panel, all read-only but for
  the chat with Sera.

## Start, Stop and Go here (owner decision, 2026-12-22)

"We really need to simplify the farming and tasks and autoplay a lot more; we
don't need all these knobs, everything should be pretty much on auto." So a bar
under the top bar, the same in both views, holds all there is:

- **One sentence**: what she does and why. It is `AutoplayTask.detail()`, or
  Go here's own. If she is not on autoplay, it says so. A Go here that ended
  early gives its reason there for ten minutes.
- **Start**: autoplay, to level 115, with no form.
- **Stop**: everything ends; she only keeps herself alive.
- **Go here**: a place from the list (part of its name is enough), an authored
  map path, or a square tapped on the live map. A tap only chooses the square;
  the button sends her. Autoplay goes on afterwards by itself.

What they do on her side is in [AUTOPLAY.md](AUTOPLAY.md).

The map is drawn as the game draws it ([LIVE_MAP.md](LIVE_MAP.md)). Where that
cannot work, its place says so and the rest of the page goes on.

Gone from the page: the pickers and forms for farms, quests, reading trips,
levels, banking, selling and route blocks; the farming objective, combat build
and learn retry; the buttons on items, on the ground and in NPC dialogs; the
in-game say and command lines; and walking by a click on the map. What they
showed is still there to read. The server still takes those requests, because
the Sera chat and MCP use them ([MCP.md](MCP.md)); route blocks have
`POST /api/route-blocks`.

## Owner decisions (2026-12-21)

The owner asked for one easy-to-read view of her decisions, knowledge,
lore and status, ideally with a graph of nodes connecting things. The
Live view had too many controls, and the guidance list in the Sera tab
took room from the chat. The owner then chose:

| Question | Choice |
| --- | --- |
| What the page opens on | The Mind overview; the map and controls sit behind a switch (then "Live & controls", now "Live") |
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
3. **How she did**: her latest half-day review (docs/REVIEW.md), read-only,
   with Older and Newer. The findings that cost most time come first, each
   with its figures; "What it looked like" opens a stall's snapshot. "All
   figures" holds the tables. The large model's summary, readings and
   suggestions stand beside them in slanted text, marked as not checked.
4. **Knowledge graph**: grouped by region and place (see "The knowledge
   graph" below). All of it is drawn; zoom in for names, tap a node or a
   link to see what she knows about it. Kind chips hide or show each kind.
5. **Her journal**: her own pages, one open at a time (see "Her journal"
   below).
6. **Knowledge and lore**: the same knowledge as cards grouped by kind
   (leads, journal, quests, NPC dialogue, books, paintings, signs, sights,
   items, combat lessons, facts and readings), with one search box over all of
   them. Each card says where it was read as "Region · Place".
7. **Combat**: her danger outlook, the hostiles she rates, her combat
   lessons (tactic, reason and how long it lasts) and her recent deaths.
8. **Model calls**: one row for each model user (interpreter, choices,
   leads, lessons, journal, review, chat and embeddings), with its sent, answered
   and error counts and its last error.
9. **Feedback**: what she queued or filed, with its status and issue link.
10. **Guidance**: the owner's hints, goals, told facts and overrides
   (read-only here; remove them in the Sera tab). Guidance in force (active,
   or a used one-shot override until it expires) comes first.

## The knowledge graph (owner decisions, 2026-12-22)

The first graph linked texts only to the map they were read on, so many
nodes stood alone. The owner chose:

| Question | Choice |
| --- | --- |
| How to group | Region, then place, then what she learned there; a "By topic" switch regroups the same nodes |
| What to draw | Every node and every link, always; the first view shows all of it, zoomed out |
| What may move | Nothing by itself: a refresh changes only what she learned; "Tidy up" lays it out afresh on request |
| How to stay readable | Zoom in for names; regions and other groups are areas with a soft, titled background; the owner may fold groups or switch kinds off |
| What a text links to | Names already in her mind and the authored place and region names |
| How links look | One for each thing they mean, with a word that says it; two nodes may have several |
| What draws it | Cytoscape.js 3.35.1 (MIT), one vendored file |
| What books, paintings and carried items hang off | What they are about, not where she read them; keys and special drops keep their place |

**Regions and places.** A place is every map of one name in one region,
so a library's floors or a town's maps are one place. Its region is the
nearest region of the game's `regions.reg` with a name of its own: an
unnamed sub-region (a dungeon's lower levels) folds into the region above.
Each region is drawn inside the region it lies in, so a town is part of its
island. Maps in no region go
under "Elsewhere"; there a place is one name in one folder (the
overworld's tiles, all "World", are one place; a "Cellar" in another
folder is another). So a dungeon in no named region, spread over many maps
of one name in one folder, is one place, and its name a place name to link
by. Quests, combat lessons and leads without a place have their
own groups.

**What belongs to a place.** NPCs, signs, magic mouths, doors, gates,
levers and the server's lines about a map belong to the map she met them
on. A key or special drop belongs to the one map the game's content puts
it on, wherever she examined it. Books, paintings and every other item
belong to none: they sit in the groups Books, Paintings and Items, and
reach places, creatures, quests and items only by what their text names. A
lead or a fact belongs where its source does. The details of such a node
say "Read at" and the place; that is never a link. A lead's details also say
"read as" and the map or NPC its words mean, when they do not name it as the
game does. The rule and its
reasons are in [LEARNING_AND_FEEDBACK.md](LEARNING_AND_FEEDBACK.md), 4.17.

A halo marks where she is, and the line above the graph names it. Walking
only moves the mark. In a place she knows nothing about there is no node to
mark, so the region around it is marked. The mark moves once the server has
placed her map (in its next answer); until then it stays. Without that
answer (no map graph yet, or the links failed) there is no mark, and with
no map at all neither.

**About links** (`knowledge_links.py`). The server matches each text's
full content against:

- authored place and region names (a leading "The" optional);
- the NPCs she spoke to (proper names only), her quests, the creatures of
  her combat lessons (plural allowed), the items of her item leads, and the
  items she examined (names of several words only: "torch" in a text is
  seldom the one she held).

To keep false links rare: names match as whole words (across a line
break), and single words only as written (capitalised), of four letters
or more and not a common word ("Tower", "Shop") or a role ("Guard",
"Shopkeeper"). A place name used by more than three places names none of
them. A region of the same name as a place wins. An NPC is linked once, to
their most recently seen row. A lesson whose kind ends in an attack or a
spell ("rune of fire", "poison cloud") is no creature ("fire ant" is), and
coins are no item. A text gets no link to itself, to where it
belongs (its place and the regions above it), to its NPC's other rows, or to an
item lead that came from it. There is no limit on a text's links.

The route works these out only when asked (`links=1`, which the Mind page
sends; Sera's chat tool reads the same route without them). The answer is
kept for the same rows, and a new one is worked out off the event loop.

**What the links say.** A lead is "told by" an NPC, "wanted by" one who
needs something, or "read in" a book; a fact is "learned from" its text; a
text "mentions", a lead "is about" and a quest "involves" what it names; an
NPC was "met here", a sign "stands here". Being inside an area is shown by
the area, not by a line. A text kept both as world knowledge and as a
reading is one node.

**Drawing.** Cytoscape.js draws on a canvas. The page works out the places
itself (`graphTree`, `arrangeGraph` and `graphPlan` in `app.js`, plain
functions that `test_mind_graph.py` runs in node). The first layout packs
each group around its centre, beside what it links to, with no simulation.
After that a node that has a position keeps it. A new one takes the nearest
free spot beside what it came from, its place or its group, if it can
without its area growing over another. Positions, opened groups, the kinds
switched off and the view are kept in the browser (`localStorage`), one set
for each grouping, so they survive a reload. A changed window size keeps the
same spot in the middle. While her memory is locked the graph stays as
it was. It also does for a minute when an answer has no knowledge, as before
she is in the game, or no places; after that the answer is taken as it is.
The first drawing after a load waits for a complete answer by the same rules
(`keepAnswer` and `readyToDraw`).

**Calm at first** (owner, 2026-12-24: "getting very cluttered"). Every group
starts folded, items, facts and readings start switched off, and only the
links of the chosen thing show. "All links" draws the rest; "Open all" opens
every group and turns on every kind and link; "Fold all" goes back. A new
group comes folded.

**Moving around.** Drag, wheel or pinch, the buttons, or the keyboard:
arrows step to the nearest node, Page Up and Page Down go out to its group
and back in, Enter folds or opens a group, `+` and `-`
zoom, `0` shows everything, Escape lets go. "Find in the graph" goes through
the matches with Enter. A tap on a node or link shows its details below, a
pointer over it a small bubble; a double tap folds a place or area. Names of
areas and places keep one size on the screen and give way to larger groups;
other names, and the words on links, appear when zoomed in. "By topic"
groups the same nodes as people, places, items, creatures, quests and texts.
The canvas means nothing to a screen reader: **Knowledge and lore** lists the
same nodes as text, and the details are announced.

**Bounds.** The page asks for up to 10,000 rows of each list (the server's
`WORLD_LIMIT`), which is more texts and leads than her memory holds. It gets
the three newest texts of every source she read or examined
(`per_source=3`), and a node says how many earlier ones there are. Before,
it asked for her newest 100 readings, and hundreds of examines of the same
few items crowded out the rest. A world text comes as its first 400
characters, and where it is cut the page says how many are left out. If her facts or readings ever pass the
bound, a line under the graph says so.

With 2,275 nodes and 3,455 links (invented, on 2026-12-22) the first layout
took about 0.1 s, and moving and zooming kept 60 frames a second in a
browser without a graphics card. Her own graph that day had 319 nodes and
129 links.

## Her diary and the people she has met (owner request, 2026-12-24)

They stand at the top of the page (docs/LEARNING_AND_FEEDBACK.md 4.18).
"On her mind" is her latest thought on something that just happened, with what it
was about; the earlier ones are folded below it.
**Her diary** shows her newest dated entries, each with a title and a mood;
"Show older entries" goes back, down to the daily digests kept before she had
a diary. Beside them is what she thinks of the game: a score, what she enjoys,
what she would change, and her earlier views folded. **People she has met** has
a card for each person with how she feels about them, what she thinks, and
what she felt before if she changed her mind. The chips show only the people
she feels one way about; a card opens her page on them.

Where a picture is drawn (`pictures.py`), a person's card has a portrait, and a
page or a diary entry a scene captioned "As she imagines it": an image model
drew it from her words, so it says nothing about how the game looks.

How she works (combat, model calls, feedback, guidance) is folded at the
bottom.

## Her journal (owner request, 2026-12-23)

Her own pages (`journals.py`; docs/LEARNING_AND_FEEDBACK.md 4.18): one on
each person, creature, place, region and island she knows enough of, and one
on the whole world. The card opens on the world. Under a page stand the pages
that belong to it, by kind, and above it the ones it is part of, so the owner
walks from the world to an island, a region, a town and its people. A chip's
colour says how she sees it: green for safe, easy or liked, gold for
risky, tough or wary, red for deadly or disliked. The box opens a page by name. The head of
a page says how she sees it and when it was last written; the line under the
title how many pages there are and how many wait to be written. In the
knowledge graph, a place, region or person with a page shows its summary and
"Open in her journal".

## Data and polling

The page uses only read-only endpoints; `/api/knowledge?links=1` also answers `places`, `regions` and
`about` for the graph, and her texts in full (without it, the first 400
characters of each and how many were `cut`: Sera's chat reads the route too).

- The live slice (`/api/state?include=…`, once a second) and the pulse
  (`/api/live`, four times a second) feed **Now** and the map card.
- The slow slice (`/api/state` slow keys, every 5 s) feeds Decisions,
  Combat and Model calls.
- `/api/decisions` is read on demand for the Activity tab's "Record
  (30 days)": 500 rows at a time, "Show older" for the page before; the
  filter searches the whole record.
- `/api/knowledge` (with `world_limit` and `lead_limit`), `/api/journals`
  and `/api/feedback` are polled every 15 s, and only while the Mind view
  shows. `/api/sera` is already polled every 5 s for the proposal badge.
- `/api/reviews` is looked at every five minutes while the Mind view shows,
  unless an older review is open; a stall (`?scene=ID`) only when opened.

Everything the page shows from her memory is built as DOM nodes with
`textContent`, never as HTML; the graph's names are drawn as canvas text.
A redraw compares the new nodes and links with those drawn and touches only
the difference, so an answer that only says "seen again" changes nothing.

## Constraints kept

- No framework, no CDN and no inline style or script. The graph's library is
  served by the bot itself. It would add a style element, which the policy blocks, unless an
  element has the id `__________cytoscape_stylesheet`: the page's style sheet
  link has it, and `style.css` holds the rule.
- To update the library, take `dist/cytoscape.min.js` from npm's archive
  after checking the archive against npm's integrity hash. Put the version in
  its file name, `web_server.GRAPH_LIBRARY`, `index.html`, `.gitattributes`
  if the pattern changes, `test_mind_graph.py` and `THIRD_PARTY_NOTICES.md`.
- Start, Stop and Go here are the only controls, one tap away in both views.
- Asset versions: `app.js?v=72`, `style.css?v=35` and
  `cytoscape-3.35.1.min.js`.
