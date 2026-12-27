"""What hit her, and who was behind it (damage_sources.py)."""

import json
import time
import types
import unittest
from unittest.mock import patch

from . import damage_sources, danger, self_improvement, tasks
from .damage_sources import AILMENT, CREATURE, MISSILE, SPELL, TRAP

NOW = 1_000_000.0
KINDS = {"flame": SPELL, "frost": SPELL, "dart": MISSILE, "glyph": TRAP, "itch": AILMENT}


def world(**maps):
    """A world of maps tiled to one another: each map's spells and missiles
    to who sends them. Every sender is a monster, as are the brute and imp."""
    creatures = {"brute", "imp"} | {
        who for sources in maps.values() for senders in sources.values() for who in senders}
    return types.SimpleNamespace(
        nodes={path: types.SimpleNamespace(damage_sources=sources)
               for path, sources in maps.items()},
        floor_maps=lambda path: list(maps),
        is_monster=lambda name: name in creatures)


def hit(at, who, amount):
    return (at, 0, "", f"{who} hit you for {amount} (0) fire damage.")


def note(messages, trace, **row):
    return danger.fight_note(
        {"started": NOW - 20, "ended": NOW, "outcome": "retreated", "map": "/m",
         "peak_attackers": 2, **row}, messages, maxhp=500, trace=trace)


