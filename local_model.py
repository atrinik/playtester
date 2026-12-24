"""The owner's local model endpoint: the HTTP client the optional offline
interpreter (interpreter.py), her model-made choices (choices.py) and her
text embeddings (embeddings.py) share.

An OpenAI-compatible endpoint the owner configures
(``POST {base}/v1/chat/completions``, or ``/v1/embeddings``). Nothing here knows the game: no
module of the package is imported, so neither user can reach the engine
through it.

- **The key** is read once from an owner-only regular file (mode 0400 or
  0600, at most ``KEY_FILE_LIMIT`` bytes, one key) and sent only in the
  ``Authorization`` header. It is never logged, shown or stored, and no
  error quotes the file.
- **No proxy, no redirect** (``urllib_transport``): the environment's proxy
  settings are ignored and a 3xx is never followed, so the key goes only to
  the configured host.
- **Errors.** ``send`` (and ``post``, which returns any 2xx body for its
  caller to parse) raises ``RetryableError`` for whatever says more
  about the endpoint than about the request (no connection, a timeout, a
  broken HTTP response, 3xx, 401/403/404/405/408/415/429, 5xx, a 200 that
  is no chat completion) and ``Refused`` for another 4xx or an answer cut
  at the token limit, and ``NoAnswer`` when the model reasoned until the
  token limit and gave no answer at all. Each user decides what a refusal
  or no answer means.
- **Reasoning.** Requests send no ``think`` field: through the owner's
  gateway (LiteLLM in front of Ollama) ``"think": false`` does not stop
  qwen3 thinking, it only moves the reasoning into ``content`` with a bare
  ``</think>``; without it the reasoning comes in ``reasoning_content``.
  ``split_message`` keeps any reasoning out of the answer either way, so
  each caller's ``max_tokens`` leaves room for it.
- **Streaming** (opt-in, ``stream_completion``; only the Sera chat uses
  it): the same request with ``"stream": true``, read as server-sent
  events (``data: {chunk}`` lines, ``data: [DONE]``). Each reasoning or
  content piece goes to a callback as it comes; the result is the message
  the non-streaming path returns (content, reasoning_content, tool_calls
  merged by index) and its finish_reason, so ``split_message`` treats
  both alike. ``StreamUnavailable`` (a
  ``RetryableError``) means nothing arrived: the caller may send the
  request once more without streaming.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import os
import re
import stat
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Iterable

KEY_FILE_LIMIT = 4096
# Answers that say the URL or the endpoint is wrong, whatever the request.
ENDPOINT_ERRORS = frozenset({404, 405, 415})
# A reasoning block: a paired one, or an unclosed one cut at the token
# limit (dropped to the end).
_THINK = re.compile(r"<think>(.*?)(?:</think>|\Z)", re.S | re.I)
_THINK_OPEN = re.compile(r"<think>", re.I)
_THINK_CLOSE = re.compile(r"</think>", re.I)
# Fields some OpenAI-compatible servers split the reasoning into: never
# the answer.
REASONING_FIELDS = ("reasoning_content", "reasoning")
_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.I)
# Budget for a background reader (leads, combat lessons) on the gateway's
# ``medium`` group. That group is qwen3:4b in its thinking-only form (its
# template always opens ``<think>``, so no field turns the reasoning off),
# and it reasons long: live on 2026-12-21 every lead and lesson request
# ran to its 3,072-token limit (about 28 s each) and gave no answer. Its
# context is 16,384 tokens: this budget plus a 6,000-character input and
# the system prompt stays inside it. At about 100 tokens a second a full
# budget takes about two minutes; BACKGROUND_TIMEOUT leaves room for a
# wait behind other requests and stays under the gateway's 300 s.
# A probe on 2026-12-21 (the medium node, a made-up two-sentence sign and
# the leads prompt): at temperature 0.6 it reasoned about 5,800 tokens
# (57 s) and answered valid JSON; at temperature 0 it was still reasoning
# at 6,000. Greedy decoding is what Qwen warns against for thinking
# models (endless repetition), so background readers send
# BACKGROUND_TEMPERATURE, the model's own default; each answer is
# validated strictly anyway.
BACKGROUND_MAX_TOKENS = 12288
BACKGROUND_TIMEOUT = 240.0
BACKGROUND_TEMPERATURE = 0.6
# After each background request, the reader waits at least this many
# times as long as the request took (background_wait), and every
# background reader waits as long after any of them (BackgroundGate), so
# together they hold a node that serves one request at a time for at most
# about a third of the time.
BACKGROUND_SHARE = 2.0
# A request this short barely held the node: no shared wait after it.
BACKGROUND_GATE_MIN_SECONDS = 1.0
# How long a reader waits to look again while another's request runs.
BACKGROUND_BUSY_SECONDS = 5.0


def background_wait(pace: float, took: float) -> float:
    """The wait after a background request that took ``took`` seconds:
    at least ``pace``, and at least BACKGROUND_SHARE times ``took``."""
    return max(pace, BACKGROUND_SHARE * max(0.0, took))


class BackgroundGate:
    """One background request at a time across the readers that share the
    medium node (leads, combat lessons), and after each one that took
    ``took`` seconds none for BACKGROUND_SHARE times ``took``: the readers'
    own spacing alone would let two of them hold it twice as long. Real
    time (``clock``), whatever clock a reader keeps. Thread-safe; never
    blocks."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self.clock = clock
        self._lock = threading.Lock()
        self._busy_since: float | None = None
        self._free_at = float("-inf")

    def acquire(self) -> float:
        """0 when the caller may send now (it must ``release`` after),
        else the seconds to wait before asking again."""
        with self._lock:
            now = self.clock()
            if self._busy_since is not None:
                return BACKGROUND_BUSY_SECONDS
            if now < self._free_at:
                return max(0.5, self._free_at - now)
            self._busy_since = now
            return 0.0

    def release(self) -> None:
        with self._lock:
            if self._busy_since is None:
                return
            now = self.clock()
            took = now - self._busy_since
            self._busy_since = None
            if took >= BACKGROUND_GATE_MIN_SECONDS:
                self._free_at = now + BACKGROUND_SHARE * took


