"""Persistent state-driven progression root for hands-free characters."""

from __future__ import annotations

import contextlib
import logging
import re
import sqlite3
import time

from . import curiosity, guidance, route_events, self_improvement, storage, unlocks
from .client import AtrinikClient
from .catalog_quest_tasks import (CatalogQuestTask, ManaCrystalUpgradeTask,
                                  POLICIES, QuestErrandTask)
from .navigation import (ERRAND_HOME_ARRIVED, RECALL_REQUIRED_LEVEL,
                         FarmCircuitTask, NavigateTask, NavigateThenTask, RecoveryTask,
                         _ArriveTask,
                         out_of_league_marks, residents_out_of_league,
                         begin_errand_home, smith_unreachable,
                         cure_funding_farm, cure_funding_farm_alerts,
                         cure_funding_farm_home,
                         has_working_recall, heal_restock_alerts, identify_alerts, bag_alerts,
                         recall_alerts, route_death_origin, spell_goal_alerts,
                         settle_cure_funding_farm,
                         WorldGraph, analyzer_farm_selection,
                         farm_home_first, farm_home_walk,
                         farming_unsafe_reason, food_reserve, hungry,
                         PLANNING, TempleFoodPlanner)
from .alerts import HUNGRY_FOOD
from .hunger import food_obsolete
from .model import apartment_layout
from .quest_tasks import EscapingDesertedIslandTask
from .route_blocks import active_subjects, map_subject
from .tasks import (BotTask, FarmTask, RetrieveItemsTask, SafetyPolicy,
                    TaskStatus, unprepared_for_trips)

log = logging.getLogger(__name__)


