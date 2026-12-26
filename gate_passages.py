"""Gates that a switch elsewhere opens for a short while (docs/ROUTING.md).

The map graph has a closed gate as a wall. Where the owner has approved it,
PASSAGES names a switch, the square before the gate and the one behind it,
and the graph gets one edge from the switch to the square behind. Taking
that edge (GatePassage) is: stand on the switch, pull it, and take the
ordinary route to the gate, whose last edge is the step through it.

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
# A gate this close to its switch is a step or two away.
BESIDE = 3


@dataclass(frozen=True, slots=True)
class GateSwitch:
    """What a passage's edge needs besides its squares: the switch's name,
    the square before the gate and how long the gate stays open."""
    name: str
    near: Square
    seconds: float
    # The edge is the step from ``near`` through the open gate, the last of
    # the walk after a pull; never in the graph.
    through: bool = False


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
    """One trip's tries at one gate (NavigateTask._pass_gate)."""

    # Pulls on one trip; then the passage is closed for the trip.
    TRIES = 2
    # Before a walk of any length she pulls only with this share of her
    # health and of her SP, and waits at the switch this long for it, or for whatever
    # else is missing. A gap this long between two looks (a fight held the
    # trip) starts the wait afresh.
    HEALTH = 0.9
    SP = 0.8
    # She does not pull with a creature this close closing the way.
    HELD_REACH = 2
    WAIT_SECONDS = 120.0
    WAIT_GAP_SECONDS = 5.0
    # A switch will not move until it has reset itself.
    RESET_MARGIN_SECONDS = 3.0
    STEP_SECONDS = 0.4

    def __init__(self, edge: Any):
        self.edge = edge
        self.tries = 0
        # The switch is pulled and she is on her way to the gate.
        self.running = False
        # Plans the walk to the gate before the pull.
        self.plan: Any = None
        # That walk's edges, once planned (none: it stays on the map).
        self.walk: Any = None
        # What was excluded when that found no walk: she waits for it.
        self.barred: set | None = None
        self.pulled_at = float("-inf")
        self.stepped_at = float("-inf")
        self._waiting: tuple[float, float] | None = None

    @staticmethod
    def clock() -> float:
        return time.monotonic()

    def gate_shut(self) -> bool:
        return self.clock() - self.pulled_at >= self.edge.gate.seconds

    def note_pull(self, client: Any) -> None:
        self.tries += 1
        self.running, self._waiting = True, None
        self.pulled_at = self.clock()
        self._pulls(client)[self.edge.source] = self.pulled_at + self.edge.gate.seconds

    @staticmethod
    def _pulls(client: Any) -> dict[str, float]:
        """When the gate she last opened on each map shuts. Kept on her
        client, not on the trip: a pull on either side while it is open
        shuts it (handle.c), whichever trip opened it."""
        pulls = getattr(client, "gate_pulls", None)
        if pulls is None:
            pulls = client.gate_pulls = {}
        return pulls

    def resetting(self, client: Any) -> bool:
        return self.clock() < (self._pulls(client).get(self.edge.source, float("-inf")) +
                               self.RESET_MARGIN_SECONDS)

    def waited_out(self) -> bool:
        """Whether a wait at the switch has lasted too long."""
        now = self.clock()
        if self._waiting is None or now - self._waiting[1] > self.WAIT_GAP_SECONDS:
            self._waiting = now, now
        self._waiting = self._waiting[0], now
        return now - self._waiting[0] > self.WAIT_SECONDS

    def rested(self, stats: dict) -> bool:
        """Whether her health and SP are good for the walk; a gate beside
        its switch asks for none."""
        near = self.edge.gate.near
        if max(abs(self.edge.x - near[0]), abs(self.edge.y - near[1])) <= BESIDE:
            return True
        most = float(stats.get("maxhp", 0) or 0)
        return (most > 0 and float(stats.get("hp", 0) or 0) >= self.HEALTH * most and
                float(stats.get("sp", 0) or 0) >=
                self.SP * float(stats.get("maxsp", 0) or 0))

    def underfoot(self, ground: Iterable[Any]) -> Any:
        """The switch she stands on, by name (the server sends no type for
        what lies on the ground)."""
        name = self.edge.gate.name.casefold()
        return next((item for item in ground
                     if item.tag > 0 and item.name.casefold().strip() == name), None)
