"""Short farm visits to a neighbouring map while hers waits for respawns
(COMBAT.md, "Visits while a farm map respawns").

This module holds what needs no circuit: what a map is worth by now, and how
far its first pull square is. Which neighbour is safe, and the visit itself,
are FarmCircuitTask's (navigation.py).
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from typing import Any

# The mean seconds a spawn point takes where its map does not say
# (navigation.spawn_point_seconds: the content's own archetype).
DEFAULT_RESPAWN_SECONDS = 315.0
# A neighbour's first pull square may be this many seconds' walk away.
MAX_WALK_SECONDS = 60.0
# A neighbour is worth a visit from this many creatures expected up.
MIN_READY = 0.5
# The most time on the neighbour, and for the whole visit, walks included.
MAX_STAY_SECONDS = 240.0
MAX_VISIT_SECONDS = 600.0
# While she farms for XP, a neighbour whose kill pays under this share of one
# on her own farm is no visit.
MIN_KILL_SHARE = 0.5
# A visit is over once she has been there POOR_SECONDS and gained under
# POOR_SHARE of what her own farm's rating pays in that time.
POOR_SECONDS = 90.0
POOR_SHARE = 0.25
# On the neighbour with nothing to fight and no experience for this long,
# she goes back.
QUIET_SECONDS = 45.0
# A neighbour she could not reach or patrol is left alone this long.
BACKOFF_SECONDS = 30 * 60.0
# How often she looks for a neighbour while she waits.
CHECK_SECONDS = 15.0


@dataclass(slots=True)
class FarmVisit:
    """A visit under way."""

    path: str
    # Her farm's own child task, resumed as it was left.
    home: Any
    home_map: str
    started_at: float
    # On the neighbour since then, and when something last happened there.
    arrived_at: float = 0.0
    active_at: float = 0.0
    exp: int = 0
    # Her experience when she arrived.
    arrived_exp: int = 0


def respawn_means(spawns) -> list[float]:
    """The mean respawn seconds of each spawn square of ``spawns``: one
    spawn point lists every kind it can roll, and brings back one."""
    squares: dict[tuple[int, int], float] = {}
    for spawn in spawns:
        squares[(spawn.x, spawn.y)] = max(
            squares.get((spawn.x, spawn.y), 0.0),
            float(spawn.respawn_seconds or 0.0) or DEFAULT_RESPAWN_SECONDS)
    return list(squares.values())


def kill_pay(spot: dict | None) -> float | None:
    """What one kill of a rated spot pays by the analyzer, or None."""
    rate, kills = ((spot or {}).get(key) for key in ("xp_hour", "kills_hour"))
    if not all(isinstance(value, (int, float)) and math.isfinite(value)
               for value in (rate, kills)) or kills <= 0:
        return None
    return rate / kills


def expected_ready(spawns, seconds: float | None) -> float:
    """How many of ``spawns`` are expected up ``seconds`` after all were
    down (None: she has not cleared them, so all). A spawn point tries at a
    steady pace with a fixed chance (spawn_point_seconds)."""
    means = respawn_means(spawns)
    if seconds is None:
        return float(len(means))
    return sum(1.0 - math.exp(-max(0.0, seconds) / mean) for mean in means)


def seam_walk_tiles(graph, home: str, start: tuple[int, int], path: str,
                    goals) -> int | None:
    """The steps from ``start`` on ``home`` to the nearest of ``goals`` on
    the map ``path`` tiled to it, over these two maps alone; None with no
    such way. Two small maps: cheap enough for the event loop."""
    offset = next(((dx, dy) for other, dx, dy in graph._seam_neighbours(home)
                   if other == path), None)
    if offset is None:
        return None
    here, there = graph.nodes[home], graph.nodes[path]
    dx, dy = offset
    wanted = {(x + dx, y + dy) for x, y in goals}

    def open_square(x: int, y: int) -> bool:
        for node, ox, oy in ((here, 0, 0), (there, dx, dy)):
            point = (x - ox, y - oy)
            if 0 <= point[0] < node.width and 0 <= point[1] < node.height:
                return (node.walkable(*point) and
                        point not in node.occupied and
                        point not in node.automatic_exits)
        return False

    seen = {start}
    queue = deque([(start, 0)])
    while queue:
        (x, y), steps = queue.popleft()
        if (x, y) in wanted:
            return steps
        for sx in (-1, 0, 1):
            for sy in (-1, 0, 1):
                step = (x + sx, y + sy)
                if step not in seen and open_square(*step):
                    seen.add(step)
                    queue.append((step, steps + 1))
    return None
