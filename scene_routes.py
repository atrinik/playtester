"""The dashboard's drawn map over HTTP: read-only, for web_static/drawn_map.js.

`/api/scene` is polled a few times a second and answered from memory. The
rest is asked for once by each page and read in a thread, off the loop.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import parse_qs

from .face_images import FaceImages
from .scene_feed import SceneFeed

# The built scene of atrinik/web-client, which CMake puts there.
WATCH = Path(__file__).with_name("web_static") / "watch"
TYPES = {".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
         ".wasm": "application/wasm", ".txt": "text/plain; charset=utf-8"}
_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
# The build puts a hash of the content in these names, so they may be kept.
_HASHED = re.compile(r".+-[A-Za-z0-9_-]{8}\.(js|wasm)")
_FOREVER = "public, max-age=31536000, immutable"


class Answer(NamedTuple):
    status: int
    body: bytes
    content_type: str = "text/plain; charset=utf-8"
    cache: str = "no-store"


def _number(query: dict[str, list[str]], name: str) -> int | None:
    value = (query.get(name) or [""])[0]
    return int(value) if re.fullmatch(r"[0-9]{1,15}", value) else None


async def answer(path: str, query: str, feed: SceneFeed | None,
                 faces: FaceImages) -> Answer | None:
    """What a GET of the drawn map gets; None if it is not one of its own."""
    if path == "/api/scene":
        if feed is None:
            return Answer(404, b"no scene\n")
        asked: dict[str, Any] = parse_qs(query)
        return Answer(200, feed.since(_number(asked, "epoch"), _number(asked, "after")),
                      "application/octet-stream")
    if path in ("/api/scene/bmaps", "/api/scene/anims"):
        try:
            lists = await asyncio.to_thread(faces.server_lists)
        except (OSError, ValueError):
            return Answer(404, b"no content bundle\n")
        return Answer(200, lists[path.endswith("anims")])
    if path.startswith("/watch/"):
        name = path[len("/watch/"):]
        content_type = TYPES.get(Path(name).suffix)
        if content_type is None or not _NAME.fullmatch(name):
            return Answer(404, b"no such file\n")
        try:
            body = await asyncio.to_thread((WATCH / name).read_bytes)
        except OSError:
            return Answer(404, b"no such file\n")
        return Answer(200, body, content_type,
                      _FOREVER if _HASHED.fullmatch(name) else "no-store")
    return None
