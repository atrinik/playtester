"""Acquire and diagnose the immutable playtester compatibility bundle."""

from __future__ import annotations

import errno
import hashlib
import importlib
import importlib.metadata
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import sys
import tarfile
import tempfile
from typing import BinaryIO
import urllib.error
import urllib.parse
import urllib.request


LOCK_NAME = "dependencies.lock.json"
MARKER_NAME = ".atrinik-playtester-input.json"
BUFFER_SIZE = 1024 * 1024
GITHUB_API = "https://api.github.com"
GITHUB_USER_AGENT = "atrinik-playtester/compatibility-v1"
REQUIRED_PROTOCOL_VERSION = 1085
REQUIRED_PROTOCOL_COMMANDS = (
    ("ClientToServerCommand", "ACCESS_AUTH", 23),
    ("ServerToClientCommand", "ACCESS_RESULT", 29),
    ("ServerToClientCommand", "ACCESS_POLICY", 31),
    ("TalkMode", "NPC_TARGET", 7),
)
REQUIRED_PROTOCOL_CONSTANTS = (
    ("TALK_NPC_TARGET_MESSAGE_MAX", 4095),
)


# Archive inputs unpacked beside the content, as (lock input, bundle directory).
TOOL_INPUTS = (("farming_analyzer", "analyzer"), ("classic_server", "classic-server"))
ARCHIVE_FIELDS = frozenset({
    "artifact", "url", "sha256", "root", "max_download_bytes",
    "max_members", "max_unpacked_bytes", "required_paths",
})


class CompatibilityError(RuntimeError):
    """A compatibility input is missing, unsafe, or inconsistent."""


def lock_path() -> Path:
    """Return the repository or installed-package compatibility lock."""
    return Path(__file__).with_name(LOCK_NAME)


def _valid_revision(value) -> bool:
    if not isinstance(value, str) or len(value) != 40:
        return False
    try:
        int(value, 16)
    except ValueError:
        return False
    return True


def _validate_archive_spec(name: str, artifact) -> None:
    """Require one complete, digest-pinned HTTPS archive with extraction limits."""
    if not isinstance(artifact, dict) or not ARCHIVE_FIELDS.issubset(artifact):
        raise CompatibilityError(f"{name} lock is incomplete")
    try:
        valid_digest = len(artifact["sha256"]) == 64 and int(artifact["sha256"], 16) >= 0
    except (TypeError, ValueError):
        valid_digest = False
    if not valid_digest:
        raise CompatibilityError(f"{name} SHA-256 is invalid")
    parsed = urllib.parse.urlparse(artifact["url"])
    if parsed.scheme != "https" or not parsed.netloc:
        raise CompatibilityError(f"{name} URL must use HTTPS")
    if not isinstance(artifact["required_paths"], dict) or not artifact["required_paths"]:
        raise CompatibilityError(f"{name} lock has no required paths")


