"""Planning off the event loop, and a watchdog for when the loop stalls
anyway (docs/ROUTING.md 1.12).

Her connection, safety, healing, combat and chat all run on one asyncio
event loop. A planner that searches the whole world on that loop holds all
of them: live, ranking the 23 temple priests took about 45 s, the QUIC
connection went idle and the server dropped her, and every reconnect
started the same ranking again until she starved.

So expensive planning runs here, on one worker thread:

- ``submit`` hands a planner to the single worker and returns its
  ``concurrent.futures.Future`` at once. A tick polls ``done()`` and
  carries on with safety and combat until it is. An essential or critical
  trip's own route runs first (``PRIORITY_URGENT``), inside a ranking under
  way too (``serve_urgent``), then survival rankings (``PRIORITY_FOOD``,
  ``PRIORITY_HEAL``); ``unstick`` replaces a worker stuck in one job.
- The worker never reads live state. ``PlanningClient`` is her client as
  it stood when the plan was asked for: a copy of her game state, with
  attribute writes kept on the copy and ``record_action`` calls kept for
  the loop to replay (``replay_actions``).
- The worker never touches the graph caches the loop uses: on the worker
  a NavigateTask plans on ``WorldGraph.planner_view()``, which shares the
  immutable map data and has caches of its own. Each worker generation
  has its own view, so one thread ever uses a view.

navigation.BackgroundPlans runs route rankings this way.

``LoopWatchdog`` measures how late the loop wakes up and records each
stall over ``STALL_SECONDS`` (``event-loop-stall``), so any planner still
on the loop shows up on the dashboard. Each record says where the loop was
held (``StallSampler``: the loop thread's sampled Python stack) and how
long garbage collection ran in it, so a stall names its code.

``share_interpreter`` keeps the loop's waits for a computing worker short.

``freeze_startup_heap`` takes the world data built at startup out of the
garbage collector's full passes (gc.freeze), which otherwise walk every
one of its objects each time.
"""

from __future__ import annotations

import asyncio
import collections
import concurrent.futures
import copy
import dataclasses
import gc
import inspect
import itertools
import logging
import math
import os
import queue
import signal
import sys
import threading
import time
from collections.abc import Callable
from typing import Any

from .alerts import LOOP_STALL_ACTION as STALL_ACTION

log = logging.getLogger(__name__)


# Queue priorities: an essential or critical trip's own route first (it also
# runs between the searches of a job under way, serve_urgent), then survival
# rankings (food, then heals), then the rest.
PRIORITY_URGENT = -1
PRIORITY_FOOD = 0
PRIORITY_HEAL = 1
PRIORITY_OTHER = 2

# Jobs for whichever worker is current, in priority, then submission, order.
_jobs: queue.PriorityQueue = queue.PriorityQueue()
_order = itertools.count()
# The futures of the jobs submitted and not yet finished, queued or
# running (busy): added on submit, removed when a job ends or is skipped as
# cancelled, or when its worker is abandoned (unstick).
_outstanding: set[concurrent.futures.Future] = set()
_outstanding_lock = threading.Lock()


def _settle(future: concurrent.futures.Future) -> None:
    with _outstanding_lock:
        _outstanding.discard(future)


# Signals the process receives from outside: a worker thread never takes
# one. A process-directed signal goes to any thread that does not block it,
# so with a worker alive, a SIGTERM the main thread holds blocked (the
# feedback filer's cleanup, pthread_sigmask) was taken by the worker
# instead and handled early. Faults raised by the thread itself stay
# unblocked.
_FAULTS = {"SIGSEGV", "SIGBUS", "SIGFPE", "SIGILL", "SIGABRT", "SIGTRAP", "SIGSYS"}


def _block_signals() -> None:
    """Block every signal but the faults on the calling (worker) thread:
    they are the main thread's to take."""
    if not hasattr(signal, "pthread_sigmask"):
        return
    signal.pthread_sigmask(signal.SIG_BLOCK, {
        number for number in signal.valid_signals()
        if getattr(number, "name", "") not in _FAULTS})


