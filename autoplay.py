"""Persistent state-driven progression root for hands-free characters."""

from __future__ import annotations

import contextlib
import dataclasses
import logging
import re
import sqlite3
import time
import weakref

from . import (agenda, ailments, curiosity, guidance, hunts, lock_trials, reading, route_events,
               self_improvement, unlocks)
from .client import AtrinikClient
from .catalog_quest_tasks import (POLICIES, QuestStepTask, allow_quest_transit,
                                  trip_failure)
from .navigation import (ERRAND_HOME_ARRIVED, RECALL_REQUIRED_LEVEL, closing_friend,
                         FarmCircuitTask, NavigateTask, NavigateThenTask, RecoveryTask,
                         _ArriveTask, _contact_this_life,
                         out_of_league_marks, residents_out_of_league,
                         begin_errand_home, smith_unreachable,
                         cure_funding_farm, cure_funding_farm_alerts,
                         cure_funding_farm_home,
                         has_working_recall, heal_restock_alerts, identify_alerts, bag_alerts,
                         recall_alerts, spell_goal_alerts,
                         settle_cure_funding_farm,
                         WorldGraph, analyzer_farm_selection,
                         farm_home_first, farm_home_walk, map_hops,
                         farming_unsafe_reason, food_reserve, hungry, note_key_hunt,
                         recall_first_start, recall_first_walk,
                         PLANNING, BackgroundPlans, TempleFoodPlanner, way_into)
from .alerts import HUNGRY_FOOD
from .hunger import food_obsolete
from .quest_tasks import EscapingDesertedIslandTask
from .route_blocks import active_subjects, map_subject
from .tasks import (BotTask, FarmTask, InventoryCapabilityTask, SafetyPolicy,
                    TaskStatus, recent_hostile_contact, recent_player_kill,
                    unprepared_for_trips)

log = logging.getLogger(__name__)