# The one gate of this process's background readers.
BACKGROUND_GATE = BackgroundGate()


class LargeSlot:
    """The chat's key serves one request at a time, and background work on
    the large model uses it too (her journal's large pages, the daily
    digest, the review's words). One of them at a time, and none while the
    owner chats (``chatting``); the chat waits for the one that runs
    (``running``). Thread-safe; never blocks."""

    def __init__(self, chatting: Callable[[], bool] = lambda: False):
        self.chatting = chatting
        self._lock = threading.Lock()
        self.running = False

    def free(self) -> bool:
        return not self.running and not self.chatting()

    def take(self) -> bool:
        """Whether the caller may send now; it must ``release`` after."""
        if self.chatting():
            return False
        with self._lock:
            if self.running:
                return False
            self.running = True
            return True

    def release(self) -> None:
        self.running = False


class ConfigError(ValueError):
    """The configured endpoint or key file cannot be used."""


class RetryableError(Exception):
    """The endpoint did not answer this time: try again after a back-off."""


class TruncatedAnswer(ValueError):
    """The model stopped at its token limit (finish_reason "length")."""


class NoAnswer(Exception):
    """The model spent its whole token budget reasoning (finish_reason
    "length" with no answer): no answer this time, and nothing wrong with
    the endpoint or the request."""


class Refused(Exception):
    """The endpoint refused this request (another 4xx, or an answer cut at
    the token limit)."""


