"""Transactional file-backed memory scoped to one server and character."""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from .facts import HYPOTHESIS_CONFIDENCE, HYPOTHESIS_PREFIX, VERSION as FACTS_VERSION
from .feedback import STRICT_LEGACY_PREFIX, issue_sha, newer as version_newer, relevant_version

log = logging.getLogger(__name__)

# Chat lines are kept this long, pruned now and then while appending.
CHAT_RETENTION_SECONDS = 365 * 24 * 3600
CHAT_PRUNE_EVERY = 500
CHAT_TEXT_LIMIT = 1000
# And at most this many lines per server and account, newest kept.
CHAT_ROW_LIMIT = 300_000

# Her decision record (docs/LEARNING_AND_FEEDBACK.md 3.1): one row each, kept
# this long and at most about this many, pruned every DECISION_PRUNE_EVERY
# rows. The newest 2,000 are also in her own ledger (kind ``decisions``),
# which her rules read.
DECISION_RETENTION_SECONDS = 30 * 24 * 3600
DECISION_ROW_LIMIT = 2_000_000
DECISION_PRUNE_EVERY = 500
DECISION_READ_LIMIT = 2_000
DECISION_TEXT_LIMIT = 1000

# Her activity record (docs/REVIEW.md, activity.py): samples, events and
# stall scenes, each kept this long and at most this many a character. Only
# the record's own thread writes them; nothing that plays reads them.
ACTIVITY_LIMITS = {"activity": (7 * 24 * 3600.0, 40_000),
                   "activity_events": (30 * 24 * 3600.0, 20_000),
                   "stall_scenes": (30 * 24 * 3600.0, 100)}
# Rows pruned from each table in one write at most, so none holds the
# database for long.
ACTIVITY_PRUNE_ROWS = 500
ACTIVITY_READ_LIMIT = 50_000
# Her reviews (review.py): the newest kept, about two months.
REVIEW_ROWS = 120
# Her diary (diary.py): over a year of about five entries a day.
DIARY_ROWS = 2000
# Her thoughts (thoughts.py): some weeks of them.
THOUGHT_ROWS = 1000

# Observations (docs/LEARNING_AND_FEEDBACK.md 4.2): at most this many rows a
# character, the least recently seen unreferenced ones evicted first,
# checked every OBSERVATION_PRUNE_EVERY new rows.
OBSERVATION_ROW_LIMIT = 50_000
OBSERVATION_PRUNE_EVERY = 100
OBSERVATION_TEXT_LIMIT = 4000
# The longest an observation waits for a locked database (seconds): a
# reading is best effort and never stalls a tick.
OBSERVATION_SAVE_TIMEOUT = 0.25
# Tables and columns that keep an observation from eviction, where they
# exist (the facts and locks of later phases).
OBSERVATION_REFERENCES = (("facts", "observation_id"),
                          ("locks", "hint_observation_id"))
# Facts (4.2, phase F2): at most this many a character, the least recently
# updated candidates evicted first, then confirmed ones.
FACT_ROW_LIMIT = 20_000
# The most rows one read for the dashboard's Mind graph gives: more than
# her world knowledge (knowledge.CAPS) and leads can hold.
KNOWLEDGE_READ_LIMIT = 10_000
# Locks and trials (lock_trials.py, 4.2): one lock row an object met, the
# least recently seen dropped over the cap; trial steps, oldest dropped.
LOCK_ROW_LIMIT = 20_000
LOCK_SAVE_TIMEOUT = 0.25
LOCK_STATES = frozenset({"unknown", "refused", "opened", "toggled", "suspected-unopenable",
                         "forbidden", "trapped"})
LOCK_COLUMNS = ("source_key", "kind", "first_seen", "last_seen", "hint_observation_id", "hint",
                "state", "opened_with", "attempts", "refusals", "last_attempt",
                "hypotheses_json", "clarity")
INTERACTION_ROW_LIMIT = 20_000
INTERACTION_PRUNE_EVERY = 100
INTERACTION_COLUMNS = ("id", "at", "map", "x", "y", "source_key", "action",
                       "preconditions_json", "resolved_targets_json", "outcome",
                       "effects_json", "observation_ids")
FACT_PRUNE_EVERY = 100
FACT_SAVE_TIMEOUT = OBSERVATION_SAVE_TIMEOUT
# Fights by terrain (4.2 and 4.7, phase F10, terrain.py): at most this many
# rows a character, the oldest evicted first, checked every
# FIGHT_PRUNE_EVERY new rows. A row is best effort: it waits at most
# FIGHT_SAVE_TIMEOUT for a locked database and is otherwise dropped.
FIGHT_ROW_LIMIT = 20_000
FIGHT_PRUNE_EVERY = 100
FIGHT_SAVE_TIMEOUT = OBSERVATION_SAVE_TIMEOUT
FIGHT_COLUMNS = ("id", "started", "ended", "map", "x", "y", "cell", "feature",
                 "reach", "peak_attackers", "ranged_attackers", "ranged_covered",
                 "hostiles_in_view", "players_in_view", "kills", "damage_taken",
                 "seconds", "outcome")
# The owner's fights she watched (4.14, phase W1, owner_watch.py): at most
# this many rows a character and none older than the retention, checked
# every OWNER_OBSERVATION_PRUNE_EVERY new rows; best effort like fights.
OWNER_OBSERVATION_ROW_LIMIT = 5_000
OWNER_OBSERVATION_RETENTION_SECONDS = 90 * 24 * 3600
# The dashboard chat with Sera (sera_chat.py) and her owner guidance
# (guidance.py): rows kept per character.
SERA_TURN_LIMIT = 5_000
SERA_TEXT_LIMIT = 8_000
# A turn's data (tools, proposals, outcomes) past this is cut to a marker;
# the oldest conversations past SERA_SESSION_LIMIT go with their turns.
SERA_DATA_LIMIT = 8_000
SERA_SESSION_LIMIT = 200
GUIDANCE_ROW_LIMIT = 500
OWNER_OBSERVATION_PRUNE_EVERY = 50
OWNER_OBSERVATION_SAVE_TIMEOUT = OBSERVATION_SAVE_TIMEOUT
OWNER_OBSERVATION_COLUMNS = (
    "id", "started", "ended", "map", "x", "y", "cell", "feature", "reach",
    "kinds_json", "peak_adjacent", "hits_dealt", "damage_dealt", "hits_taken",
    "damage_taken", "ranged_hits", "stepped_after_ranged", "hp_before", "hp_low",
    "hp_after", "gap_seconds", "kills", "owner_died", "seconds")
# Model-made choices (choices.py, 4.15): at most this many rows a
# character, the oldest dropped, checked every CHOICE_PRUNE_EVERY rows.
# Written only by the choices thread.
CHOICE_ROW_LIMIT = 5_000
CHOICE_PRUNE_EVERY = 100
CHOICE_SAVE_TIMEOUT = 2.0
CHOICE_COLUMNS = ("id", "at", "kind", "key", "options_json", "rules_pick", "model_pick",
                  "pick", "source", "reason", "did", "latency", "cause", "overridden",
                  "override_id")
# Route events (docs/ROUTING.md 4.4, route_events.py): the longest a write
# waits for a locked database (seconds).
ROUTE_EVENT_SAVE_TIMEOUT = 0.25
FACT_COLUMNS = ("id", "kind", "subject", "value", "confidence", "status",
                "observation_id", "parser", "detail", "inputs", "created_at",
                "updated_at", "expires_at")
# The feedback queue (4.10, phase F5, feedback.py): drafts are capped, the
# lowest-occurrence, least recently seen drafts dropped first; other
# statuses are kept. Each draft remembers its newest occurrence keys.
FEEDBACK_DRAFT_LIMIT = 500
FEEDBACK_OCCURRENCE_KEYS = 200
FEEDBACK_SAVE_TIMEOUT = OBSERVATION_SAVE_TIMEOUT
FEEDBACK_COLUMNS = ("id", "fingerprint", "repo", "kind", "subject", "target", "title",
                    "body_md", "labels_json", "issue_type", "evidence_json", "status",
                    "occurrences", "days", "first_seen", "last_seen", "decided_at",
                    "decided_via", "issue_url", "error", "withheld", "updated_at",
                    "screened_at", "remote_candidates_json", "edited", "file_anyway",
                    "synced_at", "synced_updated_at", "synced_version", "issue_body_sha",
                    "previous_issue_url", "fixed_version", "recur_since")
# The columns automatic filing added (owner decision, 2026-12-11): the CLI's
# writes and the filer need them.
FEEDBACK_SYNC_COLUMNS = ("synced_at", "synced_updated_at", "synced_version",
                         "issue_body_sha", "previous_issue_url", "fixed_version",
                         "recur_since")
# The filer's append-only audit (4.10.6, phase F6, feedback_filer.py): one row
# a request it made to GitHub. Never a key, a JWT or a token.
FEEDBACK_FILING_COLUMNS = ("id", "item_id", "at", "request", "repo", "http_status",
                           "issue_url", "error", "retry_at")
# Automatic filing (owner decision, 2026-12-11). An item's text is rendered
# again on each occurrence in these statuses (a new issue, not edited by the
# owner); the running bot queues screened items in ``FEEDBACK_QUEUE_STATUSES``
# for the filer, a failed one only a day after its last attempt; the filer
# keeps the issues of ``FEEDBACK_SYNC_STATUSES`` up to date.
FEEDBACK_RENDER_STATUSES = ("draft", "approved", "needs-review", "failed", "filed",
                            "filed-unlabelled")
FEEDBACK_QUEUE_STATUSES = ("draft", "needs-review", "failed")
FEEDBACK_SYNC_STATUSES = ("filed", "filed-unlabelled")
# Items never filed that the filer has not claimed: what withdraw_feedback
# may move to ``withdrawn``, a status nothing files, queues or renders.
FEEDBACK_UNFILED_STATUSES = ("draft", "approved", "needs-review", "failed")
FEEDBACK_WITHDRAWN = "withdrawn"
FEEDBACK_RETRY_SECONDS = 86400.0
# An issue's body is updated at most once a day, and only with text the
# running bot screened in the last 15 minutes.
FEEDBACK_SYNC_SECONDS = 86400.0
FEEDBACK_SYNC_SCREEN_SECONDS = 900.0
# Distinct UTC dates kept per item for its day count.
FEEDBACK_DATES = 1000


# A route_shadow row's detail, at most this long: trimmed field by field,
# never cut mid-text, so it stays valid JSON.
SHADOW_DETAIL_LIMIT = 8000


def _shadow_detail(entry: dict[str, Any]) -> str:
    def dump(value: Any) -> str:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)

    text = dump(entry)
    if len(text) <= SHADOW_DETAIL_LIMIT:
        return text
    trimmed = dict(entry)
    for side in ("live", "shadow"):
        if isinstance(trimmed.get(side), dict):
            trimmed[side] = {**trimmed[side], "maps": list(trimmed[side].get("maps") or [])[:5]}
    for key in ("reason", "why"):
        if isinstance(trimmed.get(key), str):
            trimmed[key] = trimmed[key][:200]
    if isinstance(trimmed.get("paused"), dict):
        trimmed["paused"] = dict(list(trimmed["paused"].items())[:3])
    text = dump(trimmed)
    if len(text) <= SHADOW_DETAIL_LIMIT:
        return text
    core = ("at", "kind", "trip", "result", "outcome", "source", "destination", "care",
            "budget")
    return dump({**{key: trimmed[key] for key in core if key in trimmed},
                 "trimmed": True})


def _add_column(db: sqlite3.Connection, table: str, definition: str) -> None:
    """Add a column unless it exists (race-free: the duplicate is ignored)."""
    try:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {definition}")
    except sqlite3.OperationalError as error:
        if "duplicate column name" not in str(error):
            raise


