#!/usr/bin/env python3
"""Prompt sizes of Sera's chat turns, before and after staged turns
(docs/CHAT.md, "Staged turns").

Runs representative turns through the real ``sera_chat.SeraChat`` with a
scripted gateway and a synthetic dashboard (shaped like a live one: a
level-60 character with a full inventory, a long task trace and many
navigation spots; no real data), and prints each request's size in
characters and estimated tokens (characters / 4, as docs/CHAT.md counts).

"before" is the same code with the v1.179.0 context: every full tool spec
on every request, reads passed on as they are (cut to 4,000 characters),
no condense, and the 10,000-character history with recall on too. Only
the system prompt's one added line differs.

    PYTHONPATH=build/playtester/python python3 scripts/chat_prompt_sizes.py
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from atrinik_bot.compatibility import configure_cached_bundle, default_cache_root, load_lock

# The pinned content tools the package imports (as the test runner does).
configure_cached_bundle(default_cache_root(), load_lock())

from atrinik_bot import embeddings, sera_chat  # noqa: E402
from atrinik_bot.client import AtrinikClient, ClientConfig  # noqa: E402
from atrinik_bot.navigation import MapNode, WorldGraph  # noqa: E402

SESSION = "0123456789abcdef"


def synthetic_state() -> dict:
    """A dashboard state shaped like a live one, with made-up values."""
    item = {"quantity": 1, "face_id": 700, "face": "dagger.101", "weight": 1.2,
            "type": 15, "quality": 100, "condition": 100, "identified": True,
            "required_level": 0, "applied": False, "locked": False, "magical": False,
            "cursed": False, "damned": False, "unpaid": False, "trapped": False,
            "equipped": False, "extra": {"apply_action": 0}}
    return {
        "phase": "playing", "connected": True, "character": "Sera", "party": "",
        "server_release": "5.128.0", "uptime": 63442.61, "engine_error": None,
        "stats": {"level": 60, "hp": 514, "maxhp": 514, "sp": 222, "maxsp": 222,
                  "exp": 130831917, "wc": 56, "ac": 97, "dam": 102, "food": 369,
                  "speed": 0.1, "weapon_speed": 2.25, "regen_hp": 1.3},
        "level_progress": {"experience": 130831917, "next_experience": 135300000,
                           "progress_percent": 37.1},
        "target": {"id": 0, "name": "", "combat": False, "hp": 0},
        "protections": {name: 10 * (index % 6) for index, name in enumerate(
            ("impact", "slash", "cleave", "pierce", "fire", "cold", "electricity",
             "poison", "acid", "magic", "drain", "slow", "confusion"))},
        "skills": [{"name": f"skill {index}", "level": 60 - index * 3,
                    "experience": 74404872 - index, "level_experience": 73900000,
                    "next_experience": 78200000, "progress_percent": 11.7}
                   for index in range(14)],
        "task": {"name": "autoplay:level-115", "status": "running", "error": "",
                 "started_at": 1797464362.08, "trace": [
                     {"depth": depth, "name": f"step-{depth}:/world/map_{depth}",
                      "class": "NavigateTask", "status": "running", "error": "",
                      "detail": "route edges 21 · leg 1/1 · combat L45 · +1,138,666 XP"}
                     for depth in range(6)]},
        "map": {"name": "Wolf Woods", "path": "/world/woods_2", "region": "woods",
                "x": 12, "y": 9},
        "inventory": [{**item, "tag": 3_000_000 + index,
                       "name": f"item number {index} of the bag"} for index in range(120)],
        "ground": [],
        "navigation_spots": [{"id": f"spot-{index}", "name": f"Place {index}",
                              "path": f"/world/map_{index}", "x": index % 20,
                              "y": index % 17, "region": "world",
                              "note": "a named navigation spot"} for index in range(150)],
        "route_blocks": [], "route_learned": [], "route_shadow": {}, "dialogue_edges": [],
        "key_hunts": [],
    }


class Backend:
    """The dashboard's read routes over ``synthetic_state``."""

    def __init__(self, state: dict):
        self.state = state

    async def __call__(self, method, path, **options):
        if path == "/api/private-terms":
            return 200, "application/json", json.dumps(
                {"terms": ["exampleacct"], "map_paths": []}).encode()
        if path == "/api/state":
            sections = (options.get("query") or {}).get("include", "").split(",")
            return 200, "application/json", json.dumps(
                {key: self.state.get(key) for key in sections}).encode()
        return 200, "application/json", b'{"ok": true}'


def completion(content: str = "", calls: list[tuple[str, dict]] | None = None) -> bytes:
    message: dict = {"role": "assistant", "content": content,
                     "reasoning_content": "Thinking it over briefly."}
    if calls:
        message["tool_calls"] = [{"id": f"c{index}", "type": "function", "function": {
            "name": name, "arguments": json.dumps(args)}}
            for index, (name, args) in enumerate(calls)]
    return json.dumps({"choices": [{"message": message,
                                    "finish_reason": "tool_calls" if calls else "stop"}]}
                      ).encode()