class AutoplayTask(BotTask):
    """Bootstrap a character and keep autonomous progression running.

    This root deliberately owns child replacement.  A reconnect between ticks
    preserves the in-memory child; a connection lost during a child's tick
    drops that child, and a process restart reconstructs the phase, both from
    live quest and character state, so none needs a dashboard submission.
    """

    # Rebuilds its child from the server's state after a reconnect.
    survives_disconnect = True

    MANA_CRYSTAL_LEVEL = 18
    MANA_CRYSTAL_QUEST = "Gandyld's Mana Crystal"
    MANA_CRYSTAL_RECOVERY_RETRY = 24 * 60 * 60
    # The alchemists' pool lies past Old Outpost maps whose residents reach
    # level 24 (troll elite soldiers): wait until she outlevels them well.
    MANA_CRYSTAL_UPGRADE_LEVEL = 30
    MANA_CRYSTAL_UPGRADE_RETRY = 24 * 60 * 60
    # Galann's Revenge: Torathog (level 19) hides in the Old Outpost, past
    # the same level-24 trolls as the crystal's pool, so from the same
    # level. Its reward, the ring of the prayers (mana regeneration +1,
    # poison +8%), is worn by the equip loop where it beats a ring she
    # wears (owner request, 2026-12-06).
    GALANN_QUEST = "Galann's Revenge"
    GALANN_LEVEL = MANA_CRYSTAL_UPGRADE_LEVEL
    GALANN_RETRY = 24 * 60 * 60
    # Its time cap follows its route: the crystal trip's 30 minutes
    # (ManaCrystalUpgradeTask.MAX_SECONDS) cover its 14 transitions from
    # Gandyld to the pool and back, about 128 s each; Galann's legs are
    # counted (_mana_crystal_errand_maps, 23 from Brynknot to Torathog and
    # back), plus ERRAND_APPROACH_TRANSITIONS from where she farms.
    ERRAND_SECONDS_PER_TRANSITION = 128
    ERRAND_APPROACH_TRANSITIONS = 10
    # A mana-crystal errand is skipped while a map it crosses saw a death,
    # or a pack or out-damaged failure, this recently. A week: her Old
    # Outpost deaths came one to three days apart (2026-11-18, 11-19,
    # 11-22), so the day-long failure backoff sent her back after each;
    # route events are kept a week (route_events.EVENT_MAX_AGE).
    MANA_CRYSTAL_DANGER_SECONDS = 7 * 24 * 60 * 60
    MANA_CRYSTAL_APARTMENT = (
        "/shattered_islands/strakewood_island/apartments/apartment_cheap")
    # A switch to the recovery phase, or to an errand trip home
    # (_start_errand_home), waits at most this long for the circuit's
    # essential trip or farm fight: farm combat can pull the next target,
    # and a cure trip can stall.
    HANDOVER_SECONDS = 120.0
    # While she carries unpaid stock, the wait for its settling trip.
    HANDOVER_UNPAID_SECONDS = 300.0
    # A priest whose food trip failed is passed over this long.
    TEMPLE_PRIEST_RETRY = 60 * 60
    # After a failed walk home before farming (farm_home_first), she farms
    # from where she stands for this long.
    FARM_HOME_FIRST_RETRY = 15 * 60
    # A farm circuit with no XP, map, HP or SP change, and no step further
    # than FARM_STALL_RADIUS squares from where that began, for this long
    # is stuck (_end_stalled_farm): twice the circuit's own no-XP check
    # (FarmCircuitTask.FARM_NO_PROGRESS_SECONDS). Looks further apart than
    # FARM_STALL_GAP_SECONDS (a disconnect, an operator hold) start the
    # count again.
    FARM_STALL_SECONDS = 20 * 60.0
    FARM_STALL_GAP_SECONDS = 60.0
    FARM_STALL_RADIUS = 3

    def __init__(self, graph: WorldGraph, *, target_level: int = 115):
        super().__init__(f"autoplay:level-{max(1, int(target_level))}")
        self.graph = graph
        self.target_level = max(1, int(target_level))
        self.child: BotTask | None = None
        self.phase = "bootstrap"
        self._intro_complete = False
        self._mana_recovery_attempted = False
        # Whether the wait for a ready recall (_mana_crystal_recall_ready)
        # is already recorded.
        self._mana_recall_wait_recorded = False
        # Whether an unreadable route-event database is already logged.
        self._mana_route_events_warned = False
        self._retry_at = 0.0
        self._consecutive_failures = 0
        self._awaiting_ranking_recorded = False
        self._temple_food_retry_at = 0.0
        # The temple ranking, off the event loop (ROUTING 1.12).
        self.food_planner = TempleFoodPlanner()
        self._farm_home_first_retry_at = 0.0
        # Priests whose food trip failed, until when they are passed over.
        self._failed_priests: dict[str, float] = {}
        # Whether this hunger episode already tried a second priest.
        self._hunger_fallback_used = False
        # The farm circuit's pending maintenance backoffs. Each rebuilt
        # circuit inherits them, so it does not restart an errand that just
        # failed (live: the walk to a full apartment chest, every cycle).
        self._circuit_backoffs: dict[str, float] = {}
        # Since when a due switch to the recovery phase waits for the
        # circuit (AutoplayTask.HANDOVER_SECONDS).
        self._handover_since: float | None = None
        # The farm stall watch (_end_stalled_farm): the circuit watched,
        # what she last looked like, the square that began it, since when,
        # and when it was last looked at.
        self._stall_child: BotTask | None = None
        self._stall_mark: tuple | None = None
        self._stall_anchor = (0, 0)
        self._stall_since = 0.0
        self._stall_seen_at = 0.0
        self.safety = SafetyPolicy()
        # Per errand, the transitions its fixed legs took when its route
        # was last checked (_mana_crystal_errand_maps).
        self._errand_transitions: dict[str, int] = {}
        # The owner hint (guidance.py) the "owner-hint" phase walks to.
        self._owner_hint = ""

    def _needs_temple_food(self, client: AtrinikClient) -> bool:
        """Starving where nothing else will feed her.

        The farm circuit feeds her itself unless one of its maintenance trips
        is under way, and a hostile-route abort finishes first. Any other phase can outlast her food: a slow, depleted
        character once starved to death still walking to the apartment chest.
        """
        # Login and reconnect enter "playing" before the inventory replay;
        # the food she carries is unknown until it arrives.
        if (not getattr(client.state, "inventory_replay_complete", True) or
                time.monotonic() < self._temple_food_retry_at or
                not hungry(client)):
            return False
        child = self.child
        if child is None:
            return True
        if self.phase == "temple-food":
            return False
        if isinstance(child, FarmCircuitTask):
            return child.needs_outside_food()
        # Once Gandyld's quest has started, the starter is handing over the
        # crystal; replacing it then loses the reward until a checkpoint
        # reconnect, and apartment recovery would look for it in vain.
        return not (self.phase == "mana-crystal-starter" and
                    self.MANA_CRYSTAL_QUEST in client.state.quests)

    async def _start_temple_food(self, client: AtrinikClient) -> bool:
        """Pause the current phase for the free temple food service.

        False also while the priest ranking runs off the loop
        (TempleFoodPlanner): the current phase carries on meanwhile."""
        now = time.monotonic()
        if not self.food_planner.planning and (
                self.phase != "temple-food" or self.child is None):
            # A new hunger episode, not the fallback after a failed trip
            # (whose ranking may finish once the failed trip is gone).
            self._hunger_fallback_used = False
        self._failed_priests = {
            name: until for name, until in self._failed_priests.items()
            if until > now}
        trip = self.food_planner.trip(self.graph, client,
                                      exclude=self._avoided_priests())
        if trip is PLANNING:
            return False
        if trip is None:
            self._temple_food_retry_at = (
                now + FarmCircuitTask.TEMPLE_FOOD_RETRY_SECONDS)
            log.warning("starving, but no temple priest is reachable")
            return False
        paused = f"{self.phase}: {self.child.name}" if self.child else "idle"
        if self.phase == "mana-crystal-recovery":
            # Interrupted before an outcome; it runs again once she has eaten.
            self._mana_recovery_attempted = False
        await client.clear_actions()
        await client.set_combat(False)
        await client.clear_target()
        await self._set_child(client, "temple-food", trip)
        self._retry_at = 0.0
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("autoplay-hunger",
                     f"food {int(client.state.stats.get('food', 0) or 0)}; "
                     f"paused {paused}")
        return True

    def _avoided_priests(self) -> tuple[str, ...]:
        """Priests whose food trip failed recently; farm circuits skip them too."""
        now = time.monotonic()
        return tuple(name for name, until in self._failed_priests.items()
                     if until > now)

    async def _temple_food_failed(self, client: AtrinikClient) -> bool:
        """Settle a failed temple food trip; True when another one started.

        That priest is passed over for a while. Once per hunger episode the
        nearest other priest reachable from where she now stands is tried at
        once: live, Sera retried an unreachable Talrain every cycle while
        Friar Marcus, who fed her each time, was a few maps away. Otherwise
        it takes the ordinary child-failure path: after that short backoff a
        fresh farm circuit is built, which feeds her itself (from a priest
        not passed over, or a shop), and autoplay's own temple trips wait
        the usual retry time.
        """
        assert self.child is not None
        failed = f"{self.phase}: {self.child.name}: {self.child.error}"
        priest = getattr(getattr(self.child, "task", None), "priest", "")
        if priest:
            self._failed_priests[priest] = (
                time.monotonic() + self.TEMPLE_PRIEST_RETRY)
        self.food_planner.forget()
        if not self._hunger_fallback_used and hungry(client):
            self._hunger_fallback_used = True
            if await self._start_temple_food(client):
                log.warning("autoplay temple food failed: %s; "
                            "trying another priest", failed)
                recorder = getattr(client, "record_action", None)
                if recorder is not None:
                    recorder("autoplay-retry",
                             f"{failed}; trying another priest")
                return True
            if self.food_planner.planning:
                # Its ranking runs off the loop: the failed trip ends now
                # (recorded as a retry), and the next ticks start the trip
                # it finds.
                log.warning("autoplay temple food failed: %s; "
                            "ranking another priest", failed)
                return False
        self._temple_food_retry_at = (
            time.monotonic() + FarmCircuitTask.TEMPLE_FOOD_RETRY_SECONDS)
        return False

    async def _start_mana_crystal_detours(self, client: AtrinikClient) -> bool:
        """Start the mana crystal's start, recovery or upgrade when due.

        Every path that starts one comes here. None starts while she has
        neither a usable heal nor a ready recall below UNPREPARED_HEALTH
        (unprepared_for_trips): it is postponed, and she farms (or rests on
        the farm) meanwhile. Live, on 2026-11-22, the mana-crystal-upgrade
        errand took her into the Old Outpost with no heals and no recall,
        and she died there.

        The errands are optional, so a due one also waits for a ready
        recall (_mana_crystal_recall_ready), however she can heal, and is
        skipped while its route is dangerous (_mana_crystal_route_danger).
        Live, on 2026-11-24, she went back into the Old Outpost with a
        healing spell, three empty recall wands and three deaths there in
        the past week.
        """
        # Its own safety policy reads the same heal as a farm's would:
        # SafetyPolicy._usable_heal depends only on her inventory, SP and
        # the healing patterns, which no farm changes (farms tune only the
        # heal and flee thresholds).
        if unprepared_for_trips(client, self.safety):
            return False
        # Nor while she farms to fund her cure (cure_funding_farm): the
        # cure comes first, and a detour is no place for a depleted
        # character.
        if cure_funding_farm(client) or cure_funding_farm_home(client):
            return False
        if self._needs_mana_crystal_start(client):
            detour, start = "start", self._start_mana_crystal_detour
        elif self._needs_mana_crystal_recovery(client):
            detour, start = "recovery", self._start_mana_crystal_recovery
        elif self._needs_mana_crystal_upgrade(client):
            detour, start = "upgrade", self._start_mana_crystal_upgrade
        elif self._needs_galann(client):
            # Galann's Revenge, through the same Old Outpost and under the
            # same recall, route and backoff rules ("galann").
            detour, start = "galann", self._start_galann
        else:
            return False
        if not self._mana_crystal_recall_ready(client, detour):
            return False
        if self._mana_crystal_route_danger(client, detour):
            return False
        await start(client)
        return True

    def _mana_crystal_recall_ready(self, client: AtrinikClient,
                                   detour: str) -> bool:
        """Whether she has a ready recall for a mana-crystal errand: the
        farm's emergency recall candidates (a known-empty wand is none).
        A healing spell is not enough on its own: on such a long, optional
        trip a recall is the way out when a pack overwhelms her. The wait
        is recorded once until a recall is ready again."""
        if FarmTask.emergency_recall_candidates(client):
            self._mana_recall_wait_recorded = False
            return True
        if not self._mana_recall_wait_recorded:
            self._mana_recall_wait_recorded = True
            recorder = getattr(client, "record_action", None)
            if recorder is not None:
                recorder("mana-crystal-wait",
                         f"{detour}: no ready recall source")
        return False

    def _mana_crystal_backed_off(self, client: AtrinikClient,
                                 detour: str) -> bool:
        """Whether the errand ``detour`` waits out a persisted backoff
        (GameState.mana_crystal_retry_until, a wall-clock deadline)."""
        backoffs = getattr(client.state, "mana_crystal_retry_until", None) or {}
        return time.time() < float(backoffs.get(detour, 0.0) or 0.0)

    @staticmethod
    def _back_off_mana_crystal(client: AtrinikClient, detour: str,
                               until: float) -> None:
        """Persist the errand's deadline in her character memory."""
        setter = getattr(client, "set_mana_crystal_retry", None)
        if setter is not None:
            setter(detour, until)
            return
        backoffs = dict(getattr(client.state, "mana_crystal_retry_until",
                                None) or {})
        backoffs[detour] = float(until)
        client.state.mana_crystal_retry_until = backoffs

    def _mana_crystal_legs(self, client: AtrinikClient, detour: str
                           ) -> tuple[list[str], tuple[int, int] | None, bool]:
        """The errand's own stops from a fixed origin, the square it
        starts from (None when unknown), and whether that origin is fixed.

        Not from where she happens to stand: the road from her farm is the
        farm's, and its failures would skip the errand for good. The
        upgrade runs from Gandyld's map to the pool and back. The opening
        reward (to Gandyld) and a recovery (to the apartment chest) start
        from route_death_origin, as the route-death checks do: her
        savebed, an apartment one left by its recorded return; without
        one, where she stands, which is then not fixed."""
        gandyld = ManaCrystalUpgradeTask.GANDYLD_MAP
        if detour == "galann":
            # From Galann, to Torathog and back.
            policy = POLICIES[self.GALANN_QUEST]
            galann = policy.start.place
            target = policy.parts["Enemy of the Past"].action.place
            return [galann.map_path, target.map_path, galann.map_path], None, True
        if detour == "upgrade":
            pool = POLICIES[self.MANA_CRYSTAL_QUEST].parts[
                ManaCrystalUpgradeTask.PART].action.place
            return ([gandyld, pool.map_path, gandyld] if pool is not None
                    else [gandyld]), None, True
        try:
            origin = route_death_origin(client, self.graph)
        except Exception:
            origin = None
        if origin is not None:
            home, xy, fixed = origin[0], origin[1], origin[3]
        else:
            home, xy, fixed = client.state.map.path, None, False
        return [home, gandyld if detour == "start"
                else FarmCircuitTask._apartment(client)], xy, fixed

    def _mana_crystal_errand_maps(self, client: AtrinikClient,
                                  detour: str) -> set[str]:
        """The maps the errand ``detour`` crosses: the fewest-transition
        routes between its stops (_mana_crystal_legs; gates follow her
        access set), and the stops themselves. An origin that is only
        where she stands (no savebed) is left out: she is there already,
        usually farming it."""
        stops, source_xy, fixed = self._mana_crystal_legs(client, detour)
        maps = set(stops)
        try:
            access = unlocks.unlock_state(client, self.graph).access
        except Exception:
            access = None
        transitions = 0
        for source, destination in zip(stops, stops[1:]):
            try:
                route = self.graph.route(source, destination, access=access,
                                         source_xy=source_xy)
            except (ValueError, KeyError):
                route = []
            transitions += len(route)
            maps.update(edge.source for edge in route)
            maps.update(edge.destination for edge in route)
            source_xy = None
        # Its legs' length sizes a quest errand's time cap (_start_galann).
        self._errand_transitions[detour] = transitions
        if not fixed and stops[0] not in stops[1:]:
            maps.discard(stops[0])
        maps.discard("")
        return maps

    @staticmethod
    def _overworld(path: str) -> bool:
        return re.search(r"/world_-?\d+_-?\d+$", path) is not None

    def _mana_crystal_dangers(self, client: AtrinikClient,
                              maps: set[str]) -> list[tuple[float, str]]:
        """Within MANA_CRYSTAL_DANGER_SECONDS, as (time, what): her deaths
        on ``maps`` (post-mortems, and route events' deaths in transit,
        kept a week), and pack or out-damaged failures (farm reviews and
        kit failures, self_improvement) on the errand's dungeon maps, its
        maps off the overworld: the overworld road is shared with her
        farms, whose fights are theirs. A fight with another player in it
        is not the route's."""
        now = time.time()
        since = now - self.MANA_CRYSTAL_DANGER_SECONDS
        dungeon = {path for path in maps if not self._overworld(path)}
        found: list[tuple[float, str]] = []

        def stamp(value) -> float:
            try:
                return float(value or 0.0)
            except (TypeError, ValueError):
                return 0.0

        def pvp(entry: dict) -> bool:
            return any(route_events.player_attacker(client, who)
                       for who in (entry.get("attackers") or {}))

        for report in getattr(client, "post_mortems", None) or ():
            if not isinstance(report, dict):
                continue
            when, path = stamp(report.get("time")), str(report.get("map") or "")
            if when >= since and path in maps and not pvp(report):
                found.append((when, f"death on {path}"))
        store = getattr(client, "_memory_store", None)
        character = (getattr(client.state, "player_name", "") or
                     getattr(getattr(client, "config", None), "character", ""))
        if callable(store) and character:
            subjects = {map_subject(path): path for path in maps}
            try:
                rows = store().route_events(
                    character, since=since, timeout=route_events.WRITE_TIMEOUT)
            except (sqlite3.Error, OSError, ValueError, AttributeError) as error:
                # Fail open on the other sources: a busy database never
                # blocks the errand on its own.
                if not self._mana_route_events_warned:
                    self._mana_route_events_warned = True
                    log.warning("mana-crystal route check: route events "
                                "not readable (%s)", error)
                rows = []
            else:
                self._mana_route_events_warned = False
            # A death to a player records no route event (route_events).
            found.extend((when, f"death in transit on {subjects[subject]}")
                         for when, subject, signal, _ in rows
                         if signal == route_events.DEATH and subject in subjects)
        for record in (getattr(client.state, "farm_adaptations", None) or {}).values():
            if not isinstance(record, dict):
                continue
            for entry in (list(record.get("reviews", ()) or ()) +
                          list(record.get("kit_failures", ()) or ())):
                if not isinstance(entry, dict):
                    continue
                when, path = stamp(entry.get("time")), str(entry.get("map") or "")
                cause = str(entry.get("cause") or "")
                if (when >= since and path in dungeon and
                        cause in self_improvement.KIT_HAZARD_CAUSES and
                        not pvp(entry)):
                    found.append((when, f"{cause} failure on {path}"))
        return found

    def _mana_crystal_route_danger(self, client: AtrinikClient,
                                   detour: str) -> bool:
        """Whether the errand ``detour`` is skipped for a dangerous route.

        A death on a map the errand crosses, or a pack or out-damaged
        failure on one of its dungeon maps (_mana_crystal_dangers), within
        MANA_CRYSTAL_DANGER_SECONDS skips it until the newest one is that
        old, persisted as its backoff, so the decision
        (mana-crystal-skipped) is taken and recorded once per window.
        """
        dangers = self._mana_crystal_dangers(
            client, self._mana_crystal_errand_maps(client, detour))
        if not dangers:
            return False
        newest, what = max(dangers)
        until = newest + self.MANA_CRYSTAL_DANGER_SECONDS
        self._back_off_mana_crystal(client, detour, until)
        log.warning("mana-crystal %s skipped: %d recent failure(s) on its "
                    "route, newest %s", detour, len(dangers), what)
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("mana-crystal-skipped",
                     f"{detour}: {len(dangers)} death(s) or pack failure(s) "
                     f"on its route within "
                     f"{self.MANA_CRYSTAL_DANGER_SECONDS // 86400} days, "
                     f"newest {what}; retry after "
                     f"{time.strftime('%Y-%m-%d %H:%M', time.gmtime(until))} UTC")
        return True

    def _needs_mana_crystal_start(self, client: AtrinikClient) -> bool:
        """Collect Gandyld's safe 50-SP opening reward exactly once."""
        return bool(
            client.state.quests_loaded and
            int(client.state.stats.get("level", 0) or 0) >=
            self.MANA_CRYSTAL_LEVEL and
            self.MANA_CRYSTAL_QUEST not in client.state.quests and
            not any("gandyld's mana crystal" in item.name.casefold()
                    for item in client.state.inventory) and
            not self._mana_crystal_backed_off(client, "start")
        )

    def _has_mana_crystal(self, client: AtrinikClient) -> bool:
        return any("gandyld's mana crystal" in item.name.casefold()
                   for item in client.state.inventory)

    def _needs_mana_crystal_recovery(self, client: AtrinikClient) -> bool:
        quest = client.state.quests.get(self.MANA_CRYSTAL_QUEST)
        return bool(
            client.state.quests_loaded and quest is not None and
            quest.status != "completed" and
            not self._has_mana_crystal(client) and
            not self._mana_recovery_attempted and
            not self._mana_crystal_backed_off(client, "recovery"))

    def _needs_mana_crystal_upgrade(self, client: AtrinikClient) -> bool:
        """Take the crystal to the alchemists' pool and report to Gandyld.

        The pool also makes a new crystal when hers is lost, so this runs
        whether or not she carries one.
        """
        quest = client.state.quests.get(self.MANA_CRYSTAL_QUEST)
        return bool(
            client.state.quests_loaded and quest is not None and
            quest.status != "completed" and
            any(part.name == ManaCrystalUpgradeTask.PART and
                part.status not in ("done", "completed", "failed")
                for part in quest.parts) and
            int(client.state.stats.get("level", 0) or 0) >=
            self.MANA_CRYSTAL_UPGRADE_LEVEL and
            not self._mana_crystal_backed_off(client, "upgrade"))

    def _needs_galann(self, client: AtrinikClient) -> bool:
        """Galann's Revenge, until it is completed: start it with Galann,
        kill Torathog and take the ring (QuestErrandTask)."""
        if not getattr(client.state, "quests_loaded", False):
            return False
        quest = (getattr(client.state, "quests", None) or {}).get(self.GALANN_QUEST)
        return bool(
            (quest is None or quest.status != "completed") and
            int(client.state.stats.get("level", 0) or 0) >= self.GALANN_LEVEL and
            not self._mana_crystal_backed_off(client, "galann"))

    def _errand_seconds(self, client: AtrinikClient, detour: str) -> float:
        """A quest errand's time cap, sized to its route: its legs'
        transitions (counted by the route check, _mana_crystal_errand_maps)
        and ERRAND_APPROACH_TRANSITIONS, at ERRAND_SECONDS_PER_TRANSITION;
        never below the crystal trip's 30 minutes."""
        if detour not in self._errand_transitions:
            self._mana_crystal_errand_maps(client, detour)
        transitions = (self._errand_transitions.get(detour, 0) +
                       self.ERRAND_APPROACH_TRANSITIONS)
        return max(float(QuestErrandTask.MAX_SECONDS),
                   transitions * float(self.ERRAND_SECONDS_PER_TRANSITION))

    async def _start_galann(self, client: AtrinikClient) -> None:
        await client.clear_actions()
        await client.set_combat(False)
        await client.clear_target()
        # The kill fights with the build she fields: the circuit it replaces
        # left it on the client (FarmCircuitTask._field_build).
        await self._set_child(client, "galann-revenge", QuestErrandTask(
            self.graph, POLICIES[self.GALANN_QUEST],
            max_seconds=self._errand_seconds(client, "galann"),
            combat_build=str(getattr(client, "active_build", "") or "")))

    async def _start_mana_crystal_upgrade(
            self, client: AtrinikClient) -> None:
        await client.clear_actions()
        await client.set_combat(False)
        await client.clear_target()
        await self._set_child(client, "mana-crystal-upgrade",
                              ManaCrystalUpgradeTask(self.graph))

    async def _start_mana_crystal_detour(
            self, client: AtrinikClient) -> None:
        await client.clear_actions()
        await client.set_combat(False)
        await client.clear_target()
        await self._set_child(
            client, "mana-crystal-starter",
            CatalogQuestTask(
                self.graph, POLICIES[self.MANA_CRYSTAL_QUEST],
                stop_after_start=True,
                start_reward_pattern=r"Gandyld's Mana Crystal"))

    async def _start_mana_crystal_recovery(
            self, client: AtrinikClient) -> None:
        self._mana_recovery_attempted = True
        # Her own apartment, at the container her index puts the crystal
        # in (else the first).
        apartment = FarmCircuitTask._apartment(client)
        layout = apartment_layout(apartment)
        row = next((row for row in storage.stored(client.state)
                    if "mana crystal" in str(row.get("name", "")).casefold()), None)
        spot = storage.row_spot(row) if row is not None else layout.spots[0]
        if spot not in layout.spots:
            spot = layout.spots[0]
        try:
            await client.clear_actions()
            await client.set_combat(False)
            await client.clear_target()
            await self._set_child(
                client, "mana-crystal-recovery",
                NavigateThenTask(
                    self.graph, apartment,
                    RetrieveItemsTask(
                        layout.container_name(spot), (r"Gandyld's Mana Crystal",),
                        require_match=True, indexer=storage.plain_indexer()),
                    destination_xy=spot, combat_approach=True))
        except ConnectionError:
            # Setup was interrupted before the recovery ran to an outcome.
            self._mana_recovery_attempted = False
            if self.phase == "mana-crystal-recovery":
                self.child = None
            raise

    def _owner_hint_usable(self, client: AtrinikClient, row: dict) -> bool:
        """A hint is a low-risk step: an authored map that is not the one
        she stands on, not owner-blocked, whose residents are not all
        marked out of her league, and with no recent death or pack failure
        on it or on her way there (the mana-crystal errands' route check,
        _mana_crystal_dangers). A dangerous one waits HINT_RETRY_SECONDS,
        recorded on the hint, and longer each time (GuidanceStore.hint_waits)."""
        path = str(row["data"].get("destination") or "")
        if path not in self.graph.nodes:
            return False
        if path == client.state.map.path and row["data"].get("x") is None:
            # She is there already: checked.
            found = guidance.store(client)
            if found is not None:
                found.hint_finished(row["id"], True, f"already on {path}")
            return False
        if map_subject(path) in active_subjects(client):
            return False
        if residents_out_of_league(self.graph, (path,), out_of_league_marks(client)):
            return False
        dangers = self._mana_crystal_dangers(client, self._owner_hint_maps(client, path))
        if dangers:
            found = guidance.store(client)
            if found is not None:
                found.hint_waits(row["id"], f"{max(dangers)[1]} within "
                                 f"{self.MANA_CRYSTAL_DANGER_SECONDS // 86400} days")
            return False
        return True

    def _owner_hint_maps(self, client: AtrinikClient, path: str) -> set[str]:
        """The hint's map and the maps on her fewest-transition way there."""
        maps = {path}
        try:
            access = unlocks.unlock_state(client, self.graph).access
        except Exception:
            access = None
        try:
            route = self.graph.route(client.state.map.path, path, access=access)
        except (ValueError, KeyError):
            route = []
        for edge in route:
            maps.update((edge.source, edge.destination))
        # Where she stands is hers already (usually her farm).
        maps.discard(client.state.map.path)
        maps.add(path)
        maps.discard("")
        return maps

    async def _start_owner_hint(self, client: AtrinikClient) -> bool:
        """Walk to the place an owner hint asks her to check out (guidance.py),
        when an optional trip is safe: never unprepared for trips, never while
        she farms to fund a cure. Her safety policy guards the walk as it
        guards any; arriving is the hint's outcome, and her observations
        record what she sees there."""
        found = guidance.store(client)
        if found is None:
            return False
        if unprepared_for_trips(client, self.safety):
            return False
        if cure_funding_farm(client) or cure_funding_farm_home(client):
            return False
        # As for the mana-crystal errands (_mana_crystal_recall_ready): an
        # optional trip waits for a ready recall, however she can heal.
        if not FarmTask.emergency_recall_candidates(client):
            return False
        hint = found.next_hint(lambda row: self._owner_hint_usable(client, row))
        if hint is None:
            return False
        data = hint["data"]
        xy = (int(data["x"]), int(data["y"])) if data.get("x") is not None else None
        await client.clear_actions()
        await client.set_combat(False)
        await client.clear_target()
        found.hint_started(hint["id"])
        self._owner_hint = hint["id"]
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("owner-hint", f"{hint['id']}: {guidance.describe(hint)}")
        try:
            await self._set_child(client, "owner-hint", NavigateTask(
                self.graph, data["destination"], xy, tolerance=2 if xy else 0))
        except ConnectionError:
            self._owner_hint_ended(client, False, "the connection dropped")
            self.child = None
            raise
        return True

    def _owner_hint_ended(self, client: AtrinikClient, ok: bool, detail: str) -> None:
        """Every way a hint walk ends: arrived, failed, a dropped connection,
        or another phase taking over (_set_child)."""
        if not self._owner_hint:
            return
        found = guidance.store(client)
        if found is not None and self._owner_hint:
            found.hint_finished(self._owner_hint, ok, detail)
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("owner-hint-done" if ok else "owner-hint-failed",
                     f"{self._owner_hint}: {detail}")
        self._owner_hint = ""

    def _errand_path_usable(self, client: AtrinikClient, path: str) -> bool:
        """The owner hints' map checks (_owner_hint_usable) for a lead's
        errand: an authored map, not owner-blocked, its residents not all
        out of her league, no recent death or pack failure there or on her
        way."""
        if path not in self.graph.nodes or map_subject(path) in active_subjects(client):
            return False
        if residents_out_of_league(self.graph, (path,), out_of_league_marks(client)):
            return False
        return not self._mana_crystal_dangers(client, self._owner_hint_maps(client, path))

    async def _start_curious(self, client: AtrinikClient) -> bool:
        """An errand from a lead, else a short curious outing
        (curiosity.py), when an optional step is safe: the owner hints'
        rules for the errand's walk; an outing stays on her map."""
        if cure_funding_farm(client) or cure_funding_farm_home(client):
            return False
        if (not unprepared_for_trips(client, self.safety) and
                FarmTask.emergency_recall_candidates(client)):
            found = curiosity.next_errand(
                client, self.graph, lambda path: self._errand_path_usable(client, path))
            if found is not None:
                lead, path, xy = found
                await client.clear_actions()
                await client.set_combat(False)
                await client.clear_target()
                # The walk defends and heals itself (NavigateThenTask).
                walk = NavigateThenTask(self.graph, path, _ArriveTask("lead-errand"),
                                        destination_xy=xy, combat_approach=True,
                                        safety=self.safety)
                walk.navigation.tolerance = 2 if xy else 0
                curiosity.errand_started(client, lead, path)
                try:
                    await self._set_child(client, "lead-errand", walk)
                except ConnectionError:
                    curiosity.errand_ended(client, False, "the connection dropped")
                    self.child = None
                    raise
                return True
        task = await curiosity.outing(client, self.graph, self.safety)
        if task is None:
            return False
        if task.target.kind != "painting":
            # A look at a carried painting neither moves her nor drops her
            # guard (curiosity.py).
            await client.clear_actions()
            await client.set_combat(False)
            await client.clear_target()
        await self._set_child(client, "curiosity", task)
        return True

    async def _start_recovery(self, client: AtrinikClient) -> None:
        """Run the recovery phase while farming is unsafe (RecoveryTask)."""
        await client.clear_actions()
        await client.set_combat(False)
        await client.clear_target()
        self._handover_since = None
        # Recovery may end in a cure-funding farm: no stale no-spot wait.
        self._awaiting_ranking_recorded = False
        await self._set_child(client, "recovery", RecoveryTask(
            self.graph, backoffs=self._circuit_backoffs))

    async def _start_errand_home(self, client: AtrinikClient, detail: str) -> None:
        """End the farm circuit for its errand trip home
        (FarmCircuitTask.errand_home, navigation.request_errand_home): the
        farm's own walk to her savebed (farm_home_walk), defended and not
        strict, counted from now (begin_errand_home). There the next
        circuit runs the refused town trips first: it drops the retries
        strict refusals set on other maps
        (FarmCircuitTask._release_strict_retries). With her savebed unknown
        or unmapped meanwhile, the next tick chooses a farm afresh."""
        await client.clear_actions()
        await client.set_combat(False)
        await client.clear_target()
        self._handover_since = None
        path = getattr(client.state, "savebed_map", "") or ""
        xy = getattr(client.state, "savebed_xy", None)
        if not path or xy is None or path not in self.graph.nodes:
            self.child = None
            return
        begin_errand_home(client, detail)
        await self._set_child(client, "errand-home", farm_home_walk(
            self.graph, client, (path, (int(xy[0]), int(xy[1])))))

    def _errand_home_arrived(self, client: AtrinikClient) -> None:
        """Home from an errand trip, recorded: the circuit started next, at
        her savebed, runs the refused trips before it walks back to a farm
        (FarmCircuitTask._release_strict_retries). The smiths she could not
        reach from the farm (smith_unreachable) are tried again from here:
        identify-all goes to the cheapest she can reach from home."""
        smith_unreachable(client).clear()
        log.info("errand trip home arrived at %s", client.state.map.path)
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder(ERRAND_HOME_ARRIVED, f"at {client.state.map.path}")

    @staticmethod
    def _forget_stale_recall_note(client: AtrinikClient) -> None:
        """Clear the persisted recall-unavailable note once recall works
        again (a working source, or below RECALL_REQUIRED_LEVEL), so a
        later recall loss never shows an old reason. Depletion taking
        priority does not clear it: the recall is still missing."""
        level = int(client.state.stats.get("level", 0) or 0)
        if (getattr(client.state, "recall_unavailable", "") and
                (level < RECALL_REQUIRED_LEVEL or has_working_recall(client))):
            setter = getattr(client, "set_recall_unavailable", None)
            if setter is not None:
                setter("")
            else:
                client.state.recall_unavailable = ""
                client.state.recall_unavailable_at = 0.0

    def recovery_alerts(self, client: AtrinikClient
                        ) -> tuple[list[dict[str, str]], bool]:
        """Dashboard alerts while farming is unsafe, from live state, and
        whether she is waiting at her savebed on an alerted blocker (then
        the stuck alert would say nothing new). Also, in any phase, the
        recall note (recall_alerts), the heal-restock note
        (heal_restock_alerts), the identify note (identify_alerts), the
        spell goal's savings (spell_goal_alerts) and the
        readied-bag warning (bag_alerts), none
        of which blocks farming, and while she farms to fund her cure, its
        cure-unfunded warning (cure_funding_farm_alerts).

        The farming-suspended warning follows the live reason in any phase;
        the specific blockers come from the recovery phase.
        """
        if self.status != TaskStatus.RUNNING:
            return [], False
        recall = (bag_alerts(client) + recall_alerts(client) +
                  heal_restock_alerts(client) + identify_alerts(client) +
                  spell_goal_alerts(self.graph, client))
        reason = farming_unsafe_reason(client)
        if not reason:
            # Farming to fund the cure: its cure-unfunded warning, critical
            # while no farm spot is usable and she waits for one (an
            # explained wait, not being stuck).
            funding = cure_funding_farm_alerts(client)
            awaiting = bool(funding and self.child is None and
                            self._awaiting_ranking_recorded)
            if awaiting:
                funding = [dict(alert, level="critical",
                                text=alert["text"] + "; no farm spot is "
                                     "usable yet, so she waits for one")
                           for alert in funding]
            recall = funding + recall
            # A farm resting for want of a heal or a recall (at most
            # UNPREPARED_REST_LIMIT_SECONDS) is waiting, not stuck.
            resting = (isinstance(self.child, FarmCircuitTask) and
                       self.child.unprepared_resting())
            return recall, resting or awaiting
        alerts = [{"id": "farming-suspended", "level": "warn",
                   "text": f"Farming suspended: {reason}"}] + recall
        waiting = False
        if isinstance(self.child, RecoveryTask):
            blockers = self.child.alerts(client)
            alerts = blockers + alerts
            waiting = bool(blockers) and self.child.waiting(client)
        return alerts, waiting

    async def _set_child(self, client: AtrinikClient, phase: str,
                         child: BotTask) -> None:
        if self._owner_hint and phase != "owner-hint":
            # Another phase takes over a hint walk: it counts as a try.
            self._owner_hint_ended(client, False, f"{phase} took over")
        if self.phase == "lead-errand" and phase != "lead-errand":
            curiosity.errand_ended(client, False, f"{phase} took over")
        if self.phase == "curiosity" and isinstance(self.child, curiosity.CuriosityTask) \
                and self.child.status not in (TaskStatus.COMPLETE, TaskStatus.FAILED):
            # Close the dialog a curious talk opened.
            await self.child.abandon(client)
        if isinstance(self.child, FarmCircuitTask) and self.child is not child:
            # Likewise for a curious talk where a town trip ended.
            await self.child.end_town_curiosity(client)
        self.phase = phase
        self.child = child
        await child.start(client)
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("autoplay-phase", f"{phase}: {child.name}")

    async def _end_stalled_farm(self, client: AtrinikClient) -> bool:
        """End a farm circuit that has changed nothing for
        FARM_STALL_SECONDS: no XP, HP, SP or map change, and no step
        further than FARM_STALL_RADIUS squares from where that began. No
        farm, rest, trip or wait is known to do that for 20 minutes.

        Live, on 2026-12-10, she banked mana on world_19_73 of the Burnt
        Forest circuit at 23:38 and then held, full HP and SP, logging
        nothing but the clock's /time every 10 minutes, until the operator
        stopped her at 03:58: the circuit's own no-XP check never fired
        and the cause is not known. On 2026-12-11 she stepped between two
        squares of the Underground City for an hour, escaping hostiles in
        view that never came (FarmCircuitTask._recover_failed_navigation):
        every step was a change, so a watch that any step reset never
        fired; a step within the radius does not reset it. Here the hold
        is recorded
        (autoplay-farm-stall, with where one more, traced tick ended,
        FarmCircuitTask.traced_tick, and FarmCircuitTask.stall_report, so
        the next one names its cause), the leg map she stands on is
        quarantined as that check would
        (FarmCircuitTask.quarantine_stalled_leg), and the circuit fails
        into the usual retry, which chooses afresh. The count is per
        circuit (the watched circuit itself, not its id, which a new one
        can reuse): a new one starts its own.
        """
        if (self.phase != "adaptive-farming" or
                not isinstance(self.child, FarmCircuitTask)):
            self._stall_child = self._stall_mark = None
            return False
        now = time.monotonic()
        stats, m = client.state.stats, client.state.map
        mark = (int(stats.get("exp", 0) or 0), m.path,
                int(stats.get("hp", 0) or 0), int(stats.get("sp", 0) or 0))
        here = (m.world_x, m.world_y)
        moved = (max(abs(here[0] - self._stall_anchor[0]),
                     abs(here[1] - self._stall_anchor[1])) >
                 self.FARM_STALL_RADIUS)
        gap = now - self._stall_seen_at > self.FARM_STALL_GAP_SECONDS
        self._stall_seen_at = now
        if (self._stall_child is not self.child or mark != self._stall_mark or
                moved or gap):
            self._stall_child = self.child
            self._stall_mark, self._stall_since = mark, now
            self._stall_anchor = here
            return False
        if now - self._stall_since < self.FARM_STALL_SECONDS:
            return False
        minutes = int((now - self._stall_since) // 60)
        where = f"{m.path} ({m.world_x}, {m.world_y})"
        # The state that held her, before the traced tick acts.
        report = self.child.stall_report(client)
        try:
            traced = await self.child.traced_tick(client)
        except ConnectionError as exc:
            # As for the child's own tick (tick): rebuilt after the
            # reconnect, and recorded with the stall the tick found.
            log.warning("autoplay farm stalled %d min and lost its "
                        "connection (%s); rebuilding it after the reconnect",
                        minutes, exc or "closed")
            recorder = getattr(client, "record_action", None)
            if recorder is not None:
                recorder("autoplay-disconnect",
                         f"{self.phase}: {self.child.name}: "
                         f"farm stalled {minutes} min on {where}; {report}")
            self.child = None
            self._stall_child = self._stall_mark = None
            raise
        still = (f"no XP, HP or SP change and no step beyond "
                 f"{self.FARM_STALL_RADIUS} squares of {self._stall_anchor} "
                 f"for {minutes} min")
        detail = f"{still} on {where}; {traced}; {report}"
        log.warning("autoplay farm stalled: %s", detail)
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("autoplay-farm-stall", detail)
        self.child.quarantine_stalled_leg(client, still)
        self.child.fail(f"stalled for {minutes} min")
        self._stall_child = self._stall_mark = None
        await self._recover_child_failure(client)
        return True

    async def _recover_child_failure(self, client: AtrinikClient) -> None:
        assert self.child is not None
        self._consecutive_failures += 1
        delay = min(300.0, 5.0 * (2 ** min(5,
                                            self._consecutive_failures - 1)))
        detail = (f"{self.phase}: {self.child.name}: {self.child.error}; "
                  f"retry in {delay:.0f}s")
        log.warning("autoplay child failed: %s", detail)
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder("autoplay-retry", detail)
        await client.clear_actions()
        await client.set_combat(False)
        await client.clear_target()
        self.child = None
        self._retry_at = time.monotonic() + delay

    async def tick(self, client: AtrinikClient) -> None:
        if self.status == TaskStatus.READY:
            await self.start(client)
        if self.status != TaskStatus.RUNNING or client.state.phase != "playing":
            return

        self._forget_stale_recall_note(client)
        settle_cure_funding_farm(client)
        if not hungry(client):
            # Fed: the next hunger episode may try another priest again.
            self._hunger_fallback_used = False
        if (self._needs_temple_food(client) and
                await self._start_temple_food(client)):
            return

        if time.monotonic() < self._retry_at:
            await self.safety.enforce(client)
            return

        if self.child is not None:
            if await self._end_stalled_farm(client):
                return
            # Her curiosity and errands are optional: once farming is
            # unsafe, recovery takes over at once (_set_child closes a
            # curious talk and counts the errand as failed).
            if self.phase in ("curiosity", "lead-errand") and \
                    farming_unsafe_reason(client):
                await self._start_recovery(client)
                return
            # Unsafe to farm: the recovery phase replaces the circuit. Its
            # discretionary trips end now; an essential trip, or a fight on
            # the farm map, finishes first, for at most HANDOVER_SECONDS.
            # A strict town trip the circuit could not start from its spot
            # (FarmCircuitTask.errand_home) ends it the same way, for a walk
            # home (_start_errand_home).
            circuit = (self.phase == "adaptive-farming" and
                       isinstance(self.child, FarmCircuitTask))
            unsafe = bool(circuit and farming_unsafe_reason(client))
            errand_home = bool(circuit and not unsafe and self.child.errand_home)
            if unsafe or errand_home:
                dropped = self.child.drop_discretionary_trips(client)
                if dropped:
                    await client.clear_actions()
                    recorder = getattr(client, "record_action", None)
                    if recorder is not None:
                        recorder("recovery-handover-dropped" if unsafe
                                 else "errand-home-handover-dropped",
                                 ", ".join(dropped))
                now = time.monotonic()
                if self._handover_since is None:
                    self._handover_since = now
                waited = now - self._handover_since
                # A payment under way is never cut off at the cap: unpaid
                # stock waits for its settling trip, up to the longer limit.
                capped = waited >= (
                    self.HANDOVER_UNPAID_SECONDS
                    if self.child.carries_unpaid(client)
                    else self.HANDOVER_SECONDS)
                if self.child.ready_for_handover(client) or capped:
                    self._circuit_backoffs = self.child.backoffs()
                    if unsafe:
                        await self._start_recovery(client)
                    else:
                        await self._start_errand_home(client, self.child.errand_home)
                    return
                self.child.hold_new_pulls()
            else:
                self._handover_since = None
                if isinstance(self.child, FarmCircuitTask):
                    # Safe again before the switch (a rod's retry ran out):
                    # farm normally.
                    self.child.hold_new_pulls(False)
            # Nor while a walk home for errands waits for its handover.
            if (self.phase == "adaptive-farming" and not errand_home and
                    isinstance(self.child, FarmCircuitTask) and
                    self.child.safe_for_progression_detour(client) and
                    await self._start_mana_crystal_detours(client)):
                return
            # An owner hint, between pulls, under the same rule.
            if (self.phase == "adaptive-farming" and not errand_home and not unsafe and
                    isinstance(self.child, FarmCircuitTask) and
                    self.child.safe_for_progression_detour(client) and
                    await self._start_owner_hint(client)):
                return
            # Her curiosity and errands from leads (curiosity.py), the same way.
            if (self.phase == "adaptive-farming" and not errand_home and not unsafe and
                    isinstance(self.child, FarmCircuitTask) and
                    self.child.safe_for_progression_detour(client) and
                    await self._start_curious(client)):
                return
            ended = (self.phase == "temple-food" and food_obsolete(client) and
                     self.child.status not in (TaskStatus.COMPLETE,
                                               TaskStatus.FAILED))
            if ended:
                # Food turned out obsolete (``auto``) during the trip: it
                # ends as if she had eaten.
                log.info("food is obsolete; ending %s", self.child.name)
                await client.clear_actions()
                self.child.complete()
            try:
                if not ended:
                    await self.child.tick(client)
                if isinstance(self.child, (FarmCircuitTask, RecoveryTask)):
                    self._circuit_backoffs = self.child.backoffs()
            except ConnectionError as exc:
                # The child's dialogue, transfer, or purchase may be half done;
                # rebuild it from the server's state after the reconnect.
                log.warning("autoplay %s child lost its connection (%s); "
                            "rebuilding it after the reconnect",
                            self.phase, exc or "closed")
                recorder = getattr(client, "record_action", None)
                if recorder is not None:
                    recorder("autoplay-disconnect",
                             f"{self.phase}: {self.child.name}")
                if self.phase == "mana-crystal-recovery":
                    # The interrupted recovery never ran to an outcome.
                    self._mana_recovery_attempted = False
                if self.phase == "owner-hint":
                    self._owner_hint_ended(client, False, "the connection dropped")
                if self.phase == "lead-errand":
                    curiosity.errand_ended(client, False, "the connection dropped")
                self.child = None
                raise
            if self.child.status not in (
                    TaskStatus.COMPLETE, TaskStatus.FAILED):
                return
            if self.child.status == TaskStatus.FAILED and self.phase == "owner-hint":
                # A hint is optional: it counts one try, and she goes on.
                self._owner_hint_ended(client, False, self.child.error or "failed")
                await client.clear_actions()
                self.child = None
                return
            if self.child.status == TaskStatus.FAILED and \
                    self.phase in ("curiosity", "lead-errand"):
                # Optional too: tried once, and she goes on.
                if self.phase == "lead-errand":
                    curiosity.errand_ended(client, False, self.child.error or "failed")
                log.info("%s ended: %s", self.child.name, self.child.error or "failed")
                await client.clear_actions()
                self.child = None
                return
            if self.child.status == TaskStatus.FAILED:
                if self.phase == "temple-food":
                    if await self._temple_food_failed(client):
                        return
                elif self.phase == "farm-home-first":
                    self._farm_home_first_retry_at = (
                        time.monotonic() + self.FARM_HOME_FIRST_RETRY)
                elif self.phase == "mana-crystal-upgrade":
                    # A long, hostile trip: do not repeat it every few
                    # minutes when it cannot succeed, nor after a restart.
                    self._back_off_mana_crystal(
                        client, "upgrade",
                        time.time() + self.MANA_CRYSTAL_UPGRADE_RETRY)
                elif self.phase == "mana-crystal-recovery":
                    self._back_off_mana_crystal(
                        client, "recovery",
                        time.time() + self.MANA_CRYSTAL_RECOVERY_RETRY)
                elif self.phase == "galann-revenge":
                    self._back_off_mana_crystal(
                        client, "galann", time.time() + self.GALANN_RETRY)
                await self._recover_child_failure(client)
                return
            completed_phase = self.phase
            self.child = None
            if completed_phase == "temple-food":
                # Fed: the next hunger episode ranks the priests afresh.
                self.food_planner.forget()
            self._consecutive_failures = 0
            self._retry_at = 0.0
            if completed_phase == "intro-quest":
                self._intro_complete = True
            elif completed_phase in ("mana-crystal-starter", "galann-revenge"):
                # Interface reward objects are already in the server-side
                # inventory, but a reconnect is the authoritative replay
                # barrier which moves them from the transient dialog model
                # into the bot's ordinary carried-item model.
                checkpoint = getattr(client, "checkpoint_reconnect", None)
                if checkpoint is not None and await checkpoint():
                    return
            elif completed_phase == "adaptive-farming":
                if int(client.state.stats.get("level", 0) or 0) >= \
                        self.target_level:
                    self.complete()
                    return
            elif completed_phase == "errand-home":
                self._errand_home_arrived(client)
            elif completed_phase == "owner-hint":
                self._owner_hint_ended(client, True, f"arrived at {client.state.map.path}")
            elif completed_phase == "lead-errand":
                curiosity.errand_ended(client, True, f"arrived at {client.state.map.path}")

        # Always ask the live quest journal first.  On an established
        # character this child completes immediately; on a fresh character it
        # resumes every tutorial part and sails to the mainland.
        if not self._intro_complete:
            await self._set_child(
                client, "intro-quest",
                EscapingDesertedIslandTask(self.graph))
            return

        if int(client.state.stats.get("level", 0) or 0) >= self.target_level:
            self.complete()
            return

        # Unsafe to farm: recovery, whether or not any spot is ranked, and
        # no progression detour.
        if farming_unsafe_reason(client):
            await self._start_recovery(client)
            return
        if await self._start_mana_crystal_detours(client):
            return
        # Between tasks: an owner hint to check something out.
        if await self._start_owner_hint(client):
            return
        if await self._start_curious(client):
            return

        # The farming analyzer is the only source of farm spots. Until its
        # first ranking (or a usable, unquarantined spot) exists, stay safe
        # where the character is instead of guessing a spot.
        selection = analyzer_farm_selection(client, self.graph)
        if selection is None:
            if not self._awaiting_ranking_recorded:
                self._awaiting_ranking_recorded = True
                analyzer = getattr(client, "farm_analyzer", None)
                status = getattr(analyzer, "status", "unavailable")
                log.info("autoplay waiting for a farming analyzer spot (%s)", status)
                recorder = getattr(client, "record_action", None)
                if recorder is not None:
                    recorder("awaiting-farm-ranking", f"analyzer {status}")
            await self.safety.enforce(client)
            return
        self._awaiting_ranking_recorded = False
        legs, spot = selection
        # Deep in a dungeon far from her savebed and from the spot: home
        # first, where the analyzer judged the spot's approach from, then
        # choose again.
        home = (farm_home_first(client, self.graph, legs)
                if time.monotonic() >= self._farm_home_first_retry_at else None)
        if home is not None:
            recorder = getattr(client, "record_action", None)
            if recorder is not None:
                recorder("farm-home-first",
                         f"{client.state.map.path} -> {home[0]} before "
                         f"{spot.get('name', '?')}")
            await self._set_child(client, "farm-home-first",
                                  farm_home_walk(self.graph, client, home))
            return
        await self._set_child(
            client, "adaptive-farming",
            FarmCircuitTask(
                self.graph, list(legs), level_until=self.target_level,
                analyzer_driven=True, spot=spot,
                backoffs=self._circuit_backoffs,
                avoid_priests=self._avoided_priests,
                food_planner=self.food_planner,
                errands_from_home=True))


class IdleSurvival:
    """Keep a connected character with no task fed, and nothing more.

    Stop means "no tasks except survival": a character left connected in
    Atrinik keeps getting hungry. Live, Stop left Sera idle on her no-magic
    savebed square with no food and no money, and she starved to death 22
    times, about every 50 minutes, while hunger handling ran only inside
    AutoplayTask. The engine's idle SafetyPolicy eats carried food below its
    threshold; this guard takes over once she is hungry (the autoplay test,
    ``hungry``) with nothing left to eat: the free temple food trip autoplay
    uses, to the nearest reachable priest. Afterwards she stays idle where
    she ate. A trip that cannot start or fails is recorded, raises the
    dashboard's idle-food alert, and is retried only after a growing
    backoff, so it never loops. Carried "food" that never raises her food
    stat (``SafetyPolicy.meals_failing``) does not count as food.

    Stop and manual dashboard actions call ``hold``: a running trip ends
    and none starts for ``RETRY_SECONDS``. After that, a still-hungry
    character goes again, since starving is worse than overriding the
    operator.
    """

    RETRY_SECONDS = FarmCircuitTask.TEMPLE_FOOD_RETRY_SECONDS
    MAX_RETRY_SECONDS = 60 * 60.0
    PRIEST_RETRY = AutoplayTask.TEMPLE_PRIEST_RETRY
    # Below this the engine's idle SafetyPolicy eats carried food.
    safety_min_food = SafetyPolicy().min_food

    def __init__(self, graph: WorldGraph):
        self.graph = graph
        self.child: BotTask | None = None
        self._retry_at = 0.0
        self._failures = 0
        # The operator's hold on new trips, and when this hunger episode's
        # first hold began (its budget is one RETRY_SECONDS).
        self._hold_until = 0.0
        self._hold_started: float | None = None
        # Priests whose food trip failed, until when they are passed over.
        self._failed_priests: dict[str, float] = {}
        # Bumped by drop and hold, which the dashboard and the engine call
        # while a tick awaits: the tick then leaves the trip as they left it.
        self._generation = 0
        # The temple ranking, off the event loop (ROUTING 1.12).
        self.food_planner = TempleFoodPlanner()

    def drop(self, *, task_took_over: bool = False) -> None:
        """Forget a trip in flight; a still-hungry character starts afresh.
        After a connection drop a ranking under way and the priest last
        chosen are kept (TempleFoodPlanner): the next trip from the same
        map needs no new ranking. A task that takes over ends both."""
        self.child = None
        self._generation += 1
        if task_took_over:
            self.food_planner.forget()

    def hold(self, client: AtrinikClient, reason: str) -> None:
        """The operator took over: end a running trip and wait a while.

        No trip starts for up to ``RETRY_SECONDS``, so Stop (also during
        autoplay's own temple-food phase) or a manual move is not overridden
        at once. The hold never outlasts ``RETRY_SECONDS`` from the first
        one of a hunger episode, however often it is renewed, and ends once
        her food falls below the eating threshold: starving drains her
        health one-for-one (server types/player.c).
        """
        trip, self.child = self.child, None
        self._generation += 1
        now = time.monotonic()
        food = int(client.state.stats.get("food", 1000) or 0)
        if food >= self.safety_min_food:
            # The operator took over: the next trip ranks from where she
            # is then. Below the eating threshold nothing is held, and a
            # ranking under way is kept.
            self.food_planner.forget()
        if self._hold_started is None or food >= HUNGRY_FOOD:
            # Fed: a new hunger episode starts its own hold budget.
            self._hold_started = now
        if food < self.safety_min_food:
            self._hold_until = 0.0
            held = f"not held: food {food}"
        else:
            self._hold_until = max(self._hold_until, min(
                now + self.RETRY_SECONDS,
                self._hold_started + self.RETRY_SECONDS))
            held = (f"food trips held for "
                    f"{max(0.0, self._hold_until - now) / 60:.0f} min")
        ended = f"ended {trip.name}" if trip is not None else "no trip running"
        log.info("idle survival hold (%s): %s; %s", reason, ended, held)
        self._record(client, "idle-survival-hold",
                     f"{reason}; {ended}; {held}")

    def _avoided_priests(self) -> tuple[str, ...]:
        now = time.monotonic()
        self._failed_priests = {name: until for name, until
                                in self._failed_priests.items() if until > now}
        return tuple(self._failed_priests)

    @staticmethod
    def _record(client: AtrinikClient, action: str, detail: str) -> None:
        recorder = getattr(client, "record_action", None)
        if recorder is not None:
            recorder(action, detail)

    def _give_up(self, client: AtrinikClient, reason: str) -> None:
        self._failures += 1
        delay = min(self.MAX_RETRY_SECONDS,
                    self.RETRY_SECONDS * 2 ** (self._failures - 1))
        self._retry_at = time.monotonic() + delay
        food = int(client.state.stats.get("food", 0) or 0)
        log.warning("idle and hungry (food %d) but cannot reach food: %s; "
                    "retry in %.0f min", food, reason, delay / 60)
        self._record(client, "idle-hunger-failed",
                     f"food {food}; {reason}; retry in {delay / 60:.0f} min")

    async def tick(self, client: AtrinikClient,
                   safety: SafetyPolicy | None = None) -> bool:
        """Run one survival step; True while a food trip has her busy.

        ``safety`` is the engine's idle policy, which eats carried food.
        Where food is obsolete (hunger.food_obsolete) there is nothing to
        survive: no trip starts and one under way ends.
        """
        if food_obsolete(client):
            if self.child is not None:
                self.drop(task_took_over=True)
            return False
        if self.child is not None:
            return await self._tick_trip(client)
        state = client.state
        food = int(state.stats.get("food", 1000) or 0)
        if food >= HUNGRY_FOOD:
            self._hold_started = None
        elif food < self.safety_min_food:
            # Starving soon: the operator's hold ends.
            self._hold_until = 0.0
        # Carried "food" that has not raised her food stat in three
        # applications is no food.
        fruitless = safety is not None and safety.meals_failing()
        # Login and reconnect enter "playing" before the inventory replay and
        # the first map; the food she carries is unknown until both arrive.
        if (not getattr(state, "inventory_replay_complete", True) or
                not getattr(getattr(state, "map", None), "path", "") or
                time.monotonic() < max(self._retry_at, self._hold_until) or
                not (hungry(client) or (fruitless and food < HUNGRY_FOOD))):
            return False
        if (food_reserve(client) and food < self.safety_min_food and
                not fruitless):
            # Her last meal first: the idle safety policy eats it now.
            return False
        trip = self.food_planner.trip(self.graph, client,
                                      exclude=self._avoided_priests())
        if trip is PLANNING:
            # The ranking runs off the loop: idle safety keeps her alive.
            return False
        if trip is None:
            self._give_up(client, "no temple priest is reachable")
            return False
        generation = self._generation
        try:
            await client.clear_actions()
            await client.set_combat(False)
            await client.clear_target()
            if self._generation != generation:
                # Stop (or a task) took over while those were sent.
                return False
            self.child = trip
            await trip.start(client)
        except ConnectionError as exc:
            # Never end the engine: the reconnect starts afresh.
            log.warning("idle food trip lost its connection while starting "
                        "(%s)", exc or "closed")
            if self.child is trip:
                self.child = None
            return True
        except Exception as exc:  # A trip bug must not end the engine.
            log.exception("idle food trip failed to start")
            if self.child is trip:
                self.child = None
            self._give_up(client, f"{trip.name} did not start: {exc}")
            return False
        if self.child is not trip:
            # Held or dropped while it started: undo what it sent.
            await self._clear_stale(client)
            return False
        self._record(client, "idle-hunger",
                     f"food {int(state.stats.get('food', 0) or 0)}; "
                     f"{trip.name}")
        return True

    @staticmethod
    async def _clear_stale(client: AtrinikClient) -> None:
        with contextlib.suppress(ConnectionError):
            await client.clear_actions()

    async def _tick_trip(self, client: AtrinikClient) -> bool:
        trip = self.child
        assert trip is not None
        try:
            await trip.tick(client)
        except ConnectionError as exc:
            # Rebuilt from the server's state once she is playing again.
            log.warning("idle food trip lost its connection (%s)",
                        exc or "closed")
            if self.child is trip:
                self.child = None
            return True
        except Exception as exc:  # A trip bug must not end the engine.
            log.exception("idle food trip failed")
            trip.fail(str(exc))
        if self.child is not trip:
            # Stop's hold (or a task) ended this trip while it ticked: not a
            # failure to back off from, and not hers to finish. Whatever the
            # rest of the tick sent after Stop's clear is cleared too, so
            # the stale trip does not keep walking.
            await self._clear_stale(client)
            return False
        if trip.status == TaskStatus.COMPLETE:
            self.child = None
            self.food_planner.forget()
            self._failures = 0
            self._retry_at = 0.0
            self._record(client, "idle-hunger-fed",
                         f"food {int(client.state.stats.get('food', 0) or 0)}"
                         f"; {trip.name}")
            return True
        if trip.status == TaskStatus.FAILED:
            self.child = None
            priest = getattr(getattr(trip, "task", None), "priest", "")
            if priest:
                self._failed_priests[priest] = (
                    time.monotonic() + self.PRIEST_RETRY)
            self.food_planner.forget()
            self._give_up(client, f"{trip.name}: {trip.error}")
            try:
                # Stop the rest of an abandoned route.
                await client.clear_actions()
            except ConnectionError:
                pass
            return False
        return True
