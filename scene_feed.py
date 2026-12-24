"""What the dashboard's drawn map is made of: the server's own packets.

The page draws her surroundings with the web client's scene (docs/LIVE_MAP.md),
which reads the same packets the bot does. So the bot hands them on as they
came and builds nothing for the page: a page that keeps up gets the packets
since its last poll, and only one that has just opened, or fell behind, a key
frame, which is her present map written as one packet of a new map.

Everything here runs on the event loop: `publish` for each map packet, so it
only keeps references, and `since` for each poll of an open page.
"""

from __future__ import annotations

import struct
import time
from collections import deque
from typing import Callable

from . import constants as c
from .model import MapState, Tile

MAGIC = b"ASF1"
# A page that was away for longer than this holds gets a key frame.
MAX_BYTES = 512 * 1024
MAX_RECORDS = 4096
FROM_THE_START = 0x01

_MAP_TIME = 5
_LIGHT = struct.Struct(">7h")


def record(command: int, body: bytes) -> bytes:
    """One packet as the web client's gateway records them."""
    return struct.pack(">BI", command, len(body)) + body


def _text(value: str) -> bytes:
    return value.encode("utf-8", "replace").replace(b"\0", b"") + b"\0"


def _tile(x: int, y: int, tile: Tile) -> bytes:
    """One tile as the server would send it whole."""
    objects = [obj.wire for layer, obj in tile.objects.items()
               if obj.wire and layer not in tile.unlisted]
    if not (objects or tile.fog_told or tile.support_height or any(tile.darkness)
            or tile.local_wire or tile.occluder_wire):
        return b""
    place = x << 11 | y << 6
    mask = c.MAP2_MASK_SUPPORT_HEIGHT | c.MAP2_MASK_LIGHT_LEVEL | c.MAP2_MASK_LIGHT_LEVEL_MORE
    fog = b""
    if tile.fogged or tile.fog_told:
        mask |= c.MAP2_MASK_FOW
        fog = b"\1" if tile.fogged else b"\0"
    extra = ((c.MAP_EXT_LOCAL_LIGHT if tile.local_wire else 0) |
             (c.MAP_EXT_OCCLUDER if tile.occluder_wire else 0))
    parts = [struct.pack(">Hh", place | mask, tile.support_height), fog,
             _LIGHT.pack(*tile.darkness), bytes((len(objects),)), *objects,
             bytes((extra,)), tile.local_wire, tile.occluder_wire]
    if tile.fogged and tile.cleared:
        # The server took it out of sight and lists it afresh next time.
        parts.append(struct.pack(">H", place | c.MAP2_MASK_CLEAR))
    return b"".join(parts)


def key_frame(m: MapState) -> bytes:
    """Her present map as the body of one MAP packet for a new map. It may be
    longer than the server's own, which come in parts."""
    levels = []
    for depth, tiles in sorted(m.level_tiles.items()):
        body = b"".join(_tile(x, y, tile) for (x, y), tile in tiles.items())
        levels.append(struct.pack(">bI", depth, len(body)) + body)
    x, y = m.world_x, m.world_y
    return b"".join((
        bytes((c.MAP_NEW,)), _text(m.name), _text(m.music), _text(m.weather), b"\0\0",
        _text(m.region), _text(m.region_longname), _text(m.raw_path),
        # The map's real size came once, long ago; the page only checks that
        # she is inside of it.
        bytes((min(x + 1, 255), min(y + 1, 255), x, y, m.player_sub_layer)), b"\0\0",
        bytes((len(levels),)), *levels))


class SceneFeed:
    """The packets of her surroundings since a while ago, for pages to follow."""

    def __init__(self, clock: Callable[[], float] = time.time):
        self._clock = clock
        # Another one with every connection of hers and every start of the bot.
        self._epoch = int(clock()) & 0xFFFFFFFF
        self._records: deque[bytes] = deque()
        self._bytes = 0
        self._end = 0
        self._staged: list[bytes] = []
        self._staged_sky: dict[int, bytes] = {}
        self._sky: dict[int, bytes] = {}
        self._time: tuple[int, int, float] | None = None
        self._map: MapState | None = None

    def reset(self) -> None:
        """A new connection: nothing of the old one goes on."""
        self._epoch = (self._epoch + 1) & 0xFFFFFFFF
        self._records.clear()
        self._bytes = self._end = 0
        self._staged = []
        self._staged_sky = {}
        self._sky = {}
        self._time = self._map = None

    def sky(self, command: int, body: bytes) -> None:
        """Sun and moon, or the roofs: they belong to the next map update."""
        self._staged_sky[command] = record(command, body)

    def time(self, seconds: int, millis_per_minute: int) -> None:
        """The game's time, as the server just told it."""
        self._time = (seconds, millis_per_minute, self._clock())
        self._add(self._clock_record())

    def part(self, body: bytes, *, first: bool) -> None:
        """A packet of a map update that is not complete yet."""
        if first:
            self._staged = []
        self._staged.append(record(c.C_MAP, body))

    def publish(self, body: bytes, m: MapState, *, first: bool) -> None:
        """The last packet of a map update, whose result is `m`: from now on
        pages see it. Never between the update and this may another task run."""
        self.part(body, first=first)
        for each in (*self._staged_sky.values(), *self._staged):
            self._add(each)
        self._sky.update(self._staged_sky)
        self._staged, self._staged_sky, self._map = [], {}, m

    def _add(self, each: bytes) -> None:
        self._records.append(each)
        self._bytes += len(each)
        self._end += 1
        while self._bytes > MAX_BYTES or len(self._records) > MAX_RECORDS:
            self._bytes -= len(self._records.popleft())

    def _clock_record(self) -> bytes:
        if self._time is None:
            return b""
        seconds, millis, at = self._time
        if millis > 0:
            seconds += int(max(0.0, self._clock() - at) * 60_000 / millis)
        return record(c.C_MAPSTATS, struct.pack(">BQI", _MAP_TIME, seconds, millis))

    def since(self, epoch: int | None, after: int | None) -> bytes:
        """The body of GET /api/scene: what came after record `after` of
        `epoch`, or everything from a key frame on for a page that has not
        kept up."""
        m = self._map
        flags, records = 0, b""
        if m is None:
            # Not in the game yet, or no map since she connected.
            m = MapState(width=0, height=0)
        elif (epoch == self._epoch and after is not None
                and self._end - len(self._records) <= after <= self._end):
            skip = after - (self._end - len(self._records))
            records = b"".join(list(self._records)[skip:]) if after < self._end else b""
        else:
            flags = FROM_THE_START
            records = b"".join((self._clock_record(), *self._sky.values(),
                                record(c.C_MAP, key_frame(m))))
        path = m.path.encode("utf-8", "replace")
        return b"".join((MAGIC, struct.pack(
            ">IIBBBBBH", self._epoch, self._end, flags, m.width, m.height,
            m.world_x, m.world_y, len(path)), path, records))
