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
  at the token limit. Each user decides what a refusal means.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import os
import re
import stat
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

KEY_FILE_LIMIT = 4096
# Answers that say the URL or the endpoint is wrong, whatever the request.
ENDPOINT_ERRORS = frozenset({404, 405, 415})
_THINK = re.compile(r"<think>.*?</think>", re.S | re.I)
_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.I)


class ConfigError(ValueError):
    """The configured endpoint or key file cannot be used."""


class RetryableError(Exception):
    """The endpoint did not answer this time: try again after a back-off."""


class TruncatedAnswer(ValueError):
    """The model stopped at its token limit (finish_reason "length")."""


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
        return int(failure.code), b""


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


def answer_text(body: bytes) -> str:
    """The assistant message of a chat-completions response, a ``<think>``
    block and a code fence stripped."""
    reply = json.loads(body.decode("utf-8"))
    choice = reply["choices"][0]
    if choice.get("finish_reason") == "length":
        raise TruncatedAnswer("answer cut at the token limit")
    content = choice["message"]["content"]
    if not isinstance(content, str):
        raise ValueError("no text content")
    return _FENCE.sub("", _THINK.sub("", content).strip()).strip()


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
    about this request; Refused for another 4xx or a truncated answer."""
    reply = post(transport, url, key, request, timeout, label=label)
    try:
        return answer_text(reply)
    except TruncatedAnswer:
        raise Refused("answer cut at the token limit") from None
    except (ValueError, KeyError, IndexError, TypeError, AttributeError,
            UnicodeDecodeError, RecursionError):
        raise RetryableError("answer was not a chat completion") from None
