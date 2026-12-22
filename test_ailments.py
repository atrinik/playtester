"""Her ailments: the server's status effects, what each costs and its cure
(ailments.py; COMBAT.md, "Ailments"). test_bot imports these cases, so the
parallel runner runs them."""
from __future__ import annotations

import asyncio
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from . import ailments
from . import constants as c
from . import web_server
from .client import AtrinikClient, ClientConfig
from .model import GameState, Item
from .navigation import PLANNING, FarmCircuitTask, WorldGraph
from .protocol import Cursor, Packet, ProtocolError
from .tasks import (EMPTY_WAND_RECHECK_SECONDS, InventoryCapabilityTask, TaskStatus,
                    note_empty_wands)

HUNGER = ("You feel more hungry than usual.  You also feel an urge\n"
          "to refer to yourself in plural.")


def entry(packet, key, name, seconds=-1):
    return packet.string(key).u16(3).string(name).string("tip").add(
        "i", seconds)


def snapshot(*statuses):
    packet = Packet(c.C_PLAYER_STATUS).u8(ailments.SNAPSHOT).u16(len(statuses))
    for status in statuses:
        entry(packet, *status)
    return bytes(packet.data)


class StatusPacketTests(unittest.TestCase):
    def read(self, data, current=None):
        return ailments.read_statuses(Cursor(data), current or {}, time.time())

    def test_snapshot_upsert_and_remove(self):
        found = self.read(snapshot(
            ("disease:tapeworms", "tapeworms"), ("poison:12", "poison", 40),
            ("effect:9", "confusion", 5), ("effect:10", "depletion"),
            ("condition:paralysis", "paralysis", 2)))
        self.assertEqual([status.kind for status in found.values()],
                         ["disease", "poison", "confusion", "", "paralysis"])
        found = self.read(bytes(entry(
            Packet(0).u8(ailments.UPSERT), "poison:12", "poison", 80).data),
            found)
        self.assertEqual(found["poison:12"].seconds, 80)
        self.assertEqual(len(found), 5)
        found = self.read(bytes(Packet(0).u8(ailments.REMOVE).string(
            "poison:12").data), found)
        self.assertNotIn("poison:12", found)
        self.assertIn("disease:tapeworms", found)

    def test_malformed_packets_are_refused(self):
        good = snapshot(("poison:1", "poison", 40))
        for data in (good[:-1], good + b"x", b"\x07", b"",
                     bytes(Packet(0).u8(0).u16(49).data)):
            with self.subTest(data=data), self.assertRaises(ProtocolError):
                self.read(data)

    def test_client_reads_it_and_a_bad_one_costs_only_itself(self):
        client = AtrinikClient(ClientConfig())
        client.state.phase = "playing"
        asyncio.run(client._dispatch(
            c.C_PLAYER_STATUS, snapshot(("disease:flu", "flu"))))
        self.assertTrue(client.state.statuses_known)
        self.assertEqual([status.name for status in
                          ailments.active(client.state, "disease")], ["flu"])
        asyncio.run(client._dispatch(c.C_PLAYER_STATUS, b"\x00\x00"))
        self.assertFalse(client.state.statuses_known)
        self.assertEqual(client.state.statuses, {})

    def test_an_effect_that_ran_out_is_over(self):
        state = SimpleNamespace(statuses={"poison:1": ailments.Status(
            "poison:1", "poison", 10, time.time() - 11)})
        self.assertEqual(ailments.active(state), [])