class TripCures:
    """The cures she carries, used on a trip of her own (COMBAT.md,
    "Ailments"): the farm circuit, which cures her otherwise, does not run
    then. Only what she carries: a trip to a priest waits for the farm."""

    PURPOSES = (InventoryCapabilityTask.PURPOSE_DISEASE,
                InventoryCapabilityTask.PURPOSE_POISON,
                InventoryCapabilityTask.PURPOSE_CONFUSION)
    RETRY_SECONDS = 30 * 60.0
    # An enemy this near is a fight, or about to be one: her casting range.
    QUIET_RADIUS = 8
    # After a fight broke a cure off.
    FIGHT_RETRY_SECONDS = 10.0

    def __init__(self) -> None:
        self.task: InventoryCapabilityTask | None = None
        self._retry_at: dict[str, float] = {}

    def _due(self, client: AtrinikClient) -> str:
        """What to cure now, or ""."""
        if not getattr(client.state, "statuses_known", False):
            return ""
        now, wall = time.monotonic(), time.time()
        for purpose in self.PURPOSES:
            if now < self._retry_at.get(purpose, 0.0):
                continue
            least = (FarmCircuitTask.POISON_CURE_SECONDS
                     if purpose == InventoryCapabilityTask.PURPOSE_POISON else 0.0)
            if (any(status.seconds_left(wall) >= least
                    for status in ailments.active(client.state, purpose)) and
                    InventoryCapabilityTask.candidates(client, purpose)):
                return purpose
        return ""

    def _quiet(self, client: AtrinikClient) -> bool:
        view = client.state.map
        return (not recent_hostile_contact(client) and not any(
            max(abs(x - view.width // 2), abs(y - view.height // 2)) <= self.QUIET_RADIUS
            for x, y, _ in view.targets(friendly=False)) and
            # An opened corpse is loot she is about to take.
            not any("corpse" in item.name.casefold() and
                    client.state.inventories.get(item.tag)
                    for item in client.state.ground))

    async def interrupted(self, client: AtrinikClient, safety: SafetyPolicy) -> None:
        """Break a running cure off for a fight: the trip's own task fights,
        flees and recalls, and it does not run meanwhile. Low health alone is
        no reason: she heals, and a cure of what drains her goes on."""
        if self.task is None:
            return
        if not recent_hostile_contact(client):
            await safety.enforce(client)
            return
        task, self.task = self.task, None
        self._retry_at[task.purpose] = time.monotonic() + self.FIGHT_RETRY_SECONDS
        await task.abandon(client)

    async def tick(self, client: AtrinikClient) -> bool:
        """One step of a cure; True while it, not the trip, has the tick."""
        if self.task is None:
            purpose = self._due(client)
            if not purpose or not self._quiet(client):
                return False
            await client.clear_actions()
            await client.set_combat(False)
            client.record_action("trip-cure", f"{purpose} via=" + (
                InventoryCapabilityTask.candidates(client, purpose)[0].name))
            self.task = InventoryCapabilityTask(purpose)
        task = self.task
        await task.tick(client)
        if task.status in (TaskStatus.COMPLETE, TaskStatus.FAILED):
            self.task = None
            failed = task.status == TaskStatus.FAILED
            if failed:
                log.warning("%s cure on a trip failed: %s", task.purpose, task.error)
            self._retry_at[task.purpose] = time.monotonic() + (
                1.0 if not failed else 0.0 if task.try_next(client)
                else self.RETRY_SECONDS)
        return True


class AutoplayTask(BotTask):
    """Bootstrap a character and keep autonomous progression running.

    Its agenda (agenda.py, docs/AUTOPLAY.md) chooses between quests,
    exploring and farming; this root keeps her fed and safe, runs the trip
    chosen and tells the agenda how it ended.

    This root deliberately owns child replacement.  A reconnect between ticks
    preserves the in-memory child; a connection lost during a child's tick
    drops that child, and a process restart reconstructs the phase, both from
    live quest and character state, so none needs a dashboard submission.
    """

    # Rebuilds its child from the server's state after a reconnect.
    survives_disconnect = True

    # What she does and why in the other phases, for detail().
    PHASE_WORDS = {
        "intro-quest": "Checking her first quest: it comes before everything else",
        "temple-food": "Fetching food: she is hungry",
        "owner-hint": "Going to a place you pointed out",
        "lead-errand": "Following up something she read",
        "curiosity": "Having a look around nearby: something here is new to her",
        "recovery": "Recovering: farming is not safe for her now",
        "errand-home": "Going home first: an errand is due there",
        "farm-home-first": "Going home first: her farm is nearer from there",
    }
    # Her own trips (agenda.py), as phases.
    OUTINGS = (agenda.QUEST, agenda.KEY, agenda.EXPLORE, agenda.HUNT)
    # One of them ends after this long.
    TRIP_SECONDS = 90 * 60.0
    # A walk after something she read, as an exploring trip's walk to a map
    # (reading.EXPLORE_WALK_SECONDS). Live, one took 102 minutes.
    ERRAND_WALK_SECONDS = 10 * 60.0
    # How long the way planned for a lead's errand holds (_errand_way).
    ERRAND_WAY_SECONDS = 600.0
    # The farm circuit runs at least this long between them, so she sells,
    # banks and restocks; the agenda is asked at most this often.
    CIRCUIT_FIRST_SECONDS = 20.0
    # After a trip that ended far from home she takes the next open quest from
    # there (_next_from_here), while her last town errands are this fresh, and
    # waits this long for the choice.
    ERRANDS_FRESH_SECONDS = 45 * 60.0
    NEXT_CHOICE_SECONDS = 30.0
    AGENDA_SECONDS = 10.0
    # An owner hint or a lead waits while a map on its way saw a death, or a
    # pack or out-damaged failure, this recently: as long as route events
    # are kept (route_events.EVENT_MAX_AGE).
    TRIP_DANGER_SECONDS = 7 * 24 * 60 * 60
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
    # A farm circuit with no XP, kill or map change, and no step further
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
        # Her next own trip and why (agenda.py): the one under way, since
        # when (monotonic and wall clock), and when it may be asked again.
        self.agenda = agenda.Agenda(graph)
        self._outing: agenda.Choice | None = None
        self._outing_since = 0.0
        # When the walk after a lead under way began (ERRAND_WALK_SECONDS).
        self._errand_since = 0.0
        self._outing_epoch = 0.0
        # Why no trip may start (_trip_hold), as last recorded.
        self._trips_held = ""
        self._agenda_at = 0.0
        self._trip_cures = TripCures()
        # Her emergency recall wherever neither the farm circuit nor the
        # recovery task, which decide their own, has the tick (_trip_recall).
        self._recaller = RecoveryTask(graph)
        self._recaller_child: BotTask | None = None
        self._recaller_since = 0.0
        # The farm circuit since the last trip, and since when.
        self._circuit: BotTask | None = None
        self._circuit_since = float("-inf")
        # Until when she may choose her next trip where the last one ended.
        self._next_choice_until = 0.0
        # The way of a lead's errand, planned off the loop (_errand_way).
        # Asked for only between pulls, and from about the same place: an
        # answer keeps longer than one a tick waits for, or a lead whose
        # answer is never collected in time would hold up all the others.
        self._errand_plans = BackgroundPlans()
        self._errand_plans.RESULT_SECONDS = self.ERRAND_WAY_SECONDS
        weakref.finalize(self, self._errand_plans.forget, "errand")
        # Whether an unreadable route-event database is already logged.
        self._route_events_warned = False
        self._retry_at = 0.0
        self._consecutive_failures = 0
        self._awaiting_ranking_recorded = False
        self._awaiting_ratings_recorded = False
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
        return True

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

    def detail(self) -> str:
        """What she is doing and why, for the dashboard."""
        if self._outing is not None:
            return f"{self._outing.label}: {self._outing.why}"
        if self.phase == "adaptive-farming" and self.child is not None:
            place = str((getattr(self.child, "spot", None) or {}).get("name") or "")
            return ("Farming" + (f" at {place}" if place else "") +
                    (f": {self.agenda.why}" if self.agenda.why else ""))
        choosing = "Choosing what to do next"
        return choosing if self.child is None else self.PHASE_WORDS.get(self.phase, choosing)

    async def _start_next(self, client: AtrinikClient, *,
                          quests_only: bool = False) -> bool:
        """Start her next trip, if one is due, in this order: an owner hint,
        an open quest or exploring (agenda.py), a lead or a curious outing.
        Without one she farms; with ``quests_only`` (_next_from_here) only a
        hint or a quest starts. The one place that chooses; every caller has
        made sure nothing under way is cut short."""
        return (await self._start_owner_hint(client) or
                await self._start_outing(client, quests_only=quests_only) or
                (not quests_only and await self._start_curious(client)))

    def _trip_hold(self, client: AtrinikClient) -> str:
        """Why no trip of her own may start now, or ""."""
        if unprepared_for_trips(client, self.safety):
            return "she rests: no usable heal and no ready recall"
        # The cure comes first, and a trip is no place for a depleted
        # character.
        if cure_funding_farm(client) or cure_funding_farm_home(client):
            return "she earns the money for a cure first"
        # A recall is the way out when a pack overwhelms her, however well
        # she heals. Live, on 2026-11-24, a healing spell alone let her into
        # a dungeon with three empty recall wands.
        if (int(client.state.stats.get("level", 0) or 0) >= RECALL_REQUIRED_LEVEL and
                not FarmTask.emergency_recall_candidates(client)):
            return "she waits for a ready recall"
        return ""

    async def _next_from_here(self, client: AtrinikClient) -> bool:
        """Before the recall home to farm: whether an owner hint or her next
        open quest has the tick. Live, she recalled home after a quest step deep in a
        dungeon and left on the next one 20 seconds later. A quest nearer
        to her savebed waits for the recall (_nearer_than_home)."""
        now = time.monotonic()
        if (now >= self._next_choice_until or
                now - self._circuit_since > self.ERRANDS_FRESH_SECONDS):
            return False
        # After the reconnect that ends a quest step her bags come last.
        if getattr(client.state, "inventory_replay_complete", True):
            if await self._start_next(client, quests_only=True):
                return True
            # The walk home defends itself, and the search for where she can
            # go waits for a fight to end.
            if (self._trips_held or not self.agenda.undecided or
                    recent_hostile_contact(client)):
                self._next_choice_until = 0.0
                return False
            self._agenda_at = min(self._agenda_at, now + 1.0)
        await self.safety.enforce(client)
        return True

    def _nearer_than_home(self, client: AtrinikClient, quest: str) -> bool:
        """Whether the quest's next place is no farther from here than from
        her savebed: a quest's walk never recalls first. By map changes
        alone: the agenda judged the way from her savebed."""
        goal = agenda.next_map(client, quest)
        here = map_hops(self.graph, client.state.map.path).get(goal)
        home = map_hops(self.graph, client.state.savebed_map).get(goal)
        return here is not None and (home is None or here <= home)

    async def _start_outing(self, client: AtrinikClient, *,
                            quests_only: bool = False) -> bool:
        """Start the quest step or exploring trip the agenda chooses."""
        now = time.monotonic()
        if now < self._agenda_at:
            return False
        if isinstance(self.child, FarmCircuitTask):
            if self.child is not self._circuit:
                self._circuit, self._circuit_since = self.child, now
            if (now - self._circuit_since < self.CIRCUIT_FIRST_SECONDS or
                    any(getattr(self.child, name) is not None
                        for name in self.child.SERVICE_ATTRIBUTES)):
                # Not a quest passed over: live, a Stop and Start looked so.
                self.agenda.why = "her errands come first, then her next trip"
                return False
        self._agenda_at = now + self.AGENDA_SECONDS
        hold = self._trip_hold(client)
        if hold:
            if self._trips_held != hold:
                client.record_action("autoplay-trips-wait", hold)
            self._trips_held = self.agenda.why = hold
            return False
        self._trips_held = ""
        choice = self.agenda.choose(
            client, farming=isinstance(self.child, FarmCircuitTask),
            quests_only=quests_only)
        if choice is None or (quests_only and
                              not self._nearer_than_home(client, choice.quest)):
            return False
        if choice.kind == agenda.QUEST:
            # Its kills fight with the build she fields, which the circuit
            # it replaces left on the client (FarmCircuitTask._field_build).
            task = QuestStepTask(
                self.graph, POLICIES[choice.quest],
                combat_build=str(getattr(client, "active_build", "") or ""),
                whole=choice.one_way)
        elif choice.kind == agenda.KEY:
            # Fought as the farm circuit fights, with its build and margins;
            # its walk crosses hazard maps as a quest's does.
            task = self.child.key_trip(choice.carrier, choice.lock_id)
            allow_quest_transit(task.navigation, client)
        elif choice.kind == agenda.HUNT:
            task = hunts.HuntTask(self.graph, choice.carrier,
                                  margins=FarmCircuitTask.AGGRESSIVE_SAFETY)
            allow_quest_transit(task.walk.navigation, client)
        else:
            task = reading.ExploreTask(self.graph, choice.maps, label=choice.label,
                                       safety=self.safety)
        await client.clear_actions()
        await client.set_combat(False)
        await client.clear_target()
        client.record_action("autoplay-choice", f"{choice.label}: {choice.why}")
        try:
            await self._set_child(client, choice.kind, task)
        except ConnectionError:
            self.child = None
            raise
        if choice.kind == agenda.KEY:
            note_key_hunt(client, task)
        self._outing = choice
        self._outing_since, self._outing_epoch = now, time.time()
        return True

    async def _end_outing(self, client: AtrinikClient, ended: str, why: str = "") -> None:
        """Tell the agenda how her trip ended; she farms next."""
        self._keep_sight(client)
        choice, self._outing = self._outing, None
        child, self.child = self.child, None
        self._trip_cures.task = None
        assert choice is not None
        if choice.kind == agenda.EXPLORE and ended == agenda.DONE:
            if choice.maps[0] in child.reached:
                choice = dataclasses.replace(choice, maps=tuple(sorted(child.reached)))
            else:
                goal = choice.maps[0]
                ended, why = agenda.FAILED, next(
                    (reason for reason in child.failures
                     if reason.startswith(f"could not reach {goal}: ")),
                    f"she never got to {goal}")
        if choice.kind == agenda.EXPLORE and ended == agenda.FAILED:
            choice = dataclasses.replace(choice, maps=choice.maps[:1] + tuple(
                path for path in choice.maps[1:] if path not in child.reached))
        if choice.kind == agenda.KEY:
            note_key_hunt(client, child, "done" if ended == agenda.DONE else why or ended)
        if choice.kind == agenda.HUNT and ended == agenda.DONE:
            why = child.result
        if ended == agenda.FAILED:
            client.note_trip_failure(why, closing_friend(self.graph, why))
        waits = self.agenda.finish(client, choice, ended, why, since=self._outing_epoch)
        client.record_action(
            f"autoplay-trip-{ended}",
            "; ".join(text for text in (choice.label, why, waits) if text))
        self._circuit = None
        if ended == agenda.DONE:
            self._agenda_at = 0.0
            self._next_choice_until = time.monotonic() + self.NEXT_CHOICE_SECONDS
        else:
            self._next_choice_until = 0.0
        await client.clear_actions()
        await client.set_combat(False)
        await client.clear_target()

    async def _outing_failed(self, client: AtrinikClient) -> bool:
        """End her trip on a death, an emergency recall or its time limit:
        it left the farm circuit, whose own handling never sees them."""
        if self._outing is None:
            return False
        danger = trip_failure(client, self._outing_epoch)
        if danger:
            await self._end_outing(client, agenda.DANGER, danger)
            return True
        if time.monotonic() - self._outing_since > self.TRIP_SECONDS:
            await self._end_outing(client, agenda.FAILED, "it took over "
                                   f"{self.TRIP_SECONDS / 60:.0f} minutes")
            return True
        return False

    async def _trip_recall(self, client: AtrinikClient) -> bool:
        """Word of Recall on a trip, by the farm's own rule, as RecoveryTask
        does it; True while it has the tick.

        Live, on 2026-12-24, she walked to a quest through pack after pack,
        was at 27% health for ten seconds and died four minutes later with a
        charged rod and a 32-charge wand: nothing on a trip's walk ever asked
        for a recall. From the fire until she lands only the recovery task's
        defence acts, so nothing else recalls again or plans amid the pack;
        _outing_failed ends the trip."""
        if isinstance(self.child, (FarmCircuitTask, RecoveryTask)):
            return False
        guard = self._recaller.guard
        died = any(isinstance(record, dict) and record.get("action") == "death" and
                   float(record.get("time", 0.0) or 0.0) >= self._recaller_since
                   for record in getattr(client, "decision_history", ()))
        if died or (self.child is not self._recaller_child and
                    not guard.emergency_recall_under_way()):
            # A trip's own: nothing of an older recall may fire on this one.
            self._recaller = RecoveryTask(self.graph)
            self._recaller_child, self._recaller_since = self.child, time.time()
            # A walk that recalls home, for good or first, or a key hunt's
            # fighter, keeps one set of books with it.
            fighter = getattr(self.child, "task", None)
            guard = self._recaller.guard = (
                getattr(self.child, "recall_home", None) or
                getattr(self.child, "recall_first", None) or
                (fighter if isinstance(fighter, FarmTask) else self._recaller.guard))
        if self.child is None and not guard.emergency_recall_under_way():
            return False
        if not _contact_this_life(client) and (
                guard._home_recall_at or
                not (guard._emergency_recall_apply_at or
                     guard.emergency_recall_under_way())):
            return False
        if (await self._recaller.services._transit_emergency_recall(client, guard) or
                await guard.recall_pending_step(client)):
            return True
        # Beside her bed, not merely on its map: an outdoor one she may have
        # fired on, or crossed onto while the recall builds.
        here, bed = client.state.map, getattr(client.state, "savebed_xy", None)
        landed = here.path == getattr(client.state, "savebed_map", "") and (
            max(abs(here.world_x - bed[0]), abs(here.world_y - bed[1])) <=
            FarmCircuitTask.TRANSIT_RECALL_BED_RADIUS if bed else
            here.path != guard._emergency_recall_origin)
        if not guard.emergency_recall_under_way():
            return False
        if landed:
            self._recaller, self._recaller_child = RecoveryTask(self.graph), None
            return False
        await self._recaller._defend(client)
        return True

    @staticmethod
    def _overworld(path: str) -> bool:
        return re.search(r"/world_-?\d+_-?\d+$", path) is not None

    def _trip_dangers(self, client: AtrinikClient,
                      maps: set[str]) -> list[tuple[float, str]]:
        """Within TRIP_DANGER_SECONDS, as (time, what): her deaths
        on ``maps`` (post-mortems, and route events' deaths in transit,
        kept a week), and pack or out-damaged failures (farm reviews and
        kit failures, self_improvement) on the errand's dungeon maps, its
        maps off the overworld: the overworld road is shared with her
        farms, whose fights are theirs. A fight with another player in it
        is not the route's."""
        now = time.time()
        since = now - self.TRIP_DANGER_SECONDS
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
                if not self._route_events_warned:
                    self._route_events_warned = True
                    log.warning("trip route check: route events not "
                                "readable (%s)", error)
                rows = []
            else:
                self._route_events_warned = False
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

    def _owner_hint_usable(self, client: AtrinikClient, row: dict) -> bool:
        """A hint is a low-risk step: an authored map that is not the one
        she stands on, not owner-blocked, whose residents are not all
        marked out of her league, and with no recent death or pack failure
        on it or on her way there (_trip_dangers). A dangerous one waits HINT_RETRY_SECONDS,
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
        dangers = self._trip_dangers(client, self._owner_hint_maps(client, path))
        if dangers:
            found = guidance.store(client)
            if found is not None:
                found.hint_waits(row["id"], f"{max(dangers)[1]} within "
                                 f"{self.TRIP_DANGER_SECONDS // 86400} days")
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
        if self._trip_hold(client):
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

    @staticmethod
    def _errand_walk(graph: WorldGraph, safety, path: str,
                     xy: tuple[int, int] | None) -> NavigateThenTask:
        """A lead's walk. It defends and heals itself (NavigateThenTask)."""
        walk = NavigateThenTask(graph, path, _ArriveTask("lead-errand"),
                                destination_xy=xy, combat_approach=True,
                                safety=safety)
        walk.navigation.tolerance = 2 if xy else 0
        return walk

    def _errand_way(self, client: AtrinikClient, maps: tuple[str, ...],
                    xy: tuple[int, int] | None):
        """Which of ``maps`` an errand would enter first and the maps it
        would cross, by its walk's own plans on the planner worker
        (navigation.way_into): PLANNING until they are made, None without a
        way. Live, on 2026-12-25: counted in map changes alone, the way to an
        island town led over the sea to a map of nothing but water."""
        # No reference to this task: the worker would keep it, and its plan
        # would outlive it.
        graph, safety, build = self.graph, self.safety, self._errand_walk
        home = recall_first_start(client, graph)
        # Her farm's maps are usually of one region: in another (a town trip, a
        # death) the way is another, and is planned again.
        region = getattr(graph.nodes.get(client.state.map.path), "region", "")
        try:
            return self._errand_plans.get(
                "errand", graph, client,
                lambda proxy: way_into(
                    proxy, graph, maps,
                    lambda path: build(graph, safety, path, xy).navigation, home),
                key=(maps, xy, home, region))
        except Exception:
            log.warning("no way planned for an errand", exc_info=True)
            return None

    def _errand_path_usable(self, client: AtrinikClient, path: str,
                            crossed: frozenset[str]) -> bool:
        """The owner hints' map checks (_owner_hint_usable) for a lead's
        errand: an authored map, not owner-blocked, its residents not all
        out of her league, no recent death or pack failure there or on the
        maps it would cross (``crossed``, _errand_way)."""
        if path not in self.graph.nodes or map_subject(path) in active_subjects(client):
            return False
        if residents_out_of_league(self.graph, (path,), out_of_league_marks(client)):
            return False
        # Where she stands is hers already (usually her farm).
        return not self._trip_dangers(
            client, (crossed - {client.state.map.path}) | {path})

    async def _start_curious(self, client: AtrinikClient) -> bool:
        """An errand from a lead, else a short curious outing
        (curiosity.py), when an optional step is safe: the owner hints'
        rules for the errand's walk; an outing stays on her map."""
        if cure_funding_farm(client) or cure_funding_farm_home(client):
            return False
        if not self._trip_hold(client):
            crossed: frozenset[str] = frozenset()

            def enters(maps, xy):
                nonlocal crossed
                way = self._errand_way(client, maps, xy)
                if not way:
                    return way
                path, crossed = way
                return path

            found = curiosity.next_errand(
                client, self.graph,
                lambda path: self._errand_path_usable(client, path, crossed), enters)
            if found is not None:
                lead, path, xy = found
                await client.clear_actions()
                await client.set_combat(False)
                await client.clear_target()
                walk = self._errand_walk(self.graph, self.safety, path, xy)
                # Home first by rod when that is the shorter walk, or the
                # only one, as a farm's town trip: from the sewers nearly
                # every errand found no route (live, on 2026-12-25).
                recall_first_walk(walk)
                curiosity.errand_started(client, lead, path)
                self._errand_since = time.monotonic()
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

    def _keep_sight(self, client: AtrinikClient) -> None:
        """Keep what an exploring trip that ends now has seen."""
        if isinstance(self.child, reading.ExploreTask):
            self.child.keep_sight(client)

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
        if self._outing is not None:
            # Food or recovery cut her trip short: no failure of its own,
            # and the agenda picks it up again.
            client.record_action("autoplay-trip-interrupted",
                                 f"{self._outing.label}: {phase} took over")
            self._keep_sight(client)
            self._outing = None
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
        FARM_STALL_SECONDS: no XP or map change, no kill (weak creatures
        farmed for their loot pay no XP), and no step
        further than FARM_STALL_RADIUS squares from where that began. No
        farm, fight, rest, trip or wait is known to do that for 20 minutes. Her
        health and mana count for nothing: live, on 2026-12-27, an attacker
        she could not see kept changing them while she stood for 64 minutes.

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
        m = client.state.map
        mark = (int(client.state.stats.get("exp", 0) or 0), m.path)
        here = (m.world_x, m.world_y)
        moved = (max(abs(here[0] - self._stall_anchor[0]),
                     abs(here[1] - self._stall_anchor[1])) >
                 self.FARM_STALL_RADIUS)
        gap = now - self._stall_seen_at > self.FARM_STALL_GAP_SECONDS
        self._stall_seen_at = now
        if (self._stall_child is not self.child or mark != self._stall_mark or
                moved or gap or
                recent_player_kill(client, self.FARM_STALL_GAP_SECONDS)):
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
        still = (f"no XP and no step beyond "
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

        if self._outing is not None and self._outing.kind in (agenda.QUEST, agenda.KEY):
            lock_trials.quest_trip(client)
        self._forget_stale_recall_note(client)
        settle_cure_funding_farm(client)
        # First: what ended her trip is kept whatever comes next.
        if self.child is not None and await self._outing_failed(client):
            return
        if await self._trip_recall(client):
            return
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
            # Her own trips are optional: once farming is unsafe, recovery
            # takes over at once (_set_child closes a curious talk and
            # settles the errand or trip).
            if self.phase in ("curiosity", "lead-errand", *self.OUTINGS) and \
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
            # Between pulls, her next trip; never while she turns to recovery
            # or walks home for errands.
            if (circuit and not errand_home and not unsafe and
                    self.child.safe_for_progression_detour(client) and
                    await self._start_next(client)):
                return
            ended = (self.phase == "temple-food" and food_obsolete(client) and
                     self.child.status not in (TaskStatus.COMPLETE,
                                               TaskStatus.FAILED))
            if (self.phase == "lead-errand" and
                    self.child.status == TaskStatus.RUNNING and
                    time.monotonic() - self._errand_since > self.ERRAND_WALK_SECONDS):
                self.child.fail("the walk took over "
                                f"{self.ERRAND_WALK_SECONDS / 60:.0f} minutes")
                ended = True
            elif ended:
                # Food turned out obsolete (``auto``) during the trip: it
                # ends as if she had eaten.
                log.info("food is obsolete; ending %s", self.child.name)
                await client.clear_actions()
                self.child.complete()
            try:
                if self._outing is not None:
                    await self._trip_cures.interrupted(client, self.safety)
                    if await self._trip_cures.tick(client):
                        return
                else:
                    self._trip_cures.task = None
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
                # Her quest journal resumes a quest step; a death on the trip
                # still counts.
                danger = (self._outing is not None and
                          trip_failure(client, self._outing_epoch))
                if danger:
                    if self._outing.kind == agenda.KEY:
                        note_key_hunt(client, self.child, danger)
                    self.agenda.finish(client, self._outing, agenda.DANGER, danger,
                                       since=self._outing_epoch)
                self._keep_sight(client)
                self._outing = None
                self._trip_cures.task = None
                if self.phase == "owner-hint":
                    self._owner_hint_ended(client, False, "the connection dropped")
                if self.phase == "lead-errand":
                    curiosity.errand_ended(client, False, "the connection dropped")
                self.child = None
                raise
            except ValueError as exc:
                # A trip that finds no route raises: it ends the trip, never
                # autoplay.
                if self._outing is None:
                    raise
                self.child.fail(str(exc))
            if self.child.status not in (
                    TaskStatus.COMPLETE, TaskStatus.FAILED):
                return
            if self._outing is not None:
                failed = self.child.status == TaskStatus.FAILED
                quest = self._outing.kind == agenda.QUEST
                await self._end_outing(
                    client, agenda.FAILED if failed else agenda.DONE,
                    (self.child.error or "failed") if failed else "")
                if quest and not failed:
                    # A quest reward reaches her bags only in the transient
                    # dialog model; the replay after a reconnect is the
                    # authoritative inventory.
                    checkpoint = getattr(client, "checkpoint_reconnect", None)
                    if checkpoint is not None:
                        await checkpoint()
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
                    curiosity.errand_ended(
                        client, False, self.child.error or "failed",
                        recall_lost=getattr(self.child, "recall_first_lost", False))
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
        # The farming analyzer is the only source of farm spots. Until its
        # first ranking (or a usable, unquarantined spot) exists, stay safe
        # where the character is instead of guessing a spot.
        # At home a first farm waits for its safety ratings: until then
        # every ranked spot passes the verdict. Anywhere else she goes on,
        # as only a task can recall or fight.
        analyzer = getattr(client, "farm_analyzer", None)
        pending = getattr(analyzer, "first_ratings_pending", None)
        unrated = (pending is not None and
                   client.state.map.path == getattr(client.state, "savebed_map", "")
                   and pending())
        # Not chosen while she waits: a choice uses up a one-shot farm order.
        selection = None if unrated else analyzer_farm_selection(client, self.graph)
        if selection is None:
            # Nowhere to farm: her next trip starts from here.
            if await self._start_next(client):
                return
            if unrated:
                if not self._awaiting_ratings_recorded:
                    self._awaiting_ratings_recorded = True
                    recorder = getattr(client, "record_action", None)
                    if recorder is not None:
                        recorder("awaiting-farm-ratings",
                                 "her first farm waits for the ranking's safety ratings")
                await self.safety.enforce(client)
                return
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
            if await self._next_from_here(client):
                return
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
