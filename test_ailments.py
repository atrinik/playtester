"""Her ailments: the server's status effects, what each costs and its cure
(ailments.py; COMBAT.md, "Ailments"). test_bot imports these cases, so the
parallel runner runs them."""
from __future__ import annotations

import asyncio
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from . import ailments
from . import constants as c
from . import web_server
from .client import AtrinikClient, ClientConfig
from .model import GameState, Item
from .navigation import PLANNING, FarmCircuitTask, WorldGraph
from .protocol import Cursor, Packet, ProtocolError
from .tasks import InventoryCapabilityTask, TaskStatus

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


if __name__ == "__main__":
    unittest.main()
