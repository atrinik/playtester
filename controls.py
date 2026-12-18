"""The controls registry: everything an agent may read or do (docs/MCP.md).

One description per tool: a name, a description a small model can follow,
a JSON input schema, a risk flag and a handler. The ``atrinik-playtester
mcp`` server lists and runs these tools, and a dashboard chat agent can
build OpenAI tool specs from them (``openai_tools``) and run a confirmed
proposal (``run``).

Every handler goes through the running bot's loopback dashboard API, the
routes the dashboard's own buttons use (``/api/task``, ``/api/action``)
and the read routes it polls (``/api/state``, ``/api/knowledge``,
``/metrics``). There is no second path into the task engine, and
``LoopbackDashboard`` refuses every other route: no owner-only route,
no feedback route and no credential is reachable from here.

Risk flags:

``read``
    Reads her state; changes nothing.
``task``
    Replaces her current task or changes a farming setting, as the
    dashboard's task buttons do.
``raw``
    One raw game action, as the dashboard's manual controls send.
``raw-flagged``
    A raw action other players see (chat) or that can lose an item (drop).

This module imports no game module beyond two constant tables, so the
MCP server starts without the content bundle.
"""

from __future__ import annotations

import asyncio
import http.client
import ipaddress
import json
import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Iterable
from urllib.parse import urlencode

from . import builds
from .farm_analyzer import OBJECTIVES

READ, TASK, RAW, RAW_FLAGGED = "read", "task", "raw", "raw-flagged"
RISKS = (READ, TASK, RAW, RAW_FLAGGED)
ACTION_RISKS = (TASK, RAW, RAW_FLAGGED)

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765


class ToolError(Exception):
    """A tool could not run: bad input, a refusal or an unreachable bot.

    The message is safe to show the model and the person."""


# -- Reaching the running bot ------------------------------------------------

Backend = Callable[..., Awaitable[tuple[int, str, bytes]]]


