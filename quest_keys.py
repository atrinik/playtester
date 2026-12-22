"""The keys a locked quest door needs, and which one to fetch next.

A quest's place can lie behind several locks whose keys sit behind each
other: a named monster holds the key to the door that shuts off the next
one. ``next_key`` works out, from the world graph alone, keys she is strong
enough to fetch that open a way there, none of them needless, and the first of
them she can get to now. ``agenda.py`` asks once per set of keys she holds, on the
planner worker, and autoplay fetches that key (navigation.KeyHuntTask).
"""

from __future__ import annotations

from typing import Any, Iterable

from . import planner, unlocks
from .requirements import NAME_LOCK_PREFIX


def fetchable(graph: Any, access: Iterable[str], level: int) -> dict[str, tuple]:
    """Per lock she lacks: the carriers of its key up to ``level``, weakest
    first. A key whose name fits several locks never shows in her access,
    except for a lock that asks for that very name."""
    ambiguous = unlocks.ambiguous_aliases(getattr(graph, "access_item_names", {}) or {})
    found = {}
    for lock_id, carriers in (getattr(graph, "key_carriers", {}) or {}).items():
        kept = tuple(sorted(
            (carrier for carrier in carriers
             if 0 < carrier.level <= level and
             (lock_id.startswith(NAME_LOCK_PREFIX) or
              carrier.key_name.casefold().strip() not in ambiguous)),
            key=lambda carrier: (carrier.level, carrier.map_path, carrier.x, carrier.y)))
        if kept and lock_id not in access:
            found[lock_id] = kept
    return found


def next_key(graph: Any, origin: tuple[str, tuple[int, int]], access: frozenset[str],
             goals: tuple[str, ...], level: int) -> tuple[Any, str] | None:
    """(carrier, lock id) of the key to fetch now on the way to every map of
    ``goals``, or None when no key a carrier up to ``level`` holds opens one.
    A few whole-world searches: for the planner worker (planner.Answers)."""
    carriers = fetchable(graph, access, level)
    if not carriers:
        return None
    source, xy = origin

    def opens(keys: set[str]) -> bool:
        # An urgent route waits for one search, not for all of them.
        planner.serve_urgent()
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
