"""Which farm an emergency recall on the way counts for
(navigation.failure_elsewhere), and the wait for the first ranking's safety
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

HOME, ROAD, FARM, PASS, KEEP = "/home", "/road", "/farm", "/pass", "/keep"
KIT = {"skill": "wizardry spells"}


def graph(*ways):
    """A world of named maps joined by ``ways``, both directions."""
    nodes = {path: types.SimpleNamespace(region="r", name=path[1:].title(), edges=[])
             for path in (HOME, ROAD, FARM, PASS, KEEP)}
    for a, b in ways:
        nodes[a].edges.append(types.SimpleNamespace(destination=b))
        nodes[b].edges.append(types.SimpleNamespace(destination=a))
    return types.SimpleNamespace(nodes=nodes)


# The keep hangs off the road; the farm lies behind the pass.
WORLD = ((HOME, ROAD), (ROAD, KEEP), (ROAD, PASS), (PASS, FARM), (KEEP, FARM))


def client(home=HOME):
    return types.SimpleNamespace(state=types.SimpleNamespace(
        savebed_map=home, farm_adaptations={}))


def failure(path, cause="route", kind="emergency-recall", **more):
    return {"time": time.time(), "map": path, "cause": cause, "kind": kind,
            "trigger": "damage", "kit": KIT, "areas": ["r|Farm"], **more}


class FailureElsewhereTests(unittest.TestCase):
    def setUp(self):
        navigation._ways_round_cache.clear()
        self.graph = graph(*WORLD)

    def elsewhere(self, entry, home=HOME, world=None):
        return navigation.failure_elsewhere(
            client(home), world or self.graph, entry, [FARM])

    def test_a_recall_in_an_area_off_her_way_counts_there(self):
        self.assertEqual(self.elsewhere(failure(KEEP)), {"r|Keep"})

    def test_what_still_counts_for_the_spot(self):
        only = graph((HOME, ROAD), (ROAD, PASS), (PASS, FARM), (KEEP, ROAD))
        for name, entry, home, world in (
                ("a death", failure(KEEP, kind="death"), HOME, None),
                ("a fight on the spot", failure(KEEP, cause="pack"), HOME, None),
                ("the spot's own area", failure(FARM), HOME, None),
                ("the only way there", failure(PASS), HOME, only),
                ("no home bed", failure(KEEP), "", None),
                ("home in that area", failure(KEEP), KEEP, None),
                ("an unknown map", failure("/gone"), HOME, None)):
            with self.subTest(name):
                self.assertEqual(self.elsewhere(entry, home, world), set())
        self.assertEqual(navigation.failure_elsewhere(
            client(), None, failure(KEEP), [FARM]), set())

    def hazardous(self, record, *maps):
        her = client()
        her.state.farm_adaptations = {"circuit[farm]": record}
        kit = types.SimpleNamespace()
        with patch.object(navigation, "current_combat_kit", return_value=kit), \
                patch.object(si, "kit_hazard", wraps=si.kit_hazard) as judged:
            kit.no_survivability_gain = lambda other: True
            navigation.kit_hazardous_spot(
                her, {"path": maps[0]}, tuple((path, "") for path in maps), self.graph)
            args, kwargs = judged.call_args
        return si.kit_hazard(args[0], args[1], args[2], lambda other: True,
                             **{**kwargs, "now": time.time()})

    def test_the_next_farm_stays_open_and_the_left_one_does_not(self):
        """Live, 2026-12-28: one recall at the farm and one while leaving
        another for it shut the farm; both records are read as stored."""
        record = {"maps": [FARM], "areas": ["r|Farm"], "kit_failures": [
            failure(FARM, cause="out-damaged"), failure(KEEP)]}
        self.assertFalse(self.hazardous(record, FARM))
        # A second real recall at the farm itself still shuts it.
        record["kit_failures"].append(failure(FARM, cause="out-damaged"))
        self.assertTrue(self.hazardous(record, FARM))
        # Two in the keep shut the keep, whichever farm was next.
        record["kit_failures"] = [failure(KEEP), failure(KEEP)]
        self.assertTrue(self.hazardous(record, KEEP))
        self.assertFalse(self.hazardous(record, FARM))
        # On the only way there, they still count for the farm.
        self.graph = graph((HOME, ROAD), (ROAD, PASS), (PASS, FARM))
        record["kit_failures"] = [failure(PASS), failure(PASS)]
        self.assertTrue(self.hazardous(record, FARM))

    def test_a_failure_elsewhere_keeps_the_level_and_never_pauses(self):
        review = types.SimpleNamespace(
            time=1000.0, cause="route", kind="emergency-recall", map=KEEP,
            peak_individuals=1, summary=lambda: {})
        with patch.object(si, "remedies", return_value=()):
            record, pause = si.learn({}, review, now=1000.0, elsewhere=True)
            self.assertEqual((record["level"], pause), (0, False))
            self.assertEqual(len(record["kit_failures"]), 1)
            record, _ = si.learn({}, review, now=1000.0)
            self.assertEqual(record["level"], 1)
            top = {"level": si.MAX_LEVEL, "updated_at": 1000.0,
                   "failures": [1000.0] * si.PAUSE_FAILURES}
            _, pause = si.learn(top, review, now=1000.0, elsewhere=True)
            self.assertFalse(pause)
            _, pause = si.learn(top, review, now=1000.0)
            self.assertTrue(pause)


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
        with patch.object(autoplay, "_start_next", return_value=False):
            for _ in range(2):
                asyncio.run(autoplay.tick(her))
                self.assertIsNone(autoplay.child)
            self.assertEqual(len(holds), 2)
            self.assertEqual(sum(record["action"] == "awaiting-farm-ratings"
                                 for record in her.decision_history), 1)
            asyncio.run(autoplay.tick(her))
        self.assertEqual(autoplay.phase, "adaptive-farming")


if __name__ == "__main__":
    unittest.main()