def endpoint_url(base: str, *, label: str = "model",
                 error: type[ValueError] = ConfigError,
                 suffix: str = "/chat/completions") -> str:
    """``{base}/v1/chat/completions`` (or ``{base}/v1{suffix}``); a base
    that already ends in /v1 or is the full path is kept."""
    base = base.strip()
    parts = urllib.parse.urlsplit(base)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise error(f"{label} URL must be http:// or https://")
    if parts.username or parts.password:
        raise error(f"{label} URL must not carry credentials; use the key file")
    path = parts.path.rstrip("/")
    if not path.endswith(suffix):
        path = (path if path.endswith("/v1") else path + "/v1") + suffix
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def read_key_file(path: Path, *, label: str = "model",
                  error: type[ValueError] = ConfigError) -> str:
    """The key in an owner-only regular file (mode 0400 or 0600), stripped.
    The error never quotes the file's content."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as failure:
        raise error(
            f"{label} key file unreadable ({failure.strerror or 'error'})") from None
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) not in (0o400, 0o600)
                or info.st_size > KEY_FILE_LIMIT):
            raise error(f"{label} key file must be a small owner-only regular file (0600)")
        raw = os.read(fd, KEY_FILE_LIMIT + 1)
    finally:
        os.close(fd)
    try:
        key = raw.decode("ascii").strip()
    except UnicodeDecodeError:
        raise error(f"{label} key file is not ASCII") from None
    if not key or any(ch.isspace() or not ch.isprintable() for ch in key):
        raise error(f"{label} key file must hold one key")
    return key


Transport = Callable[[str, dict[str, str], bytes, float], tuple[int, bytes]]


class Status(int):
    """An HTTP status that also carries its Retry-After seconds (None when
    it sent none, or one that is not a number of seconds); an int to every
    caller that does not ask."""

    retry_after: float | None

    def __new__(cls, code: int, retry_after: Any = None) -> "Status":
        status = super().__new__(cls, code)
        try:
            seconds = float(retry_after)
        except (TypeError, ValueError):
            seconds = None
        status.retry_after = seconds if seconds is not None and 0 <= seconds < 1e6 else None
        return status


def retry_after(status: Any) -> float | None:
    """The Retry-After seconds a transport's status carries, if any."""
    return getattr(status, "retry_after", None)


def urllib_transport(url: str, headers: dict[str, str], body: bytes,
                     timeout: float) -> tuple[int, bytes]:
    """POST ``body``; (HTTP status, response body). No proxy is used (the
    environment's proxy settings are ignored) and no redirect is followed,
    so the key goes only to the configured host."""
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    try:
        with opener.open(request, timeout=timeout) as response:
            return int(response.status), response.read(1 << 20)
    except urllib.error.HTTPError as failure:
        code = Status(int(failure.code), failure.headers.get("Retry-After"))
        failure.close()
        return code, b""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def public_host(url: str) -> bool:
    """Whether the URL's host is a public (global) IP literal. Names are not
    resolved: where a name points is the owner's to decide."""
    host = urllib.parse.urlsplit(url).hostname or ""
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        return False


def split_think(content: Any) -> tuple[str, str]:
    """``(answer, reasoning)`` of a model's text: qwen3's reasoning taken
    out of the answer.

    - A ``</think>`` with no ``<think>`` before it ends a block that began
      at the start of the content (qwen3 asked for ``think: false`` may
      skip the opening tag and still close it).
    - Paired ``<think>`` blocks, and an unclosed one (cut at the token
      limit, dropped to the end), are taken out wherever they are.
    - A stray ``</think>`` left after that is removed."""
    text = str(content or "")
    parts: list[str] = []
    close, opening = _THINK_CLOSE.search(text), _THINK_OPEN.search(text)
    if close is not None and (opening is None or close.start() < opening.start()):
        parts.append(text[:close.start()])
        text = text[close.end():]

    def take(match: re.Match[str]) -> str:
        parts.append(match.group(1))
        return ""
    answer = _THINK_CLOSE.sub("", _THINK.sub(take, text)).strip()
    return answer, "\n\n".join(part.strip() for part in parts if part.strip())


def split_message(message: Any) -> tuple[str, str]:
    """``(answer, reasoning)`` of a chat-completions message. Only
    ``content`` can be the answer: a server's separate ``reasoning_content``
    or ``reasoning`` field is reasoning, even when ``content`` is empty.
    With such a field the server has split the reasoning out itself, so
    only a leftover is taken from ``content``: a leading ``<think>`` block,
    or a single ``</think>`` (no ``<think>``) that ends its line, with the
    text before it. Any other literal tag is the answer's own text ("Use
    the </think> tag to close."). Without a field, ``split_think`` takes
    leaked reasoning out of ``content``."""
    if not isinstance(message, dict):
        return "", ""
    content = message.get("content")
    text = content if isinstance(content, str) else ""
    split = [str(message[name]).strip() for name in REASONING_FIELDS
             if isinstance(message.get(name), str) and message[name].strip()]
    if split:
        answer, leftover = _leftover_think(text)
        return answer, "\n\n".join([*split, *([leftover] if leftover else [])])
    return split_think(text)