class BotMemory:
    """Small SQLite key/value store for durable autonomous decisions."""

    def __init__(self, path: Path, *, server: str, account: str):
        self.path = path
        self.server = server.casefold().strip()
        self.account = account.casefold().strip()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
            db.execute(
                """CREATE TABLE IF NOT EXISTS memory (
                       server TEXT NOT NULL,
                       account TEXT NOT NULL,
                       character TEXT NOT NULL,
                       kind TEXT NOT NULL,
                       value_json TEXT NOT NULL,
                       updated_at REAL NOT NULL,
                       PRIMARY KEY (server, account, character, kind)
                   )""")
            db.execute(
                """CREATE TABLE IF NOT EXISTS metadata (
                       key TEXT PRIMARY KEY,
                       value TEXT NOT NULL
                   )""")
            # ``at`` is a decision's first time, ``last_at`` its last repeat's.
            db.execute(
                """CREATE TABLE IF NOT EXISTS decision_log (
                       id INTEGER PRIMARY KEY AUTOINCREMENT,
                       server TEXT NOT NULL,
                       account TEXT NOT NULL,
                       character TEXT NOT NULL,
                       at REAL NOT NULL,
                       last_at REAL NOT NULL,
                       action TEXT NOT NULL,
                       detail TEXT NOT NULL,
                       task TEXT NOT NULL,
                       map TEXT NOT NULL,
                       x INTEGER,
                       y INTEGER,
                       count INTEGER NOT NULL,
                       exp INTEGER,
                       hp INTEGER
                   )""")
            db.execute(
                """CREATE INDEX IF NOT EXISTS decision_log_by_character
                   ON decision_log (server, account, character, at)""")
            # What she does over time (activity.py). ``at`` is a row's end.
            db.execute(
                """CREATE TABLE IF NOT EXISTS activity (
                       id INTEGER PRIMARY KEY,
                       server TEXT NOT NULL,
                       account TEXT NOT NULL,
                       character TEXT NOT NULL,
                       at REAL NOT NULL,
                       seconds REAL NOT NULL,
                       run REAL NOT NULL,
                       version TEXT NOT NULL,
                       activity TEXT NOT NULL,
                       subject TEXT NOT NULL,
                       map TEXT NOT NULL,
                       x INTEGER, y INTEGER,
                       exp INTEGER, level INTEGER, hp INTEGER, sp INTEGER,
                       moved INTEGER NOT NULL,
                       squares INTEGER NOT NULL,
                       actions_json TEXT NOT NULL
                   )""")
            db.execute(
                """CREATE TABLE IF NOT EXISTS activity_events (
                       id INTEGER PRIMARY KEY,
                       server TEXT NOT NULL,
                       account TEXT NOT NULL,
                       character TEXT NOT NULL,
                       at REAL NOT NULL,
                       kind TEXT NOT NULL,
                       run REAL NOT NULL,
                       version TEXT NOT NULL,
                       data_json TEXT NOT NULL
                   )""")
            # ``at`` is when a stall began, ``ended`` NULL while it lasts (or
            # after a crash); repeats soon after add to count and seconds.
            db.execute(
                """CREATE TABLE IF NOT EXISTS stall_scenes (
                       id INTEGER PRIMARY KEY,
                       server TEXT NOT NULL,
                       account TEXT NOT NULL,
                       character TEXT NOT NULL,
                       key TEXT NOT NULL,
                       at REAL NOT NULL,
                       ended REAL,
                       rule TEXT NOT NULL,
                       map TEXT NOT NULL,
                       x INTEGER, y INTEGER,
                       run REAL NOT NULL,
                       version TEXT NOT NULL,
                       activity TEXT NOT NULL,
                       subject TEXT NOT NULL,
                       seconds REAL NOT NULL,
                       count INTEGER NOT NULL,
                       reason TEXT NOT NULL,
                       data_json TEXT NOT NULL
                   )""")
            for table in ACTIVITY_LIMITS:
                db.execute(f"""CREATE INDEX IF NOT EXISTS {table}_by_time
                               ON {table} (server, account, character, at)""")
            db.execute(
                """CREATE TABLE IF NOT EXISTS reviews (
                       id INTEGER PRIMARY KEY,
                       server TEXT NOT NULL,
                       account TEXT NOT NULL,
                       character TEXT NOT NULL,
                       since REAL NOT NULL,
                       until REAL NOT NULL,
                       written REAL NOT NULL,
                       report_json TEXT NOT NULL,
                       UNIQUE (server, account, character, until)
                   )""")
            # Player chat she saw and her replies, one row each, so a talk
            # can be reviewed weeks later (the decision log keeps hours).
            db.execute(
                """CREATE TABLE IF NOT EXISTS chat_log (
                       server TEXT NOT NULL,
                       account TEXT NOT NULL,
                       character TEXT NOT NULL,
                       at REAL NOT NULL,
                       channel INTEGER NOT NULL,
                       direction TEXT NOT NULL,
                       sender TEXT NOT NULL,
                       text TEXT NOT NULL
                   )""")
            db.execute(
                """CREATE INDEX IF NOT EXISTS chat_log_by_character
                   ON chat_log (server, account, character, at)""")
            # Pruning works per account, newest first.
            db.execute(
                """CREATE INDEX IF NOT EXISTS chat_log_by_account
                   ON chat_log (server, account, at)""")
            # What she read or was told, attributed where possible: only
            # her own observations, never other players' text (observations.py).
            db.execute(
                """CREATE TABLE IF NOT EXISTS observations (
                       id INTEGER PRIMARY KEY,
                       server TEXT NOT NULL,
                       account TEXT NOT NULL,
                       character TEXT NOT NULL,
                       first_at REAL NOT NULL,
                       last_at REAL NOT NULL,
                       seen INTEGER NOT NULL DEFAULT 1,
                       map TEXT, x INTEGER, y INTEGER,
                       source_kind TEXT NOT NULL,
                       source_key TEXT NOT NULL,
                       source_name TEXT,
                       attribution TEXT NOT NULL,
                       authored INTEGER NOT NULL,
                       text_hash TEXT NOT NULL,
                       text TEXT NOT NULL,
                       color TEXT,
                       msg_type INTEGER
                   )""")
            db.execute(
                """CREATE UNIQUE INDEX IF NOT EXISTS observations_dedup
                   ON observations (server, account, character, source_key, text_hash)""")
            db.execute(
                """CREATE INDEX IF NOT EXISTS observations_by_age
                   ON observations (server, account, character, last_at)""")
            # Facts extracted from her observations (facts.py): candidates
            # until an outcome confirms them. One row per (kind, subject,
            # value); a repeat refreshes it.
            db.execute(
                """CREATE TABLE IF NOT EXISTS facts (
                       id INTEGER PRIMARY KEY,
                       server TEXT NOT NULL,
                       account TEXT NOT NULL,
                       character TEXT NOT NULL,
                       kind TEXT NOT NULL,
                       subject TEXT NOT NULL,
                       value TEXT NOT NULL,
                       confidence REAL NOT NULL,
                       status TEXT NOT NULL,
                       observation_id INTEGER,
                       parser TEXT NOT NULL,
                       detail TEXT NOT NULL DEFAULT '',
                       inputs TEXT NOT NULL DEFAULT '',
                       created_at REAL NOT NULL,
                       updated_at REAL NOT NULL,
                       expires_at REAL
                   )""")
            db.execute(
                """CREATE UNIQUE INDEX IF NOT EXISTS facts_dedup
                   ON facts (server, account, character, kind, subject, value)""")
            db.execute(
                """CREATE INDEX IF NOT EXISTS facts_by_age
                   ON facts (server, account, character, updated_at)""")
            db.execute(
                """CREATE INDEX IF NOT EXISTS facts_by_observation
                   ON facts (observation_id)""")
            # Columns added after a table first shipped. Another process may
            # add one at the same moment: an existing column is no error.
            # facts_version is the parser set that last read an observation
            # (facts.VERSION): a repeat is read again only after it changes.
            _add_column(db, "facts", "inputs TEXT NOT NULL DEFAULT ''")
            _add_column(db, "observations", "facts_version TEXT")
            # interpreted_by is the interpreter tag ("llm/<model>/<prompt
            # version>", interpreter.py) that last answered for a reading:
            # each is sent at most once per model and prompt version.
            _add_column(db, "observations", "interpreted_by TEXT")
            # A hypothesis read from NPC talk cites the knowledge row it came
            # from (observations hold no dialogue).
            _add_column(db, "facts", "knowledge_id INTEGER")
            # One row a fight (terrain.py): where she stood, how many hit
            # her at once and how it ended. Counts only: no attacker's or
            # other player's name.
            db.execute(
                """CREATE TABLE IF NOT EXISTS fight_positions (
                       id INTEGER PRIMARY KEY,
                       server TEXT NOT NULL,
                       account TEXT NOT NULL,
                       character TEXT NOT NULL,
                       started REAL NOT NULL,
                       ended REAL NOT NULL,
                       map TEXT NOT NULL,
                       x INTEGER, y INTEGER,
                       cell TEXT NOT NULL,
                       feature TEXT NOT NULL,
                       reach INTEGER,
                       peak_attackers INTEGER NOT NULL,
                       ranged_attackers INTEGER NOT NULL,
                       ranged_covered INTEGER NOT NULL DEFAULT 0,
                       hostiles_in_view INTEGER NOT NULL DEFAULT 0,
                       players_in_view INTEGER NOT NULL DEFAULT 0,
                       kills INTEGER NOT NULL DEFAULT 0,
                       damage_taken INTEGER NOT NULL,
                       seconds REAL NOT NULL,
                       outcome TEXT NOT NULL
                   )""")
            db.execute(
                """CREATE INDEX IF NOT EXISTS fight_positions_by_age
                   ON fight_positions (server, account, character, ended)""")
            # The operator character's engagements she watched
            # (owner_watch.py): counts and authored monster kinds only; the
            # character column is hers, and no player's name is stored.
            db.execute(
                """CREATE TABLE IF NOT EXISTS owner_observations (
                       id INTEGER PRIMARY KEY,
                       server TEXT NOT NULL,
                       account TEXT NOT NULL,
                       character TEXT NOT NULL,
                       started REAL NOT NULL,
                       ended REAL NOT NULL,
                       map TEXT NOT NULL,
                       x INTEGER, y INTEGER,
                       cell TEXT NOT NULL,
                       feature TEXT NOT NULL,
                       reach INTEGER,
                       kinds_json TEXT NOT NULL DEFAULT '[]',
                       peak_adjacent INTEGER NOT NULL,
                       hits_dealt INTEGER NOT NULL,
                       damage_dealt INTEGER NOT NULL,
                       hits_taken INTEGER NOT NULL,
                       damage_taken INTEGER NOT NULL,
                       ranged_hits INTEGER NOT NULL,
                       stepped_after_ranged INTEGER NOT NULL,
                       hp_before INTEGER, hp_low INTEGER, hp_after INTEGER,
                       gap_seconds REAL,
                       kills INTEGER NOT NULL,
                       owner_died INTEGER NOT NULL DEFAULT 0,
                       seconds REAL NOT NULL
                   )""")
            db.execute(
                """CREATE INDEX IF NOT EXISTS owner_observations_by_age
                   ON owner_observations (server, account, character, ended)""")
            # The owner's route and map blocks (docs/ROUTING.md 4.7): each a
            # transit wall until ``until`` (wall clock), set and removed only
            # from the loopback dashboard (route_blocks.py).
            db.execute(
                """CREATE TABLE IF NOT EXISTS route_blocks (
                       server TEXT NOT NULL,
                       account TEXT NOT NULL,
                       character TEXT NOT NULL,
                       subject TEXT NOT NULL,
                       created_at REAL NOT NULL,
                       until REAL NOT NULL,
                       note TEXT NOT NULL DEFAULT '',
                       PRIMARY KEY (server, account, character, subject)
                   )""")
            # Her route events (docs/ROUTING.md 4.4, route_events.py): rare
            # danger and failure signals, one row each, capped per signal;
            # successful traversals aggregated per subject (``timed`` counts
            # the ones whose seconds are in the mean: a seeded count has
            # none); requirement outcomes per edge.
            db.execute(
                """CREATE TABLE IF NOT EXISTS route_events (
                       server TEXT NOT NULL,
                       account TEXT NOT NULL,
                       character TEXT NOT NULL,
                       at REAL NOT NULL,
                       subject TEXT NOT NULL,
                       signal TEXT NOT NULL,
                       magnitude REAL NOT NULL,
                       kit TEXT NOT NULL DEFAULT '',
                       content TEXT NOT NULL DEFAULT ''
                   )""")
            # P6 (route_costs.py): a safe pass multiplies a subject's
            # recall, damage and blocked rows from before it by
            # route_events.RECOVERY_FACTOR; deaths always keep 1.
            _add_column(db, "route_events", "recovery REAL NOT NULL DEFAULT 1.0")
            db.execute(
                """CREATE INDEX IF NOT EXISTS route_events_by_signal
                   ON route_events (server, account, character, signal, at)""")
            db.execute(
                """CREATE INDEX IF NOT EXISTS route_events_by_age
                   ON route_events (server, account, character, at)""")
            db.execute(
                """CREATE TABLE IF NOT EXISTS route_traversals (
                       server TEXT NOT NULL,
                       account TEXT NOT NULL,
                       character TEXT NOT NULL,
                       subject TEXT NOT NULL,
                       count INTEGER NOT NULL,
                       mean_seconds REAL NOT NULL,
                       last_at REAL NOT NULL,
                       timed INTEGER NOT NULL DEFAULT 0,
                       PRIMARY KEY (server, account, character, subject)
                   )""")
            db.execute(
                """CREATE TABLE IF NOT EXISTS route_requirements (
                       server TEXT NOT NULL,
                       account TEXT NOT NULL,
                       character TEXT NOT NULL,
                       edge TEXT NOT NULL,
                       outcome TEXT NOT NULL,
                       at REAL NOT NULL,
                       until REAL NOT NULL,
                       inputs TEXT NOT NULL,
                       evidence TEXT NOT NULL DEFAULT '',
                       PRIMARY KEY (server, account, character, edge)
                   )""")

            # Shadow planning (route_shadow.py, docs/ROUTING.md P6): one row
            # per comparison of a live plan or farm choice with the learned
            # one, for the owner's divergence report.
            db.execute(
                """CREATE TABLE IF NOT EXISTS route_shadow (
                       server TEXT NOT NULL,
                       account TEXT NOT NULL,
                       character TEXT NOT NULL,
                       at REAL NOT NULL,
                       kind TEXT NOT NULL,
                       trip TEXT NOT NULL,
                       result TEXT NOT NULL,
                       detail TEXT NOT NULL DEFAULT '{}'
                   )""")
            db.execute(
                """CREATE INDEX IF NOT EXISTS route_shadow_by_age
                   ON route_shadow (server, account, character, at)""")

            # The draft feedback queue (feedback.py): one row a fingerprint.
            # Only drafts exist before phase F6 adds approval and filing.
            db.execute(
                """CREATE TABLE IF NOT EXISTS feedback_items (
                       id INTEGER PRIMARY KEY,
                       server TEXT NOT NULL,
                       account TEXT NOT NULL,
                       character TEXT NOT NULL,
                       fingerprint TEXT NOT NULL,
                       repo TEXT NOT NULL,
                       kind TEXT NOT NULL,
                       subject TEXT NOT NULL,
                       target TEXT NOT NULL DEFAULT 'new-issue',
                       title TEXT NOT NULL,
                       body_md TEXT NOT NULL,
                       labels_json TEXT NOT NULL DEFAULT '[]',
                       issue_type TEXT NOT NULL DEFAULT '',
                       evidence_json TEXT NOT NULL,
                       status TEXT NOT NULL DEFAULT 'draft',
                       occurrences INTEGER NOT NULL DEFAULT 1,
                       days INTEGER NOT NULL DEFAULT 1,
                       occurrence_keys_json TEXT NOT NULL DEFAULT '[]',
                       dates_json TEXT NOT NULL DEFAULT '[]',
                       withheld INTEGER NOT NULL DEFAULT 0,
                       updated_at REAL NOT NULL DEFAULT 0,
                       screened_at REAL NOT NULL DEFAULT 0,
                       first_seen REAL NOT NULL,
                       last_seen REAL NOT NULL,
                       remote_candidates_json TEXT,
                       decided_at REAL,
                       decided_via TEXT,
                       issue_url TEXT,
                       error TEXT,
                       UNIQUE (server, account, character, fingerprint)
                   )""")
            db.execute(
                """CREATE INDEX IF NOT EXISTS feedback_by_status
                   ON feedback_items (server, account, character, status, occurrences)""")
            # Phase F6: an item whose text the owner edited is not rendered
            # again (it only gains occurrences), and one she chose to file
            # despite duplicate candidates skips the remote check.
            _add_column(db, "feedback_items", "edited INTEGER NOT NULL DEFAULT 0")
            _add_column(db, "feedback_items", "file_anyway INTEGER NOT NULL DEFAULT 0")
            # Automatic filing (owner decision, 2026-12-11): when the filer
            # last updated an item's issue, the text (its ``updated_at``) and
            # component version it sent, a hash of the issue's title and body
            # as she last wrote them (a person's edit since is kept: she
            # comments instead), the issue a recurrence came back after, and
            # the version an issue closed as completed was fixed in.
            _add_column(db, "feedback_items", "synced_at REAL")
            _add_column(db, "feedback_items", "synced_updated_at REAL")
            _add_column(db, "feedback_items", "synced_version TEXT")
            _add_column(db, "feedback_items", "issue_body_sha TEXT")
            _add_column(db, "feedback_items", "previous_issue_url TEXT")
            # The meaning dedupe (embeddings.py): a hash of an item's kind,
            # repo and claim, which each of her producers fixes, so two
            # reports of one producer are never compared by meaning.
            _add_column(db, "feedback_items", "producer TEXT NOT NULL DEFAULT ''")
            _add_column(db, "feedback_items", "fixed_version TEXT")
            # A draft that came back after its issue was fixed: the version it
            # was fixed in, so pattern producers count only newer events as
            # its evidence (client.AtrinikClient._fixed_since).
            _add_column(db, "feedback_items", "recur_since TEXT")
            # Issues filed before automatic filing: the old filer sent the
            # stored title and body exactly, and nothing past draft was
            # rendered again, so they are what the issue showed. Recorded
            # once (``synced_updated_at`` is then set), so a person's later
            # edit is told apart and the first update replaces the text.
            legacy = db.execute(
                """SELECT id, repo, title, body_md, evidence_json, updated_at
                   FROM feedback_items
                   WHERE status IN ('filed', 'filed-unlabelled') AND target = 'new-issue'
                     AND coalesce(issue_url, '') != '' AND issue_body_sha IS NULL
                     AND synced_updated_at IS NULL""").fetchall()
            for row_id, repo, title, body, evidence_json, updated_at in legacy:
                try:
                    evidence = json.loads(evidence_json or "{}")
                except ValueError:
                    evidence = {}
                versions = evidence.get("versions") if isinstance(evidence, dict) else None
                db.execute(
                    """UPDATE feedback_items SET issue_body_sha = ?, synced_updated_at = ?,
                           synced_version = ?
                       WHERE id = ?""",
                    (issue_sha(title, body), updated_at, relevant_version(repo, versions),
                     row_id))
            # The filer's audit (feedback_filer.py): append-only, one row a
            # GitHub request; ``retry_at`` is when GitHub said to come back.
            db.execute(
                """CREATE TABLE IF NOT EXISTS feedback_filings (
                       id INTEGER PRIMARY KEY,
                       item_id INTEGER,
                       at REAL NOT NULL,
                       request TEXT NOT NULL,
                       repo TEXT NOT NULL,
                       http_status INTEGER,
                       issue_url TEXT,
                       error TEXT,
                       retry_at REAL
                   )""")
            db.execute(
                """CREATE INDEX IF NOT EXISTS feedback_filings_by_age
                   ON feedback_filings (at)""")
            # One row a lock-like object she met, and each deliberate trial
            # of one (lock_trials.py, docs/LEARNING_AND_FEEDBACK.md 4.2, F7).
            db.execute(
                """CREATE TABLE IF NOT EXISTS locks (
                       server TEXT NOT NULL,
                       account TEXT NOT NULL,
                       character TEXT NOT NULL,
                       source_key TEXT NOT NULL,
                       kind TEXT NOT NULL,
                       first_seen REAL NOT NULL,
                       last_seen REAL NOT NULL,
                       hint_observation_id INTEGER,
                       hint TEXT,
                       state TEXT NOT NULL DEFAULT 'unknown',
                       opened_with TEXT,
                       attempts INTEGER NOT NULL DEFAULT 0,
                       refusals INTEGER NOT NULL DEFAULT 0,
                       last_attempt REAL,
                       hypotheses_json TEXT,
                       clarity TEXT,
                       PRIMARY KEY (server, account, character, source_key)
                   )""")
            db.execute(
                """CREATE INDEX IF NOT EXISTS locks_by_age
                   ON locks (server, account, character, last_seen)""")
            db.execute(
                """CREATE TABLE IF NOT EXISTS interactions (
                       id INTEGER PRIMARY KEY,
                       server TEXT NOT NULL,
                       account TEXT NOT NULL,
                       character TEXT NOT NULL,
                       at REAL NOT NULL,
                       map TEXT, x INTEGER, y INTEGER,
                       source_key TEXT NOT NULL,
                       action TEXT NOT NULL,
                       preconditions_json TEXT,
                       resolved_targets_json TEXT,
                       outcome TEXT,
                       effects_json TEXT,
                       observation_ids TEXT
                   )""")
            db.execute(
                """CREATE INDEX IF NOT EXISTS interactions_by_age
                   ON interactions (server, account, character, at)""")
            # Her model-made choices (choices.py): the options, her rules'
            # pick, the model's pick and reason, what she did and why a
            # fallback was taken. Item and spot names only.
            db.execute(
                """CREATE TABLE IF NOT EXISTS choices (
                       id INTEGER PRIMARY KEY,
                       server TEXT NOT NULL,
                       account TEXT NOT NULL,
                       character TEXT NOT NULL,
                       at REAL NOT NULL,
                       kind TEXT NOT NULL,
                       key TEXT NOT NULL,
                       options_json TEXT NOT NULL,
                       rules_pick TEXT NOT NULL,
                       model_pick TEXT NOT NULL DEFAULT '',
                       pick TEXT NOT NULL,
                       source TEXT NOT NULL,
                       reason TEXT NOT NULL DEFAULT '',
                       did TEXT NOT NULL DEFAULT '',
                       latency REAL,
                       cause TEXT NOT NULL DEFAULT '',
                       overridden INTEGER NOT NULL DEFAULT 0,
                       override_id TEXT NOT NULL DEFAULT ''
                   )""")
            db.execute(
                """CREATE INDEX IF NOT EXISTS choices_by_age
                   ON choices (server, account, character, at)""")
            # The dashboard's chat with Sera (sera_chat.py): one row per
            # owner message, answer or dashboard event, per conversation;
            # the newest SERA_TURN_LIMIT rows are kept. Text is stored with
            # private terms redacted (sera_chat.redact).
            db.execute(
                """CREATE TABLE IF NOT EXISTS sera_turns (
                       id INTEGER PRIMARY KEY,
                       server TEXT NOT NULL,
                       account TEXT NOT NULL,
                       character TEXT NOT NULL,
                       session TEXT NOT NULL,
                       at REAL NOT NULL,
                       role TEXT NOT NULL,
                       text TEXT NOT NULL,
                       data_json TEXT NOT NULL DEFAULT '{}'
                   )""")
            db.execute(
                """CREATE INDEX IF NOT EXISTS sera_turns_by_session
                   ON sera_turns (server, account, character, session, id)""")
            db.execute(
                """CREATE TABLE IF NOT EXISTS sera_sessions (
                       server TEXT NOT NULL,
                       account TEXT NOT NULL,
                       character TEXT NOT NULL,
                       session TEXT NOT NULL,
                       created_at REAL NOT NULL,
                       updated_at REAL NOT NULL,
                       summary TEXT NOT NULL DEFAULT '',
                       summary_through INTEGER NOT NULL DEFAULT 0,
                       PRIMARY KEY (server, account, character, session)
                   )""")
            # The owner's guidance from that chat (guidance.py): hints,
            # goals, told facts and safety overrides, kept after they end as
            # the record (the newest GUIDANCE_ROW_LIMIT).
            db.execute(
                """CREATE TABLE IF NOT EXISTS sera_guidance (
                       id TEXT NOT NULL,
                       server TEXT NOT NULL,
                       account TEXT NOT NULL,
                       character TEXT NOT NULL,
                       kind TEXT NOT NULL,
                       created_at REAL NOT NULL,
                       updated_at REAL NOT NULL,
                       expires_at REAL,
                       status TEXT NOT NULL,
                       data_json TEXT NOT NULL,
                       PRIMARY KEY (server, account, character, id)
                   )""")
            # Her text embeddings (embeddings.py): one vector a source item
            # (kind, ref), keyed by the model and a hash of the text sent,
            # stored as normalised little-endian float32. The text is the
            # screened copy that was embedded. At most
            # embeddings.CAPS[kind] rows a kind.
            db.execute(
                """CREATE TABLE IF NOT EXISTS embeddings (
                       server TEXT NOT NULL,
                       account TEXT NOT NULL,
                       character TEXT NOT NULL,
                       kind TEXT NOT NULL,
                       ref TEXT NOT NULL,
                       model TEXT NOT NULL,
                       text_hash TEXT NOT NULL,
                       at REAL NOT NULL,
                       dims INTEGER NOT NULL,
                       vector BLOB NOT NULL,
                       text TEXT NOT NULL,
                       meta_json TEXT NOT NULL DEFAULT '{}',
                       PRIMARY KEY (server, account, character, kind, ref)
                   )""")
            db.execute(
                """CREATE INDEX IF NOT EXISTS embeddings_by_hash
                   ON embeddings (server, account, character, model, text_hash)""")
            db.execute(
                """CREATE INDEX IF NOT EXISTS embeddings_by_kind
                   ON embeddings (server, account, character, kind, model, at)""")
            # What she learned of the world (knowledge.py): NPC dialogue,
            # book, sign and painting text and item stories, screened with
            # her private terms. Private: nothing that drafts or files
            # feedback reads this table. One row a (source, text); a repeat
            # raises its seen count. At most knowledge.CAPS[kind] rows a
            # kind, the least recently seen evicted first.
            db.execute(
                """CREATE TABLE IF NOT EXISTS knowledge (
                       id INTEGER PRIMARY KEY,
                       server TEXT NOT NULL,
                       account TEXT NOT NULL,
                       character TEXT NOT NULL,
                       kind TEXT NOT NULL,
                       source_key TEXT NOT NULL,
                       name TEXT NOT NULL DEFAULT '',
                       origin TEXT NOT NULL DEFAULT '',
                       map TEXT NOT NULL DEFAULT '',
                       x INTEGER, y INTEGER,
                       first_at REAL NOT NULL,
                       last_at REAL NOT NULL,
                       seen INTEGER NOT NULL DEFAULT 1,
                       text_hash TEXT NOT NULL,
                       text TEXT NOT NULL,
                       read_by TEXT NOT NULL DEFAULT '',
                       summary TEXT NOT NULL DEFAULT '',
                       UNIQUE (server, account, character, kind, source_key, text_hash)
                   )""")
            db.execute(
                """CREATE INDEX IF NOT EXISTS knowledge_by_kind
                   ON knowledge (server, account, character, kind, last_at)""")
            # As observations.interpreted_by, for NPC talk (interpreter.py);
            # read_by is the lead reader's.
            _add_column(db, "knowledge", "interpreted_by TEXT")
            # Leads a model drew from that knowledge (knowledge.py): a place,
            # a quest, an item hint or an NPC's need, with the row it came
            # from. Suggestions only until an errand takes one up.
            db.execute(
                """CREATE TABLE IF NOT EXISTS knowledge_leads (
                       id INTEGER PRIMARY KEY,
                       server TEXT NOT NULL,
                       account TEXT NOT NULL,
                       character TEXT NOT NULL,
                       kind TEXT NOT NULL,
                       subject TEXT NOT NULL,
                       detail TEXT NOT NULL DEFAULT '',
                       map TEXT NOT NULL DEFAULT '',
                       knowledge_id INTEGER,
                       model TEXT NOT NULL DEFAULT '',
                       created_at REAL NOT NULL,
                       updated_at REAL NOT NULL,
                       status TEXT NOT NULL DEFAULT 'open',
                       note TEXT NOT NULL DEFAULT '',
                       UNIQUE (server, account, character, kind, subject)
                   )""")
            # The map or NPC a lead's subject means (curiosity.read_lead,
            # leads.LeadReader); '' when it names none, NULL until asked.
            _add_column(db, "knowledge_leads", "read_as TEXT")
            # Her journal (journals.py): one page a subject, rewritten in
            # place. Private, like the knowledge it is written from.
            db.execute(
                """CREATE TABLE IF NOT EXISTS journals (
                       server TEXT NOT NULL,
                       account TEXT NOT NULL,
                       character TEXT NOT NULL,
                       key TEXT NOT NULL,
                       kind TEXT NOT NULL,
                       name TEXT NOT NULL,
                       parent TEXT NOT NULL DEFAULT '',
                       view TEXT NOT NULL DEFAULT '',
                       summary TEXT NOT NULL,
                       text TEXT NOT NULL,
                       model TEXT NOT NULL,
                       notes_hash TEXT NOT NULL,
                       created_at REAL NOT NULL,
                       updated_at REAL NOT NULL,
                       revision INTEGER NOT NULL DEFAULT 1,
                       opinion TEXT NOT NULL DEFAULT '',
                       was_json TEXT NOT NULL DEFAULT '[]',
                       PRIMARY KEY (server, account, character, key)
                   )""")
            # What she thinks of it, and her earlier views (2026-12-24).
            _add_column(db, "journals", "opinion TEXT NOT NULL DEFAULT ''")
            _add_column(db, "journals", "was_json TEXT NOT NULL DEFAULT '[]'")
            # Her diary (diary.py): dated entries, only ever added. Private too.
            db.execute(
                """CREATE TABLE IF NOT EXISTS diary (
                       id INTEGER PRIMARY KEY,
                       server TEXT NOT NULL,
                       account TEXT NOT NULL,
                       character TEXT NOT NULL,
                       at REAL NOT NULL,
                       since REAL NOT NULL,
                       kind TEXT NOT NULL,
                       title TEXT NOT NULL,
                       mood TEXT NOT NULL,
                       text TEXT NOT NULL,
                       data_json TEXT NOT NULL,
                       model TEXT NOT NULL
                   )""")
            db.execute("""CREATE INDEX IF NOT EXISTS diary_by_time
                          ON diary (server, account, character, at)""")
            # Her thoughts on what just happened (thoughts.py). Private too.
            db.execute(
                """CREATE TABLE IF NOT EXISTS thoughts (
                       id INTEGER PRIMARY KEY,
                       server TEXT NOT NULL,
                       account TEXT NOT NULL,
                       character TEXT NOT NULL,
                       at REAL NOT NULL,
                       about TEXT NOT NULL,
                       mood TEXT NOT NULL,
                       text TEXT NOT NULL,
                       model TEXT NOT NULL
                   )""")
            db.execute("""CREATE INDEX IF NOT EXISTS thoughts_by_time
                          ON thoughts (server, account, character, at)""")
            # The pictures of her pages and entries (pictures.py): the words
            # each is drawn from and its file. Private too.
            db.execute(
                """CREATE TABLE IF NOT EXISTS pictures (
                       server TEXT NOT NULL,
                       account TEXT NOT NULL,
                       character TEXT NOT NULL,
                       key TEXT NOT NULL,
                       kind TEXT NOT NULL,
                       at REAL NOT NULL,
                       words TEXT NOT NULL,
                       file TEXT NOT NULL,
                       model TEXT NOT NULL DEFAULT '',
                       drawn_at REAL,
                       tries INTEGER NOT NULL DEFAULT 0,
                       PRIMARY KEY (server, account, character, key)
                   )""")
            _add_column(db, "pictures", "recipe INTEGER NOT NULL DEFAULT 1")
            _add_column(db, "pictures", "old_file TEXT NOT NULL DEFAULT ''")
        self._chat_appends = 0
        self._observation_inserts = 0
        self._knowledge_inserts = 0
        self._fact_inserts = 0
        self._fight_inserts = 0
        self._owner_observation_inserts = 0
        self._interaction_inserts = 0
        self._choice_inserts_by: dict[str, int] = {}

    @classmethod
    def open_read_only(cls, path: Path, *, server: str, account: str) -> "BotMemory":
        """A store that only reads an existing database: opened with
        ``mode=ro``, creating nothing and migrating nothing (the feedback
        CLI). A write through it fails."""
        memory = cls.__new__(cls)
        memory.path = Path(path)
        memory.server = server.casefold().strip()
        memory.account = account.casefold().strip()
        memory.read_only = True
        memory._chat_appends = memory._observation_inserts = memory._fact_inserts = 0
        return memory

    @classmethod
    def open_existing(cls, path: Path, *, server: str, account: str) -> "BotMemory":
        """A store that writes an existing database without creating or
        migrating anything (the feedback CLI's approve, reject and edit):
        the running bot owns the schema."""
        memory = cls.open_read_only(path, server=server, account=account)
        memory.read_only = False
        return memory

    def has_columns(self, table: str, columns: Iterable[str], *,
                    timeout: float = 10.0) -> bool:
        """Whether ``table`` exists with every one of ``columns``."""
        with self._connect(timeout) as db:
            present = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
        return bool(present) and set(columns) <= present

    def has_table(self, name: str, *, timeout: float = 10.0) -> bool:
        with self._connect(timeout) as db:
            return db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                              (name,)).fetchone() is not None

    @contextmanager
    def _connect(self, timeout: float = 10.0) -> Iterator[sqlite3.Connection]:
        if getattr(self, "read_only", False):
            db = sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", timeout=timeout,
                                 uri=True)
        else:
            db = sqlite3.connect(self.path, timeout=timeout)
        try:
            yield db
        except Exception:
            db.rollback()
            raise
        else:
            db.commit()
        finally:
            db.close()

    def load(self, character: str, kind: str, default: Any, *,
             max_bytes: int | None = None, timeout: float = 10.0) -> Any:
        """The stored value, or ``default``. With ``max_bytes``, a larger
        stored value is never fetched or decoded (SQLite checks its length)."""
        with self._connect(timeout) as db:
            row = db.execute(
                """SELECT CASE WHEN ? IS NULL OR length(CAST(value_json AS BLOB)) <= ?
                               THEN value_json END,
                          length(CAST(value_json AS BLOB))
                   FROM memory
                   WHERE server = ? AND account = ? AND character = ?
                     AND kind = ?""",
                (max_bytes, max_bytes, self.server, self.account, character.casefold(), kind),
            ).fetchone()
        if row is None:
            return default
        if row[0] is None:
            log.warning("ignoring %s memory for %s on %s: %s bytes is over %s",
                        kind, character, self.server, row[1], max_bytes)
            return default
        try:
            return json.loads(row[0])
        # RecursionError: a small value nested too deep for the decoder.
        except (TypeError, ValueError, RecursionError):
            log.warning("invalid %s memory for %s on %s",
                        kind, character, self.server)
            return default

    def save(self, character: str, kind: str, value: Any, *, timeout: float = 10.0) -> None:
        """Store ``value``; ``timeout`` bounds the wait for a locked database."""
        with self._connect(timeout) as db:
            self._put(db, character.casefold(), kind, value)

    def _put(self, db: sqlite3.Connection, character: str, kind: str, value: Any) -> None:
        db.execute(
            """INSERT INTO memory
                   (server, account, character, kind, value_json, updated_at)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(server, account, character, kind) DO UPDATE SET
                   value_json = excluded.value_json,
                   updated_at = excluded.updated_at""",
            (self.server, self.account, character, kind,
             json.dumps(value, ensure_ascii=False, separators=(",", ":")), time.time()))

    def save_decision(self, character: str, history: list[dict[str, Any]],
                      rows: list[dict[str, Any]], *, timeout: float = 10.0) -> None:
        """Store her ledger and, in the same transaction, ``rows`` in the
        long record. Each row holds its ledger ``record``, its ``first`` time,
        ``exp`` and ``hp``, and its ``id`` once stored; then only its repeats
        are updated. A failed save leaves ``rows`` as they were, for the next.
        """
        folded = character.casefold()
        ids: list[int] = []
        with self._connect(timeout) as db:
            self._put(db, folded, "decisions", history)
            for row in rows:
                record = row["record"]
                latest = (record["time"], record["x"], record["y"], int(record.get("count", 1)))
                if row.get("id"):
                    db.execute("""UPDATE decision_log SET last_at = ?, x = ?, y = ?, count = ?
                                  WHERE id = ?""", (*latest, row["id"]))
                    ids.append(row["id"])
                    continue
                stats = (None if row.get(key) is None else min(int(row[key]), 2 ** 63 - 1)
                         for key in ("exp", "hp"))
                ids.append(int(db.execute(
                    """INSERT INTO decision_log (server, account, character, last_at, x, y,
                           count, at, action, detail, task, map, exp, hp)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (self.server, self.account, folded, *latest, row["first"],
                     str(record["action"]), str(record["detail"])[:DECISION_TEXT_LIMIT],
                     str(record["task"] or ""), str(record["map"] or ""), *stats)).lastrowid))
                if ids[-1] % DECISION_PRUNE_EVERY == 0:
                    db.execute(
                        """DELETE FROM decision_log
                           WHERE server = ? AND account = ? AND character = ? AND at < ?""",
                        (self.server, self.account, folded,
                         record["time"] - DECISION_RETENTION_SECONDS))
                    db.execute("DELETE FROM decision_log WHERE id <= ?",
                               (ids[-1] - DECISION_ROW_LIMIT,))
        for row, stored in zip(rows, ids):
            row["id"] = stored

    def decisions(self, character: str, *, limit: int = 500, before: int = 0,
                  since: float | None = None, until: float | None = None,
                  action: str = "", text: str = "",
                  timeout: float = 10.0) -> list[dict[str, Any]]:
        """Her decision record, the newest ``limit`` rows that match, oldest
        first. ``before`` is a row's id: only older ones, for the next page.
        ``text`` is looked for in the action, the detail and the map."""
        query = """SELECT id, at, last_at, action, detail, task, map, x, y, count, exp, hp
                   FROM decision_log WHERE server = ? AND account = ? AND character = ?"""
        params: list[Any] = [self.server, self.account, character.casefold()]
        for clause, value in ((""" AND (at, id) < (SELECT at, id FROM decision_log
                                                   WHERE id = ?)""", before or None), (" AND at >= ?", since),
                              (" AND at < ?", until), (" AND action = ?", action or None),
                              (" AND instr(lower(action || ' ' || detail || ' ' || map), lower(?))",
                               text or None)):
            if value is not None:
                query += clause
                params.append(value)
        query += " ORDER BY at DESC, id DESC LIMIT ?"
        params.append(max(1, min(int(limit), DECISION_READ_LIMIT)))
        with self._connect(timeout) as db:
            rows = db.execute(query, params).fetchall()
        return [dict(zip(("id", "first", "time", "action", "detail", "task", "map", "x", "y",
                          "count", "exp", "hp"), row)) for row in reversed(rows)]

    def record_activity(self, character: str, *, samples: Iterable[dict[str, Any]] = (),
                        events: Iterable[dict[str, Any]] = (),
                        scenes: Iterable[dict[str, Any]] = (),
                        updates: Iterable[dict[str, Any]] = (), now: float,
                        timeout: float = 2.0) -> None:
        """Add rows of her activity record (activity.py) and prune it, in one
        transaction: all of them, or none."""
        owner = (self.server, self.account, character.casefold())

        def add(db: sqlite3.Connection, table: str, rows: Iterable[dict[str, Any]],
                packed: str) -> None:
            for row in rows:
                values = {f"{name}_json" if name == packed else name:
                          json.dumps(value, ensure_ascii=False, separators=(",", ":"),
                                     default=str) if name == packed else
                          max(-2 ** 63, min(value, 2 ** 63 - 1)) if type(value) is int else value
                          for name, value in row.items()}
                db.execute(
                    f"""INSERT INTO {table} (server, account, character, {", ".join(values)})
                        VALUES (?, ?, ?{", ?" * len(values)})""", (*owner, *values.values()))

        with self._connect(timeout) as db:
            add(db, "activity", samples, "actions")
            add(db, "activity_events", events, "data")
            add(db, "stall_scenes", scenes, "data")
            for row in updates:
                db.execute(
                    """UPDATE stall_scenes SET ended = ?, seconds = ?, count = ?, reason = ?
                       WHERE server = ? AND account = ? AND character = ? AND key = ?""",
                    (row["ended"], row["seconds"], row["count"], row["reason"],
                     *owner, row["key"]))
            for table, (seconds, limit) in ACTIVITY_LIMITS.items():
                db.execute(
                    f"""DELETE FROM {table} WHERE id IN (
                            SELECT id FROM {table}
                            WHERE server = ? AND account = ? AND character = ? AND at < ?
                            ORDER BY at LIMIT ?)""",
                    (*owner, now - seconds, ACTIVITY_PRUNE_ROWS))
                db.execute(
                    f"""DELETE FROM {table} WHERE id IN (
                            SELECT id FROM {table}
                            WHERE server = ? AND account = ? AND character = ?
                            ORDER BY at DESC, id DESC LIMIT ? OFFSET ?)""",
                    (*owner, ACTIVITY_PRUNE_ROWS, limit))

    def activity_rows(self, character: str, table: str = "activity", *,
                      since: float = 0.0, until: float | None = None,
                      limit: int = ACTIVITY_READ_LIMIT, data: bool = True,
                      timeout: float = 10.0) -> list[dict[str, Any]]:
        """Rows of her activity record, oldest first (the newest ``limit``):
        ``table`` is one of ACTIVITY_LIMITS, ``data`` whether with its JSON.
        A stall counts as ``since`` when it ended after it or still runs.
        For the owner's review only."""
        if table not in ACTIVITY_LIMITS:
            raise ValueError(f"not a table of the activity record: {table!r}")
        last = "COALESCE(ended, 9e999)" if table == "stall_scenes" else "at"
        with self._connect(timeout) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(
                f"""SELECT * FROM {table}
                    WHERE server = ? AND account = ? AND character = ? AND {last} >= ? AND at < ?
                    ORDER BY at DESC, id DESC LIMIT ?""",
                (self.server, self.account, character.casefold(), float(since),
                 float("inf") if until is None else float(until),
                 max(1, min(int(limit), ACTIVITY_READ_LIMIT)))).fetchall()
        found = []
        for row in reversed(rows):
            item = {name: row[name] for name in row.keys()
                    if name not in ("server", "account", "character")}
            for name in ("actions_json", "data_json"):
                if name in item:
                    packed = item.pop(name)
                    if data:
                        item[name.removesuffix("_json")] = json.loads(packed)
            found.append(item)
        return found

    def activity_begun(self, character: str, *, timeout: float = 10.0) -> float | None:
        """When the oldest sample kept of her activity record began."""
        with self._connect(timeout) as db:
            row = db.execute(
                """SELECT at - seconds FROM activity
                   WHERE server = ? AND account = ? AND character = ?
                   ORDER BY at LIMIT 1""",
                (self.server, self.account, character.casefold())).fetchone()
        return None if row is None else float(row[0])

    def stall_scene(self, character: str, scene: int, *,
                    timeout: float = 10.0) -> dict[str, Any] | None:
        """One stall scene in full. For the owner only."""
        with self._connect(timeout) as db:
            db.row_factory = sqlite3.Row
            row = db.execute(
                """SELECT * FROM stall_scenes
                   WHERE server = ? AND account = ? AND character = ? AND id = ?""",
                (self.server, self.account, character.casefold(), int(scene))).fetchone()
        if row is None:
            return None
        item = {name: row[name] for name in row.keys()
                if name not in ("server", "account", "character", "data_json")}
        return {**item, "data": json.loads(row["data_json"])}

    def save_review(self, character: str, since: float, until: float, written: float,
                    report: dict[str, Any], *, timeout: float = 10.0) -> None:
        """Keep one of her reviews (review.py), once for each time."""
        owner = (self.server, self.account, character.casefold())
        with self._connect(timeout) as db:
            db.execute(
                """INSERT OR IGNORE INTO reviews
                       (server, account, character, since, until, written, report_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (*owner, since, until, written,
                 json.dumps(report, ensure_ascii=False, separators=(",", ":"))))
            db.execute(
                """DELETE FROM reviews WHERE server = ? AND account = ? AND character = ?
                   AND until < (SELECT min(until) FROM (
                       SELECT until FROM reviews
                       WHERE server = ? AND account = ? AND character = ?
                       ORDER BY until DESC LIMIT ?))""", (*owner, *owner, REVIEW_ROWS))

    def save_review_text(self, character: str, review: int, text: dict[str, Any], *,
                         timeout: float = 10.0) -> None:
        """Add the model's words (review_text.py) to one of her reviews."""
        owner = (int(review), self.server, self.account, character.casefold())
        with self._connect(timeout) as db:
            row = db.execute("""SELECT report_json FROM reviews WHERE id = ? AND server = ?
                                AND account = ? AND character = ?""", owner).fetchone()
            if row is not None:
                db.execute("UPDATE reviews SET report_json = ? WHERE id = ?", (json.dumps(
                    {**json.loads(row[0]), "text": text}, ensure_ascii=False,
                    separators=(",", ":")), owner[0]))

    def reviews(self, character: str, *, limit: int = 1, before: int = 0,
                timeout: float = 10.0) -> list[dict[str, Any]]:
        """Her newest reviews, newest first; ``before`` a review's id for
        those before it. For the owner only."""
        with self._connect(timeout) as db:
            rows = db.execute(
                """SELECT id, written, report_json FROM reviews
                   WHERE server = ? AND account = ? AND character = ? AND (? = 0 OR until < (
                       SELECT until FROM reviews WHERE id = ?))
                   ORDER BY until DESC LIMIT ?""",
                (self.server, self.account, character.casefold(), int(before), int(before),
                 max(1, min(int(limit), REVIEW_ROWS)))).fetchall()
        return [{"id": review, "written": written, **json.loads(report)}
                for review, written, report in rows]

    def append_chat(self, character: str, channel: int, direction: str,
                    sender: str, text: str, *, at: float | None = None) -> None:
        """Keep one chat line (``direction`` "in" or "out") for a year."""
        now = time.time() if at is None else at
        with self._connect() as db:
            db.execute(
                """INSERT INTO chat_log
                       (server, account, character, at, channel, direction,
                        sender, text)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (self.server, self.account, character.casefold(), now,
                 int(channel), direction, sender[:64],
                 text[:CHAT_TEXT_LIMIT]))
            self._chat_appends += 1
            if self._chat_appends % CHAT_PRUNE_EVERY == 1:
                db.execute(
                    """DELETE FROM chat_log
                       WHERE server = ? AND account = ? AND at < ?""",
                    (self.server, self.account, now - CHAT_RETENTION_SECONDS))
                db.execute(
                    """DELETE FROM chat_log
                       WHERE server = ? AND account = ? AND at < (
                           SELECT at FROM chat_log
                           WHERE server = ? AND account = ?
                           ORDER BY at DESC LIMIT 1 OFFSET ?)""",
                    (self.server, self.account, self.server, self.account,
                     CHAT_ROW_LIMIT - 1))

    def chat_history(self, character: str, *, limit: int = 200,
                     sender: str = "") -> list[dict[str, Any]]:
        """Her most recent chat lines, oldest first, optionally one sender's."""
        query = """SELECT at, channel, direction, sender, text FROM chat_log
                   WHERE server = ? AND account = ? AND character = ?"""
        params: list[Any] = [self.server, self.account, character.casefold()]
        if sender:
            query += " AND lower(sender) = lower(?)"
            params.append(sender)
        query += " ORDER BY at DESC LIMIT ?"
        params.append(max(1, min(int(limit), 5000)))
        with self._connect() as db:
            rows = db.execute(query, params).fetchall()
        return [{"at": at, "channel": channel, "direction": direction,
                 "sender": who, "text": text}
                for at, channel, direction, who, text in reversed(rows)]

    def record_observation(self, character: str, row: dict[str, Any], *,
                           timeout: float = OBSERVATION_SAVE_TIMEOUT) -> int:
        """Store one observation (``Observation.row()``), or raise its seen
        count when the same text came from the same source before; returns
        the row id. ``timeout`` bounds the wait for a locked database."""
        return self.record_observation_facts(character, row, timeout=timeout)[0]

    def record_observation_facts(self, character: str, row: dict[str, Any],
                                 facts: list[dict[str, Any]] = (), version: str = "", *,
                                 timeout: float = OBSERVATION_SAVE_TIMEOUT
                                 ) -> tuple[int, list[tuple[int, bool]]]:
        """``record_observation`` and, in the same transaction, the facts
        (``Fact.row()``) parser set ``version`` read from it, citing it.
        A row that parser set already read stores no facts again. Returns
        the row id and each stored fact's id and whether it is new."""
        folded = character.casefold()
        at = float(row["at"])
        with self._connect(timeout) as db:
            db.execute(
                """INSERT INTO observations
                       (server, account, character, first_at, last_at, seen,
                        map, x, y, source_kind, source_key, source_name,
                        attribution, authored, text_hash, text, color, msg_type)
                   VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(server, account, character, source_key, text_hash)
                   DO UPDATE SET seen = seen + 1,
                                 last_at = max(last_at, excluded.last_at)""",
                (self.server, self.account, folded, at, at,
                 row.get("map") or "", row.get("x"), row.get("y"),
                 str(row["source_kind"]), str(row["source_key"]),
                 str(row.get("source_name") or "")[:200], str(row["attribution"]),
                 int(bool(row.get("authored"))), str(row["text_hash"]),
                 str(row["text"])[:OBSERVATION_TEXT_LIMIT],
                 row.get("color") or "", row.get("msg_type")))
            row_id, seen, read_by = db.execute(
                """SELECT id, seen, facts_version FROM observations
                   WHERE server = ? AND account = ? AND character = ?
                     AND source_key = ? AND text_hash = ?""",
                (self.server, self.account, folded, str(row["source_key"]),
                 str(row["text_hash"]))).fetchone()
            stored: list[tuple[int, bool]] = []
            if version and version != read_by:
                # In a savepoint: a fact that fails to store loses only the
                # facts (read again on the next sighting), never the reading.
                db.execute("SAVEPOINT observation_facts")
                try:
                    stored = [self._upsert_fact(db, folded,
                                                {**fact, "observation_id": row_id})
                              for fact in facts]
                    db.execute("UPDATE observations SET facts_version = ? WHERE id = ?",
                               (version, row_id))
                except Exception as error:
                    db.execute("ROLLBACK TO observation_facts")
                    log.warning("facts of observation %s not kept: %s", row_id, error)
                    stored = []
                db.execute("RELEASE observation_facts")
            # Pruned last, so the new row's facts already cite it.
            if seen == 1:
                self._observation_inserts += 1
                if self._observation_inserts % OBSERVATION_PRUNE_EVERY == 0:
                    self._prune_observations(db, folded)
        return int(row_id), stored

    def _prune_observations(self, db: sqlite3.Connection, character: str) -> None:
        """Evict the least recently seen unreferenced rows over the cap."""
        scope = (self.server, self.account, character)
        (count,) = db.execute(
            """SELECT count(*) FROM observations
               WHERE server = ? AND account = ? AND character = ?""", scope).fetchone()
        excess = count - OBSERVATION_ROW_LIMIT
        if excess <= 0:
            return
        # Only references that exist: a table of a later phase, or one
        # without the column, never fails the insert that pruned.
        referenced = " ".join(
            f"AND id NOT IN (SELECT {column} FROM {table} WHERE {column} IS NOT NULL)"
            for table, column in OBSERVATION_REFERENCES
            if column in {row[1] for row in db.execute(f"PRAGMA table_info({table})")})
        db.execute(
            f"""DELETE FROM observations WHERE id IN (
                    SELECT id FROM observations
                    WHERE server = ? AND account = ? AND character = ? {referenced}
                    ORDER BY last_at, id LIMIT ?)""",
            (*scope, excess))

    def observations(self, character: str, *, limit: int = 100, source_kind: str = "",
                     timeout: float = 10.0) -> list[dict[str, Any]]:
        """Her most recently seen observations, newest first."""
        query = """SELECT id, first_at, last_at, seen, map, x, y, source_kind,
                          source_key, source_name, attribution, authored, text
                   FROM observations
                   WHERE server = ? AND account = ? AND character = ?"""
        params: list[Any] = [self.server, self.account, character.casefold()]
        if source_kind:
            query += " AND source_kind = ?"
            params.append(source_kind)
        query += " ORDER BY last_at DESC, id DESC LIMIT ?"
        params.append(max(1, min(int(limit), 1000)))
        columns = ("id", "first_at", "last_at", "seen", "map", "x", "y", "source_kind",
                   "source_key", "source_name", "attribution", "authored", "text")
        with self._connect(timeout) as db:
            rows = db.execute(query, params).fetchall()
        return [dict(zip(columns, row)) for row in rows]

    def readings(self, character: str, *, per_source: int = 3, limit: int = 1000,
                 timeout: float = 10.0) -> list[dict[str, Any]]:
        """Everything she has read or examined, for the Mind graph: the
        newest ``per_source`` texts of each source, newest first, each with
        how many texts that source has (``texts``)."""
        columns = ("id", "first_at", "last_at", "seen", "map", "x", "y", "source_kind",
                   "source_key", "source_name", "attribution", "authored", "text")
        with self._connect(timeout) as db:
            rows = db.execute(
                f"""SELECT {", ".join(columns)}, texts FROM (
                        SELECT *, COUNT(*) OVER (PARTITION BY source_key) AS texts,
                               ROW_NUMBER() OVER (PARTITION BY source_key
                                                  ORDER BY last_at DESC, id DESC) AS nth
                        FROM observations
                        WHERE server = ? AND account = ? AND character = ?)
                    WHERE nth <= ? ORDER BY last_at DESC, id DESC LIMIT ?""",
                (self.server, self.account, character.casefold(), max(1, int(per_source)),
                 max(1, min(int(limit), KNOWLEDGE_READ_LIMIT)))).fetchall()
        return [dict(zip((*columns, "texts"), row)) for row in rows]

    def observations_from(self, character: str, source_keys: Iterable[str], *,
                          timeout: float = 10.0) -> list[dict[str, Any]]:
        """Her stored observations of these sources (every text each sent),
        oldest first; at most 500 keys are asked for."""
        keys = sorted({str(key) for key in source_keys if key})[:500]
        if not keys:
            return []
        columns = ("id", "first_at", "last_at", "seen", "map", "x", "y", "source_kind",
                   "source_key", "source_name", "attribution", "authored", "text")
        with self._connect(timeout) as db:
            rows = db.execute(
                f"""SELECT {", ".join(columns)} FROM observations
                    WHERE server = ? AND account = ? AND character = ?
                      AND source_key IN ({", ".join("?" for _ in keys)})
                    ORDER BY first_at, id""",
                (self.server, self.account, character.casefold(), *keys)).fetchall()
        return [dict(zip(columns, row)) for row in rows]

    def record_knowledge(self, character: str, row: dict[str, Any], *,
                         caps: dict[str, int], prune_every: int = 50,
                         timeout: float = OBSERVATION_SAVE_TIMEOUT) -> tuple[int, bool]:
        """Store one knowledge row (knowledge.Entry.row()), or raise its
        seen count when the same text came from the same source; returns
        the row id and whether it is new. Every ``prune_every`` new rows
        each kind is cut to its cap, the least recently seen first."""
        folded = character.casefold()
        at = float(row["at"])
        with self._connect(timeout) as db:
            db.execute(
                """INSERT INTO knowledge
                       (server, account, character, kind, source_key, name, origin,
                        map, x, y, first_at, last_at, seen, text_hash, text)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                   ON CONFLICT(server, account, character, kind, source_key, text_hash)
                   DO UPDATE SET seen = seen + 1,
                                 last_at = max(last_at, excluded.last_at),
                                 map = excluded.map, x = excluded.x, y = excluded.y""",
                (self.server, self.account, folded, str(row["kind"]),
                 str(row["source_key"])[:300], str(row.get("name") or "")[:200],
                 str(row.get("origin") or ""), str(row.get("map") or ""),
                 row.get("x"), row.get("y"), at, at, str(row["text_hash"]),
                 str(row["text"])[:OBSERVATION_TEXT_LIMIT]))
            row_id, seen = db.execute(
                """SELECT id, seen FROM knowledge
                   WHERE server = ? AND account = ? AND character = ? AND kind = ?
                     AND source_key = ? AND text_hash = ?""",
                (self.server, self.account, folded, str(row["kind"]),
                 str(row["source_key"])[:300], str(row["text_hash"]))).fetchone()
            if seen == 1:
                self._knowledge_inserts += 1
                if self._knowledge_inserts % max(1, prune_every) == 0:
                    self._prune_knowledge(db, folded, caps)
        return int(row_id), seen == 1

    def _prune_knowledge(self, db: sqlite3.Connection, character: str,
                         caps: dict[str, int]) -> None:
        scope = (self.server, self.account, character)
        for kind, cap in caps.items():
            db.execute(
                """DELETE FROM knowledge WHERE id IN (
                       SELECT id FROM knowledge
                       WHERE server = ? AND account = ? AND character = ? AND kind = ?
                       ORDER BY last_at DESC, id DESC LIMIT -1 OFFSET ?)""",
                (*scope, kind, max(0, int(cap))))

    KNOWLEDGE_COLUMNS = ("id", "kind", "source_key", "name", "origin", "map", "x", "y",
                         "first_at", "last_at", "seen", "text", "read_by", "summary")

    def knowledge(self, character: str, *, kinds: Iterable[str] = (), limit: int = 100,
                  unread_by: str = "", newest_first: bool = True,
                  timeout: float = 10.0) -> list[dict[str, Any]]:
        """Her knowledge rows, most recently seen first (or oldest first);
        ``unread_by``: only rows that reader (a model and prompt version)
        has not read."""
        query = f"""SELECT {", ".join(self.KNOWLEDGE_COLUMNS)} FROM knowledge
                    WHERE server = ? AND account = ? AND character = ?"""
        params: list[Any] = [self.server, self.account, character.casefold()]
        wanted = [str(kind) for kind in kinds]
        if wanted:
            query += f" AND kind IN ({', '.join('?' for _ in wanted)})"
            params.extend(wanted)
        if unread_by:
            query += " AND read_by != ?"
            params.append(unread_by)
        query += (" ORDER BY last_at DESC, id DESC" if newest_first
                  else " ORDER BY first_at, id") + " LIMIT ?"
        params.append(max(1, min(int(limit), KNOWLEDGE_READ_LIMIT)))
        with self._connect(timeout) as db:
            rows = db.execute(query, params).fetchall()
        return [dict(zip(self.KNOWLEDGE_COLUMNS, row)) for row in rows]

    def knowledge_sources(self, character: str, kind: str, *,
                          since: float = 0.0, timeout: float = 10.0) -> set[str]:
        """The source keys of one kind she has knowledge of, seen since."""
        with self._connect(timeout) as db:
            rows = db.execute(
                """SELECT DISTINCT source_key FROM knowledge
                   WHERE server = ? AND account = ? AND character = ? AND kind = ?
                     AND last_at >= ?""",
                (self.server, self.account, character.casefold(), kind,
                 float(since))).fetchall()
        return {str(key) for (key,) in rows}

    def knowledge_counts(self, character: str, *, timeout: float = 10.0) -> dict[str, int]:
        """Stored knowledge rows by kind."""
        with self._connect(timeout) as db:
            rows = db.execute(
                """SELECT kind, count(*) FROM knowledge
                   WHERE server = ? AND account = ? AND character = ?
                   GROUP BY kind""",
                (self.server, self.account, character.casefold())).fetchall()
        return {kind: int(count) for kind, count in rows}

    def mark_knowledge_read(self, character: str, ids: Iterable[int], reader: str, *,
                            summary: str | None = None, timeout: float = 10.0) -> None:
        """Mark rows read by a reader (a model and prompt version), with
        the summary it gave when one is given."""
        scope = (self.server, self.account, character.casefold())
        marked = [int(i) for i in ids]
        if not marked:
            return
        with self._connect(timeout) as db:
            if summary is None:
                db.executemany(
                    """UPDATE knowledge SET read_by = ?
                       WHERE server = ? AND account = ? AND character = ? AND id = ?""",
                    [(reader, *scope, i) for i in marked])
            else:
                db.executemany(
                    """UPDATE knowledge SET read_by = ?, summary = ?
                       WHERE server = ? AND account = ? AND character = ? AND id = ?""",
                    [(reader, str(summary)[:600], *scope, i) for i in marked])

    JOURNAL_COLUMNS = ("key", "kind", "name", "parent", "view", "summary", "text",
                       "model", "notes_hash", "created_at", "updated_at", "revision", "opinion")

    def save_journals(self, character: str, pages: list[dict[str, Any]], *,
                      timeout: float = 10.0) -> None:
        """Write journal pages (journals.py), or write them again: a page's
        first date is kept and its revision goes up. ``was`` is her earlier
        views of it (journals.changed)."""
        with self._connect(timeout) as db:
            db.executemany(
                """INSERT INTO journals
                       (server, account, character, key, kind, name, parent, view,
                        summary, text, model, notes_hash, opinion, was_json,
                        created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(server, account, character, key) DO UPDATE SET
                       kind = excluded.kind, name = excluded.name,
                       parent = excluded.parent, view = excluded.view,
                       summary = excluded.summary, text = excluded.text,
                       model = excluded.model, notes_hash = excluded.notes_hash,
                       opinion = excluded.opinion, was_json = excluded.was_json,
                       updated_at = excluded.updated_at, revision = revision + 1""",
                [(self.server, self.account, character.casefold(),
                  *(str(page[k]) for k in ("key", "kind", "name", "parent", "view",
                                           "summary", "text", "model", "notes_hash")),
                  str(page.get("opinion") or ""),
                  json.dumps(page.get("was") or [], ensure_ascii=False),
                  float(page["at"]), float(page["at"])) for page in pages])

    def tidy_journals(self, character: str, drop: Iterable[str], parents: dict[str, str], *,
                      timeout: float = 10.0) -> None:
        """Delete these journal pages, and put others under another page."""
        scope = self.server, self.account, character.casefold()
        with self._connect(timeout) as db:
            db.executemany(
                """DELETE FROM journals
                   WHERE server = ? AND account = ? AND character = ? AND key = ?""",
                [(*scope, key) for key in drop])
            db.executemany(
                """UPDATE journals SET parent = ?
                   WHERE server = ? AND account = ? AND character = ? AND key = ?""",
                [(parent, *scope, key) for key, parent in parents.items()])

    def journals(self, character: str, *, timeout: float = 10.0) -> list[dict[str, Any]]:
        """Every journal page, by kind and name."""
        with self._connect(timeout) as db:
            rows = db.execute(
                f"""SELECT {", ".join(self.JOURNAL_COLUMNS)}, was_json FROM journals
                    WHERE server = ? AND account = ? AND character = ?
                    ORDER BY kind, name, key""",
                (self.server, self.account, character.casefold())).fetchall()
        return [{**dict(zip(self.JOURNAL_COLUMNS, row)), "was": json.loads(row[-1])}
                for row in rows]

    DIARY_COLUMNS = ("id", "at", "since", "kind", "title", "mood", "text", "model")

    def add_diary(self, character: str, entry: dict[str, Any], *,
                  timeout: float = 10.0) -> int:
        """Add an entry to her diary (diary.py); the newest DIARY_ROWS stay."""
        owner = self.server, self.account, character.casefold()
        with self._connect(timeout) as db:
            added = db.execute(
                """INSERT INTO diary (server, account, character, at, since, kind, title,
                                      mood, text, model, data_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (*owner, float(entry["at"]), float(entry["since"]),
                 *(str(entry[k]) for k in ("kind", "title", "mood", "text", "model")),
                 json.dumps(entry.get("data") or {}, ensure_ascii=False))).lastrowid
            db.execute(
                """DELETE FROM diary WHERE id IN (
                       SELECT id FROM diary WHERE server = ? AND account = ? AND character = ?
                       ORDER BY at DESC, id DESC LIMIT -1 OFFSET ?)""", (*owner, DIARY_ROWS))
        return int(added or 0)

    def diary_count(self, character: str, *, timeout: float = 10.0) -> int:
        with self._connect(timeout) as db:
            return int(db.execute(
                "SELECT count(*) FROM diary WHERE server = ? AND account = ? AND character = ?",
                (self.server, self.account, character.casefold())).fetchone()[0])

    def diary(self, character: str, *, kind: str = "", limit: int = 100,
              timeout: float = 10.0) -> list[dict[str, Any]]:
        """Her diary's entries, the newest first; ``kind`` for one kind."""
        with self._connect(timeout) as db:
            rows = db.execute(
                f"""SELECT {", ".join(self.DIARY_COLUMNS)}, data_json FROM diary
                    WHERE server = ? AND account = ? AND character = ? AND (? = '' OR kind = ?)
                    ORDER BY at DESC, id DESC LIMIT ?""",
                (self.server, self.account, character.casefold(), kind, kind,
                 max(1, min(int(limit), DIARY_ROWS)))).fetchall()
        return [{**json.loads(row[-1]), **dict(zip(self.DIARY_COLUMNS, row))} for row in rows]

    THOUGHT_COLUMNS = ("id", "at", "about", "mood", "text", "model")

    def add_thought(self, character: str, thought: dict[str, Any], *,
                    timeout: float = 10.0) -> None:
        """Keep a thought (thoughts.py); the newest THOUGHT_ROWS stay."""
        owner = self.server, self.account, character.casefold()
        with self._connect(timeout) as db:
            db.execute(
                """INSERT INTO thoughts (server, account, character, at, about, mood, text, model)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (*owner, float(thought["at"]),
                 *(str(thought[k]) for k in ("about", "mood", "text", "model"))))
            db.execute(
                """DELETE FROM thoughts WHERE id IN (
                       SELECT id FROM thoughts WHERE server = ? AND account = ? AND character = ?
                       ORDER BY at DESC, id DESC LIMIT -1 OFFSET ?)""", (*owner, THOUGHT_ROWS))

    def thoughts(self, character: str, *, limit: int = 200,
                 timeout: float = 10.0) -> list[dict[str, Any]]:
        """Her thoughts, the newest first."""
        with self._connect(timeout) as db:
            rows = db.execute(
                f"""SELECT {", ".join(self.THOUGHT_COLUMNS)} FROM thoughts
                    WHERE server = ? AND account = ? AND character = ?
                    ORDER BY at DESC, id DESC LIMIT ?""",
                (self.server, self.account, character.casefold(),
                 max(1, min(int(limit), THOUGHT_ROWS)))).fetchall()
        return [dict(zip(self.THOUGHT_COLUMNS, row)) for row in rows]

    PICTURE_COLUMNS = ("key", "kind", "at", "words", "file", "model", "drawn_at", "tries",
                       "recipe", "old_file")

    def save_picture(self, character: str, picture: dict[str, Any], *,
                     timeout: float = 10.0) -> None:
        """Keep the words a picture (pictures.py) is to be drawn from, and
        the file of the one drawn before (``old_file``) until it is."""
        with self._connect(timeout) as db:
            db.execute(
                """INSERT INTO pictures (server, account, character, key, kind, at, words, file,
                                         recipe)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (server, account, character, key) DO UPDATE SET
                       old_file = CASE WHEN drawn_at IS NULL THEN old_file ELSE file END,
                       at = excluded.at, words = excluded.words, file = excluded.file,
                       recipe = excluded.recipe, model = '', drawn_at = NULL, tries = 0""",
                (self.server, self.account, character.casefold(), str(picture["key"]),
                 str(picture["kind"]), float(picture["at"]), str(picture["words"]),
                 str(picture["file"]), int(picture["recipe"])))

    def pictures(self, character: str, *, timeout: float = 10.0) -> dict[str, dict[str, Any]]:
        """Her pictures by key, drawn or not, the oldest words first."""
        with self._connect(timeout) as db:
            rows = db.execute(
                f"""SELECT {", ".join(self.PICTURE_COLUMNS)} FROM pictures
                    WHERE server = ? AND account = ? AND character = ? ORDER BY at""",
                (self.server, self.account, character.casefold())).fetchall()
        return {row[0]: dict(zip(self.PICTURE_COLUMNS, row)) for row in rows}

    def picture_failed(self, character: str, key: str, *, timeout: float = 10.0) -> None:
        with self._connect(timeout) as db:
            db.execute(
                """UPDATE pictures SET tries = tries + 1
                   WHERE server = ? AND account = ? AND character = ? AND key = ?""",
                (self.server, self.account, character.casefold(), key))

    def picture_drawn(self, character: str, key: str, at: float, model: str, *,
                      timeout: float = 10.0) -> None:
        with self._connect(timeout) as db:
            db.execute(
                """UPDATE pictures SET drawn_at = ?, model = ?
                   WHERE server = ? AND account = ? AND character = ? AND key = ?""",
                (at, model, self.server, self.account, character.casefold(), key))

    def drop_pictures(self, character: str, keys: Iterable[str], *,
                      timeout: float = 10.0) -> None:
        with self._connect(timeout) as db:
            db.executemany(
                """DELETE FROM pictures
                   WHERE server = ? AND account = ? AND character = ? AND key = ?""",
                [(self.server, self.account, character.casefold(), key) for key in keys])

    LEAD_COLUMNS = ("id", "kind", "subject", "detail", "map", "knowledge_id", "model",
                    "created_at", "updated_at", "status", "note", "read_as")

    def record_lead(self, character: str, lead: dict[str, Any], *, cap: int,
                    timeout: float = 10.0) -> tuple[int, bool]:
        """Store one lead, or refresh one with the same kind and subject
        (its detail, map and source updated, its status kept); at most
        ``cap`` leads, the least recently updated closed ones evicted first,
        then the oldest. Returns its id and whether it is new."""
        folded = character.casefold()
        now = float(lead.get("at") or time.time())
        with self._connect(timeout) as db:
            existing = db.execute(
                """SELECT id FROM knowledge_leads
                   WHERE server = ? AND account = ? AND character = ? AND kind = ?
                     AND subject = ?""",
                (self.server, self.account, folded, str(lead["kind"]),
                 str(lead["subject"])[:200])).fetchone()
            if existing:
                db.execute(
                    # Other words may name what the old ones did not.
                    """UPDATE knowledge_leads
                       SET read_as = CASE WHEN detail = ? THEN read_as END,
                           detail = ?, map = ?, knowledge_id = ?, model = ?, updated_at = ?
                       WHERE id = ?""",
                    (*[str(lead.get("detail") or "")[:400]] * 2, str(lead.get("map") or ""),
                     lead.get("knowledge_id"), str(lead.get("model") or ""), now,
                     int(existing[0])))
                return int(existing[0]), False
            cursor = db.execute(
                """INSERT INTO knowledge_leads
                       (server, account, character, kind, subject, detail, map,
                        knowledge_id, model, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (self.server, self.account, folded, str(lead["kind"]),
                 str(lead["subject"])[:200], str(lead.get("detail") or "")[:400],
                 str(lead.get("map") or ""), lead.get("knowledge_id"),
                 str(lead.get("model") or ""), now, now))
            db.execute(
                """DELETE FROM knowledge_leads WHERE id IN (
                       SELECT id FROM knowledge_leads
                       WHERE server = ? AND account = ? AND character = ?
                       ORDER BY status = 'open' DESC, updated_at DESC, id DESC
                       LIMIT -1 OFFSET ?)""",
                (self.server, self.account, folded, max(1, int(cap))))
            return int(cursor.lastrowid), True

    def drop_stale_leads(self, character: str, knowledge_id: int, model: str, *,
                         timeout: float = 10.0) -> None:
        """Forget one text's leads from another reader than ``model`` (a
        model and prompt version) that she never took up."""
        with self._connect(timeout) as db:
            db.execute(
                """DELETE FROM knowledge_leads
                   WHERE server = ? AND account = ? AND character = ?
                     AND knowledge_id = ? AND model != ?
                     AND status IN ('open', 'unresolved')""",
                (self.server, self.account, character.casefold(), int(knowledge_id),
                 str(model)))

    def leads(self, character: str, *, status: str = "", limit: int = 100,
              timeout: float = 10.0) -> list[dict[str, Any]]:
        """Her leads, most recently updated first; one status, or all. Each
        has the kind and name of the text it came from (None once that text
        is no longer kept); its ``map`` is where she was when she read it
        (knowledge.placed says whether it belongs there)."""
        query = f"""SELECT {", ".join("l." + column for column in self.LEAD_COLUMNS)},
                           k.kind, k.name
                    FROM knowledge_leads l LEFT JOIN knowledge k ON k.id = l.knowledge_id
                    WHERE l.server = ? AND l.account = ? AND l.character = ?"""
        params: list[Any] = [self.server, self.account, character.casefold()]
        if status:
            query += " AND l.status = ?"
            params.append(status)
        query += " ORDER BY l.updated_at DESC, l.id DESC LIMIT ?"
        params.append(max(1, min(int(limit), 1000)))
        columns = (*self.LEAD_COLUMNS, "source_kind", "source_name")
        with self._connect(timeout) as db:
            rows = db.execute(query, params).fetchall()
        return [dict(zip(columns, row)) for row in rows]

    def set_lead_status(self, character: str, lead_id: int, status: str, note: str = "", *,
                        timeout: float = 10.0) -> None:
        self.set_leads_status(character, [(lead_id, status, note)], timeout=timeout)

    def set_leads_status(self, character: str, updates, *,
                         timeout: float = 10.0) -> None:
        """Several leads' statuses, ``(id, status, note)`` each, in one write."""
        now = time.time()
        rows = [(status, str(note)[:200], now, self.server, self.account,
                 character.casefold(), int(lead_id)) for lead_id, status, note in updates]
        if not rows:
            return
        with self._connect(timeout) as db:
            db.executemany(
                """UPDATE knowledge_leads SET status = ?, note = ?, updated_at = ?
                   WHERE server = ? AND account = ? AND character = ? AND id = ?""",
                rows)

    def set_leads_read_as(self, character: str, readings, *,
                          timeout: float = 10.0) -> None:
        """What leads mean, ``(id, name)`` each: a map or an NPC, or "" for
        none. An unresolved lead that now has a name is open again."""
        rows = [(name, name, name, self.server, self.account, character.casefold(),
                 int(lead_id)) for lead_id, name in readings]
        if not rows:
            return
        with self._connect(timeout) as db:
            db.executemany(
                """UPDATE knowledge_leads SET read_as = ?,
                          note = CASE WHEN status = 'unresolved' AND ? != ''
                                      THEN '' ELSE note END,
                          status = CASE WHEN status = 'unresolved' AND ? != ''
                                        THEN 'open' ELSE status END
                   WHERE server = ? AND account = ? AND character = ? AND id = ?""",
                rows)

    def observation_counts(self, character: str, *,
                           timeout: float = 10.0) -> dict[str, int]:
        """Stored observations by source kind."""
        with self._connect(timeout) as db:
            rows = db.execute(
                """SELECT source_kind, count(*) FROM observations
                   WHERE server = ? AND account = ? AND character = ?
                   GROUP BY source_kind""",
                (self.server, self.account, character.casefold())).fetchall()
        return {kind: int(count) for kind, count in rows}

    def observation_id(self, character: str, source_key: str, digest: str, *,
                       timeout: float = FACT_SAVE_TIMEOUT) -> int | None:
        """The id of the observation of this text from this source, if kept."""
        with self._connect(timeout) as db:
            row = db.execute(
                """SELECT id FROM observations
                   WHERE server = ? AND account = ? AND character = ?
                     AND source_key = ? AND text_hash = ?""",
                (self.server, self.account, character.casefold(), source_key,
                 digest)).fetchone()
        return None if row is None else int(row[0])

    def record_fact(self, character: str, row: dict[str, Any], *,
                    timeout: float = FACT_SAVE_TIMEOUT) -> tuple[int, bool]:
        """Store one fact (``Fact.row()``), or refresh the same (kind, subject,
        value): the higher confidence wins, a confirmation confirms (also a
        refuted fact), the first observation stays its source, and a later
        expiry and non-empty inputs replace the stored ones. Returns the row
        id and whether the fact is new."""
        folded = character.casefold()
        with self._connect(timeout) as db:
            return self._upsert_fact(db, folded, row)

    def _upsert_fact(self, db: sqlite3.Connection, folded: str,
                     row: dict[str, Any]) -> tuple[int, bool]:
        at = float(row["at"])
        key = (self.server, self.account, folded, str(row["kind"]),
               str(row["subject"]), str(row["value"]))
        existing = db.execute(
            """SELECT id, parser FROM facts WHERE server = ? AND account = ? AND character = ?
                 AND kind = ? AND subject = ? AND value = ?""", key).fetchone()
        confidence, status = float(row["confidence"]), str(row["status"])
        created = existing is None
        if str(row["parser"]).startswith(HYPOTHESIS_PREFIX):
            # A hypothesis (interpreter.py) is capped, never confirmed, and
            # never relabels a fact a deterministic parser stated.
            if existing is not None and not str(existing[1]).startswith(HYPOTHESIS_PREFIX):
                return int(existing[0]), False
            confidence, status = min(confidence, HYPOTHESIS_CONFIDENCE), "candidate"
        written = db.execute(
            """INSERT INTO facts
                   (server, account, character, kind, subject, value, confidence,
                    status, observation_id, parser, detail, inputs, created_at,
                    updated_at, expires_at, knowledge_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(server, account, character, kind, subject, value)
               DO UPDATE SET
                   -- Hypotheses (parser llm/...): a deterministic fact keeps
                   -- its parser and confidence against one, and replaces
                   -- one's confidence, source and detail; otherwise the
                   -- higher confidence wins and the first source stays.
                   confidence = CASE
                       WHEN substr(parser, 1, 4) != 'llm/'
                            AND substr(excluded.parser, 1, 4) = 'llm/' THEN confidence
                       WHEN substr(parser, 1, 4) = 'llm/'
                            AND substr(excluded.parser, 1, 4) != 'llm/'
                            THEN excluded.confidence
                       ELSE max(confidence, excluded.confidence) END,
                   status = CASE WHEN excluded.status = 'confirmed'
                                 THEN 'confirmed' ELSE status END,
                   observation_id = CASE
                       WHEN substr(parser, 1, 4) = 'llm/'
                            AND substr(excluded.parser, 1, 4) != 'llm/'
                            THEN coalesce(excluded.observation_id, observation_id)
                       WHEN knowledge_id IS NOT NULL THEN observation_id
                       ELSE coalesce(observation_id, excluded.observation_id) END,
                   -- One source a fact: a reading, or an NPC's talk.
                   knowledge_id = CASE
                       WHEN substr(parser, 1, 4) = 'llm/'
                            AND substr(excluded.parser, 1, 4) != 'llm/'
                            AND excluded.observation_id IS NOT NULL THEN NULL
                       WHEN observation_id IS NOT NULL THEN knowledge_id
                       ELSE coalesce(knowledge_id, excluded.knowledge_id) END,
                   parser = CASE
                       WHEN substr(parser, 1, 4) != 'llm/'
                            AND substr(excluded.parser, 1, 4) = 'llm/' THEN parser
                       ELSE excluded.parser END,
                   detail = CASE
                       WHEN substr(parser, 1, 4) = 'llm/'
                            AND substr(excluded.parser, 1, 4) != 'llm/'
                            THEN excluded.detail
                       WHEN detail = '' THEN excluded.detail ELSE detail END,
                   inputs = CASE WHEN excluded.inputs = '' THEN inputs
                                 ELSE excluded.inputs END,
                   updated_at = max(updated_at, excluded.updated_at),
                   expires_at = CASE WHEN excluded.expires_at IS NULL THEN expires_at
                                     ELSE max(coalesce(expires_at, 0), excluded.expires_at)
                                END
               -- And a hypothesis never touches a deterministic fact at all
               -- (the Python check above, again inside the statement).
               WHERE NOT (substr(facts.parser, 1, 4) != 'llm/'
                          AND substr(excluded.parser, 1, 4) = 'llm/')""",
            (*key, confidence, status,
             row.get("observation_id"), str(row["parser"]),
             str(row.get("detail") or ""), str(row.get("inputs") or ""), at, at,
             row.get("expires_at"), row.get("knowledge_id")))
        (row_id,) = db.execute(
            """SELECT id FROM facts WHERE server = ? AND account = ? AND character = ?
                 AND kind = ? AND subject = ? AND value = ?""", key).fetchone()
        # A hypothesis that raced a parser's write and met the guard changed
        # nothing: it is not new.
        created = created and written.rowcount > 0
        if created:
            self._fact_inserts += 1
            if self._fact_inserts % FACT_PRUNE_EVERY == 0:
                self._prune_facts(db, folded)
        return int(row_id), created

    def _prune_facts(self, db: sqlite3.Connection, character: str) -> None:
        """Evict the least recently updated facts over the cap: hypotheses
        first, then deterministic candidates, then confirmed facts."""
        scope = (self.server, self.account, character)
        (count,) = db.execute(
            """SELECT count(*) FROM facts
               WHERE server = ? AND account = ? AND character = ?""", scope).fetchone()
        excess = count - FACT_ROW_LIMIT
        if excess > 0:
            db.execute(
                """DELETE FROM facts WHERE id IN (
                       SELECT id FROM facts
                       WHERE server = ? AND account = ? AND character = ?
                       ORDER BY status = 'confirmed', substr(parser, 1, 4) != 'llm/',
                                updated_at, id LIMIT ?)""",
                (*scope, excess))

    def facts(self, character: str, *, limit: int = 100, kind: str = "",
              status: str = "", include_hypotheses: bool = False,
              timeout: float = 10.0) -> list[dict[str, Any]]:
        """Her most recently updated facts, newest first, each with the map,
        source name, kind and key of the observation (or, for a hypothesis,
        the NPC talk) it came from. The interpreter's
        hypotheses (facts.HYPOTHESIS_PREFIX) are left out unless
        ``include_hypotheses``: only the dashboard asks for them."""
        query = f"""SELECT {", ".join("f." + column for column in FACT_COLUMNS)},
                           coalesce(o.map, k.map), coalesce(o.source_name, k.name),
                           coalesce(o.source_kind, k.kind),
                           coalesce(o.source_key, k.source_key)
                    FROM facts f LEFT JOIN observations o ON o.id = f.observation_id
                                 LEFT JOIN knowledge k ON k.id = f.knowledge_id
                    WHERE f.server = ? AND f.account = ? AND f.character = ?"""
        params: list[Any] = [self.server, self.account, character.casefold()]
        if not include_hypotheses:
            query += " AND substr(f.parser, 1, 4) != 'llm/'"
        if kind:
            query += " AND f.kind = ?"
            params.append(kind)
        if status:
            query += " AND f.status = ?"
            params.append(status)
        query += " ORDER BY f.updated_at DESC, f.id DESC LIMIT ?"
        params.append(max(1, min(int(limit), KNOWLEDGE_READ_LIMIT)))
        columns = (*FACT_COLUMNS, "map", "source_name", "source_kind", "source_key")
        with self._connect(timeout) as db:
            rows = db.execute(query, params).fetchall()
        return [dict(zip(columns, row)) for row in rows]

    def hypotheses(self, character: str, *, kind: str = "", subject: str = "",
                   limit: int = 100, timeout: float = 10.0) -> list[dict[str, Any]]:
        """The interpreter's hypotheses (interpreter.py, 4.3.3), newest
        first, as ``facts`` rows: ``parser`` is "llm/<model>/<prompt
        version>", ``confidence`` at most facts.HYPOTHESIS_CONFIDENCE and
        ``status`` "candidate". The one reader meant for them is a ranking
        of which lock, lever or door to try first (F7), where they add a
        small capped weight below any deterministic fact. Nothing that opens
        a route, files feedback, fights or judges a hint's clarity reads
        them."""
        query = f"""SELECT {", ".join("f." + column for column in FACT_COLUMNS)},
                           coalesce(o.map, k.map), coalesce(o.source_name, k.name)
                    FROM facts f LEFT JOIN observations o ON o.id = f.observation_id
                                 LEFT JOIN knowledge k ON k.id = f.knowledge_id
                    WHERE f.server = ? AND f.account = ? AND f.character = ?
                      AND substr(f.parser, 1, 4) = 'llm/'"""
        params: list[Any] = [self.server, self.account, character.casefold()]
        if kind:
            query += " AND f.kind = ?"
            params.append(kind)
        if subject:
            query += " AND f.subject = ?"
            params.append(subject)
        query += " ORDER BY f.updated_at DESC, f.id DESC LIMIT ?"
        params.append(max(1, min(int(limit), 1000)))
        columns = (*FACT_COLUMNS, "map", "source_name")
        with self._connect(timeout) as db:
            rows = db.execute(query, params).fetchall()
        return [dict(zip(columns, row)) for row in rows]

    # The interpreter's reads and writes (interpreter.py): it runs on its own
    # thread, and each call opens its own connection like every other.

    def interpretation_candidates(self, character: str, tag: str, kinds: Iterable[str], *,
                                  limit: int = 50, timeout: float = 10.0) -> list[int]:
        """Ids of her readings the interpreter ``tag`` may still read, newest
        first: authored, of these source kinds, read by the current parser
        set (facts.VERSION), no deterministic fact cites them, and not yet
        answered under ``tag``."""
        kinds = sorted({str(kind) for kind in kinds})
        if not kinds:
            return []
        with self._connect(timeout) as db:
            rows = db.execute(
                f"""SELECT o.id FROM observations o
                    WHERE o.server = ? AND o.account = ? AND o.character = ?
                      {self._interpretable("o", len(kinds))}
                    ORDER BY o.last_at DESC, o.id DESC LIMIT ?""",
                (self.server, self.account, character.casefold(), FACTS_VERSION,
                 tag, *kinds, max(1, min(int(limit), 1000)))).fetchall()
        return [int(row[0]) for row in rows]

    def interpretation_input(self, character: str, observation_id: int, tag: str,
                             kinds: Iterable[str], *, timeout: float = 10.0
                             ) -> dict[str, Any] | None:
        """The reading ``observation_id`` if the interpreter ``tag`` may read
        it now (``interpretation_candidates``), else None."""
        kinds = sorted({str(kind) for kind in kinds})
        if not kinds:
            return None
        columns = ("id", "source_kind", "source_key", "source_name", "authored", "text")
        with self._connect(timeout) as db:
            row = db.execute(
                f"""SELECT {", ".join("o." + column for column in columns)}
                    FROM observations o
                    WHERE o.server = ? AND o.account = ? AND o.character = ? AND o.id = ?
                      {self._interpretable("o", len(kinds))}""",
                (self.server, self.account, character.casefold(), int(observation_id),
                 FACTS_VERSION, tag, *kinds)).fetchone()
        return None if row is None else dict(zip(columns, row))

    @staticmethod
    def _interpretable(alias: str, kinds: int) -> str:
        return f"""AND {alias}.authored = 1 AND {alias}.facts_version = ?
                   AND coalesce({alias}.interpreted_by, '') != ?
                   AND {alias}.source_kind IN ({", ".join("?" for _ in range(kinds))})
                   AND NOT EXISTS (SELECT 1 FROM facts f
                                   WHERE f.observation_id = {alias}.id
                                     AND substr(f.parser, 1, 4) != 'llm/')"""

    def talk_candidates(self, character: str, tag: str, *, limit: int = 50,
                        timeout: float = 10.0) -> list[int]:
        """Ids of the NPC talk she keeps as knowledge (knowledge.py) that the
        interpreter ``tag`` has not answered, newest first."""
        if limit < 1:
            return []
        with self._connect(timeout) as db:
            rows = db.execute(
                """SELECT id FROM knowledge
                   WHERE server = ? AND account = ? AND character = ? AND kind = 'npc'
                     AND coalesce(interpreted_by, '') != ?
                   ORDER BY last_at DESC, id DESC LIMIT ?""",
                (self.server, self.account, character.casefold(), tag,
                 min(int(limit), 1000))).fetchall()
        return [int(row[0]) for row in rows]

    def talk_input(self, character: str, knowledge_id: int, tag: str, *,
                   timeout: float = 10.0) -> dict[str, Any] | None:
        """That talk as ``interpretation_input`` gives a reading, if the
        interpreter ``tag`` may read it now, else None."""
        with self._connect(timeout) as db:
            row = db.execute(
                """SELECT id, kind, source_key, name, text FROM knowledge
                   WHERE server = ? AND account = ? AND character = ? AND id = ?
                     AND kind = 'npc' AND coalesce(interpreted_by, '') != ?""",
                (self.server, self.account, character.casefold(), int(knowledge_id),
                 tag)).fetchone()
        return None if row is None else dict(zip(
            ("id", "source_kind", "source_key", "source_name", "text"), row))

    def record_interpretation(self, character: str, observation_id: int, tag: str,
                              facts: list[dict[str, Any]] = (), *, talk: bool = False,
                              timeout: float = 10.0) -> list[tuple[int, bool]]:
        """Mark a reading answered by the interpreter ``tag`` and store the
        hypotheses (``Fact.row()``, parser ``tag``) it gave, citing it, in
        one transaction. With ``talk`` the id is a knowledge row's
        (``talk_candidates``). Rows whose parser is not ``tag`` are refused."""
        table, source = (("knowledge", "knowledge_id") if talk
                         else ("observations", "observation_id"))
        folded = character.casefold()
        if any(str(fact.get("parser")) != tag for fact in facts) or \
                not tag.startswith(HYPOTHESIS_PREFIX):
            raise ValueError("interpretations store only their own hypotheses")
        with self._connect(timeout) as db:
            updated = db.execute(
                f"""UPDATE {table} SET interpreted_by = ?
                   WHERE server = ? AND account = ? AND character = ? AND id = ?""",
                (tag, self.server, self.account, folded, int(observation_id))).rowcount
            if not updated:
                return []
            return [self._upsert_fact(db, folded, {**fact, source: int(observation_id)})
                    for fact in facts]

    def fact_counts(self, character: str, *, hypotheses: bool = False,
                    timeout: float = 10.0) -> dict[str, int]:
        """Stored facts by kind: the deterministic ones, or with
        ``hypotheses`` only the interpreter's."""
        with self._connect(timeout) as db:
            rows = db.execute(
                f"""SELECT kind, count(*) FROM facts
                    WHERE server = ? AND account = ? AND character = ?
                      AND substr(parser, 1, 4) {"=" if hypotheses else "!="} 'llm/'
                    GROUP BY kind""",
                (self.server, self.account, character.casefold())).fetchall()
        return {kind: int(count) for kind, count in rows}

    def tile_facts(self, character: str, *, now: float, inputs: str,
                   timeout: float = 10.0) -> list[tuple[str, str, float]]:
        """Her confirmed, unexpired tile-property facts recorded under these
        ``inputs`` (the content revision), as (subject, value, updated_at)."""
        with self._connect(timeout) as db:
            rows = db.execute(
                """SELECT subject, value, updated_at FROM facts
                   WHERE server = ? AND account = ? AND character = ?
                     AND kind = 'tile-property' AND status = 'confirmed'
                     AND substr(parser, 1, 4) != 'llm/'
                     AND expires_at > ? AND inputs = ?
                   ORDER BY updated_at DESC LIMIT ?""",
                (self.server, self.account, character.casefold(), float(now),
                 inputs, FACT_ROW_LIMIT)).fetchall()
        return [(str(subject), str(value), float(at)) for subject, value, at in rows]

    def record_choice(self, character: str, record: dict[str, Any], *,
                      timeout: float = CHOICE_SAVE_TIMEOUT) -> int:
        """Store one settled choice (choices.ChoiceBroker's record)."""
        folded = character.casefold()
        values = (float(record["at"]), str(record["kind"]), str(record["key"]),
                  json.dumps(record.get("options") or [], separators=(",", ":")),
                  str(record["rules_pick"]), str(record.get("model_pick") or ""),
                  str(record["pick"]), str(record["source"]), str(record.get("reason") or ""),
                  str(record.get("did") or ""), record.get("latency"),
                  str(record.get("cause") or ""), int(bool(record.get("overridden"))),
                  str(record.get("override_id") or ""))
        with self._connect(timeout) as db:
            cursor = db.execute(
                f"""INSERT INTO choices (server, account, character,
                        {", ".join(CHOICE_COLUMNS[1:])})
                    VALUES (?, ?, ?, {", ".join("?" * (len(CHOICE_COLUMNS) - 1))})""",
                (self.server, self.account, folded, *values))
            # Per character: one character's writes never prune another's late.
            counts = self.__dict__.setdefault("_choice_inserts_by", {})
            counts[folded] = counts.get(folded, 0) + 1
            if counts[folded] % CHOICE_PRUNE_EVERY == 0:
                db.execute(
                    """DELETE FROM choices WHERE id IN (
                           SELECT id FROM choices
                           WHERE server = ? AND account = ? AND character = ?
                           ORDER BY at DESC, id DESC LIMIT -1 OFFSET ?)""",
                    (self.server, self.account, folded, CHOICE_ROW_LIMIT))
        return int(cursor.lastrowid)

    def choices(self, character: str, *, limit: int = 50, kind: str | None = None,
                timeout: float = 10.0) -> list[dict[str, Any]]:
        """Her most recent choices, newest first."""
        query = f"""SELECT {", ".join(CHOICE_COLUMNS)} FROM choices
                    WHERE server = ? AND account = ? AND character = ?"""
        params: list[Any] = [self.server, self.account, character.casefold()]
        if kind is not None:
            query += " AND kind = ?"
            params.append(kind)
        query += " ORDER BY at DESC, id DESC LIMIT ?"
        params.append(max(1, min(int(limit), CHOICE_ROW_LIMIT)))
        with self._connect(timeout) as db:
            rows = db.execute(query, params).fetchall()
        found = []
        for row in rows:
            item = dict(zip(CHOICE_COLUMNS, row))
            item["options"] = json.loads(item.pop("options_json") or "[]")
            item["overridden"] = bool(item["overridden"])
            found.append(item)
        return found

    def record_fight(self, character: str, row: dict[str, Any], *,
                     timeout: float = FIGHT_SAVE_TIMEOUT) -> int:
        """Store one fight (``terrain.Fight.row()``); returns its id.
        ``timeout`` bounds the wait for a locked database."""
        folded = character.casefold()
        values = tuple(row[column] for column in FIGHT_COLUMNS[1:])
        with self._connect(timeout) as db:
            cursor = db.execute(
                f"""INSERT INTO fight_positions
                        (server, account, character, {", ".join(FIGHT_COLUMNS[1:])})
                    VALUES (?, ?, ?, {", ".join("?" * (len(FIGHT_COLUMNS) - 1))})""",
                (self.server, self.account, folded, *values))
            self._fight_inserts += 1
            if self._fight_inserts % FIGHT_PRUNE_EVERY == 0:
                db.execute(
                    """DELETE FROM fight_positions WHERE id IN (
                           SELECT id FROM fight_positions
                           WHERE server = ? AND account = ? AND character = ?
                           ORDER BY ended DESC, id DESC LIMIT -1 OFFSET ?)""",
                    (self.server, self.account, folded, FIGHT_ROW_LIMIT))
        return int(cursor.lastrowid)

    def fights(self, character: str, *, limit: int = 100, since: float | None = None,
               timeout: float = 10.0) -> list[dict[str, Any]]:
        """Her most recent fights, newest first; with ``since``, only those
        that ended then or later."""
        query = f"""SELECT {", ".join(FIGHT_COLUMNS)} FROM fight_positions
                    WHERE server = ? AND account = ? AND character = ?"""
        params: list[Any] = [self.server, self.account, character.casefold()]
        if since is not None:
            query += " AND ended >= ?"
            params.append(float(since))
        query += " ORDER BY ended DESC, id DESC LIMIT ?"
        params.append(max(1, min(int(limit), FIGHT_ROW_LIMIT)))
        with self._connect(timeout) as db:
            rows = db.execute(query, params).fetchall()
        return [dict(zip(FIGHT_COLUMNS, row)) for row in rows]

    def fight_buckets(self, character: str, *, now: float, days: int = 60,
                      timeout: float = 10.0) -> list[dict[str, Any]]:
        """Her fights of the last ``days`` days summed per feature, peak
        attackers (0, 1, 2, 3 for three or more), ranged monsters in view
        or not, and whole days of age: a few hundred rows at most, however
        many fights are kept."""
        with self._connect(timeout) as db:
            rows = db.execute(
                """SELECT feature, min(3, max(0, peak_attackers)), ranged_attackers > 0,
                          CAST((? - ended) / 86400 AS INTEGER) AS age,
                          count(*), sum(max(0, seconds)), sum(max(0, damage_taken)),
                          sum(outcome = 'died')
                   FROM fight_positions
                   WHERE server = ? AND account = ? AND character = ? AND ended >= ?
                   GROUP BY 1, 2, 3, 4""",
                (float(now), self.server, self.account, character.casefold(),
                 float(now) - days * 86400.0)).fetchall()
        return [{"feature": feature, "attackers": int(attackers), "ranged": bool(ranged),
                 "age_days": max(0, int(age)), "fights": int(count),
                 "seconds": float(seconds or 0.0), "damage": float(damage or 0.0),
                 "deaths": int(deaths or 0)}
                for feature, attackers, ranged, age, count, seconds, damage, deaths in rows]

    def fights_by_map(self, character: str, *,
                      timeout: float = 10.0) -> dict[str, dict[str, int]]:
        """Her kept fights on each map: "fights", and one count an outcome."""
        with self._connect(timeout) as db:
            rows = db.execute(
                """SELECT map, outcome, count(*) FROM fight_positions
                   WHERE server = ? AND account = ? AND character = ?
                   GROUP BY 1, 2""",
                (self.server, self.account, character.casefold())).fetchall()
        found: dict[str, dict[str, int]] = {}
        for path, outcome, count in rows:
            one = found.setdefault(path, {"fights": 0})
            one["fights"] += int(count)
            one[outcome] = one.get(outcome, 0) + int(count)
        return found

    def fight_count(self, character: str, *, timeout: float = 10.0) -> int:
        """Stored fights."""
        with self._connect(timeout) as db:
            (count,) = db.execute(
                """SELECT count(*) FROM fight_positions
                   WHERE server = ? AND account = ? AND character = ?""",
                (self.server, self.account, character.casefold())).fetchone()
        return int(count)
    def record_owner_observation(self, character: str, row: dict[str, Any], *,
                                 timeout: float = OWNER_OBSERVATION_SAVE_TIMEOUT) -> int:
        """Store one watched engagement (``owner_watch.Engagement.row()``)
        under her own ``character``; returns its id."""
        folded = character.casefold()
        values = tuple(row[column] for column in OWNER_OBSERVATION_COLUMNS[1:])
        with self._connect(timeout) as db:
            cursor = db.execute(
                f"""INSERT INTO owner_observations
                        (server, account, character,
                         {", ".join(OWNER_OBSERVATION_COLUMNS[1:])})
                    VALUES (?, ?, ?, {", ".join("?" * (len(OWNER_OBSERVATION_COLUMNS) - 1))})""",
                (self.server, self.account, folded, *values))
            self._owner_observation_inserts += 1
            if self._owner_observation_inserts % OWNER_OBSERVATION_PRUNE_EVERY == 0:
                db.execute(
                    """DELETE FROM owner_observations
                       WHERE server = ? AND account = ? AND character = ? AND ended < ?""",
                    (self.server, self.account, folded,
                     float(row["ended"]) - OWNER_OBSERVATION_RETENTION_SECONDS))
                db.execute(
                    """DELETE FROM owner_observations WHERE id IN (
                           SELECT id FROM owner_observations
                           WHERE server = ? AND account = ? AND character = ?
                           ORDER BY ended DESC, id DESC LIMIT -1 OFFSET ?)""",
                    (self.server, self.account, folded, OWNER_OBSERVATION_ROW_LIMIT))
        return int(cursor.lastrowid)

    def owner_observations(self, character: str, *, limit: int = 50,
                           timeout: float = 10.0) -> list[dict[str, Any]]:
        """Her most recent watched engagements, newest first; ``kinds`` is
        the decoded list of [kind, level band]."""
        with self._connect(timeout) as db:
            rows = db.execute(
                f"""SELECT {", ".join(OWNER_OBSERVATION_COLUMNS)} FROM owner_observations
                    WHERE server = ? AND account = ? AND character = ?
                    ORDER BY ended DESC, id DESC LIMIT ?""",
                (self.server, self.account, character.casefold(),
                 max(1, min(int(limit), OWNER_OBSERVATION_ROW_LIMIT)))).fetchall()
        result = []
        for values in rows:
            row = dict(zip(OWNER_OBSERVATION_COLUMNS, values))
            try:
                kinds = json.loads(row.pop("kinds_json") or "[]")
            except ValueError:
                kinds = []
            row["kinds"] = kinds if isinstance(kinds, list) else []
            result.append(row)
        return result

    def owner_observation_count(self, character: str, *, timeout: float = 10.0) -> int:
        """Stored watched engagements."""
        with self._connect(timeout) as db:
            (count,) = db.execute(
                """SELECT count(*) FROM owner_observations
                   WHERE server = ? AND account = ? AND character = ?""",
                (self.server, self.account, character.casefold())).fetchone()
        return int(count)

    def record_feedback(self, character: str, *, fingerprint: str, repo: str, kind: str,
                        subject: str, at: float, occurrence: str,
                        build: Callable[..., dict[str, Any]],
                        timeout: float = FEEDBACK_SAVE_TIMEOUT,
                        version: str = "") -> tuple[int, bool]:
        """Start a draft for ``fingerprint`` or count another occurrence of it,
        in one transaction (feedback.note).

        An ``occurrence`` key already counted (among the newest
        ``FEEDBACK_OCCURRENCE_KEYS``) adds no occurrence; an empty key always
        adds one. ``days`` is the number of distinct UTC dates of counted
        occurrences, whatever order they arrive in. ``build(stored_evidence,
        occurrences, days, first_seen, last_seen)`` returns the title, body,
        evidence, labels and type; it is called for a new draft and, for a
        new issue whose text the owner did not edit, in every status of
        ``FEEDBACK_RENDER_STATUSES`` (the filer sends a filed item's new text
        to its issue). Any other item (being checked or filed, a comment,
        edited, rejected, a duplicate, closed) only gains occurrences. A
        ``fixed`` item (its issue closed as completed) starts over as a new
        draft, linked to that issue, when ``version`` (this occurrence's
        relevant component version) is newer than the one the issue was
        fixed in; otherwise it only counts.
        ``build`` checks the text against the running bot's full private
        terms, so a stored render is also screened (``updated_at`` and
        ``screened_at`` both set to the time of the write). A withheld item
        stays withheld: only an explicit owner action (phase F6) may release
        it. Whatever ``build`` raises
        leaves the row as it was. A new draft in a full queue first evicts
        the weakest draft (``_make_room``). Returns the id and whether it is
        new (or started over).
        """
        folded = character.casefold()
        scope = (self.server, self.account, folded)
        day = time.strftime("%Y-%m-%d", time.gmtime(at))
        # When the text was written (and screened), on the wall clock: the
        # occurrence time ``at`` may be earlier.
        written = time.time()
        with self._connect(timeout) as db:
            row = db.execute(
                """SELECT id, status, occurrences, occurrence_keys_json, dates_json,
                          first_seen, last_seen, evidence_json, edited, target,
                          fixed_version, title, body_md, labels_json, issue_type
                   FROM feedback_items
                   WHERE server = ? AND account = ? AND character = ? AND fingerprint = ?""",
                (*scope, fingerprint)).fetchone()
            if row is None:
                fields = build(None, 1, 1, at, at)
                self._make_room(db, folded)
                cursor = db.execute(
                    """INSERT INTO feedback_items
                           (server, account, character, fingerprint, repo, kind, subject,
                            title, body_md, labels_json, issue_type, evidence_json,
                            occurrence_keys_json, dates_json, first_seen, last_seen,
                            updated_at, screened_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (*scope, fingerprint, repo, kind, subject, fields["title"],
                     fields["body_md"], fields["labels_json"], fields["issue_type"],
                     fields["evidence_json"], json.dumps([occurrence] if occurrence else []),
                     json.dumps([day]), at, at, written, written))
                return int(cursor.lastrowid), True
            (row_id, status, occurrences, keys_json, dates_json, first_seen, last_seen,
             stored, edited, target, fixed_version, *shown) = row
            if status == "fixed" and version_newer(version, fixed_version):
                # Back in a newer version than its issue was fixed in: a new
                # draft, counted from this occurrence, that links the old
                # issue when it is filed (owner decision, 2026-12-11).
                fields = build(None, 1, 1, at, at)
                self._make_room(db, folded)
                db.execute(
                    """UPDATE feedback_items SET status = 'draft',
                           previous_issue_url = issue_url, issue_url = NULL,
                           occurrences = 1, days = 1, occurrence_keys_json = ?,
                           dates_json = ?, first_seen = ?, last_seen = ?, title = ?,
                           body_md = ?, labels_json = ?, issue_type = ?, evidence_json = ?,
                           updated_at = ?, screened_at = ?, synced_at = NULL,
                           synced_updated_at = NULL, synced_version = NULL,
                           issue_body_sha = NULL, recur_since = fixed_version,
                           fixed_version = NULL, decided_at = NULL,
                           decided_via = NULL, error = NULL, remote_candidates_json = NULL,
                           edited = 0, file_anyway = 0
                       WHERE id = ?""",
                    (json.dumps([occurrence] if occurrence else []), json.dumps([day]), at, at,
                     fields["title"], fields["body_md"], fields["labels_json"],
                     fields["issue_type"], fields["evidence_json"], written, written, row_id))
                return int(row_id), True

            def decoded(value: str) -> list[str]:
                try:
                    return [str(entry) for entry in json.loads(value)]
                except (TypeError, ValueError):
                    return []

            keys, dates = decoded(keys_json), set(decoded(dates_json))
            if not occurrence or occurrence not in keys:
                occurrences += 1
                dates.add(day)
                if occurrence:
                    keys = (keys + [occurrence])[-FEEDBACK_OCCURRENCE_KEYS:]
            ordered = sorted(dates)[-FEEDBACK_DATES:]
            first_seen, last_seen = min(first_seen, at), max(last_seen, at)
            counts = (occurrences, len(ordered), json.dumps(keys), json.dumps(ordered),
                      first_seen, last_seen)
            if status not in FEEDBACK_RENDER_STATUSES or edited or target != "new-issue":
                # Being filed, a comment, ended, or text the owner edited:
                # counts only.
                db.execute(
                    """UPDATE feedback_items SET occurrences = ?, days = ?,
                           occurrence_keys_json = ?, dates_json = ?, first_seen = ?,
                           last_seen = ?
                       WHERE id = ?""", (*counts, row_id))
                return int(row_id), False
            try:
                evidence = json.loads(stored)
            except (TypeError, ValueError):
                evidence = None
            fields = build(evidence, occurrences, len(ordered), first_seen, last_seen)
            text = [fields[key] for key in ("title", "body_md", "labels_json", "issue_type")]
            if text == list(shown):
                # The same text: its time (and so its screen, and whether the
                # filer has an update to send) stays as it was.
                db.execute(
                    """UPDATE feedback_items SET occurrences = ?, days = ?,
                           occurrence_keys_json = ?, dates_json = ?, first_seen = ?,
                           last_seen = ?, evidence_json = ?
                       WHERE id = ?""", (*counts, fields["evidence_json"], row_id))
                return int(row_id), False
            db.execute(
                """UPDATE feedback_items SET occurrences = ?, days = ?,
                       occurrence_keys_json = ?, dates_json = ?, first_seen = ?,
                       last_seen = ?, title = ?, body_md = ?, labels_json = ?,
                       issue_type = ?, evidence_json = ?, updated_at = ?,
                       screened_at = ?
                   WHERE id = ?""",
                (*counts, *text, fields["evidence_json"], written, written, row_id))
        return int(row_id), False

    def _make_room(self, db: sqlite3.Connection, character: str) -> None:
        """Before a new draft: while the queue holds ``FEEDBACK_DRAFT_LIMIT``
        drafts, evict the weakest (fewest occurrences, then least recently
        seen), so a new draft always gets in and is never itself the one
        dropped. Other statuses are never evicted."""
        scope = (self.server, self.account, character)
        (count,) = db.execute(
            """SELECT count(*) FROM feedback_items
               WHERE server = ? AND account = ? AND character = ? AND status = 'draft'""",
            scope).fetchone()
        excess = count - FEEDBACK_DRAFT_LIMIT + 1
        if excess > 0:
            db.execute(
                """DELETE FROM feedback_items WHERE id IN (
                       SELECT id FROM feedback_items
                       WHERE server = ? AND account = ? AND character = ?
                         AND status = 'draft'
                       ORDER BY occurrences, last_seen, id LIMIT ?)""",
                (*scope, excess))

    def withdraw_feedback(self, character: str, item_id: int, *,
                          timeout: float = 10.0) -> bool:
        """Mark one item ``withdrawn`` when its producer's claim no longer
        holds: one statement, only while it is in ``FEEDBACK_UNFILED_STATUSES``
        and has no issue. Nothing files, queues or renders a withdrawn item
        again (the filer claims an approved item by moving it to
        ``checking``, so a claimed one stays). The row is kept: its
        fingerprint and the filer's audit stay with it. An issue a lost
        create made of it (``failed`` with no URL) stays as GitHub has it.
        Returns whether it was withdrawn."""
        statuses = FEEDBACK_UNFILED_STATUSES
        with self._connect(timeout) as db:
            return db.execute(
                f"""UPDATE feedback_items SET status = ?
                    WHERE server = ? AND account = ? AND character = ? AND id = ?
                      AND status IN ({', '.join('?' * len(statuses))})
                      AND coalesce(issue_url, '') = ''""",
                (FEEDBACK_WITHDRAWN, self.server, self.account, character.casefold(),
                 int(item_id), *statuses)).rowcount == 1

    def withhold_feedback(self, character: str, ids: Iterable[int], *,
                          timeout: float = FEEDBACK_SAVE_TIMEOUT) -> None:
        """Mark items withheld: their stored title or body names a private
        term. They are shown and filed only once a clean render replaces it."""
        ids = [int(item) for item in ids]
        if not ids:
            return
        with self._connect(timeout) as db:
            db.executemany(
                """UPDATE feedback_items SET withheld = 1
                   WHERE server = ? AND account = ? AND character = ? AND id = ?""",
                [(self.server, self.account, character.casefold(), item) for item in ids])

    def mark_feedback_screened(self, character: str, ids: Iterable[int], *,
                               at: float | None = None,
                               versions: dict[int, float] | None = None,
                               refresh: bool = False,
                               timeout: float = FEEDBACK_SAVE_TIMEOUT) -> None:
        """Record that the running bot screened these items with its full
        private terms (only those whose text changed since the last screen,
        or every one with ``refresh``). ``versions`` maps an id to the
        ``updated_at`` of the text that was screened: an item edited since
        (by the CLI) is not marked, so its new text waits for a screen."""
        ids = [int(item) for item in ids]
        if not ids:
            return
        at = time.time() if at is None else at
        scope = (self.server, self.account, character.casefold())
        with self._connect(timeout) as db:
            for item in ids:
                version = None if versions is None else versions.get(item)
                db.execute(
                    """UPDATE feedback_items SET screened_at = ?
                       WHERE server = ? AND account = ? AND character = ? AND id = ?
                         AND (? OR screened_at < updated_at)
                         AND (? IS NULL OR updated_at = ?)""",
                    (at, *scope, item, int(refresh), version, version))

    def withhold_feedback_fingerprint(self, character: str, fingerprint: str, *,
                                      timeout: float = FEEDBACK_SAVE_TIMEOUT) -> None:
        """Mark the item of ``fingerprint`` withheld, if there is one."""
        with self._connect(timeout) as db:
            db.execute(
                """UPDATE feedback_items SET withheld = 1
                   WHERE server = ? AND account = ? AND character = ? AND fingerprint = ?""",
                (self.server, self.account, character.casefold(), fingerprint))

    def feedback_items(self, character: str, *, kind: str = "", repo: str = "",
                       status: str = "", subject_prefix: str = "", limit: int = 200,
                       timeout: float = 10.0) -> list[dict[str, Any]]:
        """Her feedback items, most recently seen first."""
        query = f"""SELECT {", ".join(FEEDBACK_COLUMNS)} FROM feedback_items
                    WHERE server = ? AND account = ? AND character = ?"""
        params: list[Any] = [self.server, self.account, character.casefold()]
        for column, value in (("kind", kind), ("repo", repo), ("status", status)):
            if value:
                query += f" AND {column} = ?"
                params.append(value)
        if subject_prefix:
            query += " AND substr(subject, 1, ?) = ?"
            params.extend((len(subject_prefix), subject_prefix))
        query += " ORDER BY last_seen DESC, id DESC LIMIT ?"
        params.append(max(1, min(int(limit), 1000)))
        with self._connect(timeout) as db:
            rows = db.execute(query, params).fetchall()
        return [dict(zip(FEEDBACK_COLUMNS, row)) for row in rows]

    def feedback_item(self, character: str, reference: str, *,
                      timeout: float = 10.0) -> dict[str, Any] | None:
        """One item by its id, or by its fingerprint (full, or ``pt-`` and
        at least 12 hex digits); None when none or more than one match."""
        reference = reference.strip().casefold()
        scope = (self.server, self.account, character.casefold())
        columns = ", ".join(FEEDBACK_COLUMNS)
        with self._connect(timeout) as db:
            if reference.isdigit():
                rows = db.execute(
                    f"""SELECT {columns} FROM feedback_items
                        WHERE server = ? AND account = ? AND character = ? AND id = ?""",
                    (*scope, int(reference))).fetchall()
            else:
                prefix = reference.removeprefix("pt-")
                if len(prefix) < 12 or any(ch not in "0123456789abcdef" for ch in prefix):
                    return None
                rows = db.execute(
                    f"""SELECT {columns} FROM feedback_items
                        WHERE server = ? AND account = ? AND character = ?
                          AND substr(fingerprint, 1, ?) = ? LIMIT 2""",
                    (*scope, len(prefix), prefix)).fetchall()
        return dict(zip(FEEDBACK_COLUMNS, rows[0])) if len(rows) == 1 else None

    def feedback_counts(self, character: str, *,
                        timeout: float = 10.0) -> dict[str, dict[str, int]]:
        """Her feedback items by status, then kind."""
        with self._connect(timeout) as db:
            rows = db.execute(
                """SELECT status, kind, count(*) FROM feedback_items
                   WHERE server = ? AND account = ? AND character = ?
                   GROUP BY status, kind""",
                (self.server, self.account, character.casefold())).fetchall()
        counts: dict[str, dict[str, int]] = {}
        for status, kind, count in rows:
            counts.setdefault(status, {})[kind] = int(count)
        return counts

    def feedback_items_to_screen(self, character: str, *, limit: int = 200,
                                 timeout: float = FEEDBACK_SAVE_TIMEOUT
                                 ) -> list[dict[str, Any]]:
        """The items the running bot screens on its poll: every approved
        item and every item the filer is working on (it needs a screen after
        approval, and stops filing one withheld meanwhile); every draft,
        needs-review and failed item, so the screen can queue it
        (``queue_feedback``); every filed new issue whose text changed since
        the filer last sent it (the filer updates an issue only with text
        screened in the last ``FEEDBACK_SYNC_SCREEN_SECONDS``); and a
        snoozed item whose text changed since its last screen (an edit).
        The filer's work comes first when there are more than ``limit``."""
        sync = ", ".join("?" * len(FEEDBACK_SYNC_STATUSES))
        queue = ", ".join("?" * len(FEEDBACK_QUEUE_STATUSES))
        with self._connect(timeout) as db:
            rows = db.execute(
                f"""SELECT {", ".join(FEEDBACK_COLUMNS)} FROM feedback_items
                    WHERE server = ? AND account = ? AND character = ? AND withheld = 0
                      AND (status IN ('approved', 'checking', 'filing')
                           OR status IN ({queue})
                           OR (status IN ({sync}) AND target = 'new-issue'
                               AND coalesce(issue_url, '') != '' AND edited = 0
                               AND updated_at > coalesce(synced_updated_at, 0))
                           OR (status = 'snoozed' AND screened_at < updated_at))
                    ORDER BY CASE WHEN status IN ('approved', 'checking', 'filing') THEN 0
                                  WHEN status IN ({sync}) THEN 1 ELSE 2 END,
                             updated_at
                    LIMIT ?""",
                (self.server, self.account, character.casefold(), *FEEDBACK_QUEUE_STATUSES,
                 *FEEDBACK_SYNC_STATUSES, *FEEDBACK_SYNC_STATUSES,
                 max(1, int(limit)))).fetchall()
        return [dict(zip(FEEDBACK_COLUMNS, row)) for row in rows]

    def queue_feedback(self, character: str, items: Iterable[dict[str, Any]], *,
                       at: float, timeout: float = FEEDBACK_SAVE_TIMEOUT) -> list[int]:
        """Queue screened items for the filer (owner decision, 2026-12-11):
        each draft or needs-review item, and each failed one whose last
        attempt (``decided_at``) is ``FEEDBACK_RETRY_SECONDS`` old, becomes
        ``approved`` with ``decided_at`` ``at`` (the screen's read) and
        ``decided_via`` "auto". One statement an item, only while it is in
        the status it was read with, its text is the one screened
        (``updated_at``), it is not withheld and screened since its text
        changed: a reject, an edit or a withhold in between wins. A per-map
        strict-route draft of before (``STRICT_LEGACY_PREFIX``) is never
        queued: the bot merges it into the aggregate. Returns the ids
        queued."""
        queued: list[int] = []
        scope = (self.server, self.account, character.casefold())
        with self._connect(timeout) as db:
            for item in items:
                status = str(item.get("status") or "")
                if status not in FEEDBACK_QUEUE_STATUSES:
                    continue
                changed = db.execute(
                    """UPDATE feedback_items
                       SET status = 'approved', decided_at = ?, decided_via = 'auto',
                           error = NULL
                       WHERE server = ? AND account = ? AND character = ? AND id = ?
                         AND status = ? AND updated_at = ? AND withheld = 0
                         AND updated_at > 0 AND screened_at >= updated_at
                         AND (status != 'failed' OR coalesce(decided_at, 0) <= ?)
                         AND substr(subject, 1, ?) != ?""",
                    (at, *scope, int(item["id"]), status, item["updated_at"],
                     at - FEEDBACK_RETRY_SECONDS, len(STRICT_LEGACY_PREFIX),
                     STRICT_LEGACY_PREFIX)).rowcount
                if changed == 1:
                    queued.append(int(item["id"]))
        return queued

    def feedback_items_to_sync(self, character: str, *, now: float, limit: int = 1000,
                               timeout: float = 10.0) -> list[dict[str, Any]]:
        """Filed new issues whose text changed since the filer last sent it,
        last sent a day or more ago, not edited by the owner, not withheld,
        and screened by the running bot since the change and within the last
        ``FEEDBACK_SYNC_SCREEN_SECONDS`` (feedback_filer.Filer.sync): the
        oldest update first."""
        sync = ", ".join("?" * len(FEEDBACK_SYNC_STATUSES))
        with self._connect(timeout) as db:
            rows = db.execute(
                f"""SELECT {", ".join(FEEDBACK_COLUMNS)} FROM feedback_items
                    WHERE server = ? AND account = ? AND character = ?
                      AND status IN ({sync}) AND target = 'new-issue'
                      AND coalesce(issue_url, '') != '' AND edited = 0 AND withheld = 0
                      AND updated_at > coalesce(synced_updated_at, 0)
                      AND coalesce(synced_at, 0) <= ?
                      AND updated_at > 0 AND screened_at >= updated_at
                      AND screened_at >= ?
                    ORDER BY coalesce(synced_at, 0), id LIMIT ?""",
                (self.server, self.account, character.casefold(), *FEEDBACK_SYNC_STATUSES,
                 now - FEEDBACK_SYNC_SECONDS, now - FEEDBACK_SYNC_SCREEN_SECONDS,
                 max(1, min(int(limit), 1000)))).fetchall()
        return [dict(zip(FEEDBACK_COLUMNS, row)) for row in rows]

    def update_feedback(self, character: str, item_id: int, *, expect_status: Iterable[str],
                        fields: dict[str, Any], updated_at: float | None = None,
                        require_screened: bool = False,
                        screened_after_decision: bool = False,
                        timeout: float = 10.0) -> bool:
        """Change one item in one statement, only while it is still in one of
        ``expect_status`` (and, with ``updated_at``, its text unchanged since
        it was read; with ``require_screened``, not withheld and screened by
        the running bot since that change; with ``screened_after_decision``,
        also screened since the owner's approval: the filer's claim). Returns
        whether it changed: a
        concurrent change (the bot, another command) leaves it alone."""
        allowed = {"status", "title", "body_md", "labels_json", "issue_type", "repo",
                   "target", "decided_at", "decided_via", "issue_url", "error",
                   "remote_candidates_json", "updated_at", "edited", "file_anyway",
                   "withheld", *FEEDBACK_SYNC_COLUMNS}
        if not fields or set(fields) - allowed:
            raise ValueError(f"cannot set {sorted(set(fields) - allowed)}")
        statuses = list(expect_status)
        query = (f"UPDATE feedback_items SET {', '.join(f'{key} = ?' for key in fields)} "
                 "WHERE server = ? AND account = ? AND character = ? AND id = ? "
                 f"AND status IN ({', '.join('?' * len(statuses))})")
        params: list[Any] = [*fields.values(), self.server, self.account,
                             character.casefold(), int(item_id), *statuses]
        if updated_at is not None:
            query += " AND updated_at = ?"
            params.append(updated_at)
        if require_screened or screened_after_decision:
            query += " AND withheld = 0 AND screened_at >= updated_at AND updated_at > 0"
        if screened_after_decision:
            query += " AND screened_at >= coalesce(decided_at, 0)"
        with self._connect(timeout) as db:
            return db.execute(query, params).rowcount == 1

    def feedback_attention(self, character: str, *,
                           timeout: float = FEEDBACK_SAVE_TIMEOUT) -> dict[str, int]:
        """How many items need the owner: filed without their labels or
        type, or failed (the dashboard's alerts). Items left in
        ``needs-review`` from before automatic filing are counted too; the
        running bot queues them again."""
        with self._connect(timeout) as db:
            rows = db.execute(
                """SELECT status, count(*) FROM feedback_items
                   WHERE server = ? AND account = ? AND character = ?
                     AND status IN ('filed-unlabelled', 'needs-review', 'failed')
                   GROUP BY status""",
                (self.server, self.account, character.casefold())).fetchall()
        return {status: int(count) for status, count in rows}

    def record_feedback_filing(self, row: dict[str, Any], *,
                               timeout: float = 10.0) -> None:
        """Append one row to the filer's audit (``feedback_filings``)."""
        columns = [column for column in FEEDBACK_FILING_COLUMNS[1:] if column in row]
        with self._connect(timeout) as db:
            db.execute(
                f"""INSERT INTO feedback_filings ({", ".join(columns)})
                    VALUES ({", ".join("?" * len(columns))})""",
                [row[column] for column in columns])

    def feedback_filings(self, *, since: float = 0.0, item_id: int | None = None,
                         timeout: float = 10.0) -> list[dict[str, Any]]:
        """The filer's audit rows since ``since``, oldest first."""
        query = (f"SELECT {', '.join(FEEDBACK_FILING_COLUMNS)} FROM feedback_filings "
                 "WHERE at >= ?")
        params: list[Any] = [since]
        if item_id is not None:
            query += " AND item_id = ?"
            params.append(int(item_id))
        with self._connect(timeout) as db:
            rows = db.execute(query + " ORDER BY at, id", params).fetchall()
        return [dict(zip(FEEDBACK_FILING_COLUMNS, row)) for row in rows]

    def chat_senders(self, *, limit: int = 5000, timeout: float = 10.0) -> list[str]:
        """The distinct senders in this account's chat log (any of its
        characters), most recent first: names drafts must never contain."""
        with self._connect(timeout) as db:
            rows = db.execute(
                """SELECT sender FROM chat_log
                   WHERE server = ? AND account = ?
                   GROUP BY sender ORDER BY max(at) DESC LIMIT ?""",
                (self.server, self.account, max(1, int(limit)))).fetchall()
        return [str(sender) for (sender,) in rows if sender]

    # Locks and trials (lock_trials.py).

    def upsert_lock(self, character: str, row: dict[str, Any], *,
                    timeout: float = LOCK_SAVE_TIMEOUT) -> None:
        """Create or refresh one ``locks`` row. ``row``: ``source_key``,
        ``kind``, ``at``; optional ``state`` (None keeps the stored one),
        ``opened_with``, ``hint`` (her refusal text), ``hypotheses_json``,
        ``attempt``/``refusal`` (count one more) and ``settle`` (stamp
        ``last_attempt`` without counting an attempt)."""
        folded = character.casefold()
        at = float(row["at"])
        attempt = 1 if row.get("attempt") else 0
        refusal = 1 if row.get("refusal") else 0
        state = row.get("state")
        if state is not None and state not in LOCK_STATES:
            raise ValueError(f"unknown lock state {state!r}")
        with self._connect(timeout) as db:
            db.execute(
                """INSERT INTO locks
                       (server, account, character, source_key, kind, first_seen,
                        last_seen, hint, state, opened_with, attempts, refusals,
                        last_attempt, hypotheses_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(server, account, character, source_key) DO UPDATE SET
                       last_seen = max(last_seen, excluded.last_seen),
                       hint = coalesce(excluded.hint, hint),
                       state = CASE WHEN ? THEN excluded.state ELSE state END,
                       opened_with = coalesce(excluded.opened_with, opened_with),
                       attempts = attempts + excluded.attempts,
                       refusals = refusals + excluded.refusals,
                       last_attempt = coalesce(excluded.last_attempt, last_attempt),
                       hypotheses_json = coalesce(excluded.hypotheses_json,
                                                  hypotheses_json)""",
                (self.server, self.account, folded, str(row["source_key"]),
                 str(row["kind"]), at, at,
                 str(row["hint"])[:OBSERVATION_TEXT_LIMIT] if row.get("hint") else None,
                 state or "unknown", row.get("opened_with"), attempt, refusal,
                 at if attempt or row.get("settle") else None, row.get("hypotheses_json"),
                 int(state is not None)))
            (count,) = db.execute(
                """SELECT count(*) FROM locks
                   WHERE server = ? AND account = ? AND character = ?""",
                (self.server, self.account, folded)).fetchone()
            if count > LOCK_ROW_LIMIT:
                db.execute(
                    """DELETE FROM locks WHERE rowid IN (
                           SELECT rowid FROM locks
                           WHERE server = ? AND account = ? AND character = ?
                           ORDER BY last_seen LIMIT ?)""",
                    (self.server, self.account, folded, count - LOCK_ROW_LIMIT))

    def locks(self, character: str, *, keys: Iterable[str] | None = None, limit: int = 200,
              timeout: float = 10.0) -> list[dict[str, Any]]:
        """Her lock rows, most recently seen first; with ``keys`` only those
        (at most 500)."""
        query = f"""SELECT {", ".join(LOCK_COLUMNS)} FROM locks
                    WHERE server = ? AND account = ? AND character = ?"""
        params: list[Any] = [self.server, self.account, character.casefold()]
        if keys is not None:
            wanted = sorted({str(key) for key in keys if key})[:500]
            if not wanted:
                return []
            query += f" AND source_key IN ({', '.join('?' for _ in wanted)})"
            params.extend(wanted)
        query += " ORDER BY last_seen DESC LIMIT ?"
        params.append(max(1, min(int(limit), 1000)))
        with self._connect(timeout) as db:
            rows = db.execute(query, params).fetchall()
        return [dict(zip(LOCK_COLUMNS, row)) for row in rows]

    def record_interaction(self, character: str, row: dict[str, Any], *,
                           timeout: float = LOCK_SAVE_TIMEOUT) -> int:
        """Append one ``interactions`` row (a trial's step); the oldest go
        over INTERACTION_ROW_LIMIT."""
        folded = character.casefold()
        with self._connect(timeout) as db:
            cursor = db.execute(
                f"""INSERT INTO interactions
                        (server, account, character, {", ".join(INTERACTION_COLUMNS[1:])})
                    VALUES (?, ?, ?, {", ".join("?" for _ in INTERACTION_COLUMNS[1:])})""",
                (self.server, self.account, folded,
                 *(row.get(column) for column in INTERACTION_COLUMNS[1:])))
            self._interaction_inserts = getattr(self, "_interaction_inserts", 0) + 1
            if self._interaction_inserts % INTERACTION_PRUNE_EVERY == 0:
                (count,) = db.execute(
                    """SELECT count(*) FROM interactions
                       WHERE server = ? AND account = ? AND character = ?""",
                    (self.server, self.account, folded)).fetchone()
                if count > INTERACTION_ROW_LIMIT:
                    db.execute(
                        """DELETE FROM interactions WHERE id IN (
                               SELECT id FROM interactions
                               WHERE server = ? AND account = ? AND character = ?
                               ORDER BY at, id LIMIT ?)""",
                        (self.server, self.account, folded, count - INTERACTION_ROW_LIMIT))
            return int(cursor.lastrowid)

    def interactions(self, character: str, *, source_key: str = "", limit: int = 100,
                     timeout: float = 10.0) -> list[dict[str, Any]]:
        """Her trial steps, newest first."""
        query = f"""SELECT {", ".join(INTERACTION_COLUMNS)} FROM interactions
                    WHERE server = ? AND account = ? AND character = ?"""
        params: list[Any] = [self.server, self.account, character.casefold()]
        if source_key:
            query += " AND source_key = ?"
            params.append(source_key)
        query += " ORDER BY at DESC, id DESC LIMIT ?"
        params.append(max(1, min(int(limit), 1000)))
        with self._connect(timeout) as db:
            rows = db.execute(query, params).fetchall()
        return [dict(zip(INTERACTION_COLUMNS, row)) for row in rows]

    def set_route_block(self, character: str, subject: str, *, created_at: float,
                        until: float, note: str = "", timeout: float = 10.0) -> None:
        """Store one owner block (a new one, or a new expiry for the same
        subject); ``timeout`` bounds the wait for a locked database."""
        with self._connect(timeout) as db:
            db.execute(
                """INSERT INTO route_blocks
                       (server, account, character, subject, created_at, until, note)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(server, account, character, subject) DO UPDATE SET
                       created_at = excluded.created_at,
                       until = excluded.until,
                       note = excluded.note""",
                (self.server, self.account, character.casefold(), subject,
                 float(created_at), float(until), note))

    def remove_route_block(self, character: str, subject: str, *,
                           timeout: float = 10.0) -> bool:
        """Delete one owner block; whether there was one."""
        with self._connect(timeout) as db:
            cursor = db.execute(
                """DELETE FROM route_blocks
                   WHERE server = ? AND account = ? AND character = ? AND subject = ?""",
                (self.server, self.account, character.casefold(), subject))
        return cursor.rowcount > 0

    def route_blocks(self, character: str, *, now: float | None = None,
                     timeout: float = 10.0) -> list[dict[str, Any]]:
        """Her active owner blocks, soonest expiry first. Expired rows are
        deleted on the way: a block lasts exactly until ``until``."""
        now = time.time() if now is None else now
        scope = (self.server, self.account, character.casefold())
        with self._connect(timeout) as db:
            db.execute(
                """DELETE FROM route_blocks
                   WHERE server = ? AND account = ? AND character = ? AND until <= ?""",
                (*scope, now))
            rows = db.execute(
                """SELECT subject, created_at, until, note FROM route_blocks
                   WHERE server = ? AND account = ? AND character = ?
                   ORDER BY until, subject""", scope).fetchall()
        return [{"subject": subject, "created_at": created_at, "until": until,
                 "note": note} for subject, created_at, until, note in rows]

    def _route_marker(self, character: str) -> str:
        return f"route-events-migrated:{self.server}:{self.account}:{character.casefold()}"

    def route_events_migrated(self, character: str, *, timeout: float = 10.0) -> bool:
        """Whether her pre-P5 route history has been migrated."""
        with self._connect(timeout) as db:
            return db.execute("SELECT 1 FROM metadata WHERE key = ?",
                              (self._route_marker(character),)).fetchone() is not None

    def record_route_events(self, character: str, *, events: Iterable[dict[str, Any]] = (),
                            traversals: Iterable[dict[str, Any]] = (),
                            requirements: dict[str, dict[str, Any]] | None = None,
                            migration: Any = None, now: float | None = None,
                            recoveries: Iterable[tuple[str, float]] = (),
                            timeout: float = ROUTE_EVENT_SAVE_TIMEOUT) -> bool:
        """Write her route events, traversals and requirement outcomes in one
        transaction, then hold every signal to its cap and drop aged rows.

        ``migration`` (route_events.Migration) is written too, unless her
        marker says it already was: history is migrated exactly once. Returns
        whether this call migrated it. ``recoveries`` are safe passes
        (subject, since): each multiplies that subject's recall, damage and
        blocked rows from before ``since`` by RECOVERY_FACTOR (ROUTING 4.4;
        deaths never recover). ``timeout`` bounds the wait for a locked
        database."""
        from .route_events import (CAPS, EVENT_MAX_AGE, RECOVERING_SIGNALS,
                                   RECOVERY_FACTOR, TRAVERSAL_MAX_IDLE)

        now = time.time() if now is None else float(now)
        scope = (self.server, self.account, character.casefold())
        migrated = False
        with self._connect(timeout) as db:
            rows = list(events)
            seeds: list[dict[str, Any]] = []
            if migration is not None:
                marker = self._route_marker(character)
                if db.execute("SELECT 1 FROM metadata WHERE key = ?",
                              (marker,)).fetchone() is None:
                    rows = [*migration.events, *rows]
                    seeds = list(migration.traversals)
                    db.execute("INSERT INTO metadata(key, value) VALUES (?, ?)",
                               (marker, json.dumps({"at": now,
                                                    "installed_at": migration.installed_at,
                                                    "events": len(migration.events),
                                                    "seeded": len(seeds)})))
                    migrated = True
            db.executemany(
                """INSERT INTO route_events
                       (server, account, character, at, subject, signal, magnitude,
                        kit, content)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [(*scope, float(row["at"]), str(row["subject"]), str(row["signal"]),
                  float(row["magnitude"]), str(row.get("kit", "")),
                  str(row.get("content", ""))) for row in rows
                 if now - float(row["at"]) <= EVENT_MAX_AGE])
            db.executemany(
                """INSERT INTO route_traversals
                       (server, account, character, subject, count, mean_seconds,
                        last_at, timed)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(server, account, character, subject) DO UPDATE SET
                       mean_seconds = CASE
                           WHEN route_traversals.timed + excluded.timed > 0 THEN
                               (route_traversals.mean_seconds * route_traversals.timed +
                                excluded.mean_seconds * excluded.timed) /
                               (route_traversals.timed + excluded.timed)
                           ELSE 0 END,
                       count = route_traversals.count + excluded.count,
                       timed = route_traversals.timed + excluded.timed,
                       last_at = max(route_traversals.last_at, excluded.last_at)""",
                [(*scope, str(row["subject"]), int(row["count"]),
                  float(row["mean_seconds"]), float(row["last_at"]), int(row["timed"]))
                 for row in [*seeds, *traversals] if int(row["count"]) > 0])
            marks = ",".join("?" * len(RECOVERING_SIGNALS))
            db.executemany(
                f"""UPDATE route_events SET recovery = recovery * ?
                    WHERE server = ? AND account = ? AND character = ?
                      AND subject = ? AND at < ? AND signal IN ({marks})""",
                [(RECOVERY_FACTOR, *scope, str(subject), float(since), *RECOVERING_SIGNALS)
                 for subject, since in recoveries])
            db.executemany(
                """INSERT OR REPLACE INTO route_requirements
                       (server, account, character, edge, outcome, at, until, inputs,
                        evidence)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [(*scope, edge, str(row["outcome"]), float(row["at"]), float(row["until"]),
                  str(row.get("inputs", "")), str(row.get("evidence", "")))
                 for edge, row in (requirements or {}).items()])
            # Each signal its own cap, newest kept: a flood of one never
            # evicts another's rows. Then the age limits.
            for signal, cap in CAPS.items():
                db.execute(
                    """DELETE FROM route_events WHERE rowid IN (
                           SELECT rowid FROM route_events
                           WHERE server = ? AND account = ? AND character = ?
                             AND signal = ?
                           ORDER BY at DESC, rowid DESC LIMIT -1 OFFSET ?)""",
                    (*scope, signal, cap))
            db.execute(
                """DELETE FROM route_events
                   WHERE server = ? AND account = ? AND character = ? AND at < ?""",
                (*scope, now - EVENT_MAX_AGE))
            db.execute(
                """DELETE FROM route_traversals
                   WHERE server = ? AND account = ? AND character = ? AND last_at < ?""",
                (*scope, now - TRAVERSAL_MAX_IDLE))
            db.execute(
                """DELETE FROM route_requirements
                   WHERE server = ? AND account = ? AND character = ? AND until <= ?""",
                (*scope, now))
        return migrated

    def route_events(self, character: str, *, since: float = 0.0,
                     timeout: float = 10.0) -> list[tuple[float, str, str, float]]:
        """Her route events since ``since``: (at, subject, signal,
        magnitude), oldest first."""
        with self._connect(timeout) as db:
            rows = db.execute(
                """SELECT at, subject, signal, magnitude FROM route_events
                   WHERE server = ? AND account = ? AND character = ? AND at >= ?
                   ORDER BY at, rowid""",
                (self.server, self.account, character.casefold(), float(since))).fetchall()
        return [(float(at), str(subject), str(signal), float(magnitude))
                for at, subject, signal, magnitude in rows]

    def route_cost_rows(self, character: str, *, since: float = 0.0,
                        timeout: float = 10.0) -> list[tuple[float, str, str, float, str, float]]:
        """Her route events since ``since`` for the learned cost
        (route_costs.py): (at, subject, signal, magnitude, kit, recovery),
        oldest first."""
        with self._connect(timeout) as db:
            rows = db.execute(
                """SELECT at, subject, signal, magnitude, kit, recovery FROM route_events
                   WHERE server = ? AND account = ? AND character = ? AND at >= ?
                   ORDER BY at, rowid""",
                (self.server, self.account, character.casefold(), float(since))).fetchall()
        return [(float(at), str(subject), str(signal), float(magnitude), str(kit or ""),
                 float(recovery if recovery is not None else 1.0))
                for at, subject, signal, magnitude, kit, recovery in rows]

    def record_route_shadow(self, character: str, entries: Iterable[dict[str, Any]], *,
                            now: float | None = None,
                            timeout: float = ROUTE_EVENT_SAVE_TIMEOUT) -> None:
        """Write shadow comparisons (route_shadow.py), then keep her newest
        SHADOW_ROW_CAP rows from the last SHADOW_MAX_AGE."""
        from .route_events import SHADOW_MAX_AGE, SHADOW_ROW_CAP

        now = time.time() if now is None else float(now)
        scope = (self.server, self.account, character.casefold())
        with self._connect(timeout) as db:
            db.executemany(
                """INSERT INTO route_shadow
                       (server, account, character, at, kind, trip, result, detail)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                [(*scope, float(entry["at"]), str(entry["kind"]), str(entry["trip"]),
                  str(entry["result"]), _shadow_detail(entry))
                 for entry in entries])
            db.execute(
                """DELETE FROM route_shadow WHERE rowid IN (
                       SELECT rowid FROM route_shadow
                       WHERE server = ? AND account = ? AND character = ?
                       ORDER BY at DESC, rowid DESC LIMIT -1 OFFSET ?)""",
                (*scope, SHADOW_ROW_CAP))
            db.execute(
                """DELETE FROM route_shadow
                   WHERE server = ? AND account = ? AND character = ? AND at < ?""",
                (*scope, now - SHADOW_MAX_AGE))

    def route_shadow_rows(self, character: str, *, since: float = 0.0,
                          timeout: float = 10.0) -> list[dict[str, Any]]:
        """Her shadow comparisons since ``since``, oldest first."""
        with self._connect(timeout) as db:
            rows = db.execute(
                """SELECT at, kind, trip, result, detail FROM route_shadow
                   WHERE server = ? AND account = ? AND character = ? AND at >= ?
                   ORDER BY at, rowid""",
                (self.server, self.account, character.casefold(), float(since))).fetchall()
        result = []
        for at, kind, trip, outcome, detail in rows:
            try:
                decoded = json.loads(detail)
            except (TypeError, ValueError):
                decoded = {}
            result.append({"at": float(at), "kind": str(kind), "trip": str(trip),
                           "result": str(outcome),
                           "detail": decoded if isinstance(decoded, dict) else {}})
        return result

    def route_event_rows(self, character: str, *,
                         timeout: float = 10.0) -> list[dict[str, Any]]:
        """Every column of her route events (for tests and audits)."""
        with self._connect(timeout) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(
                """SELECT * FROM route_events
                   WHERE server = ? AND account = ? AND character = ?
                   ORDER BY at, rowid""",
                (self.server, self.account, character.casefold())).fetchall()
        return [dict(row) for row in rows]

    def route_traversals(self, character: str, *,
                         timeout: float = 10.0) -> dict[str, int]:
        """Her traversal count per subject."""
        with self._connect(timeout) as db:
            rows = db.execute(
                """SELECT subject, count FROM route_traversals
                   WHERE server = ? AND account = ? AND character = ?""",
                (self.server, self.account, character.casefold())).fetchall()
        return {str(subject): int(count) for subject, count in rows}

    def route_traversal_rows(self, character: str, *,
                             timeout: float = 10.0) -> dict[str, dict[str, Any]]:
        """Her traversal rows per subject: count, timed, mean seconds, last."""
        with self._connect(timeout) as db:
            rows = db.execute(
                """SELECT subject, count, timed, mean_seconds, last_at FROM route_traversals
                   WHERE server = ? AND account = ? AND character = ?""",
                (self.server, self.account, character.casefold())).fetchall()
        return {str(subject): {"count": int(count), "timed": int(timed),
                               "mean_seconds": float(mean), "last_at": float(last)}
                for subject, count, timed, mean, last in rows}

    def route_requirements(self, character: str, *, now: float | None = None,
                           inputs: dict[str, str] | None = None,
                           timeout: float = 10.0) -> dict[str, dict[str, Any]]:
        """Her requirement outcomes per edge. Expired rows, and rows of an
        edge in ``inputs`` whose fingerprint no longer matches, are deleted
        on the way. A row kept with no fingerprint depends on no item or
        quest state and is kept until it expires."""
        now = time.time() if now is None else now
        scope = (self.server, self.account, character.casefold())
        with self._connect(timeout) as db:
            db.execute(
                """DELETE FROM route_requirements
                   WHERE server = ? AND account = ? AND character = ? AND until <= ?""",
                (*scope, now))
            for edge, fingerprint in (inputs or {}).items():
                db.execute(
                    """DELETE FROM route_requirements
                       WHERE server = ? AND account = ? AND character = ? AND edge = ?
                         AND inputs != '' AND inputs != ?""", (*scope, edge, fingerprint))
            rows = db.execute(
                """SELECT edge, outcome, at, until, inputs, evidence FROM route_requirements
                   WHERE server = ? AND account = ? AND character = ?""", scope).fetchall()
        return {str(edge): {"outcome": outcome, "at": at, "until": until,
                            "inputs": fingerprint, "evidence": evidence}
                for edge, outcome, at, until, fingerprint, evidence in rows}

    # -- The dashboard chat with Sera (sera_chat.py) --------------------------

    def start_sera_session(self, character: str, session: str, *, at: float,
                           timeout: float = 10.0) -> None:
        with self._connect(timeout) as db:
            db.execute(
                """INSERT OR IGNORE INTO sera_sessions
                       (server, account, character, session, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (self.server, self.account, character.casefold(), session, at, at))

    def sera_sessions(self, character: str, *, limit: int = 20,
                      timeout: float = 10.0) -> list[dict[str, Any]]:
        """Her conversations, the most recently used first."""
        with self._connect(timeout) as db:
            rows = db.execute(
                """SELECT session, created_at, updated_at, summary, summary_through
                   FROM sera_sessions WHERE server = ? AND account = ? AND character = ?
                   ORDER BY updated_at DESC, rowid DESC LIMIT ?""",
                (self.server, self.account, character.casefold(),
                 max(1, int(limit)))).fetchall()
        return [{"session": session, "created_at": created, "updated_at": updated,
                 "summary": summary, "summary_through": through}
                for session, created, updated, summary, through in rows]

    def sera_session(self, character: str, session: str, *,
                     timeout: float = 10.0) -> dict[str, Any] | None:
        return next((row for row in self.sera_sessions(character, limit=1000,
                                                       timeout=timeout)
                     if row["session"] == session), None)

    def append_sera_turn(self, character: str, session: str, role: str, text: str,
                         data: dict[str, Any] | None = None, *, at: float,
                         timeout: float = 10.0) -> int:
        """Store one turn; its id. The oldest rows past SERA_TURN_LIMIT go."""
        scope = (self.server, self.account, character.casefold())
        encoded = json.dumps(data or {}, ensure_ascii=False, separators=(",", ":"))
        if len(encoded) > SERA_DATA_LIMIT:
            encoded = json.dumps({"truncated": True, "chars": len(encoded)})
        with self._connect(timeout) as db:
            added = db.execute(
                """INSERT OR IGNORE INTO sera_sessions
                       (server, account, character, session, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)""", (*scope, session, at, at)).rowcount
            if added:
                old = [row[0] for row in db.execute(
                    """SELECT session FROM sera_sessions
                       WHERE server = ? AND account = ? AND character = ?
                       ORDER BY updated_at DESC, session DESC LIMIT -1 OFFSET ?""",
                    (*scope, SERA_SESSION_LIMIT))]
                for gone in old:
                    db.execute("""DELETE FROM sera_turns WHERE server = ? AND account = ?
                                  AND character = ? AND session = ?""", (*scope, gone))
                    db.execute("""DELETE FROM sera_sessions WHERE server = ? AND account = ?
                                  AND character = ? AND session = ?""", (*scope, gone))
            db.execute(
                """UPDATE sera_sessions SET updated_at = ?
                   WHERE server = ? AND account = ? AND character = ? AND session = ?""",
                (at, *scope, session))
            cursor = db.execute(
                """INSERT INTO sera_turns
                       (server, account, character, session, at, role, text, data_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (*scope, session, at, role, str(text)[:SERA_TEXT_LIMIT], encoded))
            turn = int(cursor.lastrowid)
            db.execute(
                """DELETE FROM sera_turns
                   WHERE server = ? AND account = ? AND character = ? AND id <= (
                       SELECT id FROM sera_turns
                       WHERE server = ? AND account = ? AND character = ?
                       ORDER BY id DESC LIMIT 1 OFFSET ?)""",
                (*scope, *scope, SERA_TURN_LIMIT))
        return turn

    def sera_turns(self, character: str, session: str, *, after: int = 0,
                   limit: int = 200, timeout: float = 10.0) -> list[dict[str, Any]]:
        """A conversation's newest ``limit`` turns after id ``after``, oldest first."""
        with self._connect(timeout) as db:
            rows = db.execute(
                """SELECT id, at, role, text, data_json FROM sera_turns
                   WHERE server = ? AND account = ? AND character = ? AND session = ?
                     AND id > ? ORDER BY id DESC LIMIT ?""",
                (self.server, self.account, character.casefold(), session, int(after),
                 max(1, min(int(limit), 1000)))).fetchall()
        out = []
        for turn, at, role, text, data in reversed(rows):
            try:
                decoded = json.loads(data or "{}")
            except ValueError:
                decoded = {}
            out.append({"id": turn, "at": at, "role": role, "text": text,
                        "data": decoded if isinstance(decoded, dict) else {}})
        return out

    def set_sera_summary(self, character: str, session: str, summary: str, through: int, *,
                         timeout: float = 10.0) -> None:
        with self._connect(timeout) as db:
            db.execute(
                """UPDATE sera_sessions SET summary = ?, summary_through = ?
                   WHERE server = ? AND account = ? AND character = ? AND session = ?""",
                (str(summary)[:SERA_TEXT_LIMIT], int(through), self.server, self.account,
                 character.casefold(), session))

    def save_guidance(self, character: str, row: dict[str, Any], *,
                      timeout: float = 10.0) -> None:
        """Insert or update one guidance row (guidance.py); the oldest rows
        that have ended go past GUIDANCE_ROW_LIMIT."""
        scope = (self.server, self.account, character.casefold())
        with self._connect(timeout) as db:
            db.execute(
                """INSERT INTO sera_guidance
                       (id, server, account, character, kind, created_at, updated_at,
                        expires_at, status, data_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(server, account, character, id) DO UPDATE SET
                       updated_at = excluded.updated_at,
                       expires_at = excluded.expires_at,
                       status = excluded.status,
                       data_json = excluded.data_json""",
                (str(row["id"]), *scope, str(row["kind"]), float(row["created_at"]),
                 float(row["updated_at"]),
                 None if row.get("expires_at") is None else float(row["expires_at"]),
                 str(row["status"]),
                 json.dumps(row.get("data") or {}, ensure_ascii=False,
                            separators=(",", ":"), sort_keys=True)))
            db.execute(
                """DELETE FROM sera_guidance
                   WHERE server = ? AND account = ? AND character = ? AND status != 'active'
                     AND rowid IN (
                       SELECT rowid FROM sera_guidance
                       WHERE server = ? AND account = ? AND character = ?
                         AND status != 'active'
                       ORDER BY updated_at DESC LIMIT -1 OFFSET ?)""",
                (*scope, *scope, GUIDANCE_ROW_LIMIT))

    # -- Text embeddings (embeddings.py) --------------------------------------

    def embedding_index(self, character: str, kind: str, refs: Iterable[str], *,
                        timeout: float = 10.0) -> dict[str, tuple[str, str]]:
        """(model, text_hash) of each stored ``ref`` of ``kind``."""
        wanted = sorted({str(ref) for ref in refs})
        found: dict[str, tuple[str, str]] = {}
        with self._connect(timeout) as db:
            for start in range(0, len(wanted), 500):
                chunk = wanted[start:start + 500]
                for ref, model, digest in db.execute(
                        f"""SELECT ref, model, text_hash FROM embeddings
                            WHERE server = ? AND account = ? AND character = ? AND kind = ?
                              AND ref IN ({", ".join("?" * len(chunk))})""",
                        (self.server, self.account, character.casefold(), kind, *chunk)):
                    found[str(ref)] = (str(model), str(digest))
        return found

    def embedding_vectors_by_hash(self, character: str, model: str, hashes: Iterable[str], *,
                                  timeout: float = 10.0) -> dict[str, bytes]:
        """A stored vector for each text hash already embedded with ``model``
        (under any kind or ref): unchanged text is never sent twice."""
        wanted = sorted({str(digest) for digest in hashes})
        found: dict[str, bytes] = {}
        with self._connect(timeout) as db:
            for start in range(0, len(wanted), 500):
                chunk = wanted[start:start + 500]
                for digest, vector in db.execute(
                        f"""SELECT text_hash, vector FROM embeddings
                            WHERE server = ? AND account = ? AND character = ? AND model = ?
                              AND text_hash IN ({", ".join("?" * len(chunk))})""",
                        (self.server, self.account, character.casefold(), model, *chunk)):
                    found.setdefault(str(digest), bytes(vector))
        return found

    def store_embeddings(self, character: str, rows: Iterable[dict[str, Any]], *,
                         model: str, caps: dict[str, int],
                         timeout: float = 10.0) -> int:
        """Insert or replace vectors (embeddings.py's rows), then keep at most
        ``caps[kind]`` rows of each kind written: rows of another model go
        first, then the oldest."""
        folded = character.casefold()
        kinds: set[str] = set()
        written = 0
        with self._connect(timeout) as db:
            for row in rows:
                kinds.add(str(row["kind"]))
                db.execute(
                    """INSERT INTO embeddings (server, account, character, kind, ref, model,
                           text_hash, at, dims, vector, text, meta_json)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT (server, account, character, kind, ref) DO UPDATE SET
                           model = excluded.model, text_hash = excluded.text_hash,
                           at = excluded.at, dims = excluded.dims,
                           vector = excluded.vector, text = excluded.text,
                           meta_json = excluded.meta_json""",
                    (self.server, self.account, folded, str(row["kind"]), str(row["ref"]),
                     str(row["model"]), str(row["text_hash"]), float(row["at"]),
                     int(row["dims"]), sqlite3.Binary(row["vector"]), str(row["text"]),
                     json.dumps(row.get("meta") or {}, ensure_ascii=False,
                                separators=(",", ":"), default=str)))
                written += 1
            for kind in kinds:
                db.execute(
                    """DELETE FROM embeddings WHERE rowid IN (
                           SELECT rowid FROM embeddings
                           WHERE server = ? AND account = ? AND character = ? AND kind = ?
                           ORDER BY model = ? DESC, at DESC LIMIT -1 OFFSET ?)""",
                    (self.server, self.account, folded, kind, model,
                     max(0, int(caps.get(kind, 0)))))
        return written

    def embedding_candidates(self, character: str, model: str, kinds: Iterable[str], *,
                             limit: int, refs: Iterable[str] | None = None,
                             timeout: float = 10.0) -> list[dict[str, Any]]:
        """The newest ``limit`` vectors of each kind made with ``model``
        (with ``refs``, only those), for a search."""
        out: list[dict[str, Any]] = []
        wanted = None if refs is None else sorted({str(ref) for ref in refs})
        with self._connect(timeout) as db:
            for kind in kinds:
                query = """SELECT kind, ref, at, vector, text, meta_json FROM embeddings
                           WHERE server = ? AND account = ? AND character = ? AND kind = ?
                             AND model = ?"""
                params: list[Any] = [self.server, self.account, character.casefold(), kind,
                                     model]
                if wanted is not None:
                    if not wanted:
                        continue
                    query += f" AND ref IN ({', '.join('?' * len(wanted[:2000]))})"
                    params += wanted[:2000]
                query += " ORDER BY at DESC LIMIT ?"
                params.append(max(1, int(limit)))
                for kind_, ref, at, vector, text, meta in db.execute(query, params):
                    try:
                        decoded = json.loads(meta or "{}")
                    except ValueError:
                        decoded = {}
                    out.append({"kind": str(kind_), "ref": str(ref), "at": float(at),
                                "vector": bytes(vector), "text": str(text),
                                "meta": decoded if isinstance(decoded, dict) else {}})
        return out

    def prune_embeddings(self, character: str, kind: str, keep: Iterable[str], *,
                         timeout: float = 10.0) -> int:
        """Delete the ``kind`` rows whose item is no longer among ``keep``
        (its source is gone: a deleted fact, ended guidance); returns how
        many went."""
        refs = json.dumps(sorted({str(ref) for ref in keep}))
        with self._connect(timeout) as db:
            return db.execute(
                """DELETE FROM embeddings
                   WHERE server = ? AND account = ? AND character = ? AND kind = ?
                     AND ref NOT IN (SELECT value FROM json_each(?))""",
                (self.server, self.account, character.casefold(), kind, refs)).rowcount

    def embedding_counts(self, character: str, model: str, *,
                         timeout: float = 10.0) -> dict[str, dict[str, int]]:
        """Stored vectors per kind: ``current`` (made with ``model``) and
        ``stale`` (another model's, re-embedded as the sweep reaches them)."""
        with self._connect(timeout) as db:
            rows = db.execute(
                """SELECT kind, model = ?, count(*) FROM embeddings
                   WHERE server = ? AND account = ? AND character = ?
                   GROUP BY kind, model = ?""",
                (model, self.server, self.account, character.casefold(), model)).fetchall()
        counts: dict[str, dict[str, int]] = {}
        for kind, current, count in rows:
            entry = counts.setdefault(str(kind), {"current": 0, "stale": 0})
            entry["current" if current else "stale"] += int(count)
        return counts

    def sera_recent_turns(self, character: str, *, roles: Iterable[str] = ("owner", "sera"),
                          limit: int = 1000, timeout: float = 10.0) -> list[dict[str, Any]]:
        """Her newest chat turns of these roles across every conversation,
        newest first (embeddings.py indexes them)."""
        wanted = sorted({str(role) for role in roles}) or ["owner"]
        with self._connect(timeout) as db:
            rows = db.execute(
                f"""SELECT id, session, at, role, text FROM sera_turns
                    WHERE server = ? AND account = ? AND character = ?
                      AND role IN ({", ".join("?" * len(wanted))})
                    ORDER BY id DESC LIMIT ?""",
                (self.server, self.account, character.casefold(), *wanted,
                 max(1, min(int(limit), SERA_TURN_LIMIT)))).fetchall()
        return [{"id": int(turn), "session": str(session), "at": float(at),
                 "role": str(role), "text": str(text)}
                for turn, session, at, role, text in rows]

    def reading_observations(self, character: str, kinds: Iterable[str], *,
                             limit: int = 1000, timeout: float = 10.0
                             ) -> list[dict[str, Any]]:
        """Her newest authored readings of these source kinds (books,
        scrolls, quest texts), newest first (embeddings.py indexes them)."""
        wanted = sorted({str(kind) for kind in kinds})
        if not wanted:
            return []
        columns = ("id", "last_at", "map", "source_kind", "source_key", "source_name", "text")
        with self._connect(timeout) as db:
            rows = db.execute(
                f"""SELECT {", ".join(columns)} FROM observations
                    WHERE server = ? AND account = ? AND character = ? AND authored = 1
                      AND source_kind IN ({", ".join("?" * len(wanted))})
                    ORDER BY last_at DESC, id DESC LIMIT ?""",
                (self.server, self.account, character.casefold(), *wanted,
                 max(1, min(int(limit), OBSERVATION_ROW_LIMIT)))).fetchall()
        return [dict(zip(columns, row)) for row in rows]

    def set_feedback_producer(self, character: str, item_id: int, producer: str, *,
                              timeout: float = FEEDBACK_SAVE_TIMEOUT) -> None:
        """Record an item's producer key (feedback.producer_key) once."""
        with self._connect(timeout) as db:
            db.execute(
                """UPDATE feedback_items SET producer = ?
                   WHERE server = ? AND account = ? AND character = ? AND id = ?
                     AND producer = ''""",
                (str(producer), self.server, self.account, character.casefold(),
                 int(item_id)))

    def feedback_dedupe_rows(self, character: str, *, ids: Iterable[int] | None = None,
                             statuses: Iterable[str] | None = None,
                             limit: int = 2000, timeout: float = 10.0
                             ) -> list[dict[str, Any]]:
        """What the meaning dedupe (embeddings.py) compares: each item's id,
        repo, kind, subject, producer key, title, status, issue URL, withheld
        flag, error, text version and evidence, most recently seen first;
        with ``ids`` or ``statuses``, only those. Never the body."""
        columns = ("id", "repo", "kind", "subject", "producer", "title", "status",
                   "issue_url", "withheld", "error", "updated_at", "last_seen",
                   "evidence_json")
        query = f"""SELECT {", ".join(columns)} FROM feedback_items
                    WHERE server = ? AND account = ? AND character = ?"""
        params: list[Any] = [self.server, self.account, character.casefold()]
        if ids is not None:
            wanted = sorted({int(item) for item in ids})[:1000]
            if not wanted:
                return []
            query += f" AND id IN ({', '.join('?' * len(wanted))})"
            params += wanted
        if statuses is not None:
            states = sorted({str(status) for status in statuses})
            if not states:
                return []
            query += f" AND status IN ({', '.join('?' * len(states))})"
            params += states
        query += " ORDER BY last_seen DESC, id DESC LIMIT ?"
        params.append(max(1, min(int(limit), 5000)))
        with self._connect(timeout) as db:
            rows = db.execute(query, params).fetchall()
        return [dict(zip(columns, row)) for row in rows]

    def guidance_rows(self, character: str, *, timeout: float = 10.0
                      ) -> list[dict[str, Any]]:
        """Every kept guidance row, oldest first."""
        with self._connect(timeout) as db:
            rows = db.execute(
                """SELECT id, kind, created_at, updated_at, expires_at, status, data_json
                   FROM sera_guidance WHERE server = ? AND account = ? AND character = ?
                   ORDER BY created_at, id""",
                (self.server, self.account, character.casefold())).fetchall()
        out = []
        for item, kind, created, updated, expires, status, data in rows:
            try:
                decoded = json.loads(data or "{}")
            except ValueError:
                decoded = {}
            out.append({"id": item, "kind": kind, "created_at": created,
                        "updated_at": updated, "expires_at": expires, "status": status,
                        "data": decoded if isinstance(decoded, dict) else {}})
        return out

    def import_legacy(self, state_path: Path, activity_path: Path) -> None:
        """Import the old unscoped JSON files once without modifying them."""
        # The legacy files had no server/account namespace.  Import a given
        # source into only the first namespace that opens it; copying it into
        # every subsequently used server would manufacture false memories.
        marker = f"legacy-import:{state_path.resolve()}"
        with self._connect() as db:
            if db.execute(
                    "SELECT 1 FROM metadata WHERE key = ?", (marker,)
            ).fetchone() is not None:
                return
        states: dict[str, Any] = {}
        decisions: dict[str, Any] = {}
        try:
            value = json.loads(state_path.read_text())
            if isinstance(value, dict):
                states = value
        except (OSError, TypeError, ValueError):
            pass
        try:
            value = json.loads(activity_path.read_text())
            if isinstance(value, dict):
                decisions = value
        except (OSError, TypeError, ValueError):
            pass
        with self._connect() as db:
            for character in sorted(set(states) | set(decisions)):
                folded = character.casefold()
                if isinstance(states.get(character), dict):
                    db.execute(
                        """INSERT OR IGNORE INTO memory
                               (server, account, character, kind, value_json,
                                updated_at)
                           VALUES (?, ?, ?, 'state', ?, ?)""",
                        (self.server, self.account, folded,
                         json.dumps(states[character], separators=(",", ":")),
                         time.time()),
                    )
                if isinstance(decisions.get(character), list):
                    db.execute(
                        """INSERT OR IGNORE INTO memory
                               (server, account, character, kind, value_json,
                                updated_at)
                           VALUES (?, ?, ?, 'decisions', ?, ?)""",
                        (self.server, self.account, folded,
                         json.dumps(decisions[character][-2000:],
                                    separators=(",", ":")),
                         time.time()),
                    )
            db.execute(
                "INSERT OR REPLACE INTO metadata(key, value) VALUES (?, ?)",
                (marker, str(time.time())),
            )
