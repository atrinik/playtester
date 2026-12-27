"""What her protections are worth: by the damage they save her."""

import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from . import constants as c, damage_sources, protection_need as need
from .client import AtrinikClient, ClientConfig
from .equipment import GearScorer, base_to_json, parse_description
from .model import Item
from .tasks import InventoryPolicy, carried_gear_score, learn_from_fight, shown_defence

NOW = time.time()
# Her own protections, 27 December 2026.
HERS = {"impact": 52, "slash": 61, "cleave": 64, "pierce": 54, "cold": 12, "magic": 12,
        "slow": 18}


def amulet(tag, shown, worn=False, item_type=c.TYPE_AMULET, **extra):
    return Item(tag=tag, name=f"copper amulet {shown}", item_type=item_type, quality=80,
                condition=80, flags=c.ITEM_MAGICAL |
                (c.ITEM_APPLIED if worn else 0), **extra)


class Fixture(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(damage_sources, "authored_kinds", lambda: {
            "crude arrow": damage_sources.MISSILE, "magic bullet": damage_sources.SPELL,
            "fire": damage_sources.SPELL})
        patcher.start()
        self.addCleanup(patcher.stop)

    def client(self, *items, protections=HERS, seen=None):
        return types.SimpleNamespace(faces={}, state=types.SimpleNamespace(
            stats={"level": 82, "maxhp": 742, "str": 14, "dex": 14, "con": 14, "int": 12,
                   "pow": 12, "weight_limit": 140},
            protections={c.ATTACK_NAMES.index(name): value
                         for name, value in protections.items()},
            inventory=list(items), items={item.tag: item for item in items},
            equipment={}, damage_seen=dict(seen or {}), messages=[]))

    def value(self, item, client=None):
        client = client or self.client(item)
        policy = InventoryPolicy()
        return GearScorer(client, policy, carried_gear_score(client, policy)).value(item)

    def fight(self, client, *lines):
        need.note_fight(client, [(NOW, 0, "", line) for line in lines], NOW, 10)
        return client.state.damage_seen


class WorthTests(Fixture):
    def test_reflection_beats_the_cold_amulet_she_wears(self):
        cold = amulet(1, "(Protections: cold +16%)", worn=True)
        mirror = amulet(2, "(reflect spells) (item power+2)")
        client = self.client(cold, mirror)
        policy = InventoryPolicy()
        scorer = GearScorer(client, policy, carried_gear_score(client, policy))
        self.assertTrue(scorer.beats(mirror, [cold])[0])
        # By their names alone, too, as stored pieces are compared.
        self.assertGreater(scorer.fallback(mirror), scorer.fallback(cold))

    def test_what_nobody_uses_on_her_is_worth_nothing(self):
        self.assertEqual(self.value(amulet(1, "(Protections: slow +23%)")), 0)
        self.assertEqual(self.value(amulet(1, "(Protections: force +17%)")), 0)
        # What else it gives still counts.
        self.assertEqual(self.value(amulet(1, "(hp+52) (Protections: slow +23%)")), 52)

    def test_a_harm_counts_against_it(self):
        self.assertLess(self.value(amulet(1, "(Protections: cleave +10%, fire -50%)")), 0)

    def test_her_own_fights_decide(self):
        ice = amulet(1, "(Protections: cold +16%)")
        fire = amulet(1, "(Protections: fire +16%)")
        self.assertGreater(self.value(fire), self.value(ice))
        cold = {"cold": 100_000}
        self.assertGreater(self.value(ice, self.client(ice, seen=cold)),
                           self.value(fire, self.client(fire, seen=cold)))

    def test_more_of_what_she_has_plenty_of_is_worth_less(self):
        piece = amulet(1, "(Protections: slash +10%)")
        bare = self.client(piece, protections={**HERS, "slash": 0})
        full = self.client(piece, protections={**HERS, "slash": 90})
        self.assertGreater(self.value(piece, bare), self.value(piece))
        self.assertGreater(self.value(piece), self.value(piece, full))

    def test_a_better_piece_against_the_same_damage_replaces_the_worn_one(self):
        def mail(tag, percent, worn=False):
            shown = ", ".join(f"{kind} +{percent}%" for kind in
                              ("impact", "slash", "cleave", "pierce"))
            return amulet(tag, f"(Protections: {shown})", worn, c.TYPE_ARMOUR)
        for on, off in ((20, 26), (30, 40), (35, 50)):
            worn, better = mail(1, on, worn=True), mail(2, off)
            client = self.client(worn, better)
            policy = InventoryPolicy()
            scorer = GearScorer(client, policy, carried_gear_score(client, policy))
            self.assertTrue(scorer.beats(better, [worn])[0], (on, off))
            self.assertGreater(scorer.fallback(better), scorer.fallback(worn) + 15)
            # And once worn it stays.
            worn, better = mail(1, on), mail(2, off, worn=True)
            client = self.client(worn, better)
            scorer = GearScorer(client, policy, carried_gear_score(client, policy))
            self.assertFalse(scorer.beats(worn, [better])[0], (on, off))

    def test_a_harm_is_not_softened_by_her_other_pieces(self):
        # The server takes it off after the rest is combined (living.c):
        # from 61% slash to 31%, whatever else she wears.
        harm = amulet(1, "(Protections: slash -30%)")
        worn = amulet(1, "(Protections: slash -30%)", worn=True)
        bare = self.client(harm, protections={**HERS, "slash": 0})
        cost = need.points(self.client())["-slash"]
        self.assertGreater(cost, 2 * need.points(self.client())["slash"])
        self.assertLess(self.value(harm), -30 * 0.7 * cost)
        self.assertEqual(self.value(harm), self.value(worn))
        self.assertLess(self.value(harm), self.value(harm, bare))

    def test_two_equal_pieces_never_swap_for_ever(self):
        for first, second in (("fire +16%", "cold +26%"), ("fire +16%", "fire +17%"),
                              ("fire +30%", "drain +60%")):
            swaps = 0
            on, off = first, second
            for _ in range(4):
                worn = amulet(1, f"(Protections: {on})", worn=True)
                other = amulet(2, f"(Protections: {off})")
                kind, percent = on.split(" +")
                client = self.client(worn, other, protections={kind: int(percent[:-1]) * 0.8})
                policy = InventoryPolicy()
                scorer = GearScorer(client, policy, carried_gear_score(client, policy))
                if scorer.beats(other, [worn])[0]:
                    swaps += 1
                    on, off = off, on
            self.assertLessEqual(swaps, 1, (first, second))

    def test_a_name_is_scored_with_the_worn_one_off(self):
        worn, other = (amulet(1, "(Protections: fire +20%)", worn=True),
                       amulet(2, "(Protections: fire +30%)"))
        fire = {"fire": 20}
        alone = shown_defence(self.client(other, protections=fire), other)
        beside = shown_defence(self.client(worn, other, protections=fire), other)
        self.assertAlmostEqual(beside / alone, 1 / 0.8, places=2)

    def test_an_items_power_is_no_bonus(self):
        policy = InventoryPolicy()
        self.assertEqual(policy.gear_score(amulet(1, "(item power+9)")),
                         policy.gear_score(amulet(1, "")))


class FightTests(Fixture):
    def test_damage_is_counted_before_her_armour(self):
        seen = self.fight(self.client(), "ogre hit you for 18 (-27) slash damage.",
                          "ogre hit you for 12 (2) cold damage.",
                          "ogre hit you for 5 (0) weapon magic damage.")
        self.assertEqual(seen, {"slash": 45, "cold": 10, "weapon_magic": 5})

    def test_only_what_flies_can_be_reflected(self):
        seen = self.fight(self.client(), "fire hit you for 40 (0) fire damage.",
                          "magic bullet hit you for 30 (0) weapon magic damage.",
                          "crude arrow hit you for 7 (-3) pierce damage.")
        self.assertEqual(seen[need.REFLECT_SPELLS], 30)
        self.assertEqual(seen[need.REFLECT_MISSILES], 7)

    def test_wearing_reflection_does_not_make_it_look_useless(self):
        worn = self.client(amulet(1, "(reflect spells)", worn=True))
        seen = self.fight(worn, "magic bullet hit you for 17 (0) weapon magic damage.")
        self.assertAlmostEqual(seen[need.REFLECT_SPELLS], 100)

    def test_reflection_known_only_from_examining_counts_too(self):
        worn = Item(tag=1, name="shield of the Quiet Pool", item_type=c.TYPE_SHIELD, quality=80,
                    condition=80, flags=c.ITEM_APPLIED)
        worn.extra["gear_examine"] = {"name": worn.name, "at": 0.0, "base": base_to_json(
            parse_description("(ac+3) (reflect spells)"))}
        seen = self.fight(self.client(worn),
                          "magic bullet hit you for 17 (0) weapon magic damage.")
        self.assertAlmostEqual(seen[need.REFLECT_SPELLS], 100)

    def test_a_hit_counts_once(self):
        client = self.client()
        line = (NOW, 0, "", "ogre hit you for 18 (0) slash damage.")
        need.note_fight(client, [line], NOW, 10)
        need.note_fight(client, [line, (NOW + 2, 0, "", "ogre hit you for 5 (0) slash damage.")],
                        NOW + 3, 10)
        self.assertEqual(client.state.damage_seen, {"slash": 23})

    def test_chat_and_old_lines_do_not_count(self):
        client = self.client()
        need.note_fight(client, [
            (NOW - 60, 0, "", "ogre hit you for 18 (0) slash damage."),
            (NOW, c.CHAT_TYPE_LOCAL, "", "ogre hit you for 18 (0) slash damage.")], NOW, 10)
        self.assertEqual(client.state.damage_seen, {})

    def test_older_fights_fade(self):
        client = self.client(seen={"cold": need.DAMAGE_KEPT})
        seen = self.fight(client, "ogre hit you for 50000 (0) slash damage.")
        self.assertAlmostEqual(seen["cold"] + seen["slash"], need.DAMAGE_KEPT)
        self.assertAlmostEqual(seen["cold"] / seen["slash"], 3)

    def test_a_fight_teaches_it_and_a_restart_keeps_it(self):
        with tempfile.TemporaryDirectory() as directory:
            def her():
                client = AtrinikClient(ClientConfig(
                    character="Sera", runtime_state_path=str(Path(directory) / "state.json")))
                client.state.player_name = "Sera"
                client.load_character_memory("Sera")
                return client
            client = her()
            client.state.stats["maxhp"] = 700
            client.state.messages.append((NOW, 0, "", "ogre hit you for 18 (-27) slash damage."))
            learn_from_fight(client, {"character": "Sera", "started": NOW - 5, "ended": NOW,
                                      "map": "/m"})
            self.assertEqual(client.state.damage_seen, {"slash": 45})
            self.assertEqual(her().state.damage_seen, {"slash": 45})

    def test_bad_memory_is_dropped(self):
        self.assertEqual(need.load({"cold": 5, "love": 3, "fire": "x", "acid": True,
                                    "slash": float("nan")}), {"cold": 5.0})
        self.assertEqual(need.load(None), {})