class _Worker:
    """One daemon thread that runs submitted planners, best priority first.

    A daemon, unlike ThreadPoolExecutor's workers, never holds up the
    process's exit behind a long plan. A worker that is replaced
    (``replace``) finishes, or never finishes, the job it holds and then
    ends; its ``generation`` keeps its graph view apart from its
    successor's (WorldGraph.planner_view)."""

    def __init__(self, generation: int):
        self.generation = generation
        # The job it runs, and since when (time.monotonic()).
        self.future: concurrent.futures.Future | None = None
        self.started_at = 0.0
        # The jobs waiting under it while it serves an urgent one.
        self.suspended: list[concurrent.futures.Future] = []
        self._thread = threading.Thread(
            target=self._run, name=f"sera-planner-{generation}", daemon=True)

    def start(self) -> "_Worker":
        """Start its thread, once it is the current worker."""
        self._thread.start()
        return self

    @property
    def thread(self) -> threading.Thread:
        return self._thread

    def submit(self, fn: Callable[..., Any], /, *args: Any,
               priority: int = PRIORITY_OTHER, brief: bool = False,
               **kwargs: Any) -> concurrent.futures.Future:
        future: concurrent.futures.Future = concurrent.futures.Future()
        if not brief:
            with _outstanding_lock:
                _outstanding.add(future)
        _jobs.put((priority, next(_order), (future, fn, args, kwargs)))
        return future

    def _run(self) -> None:
        _block_signals()
        _local.generation = self.generation
        _local.worker = self
        while _worker is self:
            item = _jobs.get()
            if _worker is not self:
                # Replaced while it waited: the job is its successor's.
                _jobs.put(item)
                return
            self._execute(*item[2])

    def _execute(self, future: concurrent.futures.Future, fn: Callable[..., Any],
                 args: tuple, kwargs: dict) -> None:
        if not future.set_running_or_notify_cancel():
            _settle(future)
            return
        # Its start first: status() reads the future, then the start.
        self.started_at = time.monotonic()
        self.future = future
        try:
            result = fn(*args, **kwargs)
        except BaseException as exc:  # handed to whoever polls it
            future.set_exception(exc)
        else:
            future.set_result(result)
        finally:
            self.future = None
            _settle(future)

    def serve_urgent(self) -> None:
        """Run the urgent jobs queued now, inside the job under way."""
        outer, started = self.future, self.started_at
        if outer is None or self.suspended:
            # An urgent job is never interrupted by another.
            return
        while _worker is self:
            try:
                item = _jobs.get_nowait()
            except queue.Empty:
                return
            if item[0] != PRIORITY_URGENT:
                # It keeps its place: its order number goes back with it.
                _jobs.put(item)
                return
            began = time.monotonic()
            self.suspended.append(outer)
            try:
                self._execute(*item[2])
            finally:
                # The time it took is not the outer job's (unstick).
                started += time.monotonic() - began
                self.started_at = started
                self.future = outer
                self.suspended.pop()


_worker: _Worker | None = None
_generation = 0
# Each worker thread's generation (worker_generation).
_local = threading.local()
_worker_lock = threading.Lock()


def worker() -> _Worker:
    """The planner worker, started on first use."""
    global _worker, _generation
    with _worker_lock:
        if _worker is None or not _worker.thread.is_alive():
            # None yet, or this is a forked child, which has no threads.
            _generation += 1
            _worker = _Worker(_generation)
            _worker.start()
        return _worker


def unstick(limit: float) -> str:
    """Abandon the worker when its job has run longer than ``limit``
    seconds, and start a fresh one, which plans on graph views of its own;
    a note of what was abandoned, or "". The abandoned daemon thread may
    finish its job or hang: either way it then ends, and its result is
    never read (its plan's owner gives it up, planner-timeout). Jobs still
    queued go to the fresh worker."""
    global _worker, _generation
    with _worker_lock:
        current = _worker
        if (current is None or current.future is None or
                time.monotonic() - current.started_at <= limit):
            return ""
        _generation += 1
        _worker = _Worker(_generation)
        _worker.start()
        # Its job's result is never read: it no longer makes the planner
        # busy.
        for future in (current.future, *current.suspended):
            if future is not None:
                _settle(future)
    note = (f"planner worker {current.generation} ran one job for more than "
            f"{limit:.0f} s; worker {_generation} started")
    log.warning("%s", note)
    return note


def generation() -> int:
    """The current worker's generation (its graph views' key)."""
    return worker().generation


def worker_generation() -> int | None:
    """The generation of the worker running this code, or None off any
    worker (on the loop)."""
    return getattr(_local, "generation", None)


def on_worker() -> bool:
    """Whether this code runs on a planner worker."""
    return worker_generation() is not None


