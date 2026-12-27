"""Reading trips: the owner sends her somewhere to read (owner request,
2026-12-21: "Send her to town to read some NPCs. There's also libraries
around different parts ... that generate random books she could read").

Her own curiosity (curiosity.py) reads little: one short outing every ten
minutes, within 15 squares, and her farm maps hold almost no text. A
reading trip is a task the owner starts on the dashboard (``/api/task``,
type ``reading_trip``) with a destination: one of ``READING_SPOTS`` (a
town or a library, each a few authored maps) or any authored map path.
Then she:

- walks to each of its maps in turn (a walk that defends, heals and flees
  as every walk does). Each walk goes home first by a ready rod of word of
  recall when the walk from her savebed is the shorter, or the only one
  (``navigation.recall_first_walk``, as a farm circuit's town trip): from
  a deep dungeon map with no walking route out she recalls, then walks;
- on each, goes to every NPC whose authored interface answers ``hello``
  with a plain page and that she has not talked to for
  ``curiosity.NPC_AGAIN_SECONDS``, and talks as her curiosity does: plain
  pages only (no action, code, check or inheritance), so a talk never
  changes her quests, money or position;
- reads every authored sign there she has not read (she applies it where
  it lies, as curiosity);
- a stop's walk may cross the next map and come back (``MAP_LEAVES``):
  some maps join their parts only through a neighbour;
- stands on each library bookcase (a container the server fills with
  random books when the map loads: ``AuthoredContent.libraries``), opens it
  and reads the books inside where they lie: a book applied in an open
  container on her square is read in place (types/book.c), so she takes
  nothing. A book above her literacy says so and is counted, not read.

What she reads reaches her knowledge as any page or book does
(knowledge.py: the client keeps every dialog page and every authored or
server-written book), and from there the lead reader and the interpreter
get new text. The trip ends with a summary (``summary()``: who she talked
to, what she read, the new knowledge rows by kind, what she skipped and
why), recorded as an action and kept in the engine's last task. A trip
that reached none of the maps it planned stops on fails with the first
reason it could not reach one, so a caller never reads it as done. With
``follow_up`` the engine then restarts the task she had before
(web_server builds it from that task's own request).

**Her rules still hold.** Between stops her safety policy heals, eats and
holds her (``SafetyPolicy.enforce``); every walk is a ``NavigateThenTask``
with that policy; a creature acting on her where she stands ends that stop
(``curiosity._attacked``), and ``ATTACKS_PER_TRIP`` of those end the trip.
The dashboard refuses a map above her level, the trip ends after
``TRIP_SECONDS`` and each stop after ``STOP_SECONDS``, and her own exploring
gives up the maps left once a walk to one takes ``EXPLORE_WALK_SECONDS``.
On each map she explores she also looks around (looking.py).
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import constants as c
from . import curiosity, knowledge, looking
from .tasks import BotTask, SafetyPolicy, TaskStatus

log = logging.getLogger(__name__)

TRIP_SECONDS = 45 * 60.0
# Live, on 2026-12-24, a map border kept refusing her on the way to an unseen
# map with nothing to read: she walked the same 7-minute round for 24 minutes.
EXPLORE_WALK_SECONDS = 10 * 60.0
# A failure reason kept at most this long (it names up to three map paths of
# up to 78 characters, and what says why comes last: navigation.FRIEND_CLOSED
# and his square).
REASON_CHARS = 400
STOP_SECONDS = 150.0
# Stops one trip plans at most (on the tick: bounded work).
MAX_STOPS = 120
# Books read from one bookcase at most.
BOOKS_PER_CASE = 12
OPEN_WAIT_SECONDS = 3.0
BOOK_WAIT_SECONDS = 3.0
ATTACKS_PER_TRIP = 3
# Times a stop's walk may take her off its map and back (a map whose
# squares join only through the next one, a push over the edge); one more
# ends that stop.
MAP_LEAVES = 3
# The stock names of library bookcases (arch/items/container/shelfs); a
# map may rename one (AuthoredContent.library_names).
CASE_NAMES = re.compile(r"(?:bookcase|shelf)", re.I)

# What the server says when a book is not read (types/book.c apply_func).
BOOK_REFUSALS = (
    ("beyond your comprehension", "beyond"),
    ("find it empty", "empty"),
    ("unable to decipher", "unreadable"),
    ("unable to read while blind", "unreadable"),
)


@dataclass(frozen=True, slots=True)
class ReadingSpot:
    id: str
    name: str
    category: str       # town | library
    maps: tuple[str, ...]
    notes: str = ""

    def as_dict(self, graph: Any) -> dict[str, Any]:
        nodes = getattr(graph, "nodes", {})
        levels = [nodes[path].difficulty for path in self.maps
                  if path in nodes and nodes[path].difficulty]
        return {"id": self.id, "name": self.name, "category": self.category,
                "maps": list(self.maps), "difficulty": max(levels) if levels else None,
                "notes": self.notes}


# Towns: their maps with the most NPCs whose greeting is a plain page.
# Libraries: the maps whose bookcases hold random books (a random_read
# treasure). Named by their place, or by map path only.
READING_SPOTS: tuple[ReadingSpot, ...] = (
    ReadingSpot("town_fort_sether", "Fort Sether", "town",
                ("/shattered_islands/world_4_53", "/shattered_islands/world_3_53",
                 "/shattered_islands/world_3_52", "/shattered_islands/world_4_52")),
    ReadingSpot("town_brynknot", "Brynknot", "town",
                ("/shattered_islands/world_1_67", "/shattered_islands/world_1_68",
                 "/shattered_islands/world_0_68_1", "/shattered_islands/world_0_70")),
    ReadingSpot("town_asteria", "Asteria", "town",
                ("/shattered_islands/world_7_45", "/shattered_islands/world_7_44",
                 "/shattered_islands/world_1_47", "/shattered_islands/world_1_48",
                 "/shattered_islands/world_5_48_1")),
    ReadingSpot("town_rockforge", "Rockforge", "town",
                ("/shattered_islands/strakewood_island/rockforge/rockforge_a_0105",
                 "/shattered_islands/strakewood_island/rockforge/rockforge_a_0305",
                 "/shattered_islands/strakewood_island/rockforge/rockforge_a_aa05")),
    ReadingSpot("library_brynknot", "Brynknot library", "library",
                ("/shattered_islands/world_2_68", "/shattered_islands/world_2_68_1",
                 "/shattered_islands/world_2_68_2")),
    ReadingSpot("library_centennial", "Centennial library", "library",
                ("/shattered_islands/world_0_52_-1",)),
    ReadingSpot("library_asteria", "Asteria libraries", "library",
                ("/shattered_islands/world_7_45_1", "/shattered_islands/world_6_45",
                 "/shattered_islands/world_6_45_1")),
    ReadingSpot("library_rockforge", "Rockforge libraries", "library",
                ("/shattered_islands/strakewood_island/rockforge/rockforge_a_aa04",
                 "/shattered_islands/strakewood_island/rockforge/rockforge_a_ab04",
                 "/shattered_islands/strakewood_island/rockforge/rockforge_b_aa04")),
    ReadingSpot("library_incuna", "Incuna cellar library", "library",
                ("/shattered_islands/world_4_83_-1",)),
    ReadingSpot("library_underground_city_3_3_-1",
                "/shattered_islands/strakewood_island/underground_city/underground_city_3_3_-1",
                "library",
                ("/shattered_islands/strakewood_island/underground_city/underground_city_3_3_-1",)),
)


def spot(spot_id: str) -> ReadingSpot | None:
    return next((found for found in READING_SPOTS if found.id == spot_id), None)


def catalog(graph: Any) -> list[dict[str, Any]]:
    """The reading spots for the dashboard, with each one's highest map
    difficulty."""
    return [found.as_dict(graph) for found in READING_SPOTS]


def resolve(graph: Any, destination: str, level: int) -> tuple[str, tuple[str, ...]]:
    """(label, maps) for a destination: a reading spot's id or an authored
    map path. Raises ValueError for anything else, a map the world graph
    does not know, or a map above her level (the lead errands' rule)."""
    destination = str(destination or "").strip()
    found = spot(destination)
    if found is not None:
        label, maps = found.name, found.maps
    elif destination.startswith("/"):
        label, maps = destination, (destination,)
    else:
        raise ValueError("destination is not a reading spot or an authored map path")
    nodes = getattr(graph, "nodes", {})
    for path in maps:
        node = nodes.get(path)
        if node is None:
            raise ValueError(f"{path} is not an authored map path")
        if level <= 0:
            raise ValueError("her level is not known yet; try again in a moment")
        if node.difficulty and node.difficulty > level:
            raise ValueError(f"{path} is above her level ({node.difficulty} > {level})")
    return label, tuple(maps)


def _distance(client: Any, x: int, y: int) -> int:
    m = client.state.map
    return max(abs(m.world_x - x), abs(m.world_y - y))


def plan(client: Any, graph: Any, path: str, *, talked: set[str] | None = None,
         read: set[str] | None = None) -> tuple[list[curiosity.Target], dict[str, int]]:
    """Her stops on one map: every NPC with a plain greeting she has not
    talked to this week (``talked``), every unread authored sign (``read``)
    and every library bookcase she can stand on; and what was skipped, by
    reason. ``talked`` and ``read`` are looked up when not given."""
    skipped = {"npcs_heard": 0, "npcs_not_plain": 0, "signs_read": 0,
               "bookcases_unreachable": 0}
    stops: list[curiosity.Target] = []
    if talked is None:
        talked = curiosity._known(client, knowledge.NPC,
                                  since=time.time() - curiosity.NPC_AGAIN_SECONDS)
    map_root = Path(getattr(graph, "map_root", "") or ".")
    for source, x, y, name, resource in getattr(graph, "dialogue_npcs", ()):
        if source != path:
            continue
        key = f"npc:{source}:{name.casefold()}"
        plain = curiosity.plain_dialogs(str(map_root / resource.lstrip("/")), name)
        if "hello" not in plain:
            skipped["npcs_not_plain"] += 1
        elif key in talked:
            skipped["npcs_heard"] += 1
        elif not any(stop.key == key for stop in stops):
            stops.append(curiosity.Target("npc", key, name, source, x, y, plain=plain))
    content = getattr(client, "authored_content", None)
    if content is not None:
        if read is None:
            read = curiosity._known(client, knowledge.SIGN)
        for (source, x, y), found in content.sources.items():
            if source != path:
                continue
            for item in found:
                if item.kind != "sign" or not item.msg_hash:
                    continue
                if item.key in read:
                    skipped["signs_read"] += 1
                else:
                    stops.append(curiosity.Target("sign", item.key, item.name, source, x, y))
        node = getattr(graph, "nodes", {}).get(path)
        for x, y in getattr(content, "libraries", {}).get(path, ()):
            if node is not None and getattr(node, "terrain", None) and \
                    not node.walkable(x, y):
                skipped["bookcases_unreachable"] += 1
                continue
            name = getattr(content, "library_names", {}).get((path, x, y), "bookcase")
            stops.append(curiosity.Target("bookcase", f"bookcase:{path}:{x},{y}",
                                          name, path, x, y))
    return stops, skipped


def _book_outcome(client: Any, position: int) -> str:
    """How the server answered a book apply since ``position`` ("" when it
    has not)."""
    for entry in client.state.messages_since(position):
        text = str(entry[3]).casefold()
        for phrase, outcome in BOOK_REFUSALS:
            if phrase in text:
                return outcome
    return ""


class BookcaseTask(BotTask):
    """One library bookcase: stand on it, open it, read each book inside
    in place, close it."""

    def __init__(self, graph: Any, target: curiosity.Target, *, clock=time.monotonic,
                 safety: Any = None, limit_seconds: float = STOP_SECONDS):
        super().__init__(f"reading:bookcase:{target.x},{target.y}")
        self.graph = graph
        self.target = target
        self.clock = clock
        self.safety = safety
        self.limit_seconds = limit_seconds
        self.child: BotTask | None = None
        self.map_leaves = MAP_LEAVES
        self.leaves = 0
        self._off_map = False
        self.stage = "approach"
        self.started = 0.0
        self.waited_from = 0.0
        self.case = 0
        self.done: set[int] = set()
        self.reading = 0
        self.book_mark: Any = None
        self.message_mark = 0
        self.outcomes = {"read": 0, "beyond": 0, "empty": 0, "unreadable": 0,
                         "no_answer": 0}
        self.acting_since = float("inf")

    async def tick(self, client: Any) -> None:
        if self.status == TaskStatus.READY:
            await self.start(client)
            self.started = self.clock()
        if self.clock() - self.started > self.limit_seconds:
            await self.close(client)
            self.fail(f"the bookcase took over {self.limit_seconds:.0f} s")
            return
        if self.stage != "approach" and curiosity._attacked(client, self.acting_since):
            await self.close(client)
            self.fail("attacked while reading")
            return
        if self.stage == "approach":
            await self._approach(client)
        elif self.stage == "open":
            await self._open(client)
        elif self.stage == "opening":
            if self._contents(client) or \
                    self.clock() - self.waited_from >= OPEN_WAIT_SECONDS:
                self.stage = "read"
        else:
            await self._read(client)

    async def _approach(self, client: Any) -> None:
        from .navigation import NavigateThenTask, _ArriveTask
        off = curiosity.left_map(self, client)
        if off and self.leaves > self.map_leaves:
            self.fail(curiosity.left_map_reason(self))
            return
        if not off and _distance(client, self.target.x, self.target.y) == 0:
            self.child = None
            self.stage = "open"
            self.acting_since = time.time()
            return
        if self.child is None:
            self.child = NavigateThenTask(self.graph, self.target.map,
                                          _ArriveTask("reading"),
                                          destination_xy=(self.target.x, self.target.y),
                                          combat_approach=True, safety=self.safety)
            self.child.navigation.tolerance = 0
        await self.child.tick(client)
        if self.child.status == TaskStatus.FAILED:
            self.fail(f"could not walk there: {self.child.error}")
        elif self.child.status == TaskStatus.COMPLETE and \
                _distance(client, self.target.x, self.target.y) > 0:
            self.fail("the walk ended short of it")

    def _contents(self, client: Any) -> list[Any]:
        return [item for item in client.state.items.values()
                if self.case and item.location == self.case]

    async def _open(self, client: Any) -> None:
        # By name: the server sends the items on her square without their
        # type (esrv_draw_look), as storage finds its chests
        # (DepositItemsTask). Never a corpse or a chest left on it.
        own = " ".join(self.target.name.split()).casefold()
        case = next((item for item in client.state.ground
                     if item.item_type in (0, c.TYPE_CONTAINER) and
                     (" ".join(item.name.split()).casefold() == own or
                      CASE_NAMES.fullmatch(item.name.strip()))), None)
        if case is None:
            self.fail("no bookcase underfoot")
            return
        self.case = case.tag
        if not self._contents(client):
            await client.apply(case.tag)
        self.stage, self.waited_from = "opening", self.clock()

    async def _read(self, client: Any) -> None:
        state = client.state
        if self.reading:
            last = state.books[-1] if state.books else None
            outcome = ("read" if last is not None and last is not self.book_mark
                       else _book_outcome(client, self.message_mark))
            if not outcome:
                if self.clock() - self.waited_from < BOOK_WAIT_SECONDS:
                    return
                outcome = "no_answer"
            self.outcomes[outcome] += 1
            self.reading = 0
        books = [item for item in self._contents(client)
                 if item.item_type == c.TYPE_BOOK and item.tag not in self.done]
        if not books or len(self.done) >= BOOKS_PER_CASE:
            await self.close(client)
            self.complete()
            return
        book = books[0]
        self.done.add(book.tag)
        self.reading = book.tag
        self.book_mark = state.books[-1] if state.books else None
        self.message_mark = state.message_count
        self.waited_from = self.clock()
        await client.apply(book.tag)

    async def close(self, client: Any) -> None:
        """Close the bookcase if it is still open (its books still listed)."""
        if self.case and self._contents(client):
            try:
                await client.apply(self.case)
            except ConnectionError:
                raise
            except Exception:
                log.debug("reading: closing the bookcase failed", exc_info=True)
        self.case = 0


class ReadingTripTask(BotTask):
    """One owner-started reading trip (module docstring)."""

    def __init__(self, graph: Any, maps: tuple[str, ...], *, label: str = "",
                 clock=time.monotonic, safety: SafetyPolicy | None = None,
                 follow_up: Any = None, resume: dict[str, Any] | None = None):
        super().__init__(f"reading-trip:{label or maps[0]}")
        self.graph = graph
        self.maps = tuple(maps)
        self.label = label or maps[0]
        self.clock = clock
        self.safety = safety or SafetyPolicy()
        # An async callable the engine awaits once this trip ended
        # (TaskEngine._follow_up), and the request it restarts.
        self.follow_up = follow_up
        self.resume = resume
        self.child: BotTask | None = None
        self.stops: dict[str, list[curiosity.Target]] = {}
        self.skipped: dict[str, int] = {}
        self.unreached: list[str] = []
        # Maps with stops she stood on this trip.
        self.reached: set[str] = set()
        self.walking_to = ""
        self.started = 0.0
        self.attacks = 0
        self.knowledge_before: dict[str, int] = {}
        self.counts = {"npcs": 0, "pages": 0, "signs": 0, "bookcases": 0, "failed": 0}
        self.books = {"read": 0, "beyond": 0, "empty": 0, "unreadable": 0, "no_answer": 0}
        self.failures: dict[str, int] = {}
        self._summary: dict[str, Any] | None = None

    async def start(self, client: Any) -> None:
        await super().start(client)
        self.started = self.clock()
        self.knowledge_before = knowledge.added(client)
        # Her memory is asked once a trip (on the tick: bounded waits).
        talked = curiosity._known(client, knowledge.NPC,
                                  since=time.time() - curiosity.NPC_AGAIN_SECONDS)
        read = curiosity._known(client, knowledge.SIGN)
        for path in self.maps:
            stops, skipped = plan(client, self.graph, path, talked=talked, read=read)
            self.stops[path] = stops
            for reason, count in skipped.items():
                self.skipped[reason] = self.skipped.get(reason, 0) + count
        total = 0
        for path in self.maps:
            room = max(0, MAX_STOPS - total)
            self.stops[path] = self.stops[path][:room]
            total += len(self.stops[path])
        log.info("reading trip to %s: %d stops on %d maps", self.label, total,
                 len(self.maps))
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("reading-trip", f"{self.label}: {total} stops")

    async def tick(self, client: Any) -> None:
        if self.status == TaskStatus.READY:
            await self.start(client)
        if self.clock() - self.started > TRIP_SECONDS:
            await self._drop_child(client)
            self._finish(client, f"the trip ran over {TRIP_SECONDS / 60:.0f} minutes")
            return
        if self.child is not None:
            await self.child.tick(client)
            if self.child.status in (TaskStatus.COMPLETE, TaskStatus.FAILED):
                self._child_ended(client, self.child)
                self.child = None
            return
        if self.attacks >= ATTACKS_PER_TRIP:
            self._finish(client, f"attacked {self.attacks} times while reading")
            return
        # Her safety first: heal, eat or hold before the next stop.
        if not await self.safety.enforce(client):
            return
        here = client.state.map.path
        remaining = self.stops.get(here, [])
        if remaining:
            self.reached.add(here)
            stop = min(remaining, key=lambda s: _distance(client, s.x, s.y))
            remaining.remove(stop)
            self.child = self._stop_task(stop)
            return
        self.child = self._look(here)
        if self.child is not None:
            return
        path = self._next_map(here)
        if path is None:
            self._finish(client, self._unreached_reason())
            return
        self.walking_to = path
        self.child = self._walk(client, path)

    def _look(self, here: str) -> BotTask | None:
        """What she still does on this map after its stops: nothing."""
        return None

    def _next_map(self, here: str) -> str | None:
        return next((path for path in self.maps
                     if self.stops.get(path) and path != here), None)

    def _walk(self, client: Any, path: str) -> BotTask:
        # Home first by rod when that is the shorter walk, or the only one
        # (a deep map with no walking route out), as a farm town trip.
        from .navigation import NavigateThenTask, _ArriveTask, recall_first_walk
        walk = NavigateThenTask(self.graph, path, _ArriveTask("reading-trip"),
                                combat_approach=True, safety=self.safety)
        walk.gives_up_on_friends = True
        return recall_first_walk(walk)

    def _stop_task(self, stop: curiosity.Target) -> BotTask:
        if stop.kind == "bookcase":
            return BookcaseTask(self.graph, stop, clock=self.clock, safety=self.safety)
        return curiosity.CuriosityTask(self.graph, stop, clock=self.clock,
                                       safety=self.safety, limit_seconds=STOP_SECONDS,
                                       outing=False, map_leaves=MAP_LEAVES)

    def _child_ended(self, client: Any, child: BotTask) -> None:
        if self.walking_to and not isinstance(child, (BookcaseTask, curiosity.CuriosityTask)):
            path, self.walking_to = self.walking_to, ""
            if child.status == TaskStatus.FAILED or client.state.map.path != path:
                # Nothing more on that map this trip.
                self.unreached.append(path)
                self.stops[path] = []
                self._note_failure(
                    f"could not reach {path}: {child.error or 'ended elsewhere'}")
                from .navigation import FRIEND_CLOSED
                if FRIEND_CLOSED in (child.error or ""):
                    # He closes the way to the other maps too: the trip ends,
                    # after what there is to read on the map she is on.
                    for other in self.maps:
                        if other == client.state.map.path:
                            continue
                        if other not in self.reached and other not in self.unreached:
                            self.unreached.append(other)
                        self.stops[other] = []
            return
        if isinstance(child, BookcaseTask):
            for outcome, count in child.outcomes.items():
                self.books[outcome] += count
            if any(child.outcomes.values()) or child.status == TaskStatus.COMPLETE:
                self.counts["bookcases"] += 1
        elif child.status == TaskStatus.COMPLETE:
            kind = getattr(getattr(child, "target", None), "kind", "")
            if kind == "npc":
                self.counts["npcs"] += 1
                self.counts["pages"] += int(getattr(child, "pages", 0))
            elif kind == "sign":
                self.counts["signs"] += 1
        if child.status == TaskStatus.FAILED:
            if "attacked" in (child.error or ""):
                self.attacks += 1
            self._failed(child.error or "failed")

    def _failed(self, reason: str) -> None:
        """A stop that failed."""
        self.counts["failed"] += 1
        self._note_failure(reason)

    def _note_failure(self, reason: str) -> None:
        reason = reason[:REASON_CHARS]
        self.failures[reason] = self.failures.get(reason, 0) + 1

    def _unreached_reason(self) -> str:
        """Why a trip that ran out of stops failed: it reached none of the
        maps it planned stops on (empty when it reached one, or planned
        none)."""
        if self.reached or not self.unreached:
            return ""
        first = next(iter(self.failures), "")
        return f"reached none of its maps: {first}" if first else "reached none of its maps"

    async def _drop_child(self, client: Any) -> None:
        child, self.child = self.child, None
        if isinstance(child, BookcaseTask):
            await child.close(client)
        elif isinstance(child, curiosity.CuriosityTask):
            await child.abandon(client)
        elif isinstance(child, looking.LookAroundTask):
            await child.end(client, "the trip was over")

    def _finish(self, client: Any, reason: str) -> None:
        self._summary = self.summary(client)
        text = self.summary_text()
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("reading-trip-done", text)
        log.info("reading trip ended: %s%s", text, f" ({reason})" if reason else "")
        if reason:
            self.fail(reason)
        else:
            self.complete()

    def summary(self, client: Any = None) -> dict[str, Any]:
        """What she read: talks, pages, signs, bookcases and books by
        outcome, the new knowledge rows by kind, what was skipped and why,
        maps she could not reach and stops that failed."""
        if client is None:
            if self._summary is not None:
                return self._summary
            new: dict[str, int] = {}
        else:
            after = knowledge.added(client)
            new = {kind: after.get(kind, 0) - self.knowledge_before.get(kind, 0)
                   for kind in after if after.get(kind, 0) > self.knowledge_before.get(kind, 0)}
        return {"place": self.label, "maps": list(self.maps), **self.counts,
                "books": dict(self.books), "new_knowledge": new,
                "skipped": dict(self.skipped), "unreached": list(self.unreached),
                "failures": dict(self.failures),
                "returns_to": (self.resume or {}).get("type", "")}

    def end_summary(self) -> dict[str, Any]:
        """The summary and its text, for the engine's last task."""
        return {**self.summary(), "text": self.summary_text()}

    def summary_text(self) -> str:
        s = self._summary or self.summary()
        books = s["books"]
        new = s["new_knowledge"]
        parts = [f"{s['place']}: talked to {s['npcs']} NPCs ({s['pages']} pages)",
                 f"{s['signs']} signs", f"{s['bookcases']} bookcases",
                 f"{books['read']} books read"]
        if books["beyond"]:
            parts.append(f"{books['beyond']} beyond her literacy")
        parts.append("new knowledge: " + (", ".join(f"{count} {kind}"
                                                    for kind, count in sorted(new.items()))
                                          or "none"))
        if s["skipped"].get("npcs_heard"):
            parts.append(f"{s['skipped']['npcs_heard']} NPCs heard this week")
        if s["unreached"]:
            parts.append(f"{len(s['unreached'])} maps not reached")
        if s["failed"]:
            parts.append(f"{s['failed']} stops failed")
        return "; ".join(parts)

    def detail(self) -> str:
        """For the dashboard's task trace."""
        left = sum(len(stops) for stops in self.stops.values())
        return (f"{self.counts['npcs']} talks · {self.counts['signs']} signs · "
                f"{self.counts['bookcases']} bookcases · {self.books['read']} books · "
                f"{left} stops left")


class ExploreTask(ReadingTripTask):
    """Her own trip to maps she has not seen (agenda.py): she walks to each,
    with or without something to read there, and looks around it once she has
    read that (looking.py). A walk of EXPLORE_WALK_SECONDS gives up the maps
    left: they lie together (agenda.Agenda._explore)."""

    walk_since = 0.0

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        # Maps she has looked around, or begun to.
        self.looked: set[str] = set()
        self.counts["looks"] = 0
        # Hurt or attacked as she looked around: the trip is over, at once.
        self.fled = False

    def keep_sight(self, client: Any) -> None:
        """Autoplay ends the trip as it is: keep what she saw so far."""
        if isinstance(self.child, looking.LookAroundTask):
            self.child.keep(client, "the trip was cut short")
            self.counts["looks"] += 1

    def _child_ended(self, client: Any, child: BotTask) -> None:
        if isinstance(child, looking.LookAroundTask):
            self.counts["looks"] += 1
            self.fled = child.fled
            return
        super()._child_ended(client, child)

    async def tick(self, client: Any) -> None:
        if (self.walking_to and self.child is not None and
                self.clock() - self.walk_since > EXPLORE_WALK_SECONDS):
            path, self.walking_to = self.walking_to, ""
            await self._drop_child(client)
            await client.clear_actions()
            here = client.state.map.path
            if here in self.maps:
                # There, and still busy (a fight on arrival).
                self.reached.add(here)
            for other in self.maps:
                if other not in self.reached and other not in self.unreached:
                    self.unreached.append(other)
                    self.stops[other] = []
            if here != path:
                self._note_failure(f"could not reach {path}: the walk took over "
                                   f"{EXPLORE_WALK_SECONDS / 60:.0f} minutes")
            self._finish(client, self._unreached_reason())
            return
        await super().tick(client)
        if self.fled and self.status == TaskStatus.RUNNING:
            # Not held here until she has healed (SafetyPolicy.enforce), with
            # no walk to defend her: whatever comes next takes her away.
            self._finish(client, "")

    def detail(self) -> str:
        return f"{super().detail()} · {self.counts['looks']} maps looked around"

    def _look(self, here: str) -> BotTask | None:
        if here not in self.maps or here in self.looked:
            return None
        self.reached.add(here)
        self.looked.add(here)
        return looking.LookAroundTask(self.graph, here, clock=self.clock, safety=self.safety)

    def summary_text(self) -> str:
        return f"{super().summary_text()}; looked around {self.counts['looks']} maps"

    def _next_map(self, here: str) -> str | None:
        if here in self.maps:
            self.reached.add(here)
        return next((path for path in self.maps
                     if path != here and path not in self.unreached and
                     (path not in self.reached or self.stops.get(path))), None)

    def _walk(self, client: Any, path: str) -> BotTask:
        from .catalog_quest_tasks import allow_quest_transit
        self.walk_since = self.clock()
        walk = super()._walk(client, path)
        allow_quest_transit(walk.navigation, client)
        return walk
