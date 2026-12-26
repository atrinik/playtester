"""Gates that a switch elsewhere opens for a short while (docs/ROUTING.md).

The map graph has a closed gate as a wall. Where the owner has approved it,
PASSAGES names a switch, the square before the gate and the one behind it,
and the graph gets one edge from the switch to the square behind. Taking
that edge (GatePassage) is: stand on the switch, pull it, walk to the gate
by the ordinary route and step through before it closes.

The content decides whether a named passage exists: no edge is made unless
the switch is there, resets by itself and is connected to a gate between
the two squares. CLOSED_COLUMNS names the columns of a map that are closed
to her from top to bottom, because a trap lies between its two sides:
closing only the trap's plates left the ledge beside them open.
"""

from __future__ import annotations

import time
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

_CITY = "/shattered_islands/strakewood_island/underground_city/underground_city_"
Square = tuple[int, int]

# Map -> (switch, square before the gate, square behind it). Each way
# through a gate is its own passage.
PASSAGES: dict[str, tuple[tuple[Square, Square, Square], ...]] = {
    _CITY + "2_3_-1": (((19, 18), (13, 2), (15, 2)),
                       ((15, 1), (15, 2), (13, 2))),
}
CLOSED_COLUMNS: dict[str, range] = {_CITY + "2_3_-2": range(5, 10)}

# A server tick (config.h MAX_TIME, 125 ms): a switch's ``exp`` counts them.
TICK_SECONDS = 0.125


@dataclass(frozen=True, slots=True)
class GateSwitch:
    """What a passage's edge needs besides its squares: the switch's name,
    the square before the gate and how long the gate stays open."""
    name: str
    near: Square
    seconds: float


def compile_passages(source: str, switches: dict[Square, tuple[str, str, int]],
                     gates: dict[Square, str],
                     passages: dict | None = None
                     ) -> list[tuple[Square, Square, GateSwitch]]:
    """(switch square, square behind, GateSwitch) of each passage of
    ``source`` that its content bears out. ``switches``: square -> (name,
    connection, reset ticks); ``gates``: closed gate -> connection."""
    found = []
    for switch, near, far in (PASSAGES if passages is None else passages).get(source, ()):
        name, connection, ticks = switches.get(switch, ("", "", 0))
        between = ((near[0] + far[0]) // 2, (near[1] + far[1]) // 2)
        if (ticks > 0 and connection and gates.get(between) == connection and
                max(abs(near[0] - far[0]), abs(near[1] - far[1])) == 2):
            found.append((switch, far, GateSwitch(name, near, ticks * TICK_SECONDS)))
    return found


class GatePassage:
    """One trip's try at one gate (NavigateTask._pass_gate). ``walk`` is the
    walk from the switch to the gate, planned before the pull so that no
    second of the open gate goes to planning."""

    # Pulls on one trip; then the passage is closed for the trip.
    TRIES = 4
    # She pulls only with this share of her health, and waits this long
    # for it, or for the switch to show underfoot.
    HEALTH = 0.9
    WAIT_SECONDS = 120.0
    # A switch will not move until it has reset itself.
    RESET_MARGIN_SECONDS = 3.0
    STEP_SECONDS = 0.4

    def __init__(self, edge: Any):
        self.edge = edge
        self.tries = 0
        # The switch is pulled and she is on her way to the gate.
        self.running = False
        self.walk: Any = None
        self.pulled_at = float("-inf")
        self.waiting_since: float | None = None
        self.stepped_at = float("-inf")

    @property
    def switch(self) -> Square:
        return self.edge.x, self.edge.y

    @staticmethod
    def clock() -> float:
        return time.monotonic()

    def gate_shut(self) -> bool:
        return self.clock() - self.pulled_at >= self.edge.gate.seconds

    def resetting(self) -> bool:
        return (self.clock() - self.pulled_at <
                self.edge.gate.seconds + self.RESET_MARGIN_SECONDS)

    def waited_out(self) -> bool:
        """Whether a wait at the switch has lasted too long."""
        now = self.clock()
        if self.waiting_since is None:
            self.waiting_since = now
        return now - self.waiting_since > self.WAIT_SECONDS

    @staticmethod
    def healthy(stats: dict) -> bool:
        most = float(stats.get("maxhp", 0) or 0)
        return most > 0 and float(stats.get("hp", 0) or 0) >= GatePassage.HEALTH * most

    def underfoot(self, ground: Iterable[Any]) -> Any:
        """The switch she stands on, by name (the server sends no type for
        what lies on the ground)."""
        name = self.edge.gate.name.casefold()
        return next((item for item in ground
                     if item.tag > 0 and item.name.casefold().strip() == name), None)