def serve_urgent() -> None:
    """Called by a job on the worker between two of its searches, when it
    reads no graph cache: run the urgent jobs (PRIORITY_URGENT) queued now,
    then carry on. So an essential or critical trip's route waits for at
    most one search of a ranking that takes most of a minute, never for the
    whole ranking, and never has to be planned on the event loop. Nothing
    off the worker, or on one that was replaced."""
    current = getattr(_local, "worker", None)
    if current is not None:
        current.serve_urgent()


def busy() -> bool:
    """Whether a job is running or queued: a dropped (cancelled) job still
    queued does not count. A job counts from its submission until it ends,
    with no gap while the worker takes it from the queue. A ``brief`` job
    (submit) never counts."""
    with _outstanding_lock:
        return any(not future.cancelled() for future in _outstanding)


def status() -> dict[str, Any]:
    """The dashboard's read of the planner worker, with no side effect
    (it never starts one): its generation, whether it is alive, how long
    its job has run, the jobs queued (cancelled ones still queued
    included) and the outstanding ones (busy)."""
    current = _worker
    running = None
    # The future before its start (_Worker._run sets the start first), so
    # a new job never shows the last one's start.
    job = current.future if current is not None else None
    if job is not None:
        running = round(max(0.0, time.monotonic() - current.started_at), 1)
    with _outstanding_lock:
        outstanding = sum(1 for future in _outstanding if not future.cancelled())
    return {"generation": current.generation if current is not None else 0,
            "alive": bool(current is not None and current.thread.is_alive()),
            "running_seconds": running, "queued": _jobs.qsize(),
            "outstanding": outstanding, "busy": outstanding > 0}


def submit(fn: Callable[..., Any], /, *args: Any,
           priority: int = PRIORITY_OTHER, brief: bool = False,
           **kwargs: Any) -> concurrent.futures.Future:
    """Run ``fn(*args, **kwargs)`` on the planner worker. A ``brief`` job,
    about a second at most (a route-death reach search), does not make the
    worker ``busy``."""
    return worker().submit(fn, *args, priority=priority, brief=brief, **kwargs)


class Answers:
    """Answers to small questions about a graph, worked out on the planner
    worker as ``fn(graph's planner view, *args)`` and kept per arguments."""

    LIMIT = 256
    # A job this old is given up, and the worker replaced if one job has
    # held it as long (unstick).
    MAX_PENDING_SECONDS = 300.0

    def __init__(self, graph: Any):
        self.graph = graph
        self._jobs: dict[tuple, tuple[concurrent.futures.Future, float]] = {}

    def ask(self, fn: Callable[..., Any], *args: Any) -> tuple[bool, Any]:
        """(answered, the answer). A search that failed answers None once
        and is asked again the next time."""
        key = (fn, *args)
        if key not in self._jobs:
            if len(self._jobs) >= self.LIMIT:
                self._jobs.clear()
            # Made here, warm for the worker (navigation._BackgroundPlan).
            self.graph.planner_view()
            self._jobs[key] = (submit(self._answer, fn, self.graph, args),
                               time.monotonic())
        job, asked_at = self._jobs[key]
        if not job.done():
            if time.monotonic() - asked_at <= self.MAX_PENDING_SECONDS:
                return False, None
            why = unstick(self.MAX_PENDING_SECONDS) or "no answer in time"
            job.cancel()
        elif job.cancelled():
            why = "cancelled"
        elif job.exception() is not None:
            why = repr(job.exception())
        else:
            return True, job.result()
        log.warning("planner question %s failed: %s", fn.__name__, why)
        del self._jobs[key]
        return True, None

    @staticmethod
    def _answer(fn: Callable[..., Any], graph: Any, args: tuple) -> Any:
        return fn(graph.planner_view(worker_generation()), *args)


def _copy_container(value: Any) -> Any:
    if isinstance(value, dict):
        copied = copy.copy(value)  # keeps a defaultdict's factory
        for key, inner in value.items():
            if isinstance(inner, (dict, list, set)):
                copied[key] = copy.copy(inner)
        return copied
    if isinstance(value, (list, set)):
        return copy.copy(value)
    return value


