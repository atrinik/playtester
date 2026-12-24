#!/usr/bin/env python3
"""Run one shard of atrinik_bot.test_bot across forked workers.

Building the world graph from the content bundle is costly, and
``built_graph()`` caches it only per process. Build it once, then fork:
workers inherit the graph copy-on-write.

A few dozen content-heavy tests take most of the suite's time, so splitting
it evenly by count leaves one worker running long after the rest. Instead,
every test gets a weight: its recorded duration in
``.github/test-durations.json``, or a small default for a test that is not
listed. The tests are packed, heaviest first, into ``N`` shards so that
every shard gets about the same total, and shard ``I``'s tests are packed the
same way into its workers. Each worker keeps the suite's original order, so
class fixtures run once per class in each worker. The shard packing depends
only on the test list and the durations file, never on a runner's CPU count,
so every shard computes the same one and the shards together run every test
exactly once.

The durations only steer the balance: a stale or missing entry makes a shard
slower, never skips or repeats a test. Refresh the file after the slow
tests change noticeably: run the whole suite (``--shard 0/1``, the default)
with ``--write-durations``, since a shard records only its own tests.

Outside CI the runs share one desktop, so they take turns: a run waits for a
lock in the user's cache directory, and by default starts at most
``LOCAL_WORKERS`` workers. Overlapping runs with one worker per CPU each once
used up a 48 GB machine. CI runners have a machine each and do neither.

Exits nonzero if any worker fails, exits abnormally or the shard ran fewer
tests than it was given.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import heapq
import io
import json
import os
import sys
import time
import unittest
from pathlib import Path

DURATIONS = Path(__file__).resolve().parent.parent / "test-durations.json"
# Weight of a test the durations file does not list. Unlisted tests are the
# fast ones: the file keeps every test at or above RECORD_THRESHOLD.
DEFAULT_WEIGHT = 0.05
RECORD_THRESHOLD = 0.5
SLOWEST_SHOWN = 10
# A worker's private memory grows as it touches the shared graph (about 0.8 GB each).
LOCAL_WORKERS = 8
# Not under the temporary directory: TMPDIR differs between sessions.
RUN_LOCK = Path.home() / ".cache" / "atrinik-playtester-tests.lock"


def in_ci() -> bool:
    return os.environ.get("GITHUB_ACTIONS") == "true"


def default_workers() -> int:
    cpus = os.cpu_count() or 1
    return cpus if in_ci() else min(LOCAL_WORKERS, cpus)


@contextlib.contextmanager
def one_run_at_a_time(path: Path):
    """Hold ``path``'s lock, waiting for any other run on this machine.

    Forked workers inherit the lock, so it stays held until the last of them
    exits, even when the run that started them is killed.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock.seek(0)
            print(f"waiting for another test run to finish (started by {lock.read().strip()}). "
                  f"Its workers hold the lock even if that process is gone: 'fuser {path}' "
                  f"lists them, and every waiting run too. Never delete the file", flush=True)
            started = time.monotonic()
            fcntl.flock(lock, fcntl.LOCK_EX)
            print(f"waited {time.monotonic() - started:.0f}s", flush=True)
        lock.truncate(0)
        lock.write(f"pid {os.getpid()} in {Path.cwd()}")
        lock.flush()
        yield


def flatten(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from flatten(item)
        else:
            yield item


def parse_shard(text: str) -> tuple[int, int]:
    index, _, total = text.partition("/")
    try:
        shard, shards = int(index), int(total)
    except ValueError:
        shard, shards = -1, 0
    if shards < 1 or not 0 <= shard < shards:
        raise argparse.ArgumentTypeError(f"shard must be I/N with 0 <= I < N, not {text!r}")
    return shard, shards


def pack(test_ids: list[str], weights: dict[str, float], bins: int) -> list[list[int]]:
    """Greedy longest-first packing of test indices into ``bins`` bins.

    Ties break on the original index, so the packing is deterministic for a
    given test list and weights. Each bin is returned in original order.
    """
    def weight(i: int) -> float:
        return float(weights.get(test_ids[i], DEFAULT_WEIGHT))

    order = sorted(range(len(test_ids)), key=lambda i: (-weight(i), i))
    heap = [(0.0, b) for b in range(bins)]
    packed: list[list[int]] = [[] for _ in range(bins)]
    for i in order:
        load, b = heapq.heappop(heap)
        packed[b].append(i)
        heapq.heappush(heap, (load + weight(i), b))
    return [sorted(b) for b in packed]


def plan(test_ids: list[str], weights: dict[str, float], shard: int, shards: int,
         workers: int) -> list[list[int]]:
    """Suite indices each of this shard's workers runs, empty workers left out.

    Shard membership comes from packing the whole suite into ``shards`` bins,
    so it never depends on ``workers``; only the split within the shard does.
    """
    shard_tests = pack(test_ids, weights, shards)[shard]
    return [[shard_tests[j] for j in b]
            for b in pack([test_ids[i] for i in shard_tests], weights, workers) if b]


class TimedResult(unittest.TextTestResult):
    # Not "durations": Python 3.12 has TextTestRunner set that name itself.
    timings: list[tuple[str, float]] = []

    def startTest(self, test):
        self._started = time.monotonic()
        super().startTest(test)

    def stopTest(self, test):
        super().stopTest(test)
        self.timings.append((test.id(), time.monotonic() - self._started))


def run_worker(tests, write_fd: int, index: int) -> None:
    stream = io.StringIO()
    TimedResult.timings = []
    started = time.monotonic()
    result = unittest.TextTestRunner(stream=stream, verbosity=1,
                                     resultclass=TimedResult).run(unittest.TestSuite(tests))
    report = {"index": index, "ran": result.testsRun, "output": stream.getvalue(),
              "ok": result.wasSuccessful(), "elapsed": time.monotonic() - started,
              "durations": TimedResult.timings}
    with os.fdopen(write_fd, "w") as pipe:
        json.dump(report, pipe)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--workers", type=int, default=default_workers(),
                        help="worker processes; default one per CPU in CI, "
                             f"at most {LOCAL_WORKERS} elsewhere")
    parser.add_argument("--shard", type=parse_shard, default=(0, 1), metavar="I/N",
                        help="run shard I of N (0-based); default 0/1, the whole suite")
    parser.add_argument("--durations", type=Path, default=DURATIONS,
                        help="recorded test durations used as packing weights")
    parser.add_argument("--write-durations", type=Path, metavar="FILE",
                        help="write this run's durations of tests taking at least "
                             f"{RECORD_THRESHOLD}s, to refresh --durations")
    args = parser.parse_args()
    with contextlib.nullcontext() if in_ci() else one_run_at_a_time(RUN_LOCK):
        return run(args)


