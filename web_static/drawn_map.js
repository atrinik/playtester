// The drawn map: her surroundings as the web client draws them, from the
// packets the bot got (docs/LIVE_MAP.md). When it throws or calls `failed`,
// app.js says so in the map's place.
import { Watch } from "/watch/watch.js";

const POLL_MS = 250, AWAY_MS = 5000, MISSES = 8;
const text = async path => {
  const r = await fetch(path, { cache: "no-store" });
  if (!r.ok) throw Error(`${path}: ${r.status}`);
  return r.text();
};
if (!document.querySelector('link[href="/watch/watch.css"]')) {
  document.head.append(Object.assign(document.createElement("link"), { rel: "stylesheet", href: "/watch/watch.css" }));
}

// The body of GET /api/scene (scene_feed.py).
export function parseScene(buffer) {
  const view = new DataView(buffer), bytes = new Uint8Array(buffer);
  if (bytes.length < 19 || String.fromCharCode(...bytes.subarray(0, 4)) !== "ASF1") throw Error("not a scene");
  const path = 19 + view.getUint16(17);
  return {
    epoch: view.getUint32(4), next: view.getUint32(8), fresh: (view.getUint8(12) & 1) !== 0,
    width: view.getUint8(13), height: view.getUint8(14), x: view.getUint8(15), y: view.getUint8(16),
    path: new TextDecoder().decode(bytes.subarray(19, path)), records: bytes.subarray(path),
  };
}

// `place(element)` puts the map on the page; `shown()` tells whether anyone
// sees it; `none` tells that she is on no map yet; `pointed`, `chosen` and
// `failed` are those of Watch, with the path of her map before the square.
export async function openDrawnMap({ place, shown, none, pointed, chosen, failed }) {
  const read = () => Promise.all([text("/api/scene/bmaps"), text("/api/scene/anims")]);
  const ask = async since => {
    const r = await fetch(`/api/scene${since ? `?epoch=${since.epoch}&after=${since.next}` : ""}`, { cache: "no-store" });
    if (!r.ok) throw Error(`/api/scene: ${r.status}`);
    return parseScene(await r.arrayBuffer());
  };
  let { epoch } = await ask(); // Before the lists, so that they are never older.
  let [faces, animations] = await read();
  let watch = null, size = "", at = null, path = "", stopped = false, timer = 0, trouble = 0, polled = 0, missed = 0;
  const wanted = { target: undefined, marked: undefined, names: true };
  const stop = () => { stopped = true; clearTimeout(timer); if (watch) watch.stop(); watch = null; };
  const fail = reason => { if (!stopped) { stop(); failed(reason); } };
  function start(scene) {
    if (watch) watch.stop();
    size = `${scene.width}x${scene.height}`;
    watch = new Watch({
      size: [scene.width, scene.height], faces, animations,
      face: async name => {
        const r = await fetch(`/api/face/${encodeURIComponent(name)}`);
        if (!r.ok) throw Error(`face ${name}: ${r.status}`);
        return new Uint8Array(await r.arrayBuffer());
      },
      pointed: (square, x, y) => pointed(path, square, x, y),
      chosen: square => chosen(path, square),
      failed: fail,
    });
    // The scene does not notice that its graphics are gone; it would stand still.
    const mine = watch;
    mine.element.addEventListener("webglcontextlost", () => { if (watch === mine) fail("the graphics were reset"); }, true);
    Object.assign(watch, wanted);
    place(watch.element);
  }
  async function poll() {
    if (document.hidden || !shown()) return;
    // After a while away, how it is now instead of all that happened since.
    if (Date.now() - polled > AWAY_MS) at = null;
    const scene = await ask(at);
    if (stopped) return;
    polled = Date.now();
    if (!scene.width) { // She is not in the game.
      at = null;
      if (!watch) none();
      return;
    }
    if (epoch !== scene.epoch) {
      // The bot may have started again with other content, where the numbers
      // of faces and animations mean something else.
      const lists = await read();
      if (stopped) return;
      if (lists[0] !== faces || lists[1] !== animations) { [faces, animations] = lists; size = ""; }
    }
    epoch = scene.epoch;
    if (!watch || size !== `${scene.width}x${scene.height}`) {
      // Only everything from the start will do for a new one.
      if (!scene.fresh) { at = null; return; }
      try { start(scene); } catch (e) { return fail(e.message); }
    }
    path = scene.path;
    try {
      if (scene.records.length) watch.receive(scene.records);
      at = { epoch: scene.epoch, next: scene.next };
      if (scene.fresh) trouble = 0;
    } catch (e) {
      // Once more from the start, with nothing left of this one; if that does
      // not fit either, no more.
      at = null;
      size = "";
      if (scene.fresh && (trouble += 1) > 2) fail(e.message);
    }
  }
  // A poll that fails is the dashboard being away, as for the others: what is
  // drawn stays. With nothing drawn yet, that is a failure like any other.
  const tick = () => poll().then(() => (missed = 0), e => { if (!watch && (missed += 1) > MISSES) fail(e.message); }).finally(() => { if (!stopped) timer = setTimeout(tick, POLL_MS); });
  tick();
  return {
    stop,
    resize: step => watch && watch.resize(step),
    place: () => watch && place(watch.element),
    show(next) { Object.assign(wanted, next); if (watch) Object.assign(watch, wanted); },
  };
}
