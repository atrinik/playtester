"""How her last half-day went: figures and findings, made by code.

docs/REVIEW.md, step 2. ``build`` turns the rows of her activity record
(activity.py) into one report: a pure function of the rows, no model.
``Reviewer`` writes one at 00:00 and 12:00 UTC, on its own thread.

**The owner reads it; she never does.** Nothing that decides what she does
may read a report, and no finding becomes a setting, a task or feedback
(AGENTS.md).
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections import defaultdict
from typing import Any, Callable, Iterable

log = logging.getLogger(__name__)

WINDOW_SECONDS = 12 * 3600.0
# After a boundary: a trip's row waits up to two and a half minutes for her
# coins, and the record writes once a minute.
SETTLE_SECONDS = 240.0
CHECK_SECONDS = 60.0
ERROR_REPORT_SECONDS = 3600.0
# How far before the window to look: the last sample (her XP then), the
# farm chosen and the models' counters.
SAMPLES_BEFORE = 15 * 60.0
EVENTS_BEFORE = 24 * 3600.0

# Under this much play there are no rates and no comparisons.
LEAST_PLAYED = 2 * 3600.0
LEAST_FARMING = 3600.0
VERSION_LEAST = 3 * 3600.0
# Where she spent less than this, a stall's absence says nothing.
LEAST_VISIT = 5 * 60.0

# Findings.
FINDINGS = 10
STALL_SCENE, STALL_TOTAL = 120.0, 600.0
ERRAND_SHARE = 0.25
EMPTY_TRIPS, EMPTY_SHARE = 3, 0.5
FARM_LEAST, FARM_WORTH = 1800.0, 0.5
# A farm seen for less has no rate: a minute's luck reads as millions.
FARM_RATE_LEAST = 600.0
REPEAT_DEATHS = 2
XP_DROP = 0.6
OFFLINE_SECONDS = 900.0
MODEL_REQUESTS, MODEL_FAILED = 10, 0.2
EVIDENCE = 10
ROWS = 20

# A farm's own time; the rest of what carries its name is around it.
ON_FARM = frozenset({"farm", "rest", "respawn-wait", "waiting"})
AROUND_FARM = frozenset({"town", "travel", "errand"})

Row = dict[str, Any]


def place_name(graph: Any, path: str) -> str:
    """A map's name, else the end of its path in words; what is no path
    (most farms) is a name already."""
    if not path.startswith("/"):
        return path
    node = (getattr(graph, "nodes", None) or {}).get(path)
    name = " ".join(str(getattr(node, "name", "") or "").split())
    return name or path.rstrip("/").rpartition("/")[2].replace("_", " ")


def maps(report: Row) -> set[str]:
    """The maps its findings name."""
    return {str(finding["figures"]["map"]) for part in ("findings", "better")
            for finding in report.get(part) or () if (finding.get("figures") or {}).get("map")}


def _minutes(seconds: float) -> float:
    return round(seconds / 60.0, 1)


def _hours(seconds: float) -> float:
    return round(seconds / 3600.0, 2)


def _rate(xp: int, seconds: float) -> int | None:
    return round(xp * 3600.0 / seconds) if seconds > 0 else None


def _gains(samples: list[Row]) -> list[tuple[Row, int]]:
    """Each sample with the XP gained in it: the rise since the sample
    before of the same run. A loss is a death's, told there; 0 is a figure
    not known yet, just after a login."""
    found, last = [], None
    for row in samples:
        gain = (max(0, row["exp"] - last["exp"])
                if last is not None and last["run"] == row["run"] and last["exp"] else 0)
        found.append((row, gain))
        last = row
    return found


def _union(spans: Iterable[tuple[float, float]]) -> float:
    total, end = 0.0, float("-inf")
    for start, stop in sorted(spans):
        total += max(0.0, stop - max(start, end))
        end = max(end, stop)
    return total


def _farms(gained: list[tuple[Row, int]], events: list[Row], rates: bool) -> list[Row]:
    found: dict[str, Row] = {}
    names = {row["subject"] for row, _ in gained if row["activity"] in ("farm", "respawn-wait")}
    # One she chose and never reached has errands too.
    names.update(event["data"].get("farm") for event in events if event["kind"] == "farm-choice")
    for row, gain in gained:
        around = row["activity"] in AROUND_FARM
        if row["subject"] not in names or not (around or row["activity"] in ON_FARM):
            continue
        farm = found.setdefault(row["subject"], {
            "farm": row["subject"], "on": 0.0, "around": 0.0, "xp": 0, "xp_around": 0})
        farm["around" if around else "on"] += row["seconds"]
        farm["xp_around" if around else "xp"] += gain
    for farm in found.values():
        enough = rates and farm["on"] >= FARM_RATE_LEAST
        farm["xp_hour"] = _rate(farm["xp"], farm["on"]) if enough else None
        farm["worth"] = (_rate(farm["xp"] + farm["xp_around"], farm["on"] + farm["around"])
                         if enough else None)
    return sorted(found.values(), key=lambda farm: -(farm["on"] + farm["around"]))


def _empty(trip: Row) -> bool:
    """Whether a trip did nothing: it failed, or made no stop and moved no
    money. What its kind does not count is not held against it."""
    if trip.get("result") == "failed":
        return True
    if trip.get("money") != 0:
        return False
    stops = trip.get("stops")
    return stops == 0 or (stops is None and trip.get("result") != "done")


def _trips(events: list[Row], since: float) -> list[Row]:
    """Her trips by kind: each counts where it ended, with its part of the
    window."""
    found: dict[str, Row] = {}
    for event in events:
        if event["kind"] != "trip":
            continue
        trip = event["data"]
        row = found.setdefault(str(trip.get("kind")), {
            "kind": str(trip.get("kind")), "count": 0, "seconds": 0.0, "empty": 0,
            "empty_seconds": 0.0, "money": 0, "evidence": [], "why": []})
        seconds, started = float(trip.get("seconds") or 0), trip.get("started") or since
        if started < since < event["at"]:
            seconds *= (event["at"] - since) / (event["at"] - started)
        row["count"] += 1
        row["seconds"] += seconds
        row["money"] += int(trip.get("money") or 0)
        if _empty(trip):
            row["empty"] += 1
            row["empty_seconds"] += seconds
            row["evidence"].append(event["id"])
            why = " ".join(filter(None, (str(trip.get("label") or ""), "·" if trip.get("why")
                                         else "", str(trip.get("why") or ""))))
            if why and why not in row["why"]:
                row["why"].append(why)
    return sorted(found.values(), key=lambda row: -row["seconds"])


def _scenes(scenes: list[Row], samples: list[Row], since: float, until: float) -> list[Row]:
    """Each stall with its part of the window. A repeated one has pauses
    between its times, so its seconds are fewer than its span."""
    last: dict[float, float] = {}
    for row in samples:
        last[row["run"]] = row["at"]
    found = []
    for scene in scenes:
        begun, seconds = scene["at"], float(scene["seconds"])
        ended = scene["ended"]
        # A repeated one that still runs: nobody wrote how long this time.
        least = ended is None and scene["count"] > 1
        if ended is None:
            # Still running, or its run crashed: it lasted while she was seen.
            ended = max(begun + seconds, last.get(scene["run"], 0.0))
            if scene["count"] == 1:
                seconds = ended - begun
        ended = max(ended, begun + seconds)
        start, stop = max(begun, since), min(ended, until)
        if stop <= start:
            continue
        span = ended - begun
        inside = min(stop - start, seconds * (stop - start) / span) if span > 0 else 0.0
        found.append({**{key: scene[key] for key in (
            "id", "rule", "map", "x", "y", "count", "reason", "activity", "subject")},
            "at": begun, "seconds": inside, "span": (start, stop), "least": least})
    return found


def _stalled(scenes: Iterable[Row]) -> float:
    """Time in any of these stalls, each group that overlaps by itself."""
    groups: list[list[Row]] = []
    end = 0.0
    for scene in sorted(scenes, key=lambda scene: scene["span"]):
        if not groups or scene["span"][0] >= end:
            groups.append([])
        groups[-1].append(scene)
        end = max(end, scene["span"][1])
    return sum(map(_together, groups))


def _together(scenes: list[Row]) -> float:
    """Time in stalls that overlap. Where the pauses of a repeated one lie
    is not known: it adds at most its seconds, and no more than the others
    leave free of its span."""
    paused = [scene for scene in scenes
              if scene["seconds"] < scene["span"][1] - scene["span"][0] - 1.0]
    spans = [scene["span"] for scene in scenes if scene not in paused]
    whole = _union(spans)
    return min(_union(scene["span"] for scene in scenes),
               whole + sum(min(scene["seconds"], _union([*spans, scene["span"]]) - whole)
                           for scene in paused))


def _part(scene: Row, begin: float, end: float) -> Row | None:
    """The part of a stall between two times."""
    start, stop = scene["span"]
    first, last = max(start, begin), min(stop, end)
    if last <= first:
        return None
    return {**scene, "span": (first, last),
            "seconds": scene["seconds"] * (last - first) / (stop - start)}


def _models(events: list[Row], since: float) -> list[Row]:
    """What each model user's counters rose by in the window. They start at
    zero with each run."""
    before: dict[tuple[float, str], Row] = {}
    after: dict[tuple[float, str], Row] = {}
    names: dict[str, str] = {}
    for event in events:
        if event["kind"] != "models":
            continue
        for user, counters in (event["data"].get("users") or {}).items():
            key = (event["run"], user)
            if event["at"] < since:
                before[key] = counters
                continue
            # A run older than the window whose earlier row is gone: its
            # first row here is the start.
            if key not in after and key not in before and event["run"] < since:
                before[key] = counters
            after[key] = counters
            names[user] = str(counters.get("model") or "")
    totals: dict[str, Row] = {}
    for (run, user), counters in after.items():
        base = before.get((run, user), {})
        row = totals.setdefault(user, {"user": user, "model": names[user]})
        for name in ("sent", "errors", "no_answer"):
            if name in counters:
                row[name] = row.get(name, 0) + max(0, counters[name] - base.get(name, 0))
    return sorted((row for row in totals.values()
                   if any(row.get(name) for name in ("sent", "errors", "no_answer"))),
                  key=lambda row: -row.get("sent", 0))


def _versions(gained: list[tuple[Row, int]], deaths: list[Row],
              scenes: list[Row]) -> list[Row]:
    """Her play under each version, when she was updated in the window; the
    change is told only with enough play on both sides."""
    parts: list[Row] = []
    for row, gain in gained:
        if not parts or parts[-1]["version"] != row["version"]:
            parts.append({"version": row["version"], "since": row["at"] - row["seconds"],
                          "played": 0.0, "xp": 0})
        part = parts[-1]
        part["until"] = row["at"]
        if row["activity"] != "stopped":
            part["played"] += row["seconds"]
            part["xp"] += gain
    if len(parts) < 2:
        return []
    found, last = [], None
    for part in parts:
        begin, end = part["since"], part["until"]
        stalled = _stalled(filter(None, (_part(scene, begin, end) for scene in scenes)))
        enough = part["played"] >= VERSION_LEAST
        row = {"version": part["version"], "since": begin, "until": end,
               "hours": _hours(part["played"]),
               "xp_hour": _rate(part["xp"], part["played"]) if enough else None,
               "deaths": sum(begin <= death["at"] <= end for death in deaths),
               "stall_minutes": _minutes(stalled), "change": None}
        if last is not None and row["xp_hour"] is not None and last["xp_hour"]:
            row["change"] = round(row["xp_hour"] / last["xp_hour"] - 1, 2)
        found.append(row)
        last = row
    return found


def _severity(minutes: float) -> str:
    return "high" if minutes >= 30 else "medium" if minutes >= 10 else "low"


def _finding(code: str, subject: str, seconds: float, figures: Row, *,
             scenes: Iterable[int] = (), events: Iterable[int] = (),
             least: str = "low") -> Row:
    order = ("low", "medium", "high")
    minutes = _minutes(seconds)
    return {"code": code, "subject": subject, "minutes": minutes,
            "severity": max(_severity(minutes), least, key=order.index), "figures": figures,
            "scenes": list(scenes)[:EVIDENCE], "events": list(events)[:EVIDENCE]}


def _held_back(events: list[Row], farm: str, other: str) -> bool:
    """Whether the newest choice of ``farm`` listed ``other`` as held back."""
    paths = {event["data"].get("path") for event in events
             if event["kind"] == "farm-choice" and event["data"].get("farm") == other}
    chosen = [event["data"] for event in events
              if event["kind"] == "farm-choice" and event["data"].get("farm") == farm]
    return bool(chosen) and any(
        what in paths or what == other for what, *_ in chosen[-1].get("held_back") or ())


def _causes(deaths: list[Row]) -> list[tuple[str, str, list[Row]]]:
    """Deaths that share a map, else a cause: (by, what, them)."""
    found, told = [], set()
    for by in ("map", "cause"):
        groups: dict[str, list[Row]] = defaultdict(list)
        for death in deaths:
            if death[by] not in ("", "unclassified"):
                groups[death[by]].append(death)
        for what, group in groups.items():
            ids = {death["id"] for death in group}
            if len(group) >= REPEAT_DEATHS and not ids <= told:
                told |= ids
                found.append((by, what, group))
    return found


def _find(report: Row, scenes: list[Row], deaths: list[Row], events: list[Row],
          previous: list[Row]) -> list[Row]:
    """Every rule of docs/REVIEW.md that holds."""
    found = []
    groups: dict[tuple[str, str], list[Row]] = defaultdict(list)
    for scene in scenes:
        groups[(scene["rule"], scene["map"])].append(scene)
    for (rule, path), group in groups.items():
        total = _stalled(group)
        longest = max(scene["seconds"] for scene in group)
        if longest >= STALL_SCENE or total >= STALL_TOTAL:
            group = sorted(group, key=lambda scene: -scene["seconds"])
            found.append(_finding("stall", f"{rule} {path}", total, {
                "rule": rule, "map": path, "times": sum(scene["count"] for scene in group),
                "longest_minutes": _minutes(longest), "doing": group[0]["activity"],
                "at_least": any(scene["least"] for scene in group)},
                scenes=(scene["id"] for scene in group)))
    if report["time"]["offline_minutes"] * 60 > OFFLINE_SECONDS:
        found.append(_finding("offline", "", report["time"]["offline_minutes"] * 60, {}))
    for row in report["trips"]:
        if row["count"] >= EMPTY_TRIPS and row["empty"] >= EMPTY_SHARE * row["count"]:
            found.append(_finding("empty-trips", row["kind"], row["empty_minutes"] * 60, {
                "kind": row["kind"], "trips": row["count"], "empty": row["empty"],
                "examples": row["why"][:3]}, events=row["evidence"]))
    for by, what, group in _causes(deaths):
        found.append(_finding("repeat-death", f"{by} {what}", sum(
            (death["minutes"] or 0) * 60 for death in group), {
                by: what, "deaths": len(group),
                "xp_lost": sum(death["xp_lost"] or 0 for death in group)},
            events=(death["id"] for death in group), least="medium"))
    for row in report["models"]:
        failed = min(row.get("sent", 0), row.get("errors", 0) + row.get("no_answer", 0))
        if row.get("sent", 0) >= MODEL_REQUESTS and failed > MODEL_FAILED * row["sent"]:
            found.append(_finding("model-errors", row["user"], 0.0, {
                "user": row["user"], "model": row["model"], "sent": row["sent"],
                "failed": failed}))
    if not report["rates"]:
        return found
    on = sum(farm["on_minutes"] for farm in report["farms"]) * 60
    around = sum(farm["around_minutes"] for farm in report["farms"]) * 60
    if on + around >= LEAST_FARMING and around > ERRAND_SHARE * (on + around):
        found.append(_finding("errand-share", "", around, {
            "share": round(around / (on + around), 2), "farming_hours": _hours(on + around)}))
    used = [farm for farm in report["farms"]
            if farm["worth"] is not None and
            (farm["on_minutes"] + farm["around_minutes"]) * 60 >= FARM_LEAST]
    for farm in used:
        better = [other for other in used if other is not farm and
                  farm["worth"] < FARM_WORTH * other["worth"] and
                  not _held_back(events, farm["farm"], other["farm"])]
        if better:
            best = max(better, key=lambda other: other["worth"])
            spent = (farm["on_minutes"] + farm["around_minutes"]) * 60
            found.append(_finding("poor-farm", farm["farm"], spent * (
                1 - farm["worth"] / best["worth"]), {
                    "farm": farm["farm"], "worth": farm["worth"], "better": best["farm"],
                    "better_worth": best["worth"], "spent_minutes": _minutes(spent)}))
    earlier = [row["xp"]["per_hour"] for row in previous]
    now = report["xp"]["per_hour"]
    if len(earlier) == 2 and all(earlier) and now <= XP_DROP * min(earlier):
        found.append(_finding("xp-drop", "", report["time"]["played_hours"] * 3600 * (
            1 - now / min(earlier)), {"per_hour": now, "before": min(earlier)}))
    return found


def _better(last: Row, found: list[Row], deaths: list[Row], report: Row,
            visited: dict[str, float]) -> list[Row]:
    """What became of the last report's findings: "still there", "gone", or
    "can't tell" when she was not there, or not for long enough."""
    now = {(finding["code"], finding["subject"]) for finding in found}
    farms = {farm["farm"]: farm for farm in report["farms"]}
    trips = {row["kind"]: row["count"] for row in report["trips"]}
    models = {row["user"]: row.get("sent", 0) for row in report["models"]}

    def told(finding: Row) -> bool:
        code, figures = finding["code"], finding["figures"]
        if code == "offline":
            return True
        if code == "stall":
            return visited.get(figures["map"], 0.0) >= LEAST_VISIT
        if code == "repeat-death":
            return (visited.get(figures["map"], 0.0) >= LEAST_VISIT if "map" in figures
                    else report["rates"])
        if code == "empty-trips":
            return trips.get(figures["kind"], 0) >= EMPTY_TRIPS
        if code == "model-errors":
            return models.get(figures["user"], 0) >= MODEL_REQUESTS
        if code == "poor-farm":
            return report["rates"] and all(
                name in farms and farms[name]["worth"] is not None and
                (farms[name]["on_minutes"] + farms[name]["around_minutes"]) * 60 >= FARM_LEAST
                for name in (figures["farm"], figures["better"]))
        if code == "errand-share":
            return report["rates"] and sum(
                farm["on_minutes"] + farm["around_minutes"]
                for farm in farms.values()) * 60 >= LEAST_FARMING
        return report["rates"]

    rows = []
    for finding in last["findings"]:
        there = (finding["code"], finding["subject"]) in now
        if finding["code"] == "xp-drop" and report["rates"]:
            # The low report is one of the two before now: ask against what
            # she made before it.
            there = report["xp"]["per_hour"] <= XP_DROP * finding["figures"]["before"]
        if finding["code"] == "repeat-death":
            # A cause whose deaths are all told by their map is no finding.
            by = "map" if "map" in finding["figures"] else "cause"
            there = sum(death[by] == finding["figures"][by]
                        for death in deaths) >= REPEAT_DEATHS
        rows.append({"code": finding["code"], "subject": finding["subject"],
                     "minutes": finding["minutes"], "figures": finding["figures"],
                     "now": "still there" if there else "gone" if told(finding) else "can't tell"})
    return rows


def build(samples: list[Row], events: list[Row], scenes: list[Row], since: float,
          until: float, previous: list[Row] = (), begun: float | None = None) -> Row:
    """The report on ``since`` to ``until``. The rows are her activity
    record's, oldest first, and may begin earlier (SAMPLES_BEFORE,
    EVENTS_BEFORE); ``previous`` are the reports before this one, newest
    first; ``begun`` is when her record began, if within the window. A
    sample is told by its end."""
    previous = list(previous)[:2]
    start = max(since, begun or since)
    gained = [(row, gain) for row, gain in _gains(samples) if since < row["at"] <= until]
    context = [event for event in events if event["at"] < until]
    inside = [event for event in context if event["at"] >= since]
    recorded = sum(row["seconds"] for row, _ in gained)
    stopped = sum(row["seconds"] for row, _ in gained if row["activity"] == "stopped")
    played = recorded - stopped
    rates = played >= LEAST_PLAYED
    doing: dict[str, float] = defaultdict(float)
    visited: dict[str, float] = defaultdict(float)
    for row, _ in gained:
        doing[row["activity"]] += row["seconds"]
        if row["activity"] != "stopped":
            visited[row["map"]] += row["seconds"]
    xp = sum(gain for _, gain in gained)
    per_hour = _rate(xp, played) if rates else None
    stalls = _scenes(scenes, [row for row, _ in gained], since, until)
    deaths = []
    for event in inside:
        if event["kind"] == "death":
            data = event["data"]
            before, after = data.get("exp_before"), data.get("exp_after")
            lost = None if before is None or after is None else max(0, before - after)
            deaths.append({
                "id": event["id"], "at": event["at"], "map": str(data.get("map") or ""),
                "cause": str(data.get("cause") or ""), "activity": data.get("activity"),
                "xp_lost": lost,
                # The play it takes to win that back.
                "minutes": round(lost * 60 / per_hour, 1) if lost is not None and per_hour
                else None})
    recalls = [{"id": event["id"], "at": event["at"],
                "map": str(event["data"].get("map") or ""),
                "raised_margins": bool(event["data"].get("raised_margins"))}
               for event in inside if event["kind"] == "recall"]
    by_rule: dict[str, list[Row]] = defaultdict(list)
    for scene in stalls:
        by_rule[scene["rule"]].append(scene)
    report: Row = {
        "since": since, "until": until, "from": start, "rates": rates,
        "time": {
            "played_hours": _hours(played), "stopped_minutes": _minutes(stopped),
            # Off, disconnected, or held: the record has no rows then.
            "offline_minutes": _minutes(max(0.0, until - start - recorded)),
            "activities": [{"activity": name, "minutes": _minutes(seconds),
                            "share": round(seconds / played, 3) if played else 0.0}
                           for name, seconds in sorted(doing.items(), key=lambda row: -row[1])
                           if name != "stopped"]},
        "xp": {"gained": xp, "per_hour": per_hour,
               "lost": sum(death["xp_lost"] or 0 for death in deaths)},
        "farms": [{"farm": farm["farm"], "on_minutes": _minutes(farm["on"]),
                   "around_minutes": _minutes(farm["around"]),
                   "xp": farm["xp"] + farm["xp_around"], "xp_hour": farm["xp_hour"],
                   "worth": farm["worth"]}
                  for farm in _farms(gained, context, rates)][:ROWS],
        "trips": [{**{key: row[key] for key in ("kind", "count", "empty", "money")},
                   "minutes": _minutes(row["seconds"]),
                   "empty_minutes": _minutes(row["empty_seconds"]),
                   "evidence": row["evidence"][-EVIDENCE:], "why": row["why"][-5:]}
                  for row in _trips(inside, since)],
        "deaths": deaths[-ROWS:],
        "recalls": recalls[-ROWS:],
        # The newest are listed above; this is how many there were.
        "totals": {"deaths": len(deaths), "recalls": len(recalls)},
        "stalls": {"minutes": _minutes(_stalled(stalls)),
                   "at_least": any(scene["least"] for scene in stalls), "rules": [
            {"rule": rule, "count": sum(scene["count"] for scene in group),
             "minutes": _minutes(_stalled(group))}
            for rule, group in sorted(by_rule.items())]},
        "models": _models(context, since),
        "versions": _versions(gained, deaths, stalls),
        "previous": [{"since": row["since"], "until": row["until"],
                      "played_hours": row["time"]["played_hours"],
                      "per_hour": row["xp"]["per_hour"],
                      "stall_minutes": row["stalls"]["minutes"],
                      "deaths": row["totals"]["deaths"],
                      "offline_minutes": row["time"]["offline_minutes"]} for row in previous]}
    found = _find(report, stalls, deaths, context, previous)
    found.sort(key=lambda finding: (-finding["minutes"], finding["code"], finding["subject"]))
    report["better"] = _better(previous[0], found, deaths, report, visited) if previous else []
    report["more_findings"] = max(0, len(found) - FINDINGS)
    report["findings"] = [{"id": f"f{number}", **finding}
                          for number, finding in enumerate(found[:FINDINGS], 1)]
    return report


class Reviewer:
    """Writes the report due (the module docstring). It only reads her
    record, and never on the loop."""

    def __init__(self, store: Callable[[], Any], character: Callable[[], str],
                 clock: Callable[[], float] = time.time, explainer: Any = None):
        self.store, self.character, self.clock = store, character, clock
        # The large model's words on a report (review_text.Explainer).
        self.explainer = explainer
        self.written = self.failures = 0
        self._told = float("-inf")
        self._done: tuple[str, float] | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="sera-review", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def status(self) -> dict[str, Any]:
        """Its model's counters, or off (activity.MODEL_USERS)."""
        return self.explainer.status() if self.explainer is not None else {"active": False}

    def explain(self) -> bool:
        """Ask for the words of the newest report, while it is the latest."""
        character = self.character()
        if self.explainer is None or not character:
            return False
        return self.explainer.step(self.store(), character, oldest=self._due())

    def _due(self) -> float:
        """When the latest report due ended."""
        return (self.clock() - SETTLE_SECONDS) // WINDOW_SECONDS * WINDOW_SECONDS

    def _run(self) -> None:
        while not self._stop.wait(CHECK_SECONDS):
            try:
                self.step()
                self.explain()
            except Exception as error:
                # Tried again in a minute: a locked database, mostly.
                self.failures += 1
                if time.monotonic() - self._told >= ERROR_REPORT_SECONDS:
                    self._told = time.monotonic()
                    log.warning("her review was not written (retrying): %s", error,
                                exc_info=not isinstance(error, sqlite3.OperationalError))

    def step(self) -> bool:
        """Write the latest report due, if it is missing. After a time off
        only the latest one, not each one missed."""
        character = self.character()
        until = self._due()
        if not character or self._done == (character, until):
            return False
        store, since = self.store(), until - WINDOW_SECONDS
        previous = store.reviews(character, limit=2)
        begun = store.activity_begun(character)
        if (previous and previous[0]["until"] >= until) or begun is None or begun >= until:
            self._done = (character, until)
            return False
        report = build(
            store.activity_rows(character, since=since - SAMPLES_BEFORE, until=until + 0.01),
            store.activity_rows(character, "activity_events", since=since - EVENTS_BEFORE,
                                until=until),
            store.activity_rows(character, "stall_scenes", since=since, until=until,
                                data=False),
            # With a report before this one, the record is not new: its old
            # rows were pruned.
            since, until, previous, None if previous else begun)
        store.save_review(character, since, until, self.clock(), report)
        self._done = (character, until)
        self.written += 1
        return True