def snapshot_state(state: Any) -> Any:
    """A copy of her game state that the loop's packet handlers can no
    longer change: every container field copied (one level deep inside a
    dict), the map state likewise, and each item with its own ``extra``.
    Immutable values are shared."""
    if not dataclasses.is_dataclass(state):
        return copy.deepcopy(state)
    copied = copy.copy(state)
    for field in dataclasses.fields(state):
        value = getattr(state, field.name)
        if field.name == "items" and isinstance(value, dict):
            value = {tag: dataclasses.replace(item, extra=dict(item.extra))
                     if dataclasses.is_dataclass(item) and
                     isinstance(getattr(item, "extra", None), dict)
                     else copy.copy(item)
                     for tag, item in value.items()}
        elif dataclasses.is_dataclass(value) and not isinstance(value, type):
            inner = copy.copy(value)
            for inner_field in dataclasses.fields(value):
                setattr(inner, inner_field.name,
                        _copy_container(getattr(value, inner_field.name)))
            value = inner
        else:
            value = _copy_container(value)
        setattr(copied, field.name, value)
    return copied


class PlanningClient:
    """Her client as it stood when a plan was asked for, for a planner
    thread (module doc).

    ``state`` is a snapshot (``snapshot_state``), and so are her decision
    and action histories. Any other attribute is read from her client; one the planner sets stays on this copy (the
    planners' own caches, such as the learned route model's). Recorded
    actions are kept in ``actions`` for ``replay_actions`` on the loop.
    """

    # Her client's histories the planners read (deaths, recent decisions):
    # copied too, as the loop appends to them.
    HISTORIES = ("decision_history", "action_history")

    def __init__(self, client: Any):
        object.__setattr__(self, "_source", client)
        object.__setattr__(self, "state", snapshot_state(client.state))
        object.__setattr__(self, "actions", [])
        # Set when its plan is dropped: the plan's probes stop early.
        object.__setattr__(self, "cancelled", threading.Event())
        for name in self.HISTORIES:
            history = getattr(client, name, None)
            if isinstance(history, list):
                object.__setattr__(self, name, list(history))

    def __getattr__(self, name: str) -> Any:
        return getattr(object.__getattribute__(self, "_source"), name)

    def record_action(self, action: str, detail: str = "", **_: Any) -> None:
        self.actions.append((action, detail))

    def replay_actions(self, client: Any) -> None:
        """Record the planner's actions on her real client (on the loop)."""
        recorder = getattr(client, "record_action", None)
        actions, self.actions[:] = list(self.actions), []
        if recorder is None:
            return
        for action, detail in actions:
            recorder(action, detail)


# The package's own source files: a sampled stack names these frames.
_PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))


def stack_summary(frame: Any, depth: int = 6) -> tuple[str, ...]:
    """``frame``'s stack as ``file:line function`` entries, innermost
    first: the innermost frame wherever it is (the standard library call a
    stall sits in), then up to ``depth`` frames of this package's own
    code, which say whose call it was."""
    out: list[str] = []
    own = 0
    first = True
    while frame is not None and own < depth:
        code = frame.f_code
        path = os.path.abspath(code.co_filename)
        mine = os.path.dirname(path) == _PACKAGE_DIR
        if first or mine:
            out.append(f"{os.path.basename(path)}:{frame.f_lineno} {code.co_name}")
            own += mine
        first = False
        frame = frame.f_back
    return tuple(out)


