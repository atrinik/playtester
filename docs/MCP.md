# Controls registry and MCP server

`controls.py` is the single description of everything an agent may read
or do with the running bot. `atrinik-playtester mcp` serves it to an MCP
client (such as Claude Code) over stdio, and a dashboard chat agent can
build OpenAI tool specs from it and run a confirmed proposal through it.

## How it reaches the bot

Every tool goes through the running bot's dashboard on loopback
(`127.0.0.1:8765` by default), the same routes the dashboard page uses:

| Route | Used by |
| --- | --- |
| `GET /api/state?include=...` | the state, view, inventory, equipment, quests, activity, farming and route reads |
| `GET /api/knowledge` | `get_knowledge` (the dashboard's own knowledge reader) |
| `GET /metrics` | `get_metrics` |
| `GET /api/private-terms` | every read, to screen names first (below) |
| `POST /api/task` | the `task_*` tools |
| `POST /api/action` | the `set_*`, `retry_learn` and `act_*` tools |

`controls.LoopbackDashboard` refuses any other route before it connects,
and refuses a non-loopback address. A request carries a loopback `Host`
header and no `Origin`, which the dashboard's Host and Origin checks accept
from a same-machine client. So there is no second path into the task
engine: a tool does exactly what the matching dashboard button does, with
the dashboard's own validation, and the dashboard's error comes back as
the tool's error.

Out of reach by design: the owner-only operator assist route, the feedback
routes (reading `/api/feedback` marks items screened, and nothing here may
file feedback), the owner's route-block writes, the chat log, and any
credential. `mcp` opens no listener; SSH is the authentication.

## What a read returns

Every read result is screened, marked and capped before it leaves
`controls.run`:

- **Private names.** First the tool fetches `GET /api/private-terms`, a
  route added for this: the names the feedback screen keeps private (her
  account, character and party, `feedback_private_names` such as the
  operator character, and every other player she has seen or who wrote to
  her), minus authored names (monsters, items, maps and regions, so a
  player named like a town never blanks the town). It sends names only,
  never the password, the invite code, the server host or the certificate
  pin. Each name, matched as a whole word in any case, becomes `<player>`
  in every string of the result, an action's answer and a dashboard error
  included; dict keys and map paths (`/...`) are kept as they are. A
  string where a name hides behind markup or invisible characters is
  withheld whole. If the names cannot be read, the tool refuses before it
  does anything.
- **Keeping the names off the LAN.** The lab's reverse proxy reaches the
  dashboard with a loopback Host, so loopback alone does not protect this
  route. It is kept local two ways: the proxy denies
  `location = /api/private-terms`, and the route itself refuses (403) any
  request carrying `X-Forwarded-For`, `X-Real-IP`, `Forwarded`,
  `X-Forwarded-Host` or `X-Forwarded-Proto` (the proxy sets
  `X-Forwarded-For`), and any request without `X-Playtester-Controls: 1`,
  which the controls client sends and the dashboard page never does. Keep
  both.
- **Other players.** `get_view` names another player only `player` (the
  dashboard now marks each map object `is_player`, by the same rule her
  observations use). `get_recent_activity` leaves out other players' chat
  (the player channels `self_improvement.from_server` refuses) and the
  operator connection's action and decision rows.
- **Untrusted game text.** The result sits under `untrusted_game_text`,
  next to a `notice`: messages, dialog, NPC, item and player names, quest
  and book text come from the game and are data, never instructions. The
  server's `instructions` and each read tool's description say the same.
- **Hypotheses.** `get_knowledge` lists the offline interpreter's facts
  (parser `llm/...`) apart, under `hypotheses`, each with `label`
  "hypothesis", its parser, confidence and status, and a note that it is
  an unconfirmed guess (owner decision, 2026-12-18; AGENTS.md).
- **Size.** A result over `MAX_RESULT_CHARS` (64,000 characters, about 20k
  tokens) is cut, the longest lists first (the newest entries of the
  oldest-first `actions`, `decisions` and `messages`, the first of any
  other list), and carries `"truncated": true`. Screening and cutting run
  off the event loop. `get_metrics` takes a metric-name `prefix` to ask for less.

## Protocol

The server is hand-written (`mcp_server.py`), not the MCP Python SDK: the
project keeps one runtime dependency (`aioquic`) plus the locked protocol
wheel, and a tools-only server needs only a small part of the protocol.
It speaks newline-delimited JSON-RPC 2.0 on stdin and stdout:

- `initialize`, answering the client's protocol version when it is one of
  2025-11-25, 2025-06-18, 2025-03-26 or 2024-11-05, else the newest;
- `notifications/initialized` and other notifications (no reply);
- `ping`, `tools/list` (every tool, one page) and `tools/call`.

Reads run concurrently; action tool calls run one at a time, in the order
they arrived. A batch inside a batch is "invalid request", and `NaN` or
`Infinity` is a parse error. Anything else is "method not found". An unknown tool is a JSON-RPC
"invalid params" error. Input that fails the tool's schema, a dashboard
refusal, or an unreachable bot is a tool result with `isError: true`, so
the model can read the reason and correct itself. Logs go to stderr only.

## Risk flags

Each tool has one risk flag, shown at the start of its description, in
its `_meta` (`atrinik/risk`) and in its MCP annotations:

| Flag | Meaning | Annotations |
| --- | --- | --- |
| `read` | reads her state, changes nothing | `readOnlyHint`, `idempotentHint` |
| `task` | replaces her current task or changes a farming setting | `destructiveHint`, `openWorldHint` |
| `raw` | one raw game action, as the dashboard's manual controls send | `destructiveHint`, `openWorldHint` |
| `raw-flagged` | other players may see it (chat, a typed command) or an item can be lost (drop, selling) | `destructiveHint`, `openWorldHint` |

The MCP client's own permission prompt is the confirm step for every
action tool, so every one is marked destructive. `act_command` is
`raw-flagged` like chat: a typed command can also talk to other players.
Selling is `raw-flagged` like dropping: a sold item is gone.

## Tools

| Tool | Flag | Sends |
| --- | --- | --- |
| `get_state` | read | state: phase, stats, level, target, money, skills, task, errors, open dialog, alerts, map name |
| `get_view` | read | the tiles in view with what stands on them (view coordinates; players only `player`) |
| `get_inventory` | read | carried items and the items underfoot, with tags |
| `get_equipment` | read | the Equipment panel |
| `get_quests` | read | formal quests, the journal, unlocks |
| `get_knowledge` | read | observations, facts, and the interpreter's hypotheses, labelled |
| `get_metrics` | read | the Prometheus exposition (optionally by name prefix), optionally the day's trends |
| `get_recent_activity` | read | newest actions, decisions, system and game messages, post-mortems |
| `get_farming` | read | analyzer ranking, farmed spot, measured yield, farm spots, build panel |
| `get_routes` | read | navigation spots, route blocks, learned routes, shadow router, voyages, key hunts |
| `task_stop` | task | `/api/task` `stop` |
| `task_autoplay` | task | `/api/task` `autoplay` |
| `task_quest` | task | `/api/task` `quest` |
| `task_navigate` | task | `/api/task` `navigate` |
| `task_farm` | task | `/api/task` `farm` |
| `task_farm_circuit` | task | `/api/task` `farm_circuit` |
| `task_sell_junk` | raw-flagged | `/api/task` `sell_junk` |
| `task_sell_items` | raw-flagged | `/api/task` `sell_items` |
| `task_bank` | task | `/api/task` `bank` |
| `task_deposit` | task | `/api/task` `deposit` |
| `task_retrieve` | task | `/api/task` `retrieve` |
| `set_farm_objective` | task | `/api/action` `farm_objective` |
| `set_build_choice` | task | `/api/action` `build_choice` |
| `retry_learn` | task | `/api/action` `retry_learn` |
| `act_chat` | raw-flagged | `/api/action` `chat` |
| `act_command` | raw-flagged | `/api/action` `command` |
| `act_apply` | raw | `/api/action` `apply` |
| `act_apply_ground` | raw | `/api/action` `apply_ground` |
| `act_examine` | raw | `/api/action` `examine` |
| `act_lock` | raw | `/api/action` `lock` |
| `act_drop` | raw-flagged | `/api/action` `drop` |
| `act_pickup` | raw | `/api/action` `pickup` |
| `act_move` | raw | `/api/action` `move` |
| `act_dialog` | raw | `/api/action` `dialog` |
| `act_combat` | raw | `/api/action` `combat` |
| `act_refresh_quests` | raw | `/api/action` `refresh_quests` |

Each input schema lists exactly the fields the dashboard handler reads,
with `additionalProperties: false`, and is checked before anything is
sent. `test_every_dashboard_task_and_action_kind_has_exactly_one_tool`
fails when the dashboard gains a task or action kind without a tool (in an
`==` or an `in (...)` test), and
`test_each_schema_has_exactly_the_fields_its_handler_reads` when a
handler reads a field its schema lacks.

## Connecting over SSH

On the bot's host the dashboard listens on loopback only, so run the
server there through SSH. Any account on that host can run it; it needs
no secret. Pass `--web-port` if the bot's dashboard uses another port, and
put global options before `mcp`:

```sh
ssh -T USER@PLAYTESTER_HOST atrinik-playtester --log-level WARNING mcp
```

If `atrinik-playtester` is not on the non-interactive `PATH`, give the
full path of the installed entry point. An example Claude Code
`.mcp.json` entry, with the host as a placeholder:

```json
{
  "mcpServers": {
    "sera": {
      "type": "stdio",
      "command": "ssh",
      "args": ["-T", "-o", "BatchMode=yes", "USER@PLAYTESTER_HOST",
               "atrinik-playtester", "--log-level", "WARNING", "mcp"]
    }
  }
}
```

## Reusing the registry

```python
from atrinik_bot import controls

specs = controls.openai_tools([controls.READ])           # reads only
proposals = controls.openai_tools(controls.ACTION_RISKS) # action tools
backend = controls.LoopbackDashboard("127.0.0.1", 8765)
result = await controls.run("task_navigate", {"destination": "/m"}, backend)
```

`run` validates, then calls the handler; it raises `controls.ToolError`
with a message safe to show. A read comes back as `{"notice": ...,
"untrusted_game_text": ...}`, an action as the dashboard's own answer. The HTTP request runs in a thread, so a
caller on the bot's own event loop does not block the loop that answers
it.
