"""The dashboard's drawn map (docs/LIVE_MAP.md): the feed of her map's packets,
its routes, and the page's reading of them, on invented maps.

test_bot imports these cases, so the parallel runner (which loads only
test_bot) runs them too.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import struct
import subprocess
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock

from . import constants as c
from . import scene_feed, scene_routes
from .client import AtrinikClient, ClientConfig
from .face_images import FaceImages
from .model import MapState
from .protocol import Cursor
from .tasks import TaskEngine
from .web_server import WebControlServer
from .navigation import WorldGraph

STATIC = Path(__file__).with_name("web_static")
SEEN = c.MAP2_MASK_FOW


def thing(layer: int, face: int, name: bytes = b"", target: int = 0, height: int = 0) -> bytes:
    """One object of a tile."""
    flags = ((c.MAP_FLAG_NAME if name else 0) | (c.MAP_FLAG_MORE if target else 0)
             | (c.MAP_FLAG_HEIGHT if height else 0))
    parts = [struct.pack(">BHBB", layer, face, 0, flags)]
    if name:
        parts.append(name + b"\0ffffff\0")
    if height:
        parts.append(struct.pack(">h", height))
    if target:
        parts.append(struct.pack(">IIBB", c.MAP_FLAG2_TARGET | c.MAP_FLAG2_PROBE,
                                 target, 0, 80))
    return b"".join(parts)


def tile(x: int, y: int, *things: bytes, fog: int | None = 0, height: int | None = None,
         light: int | None = None, local: bytes = b"", occluder: bytes = b"") -> bytes:
    mask, body = x << 11 | y << 6, b""
    if height is not None:
        mask |= c.MAP2_MASK_SUPPORT_HEIGHT
        body += struct.pack(">h", height)
    if fog is not None:
        mask |= SEEN
        body += bytes((fog,))
    if light is not None:
        mask |= c.MAP2_MASK_LIGHT_LEVEL
        body += struct.pack(">h", light)
    extra = ((c.MAP_EXT_LOCAL_LIGHT if local else 0) | (c.MAP_EXT_OCCLUDER if occluder else 0))
    return (struct.pack(">H", mask) + body + bytes((len(things),)) + b"".join(things)
            + bytes((extra,)) + local + occluder)


def clear(x: int, y: int) -> bytes:
    return struct.pack(">H", x << 11 | y << 6 | c.MAP2_MASK_CLEAR)


def packet(update: int, *levels: tuple[int, bytes], at=(4, 5), marker: int = 0) -> bytes:
    body = bytes((update,))
    if update == c.MAP_NEW:
        body += b"Moss Inn\0music\0clear\0\0\0fen\0The Fen\0/moss/inn\0" + bytes((24, 24))
    body += bytes((*at, 0)) + struct.pack(">HB", marker, len(levels))
    return body + b"".join(struct.pack(">bI", depth, len(tiles)) + tiles for depth, tiles in levels)


def opened(answer: bytes) -> dict:
    """GET /api/scene, read as the page does."""
    magic, epoch, end, flags, width, height, x, y, size = struct.unpack_from(">4sIIBBBBBH", answer)
    path, rest, records = answer[19:19 + size].decode(), answer[19 + size:], []
    while rest:
        command, length = struct.unpack_from(">BI", rest)
        records.append((command, rest[5:5 + length]))
        rest = rest[5 + length:]
    assert magic == scene_feed.MAGIC
    return {"epoch": epoch, "next": end, "fresh": bool(flags & 1), "size": (width, height),
            "at": (x, y), "path": path, "records": records}


class SceneFeedTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = self.playing()

    @staticmethod
    def playing() -> AtrinikClient:
        client = AtrinikClient(ClientConfig())
        client.state.phase = "playing"
        return client

    async def tell(self, *packets: bytes, client: AtrinikClient | None = None) -> None:
        for each in packets:
            await (client or self.client)._handle_map(Cursor(each), each)

    def ask(self, seen: dict | None = None) -> dict:
        return opened(self.client.scene_feed.since(
            *((seen["epoch"], seen["next"]) if seen else (None, None))))

    async def assert_key_frame_is_her_map(self):
        """What a page that joins now is told is what she knows."""
        told = self.ask()
        self.assertTrue(told["fresh"])
        self.assertEqual([command for command, _ in told["records"]][-1], c.C_MAP)
        joined = self.playing()
        await self.tell(told["records"][-1][1], client=joined)
        hers, page = self.client.state.map, joined.state.map
        for name in ("name", "music", "weather", "path", "raw_path", "region", "region_longname",
                     "world_x", "world_y", "player_sub_layer", "width", "height"):
            self.assertEqual(getattr(page, name), getattr(hers, name), name)
        self.assertEqual(set(page.level_tiles), set(hers.level_tiles))
        for depth, tiles in hers.level_tiles.items():
            for place, known in tiles.items():
                other = page.level_tiles[depth].get(place)
                if other is None:
                    # Only what holds nothing to draw is left out.
                    self.assertFalse(known.objects or known.support_height or any(known.darkness)
                                     or known.fog_told)
                    continue
                self.assertEqual(other, known, (depth, place))
                self.assertEqual({k: o.wire for k, o in other.objects.items()},
                                 {k: o.wire for k, o in known.objects.items()})
                self.assertEqual((other.local_wire, other.occluder_wire, other.cleared),
                                 (known.local_wire, known.occluder_wire, known.cleared))

    async def test_nothing_is_told_before_her_first_map(self):
        told = self.ask()
        self.assertEqual((told["size"], told["records"], told["fresh"]), ((0, 0), [], False))

    async def test_a_page_that_keeps_up_gets_each_packet_as_it_came(self):
        first = packet(c.MAP_NEW, (0, tile(8, 8, thing(0, 7), light=2048)))
        await self.tell(first)
        seen = self.ask()
        self.assertEqual((seen["size"], seen["at"], seen["path"]), ((17, 17), (4, 5), "/moss/inn"))
        self.assertEqual(self.ask(seen)["records"], [])
        one = packet(c.MAP_SAME, (0, tile(9, 8, thing(5, 9, b"Odo", 40))))
        two = packet(c.MAP_SAME, (0, clear(9, 8)), at=(5, 5))
        await self.tell(one, two)
        told = self.ask(seen)
        self.assertFalse(told["fresh"])
        self.assertEqual(told["records"], [(c.C_MAP, one), (c.C_MAP, two)])
        self.assertEqual(told["at"], (5, 5))

    async def test_a_key_frame_is_the_map_she_knows(self):
        occluder = struct.pack(">HHB", 1, 0xFFFF, 0x0F)
        await self.tell(packet(
            c.MAP_NEW,
            (0, tile(8, 8, thing(0, 7), thing(5, 9, b"Sera", 40), light=2048, height=14)
                + tile(9, 8, thing(0, 7), thing(4, 12, height=-20), local=bytes((2, 3, 4)))
                + tile(10, 8, thing(0, 7), occluder=occluder) + tile(1, 1)),
            (-1, tile(3, 3, thing(0, 70), height=-40)), (1, tile(4, 4, thing(41, 71)))))
        await self.assert_key_frame_is_her_map()
        # Out of sight, remembered; back in sight; and she walks.
        await self.tell(packet(c.MAP_SAME, (0, clear(9, 8) + clear(8, 8) + clear(2, 2)), (-1, b""), (1, b"")))
        await self.assert_key_frame_is_her_map()
        self.assertTrue(self.client.state.map.tiles[(9, 8)].cleared)
        await self.tell(packet(c.MAP_SAME, (0, tile(9, 8, thing(0, 8))), (-1, b""), (1, b""), at=(5, 5)))
        self.assertFalse(any(t.cleared and not t.fogged
                             for t in self.client.state.map.tiles.values()))
        await self.assert_key_frame_is_her_map()

    async def test_what_the_server_no_longer_lists_is_not_told(self):
        await self.tell(packet(c.MAP_NEW, (0, tile(8, 8, thing(0, 7)) + tile(
            9, 8, thing(0, 7), thing(4, 12), thing(1, 13)))))
        await self.tell(packet(c.MAP_SAME, (0, clear(9, 8))))
        # A wall that went while it was out of sight: she remembers it still.
        await self.tell(packet(c.MAP_SAME, (0, tile(9, 8, thing(0, 8)))))
        self.assertEqual(set(self.client.state.map.tiles[(9, 8)].objects), {0, 1, 4})
        joined = self.playing()
        await self.tell(self.ask()["records"][-1][1], client=joined)
        self.assertEqual(set(joined.state.map.tiles[(9, 8)].objects), {0})
        # Listed again, it is there again.
        await self.tell(packet(c.MAP_SAME, (0, tile(9, 8, thing(4, 12), fog=None))))
        joined = self.playing()
        await self.tell(self.ask()["records"][-1][1], client=joined)
        self.assertEqual(set(joined.state.map.tiles[(9, 8)].objects), {0, 4})

    async def test_an_update_in_parts_is_told_once_it_is_whole(self):
        await self.tell(packet(c.MAP_NEW, (0, tile(8, 8, thing(0, 7)))))
        seen = self.ask()
        # The first part tells how many follow, and those their numbers.
        begun = packet(c.MAP_SAME, (0, tile(1, 1, thing(0, 1))), marker=2)
        parts = [begun, packet(c.MAP_PARTIAL, (0, tile(2, 1, thing(0, 2))), marker=1),
                 packet(c.MAP_PARTIAL, (0, tile(3, 1, thing(0, 3))), marker=2)]
        await self.tell(*parts[:2])
        self.assertEqual(self.ask(seen)["records"], [])
        await self.assert_key_frame_is_her_map()
        await self.tell(parts[2])
        self.assertEqual(self.ask(seen)["records"], [(c.C_MAP, each) for each in parts])
        # A new update takes the place of one that never became whole.
        seen, whole = self.ask(seen), packet(c.MAP_SAME, (0, b""))
        await self.tell(begun, whole)
        self.assertEqual(self.ask(seen)["records"], [(c.C_MAP, whole)])

    async def test_sun_and_roofs_come_with_the_map_they_were_sent_for(self):
        await self.tell(packet(c.MAP_NEW, (0, tile(8, 8, thing(0, 7)))))
        seen = self.ask()
        for command in (c.C_CELESTIAL, c.C_CELESTIAL_STRUCTURE):
            await self.client._dispatch(command, bytes((command, 1)))
        self.assertEqual(self.ask(seen)["records"], [])
        self.assertEqual(len(self.ask()["records"]), 1)
        await self.tell(packet(c.MAP_SAME, (0, b"")))
        wanted = [c.C_CELESTIAL, c.C_CELESTIAL_STRUCTURE, c.C_MAP]
        self.assertEqual([command for command, _ in self.ask(seen)["records"]], wanted)
        self.assertEqual([command for command, _ in self.ask()["records"]], wanted)

    async def test_the_time_goes_on_until_a_page_joins(self):
        now = [1000.0]
        self.client.scene_feed = feed = scene_feed.SceneFeed(lambda: now[0])
        await self.tell(packet(c.MAP_NEW, (0, tile(8, 8, thing(0, 7)))))
        body = struct.pack(">BQI", 5, 7200, 3000)
        await self.client._handle_mapstats(Cursor(body), body)
        self.assertEqual(self.ask()["records"][0], (c.C_MAPSTATS, body))
        now[0] += 30  # Ten of the game's minutes.
        self.assertEqual(self.ask()["records"][0],
                         (c.C_MAPSTATS, struct.pack(">BQI", 5, 7800, 3000)))
        self.assertIsNotNone(feed)

    async def test_a_page_that_fell_behind_starts_over(self):
        await self.tell(packet(c.MAP_NEW, (0, tile(8, 8, thing(0, 7)))))
        seen = self.ask()
        with mock.patch.object(scene_feed, "MAX_RECORDS", 3):
            await self.tell(*[packet(c.MAP_SAME, (0, b""))] * 4)
        self.assertEqual(len(self.client.scene_feed._records), 3)
        self.assertTrue(self.ask(seen)["fresh"])
        with mock.patch.object(scene_feed, "MAX_BYTES", 100):
            await self.tell(*[packet(c.MAP_SAME, (0, b""))] * 9)
        self.assertLessEqual(self.client.scene_feed._bytes, 100)
        self.assertEqual(self.client.scene_feed._bytes,
                         sum(map(len, self.client.scene_feed._records)))
        # So does one of another connection, or with a number from nowhere.
        now = self.ask()
        self.assertTrue(self.ask({**now, "next": now["next"] + 1})["fresh"])
        self.client.scene_feed.reset()
        self.assertEqual(self.ask(now)["size"], (0, 0))
        await self.tell(packet(c.MAP_NEW, (0, b"")))
        again = self.ask(now)
        self.assertTrue(again["fresh"])
        self.assertNotEqual(again["epoch"], now["epoch"])


class DrawnMapRouteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = SceneFeedTests.playing()
        self.engine = TaskEngine(self.client)
        self.server = WebControlServer(self.client, self.engine, WorldGraph(), "127.0.0.1", 0)
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))

    async def get(self, target: str):
        """(status, headers, body) of a GET, through the server's own handler."""
        reader = asyncio.StreamReader()
        reader.feed_data(f"GET {target} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
        reader.feed_eof()
        written = bytearray()
        writer = mock.Mock(write=written.extend, drain=mock.AsyncMock(),
                           wait_closed=mock.AsyncMock())
        await self.server._handle(reader, writer)
        head, body = bytes(written).split(b"\r\n\r\n", 1)
        return int(head.split()[1]), head.decode(), body

    async def test_the_scene_is_told_and_followed(self):
        body = packet(c.MAP_NEW, (0, tile(8, 8, thing(0, 7))))
        await self.client._handle_map(Cursor(body), body)
        status, head, answer = await self.get("/api/scene")
        told = opened(answer)
        self.assertEqual((status, told["fresh"]), (200, True))
        self.assertIn("application/octet-stream", head)
        asked = f"/api/scene?epoch={told['epoch']}&after={told['next']}"
        self.assertEqual(opened((await self.get(asked))[2])["records"], [])
        for odd in ("?epoch=x&after=-1", "?epoch=1", "?after=99999999999999999999"):
            self.assertTrue(opened((await self.get(f"/api/scene{odd}"))[2])["fresh"], odd)
        self.assertEqual((await self.get("/api/scenery"))[0], 404)

    async def test_only_the_controls_view_has_the_tiles(self):
        body = packet(c.MAP_NEW, (0, tile(8, 8, thing(0, 7))))
        await self.client._handle_map(Cursor(body), body)
        shown = json.loads((await self.get("/api/live"))[2])["map"]
        self.assertEqual((shown["path"], shown["x"], shown["y"]), ("/moss/inn", 4, 5))
        self.assertNotIn("tiles", shown)
        # controls.get_view reads these.
        view = json.loads((await self.get("/api/state?include=map"))[2])["map"]
        self.assertEqual(view, {**shown, "tiles": view["tiles"]})
        self.assertEqual(len(view["tiles"]), 289)
        self.assertEqual([(row["x"], row["y"]) for row in view["tiles"] if row["objects"]], [(8, 8)])
        self.assertEqual([(row["x"], row["y"]) for row in view["tiles"] if row["player"]], [(8, 8)])

    async def test_the_page_does_not_poll_for_the_tiles(self):
        script = (Path(__file__).parent / "web_static/app.js").read_text(encoding="utf-8")
        keys = script.split('const LIVE_KEYS = "', 1)[1].split('"', 1)[0].split(",")
        self.assertIn("phase", keys)
        self.assertNotIn("map", keys)

    async def test_the_lists_are_those_of_the_server(self):
        library = self.folder / "lib"
        library.mkdir()
        images = [("bug.101", b"\x89PNG one"), ("odo.111", b"\x89PNG two!")]
        (library / "atrinik.0").write_bytes(b"".join(
            f"IMAGE {i} {len(data)} {name}\n".encode() + data
            for i, (name, data) in enumerate(images)))
        (library / "animations").write_text(
            "anim odo\nfacings 9\nodo.111\nbug.101\nmina\nanim gone\nnowhere.101\nmina\n")
        self.server.face_images = FaceImages(self.folder)
        status, _, faces = await self.get("/api/scene/bmaps")
        self.assertEqual((status, faces.decode()), (200, "".join(
            f"{len(data):x} {zlib.crc32(data, 1):x} {name}\n" for name, data in images)))
        self.assertEqual((await self.get("/api/scene/anims"))[2],
                         b"anim odo\nfacings 9\n1\n0\nmina\nanim gone\n0\nmina\n")
        self.server.face_images = FaceImages(self.folder / "none")
        self.assertEqual((await self.get("/api/scene/bmaps"))[0], 404)

    async def test_only_the_files_of_the_scene_are_served(self):
        (self.folder / "secret.js").write_text("no")
        watch = self.folder / "watch"
        watch.mkdir()
        for name in ("watch.js", "render_bg-Bn1S9D8D.wasm", "notes.md"):
            (watch / name).write_text(name)
        with mock.patch.object(scene_routes, "WATCH", watch):
            status, head, body = await self.get("/watch/watch.js")
            self.assertEqual((status, body), (200, b"watch.js"))
            self.assertIn("Cache-Control: no-store\r\n", head)
            self.assertIn("Content-Type: text/javascript", head)
            status, head, _ = await self.get("/watch/render_bg-Bn1S9D8D.wasm")
            self.assertIn("Content-Type: application/wasm", head)
            self.assertIn("immutable", head)
            for path in ("/watch/", "/watch/notes.md", "/watch/../secret.js", "/watch/..",
                         "/watch/%2e%2e/secret.js", "/watch/a/watch.js", "/watch/missing.js"):
                self.assertEqual((await self.get(path))[0], 404, path)

    async def test_the_build_has_the_scene_the_page_asks_for(self):
        for path in ("/drawn_map.js", "/watch/watch.js", "/watch/watch.css"):
            self.assertEqual((await self.get(path))[0], 200, path)
        self.assertIn('from "/watch/watch.js"', (STATIC / "drawn_map.js").read_text())
        self.assertTrue(list((STATIC / "watch").glob("*.wasm")))
        self.assertTrue((STATIC / "watch" / "THIRD_PARTY_NOTICES.txt").exists())


# The page's map code on a page of stubs. `openings` says how each opening
# of the scene goes; `now` runs the timer that waits.
MAP_PAGE = """
const elements = {}, timers = [], told = [];
const $ = name => elements[name] ??= { hidden: false, textContent: "", children: [], checked: true, offsetParent: {},
  setAttribute(key, value) { this[key] = value; }, prepend(child) { child.parentElement = this; } };
const document = { createElement: () => ({ getContext: () => page.gl }) }, window = { get WebAssembly() { return page.wasm; } };
const page = { gl: { getExtension: () => null }, wasm: {}, mind: false };
const console = { warn() {} }, setTimeout = run => timers.push(run), clearTimeout = () => { timers.length = 0; };
const live = {}, goSquare = null, clean = String, tipFor = () => {}, chooseSquare = () => {}, mindShown = () => page.mind;
const openings = [];
const load = async () => ({ openDrawnMap: async events => {
  const how = openings.shift();
  if (how instanceof Error) throw how;
  page.events = events;
  page.element = {};
  return { place: () => page.shown && events.place(page.element), show() {} };
} });
const draw = () => { page.shown = true; showOnMap(); };
const now = async () => { const run = timers.shift(); if (run) await run(); return !!run; };
const said = () => [$("#map-note").hidden ? "" : $("#map-note p").textContent.split(/[.:]/)[0], !$("#map-again").hidden, timers.length];
%s
(async () => { const out = []; %s; process.stdout.write(JSON.stringify(out)); })();
"""


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class MapPlaceTests(unittest.TestCase):
    """What the map's place says when there is no map to show."""

    BROKEN, UNABLE = "The map is not working", "The map cannot be drawn in this browser"

    def run_page(self, steps: str) -> list:
        script = (Path(__file__).parent / "web_static/app.js").read_text(encoding="utf-8")
        code = script[script.index("// ---------- map (drawn_map.js"):script.index('$("#map-again").onclick')]
        self.assertEqual(code.count('import("/drawn_map.js")'), 1)
        done = subprocess.run(["node", "-e", MAP_PAGE % (code.replace('import("/drawn_map.js")', "load()"), steps)],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_it_opens_and_moves_between_the_views(self):
        self.assertEqual(self.run_page("""
            const opening = openMap(); out.push(said()); await opening;
            page.events.none(); out.push(said());
            draw(); out.push(said(), page.element.parentElement === $("#map-wrap"));
            page.mind = true; showOnMap(); out.push(page.element.parentElement === $("#m-map-open"));
        """), [["Loading the map…", False, 0], ["She is not on a map yet", False, 0], ["", False, 0], True, True])

    def test_a_failed_opening_is_said_and_tried_again(self):
        self.assertEqual(self.run_page("""
            openings.push(Error("404"), Error("404"));
            await openMap(); out.push(said(), $("#m-map-open")["aria-label"].includes("not working"));
            const again = now(); out.push(said()[0]); await again; out.push(said());
            await now(); draw(); out.push(said(), $("#m-map-open")["aria-label"]);
        """), [[self.BROKEN, True, 1], True, self.BROKEN, [self.BROKEN, True, 1], ["", False, 0], "Open the live map"])

    def test_a_map_that_stops_comes_back_even_if_the_graphics_are_away_for_a_while(self):
        self.assertEqual(self.run_page("""
            await openMap(); draw(); page.shown = false; page.gl = null;
            page.events.failed("the graphics were reset"); out.push(said());
            openings.push(Error("no graphics")); await now(); out.push(said());
            page.gl = {}; await now(); draw(); out.push(said());
        """), [[self.BROKEN, True, 1], [self.BROKEN, True, 1], ["", False, 0]])

    def test_there_is_never_a_second_one(self):
        # Try again during a retry, and once more when the map is there.
        self.assertEqual(self.run_page("""
            openings.push(1, 2, 3);
            await Promise.all([openMap(), openMap()]); out.push(openings.length);
            await openMap(); out.push(openings.length);
        """), [2, 2])

    def test_a_browser_without_what_it_needs_is_told_so(self):
        for lack in ("page.gl = null", "page.wasm = undefined"):
            self.assertEqual(self.run_page(lack + "; await openMap(); out.push(said());"), [[self.UNABLE, True, 0]])


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class DrawnMapPageTests(unittest.TestCase):
    def test_the_page_reads_what_the_feed_writes(self):
        feed = scene_feed.SceneFeed(lambda: 77.0)
        m = MapState(width=17, height=13, world_x=4, world_y=5, path="/moss/höhle")
        feed.publish(b"abc", m, first=True)
        seen = opened(feed.since(None, None))
        feed.publish(b"de", m, first=True)
        script = (STATIC / "drawn_map.js").read_text().split("\n")
        source = "\n".join(line for line in script if not line.startswith("import "))
        source = source.replace("export ", "").replace("if (!document", "if (false && !document")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "page.js"
            path.write_text(source + f"""
const answer = Uint8Array.from({list(feed.since(seen['epoch'], seen['next']))});
const {{ records, ...rest }} = parseScene(answer.buffer);
console.log(JSON.stringify({{ ...rest, records: [...records] }}));
let refused = 0;
for (const bad of [new Uint8Array(3), new Uint8Array(40)]) try {{ parseScene(bad.buffer); }} catch {{ refused += 1; }}
console.log(refused);
""")
            out = subprocess.run(["node", str(path)], capture_output=True, text=True,
                                 timeout=30, check=True).stdout.splitlines()
        self.assertEqual(json.loads(out[0]), {
            "epoch": 77, "next": 2, "fresh": False, "width": 17, "height": 13, "x": 4, "y": 5,
            "path": "/moss/höhle", "records": list(scene_feed.record(c.C_MAP, b"de"))})
        self.assertEqual(out[1], "2")


if __name__ == "__main__":
    unittest.main()
