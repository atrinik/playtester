# The live map

The dashboard draws her surroundings as the game does: levels, heights, light,
roofs, water and animations. The Atrinik web client's own scene does it, with the
Tilewright renderer. There is one drawing: the Live view has it whole, and the
Mind view shows it small, without names. It took the place of a flat map drawn
from pictures on a canvas (owner decision, 2026-12-24).

## Choices

| Question | Choice | Why |
| --- | --- | --- |
| How the scene is shared | `atrinik/web-client` builds it as a module and attaches it to each release. `dependencies.lock.json` pins a version and its SHA-256, and CMake fetches it (owner decision, 2026-12-24) | One scene and one decoder to maintain, and no binaries or Node build here |
| What the page is sent | The server's map packets, as they came | They hold everything the scene needs. The web client reads them already, and the bot builds nothing |
| Where the art comes from | `/api/face/NAME`, from the bot's verified content bundle | Some art has no settled licence record, so no copy of it goes anywhere else |
| Which backend | WebGL 2 | WebGPU needs HTTPS, which the dashboard does not have |

`/api/live` therefore gained no heights, levels or light. That would have been a
second map format, built on the event loop four times a second.

## How it works

```text
server -> client.py (_handle_map) -> scene_feed.SceneFeed -> GET /api/scene
                                                                  |
web_static/drawn_map.js -> /watch/watch.js (atrinik/web-client) <-+
```

`SceneFeed` keeps the packets of complete map updates, with the sun, moon and
roofs sent for them and the game's time, up to 512 KiB. Its memory is bounded
and it is never saved.

`GET /api/scene?epoch=E&after=N` answers from memory:

| Bytes | |
| --- | --- |
| 4 | `ASF1` |
| 4 | Epoch: another number for each connection of hers and each start of the bot |
| 4 | Number of the last packet; the next `after` |
| 1 | Bit 0: starts over with a key frame |
| 1, 1 | Width and height of her view; 0 while there is no map |
| 1, 1 | Her place on the map |
| 2, and the path | The map's path |
| rest | Packets: command (1), length (4), body |

Numbers are big-endian.

A page that keeps up gets the packets since its last poll, mostly none. One that
has just opened, was away for too long or cannot use a packet gets a **key
frame**: her present map written as one packet of a new map
(`scene_feed.key_frame`). The bot keeps each object's bytes for it
(`MapObject.wire`), so what she does not read herself is not lost. What she has
passed, outside of her present view, is not in it. Nor is what the server no longer
lists on a tile that came back into sight, though she still remembers it
(`Tile.unlisted`).

The page also asks once for `/api/scene/bmaps` and `/api/scene/anims`: the
server's lists of faces and animations, made in a thread from the content bundle.
The numbers in the packets are places in these lists, so **the bot's content must
have the same faces and animations as the server's**. A picture that is
missing is left out.

`/api/live` tells the map's name and her place on it. The tiles in `/api/state`'s
`map` are for the controls' `get_view` ([MCP.md](MCP.md)); the page never asks for
them.

## When it cannot be drawn

There is no other map to fall back to. The map's place then says so, and the rest
of the page goes on.

| What happened | What the page does |
| --- | --- |
| The browser has no WebGL 2 or no WebAssembly | Says that the map needs them, with a **Try again** button |
| Anything else: a download failed, the browser took the graphics away, the scene broke | Says that the map is not working, tries again every 10 s, and has the button too |
| Scene requests fail once a map shows | Keeps the last picture, as the rest of the page does while the bot is away |

## Cost

Measured on the development desktop with a recorded walk, in CPU time on the
bot's event loop:

| | Flat map, as it was | This map |
| --- | --- | --- |
| Pulse with a changed map | 356 µs, 30 kB | 5 µs, 0.5 kB |
| Poll each second | 380 µs, 31 kB | 23 µs, 1 kB |
| `/api/scene`, one update | | 1 µs |
| `/api/scene`, key frame, once | | 187 µs |
| One open page over HTTP, a second (before #287) | 7.8 ms | 5.4 ms |

Handling a map packet takes as long as before, about 0.4 ms. The page sends
up to four more requests a second, which the last row includes.

## Security

The policy allows `'wasm-unsafe-eval'` in `script-src`, because the renderer
is WebAssembly. This lets the page compile WebAssembly and nothing else: scripts
still come only from the dashboard, and `eval` stays refused. `/watch/` serves
only plain file names of known types from its own folder. All its routes are
read-only.

## Changing it

- A new scene: take the version, commit and checksum of the web client's release
  into `dependencies.lock.json` and `THIRD_PARTY_NOTICES.md`.
- To try one from a checkout, run `npm run build:watch` in the web client's
  `web/` and configure with
  `-DFETCHCONTENT_SOURCE_DIR_ATRINIK_SCENE=/path/to/web/dist-watch`.
- The scene has to know the packets of the server she plays on. When the protocol
  changes, move this pin along with `protocol`.
- Its interface is described in the web client's `docs/WATCH.md`.
