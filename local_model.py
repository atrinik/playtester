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
# A reasoning block: a paired one, or an unclosed one cut at the token
# limit (dropped to the end).
_THINK = re.compile(r"<think>(.*?)(?:</think>|\Z)", re.S | re.I)
_THINK_OPEN = re.compile(r"<think>", re.I)
_THINK_CLOSE = re.compile(r"</think>", re.I)
# Fields some OpenAI-compatible servers split the reasoning into: never
# the answer.
REASONING_FIELDS = ("reasoning_content", "reasoning")
_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.I)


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
