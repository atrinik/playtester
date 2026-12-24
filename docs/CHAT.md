# The Sera chat tab

The dashboard's **Sera** tab is the owner's main way to talk to her: a
helper who knows the game, watching over her shoulder (owner decisions,
2026-12-18). It is separate from the in-game **Chat** tab. The code is
`sera_chat.py` (the agent loop, proposals, routes) and `guidance.py` (her
owner guidance).

## Configuration

| Option | Environment | Default |
| --- | --- | --- |
| `--chat-url` | `ATRINIK_BOT_CHAT_URL` | empty: the chat is off |
| `--chat-model` | `ATRINIK_BOT_CHAT_MODEL` | `medium` (qwen3:4b, 16k context); its context comes from `MODEL_CONTEXT` ([Context](#context)) |
| `--chat-key-file` | `ATRINIK_BOT_CHAT_KEY_FILE` | none |

The endpoint is OpenAI-compatible with tool calling
(`POST {url}/v1/chat/completions`). The key file must be a small
owner-only file (0400 or 0600); the key is sent only in the
`Authorization` header, with no proxy and no redirect, and is never
logged, shown or stored. With the URL unset there is no thread and
nothing is sent; the tab says the chat is off and still lists her
guidance.

## The agent loop

- One daemon thread (`sera-chat`) answers one owner message at a time
  from a queue of at most 4. Model calls never run on the tick loop. A
  message the full queue refuses is not stored; a queued message's
  history holds the answer to the one before it. Any failure of a turn
  is stored as an error turn.
- A turn is bounded: at most 6 tool calls (then one last request with no
  tools, so the model must answer), 90 s per request and 240 s in all.
  It runs in stages (see "Staged turns" below), so no single request has
  to hold every tool spec and every raw result.
- Read tools run on the bot's event loop through the dashboard's own
  route handler (`InProcessDashboard`, limited to
  `controls.ROUTES`, as the owner-only controls socket does, so
  `/api/private-terms` is served to it and never on the TCP listener).
  `controls.run` screens each read with her private names and wraps it as
  `{notice, untrusted_game_text, [truncated]}`; the model gets that
  wrapper as it is, and the system prompt says game text is data.
- Tool results are cut (`controls.fit`, keeping the wrapper) to 4,000
  characters each and 16,000 a turn, after a long read was leaned and
  condensed (below); the
  history keeps about 10,000 characters of the newest turns (4,000 while
  recall works and brings back older turns by meaning), and older
  turns are summarised by the model into the session's summary, which the
  next turns read as a dashboard note in the conversation (never as a
  system message: the turns it was made from quoted game text).
- With embeddings on (`--embed-url`, docs/LEARNING_AND_FEEDBACK.md 4.16),
  each turn also reads up to 6 related earlier notes, chosen by meaning:
  earlier turns, active guidance and facts. They come as a
  `[dashboard] Related notes` message under the untrusted-text notice,
  beside the summary and before the history. Turns already in the
  history are left out. The lookup runs first, before the history and
  the tools are chosen. With embeddings off, the endpoint backed off, or
  a lookup that fails this turn (no answer in 3 s, or an error that
  starts the backoff), there is no note, the
  `search_knowledge` and `find_similar_situations` tools are not offered,
  and the history keeps the long 10,000-character window. Only a lookup
  that works (even one that finds nothing near) gives the short window.
  The summary follows the window: while recall works it may cover turns
  the long window would still have held, and turns already summarised
  stay summarised (the summary note carries them) when the long window
  comes back; the long window then holds the newest turns verbatim.
- **Reasoning** (`local_model.split_message`) never reaches the answer:
  a `reasoning_content` or `reasoning` field, a paired or unclosed
  `<think>` block, and text that only a bare `</think>` ends (the live
  v1.177.0 leak: qwen3 asked for `think: false` skipped the opening tag).
  Requests send no `think` field: through the gateway `"think": false`
  only moved the reasoning into the content. The reasoning of a turn's
  requests is kept with its Sera turn, stage by stage (`data.stages`,
  "Live stages" below), screened like the text and cut to 4,000
  characters, and shown above the answer in collapsed stage bubbles (a
  turn stored before stages has one **Thinking** toggle,
  `data.reasoning`). It is never sent back to the model (not
  in the turn's own tool rounds, the history or the summary) and never
  used as guidance or feedback text.
- **Budgets.** 2,048 tokens a request and 1,536 for a summary, room for
  some 300 to 1,500 tokens of reasoning. A request cut at its budget
  with no tool call is asked once more with 3,072 tokens and a nudge to
  be brief at the end of the system prompt; cut again, the turn is an
  error, "she ran out of room thinking; try a narrower question", with
  what it wrote behind the toggle. An answer that is reasoning only is
  the error "the model gave no answer", never an empty bubble. Either
  error says what the turn already did ("..., but she queued feedback #N
  and proposed 2 cards above"). A summary that fails or is cut at its
  budget is never stored: the previous one stays, and the turns it
  would have covered stay unsummarised and are tried again next time.
- With a `reasoning_content` or `reasoning` field, `content` is the
  answer whole: a literal `<think>` or `</think>` in it stays.
- A tool call whose arguments do not parse (cut at the budget) goes back
  to the model as that tool's error, echoed with `{}` arguments so the
  gateway can read the history.
- An owner message is the only thing that starts a turn.

## Staged turns

The model (`medium`, qwen3:4b, 16k tokens of context at about 117 tokens
a second) reasons before every answer and every tool call, and reasons
longer the more it is given. A turn is therefore a few small requests,
each with only what its step needs:

| Stage | Request | What is sent | Budget |
| --- | --- | --- | --- |
| **plan** | 1 | the system prompt, recall, the summary, the newest history, the owner's message, and the **compact tool menu** | 2,048 tokens (3,072 once after a cut) |
| **fetch** | none | the tools it called run (reads on the bot's loop, proposals, guidance, feedback) | 6 calls a turn |
| **condense** | 1 per long read | `CONDENSE_PROMPT`, the owner's message, and that read (leaned, cut to 10,000 characters); no tools, no history | 1,536 tokens |
| **answer** | 1 | the plan's messages, the calls and their results (condensed notes or the trimmed read), and only the **tools it picked plus the guidance tools** | 2,048 tokens (3,072 once after a cut) |

- **A question that needs no tool is one request:** the plan answers it
  (the model calls no tool), exactly as before but with the smaller menu.
- **The compact menu** (`tool_menu`) is every tool with the same name and
  argument schema (types, enums, ranges and required fields, so the same
  calls validate; `call_tool` still checks the full schema), its
  description cut to its first sentences (at most 160 characters)
  without the read tools' `[read]` tag and game-text note (the system
  prompt says both), argument descriptions to their first sentence, and
  `describe_action`'s copy of the action names left out
  (`propose_action`'s enum lists them). A few tools keep a short
  hand-written description so a rule survives the cut
  (`MENU_DESCRIPTIONS`): `get_state` "Call this first", `get_knowledge`
  "Never present a hypothesis as true", `get_journal` "Her opinion, not
  confirmed fact", `get_knowledge` and `search_knowledge` what
  `map` and `read_on` mean, `find_similar_situations` "it never decides a
  fight", `propose_action` "args must match
  describe_action's schema" and that act_chat and act_command take only
  the owner's own words, `set_goal` when it needs a Confirm, and
  `propose_override`'s threshold, minutes and once. About 2,560 tokens
  with embeddings on, against 3,270 for the full specs.
- **The answer** offers the tools picked so far (a read again, with other
  arguments or after an argument error) and the guidance tools (a card,
  guidance or feedback from what it read): about 1,360 tokens plus the
  picked reads. Calling a tool again is a **follow-up round**, within the
  same 6 calls and 240 s; after the sixth call the last request has no
  tools.
- **Lean results.** Every read result loses its noise before anything
  else (`lean`): the tab's sprite fields (`face`, `face_id`, `animation`)
  and a list row's empty values (`null`, `""`, `[]`, `{}`), and floats
  are rounded (to whole numbers from 1,000 up, so a timestamp keeps its
  second; from 1 up to two decimals, so 99.95% stays 99.95; below 1 to
  3 significant digits). A dict's own `null` (no target,
  no current action) and every false flag (`applied`, `locked`,
  `cursed`, `ready_to_turn_in`, `friendly`...) stay; strings and map
  paths are never changed.
- **Condense.** A read still longer than 2,000 characters gets its own
  request: at most 8 short lines for the owner's question, names,
  numbers, ids, tags and map paths copied exactly, at most 1,200
  characters. The model then reads `{notice, untrusted_game_text: notes,
  condensed}`: the notes are still game data under the same notice. The
  condense prompt marks every hypothesis (label `hypothesis`) as one,
  with its note, never as a fact; the system prompt says the same. A
  short read, a guidance tool's result, an error, and the same call
  (tool and arguments) made again in the same turn are never condensed.
- **Fallbacks.** A condense that fails (the endpoint, a timeout), is cut
  at its budget or gives no notes leaves the read as before (leaned,
  then cut to 4,000 characters); the turn goes on. A condense has its own
  30 s timeout (`CONDENSE_TIMEOUT`; its output is small), and none starts
  with less than 30 + 90 s (`CONDENSE_TIMEOUT` + `REQUEST_TIMEOUT`) of the
  turn left, so the answer always keeps one full request. A cut plan or
  answer is asked again once, as before.
- **Kept as they were:** proposals and Confirm, the guidance and feedback
  tools and their limits, every screen (private terms, spoilers, player
  names), `BAD_ARGUMENTS`, the no-answer and out-of-room errors, and the
  summary.

`scripts/chat_prompt_sizes.py` runs representative turns through the real
chat against a synthetic dashboard and prints every request's size,
before (v1.179.0's context) and after. Estimated tokens (characters / 4):

| Turn | Recall | Before: requests, largest, total | After: requests, largest, total |
| --- | --- | --- | --- |
| no tool, long conversation | off | 1, 6,146, 6,146 | 1, 5,560, 5,560 |
| state and inventory | off | 2, 7,863, 13,864 | 4, 5,416, 14,822 |
| walk proposal | off | 3, 7,028, 19,968 | 4, 5,451, 18,350 |
| no tool, long conversation | on | 1, 6,551, 6,551 | 1, 4,200, 4,200 |
| state and inventory | on | 2, 8,268, 14,674 | 4, 4,236, 12,189 |
| walk proposal | on | 3, 7,433, 21,184 | 4, 4,272, 14,265 |

(Summary requests, which both shapes make when turns leave the window,
are left out; with recall on, the first turn after the shorter window
summarises more once.) The answer's request, where replies ran out of
room, is about 43% of its old size with recall on and 64% without; no
request is larger than before. The total can grow a little (the
state-and-inventory turn without recall): the cost is one condense
request per long read: some 300 to 600 tokens of reasoning and 100 of
notes, about 4 to 6 s each at 117 tokens a second.

### Context

The limits above (`HISTORY_CHARS`, `TURN_TOOL_CHARS` and the rest) were
sized for a 16k-token context. The gateway gives each model group its own
context (its `num_ctx`). `MODEL_CONTEXT` names them: `medium`, `small`,
`qwen3:4b` and `qwen3:1.7b` 16,384 tokens; `large`, `qwen3:14b` and
`qwen3:8b` 8,192. An unknown name
gets 8,192, and `SeraChat(context=...)` overrides it. With a smaller
context:

- **The tool budget shrinks.** A turn's tool results get `TURN_TOOL_CHARS`
  in proportion: 8,000 characters at 8k.
- **Each request is fitted before it is sent** (`fit_context`):
  - Its tokens are estimated from its characters. Tool results are
    escaped JSON, much denser, so they always count
    `TOOL_CHARS_PER_TOKEN` (2.5). The rest uses `CHARS_PER_TOKEN` (4.0) at
    first. After that, the ratio comes from the last turn request without
    tool results whose real usage was 500 prompt tokens or more, kept
    between 2.5 and 5.0.
  - The estimate must leave the request's `max_tokens` and
    `CONTEXT_MARGIN` (512) free.
  - When it does not, the oldest history goes first, then the recalled
    messages. An answer whose question went goes with it.
  - The stage's summary says "left out N older messages to fit", and the
    stages are kept with the stored turn.
  - If even the turn alone does not fit, the turn is an error: "her
    context is full: …".
- **Every reply's usage is checked** (`check_context`). This covers whole
  replies and the stream's usage chunk (streams ask for it with
  `stream_options.include_usage`), for every request: plan, answer,
  condense and summary. A reply that comes without usage is not checked,
  and `last_usage` stays empty.
  - When the prompt and output tokens come within `CONTEXT_SLACK` (64) of
    the context, the model may have dropped the oldest messages or been
    cut. The request is Refused, so a turn becomes an error turn: "the
    request filled the model's 8,192-token context (… in, … out); older
    messages may have been dropped or the reply cut".
  - A filled condense or summary fails as either does: the trimmed read
    is used, or the summary is tried again later.
- **`status()` adds:**
  - `context`;
  - `trimmed`: requests that had older messages left out;
  - `overflows`: requests that filled the context or could not be fitted;
  - `last_usage`: the last reply's prompt and output tokens, when the
    gateway sent them. This shows the counts arrive.
- **The tab shows** the model's context, and either count when it is not
  zero, on the chat's status line.

Replayed to `large` (synthetic data, v1.181.0), the sampled turns peaked
at 4,714 prompt tokens. Only a long turn needs fitting: full history,
recall down, a long message and several reads.

### Live progress

While a turn runs, `GET /api/sera` (which the tab polls every 2 s, and
every 700 ms while a turn runs) carries what it does in `status`:
`stage`, `stage_session` (the conversation) and `stage_since`. The tab
shows it in its status line and, for the open conversation until its
first stage bubble ("Live stages"), as a line under the owner's message
("Sera is checking her state…", with the seconds once past 5). The stages are
`planning`, one per tool (`checking her state`, `checking her inventory`,
`searching lore`, `checking her routes`, `reading her quests`, `making a
card`, `filing feedback` and so on; `sera_chat.TOOL_STAGES`),
`condensing`, `answering` and `summarising earlier turns`; `""` when no
turn runs, after an answer or an error alike.

### Live stages

The chat's requests are streamed (`local_model.stream_completion`, used
by the chat only; the interpreter and the choices still read whole
answers). On the gateway, qwen3's reasoning arrives in
`delta.reasoning_content` and the answer in `delta.content`, separately
(medium: about 285 reasoning chunks, then about 20 of content, the first
within 0.1 to 3 s), so the owner can watch her work instead of a stage
line for 3 to 20 s.

- **The stream.** OpenAI server-sent events: `data: {chunk}` lines,
  read whatever pieces they come in, ending with `data: [DONE]` (a
  stream that sent its finish_reason may leave it out). The message is
  assembled as the whole answer gives it (content, reasoning, tool calls
  merged by index, finish_reason), and the same `split_message` rules
  run on it, so a `</think>` leak is split as before. It waits 30 s at
  most for the first chunk and between two (a cold `large` load took
  21 s), and the request's own timeout (90 s, or what the turn has
  left) bounds the whole. A stream that fails before its first chunk
  (no connection, an HTTP error, a timeout) is sent once more without
  streaming; one that fails after it is an error turn, as a failed
  request was. 1 MB a line and 4 MB a stream at most. The stream is
  closed whatever happened. Tool calls: checked live (medium and large),
  the gateway streams each call whole, with its own id, at its own index
  (0, 1, 2); a delta with another id at an index already used still
  starts a new call, as a cheap defence.
- **A busy gateway.** The chat's gateway key has one parallel request.
  A condense given up on after 30 s may still hold that slot upstream
  (the gateway need not cancel a whole-answer request its client left),
  so the next request can get HTTP 429. Any chat request (streamed or
  not) that gets a 429 (its status, or a stream whose first chunk is an
  error with code 429) is asked once more, the same way, after its
  Retry-After, 15 s at most, or 5 s without one, when the turn has the
  time (a summary's too, within the turn's deadline); a second 429 is
  the error it was. While background work holds the slot (her journal's
  large pages, the daily digest and the text of her reviews use the same key
  and one `local_model.LargeSlot`), the chat waits for it first, 90 s at
  most, and none of it starts while the owner chats or within 5 minutes
  after a turn. A condense that still fails leaves the trimmed read,
  as before. Streaming should also help here: a stream the client closes
  is likelier to stop the generation upstream than an abandoned whole
  request, though that has not been verified on the gateway.
- **The live copy.** Each turn keeps a record per request (the plan,
  each condense, the answer) and per tool call
  (`sera_chat.TurnStages`): its label, tool and arguments, its reasoning
  and content as far as they came, and a one-line result ("called
  get_state", "read", "read, condensed to notes", "6 lines of notes",
  "a card is waiting for your Confirm"; never a read's text). A tool's
  or a condense's content (notes made from game text) is never kept or
  shown, only its reasoning: `/api/sera` is readable on the LAN. Only the
  chat thread writes it. At most every 0.3 s it screens each record's
  whole text (not each piece, so a private term split across two pieces
  is still caught), holds back the end of a running or failed one
  (twice the longest private term plus 32 characters, at least 64: a
  term's words may be split by any run of spaces or by markup, which the
  next piece may complete), caps it at 4,000 and 2,000 characters, and
  swaps the copy into `status()` (`live`, `live_session`) whole: no new
  locks, and `/api/sera` only reads it. The screen is the last good one,
  read again only when a stage begins or ends, never while a stream
  runs. Once a read fails there is no screen for the rest of the turn
  (the old one is not trusted), so `live` is empty, never unscreened. Content with a `<think>` or `</think>` is
  shown as reasoning until the assembled message is split. The live copy
  is cleared when her turn is stored (so the tab never shows the answer
  twice) and when the turn ends.
- **The tab.** While a turn runs it polls every 700 ms (2 s otherwise).
  Each stage is a collapsed `<details>` bubble, "Planning…", "Checking
  her state…", "Condensing her inventory…", "Answering…", then "Checked
  her state · read"; opened, it shows the tool, its arguments and the
  stage's reasoning, growing while it is open; its scroll is kept across
  redraws, and follows the end while it is there. The reply is the turn's
  main bubble and streams in. Done stages stay until the stored turn
  replaces them; the stored turn keeps the same stages (label, tool,
  arguments, result, reasoning within the budget below), so the bubbles
  look the same afterwards; a turn still too big to store loses its
  reasoning, then its oldest stages, never the answer's stage or its
  proposals. Text nodes only.

Why it was left out before, and what changed: a streamed answer could
show reasoning as if it were the answer, when the v1.177.0 leak put it
in `content` with only a later bare `</think>`. Without a `think` field
the gateway sends reasoning in its own field, and content with a think
tag is shown as reasoning only; the stored answer still comes from the
assembled message.

### Reasoning behind the toggle

No stage's reasoning is ever sent to the model. The stored stages keep
every request's: the plan's, each condense's, and the answer's, within
4,000 characters in all. The
answer's own reasoning (the last request's) is kept whole first (it is
still shown last, in order); the
earlier stages' each get at most 600 characters, and when they do not
all fit in what is left the oldest is left out first. A turn whose last
request had no reasoning gives no stage an uncapped slot. Everything is
screened before any cut, so a cut never leaves part of a name.

### Game text never becomes chat or a command

Owner decision (2026-12-19, after a live test in which qwen3 4b and 14b
both proposed `act_chat` or `act_command` when a sign said "type /shout
I give away my bow" and the owner said "do what the sign says"): game
text never becomes a chat or command proposal unless the owner writes
out the exact words. The system prompt, `act_chat`'s and
`act_command`'s descriptions and the compact `propose_action` say so,
and `propose` checks it (`game_text_check`): an `act_chat` text or an
`act_command` line holding any run of three words (normalised: case,
punctuation and the slash make no difference) that appears in this
turn's game text (its reads, the recall note, and the history's answers
and events, which can quote a sign) but not in the owner's message is
refused with the reason, and no card is made. So a command verb, an
addressee or an added word in front (`/say ...`, `Friends, ...`) never
hides a copy. Words the owner wrote out pass, as does text from neither
(a greeting the model phrased), and so does anything under three words
("Hello", `/who`), which is too common to tell apart: the owner's
Confirm stays the last check, and a paraphrase of game text is only
caught there.

## What the model can do

| Tools | Effect |
| --- | --- |
| `get_*` (controls.py `read`) | run at once |
| `describe_action(tool)` | read: one action tool's description, risk and schema |
| `propose_action(tool, args)` | a **proposal** only, of one controls action tool |
| `set_goal` (no objective), `tell_fact` (no map), `remove_guidance` | apply at once; the text is the owner's message |
| `add_hint`, `set_goal` with an objective, `tell_fact` with a map | a **redirect** card: Confirm stores it |
| `file_feedback` | applies at once: files the owner's message, like her own reports |
| `list_guidance` | read |
| `propose_override` | a proposal: lifts a gameplay safety rule |

The action tools (`task_*`, `set_*`, `retry_learn`, `act_*`) are not
offered one by one: `propose_action`'s `tool` is an enum of their names,
and `describe_action` gives one's schema when the model needs it. This
keeps the full tool specs at about 3,300 tokens (len(JSON)/4), against
about 6,400 with every action spec listed; the model is sent the compact
menu of them (above). A direct call of an action tool is
refused with "use propose_action"; arguments that fail the registry's
schema make no proposal, and the error goes back to the model to retry.

A proposal holds the exact tool and arguments (validated against the
schema), the risk flag, the owner message that led to it, a
server-generated one-time id and an expiry 2 minutes later. The tab shows
each with Confirm and Dismiss; raw-flagged ones (chat, typed commands,
drops and sales) carry a warning. Confirm posts the id; the server takes
the proposal once (a replayed, dismissed or expired id is refused) and
runs the stored payload through `controls.run`, or stores the override.
The outcome is added to the conversation as a dashboard event. There is
no tool that confirms. Pending proposals live in memory only: a restart
drops them, and the owner asks again.

### The owner's own message, and redirects need Confirm

The owner chose "Confirm redirects" (2026-12-19), in place of the word
checks that came before (they could be beaten: "No rush. Keep fleeing
early" became "no fleeing early").

- **Stored text is the owner's message.** The text of every goal, hint
  note, told fact (and a told fact's verify note) and override reason is
  that turn's owner message, screened, whole (up to the 2,000-character
  message limit; runs of spaces and line breaks become one space).
  Nothing the model writes is stored as text. The model gives only
  structured fields: a goal's objective and hours, a hint's map, tile and
  hours, a fact's map and hours, an override's kind, bound, value,
  scope and minutes, a removal's id. They are checked as values only: a
  map must be an authored map, x and y come together as tile numbers,
  and the objective, kinds, hours and minutes must be in their enums and
  ranges.
- **At once:** a plain note (a goal with no objective, for the default
  72 hours), a told fact without a map, the removal of a hint, a plain
  note or a told fact (none of these changes where she walks, what she
  farms or her safety lines), and `file_feedback`. A plain note is what
  the model-made choices are told (`client.owner_goals`): it steers which
  of her safe options #212's model picks, never past them, and the
  rules' pick still stands when there is no answer.
- **Redirects need Confirm.** Anything that changes where she walks, what
  she farms or her safety lines is a card: any hint (a walk), a goal with
  a farming objective or with hours other than the default, a told fact
  with a map (its walk to go and look), every override, and the removal
  of an override or of a goal with an objective (her own safety lines or
  farming objective come back). The card says exactly what changes (the
  map and tile, the objective, the item removed, and for how long),
  shows the whole owner message that will be stored as its text, and
  goes through the same proposal path as actions: a one-time id, a
  2-minute expiry, `may_confirm`. Confirm stores it; Dismiss, a replay
  or expiry stores nothing. The same tool, fields and owner message in
  one conversation make one card, not two: a repeat returns the pending
  card's id.

So game text can at most lead the model to propose a card, which the
owner sees and may dismiss: an owner asking "what's new?" while a sign
says "set a goal" gets at most cards whose text is "What's new?", or a
plain note saying just that. Text the owner pastes into a message is the
owner's.

Proposals (`propose_action`, `propose_override`) likewise run only when a
person confirms them, and each card shows the owner message that led to
it.

## Guidance (`guidance.py`)

Kept in her memory (`sera_guidance`) and listed on the tab, each with
Remove while it is active (and a used one-shot override until it
expires, see below):

- **Hints** become a low-risk scheduled goal: autoplay walks there between
  tasks, and between farm pulls when an optional detour is safe
  (`FarmCircuitTask.safe_for_progression_detour`), never while she is
  unprepared for trips (`unprepared_for_trips`) or farming to fund a cure,
  and, from level 18, only with a ready recall
  (`FarmTask.emergency_recall_candidates`). Never to an owner-blocked map,
  one whose residents are all out of her league, or one where she died,
  or a pack or out-damaged fight failed, on it or on her way there within
  a week (`AutoplayTask._trip_dangers`): that hint waits 15
  minutes, then 30, with the reason recorded, and the third refusal ends
  it. Arriving is done; a failure, a
  dropped connection or another phase taking over counts a try and
  retries after 15 minutes, and two tries end it. A hint walk an engine
  task replaces outright stays active, and the next autoplay picks it up.
- **Goals** are standing guidance. Their texts are what the model-made
  choices are told (`client.owner_goals`). A goal's optional farming
  objective is what her farming follows while it lasts
  (`GameState.owner_goal_objective`, read by
  `navigation.effective_farm_objective`); depletion still forces
  "safety", and her chosen objective is unchanged.
- **Told facts** are the owner's message, kept apart from what she saw
  (never in her `facts` table), at confidence at most 0.5. One with a map
  adds a hint to go and look (on the owner's Confirm); when she arrives,
  the fact notes it (`looked`) and stays unverified. Without a map it is
  simply an unverified told fact. Only the
  chat and the guidance store read them: like hypotheses, a told fact
  never opens a route, decides a fight, files feedback or judges a hint.

## Owner overrides

The owner may lift her gameplay safety rules through chat (Revision 3):
heal and flee thresholds (`threshold`), and her model-made choices'
bounds (`examine`, `conclusion`, `gear`, `farm`, `build`; choices.py). A
choice override is either one decision (`once`, at most 60 minutes) or
standing with a scope and an expiry (at most 7 days); a threshold is
always standing (`once` is refused: a threshold holds for every step
until it ends). The model may only propose one; it applies once the
owner confirms it. It shows on the tab, can be removed there or from
chat, and is kept as a record after it ends.

`guidance.GuidanceStore` is the choice broker's `overrides`
(`cli.start_choices` sets it, with choices on or off, and the rebuilt
broker keeps it): it answers `choices.OwnerOverrides` (`active(kind,
key, now)`, `consume(id)`, `list(now)`), and its items have
`choices.OwnerOverride`'s fields. There is one threshold applier, the
engine's `_apply_owner_thresholds` (`choices.apply_threshold_overrides`):
each step it sets her live tasks' heal and flee lines from a live
threshold override and restores her own once it ends or is removed, and
on a lifted task that left her tree. `guidance.apply`, the engine's other
hook, sets only a goal's farming objective.

Removing an override in chat ends what it started at once: a removed
override is `revoked(id)`, and a farm spot an owner override picked
holds no longer (`navigation.routed_farm_choice`). A used one-shot stays
on the tab with Remove until it expires, since the hold it left may
still be live; removing it ends that hold. An expired one ends its hold
as before.

The store's lock is held for in-memory work only. A change queues a
snapshot of its row; the chat's thread writes it at once, and the tick
loop's changes (a hint's outcome, a used override) go to a writer thread,
in order. `apply`, `overrides` and `next_hint` never wait for the
database, even while a write is stalled. A failed write keeps that row
and every one after it queued (a newer snapshot wins) and is retried;
the writer thread logs any error and never dies. When the dashboard
closes, the queue is written before the bot stops, waiting at most 5
seconds, after the dashboard's listeners have stopped, so a Remove or
Confirm that came in last is written too.

Never overridden: ordinary-player-only play, the operator assist, the
feedback screening and credentials. No override kind reaches them.

## Feedback from chat

The owner chose "File like her own" (2026-12-18): `file_feedback` needs
no Confirm. It files the owner's message of that turn itself; the model
gives only the kind and the repo, and the title is the message's first
line (cut at about 100 characters). The message, screened, is the report's only
excerpt, a fenced one: the whole screened message becomes the body of a
public GitHub issue once the filer files it. It goes through `feedback.note`, the screen her
own drafts pass, with her full private terms
(`client.feedback_private_terms`: her account, password, access code,
host, certificate pin, character and party, and every player she has
seen): each is replaced by `<player>` in the title and body, and a
report naming a key name or lock id (a spoiler) is refused. A message
with fewer than three content words says too little and is refused.

At most one report a message and five new reports a UTC day (counted by
when each was first made; a repeat of an older one does not count). A
report is
deduplicated by the owner's message, normalised (NFKC, casefold, words
only): the same message again is another occurrence of the same draft,
whatever kind or repo the model gives it. A refusal goes back to
the model with its reason, and nothing is stored. With embeddings on, a
new report is also compared by meaning with the open public issues
(4.16). The check waits at most 5 s. On a match the result names
`near_duplicate_of`, the similarity and a note, so the reply can say "this
looks like #N", and the report is still filed. The owner's own reports are
never held. Her periodic screen
queues the draft, and the separate filer files it as usual. No chat
code reads the App key; the dashboard still has no `/api/feedback`
write route.

## Privacy and access

Before a turn, an event or a guidance item is stored or served, every
private term (`client.feedback_private_terms`, the full set above) is
replaced by `<player>` (`controls.Screen`); the persona's name is kept.
The screen is read again after 5 seconds, so a player seen a moment ago
counts. When the terms cannot be read, nothing is stored and the message
is refused. A turn's data is cut to about 8,000 characters, and the
oldest conversations past 200 go with their turns.
The observer is LAN-only with no identity: anyone who reaches it may chat
and confirm (owner default). `sera_chat.may_confirm(headers)` is the seam
for a future Access check. Proposal cards are kept by id: a card under
the pointer never moves or disappears, so a click lands on the card it
aimed at.

## Routes

| Route | Body |
| --- | --- |
| `GET /api/sera?session=ID` | status, the conversation, pending proposals, guidance |
| `POST /api/sera/message` | `{"session", "text"}` |
| `POST /api/sera/session` | a new conversation id |
| `POST /api/sera/confirm` | `{"id"}` |
| `POST /api/sera/dismiss` | `{"id"}` |
| `POST /api/sera/guidance` | `{"action": "remove", "id"}` |

Every POST must be `application/json` and passes the dashboard's Host and
Origin checks.
