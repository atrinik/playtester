"""Tests for the sharded test runner's packing (no game content needed)."""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import io
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import run_tests_parallel as runner


class PackTests(unittest.TestCase):
    IDS = [f"suite.Case{n // 7}.test_{n}" for n in range(200)]
    WEIGHTS = {"suite.Case0.test_3": 48.0, "suite.Case5.test_40": 27.0,
               "suite.Case9.test_66": 16.0, "suite.Case20.test_140": 9.5,
               "suite.Case28.test_199": 3.0}

    def test_every_test_lands_in_exactly_one_bin(self):
        for bins in (1, 3, 16, 250):
            packed = runner.pack(self.IDS, self.WEIGHTS, bins)
            self.assertEqual(len(packed), bins)
            self.assertEqual(sorted(i for b in packed for i in b), list(range(len(self.IDS))))

    def test_shards_cover_the_suite_whatever_each_runner_has_for_workers(self):
        shards = 4
        seen = []
        for shard, workers in zip(range(shards), (4, 2, 8, 1)):
            mine = runner.plan(self.IDS, self.WEIGHTS, shard, shards, workers)
            self.assertLessEqual(len(mine), workers)
            for b in mine:
                self.assertEqual(b, sorted(b))
                seen.extend(b)
        self.assertEqual(sorted(seen), list(range(len(self.IDS))))
        # A shard's members do not change with its worker count.
        for workers in (1, 3, 16):
            self.assertEqual(
                sorted(i for b in runner.plan(self.IDS, self.WEIGHTS, 1, shards, workers) for i in b),
                runner.pack(self.IDS, self.WEIGHTS, shards)[1])

    def test_packing_is_deterministic_and_keeps_original_order(self):
        first = runner.pack(self.IDS, self.WEIGHTS, 16)
        self.assertEqual(first, runner.pack(list(self.IDS), dict(self.WEIGHTS), 16))
        for b in first:
            self.assertEqual(b, sorted(b))

    def test_heavy_tests_are_spread_and_balanced(self):
        packed = runner.pack(self.IDS, self.WEIGHTS, 4)

        def load(b):
            return sum(self.WEIGHTS.get(self.IDS[i], runner.DEFAULT_WEIGHT) for i in b)

        heavy = {self.IDS.index(name) for name, seconds in self.WEIGHTS.items() if seconds > 10}
        self.assertTrue(all(len(heavy.intersection(b)) <= 1 for b in packed))
        # The heaviest test alone sets the floor: nothing is stacked on it
        # while the other bins can take the rest.
        heaviest = next(b for b in packed if self.IDS.index("suite.Case0.test_3") in b)
        self.assertEqual(load(heaviest), 48.0)
        self.assertEqual(max(load(b) for b in packed), 48.0)

    def test_unknown_and_stale_weights_change_balance_not_coverage(self):
        stale = {"suite.Gone.test_removed": 99.0}
        packed = runner.pack(self.IDS, stale, 5)
        self.assertEqual(sorted(i for b in packed for i in b), list(range(len(self.IDS))))


class ShardArgumentTests(unittest.TestCase):
    def test_valid_shards(self):
        self.assertEqual(runner.parse_shard("0/1"), (0, 1))
        self.assertEqual(runner.parse_shard("3/4"), (3, 4))

    def test_invalid_shards(self):
        for text in ("4/4", "-1/4", "0/0", "1", "a/b", ""):
            with self.subTest(text=text), self.assertRaises(argparse.ArgumentTypeError):
                runner.parse_shard(text)


class WorkerTests(unittest.TestCase):
    def test_a_worker_runs_and_times_its_tests(self):
        """Python 3.12's own ``durations`` once left every worker with none."""
        class Case(unittest.TestCase):
            def test_one(self):
                pass

        read_fd, write_fd = os.pipe()
        runner.run_worker([Case("test_one")], write_fd, 0)
        with os.fdopen(read_fd) as pipe:
            report = json.load(pipe)
        self.assertEqual((report["ran"], report["ok"]), (1, True))
        self.assertEqual(len(report["durations"]), 1)


class LocalRunTests(unittest.TestCase):
    def test_workers_are_capped_only_outside_ci(self):
        for actions, cpus, expected in (("", 28, runner.LOCAL_WORKERS), ("", 2, 2), ("true", 28, 28)):
            with self.subTest(actions=actions, cpus=cpus), \
                    mock.patch.dict(os.environ, {"GITHUB_ACTIONS": actions}), \
                    mock.patch.object(os, "cpu_count", return_value=cpus):
                self.assertEqual(runner.default_workers(), expected)

    def test_a_second_run_waits_for_the_first(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cache" / "run.lock"
            entered = threading.Event()

            def second():
                with runner.one_run_at_a_time(path):
                    entered.set()

            thread = threading.Thread(target=second)
            with contextlib.redirect_stdout(io.StringIO()) as output:
                with runner.one_run_at_a_time(path):
                    thread.start()
                    deadline = time.monotonic() + 30
                    while "never delete" not in output.getvalue() and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertFalse(entered.is_set())
                thread.join(30)
            self.assertTrue(entered.is_set())
            self.assertIn(f"waiting for another test run to finish (started by pid {os.getpid()} in",
                          output.getvalue())

    def test_a_surviving_worker_keeps_the_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "run.lock"
            read_fd, write_fd = os.pipe()
            with runner.one_run_at_a_time(path):
                pid = os.fork()
                if pid == 0:
                    os.close(write_fd)
                    os.read(read_fd, 1)
                    os._exit(0)
            os.close(read_fd)
            with open(path) as probe:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                os.close(write_fd)
                os.waitpid(pid, 0)
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)


class DurationsFileTests(unittest.TestCase):
    def test_recorded_durations_are_positive_seconds(self):
        durations = json.loads(runner.DURATIONS.read_text())
        self.assertTrue(durations)
        for name, seconds in durations.items():
            self.assertTrue(name.startswith("atrinik_bot.test_"), name)
            self.assertIsInstance(seconds, (int, float))
            self.assertGreater(seconds, 0)

    def test_the_default_file_is_the_one_ci_reads(self):
        self.assertEqual(runner.DURATIONS,
                         Path(__file__).resolve().parent.parent / "test-durations.json")


if __name__ == "__main__":
    unittest.main()
