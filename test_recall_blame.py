"""Which farm an emergency recall on the way counts for
(FarmCircuitTask._farm_left), and the wait for the first ranking's safety
ratings (FarmAnalyzer.first_ratings_pending)."""

import asyncio
import time
import types
import unittest
from collections import deque
from unittest.mock import patch

from . import navigation, self_improvement as si
from .autoplay import AutoplayTask
from .farm_analyzer import FarmAnalyzer
from .tasks import TaskStatus

KIT = {"skill": "wizardry spells"}
TEMPLE = "/shattered_islands/strakewood_island/zechna_temple/zechna_temple_"
SEWERS = "/shattered_islands/world_1_67_-2"
AREA = "zechna_temple_b|Temple of Zechna"


def failure(**more):
    return {"time": time.time(), "map": SEWERS, "cause": "out-damaged",
            "kind": "emergency-recall", "trigger": "damage", "kit": KIT,
            "areas": ["brynknot|Brynknot Sewers"], **more}


class FarmLeftTests(unittest.TestCase):
    """Live, 2026-12-28: she switched to the sewers inside the temple and
    recalled there 49 s later."""

    def left(self, *, chosen=TEMPLE + "0_1_-1", way=(TEMPLE + "1_1", TEMPLE + "1_1_-1"),
             first=(0.0, "/before"), legs=(SEWERS,), had=(TEMPLE + "0_0_-1",), **review):
        from .test_bot import built_graph
        at = {"cause": "route", "kind": "emergency-recall", "map": TEMPLE + "1_1_-1",
              "time": 149.0, **review}
        circuit = navigation.FarmCircuitTask(
            built_graph(), [(leg, "rat") for leg in legs])
        circuit._chosen_on = (100.0, chosen, had) if chosen else None
        arrivals = [first, *((110.0 + step, path)
                                          for step, path in enumerate(way))]
        # Where the recall took her comes after it.
        arrivals.append((155.0, "/shattered_islands/world_7_64_1"))
        return circuit._farm_left(types.SimpleNamespace(map_arrivals=arrivals),
                                  types.SimpleNamespace(**at))

    def test_a_recall_while_leaving_counts_for_the_farm_she_leaves(self):
        self.assertEqual(self.left(), {AREA})

    def test_every_other_failure_counts_for_the_farm_she_goes_to(self):
        for name, changes in {
                "a death": {"kind": "death"},
                "a fight on the farm": {"cause": "pack"},
                "never switched": {"chosen": ""},
                "chosen at home": {"chosen": "/shattered_islands/world_7_64_1"},
                "out and in again": {"way": ("/shattered_islands/world_7_67_-1",
                                             TEMPLE + "1_1_-1")},
                "crossing it for another farm": {"had": ("/shattered_islands/world_14_79",)},
                "over both places of her old circuit": {
                    "had": (TEMPLE + "0_0_-1", "/shattered_islands/world_14_79"),
                    "way": ("/shattered_islands/world_14_79", TEMPLE + "1_1_-1")},
                "arrivals forgotten": {"first": (101.0, TEMPLE + "1_1")},
                "deeper in the same place": {"legs": (TEMPLE + "0_0_-2",)},
                "an unnamed place": {"map": "/gone", "chosen": "/gone", "way": ()},
        }.items():
            with self.subTest(name):
                self.assertEqual(self.left(**changes), set())

    def hazard(self, entries, maps, areas):
        return si.kit_hazard(
            {"circuit[sewers]": {"maps": [SEWERS], "areas": ["brynknot|Brynknot Sewers"],
                                 "kit_failures": entries}},
            "candidate", maps, lambda kit: True, areas=areas)

    def test_only_the_left_farm_s_area_is_charged(self):
        sewers = ([SEWERS], ["brynknot|Brynknot Sewers"])
        temple = ([TEMPLE + "0_0_-1"], [AREA])
        leaving = failure(cause="route", map=TEMPLE + "1_1_-1", left=[AREA])
        self.assertFalse(self.hazard([failure(), leaving], *sewers))
        self.assertFalse(self.hazard([failure(), leaving], *temple))
        # Without areas (the cure-funding cap) neither.
        self.assertFalse(self.hazard([failure(), leaving], [SEWERS], []))
        self.assertTrue(self.hazard([failure(), failure()], *sewers))
        self.assertTrue(self.hazard([leaving, leaving], *temple))
        self.assertFalse(self.hazard([leaving, leaving], *sewers))

    def test_the_next_farm_learns_nothing(self):
        review = types.SimpleNamespace(
            time=1000.0, cause="route", kind="emergency-recall", map=TEMPLE + "1_1_-1",
            peak_individuals=1, summary=lambda: {})
        top = {"level": si.MAX_LEVEL, "updated_at": 1000.0,
               "failures": [1000.0] * si.PAUSE_FAILURES}
        with patch.object(si, "remedies", return_value=()):
            record, _ = si.learn({}, review, now=1000.0, left={AREA})
            self.assertEqual((record["level"], record["kit_failures"][0]["left"]),
                             (0, [AREA]))
            kept, pause = si.learn(top, review, now=1500.0, left={AREA})
            self.assertFalse(pause)
            # Its level goes on ageing from its own last lesson.
            self.assertEqual({key: kept[key] for key in top}, top)
            record, _ = si.learn({}, review, now=1000.0)
            self.assertEqual(record["level"], 1)
            self.assertNotIn("left", record["kit_failures"][0])
            self.assertTrue(si.learn(top, review, now=1000.0)[1])

    def test_the_review_stores_it(self):
        from .test_bot import built_graph
        from .client import AtrinikClient, ClientConfig

        her = AtrinikClient(ClientConfig())
        her.state.map.path = TEMPLE + "1_1_-1"
        now = time.time()
        her.map_arrivals = [(now - 200, TEMPLE + "0_1_-1"), (now - 20, TEMPLE + "1_1_-1")]
        circuit = navigation.FarmCircuitTask(built_graph(), [(SEWERS, "rat")])
        circuit._chosen_on = now - 50, TEMPLE + "0_1_-1", (TEMPLE + "0_0_-1",)
        circuit._learn_from_failure(
            her, {"time": now, "action": "emergency-recall", "map": TEMPLE + "1_1_-1",
                  "detail": "via rod trigger=damage"}, SEWERS, "emergency recall")
        (record,) = her.state.farm_adaptations.values()
        self.assertEqual(record["kit_failures"][0]["left"], [AREA])
        self.assertEqual(record["level"], 0)
        self.assertIn("Temple of Zechna, which she was leaving",
                      [row["detail"] for row in her.decision_history
                       if row["action"] == "farm-failure-review"][0])