def load_lock(path: Path | None = None) -> dict:
    """Load and minimally validate the versioned compatibility lock."""
    location = path or lock_path()
    try:
        value = json.loads(location.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise CompatibilityError(f"cannot read compatibility lock {location}: {error}") from error
    if value.get("schema_version") != 2:
        raise CompatibilityError("unsupported compatibility lock schema")
    if not isinstance(value.get("bundle_version"), str):
        raise CompatibilityError("compatibility lock has no bundle version")
    inputs = value.get("inputs")
    expected_inputs = {"content", "pathfinding", "protocol", "scene"} | {
        name for name, _ in TOOL_INPUTS}
    if not isinstance(inputs, dict) or set(inputs) != expected_inputs:
        raise CompatibilityError("compatibility lock inputs are incomplete")
    content = inputs["content"]
    if not isinstance(content, dict):
        raise CompatibilityError("content lock is incomplete")
    if content.get("branch") != "main":
        raise CompatibilityError("content input must be authored on main")
    if not isinstance(content.get("repository"), str):
        raise CompatibilityError("content repository is missing")
    if not isinstance(content.get("revision"), str) or len(content["revision"]) != 40:
        raise CompatibilityError("content revision is invalid")
    try:
        int(content["revision"], 16)
    except ValueError as error:
        raise CompatibilityError("content revision is invalid") from error
    for name in ("source", "classic_runtime"):
        _validate_archive_spec(f"content {name}", content.get(name))
    for name, _directory in TOOL_INPUTS:
        tool = inputs[name]
        if not isinstance(tool, dict) or not isinstance(tool.get("repository"), str) or \
                not isinstance(tool.get("release"), str):
            raise CompatibilityError(f"{name} lock is incomplete")
        if not _valid_revision(tool.get("revision")):
            raise CompatibilityError(f"{name} revision is invalid")
        _validate_archive_spec(name, tool)
    for name, required in (
        ("pathfinding", {
            "repository", "release", "revision", "archive", "url", "sha256", "module",
        }),
        ("protocol", {
            "repository", "release", "revision", "artifact", "url", "sha256",
            "distribution",
        }),
        ("scene", {
            "repository", "release", "revision", "archive", "url", "sha256",
        }),
    ):
        dependency = inputs[name]
        if not isinstance(dependency, dict) or not required.issubset(dependency):
            raise CompatibilityError(f"{name} lock is incomplete")
        if not isinstance(dependency["revision"], str) or len(dependency["revision"]) != 40:
            raise CompatibilityError(f"{name} revision is invalid")
        try:
            int(dependency["revision"], 16)
        except ValueError as error:
            raise CompatibilityError(f"{name} revision is invalid") from error
        try:
            valid_digest = len(dependency["sha256"]) == 64 and int(
                dependency["sha256"], 16) >= 0
        except (TypeError, ValueError):
            valid_digest = False
        if not valid_digest:
            raise CompatibilityError(f"{name} SHA-256 is invalid")
    for name in ("pathfinding", "protocol", "scene"):
        dependency_url = urllib.parse.urlparse(inputs[name]["url"])
        if dependency_url.scheme != "https" or not dependency_url.netloc:
            raise CompatibilityError(f"{name} URL must use HTTPS")
    return value


def lock_digest(lock: dict) -> str:
    """Return the stable identity of a parsed lock."""
    encoded = json.dumps(lock, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _release_specs(lock: dict) -> tuple[dict, ...]:
    """Return the release assets whose coordinates are governed by the lock."""
    inputs = lock["inputs"]
    content = inputs["content"]
    return tuple(
        {
            "name": f"content.{name}",
            "repository": content["repository"],
            "release": content["release"],
            "revision": content["revision"],
            "artifact": artifact["artifact"],
            "url": artifact["url"],
            "sha256": artifact["sha256"],
        }
        for name in ("source", "classic_runtime")
        for artifact in (content[name],)
    ) + (
        {
            "name": "pathfinding",
            "repository": inputs["pathfinding"]["repository"],
            "release": inputs["pathfinding"]["release"],
            "revision": inputs["pathfinding"]["revision"],
            "artifact": inputs["pathfinding"]["archive"],
            "url": inputs["pathfinding"]["url"],
            "sha256": inputs["pathfinding"]["sha256"],
        },
        {
            "name": "scene",
            "repository": inputs["scene"]["repository"],
            "release": inputs["scene"]["release"],
            "revision": inputs["scene"]["revision"],
            "artifact": inputs["scene"]["archive"],
            "url": inputs["scene"]["url"],
            "sha256": inputs["scene"]["sha256"],
        },
        {
            "name": "protocol",
            "repository": inputs["protocol"]["repository"],
            "release": inputs["protocol"]["release"],
            "revision": inputs["protocol"]["revision"],
            "artifact": inputs["protocol"]["artifact"],
            "url": inputs["protocol"]["url"],
            "sha256": inputs["protocol"]["sha256"],
        },
    ) + tuple(
        {
            "name": name,
            "repository": inputs[name]["repository"],
            "release": inputs[name]["release"],
            "revision": inputs[name]["revision"],
            "artifact": inputs[name]["artifact"],
            "url": inputs[name]["url"],
            "sha256": inputs[name]["sha256"],
        }
        for name, _directory in TOOL_INPUTS
    )


def protocol_requirement(lock: dict) -> str:
    """Return the exact PEP 508 requirement selected by the compatibility lock."""
    protocol = lock["inputs"]["protocol"]
    return (
        f"{protocol['distribution']} @ {protocol['url']}"
        f"#sha256={protocol['sha256']}"
    )


def _github_headers(url: str) -> dict[str, str]:
    """Request headers for a GitHub API call.

    Anonymous API calls share a small per-address rate limit, which CI
    runners regularly exhaust (HTTP 403). ``GITHUB_TOKEN`` lifts it; it is
    only ever sent to the GitHub API itself, never to asset downloads.
    """
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": GITHUB_USER_AGENT,
    }
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token and url.startswith(GITHUB_API + "/"):
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _github_json(url: str, opener=None) -> dict:
    request = urllib.request.Request(url, headers=_github_headers(url))
    fetch = opener or urllib.request.urlopen
    try:
        with fetch(request, timeout=30) as response:
            body = response.read()
    except urllib.error.HTTPError as error:
        raise CompatibilityError(
            f"lock preflight request failed for {url}: HTTP {error.code}"
        ) from error
    except (OSError, urllib.error.URLError, TimeoutError) as error:
        raise CompatibilityError(
            f"lock preflight request failed for {url}: {error}"
        ) from error
    try:
        value = json.loads(body.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as error:
        raise CompatibilityError(
            f"lock preflight received invalid JSON from {url}"
        ) from error
    if not isinstance(value, dict):
        raise CompatibilityError(f"lock preflight received a non-object from {url}")
    return value


def preflight_lock(lock: dict, *, opener=None,
                   verify_installed_protocol: bool = True) -> dict:
    """Verify every locked repository, tag, asset URL, and SHA-256 digest."""
    grouped: dict[tuple[str, str], list[dict]] = {}
    for spec in _release_specs(lock):
        grouped.setdefault((spec["repository"], spec["release"]), []).append(spec)

    checks: list[dict[str, str]] = []
    for (repository, release), specs in grouped.items():
        encoded_repository = urllib.parse.quote(repository, safe="/")
        encoded_release = urllib.parse.quote(release, safe="")
        release_url = (
            f"{GITHUB_API}/repos/{encoded_repository}/releases/tags/{encoded_release}"
        )
        try:
            release_data = _github_json(release_url, opener=opener)
        except CompatibilityError as error:
            raise CompatibilityError(
                f"{specs[0]['name']}: repository {repository} or tag {release} "
                f"is unavailable: {error}"
            ) from error
        if release_data.get("tag_name") != release:
            raise CompatibilityError(
                f"{specs[0]['name']}: repository {repository} has no exact tag {release}"
            )
        try:
            commit_data = _github_json(
                f"{GITHUB_API}/repos/{encoded_repository}/commits/{encoded_release}",
                opener=opener,
            )
        except CompatibilityError as error:
            raise CompatibilityError(
                f"{specs[0]['name']}: tag {repository}@{release} has no "
                f"resolvable commit: {error}"
            ) from error
        actual_revision = commit_data.get("sha")
        for spec in specs:
            if actual_revision != spec["revision"]:
                raise CompatibilityError(
                    f"{spec['name']}: tag {repository}@{release} resolves to "
                    f"{actual_revision or 'no commit'}, expected {spec['revision']}"
                )
        assets = release_data.get("assets")
        if not isinstance(assets, list):
            raise CompatibilityError(
                f"{repository}@{release}: release asset metadata is missing"
            )
        by_name = {
            asset.get("name"): asset for asset in assets if isinstance(asset, dict)
        }
        for spec in specs:
            asset = by_name.get(spec["artifact"])
            if asset is None:
                raise CompatibilityError(
                    f"{spec['name']}: release {repository}@{release} is missing "
                    f"asset {spec['artifact']}"
                )
            if asset.get("browser_download_url") != spec["url"]:
                raise CompatibilityError(
                    f"{spec['name']}: asset {spec['artifact']} URL does not match the lock"
                )
            actual_digest = asset.get("digest")
            expected_digest = f"sha256:{spec['sha256']}"
            if actual_digest != expected_digest:
                raise CompatibilityError(
                    f"{spec['name']}: asset {spec['artifact']} digest is "
                    f"{actual_digest or 'missing'}, expected {expected_digest}"
                )
            checks.append({
                "name": spec["name"],
                "repository": repository,
                "release": release,
                "revision": spec["revision"],
                "artifact": spec["artifact"],
                "sha256": spec["sha256"],
            })
    if verify_installed_protocol:
        protocol = lock["inputs"]["protocol"]
        compatibility_check = {
            "name": "protocol.compatibility",
            "repository": protocol["repository"],
            "release": protocol["release"],
            "revision": protocol["revision"],
            "artifact": protocol["artifact"],
            "sha256": protocol["sha256"],
        }
        try:
            compatibility_check["detail"] = protocol_compatibility(lock)
        except CompatibilityError as error:
            compatibility_check.update(status="error", detail=str(error))
            checks.append(compatibility_check)
            return {"ok": False, "checks": checks, "error": str(error)}
        compatibility_check["status"] = "ok"
        checks.append(compatibility_check)
    return {"ok": True, "checks": checks}


def default_cache_root() -> Path:
    """Return a mutable user cache outside the installed source tree."""
    explicit = os.environ.get("ATRINIK_PLAYTESTER_CACHE")
    if explicit:
        return Path(explicit).expanduser()
    xdg = os.environ.get("XDG_CACHE_HOME")
    if xdg:
        return Path(xdg).expanduser() / "atrinik" / "playtester"
    return Path.home() / ".cache" / "atrinik" / "playtester"


def bundle_root(cache: Path, lock: dict) -> Path:
    """Return the immutable generation directory selected by the lock."""
    identity = f"{lock['bundle_version']}-{lock_digest(lock)[:16]}"
    return cache / "bundles" / identity


def _sha256_file(path: Path, maximum: int) -> str:
    if not path.is_file() or path.is_symlink():
        raise CompatibilityError(f"input archive is not a regular file: {path}")
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        while chunk := stream.read(BUFFER_SIZE):
            size += len(chunk)
            if size > maximum:
                raise CompatibilityError(f"input archive exceeds {maximum} bytes: {path}")
            digest.update(chunk)
    return digest.hexdigest()


def _verify_archive(path: Path, spec: dict) -> None:
    actual = _sha256_file(path, int(spec["max_download_bytes"]))
    if actual != spec["sha256"]:
        raise CompatibilityError(
            f"SHA-256 mismatch for {spec['artifact']}: expected {spec['sha256']}, got {actual}"
        )


def _download(spec: dict, downloads: Path, *, offline: bool) -> Path:
    downloads.mkdir(mode=0o700, parents=True, exist_ok=True)
    destination = downloads / f"{spec['sha256']}-{spec['artifact']}"
    if destination.exists():
        _verify_archive(destination, spec)
        return destination
    if offline:
        raise CompatibilityError(f"offline cache is missing {spec['artifact']}")

    descriptor, temporary_name = tempfile.mkstemp(prefix="download-", dir=downloads)
    temporary = Path(temporary_name)
    digest = hashlib.sha256()
    received = 0
    maximum = int(spec["max_download_bytes"])
    try:
        request = urllib.request.Request(
            spec["url"], headers={"User-Agent": "atrinik-playtester/compatibility-v1"}
        )
        with urllib.request.urlopen(request, timeout=30) as response, os.fdopen(
            descriptor, "wb", closefd=True
        ) as output:
            final = urllib.parse.urlparse(response.geturl())
            if final.scheme != "https" or not final.netloc:
                raise CompatibilityError("artifact redirect did not remain on HTTPS")
            declared = response.headers.get("Content-Length")
            if declared is not None and int(declared) > maximum:
                raise CompatibilityError(f"download exceeds {maximum} bytes")
            while chunk := response.read(BUFFER_SIZE):
                received += len(chunk)
                if received > maximum:
                    raise CompatibilityError(f"download exceeds {maximum} bytes")
                digest.update(chunk)
                output.write(chunk)
            output.flush()
            os.fsync(output.fileno())
        if digest.hexdigest() != spec["sha256"]:
            raise CompatibilityError(
                f"SHA-256 mismatch for downloaded {spec['artifact']}"
            )
        os.chmod(temporary, 0o600)
        try:
            os.link(temporary, destination)
        except FileExistsError:
            _verify_archive(destination, spec)
        temporary.unlink()
        return destination
    except Exception as error:
        try:
            os.close(descriptor)
        except OSError:
            pass
        temporary.unlink(missing_ok=True)
        if isinstance(error, CompatibilityError):
            raise
        raise CompatibilityError(
            f"cannot download {spec['artifact']}: {error}"
        ) from error


def _archive_path(
    spec: dict, downloads: Path, supplied: Path | None, *, offline: bool
) -> Path:
    if supplied is not None:
        supplied = supplied.expanduser().resolve()
        _verify_archive(supplied, spec)
        return supplied
    return _download(spec, downloads, offline=offline)


def _safe_member_path(name: str, expected_root: str) -> Path | None:
    if "\\" in name or name.startswith("/"):
        raise CompatibilityError(f"unsafe archive path: {name!r}")
    pure = PurePosixPath(name)
    if any(part in ("", ".", "..") for part in pure.parts):
        raise CompatibilityError(f"unsafe archive path: {name!r}")
    if not pure.parts or pure.parts[0] != expected_root:
        raise CompatibilityError(f"unexpected archive root: {name!r}")
    relative = pure.parts[1:]
    return Path(*relative) if relative else None


def _copy_member(source: BinaryIO, output: BinaryIO, expected: int) -> None:
    remaining = expected
    while remaining:
        chunk = source.read(min(BUFFER_SIZE, remaining))
        if not chunk:
            raise CompatibilityError("archive member ended before its declared size")
        output.write(chunk)
        remaining -= len(chunk)
    if source.read(1):
        raise CompatibilityError("archive member exceeds its declared size")


def _extract_archive(archive: Path, destination: Path, spec: dict) -> None:
    """Extract a gzip tar after a complete fail-closed metadata pass."""
    destination.mkdir(mode=0o700, parents=True)
    try:
        with tarfile.open(archive, mode="r:gz") as bundle:
            members = bundle.getmembers()
            if len(members) > int(spec["max_members"]):
                raise CompatibilityError("archive contains too many members")
            total = sum(member.size for member in members if member.isfile())
            if total > int(spec["max_unpacked_bytes"]):
                raise CompatibilityError("archive expands beyond the configured limit")
            seen: set[Path] = set()
            planned: list[tuple[tarfile.TarInfo, Path | None]] = []
            for member in members:
                relative = _safe_member_path(member.name.rstrip("/"), spec["root"])
                if not (member.isdir() or member.isfile()):
                    raise CompatibilityError(f"archive member is not a regular file/directory: {member.name}")
                if relative is not None:
                    if relative in seen:
                        raise CompatibilityError(f"duplicate archive member: {member.name}")
                    seen.add(relative)
                planned.append((member, relative))

            for member, relative in planned:
                if relative is None:
                    continue
                target = destination / relative
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                if member.isdir():
                    target.mkdir(mode=0o700, exist_ok=True)
                    continue
                source = bundle.extractfile(member)
                if source is None:
                    raise CompatibilityError(f"cannot read archive member: {member.name}")
                with source, target.open("xb") as output:
                    _copy_member(source, output, member.size)
                os.chmod(target, 0o600)
    except (tarfile.TarError, OSError) as error:
        if isinstance(error, CompatibilityError):
            raise
        raise CompatibilityError(f"cannot extract {archive.name}: {error}") from error

    for relative, expected_type in spec["required_paths"].items():
        candidate = destination / relative
        valid = candidate.is_file() if expected_type == "file" else candidate.is_dir()
        if not valid or candidate.is_symlink():
            raise CompatibilityError(
                f"{spec['artifact']} is missing required {expected_type} {relative}"
            )


def _tree_digest(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*"), key=lambda value: value.as_posix()):
        if path.is_symlink():
            raise CompatibilityError(f"cached input contains a symbolic link: {path}")
        relative = path.relative_to(root).as_posix().encode()
        if path.is_dir():
            digest.update(b"D\0" + relative + b"\0")
            continue
        if not path.is_file():
            raise CompatibilityError(f"cached input is not a regular file: {path}")
        digest.update(b"F\0" + relative + b"\0" + str(path.stat().st_size).encode() + b"\0")
        with path.open("rb") as stream:
            while chunk := stream.read(BUFFER_SIZE):
                digest.update(chunk)
    return digest.hexdigest()


def _make_tree_readonly(root: Path) -> None:
    """Prevent imports or consumers from changing an immutable generation."""
    paths = sorted(root.rglob("*"), key=lambda value: len(value.parts), reverse=True)
    for path in paths:
        if path.is_symlink():
            raise CompatibilityError(f"cached input contains a symbolic link: {path}")
        os.chmod(path, 0o555 if path.is_dir() else 0o444)
    os.chmod(root, 0o555)


def _remove_staging(path: Path) -> None:
    """Remove only an installer-owned unpublished staging directory."""
    def unlock(function, target, _error):
        os.chmod(target, 0o700)
        function(target)

    shutil.rmtree(path, onerror=unlock)


def _publish_staging(staging: Path, destination: Path, cache: Path, lock: dict) -> dict:
    """Publish one generation or accept an identical concurrent winner."""
    try:
        staging.rename(destination)
    except OSError as error:
        if error.errno not in (errno.EEXIST, errno.ENOTEMPTY):
            raise
        return inspect_bundle(cache, lock, full=True)
    return inspect_bundle(cache, lock, full=True)


def _write_json_atomic(path: Path, value: dict) -> None:
    descriptor, temporary_name = tempfile.mkstemp(prefix="marker-", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(value, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def inspect_bundle(cache: Path, lock: dict, *, full: bool) -> dict:
    """Validate and describe the selected installed bundle."""
    root = bundle_root(cache, lock)
    marker_path = root / MARKER_NAME
    try:
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise CompatibilityError(f"compatibility bundle is not installed: {error}") from error
    if marker.get("schema_version") != 1 or marker.get("lock_sha256") != lock_digest(lock):
        raise CompatibilityError("compatibility bundle marker does not match the lock")
    marker_inputs = marker.get("inputs")
    if not isinstance(marker_inputs, dict):
        raise CompatibilityError("compatibility bundle marker is incomplete")
    content = lock["inputs"]["content"]
    archives = [("source", root / "source", content["source"]),
                ("classic_runtime", root / "runtime", content["classic_runtime"])]
    archives += [(name, root / directory, lock["inputs"][name])
                 for name, directory in TOOL_INPUTS]
    for name, directory, spec in archives:
        if directory.is_symlink() or not directory.is_dir():
            raise CompatibilityError(f"cached {name} directory is missing or unsafe")
        for relative, expected_type in spec["required_paths"].items():
            candidate = directory / relative
            valid = candidate.is_file() if expected_type == "file" else candidate.is_dir()
            if not valid or candidate.is_symlink():
                raise CompatibilityError(f"cached {name} input is missing {relative}")
        marker_input = marker_inputs.get(name)
        if not isinstance(marker_input, dict) or not isinstance(
                marker_input.get("tree_sha256"), str):
            raise CompatibilityError(
                f"compatibility bundle marker has no {name} tree identity")
        if full and _tree_digest(directory) != marker_input["tree_sha256"]:
            raise CompatibilityError(f"cached {name} input is corrupt")
    return {
        "root": root,
        "source": root / "source",
        "runtime": root / "runtime",
        "analyzer": root / "analyzer",
        "classic_server": root / "classic-server",
        "marker": marker,
    }


def install_bundle(
    cache: Path,
    lock: dict,
    *,
    source_archive: Path | None = None,
    runtime_archive: Path | None = None,
    analyzer_archive: Path | None = None,
    server_archive: Path | None = None,
    offline: bool = False,
) -> dict:
    """Install every archive input as one immutable atomic cache generation."""
    cache = cache.expanduser().resolve()
    destination = bundle_root(cache, lock)
    if destination.exists():
        return inspect_bundle(cache, lock, full=True)

    content = lock["inputs"]["content"]
    downloads = cache / "downloads"
    source = _archive_path(content["source"], downloads, source_archive, offline=offline)
    runtime = _archive_path(
        content["classic_runtime"], downloads, runtime_archive, offline=offline
    )
    supplied = {"farming_analyzer": analyzer_archive, "classic_server": server_archive}
    tools = [
        (name, directory, lock["inputs"][name],
         _archive_path(lock["inputs"][name], downloads, supplied[name], offline=offline))
        for name, directory in TOOL_INPUTS
    ]
    bundles = destination.parent
    bundles.mkdir(mode=0o700, parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix="bundle-", dir=bundles))
    try:
        _extract_archive(source, staging / "source", content["source"])
        _extract_archive(runtime, staging / "runtime", content["classic_runtime"])
        for _name, directory, spec, archive in tools:
            _extract_archive(archive, staging / directory, spec)
        marker = {
            "schema_version": 1,
            "lock_sha256": lock_digest(lock),
            "bundle_version": lock["bundle_version"],
            "content_revision": content["revision"],
            "content_release": content["release"],
            "inputs": {
                "source": {
                    "artifact": content["source"]["artifact"],
                    "archive_sha256": content["source"]["sha256"],
                    "tree_sha256": _tree_digest(staging / "source"),
                },
                "classic_runtime": {
                    "artifact": content["classic_runtime"]["artifact"],
                    "archive_sha256": content["classic_runtime"]["sha256"],
                    "tree_sha256": _tree_digest(staging / "runtime"),
                },
                **{
                    name: {
                        "artifact": spec["artifact"],
                        "archive_sha256": spec["sha256"],
                        "release": spec["release"],
                        "tree_sha256": _tree_digest(staging / directory),
                    }
                    for name, directory, spec, _archive in tools
                },
            },
        }
        _make_tree_readonly(staging / "source")
        _make_tree_readonly(staging / "runtime")
        for _name, directory, _spec, _archive in tools:
            _make_tree_readonly(staging / directory)
        _write_json_atomic(staging / MARKER_NAME, marker)
        return _publish_staging(staging, destination, cache, lock)
    finally:
        if staging.exists():
            _remove_staging(staging)


def configure_cached_bundle(cache: Path, lock: dict) -> dict:
    """Expose verified cached tools/runtime to the current process."""
    installed = inspect_bundle(cache.expanduser().resolve(), lock, full=True)
    bytecode = cache.expanduser().resolve() / "bytecode"
    bytecode.mkdir(mode=0o700, parents=True, exist_ok=True)
    sys.pycache_prefix = str(bytecode)
    source = str(installed["source"])
    if source not in sys.path:
        sys.path.insert(0, source)
    os.environ.setdefault("ATRINIK_RUNTIME_CONTENT", str(installed["runtime"]))
    # The dashboard reads the server's level table from the same classic
    # server source the farming analyzer uses.
    os.environ.setdefault("ATRINIK_SERVER_SOURCE", str(installed["classic_server"]))
    return installed


def protocol_surface(module) -> int:
    """Verify the exact wire version and command surface consumed by the app."""
    issues = []
    wire_version = getattr(module, "PROTOCOL_VERSION", None)
    if wire_version != REQUIRED_PROTOCOL_VERSION:
        issues.append(
            f"wire version {wire_version!r}, expected {REQUIRED_PROTOCOL_VERSION}"
        )
    for enum_name, member_name, expected_value in REQUIRED_PROTOCOL_COMMANDS:
        enum_type = getattr(module, enum_name, None)
        member = getattr(enum_type, member_name, None)
        if member is None:
            issues.append(f"missing {enum_name}.{member_name}")
            continue
        try:
            actual_value = int(member)
        except (TypeError, ValueError):
            actual_value = None
        if actual_value != expected_value:
            issues.append(
                f"{enum_name}.{member_name} is {actual_value!r}, "
                f"expected {expected_value}"
            )
    for name, expected_value in REQUIRED_PROTOCOL_CONSTANTS:
        value = getattr(module, name, None)
        if value is None:
            issues.append(f"missing {name}")
        elif value != expected_value:
            issues.append(f"{name} is {value!r}, expected {expected_value}")
    if issues:
        raise CompatibilityError(
            "installed protocol is incompatible: " + "; ".join(issues)
        )
    return wire_version


def protocol_compatibility(lock: dict) -> str:
    """Verify the selected protocol source and its consumed wire surface.

    A development override is deliberately distinct from the immutable release
    wheel: it must resolve the generated package from the supplied tree and
    satisfy the current wire contract. Without it, the installed wheel must
    match the lock byte-for-byte as well as the consumer contract.
    """
    override = os.environ.get("ATRINIK_PLAYTESTER_PROTOCOL_SOURCE")
    if override:
        root = Path(override).expanduser().resolve()
        package = root / "atrinik_protocol" / "__init__.py"
        if not package.is_file():
            raise CompatibilityError(
                "ATRINIK_PLAYTESTER_PROTOCOL_SOURCE must contain atrinik_protocol")
        root_text = str(root)
        if root_text not in sys.path:
            sys.path.insert(0, root_text)
        existing = sys.modules.get("atrinik_protocol")
        if existing is not None:
            origin = Path(getattr(existing, "__file__", "")).resolve()
            if origin != (root / "atrinik_protocol" / "__init__.py").resolve():
                raise CompatibilityError(
                    "protocol module was imported before the configured source override")
        try:
            module = importlib.import_module("atrinik_protocol")
        except ImportError as error:
            raise CompatibilityError("configured protocol source is unavailable") from error
        origin = Path(getattr(module, "__file__", "")).resolve()
        if origin != (root / "atrinik_protocol" / "__init__.py").resolve():
            raise CompatibilityError("configured protocol source was not imported")
        wire_version = protocol_surface(module)
        return f"source {root} wire {wire_version}"

    protocol = lock["inputs"]["protocol"]
    try:
        distribution = importlib.metadata.distribution(protocol["distribution"])
    except importlib.metadata.PackageNotFoundError as error:
        raise CompatibilityError("installed protocol distribution is missing") from error
    actual = distribution.version
    expected = protocol["release"].removeprefix("v")
    if actual != expected:
        raise CompatibilityError(f"expected {expected}, found {actual}")
    try:
        direct = json.loads(distribution.read_text("direct_url.json") or "")
        archive_info = direct["archive_info"]
        artifact_hash = archive_info.get("hash")
        if artifact_hash is None:
            artifact_hash = "sha256=" + archive_info["hashes"]["sha256"]
    except (KeyError, TypeError, json.JSONDecodeError) as error:
        raise CompatibilityError(
            "installed protocol has no verifiable direct-artifact record"
        ) from error
    if direct.get("url") != protocol["url"]:
        raise CompatibilityError("installed protocol artifact URL does not match the lock")
    if artifact_hash != f"sha256={protocol['sha256']}":
        raise CompatibilityError("installed protocol artifact digest does not match the lock")

    try:
        module = importlib.import_module("atrinik_protocol")
    except ImportError as error:
        raise CompatibilityError("installed protocol module is unavailable") from error
    wire_version = protocol_surface(module)
    return (
        f"{actual} wire {wire_version} sha256:{protocol['sha256']}"
    )


def doctor(cache: Path, lock: dict, *, verify_remote: bool = False) -> dict:
    """Diagnose every locked input without mutating cache or source state."""
    checks: list[dict[str, str]] = []

    def check(name: str, operation) -> None:
        try:
            detail = str(operation())
        except Exception as error:  # Report every independent diagnosis.
            checks.append({"name": name, "status": "error", "detail": str(error)})
        else:
            checks.append({"name": name, "status": "ok", "detail": detail})

    if verify_remote:
        def remote_preflight() -> str:
            result = preflight_lock(lock)
            if not result["ok"]:
                raise CompatibilityError(result["error"])
            return f"{len(result['checks'])} locked inputs verified"

        check(
            "lock-availability",
            remote_preflight,
        )

    installed: dict | None = None

    def inspect() -> str:
        nonlocal installed
        installed = inspect_bundle(cache.expanduser().resolve(), lock, full=True)
        return str(installed["root"])

    check("content-bundle", inspect)

    def content_tools() -> str:
        if installed is None:
            raise CompatibilityError("content bundle is unavailable")
        module = installed["source"] / "tools" / "world_content_audit.py"
        if not module.is_file():
            raise CompatibilityError("content audit tooling is missing")
        return str(module)

    check("content-tooling", content_tools)

    def farming_analyzer() -> str:
        if installed is None:
            raise CompatibilityError("content bundle is unavailable")
        module = installed["analyzer"] / "farming_analyzer" / "__main__.py"
        experience = installed["classic_server"] / "src" / "server" / "exp.c"
        if not module.is_file() or not experience.is_file():
            raise CompatibilityError("farming analyzer inputs are missing")
        return f"{lock['inputs']['farming_analyzer']['release']} {module.parent}"

    check("farming-analyzer", farming_analyzer)

    check("protocol", lambda: protocol_compatibility(lock))
    pathfinding = lock["inputs"]["pathfinding"]

    def pathfinding_version() -> str:
        module = importlib.import_module(pathfinding["module"])
        actual = getattr(module, "__dependency_release__", "")
        if actual != pathfinding["release"]:
            raise CompatibilityError(
                f"expected {pathfinding['release']}, found {actual or 'unidentified build'}"
            )
        actual_sha256 = getattr(module, "__dependency_sha256__", "")
        if actual_sha256 != pathfinding["sha256"]:
            raise CompatibilityError("pathfinding source digest does not match the lock")
        return f"{actual} sha256:{actual_sha256}"

    check("pathfinding", pathfinding_version)
    return {
        "ok": all(item["status"] == "ok" for item in checks),
        "lock_sha256": lock_digest(lock),
        "content_revision": lock["inputs"]["content"]["revision"],
        "checks": checks,
    }
