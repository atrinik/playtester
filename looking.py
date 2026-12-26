"""Looking around a map she has never been to (owner request, 2026-12-26).

Her exploring trips (reading.ExploreTask) went to a map, found nobody to talk
to and nothing to read there, and turned for home about a second after they
arrived: of the last 45, 42 had no stop at all, and every one taught her
nothing. So she now looks around each map she explores:

- **She walks to where she has not looked yet**: the nearest square she can
  walk to on that map with no spot she stood on within ``SIGHT``, until none
  is left, at most ``SPOTS`` of them and for ``LOOK_SECONDS``.
- **Only while it is safe enough.** She goes no further once her health is
  under ``MIN_HEALTH``, a hostile that is not far below her
  (``NavigateThenTask.outclassed_in``) or a hostile player is in view, or
  something she cannot see acts on her. Hurt or attacked, she ends the trip
  there (``fled``): only a walk defends her, so she must not stand still.
  Every walk is a ``NavigateThenTask`` with her safety policy, and her
  emergency recall watches this as it does any trip.
- **She notes what she saw**: the creatures, the people who stand there and
  what tells the place (``navigation.SCENERY_TYPES``), as one ``sight`` row of her
  knowledge (knowledge.py), so her journal, diary, thoughts and the Sera chat
  know the place.

A name comes from the game's content, never from the screen alone: another
player's name, or one a player gave, is never noted.
"""

from __future__ import annotations

import logging
import time
from collections import Counter
from typing import Any

from . import curiosity, knowledge
from .client import map_object_visual_name
from .tasks import BotTask, SafetyPolicy, TaskStatus

log = logging.getLogger(__name__)

# How far around her a spot counts as looked at (she sees 8 squares).
SIGHT = 6
SPOTS = 5
LOOK_SECONDS = 90.0
# After she arrives or a walk ends, until the map around her has come in.
SETTLE_SECONDS = 1.5
MIN_HEALTH = 0.7
# Names a note lists of each sort, the rarest first.
LISTED = 10