class LoopbackDashboard:
    """HTTP to the running bot's dashboard on loopback, as the dashboard
    page itself talks to it.

    Only the dashboard's read routes and its two control routes are
    allowed; anything else is refused before a connection is made. A POST
    carries JSON and a loopback Host header and no Origin, which the
    server accepts from a same-machine client (web_server's Host and
    Origin checks)."""

    ROUTES = frozenset({
        ("GET", "/api/state"), ("GET", "/api/knowledge"), ("GET", "/metrics"),
        ("POST", "/api/task"), ("POST", "/api/action"),
    })

    def __init__(self, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT,
                 timeout: float = 30.0):
        if not is_loopback(host):
            raise ValueError("the dashboard only listens on loopback; "
                             f"{host!r} is not a loopback address")
        self.host, self.port, self.timeout = host, int(port), float(timeout)

    async def __call__(self, method: str, path: str, *,
                       query: dict[str, Any] | None = None,
                       data: dict[str, Any] | None = None) -> tuple[int, str, bytes]:
        if (method, path) not in self.ROUTES:
            raise ToolError(f"{method} {path} is not a controls route")
        # A thread, so a caller on the bot's own event loop never blocks
        # the loop that answers it.
        return await asyncio.to_thread(self._request, method, path, query, data)

    def _request(self, method: str, path: str, query: dict[str, Any] | None,
                 data: dict[str, Any] | None) -> tuple[int, str, bytes]:
        target = path + ("?" + urlencode(query) if query else "")
        body = None if data is None else json.dumps(data).encode()
        headers = {"Host": "localhost", "Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        connection = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
        try:
            connection.request(method, target, body, headers)
            response = connection.getresponse()
            raw = response.read(32 * 1024 * 1024)
            return response.status, response.getheader("Content-Type", ""), raw
        except TimeoutError as error:
            raise ToolError(f"the bot's dashboard gave no answer within "
                            f"{self.timeout:g} s") from error
        except OSError as error:
            raise ToolError(f"cannot reach the bot's dashboard at "
                            f"{self.host}:{self.port}: {error}") from error
        finally:
            connection.close()


def is_loopback(host: str | None) -> bool:
    if not host:
        return False
    if host.casefold() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


async def _json(backend: Backend, method: str, path: str, **options) -> Any:
    status, _, raw = await backend(method, path, **options)
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        if status == 200:
            raise ToolError("the dashboard sent an answer that is not JSON") from None
        body = {"error": raw.decode("utf-8", "replace")[:500]}
    if status != 200:
        error = body.get("error") if isinstance(body, dict) else None
        raise ToolError(str(error or f"the dashboard answered HTTP {status}"))
    return body


async def _state(backend: Backend, *sections: str) -> dict[str, Any]:
    snapshot = await _json(backend, "GET", "/api/state",
                           query={"include": ",".join(sections)})
    if not isinstance(snapshot, dict):
        raise ToolError("the dashboard sent an unexpected state")
    return {key: snapshot.get(key) for key in sections}


# -- Input validation (the JSON Schema subset the tools use) -----------------

def validate(schema: dict[str, Any], value: Any, where: str = "arguments") -> None:
    """Raise ToolError naming the first part of ``value`` ``schema`` refuses."""
    kinds = schema.get("type")
    if kinds is not None:
        kinds = kinds if isinstance(kinds, list) else [kinds]
        if not any(_is_type(value, kind) for kind in kinds):
            raise ToolError(f"{where}: expected {' or '.join(kinds)}")
    if "enum" in schema and value not in schema["enum"]:
        raise ToolError(f"{where}: must be one of "
                        + ", ".join(json.dumps(item) for item in schema["enum"]))
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0):
            raise ToolError(f"{where}: must not be empty"
                            if schema["minLength"] == 1 else
                            f"{where}: at least {schema['minLength']} characters")
        if len(value) > schema.get("maxLength", len(value)):
            raise ToolError(f"{where}: at most {schema['maxLength']} characters")
        if "pattern" in schema and not re.search(schema["pattern"], value):
            raise ToolError(f"{where}: must match {schema['pattern']}")
        if schema.get("format") == "regex":
            try:
                re.compile(value)
            except re.error as error:
                raise ToolError(f"{where}: not a valid regular expression: {error}") from None
    if _is_type(value, "number"):
        if "minimum" in schema and value < schema["minimum"]:
            raise ToolError(f"{where}: must be at least {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            raise ToolError(f"{where}: must be at most {schema['maximum']}")
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            raise ToolError(f"{where}: needs at least {schema['minItems']} item(s)")
        if len(value) > schema.get("maxItems", len(value)):
            raise ToolError(f"{where}: at most {schema['maxItems']} items")
        if "items" in schema:
            for index, item in enumerate(value):
                validate(schema["items"], item, f"{where}[{index}]")
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        for name in schema.get("required", ()):
            if name not in value:
                raise ToolError(f"{where}.{name}: is required")
        if schema.get("additionalProperties") is False:
            extra = sorted(set(value) - set(properties))
            if extra:
                raise ToolError(f"{where}: unknown field(s) {', '.join(extra)}")
        for name, needs in schema.get("dependentRequired", {}).items():
            if name in value:
                for other in needs:
                    if other not in value:
                        raise ToolError(f"{where}.{other}: is required with {name}")
        for name, item in value.items():
            if name in properties:
                validate(properties[name], item, f"{where}.{name}")
    if "anyOf" in schema:
        errors = []
        for option in schema["anyOf"]:
            try:
                validate(option, value, where)
                break
            except ToolError as error:
                errors.append(str(error))
        else:
            raise ToolError(schema.get("x-anyOf-error") or "; or ".join(errors))


def _is_type(value: Any, kind: str) -> bool:
    if kind == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return isinstance(value, {"string": str, "boolean": bool, "array": list,
                              "object": dict, "null": type(None)}[kind])


# -- Tools ---------------------------------------------------------------------

Handler = Callable[[Backend, dict[str, Any]], Awaitable[Any]]


@dataclass(frozen=True)
class Tool:
    name: str
    title: str
    description: str
    risk: str
    handler: Handler
    properties: dict[str, Any] = field(default_factory=dict)
    required: tuple[str, ...] = ()
    extra_schema: dict[str, Any] = field(default_factory=dict)
    # The dashboard route an action tool posts to ("task" or "action") and
    # the ``type`` it sends; empty for read tools.
    endpoint: str = ""
    kind: str = ""

    @property
    def schema(self) -> dict[str, Any]:
        return {"type": "object", "properties": self.properties,
                **({"required": list(self.required)} if self.required else {}),
                "additionalProperties": False, **self.extra_schema}

    def annotations(self) -> dict[str, Any]:
        """MCP tool annotations (hints for the client's permission prompt)."""
        read = self.risk == READ
        return {"title": self.title, "readOnlyHint": read,
                "destructiveHint": self.risk == RAW_FLAGGED,
                "idempotentHint": read,
                # Actions play in a live world other players share.
                "openWorldHint": not read}

    def mcp(self) -> dict[str, Any]:
        return {"name": self.name, "title": self.title,
                "description": f"[{self.risk}] {self.description}",
                "inputSchema": self.schema, "annotations": self.annotations(),
                "_meta": {"atrinik/risk": self.risk}}

    def openai(self) -> dict[str, Any]:
        return {"type": "function", "function": {
            "name": self.name, "description": f"[{self.risk}] {self.description}",
            "parameters": self.schema}}


# Schema pieces.
def _string(description: str, **more) -> dict[str, Any]:
    return {"type": "string", "description": description, **more}


def _integer(description: str, **more) -> dict[str, Any]:
    return {"type": "integer", "description": description, **more}


NON_BLANK = r"\S"
TAG = _integer("The item's tag (a number) from get_inventory.")
GROUND_TAG = _integer("The ground item's tag from get_inventory's 'ground' list "
                      "(items under her feet).")
COMBAT_OPTIONS = {
    "until_level": _integer("Stop once her level reaches this; 0 means no level limit.",
                            minimum=0, maximum=115),
    "combat_skill": _string("Optional combat skill to train while fighting "
                            "(a skill name from get_state's skills)."),
    "combat_spell": _string("Optional spell to fight with (a spell name she knows)."),
    "combat_skill_until_level": _integer(
        "Train combat_skill only until it reaches this level; 0 means no limit.",
        minimum=0, maximum=115),
}
PATTERNS = {"type": "array", "minItems": 1, "maxItems": 50,
            "items": {"type": "string", "minLength": 1, "format": "regex"}}


def _read(name, title, description, handler, properties=None) -> Tool:
    return Tool(name, title, description, READ, handler, properties or {})


def _post(endpoint: str, kind: str) -> Handler:
    path = f"/api/{endpoint}"

    async def handler(backend: Backend, args: dict[str, Any]) -> Any:
        # Validated against the schema first, so ``type`` cannot be smuggled.
        return await _json(backend, "POST", path, data={**args, "type": kind})
    return handler


def _action(endpoint, kind, name, title, risk, description, properties=None,
            required=(), **extra) -> Tool:
    return Tool(name, title, description, risk, _post(endpoint, kind),
                properties or {}, tuple(required), extra, endpoint, kind)


# Read handlers.
STATE_SECTIONS = (
    "phase", "connected", "character", "party", "server_release", "build",
    "uptime", "stats", "level_progress", "target", "conditions", "economy",
    "protections", "skills", "task", "last_task", "engine_error",
    "current_action", "interface", "alerts", "interpreter", "map")


async def get_state(backend: Backend, args: dict[str, Any]) -> Any:
    state = await _state(backend, *STATE_SECTIONS)
    game_map = state.get("map") or {}
    # The tile grid is get_view's.
    state["map"] = {key: value for key, value in game_map.items() if key != "tiles"}
    return state


async def get_view(backend: Backend, args: dict[str, Any]) -> Any:
    state = await _state(backend, "map", "target")
    game_map = state.get("map") or {}
    tiles, player = [], None
    for tile in game_map.get("tiles") or ():
        if tile.get("player"):
            player = {"x": tile.get("x"), "y": tile.get("y")}
        objects = [obj for obj in tile.get("objects") or () if obj.get("name")]
        if objects and not tile.get("fogged"):
            tiles.append({"x": tile.get("x"), "y": tile.get("y"), "objects": [
                {"name": obj["name"],
                 **({"target_id": obj["target_id"], "friendly": obj.get("friendly"),
                     "hp": obj.get("hp")} if obj.get("target_id") else {})}
                for obj in objects]})
    return {"map": {key: game_map.get(key) for key in
                    ("name", "path", "region", "width", "height", "x", "y")},
            "player": player, "target": state.get("target"),
            "tiles": tiles}


async def get_inventory(backend, args):
    return await _state(backend, "inventory", "ground")


async def get_equipment(backend, args):
    return (await _state(backend, "equipment"))["equipment"]


async def get_quests(backend, args):
    return await _state(backend, "quests_loaded", "quests", "quest_journal", "unlocks")


async def get_knowledge(backend, args):
    # The dashboard's own knowledge reader: her observations, and her facts
    # with the interpreter's unconfirmed ones (parser "llm/...") among them.
    query = {"limit": args.get("limit", 20), "fact_limit": args.get("fact_limit", 50)}
    if args.get("kind"):
        query["kind"] = args["kind"]
    if args.get("fact_kind"):
        query["fact_kind"] = args["fact_kind"]
    return await _json(backend, "GET", "/api/knowledge", query=query)


async def get_metrics(backend, args):
    status, _, raw = await backend("GET", "/metrics")
    if status != 200:
        raise ToolError(f"the dashboard answered HTTP {status}")
    result: dict[str, Any] = {"prometheus": raw.decode("utf-8", "replace")}
    if args.get("trends"):
        result["trends"] = (await _state(backend, "trends"))["trends"]
    return result


async def get_recent_activity(backend, args):
    limit = args.get("limit", 20)
    state = await _state(backend, "actions", "decisions", "messages", "post_mortems",
                         "current_action")
    return {"current_action": state["current_action"],
            **{key: (state[key] or [])[-limit:]
               for key in ("actions", "decisions", "messages")},
            "post_mortems": (state["post_mortems"] or [])[:3]}


async def get_farming(backend, args):
    # farming_analysis holds the build panel ("build") and her savebed.
    return await _state(backend, "farming_analysis", "farm_spots")


async def get_routes(backend, args):
    return await _state(backend, "navigation_spots", "route_blocks", "route_learned",
                        "route_shadow", "dialogue_edges", "key_hunts")


LEG = {"type": "object", "additionalProperties": False, "required": ["zone"],
       "properties": {
           "zone": _string("Authored map path to farm, e.g. a 'path' from get_routes' "
                           "navigation_spots or get_farming's farm_spots.",
                           pattern="^/"),
           "target": _string("Optional monster-name regular expression; empty farms "
                             "anything hostile.", format="regex")}}

TOOLS: tuple[Tool, ...] = (
    # Reads.
    _read("get_state", "Her state",
          "Sera's current state: connection phase, stats, level, HP/SP, target, "
          "money, protections, skills, current and last task, engine errors, the "
          "open dialog (interface) and its links, alerts, and the map she is on. "
          "Call this first; never guess her state.", get_state),
    _read("get_view", "Her view",
          "The tiles around her with the monsters, players and objects on them, in "
          "view coordinates (0,0 is the top-left of her view). Use these x,y for "
          "act_move.", get_view),
    _read("get_inventory", "Inventory",
          "Everything she carries (with tags, applied/locked flags) and the items "
          "under her feet ('ground'). Tags here are what item actions need.",
          get_inventory),
    _read("get_equipment", "Equipment",
          "Her worn gear by family, its effective stats and where another choice "
          "would score better.", get_equipment),
    _read("get_quests", "Quests",
          "Every formal quest with its status, parts, objectives and suggested "
          "level, her quest journal, and the unlocks quests give. Quest names here "
          "are what task_quest takes.", get_quests),
    _read("get_knowledge", "Knowledge",
          "What she has learned: her observation ledger and her facts, including "
          "the offline interpreter's unconfirmed facts (parser 'llm/...'), which "
          "are guesses, not truth.", get_knowledge, {
              "kind": _string("Only observations of this source kind (see 'counts')."),
              "limit": _integer("Newest observations to return.", minimum=1, maximum=200),
              "fact_kind": _string("Only facts of this kind (see 'fact_counts')."),
              "fact_limit": _integer("Newest facts to return.", minimum=1, maximum=200),
          }),
    _read("get_metrics", "Metrics",
          "Her Prometheus metrics (activity counters and live gauges), and with "
          "trends=true a day of trend buckets.", get_metrics, {
              "trends": {"type": "boolean", "description": "Also return the day's trends."}}),
    _read("get_recent_activity", "Recent activity",
          "Her newest actions, decisions (what she chose and why), game messages, "
          "and her latest death post-mortems.", get_recent_activity, {
              "limit": _integer("Newest entries per list (default 20).",
                                minimum=1, maximum=200)}),
    _read("get_farming", "Farming",
          "The farming analyzer's ranking for her objective, the spot she farms and "
          "why, measured yield, farm spots (ids for task_farm_circuit) and her "
          "build choices.", get_farming),
    _read("get_routes", "Routes",
          "Named navigation spots (destinations for task_navigate), the owner's "
          "route blocks, routes she learned, the shadow router, voyages and "
          "quest-gated exits, and key hunts.", get_routes),

    # Tasks (/api/task): each replaces her current task.
    _action("task", "stop", "task_stop", "Stop", TASK,
            "Stop every task. She only keeps herself alive (heals, eats) until a "
            "new task starts; the stop survives a restart."),
    _action("task", "autoplay", "task_autoplay", "Start autoplay", TASK,
            "Start autoplay: she plays on her own, questing and farming, until the "
            "level given.", {
                "until_level": _integer("Stop at this level (default 115).",
                                        minimum=1, maximum=115)}),
    _action("task", "quest", "task_quest", "Run a quest", TASK,
            "Run one formal quest by name, or 'all' for every formal quest in the "
            "recommended order.", {
                "name": _string("A quest name from get_quests, or 'all'.",
                                minLength=1)}, ["name"]),
    _action("task", "navigate", "task_navigate", "Go somewhere", TASK,
            "Walk to an authored map, optionally to one tile on it.", {
                "destination": _string("Authored map path, e.g. a navigation spot's "
                                       "'path' from get_routes.", pattern="^/"),
                "x": _integer("Optional tile x on that map (with y).", minimum=0),
                "y": _integer("Optional tile y on that map (with x).", minimum=0)},
            ["destination"], dependentRequired={"x": ["y"], "y": ["x"]}),
    _action("task", "farm", "task_farm", "Farm here or on a map", TASK,
            "Farm monsters on one map (walking there first if zone is a map path), "
            "or here when zone is empty.", {
                "zone": _string("Authored map path to farm; empty farms where she is.",
                                pattern="^(/|$)"),
                "target": _string("Monster name to hunt; empty hunts anything hostile."),
                "item": _string("Item to collect from kills; empty for none."),
                "quantity": _integer("How many of item to collect.", minimum=1),
                **COMBAT_OPTIONS}),
    _action("task", "farm_circuit", "task_farm_circuit", "Farm a circuit", TASK,
            "Farm a circuit of maps in turn: either an analyzer spot by id (from "
            "get_farming's farm_spots) or your own legs.", {
                "analyzer_spot": _string("A farm spot 'id' from get_farming; its "
                                         "ranked legs are used.", minLength=1),
                "legs": {"type": "array", "minItems": 1, "maxItems": 20, "items": LEG,
                         "description": "The maps to farm in turn."},
                "dwell_seconds": {"type": "number", "minimum": 1, "maximum": 3600,
                                  "description": "Seconds per leg (default 90)."},
                "clear_hostile_route": {"type": "boolean", "description":
                                        "Fight hostiles blocking the way between legs."},
                **COMBAT_OPTIONS},
            anyOf=[{"required": ["analyzer_spot"]}, {"required": ["legs"]}],
            **{"x-anyOf-error": "give analyzer_spot or legs"}),
    _action("task", "sell_junk", "task_sell_junk", "Sell junk", TASK,
            "Sell carried items whose names match the patterns. She must stand on "
            "a shop floor.", {
                "merchant": _string("Task label (default 'shop-floor')."),
                "patterns": {**PATTERNS, "description":
                             "Item-name regular expressions to sell."}},
            ["patterns"]),
    _action("task", "sell_items", "task_sell_items", "Sell items", TASK,
            "Sell the given carried items by tag. She must stand on a shop floor.", {
                "merchant": _string("Task label (default 'shop-floor')."),
                "tags": {"type": "array", "minItems": 1, "maxItems": 100,
                         "items": {"type": "integer"},
                         "description": "Item tags from get_inventory."}},
            ["tags"]),
    _action("task", "bank", "task_bank", "Bank money", TASK,
            "Deposit money with a banker NPC near her.", {
                "banker": _string("The banker NPC's name.", pattern=NON_BLANK),
                "amount": _string("What to deposit: 'all' (default) or an amount "
                                  "such as '5 gold'.", minLength=1)},
            ["banker"]),
    _action("task", "deposit", "task_deposit", "Store items", TASK,
            "Put carried items matching the patterns into a storage container "
            "near her.", {
                "container": _string("The container's name.", pattern=NON_BLANK),
                "patterns": {**PATTERNS, "description":
                             "Item-name regular expressions to store."}},
            ["container", "patterns"]),
    _action("task", "retrieve", "task_retrieve", "Take out stored items", TASK,
            "Take items matching the patterns out of a storage container near her.", {
                "container": _string("The container's name.", pattern=NON_BLANK),
                "patterns": {**PATTERNS, "description":
                             "Item-name regular expressions to take."}},
            ["container", "patterns"]),

    # Settings (/api/action): they change what autoplay chooses.
    _action("action", "farm_objective", "set_farm_objective", "Farming objective", TASK,
            "Choose what farming optimises for; autoplay ranks spots by it.", {
                "objective": {"type": "string", "enum": list(OBJECTIVES),
                              "description": "; ".join(f"{key}: {label}"
                                                       for key, label in OBJECTIVES.items())}},
            ["objective"]),
    _action("action", "build_choice", "set_build_choice", "Build choice", TASK,
            "Choose her build (gear and spells) for one farm spot or for every spot; "
            "'auto' lets her choose.", {
                "build": {"type": "string", "enum": list(builds.CHOICES),
                          "description": "; ".join(
                              [f"{builds.AUTO}: she chooses"] +
                              [f"{name}: {build.label}"
                               for name, build in builds.BUILDS.items()])},
                "spot": _string(f"A farm spot path from get_farming, or "
                                f"'{builds.EVERY_SPOT}' (default) for every spot.")},
            ["build"]),
    _action("action", "retry_learn", "retry_learn", "Retry learning", TASK,
            "Retry an errand to learn a spell that gave up (see get_farming's build "
            "status).", {
                "spell": _string("The spell to retry; empty retries every one.")}),

    # Raw actions (/api/action).
    _action("action", "chat", "act_chat", "Say", RAW_FLAGGED,
            "Say something aloud in game. Other players nearby see it.", {
                "text": _string("What to say.", pattern=NON_BLANK, maxLength=500)},
            ["text"]),
    _action("action", "command", "act_command", "Type a command", RAW_FLAGGED,
            "Type one game command as a player would, e.g. '/talk 1 hello' or "
            "'/version'. Some commands talk to other players.", {
                "command": _string("The command line.", pattern=NON_BLANK,
                                   maxLength=500)},
            ["command"]),
    _action("action", "apply", "act_apply", "Apply item", RAW,
            "Apply (use, wear, wield or open) a carried item.", {"tag": TAG}, ["tag"]),
    _action("action", "apply_ground", "act_apply_ground", "Apply ground item", RAW,
            "Apply an item under her feet (a lever, door, container...).",
            {"tag": GROUND_TAG}, ["tag"]),
    _action("action", "examine", "act_examine", "Examine item", RAW,
            "Examine a carried item; the result arrives as a game message "
            "(get_recent_activity).", {"tag": TAG}, ["tag"]),
    _action("action", "lock", "act_lock", "Lock item", RAW,
            "Toggle the lock on a carried item (locked items are never sold or "
            "dropped).", {"tag": TAG}, ["tag"]),
    _action("action", "drop", "act_drop", "Drop item", RAW_FLAGGED,
            "Drop a whole carried stack on the floor. Others can take it: it can be "
            "lost. Applied or locked items are refused.", {"tag": TAG}, ["tag"]),
    _action("action", "pickup", "act_pickup", "Pick up", RAW,
            "Pick up an item under her feet.", {
                "tag": GROUND_TAG,
                "quantity": _integer("How many; 0 or absent takes the whole stack.",
                                     minimum=0)},
            ["tag"]),
    _action("action", "move", "act_move", "Move", RAW,
            "Walk to a tile in her view (view coordinates from get_view).", {
                "x": _integer("View x.", minimum=0), "y": _integer("View y.", minimum=0)},
            ["x", "y"]),
    _action("action", "dialog", "act_dialog", "Choose dialog link", RAW,
            "Choose a link in the open NPC dialog by its index in get_state's "
            "interface.links (0 is the first).", {
                "index": _integer("The link's index.", minimum=0)}, ["index"]),
    _action("action", "combat", "act_combat", "Combat mode", RAW,
            "Turn combat mode on or off; while on she attacks her target.", {
                "enabled": {"type": "boolean", "description": "true for on."}},
            ["enabled"]),
    _action("action", "refresh_quests", "act_refresh_quests", "Refresh quests", RAW,
            "Ask the server for her quest list again."),
)

_BY_NAME = {tool.name: tool for tool in TOOLS}


def tools(risks: Iterable[str] | None = None) -> list[Tool]:
    """The tools, optionally only those with one of ``risks``."""
    wanted = None if risks is None else set(risks)
    if wanted is not None and wanted - set(RISKS):
        raise ValueError(f"unknown risk flag(s): {', '.join(sorted(wanted - set(RISKS)))}")
    return [tool for tool in TOOLS if wanted is None or tool.risk in wanted]


def tool(name: str) -> Tool:
    try:
        return _BY_NAME[name]
    except KeyError:
        raise ToolError(f"unknown tool {name!r}") from None


def openai_tools(risks: Iterable[str] | None = None) -> list[dict[str, Any]]:
    """OpenAI-compatible function-tool specs, optionally filtered by risk."""
    return [item.openai() for item in tools(risks)]


def mcp_tools(risks: Iterable[str] | None = None) -> list[dict[str, Any]]:
    return [item.mcp() for item in tools(risks)]


async def run(name: str, args: dict[str, Any] | None, backend: Backend) -> Any:
    """Validate ``args`` against the tool's schema, then run its handler.

    Raises ToolError for an unknown tool, invalid input, or the dashboard's
    refusal (its error message)."""
    item = tool(name)
    args = {} if args is None else args
    validate(item.schema, args)
    return await item.handler(backend, args)