class AilmentCureTests(unittest.TestCase):
    def setUp(self):
        self.now = [100.0]
        self.decisions = []
        self.applied = []

        async def nothing(*args, **kwargs):
            pass

        async def apply(tag):
            self.applied.append(tag)

        self.client = SimpleNamespace(
            state=GameState(phase="playing", player_tag=7),
            clear_actions=nothing, set_combat=nothing, apply=apply,
            record_action=lambda action, detail="": self.decisions.append(
                (action, detail)))
        self.client.state.stats.update(hp=598, maxhp=598, sp=100, maxsp=230)
        self.circuit = FarmCircuitTask(
            WorldGraph(), [("/farm", "rat")], clock=lambda: self.now[0])

    def say(self, text, kind=2):
        self.client.state.messages.append((time.time(), kind, "", text))

    def suffer(self, *statuses):
        self.client.state.statuses = {
            key: ailments.Status(key, name, seconds, time.time())
            for key, name, seconds in statuses}
        self.client.state.statuses_known = True
        self.circuit._observe_disease(self.client)

    def carry(self, tag, name, item_type=c.TYPE_POTION, **extra):
        self.client.state.place_item(Item(
            tag, item_type=item_type, quality=100, name=name, quantity=1,
            extra=extra), 7)

    def rich(self):
        self.carry(20, "silver coin", c.TYPE_MONEY)
        self.client.state.items[20].quantity = 300

    def noted(self):
        return [detail for action, detail in self.decisions
                if action == "ailment"]

    def test_tapeworms_are_a_disease_by_their_symptom_alone(self):
        # Live, 2026-12-21: she carried a cure and never drank it.
        self.carry(21, "potion of cure illness (lvl 36)")
        self.say("tapeworms hit you for 1 (0) internal damage.")
        self.say(HUNGER)
        self.circuit._observe_disease(self.client)
        self.assertTrue(self.circuit._disease_suspected)
        self.assertEqual(self.noted(), [
            "disease=tapeworms cost=food "
            "decision=cure via=potion of cure illness (lvl 36)"])
        self.assertTrue(self.circuit._queue_inventory_capability(
            self.client, InventoryCapabilityTask.PURPOSE_DISEASE))
        asyncio.run(self.circuit._capability.tick(self.client))
        self.assertEqual(self.applied, [21])
        self.say("You are healed from disease tapeworms.")
        asyncio.run(self.circuit._capability.tick(self.client))
        self.assertEqual(self.circuit._capability.status.name, "COMPLETE")
        self.circuit._observe_disease(self.client)
        self.assertFalse(self.circuit._disease_suspected)

    def test_a_creature_or_a_player_is_no_disease(self):
        self.say("ghoul hit you for 12 (0) slash damage.")
        self.say("Mallory: tapeworms hit you for 1",
                 next(iter(c.PLAYER_CHAT_TYPES)))
        self.circuit._observe_disease(self.client)
        self.assertFalse(self.circuit._disease_suspected)

    def test_the_servers_word_overrules_the_messages(self):
        self.say("tapeworms hit you for 1 (0) internal damage.")
        self.suffer()
        self.assertFalse(self.circuit._disease_suspected)

    def test_each_ailment_gets_its_own_cure(self):
        self.carry(21, "potion of cure sickness (lvl 19)")
        self.carry(22, "potion of cure illness (lvl 36)")
        self.carry(23, "cure confusion", c.TYPE_SPELL, cost=5)
        for purpose, tag in (("poison", 21), ("disease", 22),
                             ("confusion", 23)):
            self.assertEqual([item.tag for item in
                              InventoryCapabilityTask.candidates(
                                  self.client, purpose)], [tag])
        self.suffer(("poison:4", "poison", 60))
        self.assertTrue(self.circuit._needs_inventory_capability(
            self.client, "poison"))
        self.assertFalse(self.circuit._needs_inventory_capability(
            self.client, "disease"))
        self.assertEqual(self.noted(), [
            "poison decision=cure via=potion of cure sickness (lvl 19)"])
        # Nearly worn off: no potion for it.
        self.suffer(("poison:4", "poison", 5))
        self.assertFalse(self.circuit._needs_inventory_capability(
            self.client, "poison"))
        # Nothing cures these but time.
        self.suffer(("effect:2", "blindness", 30))
        self.assertEqual(self.noted()[-1],
                         "blindness decision=carry-on reason=wears-off")

    def test_a_harmless_disease_is_no_reason_for_a_trip(self):
        self.rich()
        self.suffer(("disease:warts", "warts", -1))
        self.assertFalse(
            self.circuit._needs_disease_cure_purchase(self.client))
        self.assertEqual(self.noted(), [
            "disease=warts cost=none decision=carry-on reason=harmless"])
        self.suffer(("disease:warts", "warts", -1),
                    ("disease:tapeworms", "tapeworms", -1))
        self.assertTrue(
            self.circuit._needs_disease_cure_purchase(self.client))
        self.assertEqual(self.noted()[-1],
                         "disease=tapeworms cost=food decision=trip")

    def test_lost_food_is_no_cost_where_food_never_drains(self):
        self.rich()
        self.client.state.food_obsolete = "on"
        self.suffer(("disease:tapeworms", "tapeworms", -1))
        self.assertFalse(
            self.circuit._needs_disease_cure_purchase(self.client))
        self.suffer(("disease:flu", "flu", -1))
        self.assertTrue(
            self.circuit._needs_disease_cure_purchase(self.client))

    def test_a_cursed_cure_does_not_stand_in_for_the_trip(self):
        self.rich()
        self.carry(21, "potion of cure illness (lvl 36)")
        self.suffer(("disease:flu", "flu", -1))
        self.assertFalse(
            self.circuit._needs_disease_cure_purchase(self.client))
        self.client.state.items[21].flags |= c.ITEM_CURSED
        self.assertTrue(
            self.circuit._needs_disease_cure_purchase(self.client))

    def test_a_potion_keeps_a_longer_backoff(self):
        self.carry(21, "potion of cure illness (lvl 36)")
        self.suffer(("disease:flu", "flu", -1))
        self.circuit._cure_retry_at = self.now[0] + 21_600
        self.assertTrue(asyncio.run(
            self.circuit._apply_disease_cure(self.client)))
        self.assertEqual(self.circuit._cure_retry_at, self.now[0] + 21_600)

    def test_the_dashboard_state_lists_them(self):
        self.suffer(("disease:tapeworms", "tapeworms", -1),
                    ("poison:4", "poison", 60))
        self.assertEqual(web_server.ailment_report(self.client.state), [
            {"kind": "disease", "name": "tapeworms", "cost": "food"},
            {"kind": "poison", "name": "poison", "cost": ""}])

    def test_a_repeated_poisoning_is_recorded_once(self):
        for _ in range(3):
            self.suffer(("poison:4", "poison", 60))
            self.suffer()
        self.assertEqual(len(self.noted()), 1)
        self.now[0] += self.circuit.AILMENT_NOTE_SECONDS
        self.suffer(("poison:5", "poison", 60))
        self.assertEqual(len(self.noted()), 2)

    def test_the_trip_goes_to_a_priest_then_the_shop(self):
        self.rich()
        self.suffer(("disease:tapeworms", "tapeworms", -1))
        priest = SimpleNamespace(name="Saruthar", map_path="/temple", x=4, y=5)
        with patch.object(self.circuit._plans, "get", return_value=PLANNING):
            self.assertIs(self.circuit._disease_cure_trip(self.client),
                          PLANNING)
        with patch.object(self.circuit._plans, "get", return_value=priest):
            trip = self.circuit._disease_cure_trip(self.client)
        self.assertEqual((trip.navigation.destination, trip.task.service,
                          trip.task.cost, trip.navigation.essential),
                         ("/temple", "cure disease", 1000, "cure"))
        self.assertTrue(trip.task._condition_present(self.client))
        self.client.state.statuses = {}
        self.assertFalse(trip.task._condition_present(self.client))
        # A priest she could not reach: the shop, and a rebuilt circuit too.
        self.circuit._temple_cure_retry_at = self.now[0] + 100
        self.assertIn("_temple_cure_retry_at", self.circuit.backoffs())
        with patch.object(self.circuit._plans, "get", return_value=priest):
            trip = self.circuit._disease_cure_trip(self.client)
        self.assertEqual(trip.navigation.destination,
                         "/shattered_islands/world_5_58")

    def test_a_cured_trip_is_not_repeated_at_once(self):
        self.rich()
        self.suffer(("disease:tapeworms", "tapeworms", -1))

        async def tick(client):
            pass

        for error, wait in (("", self.circuit.DISEASE_TRIP_SECONDS),
                            ("no way", 60.0),
                            ("temple service took payment but failed",
                             self.circuit.PAID_RESTORATION_RETRY_SECONDS)):
            trip = SimpleNamespace(
                tick=tick, error=error, temple_cure=True,
                status=TaskStatus.FAILED if error else TaskStatus.COMPLETE)
            self.circuit._cure = trip
            asyncio.run(self.circuit._tick_running_service_now(self.client))
            self.assertEqual(self.circuit._cure_retry_at - self.now[0], wait)
        self.suffer(("disease:tapeworms", "tapeworms", -1))
        self.assertFalse(
            self.circuit._needs_disease_cure_purchase(self.client))

    def test_a_paid_cure_that_failed_waits_across_a_restart(self):
        self.rich()
        self.suffer(("disease:tapeworms", "tapeworms", -1))

        async def tick(client):
            pass

        kept = []
        self.client.defer_paid_cure = kept.append
        self.circuit._cure = SimpleNamespace(
            tick=tick, error="temple service took payment but failed",
            temple_cure=True, status=TaskStatus.FAILED)
        asyncio.run(self.circuit._tick_running_service_now(self.client))
        self.assertAlmostEqual(
            kept[0], time.time() + self.circuit.PAID_RESTORATION_RETRY_SECONDS, delta=5)
        # The restart rebuilds the circuit; her memory keeps the wait.
        self.circuit._cure_retry_at = 0.0
        self.assertTrue(self.circuit._needs_disease_cure_purchase(self.client))
        self.client.state.paid_cure_retry_until = kept[0]
        self.assertFalse(self.circuit._needs_disease_cure_purchase(self.client))


