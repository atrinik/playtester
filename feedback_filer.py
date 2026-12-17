"""The feedback filer: files the queued items as GitHub issues and keeps
those issues up to date.

docs/LEARNING_AND_FEEDBACK.md 4.10.6, phase F6 ("F6 as built" there records
how this differs from the design). ``atrinik-playtester feedback file`` runs
this module in its own process, started by its own systemd unit (a oneshot
on a timer) or by hand. The game process never imports it: it is the only
code that reads the GitHub App's private key or holds a token.

The running bot queues every item it has screened (``approved``; owner
decision, 2026-12-11: nothing waits on a person). For each ``approved``
item, oldest decision first:

1. It must not be withheld, must have been screened by the running bot with
   its full private terms since its text last changed and since it was
   queued, and must pass this process's own screen (the terms in its
   configuration and every chat sender in her memory). Otherwise it is
   skipped (and withheld, when a term matches).
2. ``checking``: the remote check (4.10.2) with the target repository's
   installation token. An open issue this App opened (its author is the
   App's bot account, from ``GET /app``) that shows the item's
   fingerprint outside a code block is adopted (the item is ``filed`` with
   it, and its updates are comments: a person may have edited it); any
   other issue with the fingerprint, or with the subject's map path or name
   in its title, is only related: the item is filed anyway, with a
   "Possibly related:" line naming them.
3. ``filing``: the issue (or, for a ``comment:`` target, the comment) is
   created, the issue read back, and the item set ``filed``, or
   ``filed-unlabelled`` when a label or the type is missing from it.

Then, unless GitHub asked to wait (the filer's own caps stop only what
they limit), the sync: each filed new issue whose text changed since it was
last sent, at most once a day an issue, is read again. Closed as completed, the item is ``fixed`` (a recurrence in a
newer component version files a new issue linking it); closed any other
way, ``closed`` for good. Open and unchanged since she last wrote it, its
title and body are replaced (an edit notifies nobody); changed by a person,
her updated report is posted as a comment instead.

Every request is one ``feedback_filings`` row: method, path, repository,
status, the issue's URL, an error and when GitHub said to come back; never
a query, a header, a key, a JWT or a token. Neither the key, the JWT nor a
token is ever logged, printed, stored or put in an error message.

Without the App key nothing is sent: queued items stay ``approved`` and
their Markdown copies are printed for the owner to file by hand (the dry
run).
"""

from __future__ import annotations

import base64
import http.client
import json
import os
import re
import signal
import stat
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from . import feedback
from .feedback import issue_sha, issue_url_pattern
from .memory import FEEDBACK_SYNC_SCREEN_SECONDS

API = "https://api.github.com"
API_VERSION = "2022-11-28"
USER_AGENT = "atrinik-playtester-feedback-filer"
# The App key as a systemd credential of the filer's unit (LoadCredential=).
KEY_CREDENTIAL = "feedback-app.pem"
KEY_BYTES = 64 * 1024
# Limits (4.10.6): at most this many issues or comments created an hour and
# a day, at least this far apart; no request while GitHub's remaining quota
# is under RATE_FLOOR; a 403 or 429 backs off from BACKOFF_START, doubling.
HOURLY_FILINGS = 5
DAILY_FILINGS = 20
FILING_SPACING = 60.0
# Issue updates (the sync): at most this many issues a run and this many
# body edits (PATCH) a day; a comment counts as a creation above.
SYNCS_PER_RUN = 10
DAILY_PATCHES = 100
SYNC_ERROR = "update failed: "
# The prefix of an item held because the App is not installed on its repo.
HELD_ERROR = "held: "
# The first line of a report posted as a comment because a person edited
# the issue since the playtester last wrote it, or because she cannot tell
# (an issue filed by a run that stopped before it recorded what it sent).
EDITED_NOTE = ("This issue was edited since the playtester last wrote it, so her "
               "updated report is posted as a comment instead of replacing it.")
UNKNOWN_NOTE = ("The playtester cannot tell whether this issue still shows her last "
                "report, so her updated report is posted as a comment instead of "
                "replacing it.")
RATE_FLOOR = 50
BACKOFF_START = 600.0
BACKOFF_MAX = 24 * 3600.0
JWT_SECONDS = 540
REQUEST_TIMEOUT = 30.0
RESPONSE_LIMIT = 4 * 1024 * 1024
PAGES = 10
ERROR_CHARS = 300
RESPONSE_MESSAGE_CHARS = 4096

Send = Callable[[str, str, dict[str, str], bytes | None], tuple[int, dict[str, str], bytes]]


class FilingError(RuntimeError):
    """A request failed; the message holds no credential."""


class Throttled(FilingError):
    """GitHub asked the filer to wait, or a local limit was reached."""

    def __init__(self, message: str, retry_at: float):
        super().__init__(message)
        self.retry_at = retry_at


class NotInstalled(FilingError):
    """The feedback App is not installed on the item's repository (GitHub
    answered 404 for its installation): an owner step. The item is held
    (``approved`` again, the reason in ``error``), not failed, and no other
    request is made for that repository in the run; the next run checks
    again with one request."""


class CapReached(Throttled):
    """One of the filer's own caps (filings, issue edits) is reached: what
    it limits stops, the rest of the run goes on. GitHub asking to wait is
    a plain ``Throttled`` and stops everything."""


@dataclass(slots=True)
class Response:
    status: int
    headers: dict[str, str]
    data: Any


@dataclass(slots=True)
class Session:
    """One repository's installation token and labels, for this run only
    (the token is never in its repr)."""
    token: str = field(repr=False)
    labels: dict[str, str] = field(default_factory=dict)


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: urllib would send the Authorization header
    to whatever ``Location`` says. A 3xx is returned as the answer."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


_OPENER = urllib.request.build_opener(_NoRedirects)