class StallSampler:
    """Where the loop's thread was while the loop was late (LoopWatchdog).

    A daemon thread wakes every ``period`` seconds. While the loop is more
    than ``late`` seconds past its ``beat`` (when it should have woken) it
    samples the loop thread's
    Python stack (sys._current_frames) and counts each distinct stack, and
    the innermost frames of the other threads (the planner worker can hold
    the interpreter lock too). The loop's next beat takes the episode's
    counts (``take``). It reads frames only, never her state; while the
    loop keeps up a wake is one subtraction.

    A Python thread cannot run while another holds the interpreter lock in
    one long C call (a json.dumps, a full garbage collection): it samples
    as soon as the call returns, still inside the caller that made it.
    Garbage collection is timed apart (LoopWatchdog._on_gc).
    """

    PERIOD_SECONDS = 0.1
    LATE_SECONDS = 0.25
    # Deep enough to reach the task that asked: a trip's plan is about 14
    # frames from grid_search to _replan. Live, six never left the search.
    DEPTH = 24

    def __init__(self, *, late: float = LATE_SECONDS,
                 period: float = PERIOD_SECONDS,
                 clock: Callable[[], float] = time.monotonic):
        self.late = late
        self.period = period
        self.clock = clock
        self.beat = clock()
        self.loop_thread: int | None = None
        self._lock = threading.Lock()
        self._loop_stacks: collections.Counter = collections.Counter()
        # Per other thread (by name), its sampled innermost frames.
        self._others: dict[str, collections.Counter] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self, loop_thread: int) -> None:
        """Sample ``loop_thread`` from now on (one daemon thread)."""
        self.loop_thread = loop_thread
        self.beat = self.clock()
        self._stop.clear()
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(
                target=self._run, name="sera-stall-sampler", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        _block_signals()
        while not self._stop.wait(self.period):
            if self.clock() - self.beat > self.late:
                try:
                    self.sample()
                except Exception:  # a diagnostic never ends itself
                    log.debug("stall sample failed", exc_info=True)

    def sample(self) -> None:
        """Count where the loop thread (and each other thread) is now."""
        frames = sys._current_frames()
        frame = frames.get(self.loop_thread)
        stack = stack_summary(frame, self.DEPTH) if frame is not None else ()
        me = threading.get_ident()
        names = thread_names()
        others = [(str(names.get(ident, ident)), " < ".join(stack_summary(other, 2)))
                  for ident, other in frames.items()
                  if ident not in (self.loop_thread, me)]
        with self._lock:
            if stack:
                self._loop_stacks[stack] += 1
            for name, where in others:
                self._others.setdefault(name, collections.Counter())[where] += 1

    # Other threads named in a report: the planner workers first.
    OTHER_THREADS = 4

    def take(self) -> tuple[tuple[str, ...], int, int, list[str]]:
        """The episode since the last take: the loop thread's most sampled
        stack, its sample count, all loop samples, and each other thread's
        most sampled frames ("name: frames", the planner workers first, at
        most OTHER_THREADS); the counts start over."""
        with self._lock:
            stacks, self._loop_stacks = self._loop_stacks, collections.Counter()
            others, self._others = self._others, {}
        threads = sorted(others.items(), key=lambda item: (
            not item[0].startswith("sera-planner"), item[0]))
        reported = [f"{name}: {counter.most_common(1)[0][0]}"
                    for name, counter in threads[:self.OTHER_THREADS]]
        if not stacks:
            return (), 0, 0, reported
        stack, hits = stacks.most_common(1)[0]
        return stack, hits, sum(stacks.values()), reported


def thread_names() -> dict[int, str]:
    return {thread.ident: thread.name for thread in threading.enumerate()
            if thread.ident is not None}


# How long a thread that wants the interpreter waits before the running one
# must hand it over, in seconds (Python's own default is 0.005).
SWITCH_INTERVAL = 0.0005


def share_interpreter() -> None:
    """Let the event loop take the interpreter back quickly while the worker
    computes. Every file, socket or SQLite call on the loop lets go of it,
    and then waits a whole switch interval for the worker to return it: at
    the default 5 ms, reading 400 rows took 285 ms beside a busy worker
    against 0.1 ms alone. Live (atrinik/playtester issue 220) most stalls
    were such waits, whatever code the loop happened to be in. At this
    value the same read takes 23 ms and the worker is no slower."""
    sys.setswitchinterval(SWITCH_INTERVAL)


def freeze_startup_heap() -> int:
    """Take what startup built (her world graph, the authored-text and gear
    indexes: millions of objects that live as long as the process) out of
    the garbage collector's passes, and answer how many objects that is.

    A full collection walks every tracked object: about 0.6 s of each
    full pass in CT 130 (Python 3.13) for this heap alone, about every two
    minutes while she farms (docs/ROUTING.md 1.12). Frozen objects are
    never walked or collected; they are never garbage anyway. A collection
    first, so no startup garbage is frozen with them."""
    gc.collect()
    gc.freeze()
    return gc.get_freeze_count()


class LoopWatchdog:
    """Measure how late the event loop wakes up (module doc).

    Every ``interval`` seconds it sleeps and measures the overshoot. Above
    ``threshold`` it logs a warning and records ``event-loop-stall`` with
    the lag and what runs as the loop resumes (``describe``: the stalled
    code has returned by then, but a tick's task is usually the same),
    which the dashboard turns into an alert (alerts.loop_stall_text). The
    record adds where the loop thread was held (``sampler``, a
    StallSampler; ``blocked in``, innermost first) and the garbage
    collection time in the stall (``gc``). A suspended process reads as a
    stall too. The worst lag seen is kept in ``worst`` and the last in
    ``last``.
    """

    INTERVAL_SECONDS = 0.5
    STALL_SECONDS = 1.0
    # A ledger save never holds the loop it is reporting on for long.
    SAVE_TIMEOUT = 0.2
    # Garbage collection shorter than this is not worth a mention.
    GC_REPORT_SECONDS = 0.1
    DETAIL_LIMIT = 1600

    def __init__(self, client: Any = None, *,
                 describe: Callable[[], str] | None = None,
                 interval: float = INTERVAL_SECONDS,
                 threshold: float = STALL_SECONDS,
                 clock: Callable[[], float] = time.monotonic,
                 sampler: StallSampler | None = None):
        self.client = client
        self.describe = describe
        self.interval = interval
        self.threshold = threshold
        self.clock = clock
        self.sampler = sampler if sampler is not None else StallSampler(clock=clock)
        self.stalls = 0
        self.last = 0.0
        self.worst = 0.0
        # (seconds of finished collections, start of the running one or
        # None): _on_gc is its only writer, one assignment at a time.
        self._gc_state: tuple[float, float | None] = (0.0, None)
        # gc_elapsed() at the last wake: a stall's collection time is the
        # difference.
        self._gc_seen = 0.0

    def _on_gc(self, phase: str, info: dict) -> None:
        """gc.callbacks: time each collection, whichever thread runs it."""
        total, started = self._gc_state
        now = time.perf_counter()
        if phase == "start":
            self._gc_state = (total, now)
        elif started is not None:
            self._gc_state = (total + now - started, None)

    def gc_elapsed(self) -> float:
        """Seconds spent collecting so far, a running collection included:
        the loop can wake before the collecting thread's stop callback."""
        total, started = self._gc_state
        return total + (time.perf_counter() - started if started is not None else 0.0)

    def observe(self, lag: float) -> bool:
        """Account one measured lag; True when it was a stall."""
        self.last = lag
        self.worst = max(self.worst, lag)
        elapsed = self.gc_elapsed()
        gc_seconds, self._gc_seen = max(0.0, elapsed - self._gc_seen), elapsed
        stack, hits, samples, others = self.sampler.take()
        if lag <= self.threshold:
            return False
        self.stalls += 1
        running = ""
        if self.describe is not None:
            try:
                running = self.describe()
            except Exception:  # a report never ends the watchdog
                running = ""
        detail = f"{lag:.1f}s late" + (f" in {running}" if running else "")
        causes = []
        # The collection time first: the cap shortens the stack, not it.
        if gc_seconds >= self.GC_REPORT_SECONDS:
            causes.append(f"gc {gc_seconds:.1f}s")
        if stack:
            causes.append(f"blocked in {' < '.join(stack)} ({hits}/{samples} samples)")
        if causes:
            detail = (detail + "; " + "; ".join(causes))[:self.DETAIL_LIMIT]
        log.warning("event loop stalled: %s", detail)
        if others:
            log.warning("event loop stall: other threads: %s", " | ".join(others))
        recorder = getattr(self.client, "record_action", None)
        if recorder is not None:
            try:
                parameters = inspect.signature(recorder).parameters.values()
            except (TypeError, ValueError):
                parameters = ()
            timed = any(parameter.name == "save_timeout" or
                        parameter.kind is parameter.VAR_KEYWORD
                        for parameter in parameters)
            options = {"save_timeout": self.SAVE_TIMEOUT} if timed else {}
            try:
                recorder(STALL_ACTION, detail, **options)
            except Exception:
                log.exception("event loop stall not recorded")
        return True

    def status(self) -> dict[str, Any]:
        """The dashboard's read: the last and worst lag, the stalls
        counted since start, and the interval and threshold."""
        return {"last": round(self.last, 3), "worst": round(self.worst, 3),
                "stalls": self.stalls, "interval": self.interval,
                "threshold": self.threshold}

    async def run(self) -> None:
        self.sampler.start(threading.get_ident())
        gc.callbacks.append(self._on_gc)
        try:
            while True:
                started = self.clock()
                # When the loop should wake; the sampler samples past it.
                self.sampler.beat = started + self.interval
                await asyncio.sleep(self.interval)
                # Awake: recording the stall is not part of it.
                self.sampler.beat = math.inf
                self.observe(max(0.0, self.clock() - started - self.interval))
        finally:
            if self._on_gc in gc.callbacks:
                gc.callbacks.remove(self._on_gc)
            self.sampler.stop()