class Gateway:
    """Scripted answers; a condense or summary request is answered apart."""

    def __init__(self):
        self.answers: list[bytes] = []
        self.requests: list[dict] = []

    def __call__(self, url, headers, body, timeout):
        request = json.loads(body)
        self.requests.append(request)
        system = request["messages"][0]["content"]
        if system == sera_chat.CONDENSE_PROMPT:
            return 200, completion("She is on Wolf Woods (/world/woods_2) at 12,9, HP "
                                   "514/514, autoplay running; 120 items, nothing cursed.")
        if system == sera_chat.SUMMARY_PROMPT:
            return 200, completion("The owner asked about her farming and her gear.")
        return 200, self.answers.pop(0) if self.answers else completion("Done.")


TURNS = [
    ("no tool, long conversation", "Thanks, that helps a lot!", [completion("Glad to help.")]),
    ("state and inventory", "What is she doing, and is anything in her bags worth selling?",
     [completion("", [("get_state", {}), ("get_inventory", {})]),
      completion("She is farming Wolf Woods; nothing worth selling.")]),
    ("walk proposal", "Walk her to Place 42.",
     [completion("", [("get_routes", {})]),
      completion("", [("propose_action", {"tool": "task_navigate",
                                          "args": {"destination": "/world/map_42"}})]),
      completion("I proposed the walk to Place 42; press Confirm.")]),
]


class Recall:
    """Embeddings on, with nothing near enough: only the history window and
    the offered tools change."""

    active = True

    def down(self):
        return False

    def search(self, *args, **kwargs):
        return []


async def run(mode: str, recall: bool) -> list[tuple[str, list[tuple[str, int]]]]:
    with tempfile.TemporaryDirectory() as directory:
        client = AtrinikClient(ClientConfig(character="Sera", account="exampleacct"))
        client._memory_path = Path(directory) / "memory.sqlite3"
        client.memory = None
        client.state.player_name = "Sera"
        client.load_character_memory("Sera")
        graph = WorldGraph()
        graph.nodes["/world/map_42"] = MapNode("/world/map_42", name="Place 42")
        gateway = Gateway()
        chat = sera_chat.SeraChat("http://gateway.test", client=client, graph=graph,
                                  transport=gateway)
        chat.loop = asyncio.get_running_loop()
        chat.server = SimpleNamespace(client=client, graph=graph)
        chat.backend = Backend(synthetic_state())
        memory = client._memory_store()
        for index in range(16):
            memory.append_sera_turn("Sera", SESSION, "owner" if index % 2 == 0 else "sera",
                                    f"Earlier message {index}: " + "about her farming and "
                                    "gear, " * 24, {}, at=10.0 + index)
        memory.set_sera_summary("Sera", SESSION, "The owner asked about her quests.", 0)
        patches = [patch.object(embeddings, "service",
                                lambda _client: Recall() if recall else
                                embeddings.OFF)]
        if mode == "before":
            patches += [
                patch.object(sera_chat, "tool_menu",
                             lambda embedded=True, picked=None: sera_chat.tool_specs(embedded)),
                patch.object(sera_chat.SeraChat, "prepare",
                             lambda self, name, arguments, result, *rest: result),
                patch.object(sera_chat, "HISTORY_RECALL_CHARS", sera_chat.HISTORY_CHARS)]
        results = []
        for patcher in patches:
            patcher.start()
        try:
            for label, text, answers in TURNS:
                gateway.answers = list(answers)
                start = len(gateway.requests)
                turn = memory.append_sera_turn("Sera", SESSION, "owner", text, {}, at=100.0)
                await asyncio.to_thread(chat.answer, sera_chat._Job("Sera", SESSION, turn,
                                                                     text))
                sizes = []
                for request in gateway.requests[start:]:
                    system = request["messages"][0]["content"]
                    stage = ("summary" if system == sera_chat.SUMMARY_PROMPT else
                             "condense" if system == sera_chat.CONDENSE_PROMPT else
                             "model")
                    sizes.append((stage, len(json.dumps(request, ensure_ascii=False))))
                results.append((label, sizes))
        finally:
            for patcher in reversed(patches):
                patcher.stop()
        return results


def tokens(chars: int) -> int:
    return round(chars / 4)


async def main() -> int:
    print(f"{'turn':32} {'recall':6} {'mode':6} {'requests':>8} {'largest':>8} "
          f"{'total':>7}  stages (tokens)")
    for recall in (False, True):
        before, after = await run("before", recall), await run("after", recall)
        for (label, old), (_, new) in zip(before, after):
            for mode, sizes in (("before", old), ("after", new)):
                stages = " ".join(f"{stage}:{tokens(size)}" for stage, size in sizes)
                print(f"{label:32} {'on' if recall else 'off':6} {mode:6} {len(sizes):8} "
                      f"{tokens(max(size for _, size in sizes)):8} "
                      f"{tokens(sum(size for _, size in sizes)):7}  {stages}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
