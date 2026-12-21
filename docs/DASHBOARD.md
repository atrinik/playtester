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
3. **Knowledge graph**: places are hubs. The NPCs, books, paintings,
   signs and items she read there hang off each place; leads hang off the
   text they came from; facts and readings hang off the place of the
   reading they came from. Journal entries, quests and monsters with a
   combat lesson hang off their own hubs. Tap a node to see its text and
   its links; arrow keys move between nodes. Kind chips hide or show each
   kind (facts and readings start hidden).
4. **Knowledge and lore**: the same knowledge as cards grouped by kind
   (leads, journal, quests, NPC dialogue, books, paintings, signs, items,
   combat lessons, facts and readings), with one search box over all of
   them.
5. **Combat**: her danger outlook, the hostiles she rates, her combat
   lessons (tactic, reason and how long it lasts) and her recent deaths.
6. **Model calls**: one row for each model user (interpreter, choices,
   leads, lessons, chat and embeddings), with its sent, answered and error
   counts and its last error.
7. **Feedback**: what she queued or filed, with its status and issue link.
8. **Guidance**: the owner's hints, goals, told facts and overrides
   (read-only here; remove them in the Sera tab). Guidance in force (active,
   or a used one-shot override until it expires) comes first.

## Data and polling

The page uses only the existing read-only endpoints. There is no new
route.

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
- Asset versions: `app.js?v=58`, `style.css?v=26`. The home-lab role pins
  these exact versions.