def _leftover_think(text: str) -> tuple[str, str]:
    """``(answer, reasoning)`` of content whose reasoning a server already
    split out (split_message): only a leading block or a line-ending
    orphan ``</think>`` is reasoning."""
    lead = re.match(r"\s*<think>(.*?)</think>", text, re.S | re.I)
    if lead is not None:
        return text[lead.end():].strip(), lead.group(1).strip()
    closes = list(_THINK_CLOSE.finditer(text))
    if (len(closes) == 1 and _THINK_OPEN.search(text) is None
            and re.match(r"[ \t]*(?:\n|\Z)", text[closes[0].end():])):
        return text[closes[0].end():].strip(), text[:closes[0].start()].strip()
    return text.strip(), ""


def answer_text(body: bytes) -> str:
    """The assistant message of a chat-completions response, its reasoning
    (split_message) and a code fence stripped."""
    reply = json.loads(body.decode("utf-8"))
    choice = reply["choices"][0]
    content = choice["message"]["content"]
    if choice.get("finish_reason") == "length":
        answer, _ = split_message(choice["message"])
        if not _FENCE.sub("", answer).strip().startswith(("{", "[")):
            # Reasoning took the whole budget (none left, or untagged
            # reasoning in the content): no answer, not a refusal. A cut
            # JSON answer is a refusal.
            raise NoAnswer("the model reasoned until the token limit")
        raise TruncatedAnswer("answer cut at the token limit")
    answer, reasoning = split_message(choice["message"])
    if not answer and reasoning:
        # Reasoning only (content null or empty): the model answered with
        # nothing, which says nothing about the endpoint.
        raise NoAnswer("the model gave reasoning only")
    if not isinstance(content, str):
        raise ValueError("no text content")
    return _FENCE.sub("", answer).strip()


def headers(key: str) -> dict[str, str]:
    values = {"Content-Type": "application/json", "Accept": "application/json"}
    if key:
        values["Authorization"] = f"Bearer {key}"
    return values


def post(transport: Transport, url: str, key: str, request: dict[str, Any],
         timeout: float, *, label: str = "model") -> bytes:
    """POST one JSON ``request``; the body of a 2xx answer.
    RetryableError for anything that says more about the endpoint than
    about this request; Refused for another 4xx."""
    body = json.dumps(request).encode("utf-8")
    try:
        status, reply = transport(url, headers(key), body, timeout)
    except TimeoutError:
        raise RetryableError("timeout") from None
    except http.client.HTTPException as failure:
        raise RetryableError(f"connection failed ({type(failure).__name__})") from None
    except (OSError, ValueError) as failure:
        reason = getattr(failure, "reason", None)
        raise RetryableError(
            f"connection failed ({type(reason or failure).__name__})") from None
    if status in (401, 403):
        raise RetryableError(f"HTTP {status}: check the key file")
    if status in (408, 429) or status >= 500 or status < 200:
        raise RetryableError(f"HTTP {status}")
    if 300 <= status < 400 or status in ENDPOINT_ERRORS:
        # The URL or the endpoint is wrong, not this request.
        raise RetryableError(f"HTTP {status}: check the {label} URL")
    if status >= 400:
        raise Refused(f"HTTP {status}")
    return reply


def send(transport: Transport, url: str, key: str, request: dict[str, Any],
         timeout: float, *, label: str = "model") -> str:
    """POST one chat-completions ``request``; the answer's text.
    RetryableError for anything that says more about the endpoint than
    about this request; Refused for another 4xx or a truncated answer;
    NoAnswer when reasoning took the whole token budget."""
    reply = post(transport, url, key, request, timeout, label=label)
    try:
        return answer_text(reply)
    except TruncatedAnswer:
        raise Refused("answer cut at the token limit") from None
    except (ValueError, KeyError, IndexError, TypeError, AttributeError,
            UnicodeDecodeError, RecursionError):
        raise RetryableError("answer was not a chat completion") from None


# -- Streaming (opt-in) ---------------------------------------------------------

StreamTransport = Callable[[str, dict[str, str], bytes, float],
                           tuple[int, Iterable[bytes]]]
# How long a stream may wait for its first chunk, and between two chunks.
STREAM_IDLE_SECONDS = 30.0
# At most this much in one line, and in a whole stream (urllib_transport
# reads 1 MB at most; a stream's framing costs a few times its text).
STREAM_LINE_BYTES = 1 << 20
STREAM_BYTES = 4 << 20
# At most this many tool calls in one streamed message.
MAX_STREAM_CALLS = 64