def urllib_send(method: str, url: str, headers: dict[str, str],
                body: bytes | None) -> tuple[int, dict[str, str], bytes]:
    """One HTTPS request to the GitHub API with the standard library; a
    redirect is never followed."""
    if not url.startswith(API + "/"):
        raise FilingError("refusing a request outside the GitHub API")
    request = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with _OPENER.open(request, timeout=REQUEST_TIMEOUT) as response:
            return (response.status, {k.casefold(): v for k, v in response.headers.items()},
                    response.read(RESPONSE_LIMIT))
    except urllib.error.HTTPError as error:
        try:
            data = error.read(RESPONSE_LIMIT) if error.fp is not None else b""
        except (OSError, http.client.HTTPException):
            data = b""
        finally:
            error.close()
        return error.code, {k.casefold(): v for k, v in (error.headers or {}).items()}, data
    except http.client.HTTPException as error:
        raise FilingError(f"cannot reach GitHub: {error.__class__.__name__}") from None
    except (urllib.error.URLError, OSError) as error:
        # The reason only: never the request, which carries the credential.
        reason = getattr(error, "reason", None) or error.__class__.__name__
        raise FilingError(f"cannot reach GitHub: {str(reason)[:ERROR_CHARS]}") from None


def key_path(explicit: Path | None) -> Path | None:
    """The App key: ``--app-key-file``, else the filer unit's systemd
    credential ``feedback-app.pem``; None when neither is set."""
    if explicit:
        return Path(explicit)
    credentials = os.getenv("CREDENTIALS_DIRECTORY", "")
    return Path(credentials) / KEY_CREDENTIAL if credentials else None