class LookAroundTask(BotTask):
    """Look around the map she stands on (module docstring). Never fails: what
    she saw until it ended is what she knows."""

    def __init__(self, graph: Any, path: str, *, clock=time.monotonic,
                 safety: SafetyPolicy | None = None):
        super().__init__(f"look-around:{path}")
        self.graph, self.path, self.clock = graph, path, clock
        self.safety = safety or SafetyPolicy()
        self.child: BotTask | None = None
        self.started = self.settles_at = 0.0
        self.began_at = 0.0             # wall clock, as message times are
        self.stood: list[tuple[int, int]] = []
        # The squares she set out for: one she cannot get to is not tried again.
        self.went: list[tuple[int, int]] = []
        self.creatures: dict[int, str] = {}
        self.people: set[str] = set()
        self.scenery: dict[tuple[int, int, str], str] = {}
        self.cut_short = ""
        # Hurt or attacked when it ended.
        self.fled = False
        self._kept = False
        # When a weak hostile was last in view.
        self._weak_at = float("-inf")
        self._named = {name for source, _, _, name, _ in
                       getattr(graph, "dialogue_npcs", ()) if source == path}
        self._foes = {spawn.named for spawn in
                      (getattr(graph, "named_spawns", None) or {}).get(path, ())
                      if spawn.named}

    async def start(self, client: Any) -> None:
        await super().start(client)
        self.started = self.clock()
        self.settles_at = self.started + SETTLE_SECONDS
        self.began_at = time.time()

    async def tick(self, client: Any) -> None:
        if self.status == TaskStatus.READY:
            await self.start(client)
        here = client.state.map.path == self.path
        if here:
            self.see(client)
        why = self.danger(client)
        if why:
            await self.end(client, why)
            return
        if self.clock() - self.started > LOOK_SECONDS:
            await self.end(client, "it took too long")
            return
        if self.child is not None:
            await self.child.tick(client)
            if self.child.status in (TaskStatus.COMPLETE, TaskStatus.FAILED):
                self.child = None
                self.settles_at = self.clock() + SETTLE_SECONDS
            return
        if not here:
            # Pushed over the edge, and no walk under way to bring her back.
            await self.end(client, "she left the map")
            return
        if self.clock() < self.settles_at:
            return
        square = self._here(client)
        if square not in self.stood:
            self.stood.append(square)
        spot = self._next_spot(square)
        if spot is None:
            await self.end(client, "")
            return
        self.went.append(spot)
        self.child = self._walk(spot)

    def _walk(self, spot: tuple[int, int]) -> BotTask:
        from .navigation import NavigateThenTask, _ArriveTask
        walk = NavigateThenTask(self.graph, self.path, _ArriveTask("look-around"),
                                destination_xy=spot, combat_approach=True,
                                safety=self.safety)
        walk.navigation.tolerance = 1
        walk.gives_up_on_friends = True
        return walk

    @staticmethod
    def _here(client: Any) -> tuple[int, int]:
        return client.state.map.world_x, client.state.map.world_y

    def _next_spot(self, here: tuple[int, int]) -> tuple[int, int] | None:
        """The nearest square on foot she has not looked at from near by."""
        if len(self.went) >= SPOTS:
            return None
        looked = (*self.stood, *self.went)
        return min((square for square in self.graph._component(self.path, here)
                    if all(_apart(square, spot) > SIGHT for spot in looked)),
                   key=lambda square: (_apart(square, here), square), default=None)

    def danger(self, client: Any) -> str:
        """Why she goes no further, or ""."""
        from .internals import _hostiles
        from .navigation import FarmCircuitTask, NavigateThenTask
        stats = client.state.stats
        most = float(stats.get("maxhp", 0) or 0)
        if most and float(stats.get("hp", 0) or 0) < MIN_HEALTH * most:
            self.fled = True
            return "she was hurt"
        hostiles, players = _hostiles(client, self.graph, None)
        attacked = curiosity._attacked(client, self.began_at)
        if players:
            self.fled = attacked
            return "a hostile player was near"
        weak = NavigateThenTask.outclassed_in(client, hostiles, graph=self.graph)
        strong = next((obj for *_, obj in hostiles if obj.target_id not in weak), None)
        if strong is not None:
            self.fled = attacked
            return f"{self._creature(client, strong) or 'something hostile'} was near"
        if hostiles:
            # Weak ones alone: her walk deals with them.
            self._weak_at = self.clock()
        elif attacked and (self.clock() - self._weak_at >
                           FarmCircuitTask.ATTACK_WINDOW_SECONDS):
            # Not by a weak one she has just killed or walked past.
            self.fled = True
            return "something out of sight attacked her"
        return ""

    def _creature(self, client: Any, obj: Any) -> str:
        """The creature's name by the game's content, or "" (docstring)."""
        if obj.name in self._foes:
            return obj.name
        levels = getattr(self.graph, "monster_levels", None) or {}
        for name in (obj.name, map_object_visual_name(client, obj)):
            known = self.graph._semantic_name(name or "")
            if known in levels:
                return known
        return ""

    def see(self, client: Any) -> None:
        """Take in what is in view on this map."""
        m = client.state.map
        node = self.graph.nodes.get(self.path)
        names = getattr(self.graph, "scenery_names", None) or {}
        for (x, y), tile in m.tiles.items():
            at = m.world_x + x - m.width // 2, m.world_y + y - m.height // 2
            if tile.fogged or node is None or not (
                    0 <= at[0] < node.width and 0 <= at[1] < node.height):
                continue
            for obj in tile.objects.values():
                if obj.target_id:
                    if obj.name in self._named:
                        self.people.add(obj.name)
                    elif name := self._creature(client, obj):
                        self.creatures[obj.target_id] = name
                    continue
                name = names.get(self.graph._semantic_name(
                    map_object_visual_name(client, obj)))
                if name:
                    self.scenery[(*at, name)] = name

    def note(self) -> str:
        """What she saw, in words; "" for nothing worth a note."""
        parts = [f"{title}: {', '.join(found)}." for title, found in (
            ("Creatures", _counted(self.creatures.values())),
            ("People", sorted(self.people)[:LISTED]),
            ("Also there", _counted(self.scenery.values()))) if found]
        if parts and self.cut_short:
            parts.append(f"She did not see all of it: {self.cut_short}.")
        return " ".join(parts)

    def keep(self, client: Any, why: str) -> None:
        """Keep what she saw, once."""
        if self._kept:
            return
        self._kept, self.cut_short = True, why
        note = self.note()
        if note:
            knowledge.capture_sight(client, self.path, self._name(), note)

    async def end(self, client: Any, why: str) -> None:
        child, self.child = self.child, None
        if child is not None:
            await client.clear_actions()
        self.keep(client, why)
        note = self.note()
        client.record_action("look-around", f"{self.path}: {len(self.stood)} spots; "
                                            f"{note or 'nothing to note'}")
        log.info("looked around %s from %d spots%s", self.path, len(self.stood),
                 f" ({why})" if why else "")
        self.complete()

    def _name(self) -> str:
        node = self.graph.nodes.get(self.path)
        return str(getattr(node, "name", "") or "") or self.path.rsplit("/", 1)[-1]


def _apart(one: tuple[int, int], other: tuple[int, int]) -> int:
    return max(abs(one[0] - other[0]), abs(one[1] - other[1]))


def _counted(names: Any) -> list[str]:
    """The names with how many of each, the rarest first."""
    found = sorted(Counter(names).items(), key=lambda item: (item[1], item[0]))
    return [f"{name} ({count})" if count > 1 else name for name, count in found[:LISTED]]