class StreamUnavailable(RetryableError):
    """The stream failed before any chunk arrived: nothing was shown, so
    the same request may be sent once without streaming."""


class StreamBusy(StreamUnavailable):
    """HTTP 429 before any chunk: the endpoint is busy (``retry_after``
    seconds, or None), so sending it again at once would be refused too."""

    def __init__(self, why: str, retry_after: float | None = None):
        super().__init__(why)
        self.retry_after = retry_after


def urllib_stream_transport(url: str, headers: dict[str, str], body: bytes,
                            idle: float) -> tuple[int, Iterable[bytes]]:
    """POST ``body`` for a stream; (HTTP status, its lines). ``idle`` is the
    socket timeout: for the connection, the first byte and between reads.
    No proxy, no redirect (``urllib_transport``)."""
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    try:
        response = opener.open(request, timeout=idle)
    except urllib.error.HTTPError as failure:
        code = Status(int(failure.code), failure.headers.get("Retry-After"))
        failure.close()
        return code, iter(())
    if int(response.status) != 200:
        response.close()
        return int(response.status), iter(())
    return 200, _Lines(response)


class _Lines:
    """A response's lines; ``close`` closes the response (stream_completion
    always calls it), read or not."""

    def __init__(self, response: Any):
        self.response = response

    def __iter__(self) -> "_Lines":
        return self

    def __next__(self) -> bytes:
        line = self.response.readline(STREAM_LINE_BYTES)
        if not line:
            raise StopIteration
        return line

    def close(self) -> None:
        self.response.close()


def _merge_calls(calls: list[dict[str, Any]], slots: dict[int, int], deltas: Any) -> None:
    """Tool-call deltas merged by index (``slots``: each index's call in
    ``calls``, in the order they began): the name and the arguments are
    joined from their pieces, the id and type taken once. A delta with an
    id other than its index's call's starts a new call (an index used
    again); one with no usable index is a call of its own."""
    for delta in deltas if isinstance(deltas, list) else ():
        if not isinstance(delta, dict):
            continue
        index = delta.get("index")
        index = index if isinstance(index, int) and not isinstance(index, bool) else None
        position = slots.get(index) if index is not None else None
        named = str(delta["id"]) if delta.get("id") else ""
        if position is not None and named and calls[position]["id"] not in ("", named):
            position = None
        if position is None:
            if len(calls) >= MAX_STREAM_CALLS:
                continue  # no new call past the cap; fragments of known ones still merge
            calls.append({"id": "", "type": "function",
                          "function": {"name": "", "arguments": ""}})
            position = len(calls) - 1
            if index is not None:
                slots[index] = position
        call = calls[position]
        if named and not call["id"]:
            call["id"] = named
        if delta.get("type"):
            call["type"] = str(delta["type"])
        function = delta.get("function") if isinstance(delta.get("function"), dict) else {}
        for key in ("name", "arguments"):
            if isinstance(function.get(key), str):
                call["function"][key] += function[key]


def stream_completion(transport: StreamTransport, url: str, key: str,
                      request: dict[str, Any], *, timeout: float,
                      idle: float = STREAM_IDLE_SECONDS,
                      on_delta: Callable[[str, str], None] | None = None,
                      clock: Callable[[], float] = time.monotonic,
                      label: str = "model",
                      usage: dict[str, Any] | None = None) -> tuple[dict[str, Any], str]:
    """One chat completion, streamed: ``(message, finish_reason)`` as the
    whole response would give them. ``on_delta(kind, text)`` gets each
    piece, ``kind`` "reasoning" or "content", as it arrives. ``idle``
    bounds the wait for the first chunk and between chunks, ``timeout``
    the whole request. ``usage``, when given, gets the stream's token
    counts (the gateway's usage chunk), if it sends any.

    StreamUnavailable when it failed before any chunk (no connection, a
    timeout, any HTTP status but 200, an error chunk first), StreamBusy
    when that was a 429 (the status, or an error chunk's code);
    RetryableError when it failed after one (a stall, a drop, an error
    chunk, a stream that ended without a finish_reason, a chunk that is
    not JSON)."""
    # Usage is asked for: a server sends a stream's token counts only then.
    body = json.dumps({**request, "stream": True,
                       "stream_options": {"include_usage": True}}).encode("utf-8")
    values = {**headers(key), "Accept": "text/event-stream"}
    deadline = clock() + timeout
    try:
        status, lines = transport(url, values, body, min(idle, timeout))
    except TimeoutError:
        raise StreamUnavailable("timeout") from None
    except (http.client.HTTPException, OSError, ValueError) as failure:
        reason = getattr(failure, "reason", None)
        raise StreamUnavailable(
            f"connection failed ({type(reason or failure).__name__})") from None
    try:
        if status == 429:
            raise StreamBusy("HTTP 429", retry_after(status))
        if status != 200:
            raise StreamUnavailable(f"HTTP {status}")
        return _read_stream(lines, deadline, on_delta, clock, label, usage)
    finally:
        # Closed whatever happened: a stream left open may keep the
        # gateway generating (and its one chat slot busy).
        close = getattr(lines, "close", None)
        if callable(close):
            try:
                close()
            except Exception:   # closing never hides the outcome
                pass