def load_app_key(path: Path) -> Any:
    """The App's RSA private key. The file must be owned by this user or
    root and readable by nobody else. Errors never name the path or show
    its contents."""
    from cryptography.exceptions import UnsupportedAlgorithm
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    try:
        with open(path, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise FilingError("the App key is not a regular file")
            data = handle.read(KEY_BYTES)
    except OSError as error:
        raise FilingError(f"cannot read the App key: {error.strerror or 'error'}") from None
    if info.st_mode & 0o077 or info.st_uid not in (os.getuid(), 0):
        raise FilingError("the App key file must be owned by this user (or root) "
                          "and readable by nobody else (mode 0400 or 0600)")
    try:
        key = serialization.load_pem_private_key(data, password=None)
    except (ValueError, TypeError, UnsupportedAlgorithm):
        raise FilingError("the App key is not an unencrypted PEM private key") from None
    finally:
        del data
    if not isinstance(key, rsa.RSAPrivateKey):
        raise FilingError("the App key is not an RSA key")
    return key


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def app_jwt(key: Any, app_id: str, now: float) -> str:
    """A short-lived App JWT (RS256), as GitHub documents: issued a minute
    in the past for clock drift, valid for ``JWT_SECONDS``."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    issuer: Any = int(app_id) if app_id.isdigit() else app_id
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"},
                                separators=(",", ":")).encode())
    claims = _b64url(json.dumps({"iat": int(now) - 60, "exp": int(now) + JWT_SECONDS,
                                 "iss": issuer}, separators=(",", ":")).encode())
    signing_input = f"{header}.{claims}".encode("ascii")
    signature = key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    return f"{header}.{claims}.{_b64url(signature)}"


def comment_target(item: dict[str, Any]) -> int | None:
    """The issue number of a ``comment:<url>`` target in the item's own
    repository, None for a new issue; a malformed target raises."""
    target = str(item.get("target") or "new-issue")
    if target == "new-issue":
        return None
    match = issue_url_pattern(str(item["repo"])).match(target.removeprefix("comment:"))
    if not target.startswith("comment:") or match is None:
        raise FilingError("its target is neither a new issue nor an issue of its repository")
    return int(match.group(1))


# A GitHub App's slug, as ``GET /app`` names it.
_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,98}$")


def accepted_hashes(item: dict[str, Any]) -> set[str]:
    """The hashes of what she last wrote to an item's issue: one, or while an
    edit is in flight the one before it and the one being sent (stored
    "old,new"), so an edit whose answer was lost is not taken for a
    person's. Empty when unknown (an adopted issue): then every update is a
    comment."""
    return {value for value in str(item.get("issue_body_sha") or "").split(",") if value}


def _message(response: Response) -> str:
    data = response.data
    message = data.get("message", "") if isinstance(data, dict) else ""
    return " ".join(str(message).split())[:RESPONSE_MESSAGE_CHARS]


def _dict(data: Any) -> dict[str, Any]:
    """A JSON answer as a dict ({} for anything else)."""
    return data if isinstance(data, dict) else {}


# Anything shaped like a JWT or a GitHub token, whoever's.
# No word boundary before the prefixes: "token_ghs_..." must match too.
_CREDENTIAL_SHAPES = re.compile(
    r"eyJ[\w-]*(?:\.[\w-]*){0,2}|gh[a-z]_\w+|github_pat_\w+"
    r"|(?<![A-Za-z0-9])v1\.[0-9a-f]{40}(?![0-9a-f])")


def _block_sigterm() -> bool:
    """Hold SIGTERM back (it stays pending) while the run cleans up."""
    try:
        signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
        return True
    except (AttributeError, ValueError, OSError):
        return False


def _unblock_sigterm(blocked: bool) -> None:
    if blocked:
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})


def _redact(text: str, auth: str) -> str:
    """``text`` with the request's credential, and anything shaped like a
    JWT or a token, removed, in case an answer echoes one. Done before any
    truncation, so no fragment survives."""
    for secret in {auth, auth.removeprefix("Bearer ")}:
        if len(secret) >= 8:
            text = text.replace(secret, "[redacted]")
    return _CREDENTIAL_SHAPES.sub("[redacted]", text)


class GitHub:
    """GitHub's REST API for the filer: every request audited, rate limits
    and back-off read from (and kept in) ``feedback_filings``."""

    def __init__(self, memory: Any, send: Send, *, clock: Callable[[], float],
                 sleep: Callable[[float], None]):
        self.memory, self.send, self.clock, self.sleep = memory, send, clock, sleep
        self.stop_at = 0.0
        self.stop_reason = ""

    # -- local limits from the audit -----------------------------------
    def wait_until(self) -> tuple[float, str]:
        """When the filer may send again, and why it may not now."""
        now = self.clock()
        rows = self.memory.feedback_filings(since=now - 86400.0)
        retry = max((float(row["retry_at"] or 0) for row in rows), default=0.0)
        retry = max(retry, self.stop_at)
        if retry > now:
            return retry, self.stop_reason or "GitHub asked the filer to wait"
        return 0.0, ""

    def creations(self) -> list[dict[str, Any]]:
        return [row for row in self.memory.feedback_filings(since=self.clock() - 86400.0)
                if row["request"].startswith("POST /repos/")]

    def patches_today(self) -> int:
        """Issue edits that succeeded in the last day."""
        return sum(1 for row in self.memory.feedback_filings(since=self.clock() - 86400.0)
                   if row["request"].startswith("PATCH /repos/") and
                   200 <= int(row["http_status"] or 0) < 300)

    def check_caps(self) -> None:
        """Before an item is touched: the hourly and daily caps on issues
        and comments created, and any wait GitHub asked for."""
        now = self.clock()
        made = [row for row in self.creations()
                if 200 <= int(row["http_status"] or 0) < 300]
        hour = [row for row in made if float(row["at"]) >= now - 3600.0]
        if len(hour) >= HOURLY_FILINGS:
            raise CapReached(f"the hourly cap of {HOURLY_FILINGS} filings is reached",
                             float(hour[0]["at"]) + 3600.0)
        if len(made) >= DAILY_FILINGS:
            raise CapReached(f"the daily cap of {DAILY_FILINGS} filings is reached",
                             float(made[0]["at"]) + 86400.0)
        retry, reason = self.wait_until()
        if retry:
            raise Throttled(reason, retry)

    def space(self) -> None:
        """Right before an issue or comment is created: at least
        ``FILING_SPACING`` after the last attempt (waited here)."""
        rows = self.creations()
        if rows:
            wait = float(rows[-1]["at"]) + FILING_SPACING - self.clock()
            if wait > 0:
                self.sleep(wait)

    def _backoff(self, retry_after: float) -> float:
        """Exponential from ``BACKOFF_START``, doubling with each throttled
        answer since the last issue or comment created, and never before
        ``Retry-After``."""
        streak = 0
        for row in reversed(self.memory.feedback_filings(since=self.clock() - 7 * 86400.0)):
            status = int(row["http_status"] or 0)
            if 200 <= status < 300 and row["request"].startswith("POST /repos/"):
                break
            if status in (403, 429) and row["retry_at"]:
                streak += 1
        delay = min(BACKOFF_MAX, BACKOFF_START * 2 ** streak)
        return max(delay, retry_after)

    # -- requests --------------------------------------------------------
    def request(self, method: str, path: str, *, auth: str, body: Any = None,
                query: dict[str, Any] | None = None, item_id: int | None = None,
                repo: str = "", audit_url: Callable[[Any], str] | None = None,
                finishing: bool = False, cleanup: bool = False) -> Response:
        """One request; raises ``Throttled`` instead of sending while
        throttled, and ``FilingError`` on a non-2xx answer. ``finishing``
        (reading back an issue just created) is sent despite a low quota
        noticed in this run, which stops only later requests; ``cleanup``
        (revoking this run's token) is sent despite any local wait."""
        retry, reason = self.wait_until()
        if retry and not cleanup and not (finishing and retry == self.stop_at):
            raise Throttled(reason, retry)
        url = API + path + (("?" + urllib.parse.urlencode(query)) if query else "")
        headers = {"Accept": "application/vnd.github+json", "User-Agent": USER_AGENT,
                   "X-GitHub-Api-Version": API_VERSION, "Authorization": auth}
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        at = self.clock()
        row: dict[str, Any] = {"item_id": item_id, "at": at, "request": f"{method} {path}",
                               "repo": repo}
        try:
            status, response_headers, raw = self.send(method, url, headers, payload)
        except FilingError as error:
            row["error"] = _redact(str(error), auth)[:ERROR_CHARS]
            self.memory.record_feedback_filing(row)
            raise FilingError(row["error"]) from None
        except Exception as error:
            # Anything else from the transport: its type only.
            row["error"] = f"cannot reach GitHub: {error.__class__.__name__}"
            self.memory.record_feedback_filing(row)
            raise FilingError(row["error"]) from None
        finally:
            del headers
        try:
            data = json.loads(raw or b"null")
        except ValueError:
            data = None
        response = Response(status, {k.casefold(): v for k, v in response_headers.items()},
                            data)
        row["http_status"] = status
        retry_after = self._retry_after(response, at)
        remaining = response.headers.get("x-ratelimit-remaining", "")
        message = _redact(_message(response), auth)
        throttled = status == 429 or (status == 403 and (
            "retry-after" in response.headers or remaining == "0" or
            "rate limit" in message.casefold()))
        # The floor is for the core quota: the search quota is 30 a minute,
        # so its remaining count is always under it.
        resource = response.headers.get("x-ratelimit-resource", "").strip().casefold()
        limit = response.headers.get("x-ratelimit-limit", "")
        core = resource == "core" or (not resource and not (limit.isdigit() and
                                                            int(limit) < 1000))
        if throttled:
            row["retry_at"] = at + self._backoff(retry_after)
            row["error"] = (f"throttled by GitHub ({status}): " + message)[:ERROR_CHARS]
        elif core and remaining.isdigit() and int(remaining) < RATE_FLOOR:
            reset = response.headers.get("x-ratelimit-reset", "")
            self.stop_at = float(reset) if reset.isdigit() else at + BACKOFF_START
            self.stop_reason = f"GitHub's remaining request quota is under {RATE_FLOOR}"
            row["retry_at"] = self.stop_at
        elif not 200 <= status < 300:
            row["error"] = (f"GitHub answered {status}: " + message)[:ERROR_CHARS]
        if 200 <= status < 300 and audit_url is not None:
            row["issue_url"] = audit_url(data)
        self.memory.record_feedback_filing(row)
        if throttled:
            raise Throttled(row["error"], row["retry_at"])
        if not 200 <= status < 300:
            raise FilingError(row["error"])
        return response

    @staticmethod
    def _retry_after(response: Response, at: float) -> float:
        value = response.headers.get("retry-after", "").strip()
        if value.isdigit():
            return float(value)
        reset = response.headers.get("x-ratelimit-reset", "")
        if response.headers.get("x-ratelimit-remaining") == "0" and reset.isdigit():
            return max(0.0, float(reset) - at)
        return 0.0

    def pages(self, path: str, *, auth: str, repo: str, item_id: int | None = None,
              query: dict[str, Any] | None = None) -> list[Any]:
        """Up to ``PAGES`` pages of a list endpoint, 100 a page."""
        out: list[Any] = []
        for page in range(1, PAGES + 1):
            response = self.request("GET", path, auth=auth, repo=repo, item_id=item_id,
                                    query={**(query or {}), "per_page": 100, "page": page})
            batch = response.data if isinstance(response.data, list) else []
            out.extend(batch)
            if len(batch) < 100:
                break
        return out


class Filer:
    """One run of ``feedback file``."""

    def __init__(self, memory: Any, character: str, *, private: Iterable[str],
                 app_id: str = "", key: Any = None, send: Send | None = None,
                 clock: Callable[[], float] | None = None,
                 sleep: Callable[[float], None] | None = None,
                 out: Callable[[str], None] = print):
        self.memory, self.character = memory, character
        self.private = list(private)
        self.app_id = app_id
        self._key = key
        clock = clock or time.time
        self.github = GitHub(memory, send or urllib_send, clock=clock,
                             sleep=sleep or time.sleep)
        self.clock = clock
        self.out = out
        self._sessions: dict[str, Session] = {}
        # Repositories the App is not installed on, found in this run.
        self._not_installed: set[str] = set()
        # The App's slug (``GET /app``), read once a run: its issues are
        # written by "<slug>[bot]". None until read, "" when unknown (then
        # nothing is adopted).
        self._slug: str | None = None
        self.failures = 0

    # -- the queue -------------------------------------------------------
    def recover(self) -> None:
        """Items a crashed run left behind: ``checking`` goes back to
        ``approved`` (nothing was created). ``filing`` whose create the audit
        shows succeeded (or whose URL was kept) is filed, unverified
        (``filed-unlabelled`` for an issue: its labels and type were never
        read back), and counts as sent with its current text (an item being
        filed is never rendered again). Any other ``filing`` becomes
        ``failed``, since
        GitHub may have created it: it is tried again after a day, when the
        remote check adopts such an issue."""
        for item in self.memory.feedback_items(self.character, status="checking", limit=1000):
            self.memory.update_feedback(self.character, item["id"], expect_status=("checking",),
                                        fields={"status": "approved"})
        for item in self.memory.feedback_items(self.character, status="filing", limit=1000):
            url = item.get("issue_url") or ""
            if not url:
                created = [row for row in self.memory.feedback_filings(item_id=item["id"])
                           if row["request"].startswith("POST /repos/") and
                           200 <= int(row["http_status"] or 0) < 300 and row["issue_url"]]
                url = created[-1]["issue_url"] if created else ""
            if url:
                # Being filed, its text never changed since the claim, and
                # its related issues were kept before the create: the hash
                # is of exactly what was sent.
                self._adopt_earlier(item, url, "filing", "a filer run stopped after creating "
                                                         "it", sent=True)
                continue
            self.memory.update_feedback(
                self.character, item["id"], expect_status=("filing",),
                fields={"status": "failed", "error": (
                    "a filer run stopped while filing it; it is tried again after a "
                    "day, and an issue GitHub made of it then is adopted")})

    def approved(self) -> list[dict[str, Any]]:
        items = self.memory.feedback_items(self.character, status="approved", limit=1000)
        return sorted(items, key=lambda item: (float(item["decided_at"] or 0), item["id"]))

    def refusal(self, item: dict[str, Any]) -> str:
        """Why ``item`` may not be filed now, or "". A term match withholds it."""
        if item.get("withheld"):
            return "withheld: it names a private term"
        if (not feedback.readable(item) or
                float(item["screened_at"] or 0) < float(item["decided_at"] or 0)):
            return "not yet screened by the running bot since it was queued or changed"
        copy = dict(item)
        if feedback.screen([copy], self.private):
            self.memory.withhold_feedback(self.character, [item["id"]])
            return "withheld: it names a private term"
        if item["repo"] not in feedback.REPOS:
            return "its repository is not one the playtester files to"
        if str(item.get("subject") or "").startswith(feedback.STRICT_LEGACY_PREFIX):
            return "a per-map strict-route draft of before: the running bot merges it"
        return ""

    def run(self, *, dry_run: bool = False, limit: int = HOURLY_FILINGS) -> int:
        """File up to ``limit`` queued items, then update the issues due an
        update (``sync``): a cap of the filer's own (``CapReached``) stops
        only what it limits, GitHub asking to wait stops the run. Returns an
        exit status."""
        self.recover()
        items = self.approved()
        ready: list[dict[str, Any]] = []
        for item in items:
            reason = self.refusal(item)
            if reason:
                self.out(f"#{item['id']} {feedback.short_fingerprint(item['fingerprint'])} "
                         f"skipped: {reason}")
            else:
                ready.append(item)
        due = self.due()
        if not ready and not due:
            self.out("No queued item is ready to file and no issue is due an update.")
            return 0
        if dry_run or self._key is None:
            why = "dry run" if dry_run else "no App key"
            self.out(f"{why}: nothing is sent; {len(ready)} queued "
                     f"item{'s' if len(ready) != 1 else ''} stay queued. "
                     "File them by hand from these Markdown copies:")
            for item in ready:
                self.out(f"\n===== #{item['id']} "
                         f"{feedback.short_fingerprint(item['fingerprint'])} =====")
                self.out(feedback.markdown_copy(item))
            for item in due:
                self.out(f"#{item['id']} {feedback.short_fingerprint(item['fingerprint'])} "
                         f"is due an update of {item['issue_url']}")
            return 0
        if not self.app_id:
            self.out("ERROR set --app-id (or ATRINIK_PLAYTESTER_FEEDBACK_APP_ID)")
            return 2
        previous = self._on_sigterm()
        try:
            filed = 0
            for item in ready:
                if filed >= max(0, limit):
                    break
                if item["repo"] in self._not_installed:
                    # Held with no request: it takes no filing slot.
                    text = f"held: the feedback App is not installed on {item['repo']}"
                    self._set(int(item["id"]), ("approved",), error=text[:ERROR_CHARS])
                    self.out(f"#{item['id']} {text}")
                    continue
                try:
                    self.file(item)
                    if item["repo"] not in self._not_installed:
                        filed += 1
                except CapReached as error:
                    # Only filing stops: issues are still updated below.
                    self._stopped(error, "filing ")
                    break
                except Throttled as error:
                    self._stopped(error)
                    return 0
                except Exception as error:
                    # Never stranded mid-way, and never a request in the text.
                    self._fail(int(item["id"]), ("checking", "filing"),
                               f"internal error ({error.__class__.__name__}); nothing "
                               "more was sent for it")
            try:
                self.sync()
            except Throttled as error:
                self._stopped(error)
                return 0
        finally:
            # A SIGTERM now waits until the token is revoked and the key
            # forgotten, then reaches the handler the run started with.
            blocked = _block_sigterm()
            try:
                self.close()
            finally:
                if previous is not None:
                    signal.signal(signal.SIGTERM, previous)
                _unblock_sigterm(blocked)
        return 1 if self.failures else 0

    def _stopped(self, error: Throttled, what: str = "") -> None:
        when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(error.retry_at))
        self.out(f"{what}stopped: {error}; trying again after {when}")

    @staticmethod
    def _on_sigterm() -> Any:
        """Turn SIGTERM (systemd stopping the unit) into an exit through
        ``close``, so the token is revoked. None off the main thread."""
        def stop(signum: int, frame: Any) -> None:
            raise SystemExit(128 + signum)
        try:
            return signal.signal(signal.SIGTERM, stop)
        except ValueError:
            return None

    # -- one item ----------------------------------------------------------
    def _claim(self, item_id: int, expect: str, status: str, updated_at: float) -> bool:
        """Move an item on only while it is unwithheld, its text unchanged
        and screened by the running bot since its change and its approval
        (one statement: a withhold or an edit in between wins)."""
        return self.memory.update_feedback(
            self.character, item_id, expect_status=(expect,), fields={"status": status},
            updated_at=updated_at, screened_after_decision=True)

    def file(self, item: dict[str, Any]) -> None:
        item_id, short = int(item["id"]), feedback.short_fingerprint(item["fingerprint"])
        self.github.check_caps()
        if not self._claim(item_id, "approved", "checking", item["updated_at"]):
            self.out(f"#{item_id} {short} changed, was withheld or lost its screen "
                     "meanwhile; left alone")
            return
        # Exactly the text claimed, screened again here.
        item = self.memory.feedback_item(self.character, str(item_id)) or {}
        reason = self.refusal(item) if item.get("status") == "checking" else "changed"
        if reason:
            self._set(item_id, ("checking",), status="approved")
            self.out(f"#{item_id} {short} not filed: {reason}")
            return
        if item.get("issue_url"):
            # An earlier run filed it: adopted unverified, as recover() does.
            self._adopt_earlier(item, str(item["issue_url"]), "checking",
                                "an earlier run filed it")
            self.out(f"#{item_id} {short} was filed by an earlier run: {item['issue_url']}")
            return
        try:
            number = comment_target(item)
            session = self.session(item["repo"])
            adopt, related = self.candidates(item, session, number)
            if adopt is not None:
                self.adopt(item, adopt, related)
                return
            # Kept before the create, so a run that stops after it knows
            # exactly what was sent (recover).
            self._set(item_id, ("checking",), remote_candidates_json=json.dumps(related))
            item["remote_candidates_json"] = json.dumps(related)
            self.github.space()
        except Throttled:
            self._set(item_id, ("checking",), status="approved")
            raise
        except NotInstalled as error:
            # An owner step, not a failure: held, checked again next run.
            self._set(item_id, ("checking",), status="approved",
                      error=f"held: {error}"[:ERROR_CHARS])
            self.out(f"#{item_id} {short} held: {error}; the owner installs the App there")
            return
        except FilingError as error:
            self._fail(item_id, ("checking",), str(error))
            return
        if not self._claim(item_id, "checking", "filing", item["updated_at"]):
            self._set(item_id, ("checking",), status="approved")
            self.out(f"#{item_id} {short} was withheld or changed while it was checked; "
                     "not filed")
            return
        try:
            if number is None:
                self.create_issue(item, session, related)
            else:
                self.create_comment(item, session, number)
        except Throttled:
            # The create itself was refused: nothing exists on GitHub.
            self._set(item_id, ("filing",), status="approved")
            raise
        except FilingError as error:
            self._fail(item_id, ("filing",), str(error))

    def _adopt_earlier(self, item: dict[str, Any], url: str, expect: str, why: str, *,
                       sent: bool = False) -> None:
        """Filed with the issue (or comment) an earlier run created, which was
        never read back: counted as sent with the item's current text. With
        ``sent`` that text is exactly what was sent, and its hash is kept;
        otherwise there is no hash, and the next update is a comment."""
        comment = "#issuecomment-" in url
        fields: dict[str, Any] = {
            "status": "filed" if comment else "filed-unlabelled", "issue_url": url,
            "error": None if comment else f"{why}: labels and type were not read back"}
        if not comment:
            fields.update(synced_at=self.clock(), synced_updated_at=item["updated_at"],
                          synced_version=self._version(item),
                          issue_body_sha=(issue_sha(item["title"], self.outgoing(item))
                                          if sent else None))
        self.memory.update_feedback(self.character, int(item["id"]), expect_status=(expect,),
                                    fields=fields)

    def adopt(self, item: dict[str, Any], found: dict[str, Any],
              related: list[dict[str, str]]) -> None:
        """The item is already on GitHub, in an open issue (or comment) this
        App wrote that shows its fingerprint: filed with it, nothing
        created. Whether a person edited the issue since is unknown, so no
        hash is kept and every update of it is a comment, never an edit;
        the next sync sends the current report."""
        item_id = int(item["id"])
        url = str(found["url"])
        fields: dict[str, Any] = {"status": "filed", "issue_url": url, "error": None,
                                  "remote_candidates_json": json.dumps(related)}
        if "#issuecomment-" not in url:
            fields.update(issue_body_sha=None, synced_updated_at=0,
                          synced_version=self._version(item))
        self._set(item_id, ("checking",), **fields)
        self.out(f"#{item_id} {feedback.short_fingerprint(item['fingerprint'])} is already "
                 f"on GitHub: {url}")

    def _set(self, item_id: int, expect: tuple[str, ...], **fields: Any) -> bool:
        return self.memory.update_feedback(self.character, item_id, expect_status=expect,
                                           fields=fields)

    def _fail(self, item_id: int, expect: tuple[str, ...], error: str) -> None:
        """Failed: the running bot queues it again a day after this attempt
        (``decided_at``)."""
        self.failures += 1
        self._set(item_id, expect, status="failed", error=error[:ERROR_CHARS],
                  decided_at=self.clock())
        self.out(f"#{item_id} failed: {error[:ERROR_CHARS]}")

    def session(self, repo: str) -> Session:
        """The repository's installation token (``issues: write`` for this
        one repository) and labels, made once a run."""
        if repo in self._sessions:
            return self._sessions[repo]
        if repo in self._not_installed:
            raise NotInstalled(f"the feedback App is not installed on {repo}")
        owner, name = repo.split("/", 1)
        jwt = app_jwt(self._key, self.app_id, self.clock())
        try:
            if self._slug is None:
                try:
                    app = self.github.request("GET", "/app", auth=f"Bearer {jwt}", repo=repo)
                    slug = _dict(app.data).get("slug")
                    self._slug = slug if isinstance(slug, str) and _SLUG.match(slug) else ""
                except Throttled:
                    raise
                except FilingError:
                    # Unknown: nothing is adopted, fingerprint hits are related.
                    self._slug = ""
            try:
                installation = self.github.request(
                    "GET", f"/repos/{owner}/{name}/installation", auth=f"Bearer {jwt}",
                    repo=repo)
            except Throttled:
                raise
            except FilingError as error:
                if not str(error).startswith("GitHub answered 404"):
                    raise
                self._not_installed.add(repo)
                raise NotInstalled(f"the feedback App is not installed on {repo}") from None
            installation_id = _dict(installation.data).get("id")
            if not isinstance(installation_id, int):
                raise FilingError("the App is not installed on the repository")
            minted = self.github.request(
                "POST", f"/app/installations/{installation_id}/access_tokens",
                auth=f"Bearer {jwt}", repo=repo,
                body={"repositories": [name], "permissions": {"issues": "write"}})
        finally:
            del jwt
        token = _dict(minted.data).get("token")
        if not isinstance(token, str) or not token:
            raise FilingError("GitHub returned no installation token")
        session = Session(token)
        self._sessions[repo] = session
        labels = self.github.pages(f"/repos/{owner}/{name}/labels",
                                   auth=f"Bearer {session.token}", repo=repo)
        session.labels = {str(label.get("name", "")).casefold(): str(label.get("name", ""))
                          for label in labels if isinstance(label, dict)}
        return session

    def close(self) -> None:
        """Revoke this run's tokens and forget them, also while throttled."""
        try:
            for repo, session in list(self._sessions.items()):
                try:
                    self.github.request("DELETE", "/installation/token",
                                        auth=f"Bearer {session.token}", repo=repo,
                                        cleanup=True)
                except Exception:
                    pass
        finally:
            self._sessions.clear()
            self._key = None

    def _ours(self, data: Any, *, comment: bool = False) -> bool:
        """Whether this App wrote an issue or comment: its author is
        "<slug>[bot]" (GitHub leaves ``performed_via_github_app`` empty on
        issues an App opens), or for a comment ``performed_via_github_app``
        is this App. Only then may it be adopted; with the slug unknown,
        no issue is."""
        if not isinstance(data, dict):
            return False
        user = data.get("user")
        login = user.get("login") if isinstance(user, dict) else None
        if self._slug and login == f"{self._slug}[bot]":
            return True
        app = data.get("performed_via_github_app")
        return (comment and self.app_id.isdigit() and isinstance(app, dict) and
                app.get("id") == int(self.app_id))

    def candidates(self, item: dict[str, Any], session: Session, number: int | None
                   ) -> tuple[dict[str, Any] | None, list[dict[str, str]]]:
        """What GitHub already has of this item (4.10.2): the open issue (or
        comment, for a ``comment:`` target) this App wrote that shows its
        fingerprint outside a code block, to adopt (the closed issue a
        recurrence came back after too, once reopened); and related issues:
        every other issue that shows the fingerprint (closed, or not this
        App's), and for a new issue one with the subject's map path or name
        in its title. Neither the item's own issue nor the one a recurrence
        came back after (it has its own line) is related."""
        repo, item_id = str(item["repo"]), int(item["id"])
        short = feedback.short_fingerprint(item["fingerprint"])
        auth = f"Bearer {session.token}"
        if number is not None:
            comments = self.github.pages(f"/repos/{repo}/issues/{number}/comments",
                                         auth=auth, repo=repo, item_id=item_id)
            pattern = issue_url_pattern(repo, comment=True)
            for comment in comments:
                if not isinstance(comment, dict):
                    continue
                url = str(comment.get("html_url", ""))
                if (pattern.match(url) and self._ours(comment, comment=True) and short in
                        feedback.fingerprints_outside_code(str(comment.get("body") or ""))):
                    return {"url": url}, []
            return None, []
        pattern = issue_url_pattern(repo)
        own = str(item.get("issue_url") or "")
        # Never related: its own issue, and the closed issue it came back
        # after (it has its own line). That one is adopted if it is open
        # (reopened) and hers.
        skip = {str(item.get("previous_issue_url") or ""), own}
        adopt: dict[str, Any] | None = None
        found: dict[str, str] = {}
        searches = [(f'repo:{repo} is:issue "{short}"', "fingerprint", short)]
        searches += [(f'repo:{repo} is:issue in:title "{term}"', "title", term)
                     for term in feedback.search_terms(str(item["subject"]))]
        for query, match, needle in searches:
            response = self.github.request("GET", "/search/issues", auth=auth, repo=repo,
                                           item_id=item_id,
                                           query={"q": query, "per_page": 30})
            results = _dict(response.data).get("items", [])
            results = results if isinstance(results, list) else []
            for issue in results:
                if not isinstance(issue, dict) or "pull_request" in issue:
                    continue
                url = str(issue.get("html_url", ""))
                if not pattern.match(url):
                    continue
                if match == "fingerprint":
                    if short not in feedback.fingerprints_outside_code(
                            str(issue.get("body") or "")):
                        continue
                    number_of = issue.get("number")
                    if (issue.get("state") == "open" and self._ours(issue) and
                            isinstance(number_of, int) and url != own and
                            (adopt is None or number_of < adopt["number"])):
                        if adopt is not None:
                            found.setdefault(adopt["url"], "fingerprint")
                        adopt = {"url": url, "number": number_of}
                        continue
                elif needle.casefold() not in str(issue.get("title") or "").casefold():
                    continue
                found.setdefault(url, match)
        if adopt is not None:
            found.pop(adopt["url"], None)
        return adopt, [{"url": url, "match": match} for url, match in found.items()
                       if url not in skip][:feedback.RELATED_LIMIT]

    def outgoing(self, item: dict[str, Any], related: list[dict[str, str]] | None = None
                 ) -> str:
        """The body sent for an item (feedback.outgoing)."""
        return feedback.outgoing(item, related)

    def create_issue(self, item: dict[str, Any], session: Session,
                     related: list[dict[str, str]] | None = None) -> None:
        item_id, repo = int(item["id"]), str(item["repo"])
        body = self.outgoing(item, related or [])
        wanted = feedback.clean_labels([*feedback.labels(item), feedback.FILED_LABEL])
        sendable = [session.labels[label.casefold()] for label in wanted
                    if label.casefold() in session.labels]
        absent = [label for label in wanted if label.casefold() not in session.labels]
        kind = feedback.issue_type(item)
        payload: dict[str, Any] = {"title": item["title"], "body": body,
                                   "labels": sendable, "type": kind}
        pattern = issue_url_pattern(repo)

        def url_of(data: Any) -> str:
            url = str((data or {}).get("html_url", "")) if isinstance(data, dict) else ""
            return url if pattern.match(url) else ""

        auth = f"Bearer {session.token}"
        created = self.github.request("POST", f"/repos/{repo}/issues", auth=auth, body=payload,
                                      repo=repo, item_id=item_id, audit_url=url_of)
        url = url_of(created.data)
        number = (created.data or {}).get("number") if isinstance(created.data, dict) else None
        if not url or not isinstance(number, int):
            raise FilingError("GitHub created an issue but returned no usable URL")
        # Kept at once: a failure from here on must not file it twice. The
        # hash is of the issue as GitHub holds it (what was sent, unless the
        # answer says otherwise), so a later edit by a person is noticed.
        made = _dict(created.data)
        self._set(item_id, ("filing",), issue_url=url,
                  remote_candidates_json=json.dumps(related or []),
                  issue_body_sha=issue_sha(*self._written(made, item["title"], body)),
                  synced_at=self.clock(), synced_updated_at=item["updated_at"],
                  synced_version=self._version(item))
        missing = list(absent)
        try:
            back = self.github.request("GET", f"/repos/{repo}/issues/{number}", auth=auth,
                                       repo=repo, item_id=item_id, finishing=True)
            data = _dict(back.data)
            shown_labels = data.get("labels")
            present = {str(label.get("name", "")).casefold()
                       for label in (shown_labels if isinstance(shown_labels, list) else [])
                       if isinstance(label, dict)}
            missing += [label for label in sendable if label.casefold() not in present]
            shown = data.get("type")
            type_missing = not (isinstance(shown, dict) and shown.get("name") == kind)
        except Exception:
            # Throttled, failed or malformed: it exists, unverified.
            missing, type_missing = missing + ["(not read back)"], True
        if missing or type_missing:
            parts = ([f"labels {', '.join(missing)}"] if missing else []) + (
                [f"type {kind}"] if type_missing else [])
            self._set(item_id, ("filing",), status="filed-unlabelled",
                      error=f"filed without {' and '.join(parts)}"[:ERROR_CHARS])
            self.out(f"#{item_id} filed without {' and '.join(parts)}: {url}")
        else:
            self._set(item_id, ("filing",), status="filed", error=None)
            self.out(f"#{item_id} filed: {url}")

    def create_comment(self, item: dict[str, Any], session: Session, number: int) -> None:
        item_id, repo = int(item["id"]), str(item["repo"])
        pattern = issue_url_pattern(repo, comment=True)

        def url_of(data: Any) -> str:
            url = str((data or {}).get("html_url", "")) if isinstance(data, dict) else ""
            return url if pattern.match(url) else ""

        created = self.github.request("POST", f"/repos/{repo}/issues/{number}/comments",
                                      auth=f"Bearer {session.token}",
                                      body={"body": self.outgoing(item, [])}, repo=repo,
                                      item_id=item_id, audit_url=url_of)
        url = url_of(created.data)
        if not url:
            raise FilingError("GitHub created a comment but returned no usable URL")
        self._set(item_id, ("filing",), status="filed", issue_url=url, error=None)
        self.out(f"#{item_id} filed as a comment: {url}")

    # -- keeping issues up to date (the sync) --------------------------------
    @staticmethod
    def _written(data: dict[str, Any], title: str, body: str) -> tuple[str, str]:
        """The title and body GitHub answered with, else those sent."""
        shown_title, shown_body = data.get("title"), data.get("body")
        return (shown_title if isinstance(shown_title, str) else title,
                shown_body if isinstance(shown_body, str) else body)

    @staticmethod
    def _version(item: dict[str, Any]) -> str:
        """The relevant component version in an item's text."""
        try:
            evidence = json.loads(item.get("evidence_json") or "{}")
        except ValueError:
            evidence = {}
        versions = evidence.get("versions") if isinstance(evidence, dict) else None
        return feedback.relevant_version(str(item["repo"]), versions)

    def due(self) -> list[dict[str, Any]]:
        """Filed new issues due an update: text changed since it was last
        sent, sent a day or more ago, screened by the running bot since the
        change and in the last 15 minutes (BotMemory.feedback_items_to_sync),
        and passing this process's own screen."""
        ready = []
        for item in self.memory.feedback_items_to_sync(self.character, now=self.clock()):
            if issue_url_pattern(str(item["repo"])).match(str(item["issue_url"] or "")) is None:
                continue
            if self.refusal(item):
                continue
            ready.append(item)
        return ready

    def sync(self) -> None:
        """Update the issues due an update, oldest update first: at most
        ``SYNCS_PER_RUN`` a run and ``DAILY_PATCHES`` body edits a day. An
        item that needs what a cap stops (a comment past the filing caps, an
        edit past ``DAILY_PATCHES``) is skipped and stays due; GitHub asking
        to wait stops them all."""
        for item in self.due()[:SYNCS_PER_RUN]:
            try:
                self.sync_one(item)
            except CapReached as error:
                # Stays due: the next run under the cap sends it.
                self.out(f"#{item['id']} not updated now: {error}")
            except Throttled:
                raise
            except NotInstalled as error:
                # An owner step, not a failure: kept, tried again after a day.
                text = f"held: {error}"[:ERROR_CHARS]
                self._set(int(item["id"]), (str(item["status"]),), error=text,
                          synced_at=self.clock())
                self.out(f"#{item['id']} {text}")
            except FilingError as error:
                # Kept in its status and tried again after a day.
                self.failures += 1
                text = (SYNC_ERROR + str(error))[:ERROR_CHARS]
                self._set(int(item["id"]), (str(item["status"]),), error=text,
                          synced_at=self.clock())
                self.out(f"#{item['id']} {text}")

    def _sendable(self, item: dict[str, Any]) -> dict[str, Any] | None:
        """The item read again right before a write to its issue, or None
        when that text may not be sent now: its status, text (``updated_at``)
        or issue changed, it was withheld, it is not a new issue of the
        playtester's own text, the running bot has not screened it since its
        change and in the last ``FEEDBACK_SYNC_SCREEN_SECONDS``, or it fails
        this process's own screen."""
        current = self.memory.feedback_item(self.character, str(item["id"])) or {}
        if (current.get("status") != item["status"] or current.get("withheld") or
                current.get("updated_at") != item["updated_at"] or
                current.get("issue_url") != item["issue_url"] or
                current.get("target") != "new-issue" or current.get("edited") or
                float(current.get("screened_at") or 0) <
                max(float(current.get("updated_at") or 0),
                    self.clock() - FEEDBACK_SYNC_SCREEN_SECONDS) or
                self.refusal(current)):
            return None
        return current

    def sync_one(self, item: dict[str, Any]) -> None:
        item_id, repo = int(item["id"]), str(item["repo"])
        status, short = str(item["status"]), feedback.short_fingerprint(item["fingerprint"])
        match = issue_url_pattern(repo).match(str(item["issue_url"] or ""))
        if match is None:
            return
        number = int(match.group(1))
        session = self.session(repo)
        auth = f"Bearer {session.token}"
        shown = _dict(self.github.request("GET", f"/repos/{repo}/issues/{number}", auth=auth,
                                          repo=repo, item_id=item_id).data)
        state = shown.get("state")
        if state == "closed":
            if shown.get("state_reason") == "completed":
                # A recurrence in a newer version than this files a new issue.
                self._set(item_id, (status,), status="fixed",
                          fixed_version=item.get("synced_version") or self._version(item))
                self.out(f"#{item_id} {short}: {item['issue_url']} was closed as completed")
            else:
                self._set(item_id, (status,), status="closed")
                self.out(f"#{item_id} {short}: {item['issue_url']} was closed; it is left "
                         "alone for good")
            return
        if state != "open":
            raise FilingError("GitHub returned no usable issue")
        changed = f"#{item_id} {short} changed meanwhile; updated by a later run"
        # Exactly the text the running bot screened, read again now.
        current = self._sendable(item)
        if current is None:
            self.out(changed)
            return
        body = self.outgoing(current)
        sent = issue_sha(current["title"], body)
        fields: dict[str, Any] = {}
        remote = issue_sha(shown.get("title"), shown.get("body"))
        if remote == sent:
            # It already shows exactly this text: nothing to send.
            fields["issue_body_sha"] = remote
            how = "found up to date"
        elif remote in accepted_hashes(current):
            if self.github.patches_today() >= DAILY_PATCHES:
                raise CapReached(f"the daily cap of {DAILY_PATCHES} issue updates is "
                                 "reached", self.clock() + 3600.0)
            # Both hashes count as hers while the edit is in flight, and the
            # write is the last check: status, text and screen unchanged.
            if (self._sendable(current) is None or not self.memory.update_feedback(
                    self.character, item_id, expect_status=(status,),
                    fields={"issue_body_sha": f"{remote},{sent}"},
                    updated_at=current["updated_at"], require_screened=True)):
                self.out(changed)
                return
            edited = self.github.request(
                "PATCH", f"/repos/{repo}/issues/{number}", auth=auth, repo=repo,
                item_id=item_id, body={"title": current["title"], "body": body})
            fields["issue_body_sha"] = issue_sha(*self._written(
                _dict(edited.data), current["title"], body))
            how = "updated"
        else:
            # A person edited it (or she cannot tell): her report goes below,
            # the issue stays as it is.
            note = EDITED_NOTE if accepted_hashes(current) else UNKNOWN_NOTE
            self.github.check_caps()
            self.github.space()
            # The spacing may have waited a minute: the last check.
            if self._sendable(current) is None:
                self.out(changed)
                return
            pattern = issue_url_pattern(repo, comment=True)
            self.github.request(
                "POST", f"/repos/{repo}/issues/{number}/comments", auth=auth, repo=repo,
                item_id=item_id, body={"body": f"{note}\n\n{body}"},
                audit_url=lambda data: (str(data.get("html_url", "")) if isinstance(data, dict)
                                        and pattern.match(str(data.get("html_url", "")))
                                        else ""))
            how = "commented on"
        fields.update(synced_at=self.clock(), synced_updated_at=current["updated_at"],
                      synced_version=self._version(current))
        # A failed or held update that now went through leaves no error.
        if str(current.get("error") or "").startswith((SYNC_ERROR, HELD_ERROR)):
            fields["error"] = None
        self._set(item_id, (status,), **fields)
        self.out(f"#{item_id} {short} {how} {item['issue_url']}")