class Authored(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(damage_sources, "authored_kinds", lambda: KINDS)
        patcher.start()
        self.addCleanup(patcher.stop)


class TracerTests(Authored):
    def test_each_name_is_told_for_what_it_is(self):
        trace = damage_sources.tracer(world(m={"flame": {"seer"}, "odd dart": {"scout"}}), "m")
        self.assertEqual(trace("Brute"), (CREATURE, ()))
        self.assertEqual(trace("flame"), (SPELL, ("seer",)))
        self.assertEqual(trace("glyph"), (TRAP, ()))
        self.assertEqual(trace("itch"), (AILMENT, ()))
        # A missile the map renamed, and a name nothing authored has.
        self.assertEqual(trace("odd dart"), (MISSILE, ("scout",)))
        self.assertEqual(trace("Somebody"), ("", ()))

    def test_the_caster_she_saw_is_the_one(self):
        graph = world(m={"flame": {"seer"}}, beside={"flame": {"witch"}})
        self.assertEqual(damage_sources.tracer(graph, "m")("flame").casters, ("seer", "witch"))
        self.assertEqual(
            damage_sources.tracer(graph, "m", ["Witch", "brute"])("flame").casters, ("witch",))

    def test_too_many_casters_are_nobody_in_particular(self):
        graph = world(m={"flame": {f"seer {n}" for n in range(damage_sources.MAX_CASTERS + 1)}})
        self.assertEqual(damage_sources.tracer(graph, "m")("flame"), (SPELL, ()))


class FightNoteSourceTests(Authored):
    def test_a_spell_counts_for_its_caster_and_a_trap_for_no_creature(self):
        graph = world(m={"flame": {"seer"}, "frost": {"seer"}})
        made = note([hit(NOW - 9, "flame", 40), hit(NOW - 7, "frost", 60),
                     hit(NOW - 5, "seer", 10), hit(NOW - 4, "glyph", 200),
                     hit(NOW - 3, "itch", 5)], damage_sources.tracer(graph, "m"))
        self.assertEqual(set(made["kinds"]), {"seer"})
        seer = made["kinds"]["seer"]
        self.assertEqual((seer["hits"], seer["damage"], seer["burst"]), (3, 110, 60))
        self.assertEqual(seer["with"], ["flame", "frost"])
        self.assertEqual({name: entry["what"] for name, entry in made["other_damage"].items()},
                         {"glyph": TRAP, "itch": AILMENT})

    def test_only_a_creature_gets_a_tactic(self):
        graph = world(m={"flame": {"seer", "witch"}})
        made = note([hit(NOW - 9, "flame", 90), hit(NOW - 4, "glyph", 200),
                     hit(NOW - 3, "itch", 60), hit(NOW - 2, "brute", 60)],
                    damage_sources.tracer(graph, "m"))
        self.assertEqual(made["other_damage"]["flame"]["from"], ["seer", "witch"])
        answer = json.dumps({"lines": [], "tactics": [
            {"kind": kind, "tactic": "heal_first", "reason": ""}
            for kind in ("flame", "glyph", "itch", "seer", "brute")]})
        tactics, _, rejected = danger.validate(answer, [made], NOW)
        self.assertEqual([entry["kind"] for entry in tactics], ["seer", "brute"])
        self.assertEqual(rejected, 3)

    def test_a_caster_whose_spells_never_hurt_is_harmless(self):
        graph = world(m={"flame": {"seer", "witch"}})
        made = note([hit(NOW - 9, "flame", 4)], damage_sources.tracer(graph, "m"))
        self.assertTrue(danger.harmless("seer", [made]))
        self.assertFalse(danger.harmless("brute", [made]))

    def test_stored_tactics_for_spells_and_traps_are_dropped(self):
        stored = {"tactics": [
            {"kind": kind, "tactic": "engage", "at": NOW, "until": NOW + 60, "reason": ""}
            for kind in ("flame", "glyph", "itch", "brute")]}
        self.assertEqual([entry["kind"] for entry in danger.load_lessons(stored, NOW)["tactics"]],
                         ["brute"])


class ReviewSourceTests(Authored):
    def review(self, messages, graph):
        return self_improvement.review_failure(
            messages, [], {"time": NOW, "action": "death", "map": "m"}, ["m"], graph=graph)

    def test_one_caster_is_not_told_as_three_attackers(self):
        messages = [hit(NOW - 3, "flame", 40), hit(NOW - 2, "frost", 40), hit(NOW - 1, "seer", 9)]
        graph = world(m={"flame": {"seer"}, "frost": {"seer"}})
        told, plain = self.review(messages, graph), self.review(messages, None)
        self.assertEqual(told.attackers, {"seer": 3})
        self.assertEqual(told.detail, "seer, with flame, frost")
        # What she learns from it is judged as before.
        self.assertEqual((told.cause, told.peak_attackers, told.damage_taken),
                         (plain.cause, plain.peak_attackers, plain.damage_taken))

    def test_the_one_who_missed_or_killed_her_is_the_caster(self):
        graph = world(m={"flame": {"seer", "witch"}})
        for line in ("witch misses you!", "witch killed Sera with flame."):
            told = self.review([hit(NOW - 1, "flame", 90), (NOW, 0, "", line)], graph)
            self.assertEqual(told.attackers, {"witch": 1}, line)

    def test_a_capitalised_caster_is_one_attacker(self):
        told = self.review([hit(NOW - 2, "Grand Seer", 9), hit(NOW - 1, "flame", 90)],
                           world(m={"flame": {"grand seer"}}))
        self.assertEqual(told.attackers, {"Grand Seer": 2})
        self.assertEqual(told.detail, "Grand Seer, with flame")

    def test_a_trap_is_told_as_one(self):
        told = self.review([hit(NOW - 1, "glyph", 300)], world(m={}))
        self.assertEqual(told.attackers, {"glyph (trap)": 1})


class LearnFromFightTests(Authored):
    def test_her_lessons_hear_of_the_caster_she_saw(self):
        offered = []
        client = types.SimpleNamespace(
            world_graph=world(m={"flame": {"seer", "witch"}}), authored_content=None,
            combat_lessons=types.SimpleNamespace(
                active=True, offer=offered.append, drain=lambda: []),
            state=types.SimpleNamespace(
                player_name="Sera", stats={"maxhp": 500}, combat_kinds={},
                messages=[hit(NOW - 5, "flame", 40), hit(NOW - 4, "glyph", 200)]))
        client.authored_content = types.SimpleNamespace(
            names={"flame", "glyph", "seer", "witch"})
        fight = tasks.terrain.Fight("Sera", NOW - 6, "m", 1, 1,
                                    types.SimpleNamespace(feature="open", reach=8), NOW)
        view = types.SimpleNamespace(
            scan=None, players=0, hostiles=[tasks.terrain.Hostile(1, 2, name="witch")])
        fight.pending_snapshot = False
        tasks.terrain.FightRecorder()._watch(fight, view)
        tasks.learn_from_fight(client, fight.row(NOW, "won"))
        self.assertEqual(set(offered[0]["kinds"]), {"witch"})
        self.assertEqual(set(offered[0]["other_damage"]), {"glyph"})
        # The bursts she learns still keep every hitter and her map.
        self.assertEqual(client.state.combat_kinds["glyph"]["burst"], 200)
        self.assertEqual(client.state.combat_kinds["@m"]["burst"], 200)


class TrapSafetyTests(Authored):
    """Telling a trap as one loosens nothing."""

    def test_a_trap_alone_is_still_contact_and_teaches_its_burst(self):
        client = types.SimpleNamespace(
            world_graph=world(m={}), authored_content=types.SimpleNamespace(names={"glyph"}),
            state=types.SimpleNamespace(
                player_name="Sera", stats={"maxhp": 500}, combat_kinds={}, inventory=[],
                messages=[hit(time.time(), "glyph", 300)]))
        self.assertTrue(tasks.recent_hostile_contact(client))
        self.assertNotIn("glyph", tasks.own_force_names(client.state))
        recorder = tasks.terrain.FightRecorder()
        now = time.time()

        def view(at, messages):
            return tasks.terrain.FightView(
                now=at, character="Sera", map="m", x=1, y=1, node=None, messages=messages,
                ignored=tasks.own_force_names(client.state))

        recorder.observe(view(now, client.state.messages))
        row, = recorder.observe(view(now + tasks.terrain.QUIET_SECONDS + 1, []))
        tasks.learn_from_fight(client, row)
        self.assertEqual({name: entry["burst"] for name, entry in client.state.combat_kinds.items()},
                         {"glyph": 300, "@m": 300})


class AuthoredContentTests(unittest.TestCase):
    """Against the locked content."""

    def test_the_content_tells_traps_spells_and_illnesses(self):
        kinds = damage_sources.authored_kinds()
        if not kinds:
            self.skipTest("no content")
        for name, kind in (("fire", SPELL), ("ice", SPELL), ("magic bullet", SPELL),
                           ("asteroid", SPELL), ("cause light wounds", SPELL),
                           ("arrow", MISSILE), ("rune of fire", TRAP),
                           ("poison needle", TRAP), ("poison", AILMENT),
                           ("tapeworms", AILMENT), ("falling", damage_sources.HAZARD)):
            self.assertEqual(kinds.get(name), kind, name)
        self.assertNotIn("ghoul", kinds)
        self.assertTrue(set(name for names in damage_sources.SPELL_HITS.values()
                            for name in names) <= set(kinds))

    def test_the_maps_say_who_casts_and_shoots(self):
        from .test_bot import built_graph
        graph = built_graph()
        sent = {}
        for node in graph.nodes.values():
            for name, who in node.damage_sources.items():
                sent.setdefault(name, set()).update(who)
        self.assertIn("skeleton mage", sent["ice"])
        self.assertIn("skeleton archer", sent["arrow"])
        self.assertNotIn("ghoul", set().union(*sent.values()))