class CapabilitySourceTests(unittest.TestCase):
    """A source without effect gives way to the next one
    (InventoryCapabilityTask; owner report, 2026-12-22: an empty wand of
    identify fired again and again, "The wand says poof.")."""

    def setUp(self):
        self.now = [100.0]
        self.fired = []
        self.applied = []
        # What the server answers a FIRE of the readied item or an apply of
        # a consumable with, by tag: a list of messages, or a callable.
        self.answers = {}
        state = self.state = GameState(phase="playing", player_tag=7)
        state.stats.update(hp=500, maxhp=500, sp=0, maxsp=0)

        async def nothing(*args, **kwargs):
            pass

        def answer(tag):
            reply = self.answers.get(tag, ())
            for text in (reply() if callable(reply) else reply):
                state.add_message(2, "ffffff", text)

        async def fire(direction, tag=0):
            tag = tag or state.equipment.get(c.EQUIP_WEAPON_RANGED, 0)
            self.fired.append(tag)
            answer(tag)

        async def apply(tag):
            self.applied.append(tag)
            item = state.items[tag]
            if item.item_type not in (c.TYPE_BOW, c.TYPE_ROD, c.TYPE_WAND):
                answer(tag)
                # Used up, like the last of a stack.
                state.remove_item(tag)
                return
            worn = state.equipment.pop(c.EQUIP_WEAPON_RANGED, 0)
            if worn:
                state.items[worn].flags &= ~c.ITEM_APPLIED
            if worn != tag:
                item.flags |= c.ITEM_APPLIED
                state.equipment[c.EQUIP_WEAPON_RANGED] = tag

        self.client = SimpleNamespace(
            state=state, clear_actions=nothing, set_combat=nothing,
            fire=fire, apply=apply)
        self.circuit = FarmCircuitTask(
            WorldGraph(), [("/farm", "rat")], clock=lambda: self.now[0])
        self.clock = patch("time.monotonic", lambda: self.now[0])
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.carry(21, "oak bow", c.TYPE_BOW)
        state.items[21].flags |= c.ITEM_APPLIED
        state.equipment[c.EQUIP_WEAPON_RANGED] = 21

    def carry(self, tag, name, item_type, quality=80):
        self.state.place_item(Item(
            tag, item_type=item_type, quality=quality, name=name,
            quantity=1), 7)

    def unknown(self, tag=20):
        self.carry(tag, "sword", c.TYPE_WEAPON, quality=255)

    def identified(self, tag=20):
        def reply():
            self.state.items[tag].quality = 80
            return ["You have sword."]
        return reply

    def attempt(self, purpose="identify"):
        """One attempt of the circuit's, its status and its seconds."""
        self.assertTrue(
            self.circuit._queue_inventory_capability(self.client, purpose))
        task, started = self.circuit._capability, self.now[0]
        for _ in range(100):
            asyncio.run(self.circuit._tick_running_service_now(
                self.client))
            if self.circuit._capability is None:
                break
            self.now[0] += 0.25
        self.assertIsNone(self.circuit._capability)
        # Her own ranged item is back.
        self.assertEqual(self.state.equipment[c.EQUIP_WEAPON_RANGED], 21)
        seconds = self.now[0] - started
        return task.status.name, seconds

    def reconnect(self):
        """Every item gets a new tag, as after a progress checkpoint."""
        self.offset = getattr(self, "offset", 0) + 1000
        for tag, item in list(self.state.items.items()):
            if item.item_type in (c.TYPE_BOW, c.TYPE_PLAYER):
                continue
            self.state.remove_item(tag)
            item.tag = self.offset + tag % 1000
            self.state.place_item(item, 7)

    def ready(self, purpose="identify"):
        return self.circuit._needs_inventory_capability(self.client, purpose)

    def test_an_empty_wand_gives_way_at_once_to_the_next_source(self):
        self.unknown()
        self.carry(30, "pine wand of identify (lvl 25)", c.TYPE_WAND)
        self.carry(31, "pine wand of identify (lvl 14)", c.TYPE_WAND)
        self.carry(32, "paper scroll of identify (lvl 36)", c.TYPE_SCROLL)
        self.answers = {30: ["The wand says poof."],
                        31: ["The wand says poof."],
                        32: self.identified()}
        for _ in range(2):
            status, seconds = self.attempt()
            self.assertEqual(status, "FAILED")
            self.assertLess(seconds, 2.0)
        self.assertEqual(self.fired, [30, 31])
        self.assertEqual(self.attempt()[0], "COMPLETE")
        self.assertEqual(self.applied[-1], 32)
        # Neither wand is tried again for the next unknown item.
        self.now[0] += 1.0
        self.unknown(33)
        self.carry(32, "paper scroll of identify (lvl 36)", c.TYPE_SCROLL)
        self.answers[32] = self.identified(33)
        self.assertEqual(self.attempt()[0], "COMPLETE")
        self.assertEqual(self.fired, [30, 31])

    def test_an_empty_cure_wand_does_not_block_the_potion(self):
        for purpose, name in (("disease", "cure disease"),
                              ("poison", "cure poison"),
                              ("confusion", "cure confusion"),
                              ("depletion", "remove depletion")):
            with self.subTest(purpose=purpose):
                self.carry(30, f"wand of {name} (lvl 15)", c.TYPE_WAND)
                self.carry(31, f"potion of {name} (lvl 15)", c.TYPE_POTION)
                self.client.wand_charges = {}
                self.client.state.empty_wands = {}
                self.assertEqual(self.sources(purpose), [30, 31])
                self.client.wand_charges = {30: 0}
                self.assertEqual(self.sources(purpose), [31])

    def sources(self, purpose="identify"):
        return [item.tag for item in
                InventoryCapabilityTask.candidates(self.client, purpose)]

    def test_a_recharged_wand_is_used_again(self):
        self.unknown()
        self.carry(30, "wand of identify (lvl 25)", c.TYPE_WAND)
        self.answers[30] = ["The wand says poof."]
        self.assertEqual(self.attempt()[0], "FAILED")
        self.now[0] += 3600
        self.assertFalse(self.ready())
        # What a recharge does (FarmTask.recharge_recall_wand), and a restart.
        self.client.wand_charges.pop(30)
        self.client.state.empty_wands.clear()
        self.answers[30] = self.identified()
        self.assertEqual(self.attempt()[0], "COMPLETE")

    def test_a_silent_source_does_not_block_the_others(self):
        self.unknown()
        self.carry(30, "wand of identify (lvl 25)", c.TYPE_WAND)
        self.carry(31, "scroll of identify (lvl 15)", c.TYPE_SCROLL)
        self.carry(32, "scroll of identify (lvl 14)", c.TYPE_SCROLL)
        status, seconds = self.attempt()
        self.assertEqual(status, "FAILED")
        self.assertGreater(seconds, 8.0)
        self.assertEqual(self.attempt()[0], "FAILED")
        self.assertEqual(self.applied[-1], 31)
        # A consumable was spent: the rest wait out the back-off.
        self.assertFalse(self.ready())
        self.now[0] += 1800
        self.answers[32] = self.identified()
        self.assertEqual(self.attempt()[0], "COMPLETE")
        self.assertEqual(self.fired, [30])
        # Its miss fades: the wand comes first again.
        self.carry(33, "scroll of identify (lvl 14)", c.TYPE_SCROLL)
        self.assertEqual(self.sources(), [33, 30])
        self.now[0] += InventoryCapabilityTask.MISS_SECONDS
        self.assertEqual(self.sources(), [30, 33])

    def test_sources_too_weak_for_her_items_are_not_spent_on_them(self):
        self.unknown()
        self.carry(30, "wand of identify (lvl 25)", c.TYPE_WAND)
        self.carry(31, "scroll of identify (lvl 15)", c.TYPE_SCROLL)
        self.carry(32, "scroll of identify (lvl 36)", c.TYPE_SCROLL)
        nothing = ["The sword is too powerful for this identify!",
                   "You can't reach anything unidentified in your inventory."]
        self.answers = {30: nothing, 32: nothing}
        status, seconds = self.attempt()
        self.assertEqual(status, "FAILED")
        self.assertLess(seconds, 2.0)
        self.assertEqual(self.sources(), [32])
        self.assertEqual(self.attempt()[0], "FAILED")
        self.now[0] += 3 * 3600
        self.assertFalse(self.ready())
        self.assertEqual(self.sources(), [])
        # Another unknown item may be within their reach.
        self.unknown(33)
        self.assertEqual(self.sources(), [30, 31])

    def trip_cure(self, *, hit_after=None, late=False):
        """Her cure by wand on a trip at half health, up to 5 s; an enemy
        hits her once ``hit_after`` commands went out. ``late``: the server
        answers an apply only at the end."""
        from .autoplay import TripCures
        self.carry(30, "wand of cure poison (lvl 20)", c.TYPE_WAND)
        self.state.statuses_known = True
        self.state.statuses = {"poison:1": ailments.Status(
            "poison:1", "poison", 90, time.time())}
        self.client.record_action = lambda *args, **kwargs: None
        self.answers[30] = lambda: self.state.statuses.clear() or []
        apply, waiting, sent = self.client.apply, [], []

        async def send(tag):
            sent.append(tag)
            waiting.append(tag) if late else await apply(tag)

        self.client.apply = send
        # Too weak to be safe, and no heal.
        cures, safety = TripCures(), SimpleNamespace(enforce=AsyncMock(return_value=False))
        for _ in range(20):
            if len(sent) == hit_after:
                self.state.add_message(2, "ffffff", "rat hit you for 5 (-1) impact damage.")
                hit_after = None
            asyncio.run(cures.interrupted(self.client, safety))
            asyncio.run(cures.tick(self.client))
            self.now[0] += 0.25
        for tag in waiting:
            asyncio.run(apply(tag))
        self.assertIsNone(cures.task)
        # Her own ranged item is back.
        self.assertEqual(self.state.equipment.get(c.EQUIP_WEAPON_RANGED), 21)
        return sent

    def test_low_health_does_not_stop_a_trips_cure(self):
        self.assertEqual(self.trip_cure(), [30, 21])
        self.assertEqual(self.fired, [30])

    def test_a_fight_puts_her_weapon_back_in_hand(self):
        self.assertEqual(self.trip_cure(hit_after=1), [30, 21])
        self.assertEqual(self.fired, [])

    def test_a_fight_before_the_server_answers_the_swap(self):
        self.assertEqual(self.trip_cure(hit_after=1, late=True), [30, 21])

    def test_a_fight_after_the_cure_does_not_put_her_weapon_away(self):
        self.assertEqual(self.trip_cure(hit_after=2), [30, 21])

    def test_a_reconnect_keeps_what_she_learned(self):
        nothing = ["The sword is too powerful for this identify!",
                   "You can't reach anything unidentified in your inventory."]
        self.unknown()
        self.carry(30, "wand of identify (lvl 40)", c.TYPE_WAND)
        self.carry(31, "wand of identify (lvl 25)", c.TYPE_WAND)
        self.carry(32, "scroll of identify (lvl 15)", c.TYPE_SCROLL)
        self.answers = {30: ["The wand says poof."], 31: nothing}
        self.assertEqual(self.sources(), [30, 31, 32])
        self.attempt()
        self.reconnect()
        self.assertEqual(self.sources(), [1031, 1032])
        self.answers[1031] = nothing
        self.attempt()
        self.reconnect()
        self.assertEqual(self.sources(), [])
        # A second item that looks the same was not tried yet.
        self.unknown(50)
        self.assertEqual(self.sources(), [2031, 2032])
        # A second wand of the empty one's name may be full.
        self.carry(51, "wand of identify (lvl 40)", c.TYPE_WAND)
        self.assertEqual(set(self.sources()), {2030, 2031, 2032, 51})
        # None of it lasts for good.
        self.state.remove_item(50)
        self.state.remove_item(51)
        # Nor does she know which of the two she has left: one more try.
        self.assertEqual(self.sources(), [2030])
        note_empty_wands(self.client, "wand of identify (lvl 40)", 1)
        self.assertEqual(self.sources(), [])
        self.now[0] += InventoryCapabilityTask.RECHECK_SECONDS
        name, (count, at) = next(iter(self.state.empty_wands.items()))
        self.state.empty_wands[name] = count, at - EMPTY_WAND_RECHECK_SECONDS
        self.assertEqual(self.sources(), [2030, 2031, 2032])

    def test_a_rod_her_items_beat_keeps_its_place(self):
        self.unknown()
        self.carry(30, "rod of identify (lvl 25)", c.TYPE_ROD)
        self.carry(31, "scroll of identify (lvl 30)", c.TYPE_SCROLL)
        self.answers[30] = [
            "The sword is too powerful for this identify!",
            "You can't reach anything unidentified in your inventory."]
        self.attempt()
        self.assertEqual(self.sources(), [31])
        # An easier item: the rod, not the scroll.
        self.carry(33, "ring", c.TYPE_RING, quality=255)
        self.assertEqual(self.sources(), [30, 31])

    def test_an_uncharged_rod_gives_way_for_seconds_only(self):
        self.unknown()
        self.carry(30, "rod of identify (lvl 25)", c.TYPE_ROD)
        self.carry(31, "scroll of identify (lvl 30)", c.TYPE_SCROLL)
        self.answers[30] = [
            "The rod of identify whines for a while, but nothing happens."]
        self.attempt()
        self.assertEqual(self.sources(), [31, 30])
        self.now[0] += 20
        self.assertEqual(self.sources(), [30, 31])

    def test_no_fire_while_her_action_timer_runs(self):
        self.unknown()
        self.carry(30, "wand of identify (lvl 25)", c.TYPE_WAND)
        self.answers[30] = self.identified()
        self.state.stats["action_time"] = 4.0
        self.state.stat_observed_at["action_time"] = self.now[0]
        fired_at = []
        fire = self.client.fire

        async def timed(direction, tag=0):
            fired_at.append(self.now[0])
            await fire(direction, tag)
        self.client.fire = timed
        self.assertEqual(self.attempt()[0], "COMPLETE")
        self.assertEqual(len(fired_at), 1)
        self.assertGreaterEqual(fired_at[0], 104.0)

    def test_the_next_source_is_due_before_any_paid_trip(self):
        self.carry(20, "depletion", c.TYPE_FORCE)
        self.carry(30, "wand of remove depletion (lvl 25)", c.TYPE_WAND)
        self.carry(31, "wand of remove depletion (lvl 14)", c.TYPE_WAND)
        self.answers[30] = ["The wand says poof."]
        self.attempt("depletion")
        # On the very next tick, without a gap for another service.
        self.assertTrue(self.ready("depletion"))

    def test_an_identify_with_nothing_of_hers_to_try_is_no_loop(self):
        # Needed for the cursed item alone, which no limit is kept for.
        self.unknown()
        self.state.items[20].flags |= c.ITEM_CURSED
        self.carry(30, "wand of identify (lvl 25)", c.TYPE_WAND)
        self.answers[30] = [
            "The sword is too powerful for this identify!",
            "You can't reach anything unidentified in your inventory."]
        self.assertEqual(self.attempt()[0], "FAILED")
        self.assertFalse(self.ready())
        self.assertEqual(self.fired, [30])

    def test_a_timer_that_never_ends_is_not_waited_for_forever(self):
        self.unknown()
        self.carry(30, "wand of identify (lvl 25)", c.TYPE_WAND)
        self.state.stats["action_time"] = 500.0
        self.answers[30] = self.identified()
        status, seconds = self.attempt()
        self.assertEqual(status, "COMPLETE")
        self.assertLess(seconds, 12.0)

    def test_a_poof_after_another_device_was_readied_is_not_the_wands(self):
        self.carry(20, "depletion", c.TYPE_FORCE)
        self.carry(30, "wand of remove depletion (lvl 25)", c.TYPE_WAND)

        def swapped():
            self.state.items[30].flags &= ~c.ITEM_APPLIED
            self.state.items[21].flags |= c.ITEM_APPLIED
            self.state.equipment[c.EQUIP_WEAPON_RANGED] = 21
            return ["The wand says poof."]
        self.answers[30] = swapped
        self.assertEqual(self.attempt("depletion")[0], "FAILED")
        self.assertEqual(self.sources("depletion"), [30])

    def test_a_blocked_square_blames_no_source(self):
        for text in ("Something blocks the magic of your wand.",
                     "Powerful countermagic cancels all spellcasting here!"):
            with self.subTest(text=text):
                self.setUp()
                self.unknown()
                self.carry(30, "wand of identify (lvl 25)", c.TYPE_WAND)
                self.carry(31, "scroll of identify (lvl 15)", c.TYPE_SCROLL)
                self.answers[30] = [text]
                self.assertEqual(self.attempt()[0], "FAILED")
                self.assertFalse(self.ready())
                self.now[0] += 1800
                self.assertEqual(self.sources(), [30, 31])

    def test_a_device_she_cannot_ready_gives_way(self):
        self.unknown()
        self.carry(30, "wand of identify (lvl 25)", c.TYPE_WAND)
        self.carry(31, "scroll of identify (lvl 15)", c.TYPE_SCROLL)
        ready = self.client.apply

        async def refuse(tag):
            if tag != 30:
                await ready(tag)
        self.client.apply = refuse
        self.answers[31] = self.identified()
        self.assertEqual(self.attempt()[0], "FAILED")
        self.assertEqual(self.attempt()[0], "COMPLETE")
        self.assertEqual(self.applied, [31])

    def test_another_players_words_empty_no_wand(self):
        self.unknown()
        self.carry(30, "wand of identify (lvl 25)", c.TYPE_WAND)

        def chat():
            self.state.add_message(
                next(iter(c.PLAYER_CHAT_TYPES)), "ffffff", "The wand says poof.")
            return self.identified()()
        self.answers[30] = chat
        self.assertEqual(self.attempt()[0], "COMPLETE")
        self.assertEqual(self.sources(), [30])


if __name__ == "__main__":
    unittest.main()