def _busy(error: Any) -> StreamBusy | None:
    """An SSE error chunk that says 429 (its code or status), as StreamBusy."""
    if not isinstance(error, dict):
        return None
    if "429" not in (str(error.get("code")), str(error.get("status"))):
        return None
    return StreamBusy("HTTP 429", Status(429, error.get("retry_after")).retry_after)


def _read_stream(lines: Iterable[bytes], deadline: float,
                 on_delta: Callable[[str, str], None] | None,
                 clock: Callable[[], float], label: str,
                 usage: dict[str, Any] | None = None) -> tuple[dict[str, Any], str]:
    content: list[str] = []
    reasoning: list[str] = []
    calls: list[dict[str, Any]] = []
    slots: dict[int, int] = {}
    finish = ""
    started = False
    pieces = iter(lines)
    pending = b""
    received = 0

    def failed(why: str) -> RetryableError:
        return (RetryableError if started else StreamUnavailable)(why)

    def next_line() -> bytes | None:
        # Whole lines, whatever pieces the transport reads them in.
        nonlocal pending, received
        while b"\n" not in pending:
            try:
                piece = next(pieces)
            except StopIteration:
                line, pending = pending, b""
                return line or None
            except TimeoutError:
                raise failed("the stream stalled") from None
            except (http.client.HTTPException, OSError, ValueError):
                raise failed("the stream broke off") from None
            if clock() > deadline:
                raise failed("timeout")
            piece = piece if isinstance(piece, bytes) else b""
            received += len(piece)
            pending += piece
            if len(pending) > STREAM_LINE_BYTES or received > STREAM_BYTES:
                raise failed(f"the {label} sent too much")
        line, pending = pending.split(b"\n", 1)
        return line
    while True:
        raw = next_line()
        if raw is None:
            break
        if clock() > deadline:
            raise failed("timeout")
        line = raw.decode("utf-8", "replace").strip()
        if not line.startswith("data:"):
            continue   # blank lines, comments, event names
        data = line[5:].strip()
        if data == "[DONE]":
            break
        try:
            chunk = json.loads(data)
        except ValueError:
            raise failed(f"the {label} sent a stream chunk that is not JSON") from None
        if not isinstance(chunk, dict) or chunk.get("error") is not None:
            busy = None if started or not isinstance(chunk, dict) else _busy(chunk["error"])
            raise busy or failed(f"the {label} stream failed")
        if usage is not None and isinstance(chunk.get("usage"), dict):
            usage.update(chunk["usage"])
        choices = chunk.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            continue   # a usage chunk
        started = True
        choice = choices[0]
        delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
        for name in REASONING_FIELDS:
            piece = delta.get(name)
            if isinstance(piece, str) and piece:
                reasoning.append(piece)
                if on_delta is not None:
                    on_delta("reasoning", piece)
        piece = delta.get("content")
        if isinstance(piece, str) and piece:
            content.append(piece)
            if on_delta is not None:
                on_delta("content", piece)
        _merge_calls(calls, slots, delta.get("tool_calls"))
        if choice.get("finish_reason"):
            finish = str(choice["finish_reason"])
    if not started:
        raise StreamUnavailable(f"the {label} sent no stream chunks")
    if not finish:
        raise RetryableError(f"the {label} stream ended before it finished")
    message: dict[str, Any] = {"role": "assistant", "content": "".join(content)}
    if reasoning:
        message["reasoning_content"] = "".join(reasoning)
    if calls:
        message["tool_calls"] = calls
    return message, finish
