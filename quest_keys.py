"""The keys a locked quest door needs, and which one to fetch next.

A quest's place can lie behind several locks whose keys sit behind each
other: a named monster holds the key to the door that shuts off the next
one. ``next_key`` works out, from the world graph alone, the fewest keys she
is strong enough to fetch that open a way there, and the first of them she
can get to now. ``agenda.py`` asks once per set of keys she holds, on the
planner worker, and autoplay fetches that key (navigation.KeyHuntTask).
"""

from __future__ import annotations

from typing import Any, Iterable

from . import planner, unlocks


def fetchable(graph: Any, access: Iterable[str], level: int) -> dict[str, tuple]:
    """Per lock she lacks: the carriers of its key up to ``level``, weakest
    first. A key whose name fits several locks never shows in her access."""
    ambiguous = unlocks.ambiguous_aliases(getattr(graph, "access_item_names", {}) or {})
    found = {}
    for lock_id, carriers in (getattr(graph, "key_carriers", {}) or {}).items():
        kept = tuple(sorted(
            (carrier for carrier in carriers
             if 0 < carrier.level <= level and
             carrier.key_name.casefold().strip() not in ambiguous),
            key=lambda carrier: (carrier.level, carrier.map_path, carrier.x, carrier.y)))
        if kept and lock_id not in access:
            found[lock_id] = kept
    return found


def next_key(graph: Any, origin: tuple[str, tuple[int, int]], access: frozenset[str],
             goals: tuple[str, ...], carriers: dict[str, tuple]) -> tuple[Any, str] | None:
    """(carrier, lock id) of the key to fetch now on the way to every map of
    ``goals``, or None when the ``carriers``' keys open no way. A few
    whole-world searches: for the planner worker (PlannedKeys)."""
    graph = graph.planner_view(planner.worker_generation())
    source, xy = origin

    def opens(keys: set[str]) -> bool:
        return all(goal in graph.reachable_maps(
            source, xy, allow_locked=access | keys, stop_maps={goal}) for goal in goals)

    needed = set(carriers)
    if not opens(needed):
        return None
    # The strongest carrier's key is left out first, if it can be.
    for lock_id in sorted(needed, key=lambda lock: (-carriers[lock][0].level, lock)):
        if opens(needed - {lock_id}):
            needed.discard(lock_id)
    states = set(graph._component_states(source, xy, None, allow_locked=access)[0])

    def in_reach(carrier: Any) -> bool:
        """Her walk reaches the carrier's own room, not just its map."""
        room = graph._component(carrier.map_path, (carrier.x, carrier.y), allow_locked=access)
        return bool(room) and (carrier.map_path, min(room)) in states

    return min(((carrier, lock_id) for lock_id in needed for carrier in carriers[lock_id]
                if in_reach(carrier)),
               key=lambda found: (found[0].level, found[1]), default=None)


class PlannedKeys:
    """next_key's answers, worked out on the planner worker and kept while
    her keys and her level stay the same."""

    LIMIT = 64

    def __init__(self, graph: Any):
        self.graph = graph
        self._jobs: dict[tuple, Any] = {}

    def next(self, origin: tuple[str, tuple[int, int]], access: frozenset[str],
             goals: Iterable[str], level: int) -> tuple[Any, str] | None | bool:
        """The key to fetch, None for no way, or False while it is worked out."""
        goals = tuple(sorted(set(goals)))
        carriers = fetchable(self.graph, access, level)
        if not carriers:
            return None
        key = (origin, access, goals, frozenset(carriers))
        job = self._jobs.get(key)
        if job is None:
            if len(self._jobs) >= self.LIMIT:
                self._jobs.clear()
            self.graph.planner_view()
            job = self._jobs[key] = planner.submit(
                next_key, self.graph, origin, access, goals, carriers)
        if not job.done():
            return False
        if job.cancelled() or job.exception() is not None:
            # A replaced planner worker, or a start square she cannot stand on.
            del self._jobs[key]
            return None
        return job.result()