class FirstRatingsTests(unittest.TestCase):
    def analyzer(self, **changes):
        now = [1000.0]
        it = FarmAnalyzer.__new__(FarmAnalyzer)
        it.__dict__.update(
            report={}, ratings_known=False, encounter_generation=-1,
            encounter_error="", reported_at=1000.0, clock=lambda: now[0],
            profile=types.SimpleNamespace(combat_style="melee", healing_per_second=2.0))
        it.__dict__.update(changes)
        return it, now

    def test_pending_only_while_the_first_run_can_still_come(self):
        it, now = self.analyzer()
        self.assertTrue(it.first_ratings_pending())
        now[0] += FarmAnalyzer.FIRST_RATINGS_SECONDS
        self.assertFalse(it.first_ratings_pending())
        for changes in ({"report": None}, {"ratings_known": True},
                        {"encounter_generation": 1}, {"encounter_error": "failed"},
                        {"profile": None},
                        {"profile": types.SimpleNamespace(
                            combat_style="", healing_per_second=2.0)},
                        {"profile": types.SimpleNamespace(
                            combat_style="melee", healing_per_second=0.0)}):
            with self.subTest(changes):
                self.assertFalse(self.analyzer(**changes)[0].first_ratings_pending())

    def test_autoplay_holds_her_first_farm_until_then(self):
        from .test_bot import StubAnalyzer, analyzer_spot, built_graph
        from .client import AtrinikClient, ClientConfig

        her = AtrinikClient(ClientConfig())
        her.state.phase = "playing"
        her.state.stats.update({"level": 22, "hp": 100, "maxhp": 100})
        autoplay = AutoplayTask(built_graph(), target_level=115)
        autoplay.status = TaskStatus.RUNNING
        autoplay._intro_complete = True
        holds = []

        class Hold:
            async def enforce(self, client):
                holds.append(1)
                return True

        autoplay.safety = Hold()
        her.farm_analyzer = StubAnalyzer({"xp": [analyzer_spot(
            "Trees", ["/shattered_islands/world_14_79"], ["evil treant L13"])]})
        waiting = deque([True, True, False])
        her.farm_analyzer.first_ratings_pending = waiting.popleft
        her.state.map.path = her.state.savebed_map = "/shattered_islands/world_7_64_1"
        with patch.object(autoplay, "_start_next", return_value=False) as trips, \
                patch("atrinik_bot.autoplay.analyzer_farm_selection",
                      wraps=navigation.analyzer_farm_selection) as chosen:
            for _ in range(2):
                asyncio.run(autoplay.tick(her))
                self.assertIsNone(autoplay.child)
            self.assertEqual(len(holds), 2)
            # A quest or a trip may start meanwhile.
            self.assertEqual(trips.call_count, 2)
            # Nor is a farm chosen: that would use up a one-shot farm order.
            chosen.assert_not_called()
            self.assertEqual(sum(record["action"] == "awaiting-farm-ratings"
                                 for record in her.decision_history), 1)
            asyncio.run(autoplay.tick(her))
        self.assertEqual(autoplay.phase, "adaptive-farming")
        # Away from her bed only a task can recall or fight: no wait.
        autoplay.child, autoplay.phase = None, ""
        her.state.map.path = "/shattered_islands/world_14_78"
        her.farm_analyzer.first_ratings_pending = lambda: True
        with patch.object(autoplay, "_start_next", return_value=False):
            asyncio.run(autoplay.tick(her))
        self.assertIsNotNone(autoplay.child)


if __name__ == "__main__":
    unittest.main()
