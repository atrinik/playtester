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
| `--chat-model` | `ATRINIK_BOT_CHAT_MODEL` | `medium` (qwen3:4b, 16k context) |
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
  from a queue of at most 4. Model calls never run on the tick loop.
- A turn is bounded: at most 6 tool calls (then one last request with no
  tools, so the model must answer), 90 s per request and 240 s in all.
- Read tools run on the bot's event loop through the dashboard's own
  route handler (`InProcessDashboard`, limited to
  `controls.LoopbackDashboard.ROUTES`, `/api/private-terms` included).
  `controls.run` screens each read with her private names and wraps it as
  `{notice, untrusted_game_text, [truncated]}`; the model gets that
  wrapper as it is, and the system prompt says game text is data.
- Tool results are cut (`controls.fit`, keeping the wrapper) to 4,000
  characters each and 16,000 a turn; the
  history keeps about 10,000 characters of the newest turns, and older
  turns are summarised by the model into the session's summary.
- qwen3's `<think>` blocks are stripped from every answer, an unclosed
  one included; requests ask for `think: false`.
- An owner message is the only thing that starts a turn.

## What the model can do

| Tools | Effect |
| --- | --- |
| `get_*` (controls.py `read`) | run at once |
| `describe_action(tool)` | read: one action tool's description, risk and schema |
| `propose_action(tool, args)` | a **proposal** only, of one controls action tool |
| `add_hint`, `set_goal`, `tell_fact`, `remove_guidance` | apply at once, from the owner's words |
| `file_feedback` | applies at once, from the owner's words: filed like her own |
| `list_guidance` | read |
| `propose_override` | a proposal: lifts a gameplay safety rule |

The action tools (`task_*`, `set_*`, `retry_learn`, `act_*`) are not
offered one by one: `propose_action`'s `tool` is an enum of their names,
and `describe_action` gives one's schema when the model needs it. This
keeps the tool specs at about 3,300 tokens (len(JSON)/4), against about
6,400 with every action spec listed. A direct call of an action tool is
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

### The owner's words

`add_hint`, `set_goal`, `tell_fact`, `remove_guidance`,
`propose_override` and `file_feedback` each need `owner_words`: the
owner's own words from the message of that turn, quoted. Words that are
not in that message are refused, so text the model read in the game
(books, NPC dialogue, other players' chat) never becomes owner guidance.
Each item records the owner message id and those words.

## Guidance (`guidance.py`)

Kept in her memory (`sera_guidance`) and listed on the tab, each with
Remove:

- **Hints** become a low-risk scheduled goal: autoplay walks there between
  tasks, and between farm pulls when an optional detour is safe
  (`FarmCircuitTask.safe_for_progression_detour`), never while she is
  unprepared for trips (`unprepared_for_trips`) or farming to fund a cure,
  never to an owner-blocked map or one whose residents are all out of her
  league. Arriving is done; a failure retries after 15 minutes, and two
  failures end it.
- **Goals** are standing guidance. Their texts are what the model-made
  choices are told (`client.owner_goals`). A goal's optional farming
  objective is what her farming follows while it lasts
  (`GameState.owner_goal_objective`, read by
  `navigation.effective_farm_objective`); depletion still forces
  "safety", and her chosen objective is unchanged.
- **Told facts** are kept apart from what she saw (never in her `facts`
  table), at confidence at most 0.5. She tries to verify them: one naming
  a map adds a hint to go and look, and one naming a subject is marked
  `seen` when a fact of her own (never a hypothesis) names it. Only the
  chat and the guidance store read them: like hypotheses, a told fact
  never opens a route, decides a fight, files feedback or judges a hint.

## Owner overrides

The owner may lift her gameplay safety rules through chat (Revision 3):
heal and flee thresholds (`threshold`, wired here), and her choices'
bounds (`examine`, `conclusion`, `gear`, `farm`, `build`; PR E's model
choices read them). An override is either one decision (`once`, at most
60 minutes) or standing with a scope and an expiry (at most 7 days). The
model may only propose one; it applies once the owner confirms it. It
shows on the tab, can be removed there or from chat, and is kept as a
record after it ends.

`guidance.GuidanceStore` answers PR E's `choices.OwnerOverrides`
(`active(kind, key, now)`, `consume(id)`), and its items have
`choices.OwnerOverride`'s fields. The task engine's step hook
(`guidance.apply`) sets each live task's SafetyPolicy heal and flee lines
from a live threshold override and restores her own once it ends.

Never overridden: ordinary-player-only play, the operator assist, the
feedback screening and credentials. No override kind reaches them.

## Feedback from chat

The owner chose "File like her own" (2026-12-18): `file_feedback` needs
no Confirm. With the owner's words quoted, it becomes a draft at once
through `feedback.note`, the screen her own drafts pass: refused when it
names a private term (the controls' `/api/private-terms`: her account and
character, and every player she has seen) or a key name or lock id (a
spoiler); deduplicated by fingerprint, one occurrence a UTC day. A
refusal goes back to the model with its reason, and nothing is stored. The
owner's words appear only as a fenced excerpt. Her periodic screen queues
it, and the separate filer files it as usual. No chat code reads the App
key; the dashboard still has no `/api/feedback` write route.

## Privacy and access

Before a turn or event is stored, her private names (the controls'
`/api/private-terms` and `controls.Screen`) are replaced by `<player>`;
the persona's name is kept. When the names cannot be read, nothing is
stored and the message is refused.
The observer is LAN-only with no identity: anyone who reaches it may chat
and confirm (owner default). `sera_chat.may_confirm(headers)` is the seam
for a future Access check.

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