def run(args: argparse.Namespace) -> int:
    shard, shards = args.shard
    workers = max(1, args.workers)

    weights: dict[str, float] = {}
    if args.durations.exists():
        weights = json.loads(args.durations.read_text())

    from atrinik_bot.compatibility import configure_cached_bundle, default_cache_root, load_lock
    configure_cached_bundle(default_cache_root(), load_lock())
    from atrinik_bot import test_bot

    started = time.monotonic()
    test_bot.built_graph()
    print(f"world graph built once in {time.monotonic() - started:.1f}s", flush=True)

    tests = list(flatten(unittest.defaultTestLoader.loadTestsFromName("atrinik_bot.test_bot")))
    ids = [test.id() for test in tests]
    if len(set(ids)) != len(ids):
        print("::error::duplicate test ids: the shards could not be told apart")
        return 1
    mine = plan(ids, weights, shard, shards, workers)
    expected = sum(len(b) for b in mine)
    planned = max((sum(float(weights.get(ids[i], DEFAULT_WEIGHT)) for i in b) for b in mine),
                  default=0.0)
    print(f"shard {shard}/{shards}: {expected} of {len(tests)} tests in {len(mine)} workers, "
          f"longest worker planned at {planned:.0f}s of recorded time", flush=True)

    children: dict[int, tuple[int, int]] = {}
    for index, indices in enumerate(mine):
        read_fd, write_fd = os.pipe()
        pid = os.fork()
        if pid == 0:
            os.close(read_fd)
            try:
                run_worker([tests[i] for i in indices], write_fd, index)
            finally:
                os._exit(0)
        os.close(write_fd)
        children[pid] = (index, read_fd)

    ran, ok = 0, True
    durations: list[tuple[str, float]] = []
    for pid, (index, read_fd) in children.items():
        with os.fdopen(read_fd) as pipe:
            payload = pipe.read()
        _, status = os.waitpid(pid, 0)
        if not payload or not os.WIFEXITED(status) or os.WEXITSTATUS(status) != 0:
            print(f"::error::test worker {index} exited abnormally (status {status})")
            ok = False
            continue
        report = json.loads(payload)
        ran += report["ran"]
        ok = ok and report["ok"]
        durations.extend((name, seconds) for name, seconds in report["durations"])
        print(f"--- worker {index}: {report['ran']} tests in {report['elapsed']:.1f}s, "
              f"{'OK' if report['ok'] else 'FAILED'}")
        if not report["ok"]:
            print(report["output"])

    durations.sort(key=lambda item: -item[1])
    print(f"slowest {min(SLOWEST_SHOWN, len(durations))} tests in this shard:")
    for name, seconds in durations[:SLOWEST_SHOWN]:
        print(f"  {seconds:6.1f}s  {name}")
    if args.write_durations:
        slow = {name: round(seconds, 2) for name, seconds in sorted(durations)
                if seconds >= RECORD_THRESHOLD}
        args.write_durations.write_text(json.dumps(slow, indent=1, sort_keys=True) + "\n")
        print(f"wrote {len(slow)} durations to {args.write_durations}")

    passed = ok and ran == expected
    print(f"Ran {ran} of {expected} tests (shard {shard}/{shards}) across {len(mine)} workers in "
          f"{time.monotonic() - started:.1f}s: {'OK' if passed else 'FAILED'}")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
