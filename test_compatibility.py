"""Regression tests for immutable compatibility input acquisition."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

from . import compatibility


class CompatibilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self._protocol_override = mock.patch.dict(
            os.environ, {"ATRINIK_PLAYTESTER_PROTOCOL_SOURCE": ""})
        self._protocol_override.start()

    def tearDown(self) -> None:
        self._protocol_override.stop()
        self.temporary.cleanup()

    @staticmethod
    def make_archive(path: Path, root: str, entries: dict[str, bytes | None], *,
                     link: tuple[str, str] | None = None) -> None:
        with tarfile.open(path, "w:gz") as archive:
            top = tarfile.TarInfo(root)
            top.type = tarfile.DIRTYPE
            archive.addfile(top)
            for name, value in entries.items():
                member_name = name if name.startswith("/") else f"{root}/{name}"
                info = tarfile.TarInfo(member_name)
                if value is None:
                    info.type = tarfile.DIRTYPE
                    archive.addfile(info)
                else:
                    info.size = len(value)
                    archive.addfile(info, io.BytesIO(value))
            if link is not None:
                info = tarfile.TarInfo(f"{root}/{link[0]}")
                info.type = tarfile.SYMTYPE
                info.linkname = link[1]
                archive.addfile(info)

    @staticmethod
    def spec(path: Path, root: str, required: dict[str, str], **overrides) -> dict:
        value = {
            "artifact": path.name,
            "url": f"https://example.invalid/{path.name}",
            "sha256": compatibility._sha256_file(path, 1024 * 1024),
            "root": root,
            "max_download_bytes": 1024 * 1024,
            "max_members": 100,
            "max_unpacked_bytes": 1024 * 1024,
            "required_paths": required,
        }
        value.update(overrides)
        return value

    def make_tool_archives(self) -> dict[str, Path]:
        analyzer = self.root / "analyzer.tar.gz"
        server = self.root / "server.tar.gz"
        self.make_archive(analyzer, "analyzer-root", {
            "LICENSE": b"MIT\n",
            "farming_analyzer/__main__.py": b"print('analyzer')\n",
        })
        self.make_archive(server, "server-root", {
            "src/server/exp.c": b"/* experience */\n",
            "src/server/skill_util.c": b"/* skills */\n",
        })
        self.tool_archives = {"analyzer_archive": analyzer, "server_archive": server}
        return self.tool_archives

    def make_lock(self, source: Path, runtime: Path) -> dict:
        tools = getattr(self, "tool_archives", None) or self.make_tool_archives()
        return {
            "schema_version": 2,
            "bundle_version": "test-v1",
            "inputs": {
                "content": {
                    "repository": "atrinik/content",
                    "branch": "main",
                    "revision": "7" * 40,
                    "release": "v1.0.0",
                    "license": "LicenseRef-Atrinik-Content",
                    "disposition": "external",
                    "source": self.spec(
                        source,
                        "source-root",
                        {"tools/world_content_audit.py": "file", "maps": "directory"},
                    ),
                    "classic_runtime": self.spec(
                        runtime,
                        "runtime-root",
                        {"lib/bmaps": "file", "maps": "directory"},
                    ),
                },
                "pathfinding": {
                    "repository": "atrinik/classic",
                    "release": "v5.48.0",
                    "revision": "c" * 40,
                    "archive": "source.tar.gz",
                    "url": "https://example.invalid/source.tar.gz",
                    "sha256": "a" * 64,
                    "module": "atrinik_bot._pathfinding",
                    "license": "GPL-2.0-or-later",
                    "disposition": "external",
                },
                "protocol": {
                    "repository": "atrinik/classic",
                    "release": "v5.48.0",
                    "revision": "c" * 40,
                    "artifact": "protocol.whl",
                    "url": "https://example.invalid/protocol.whl",
                    "sha256": "b" * 64,
                    "distribution": "atrinik-classic-protocol",
                    "license": "GPL-2.0-or-later",
                    "disposition": "external",
                },
                "scene": {
                    "repository": "atrinik/web-client",
                    "release": "v1.13.0",
                    "revision": "f" * 40,
                    "archive": "watch.tar.gz",
                    "url": "https://example.invalid/watch.tar.gz",
                    "sha256": "c" * 64,
                    "license": "MIT",
                    "disposition": "external",
                },
                "farming_analyzer": {
                    "repository": "atrinik/tools",
                    "release": "v4.3.0",
                    "revision": "d" * 40,
                    "license": "MIT",
                    "disposition": "external",
                    **self.spec(tools["analyzer_archive"], "analyzer-root", {
                        "LICENSE": "file", "farming_analyzer/__main__.py": "file"}),
                },
                "classic_server": {
                    "repository": "atrinik/classic",
                    "release": "v5.99.0",
                    "revision": "e" * 40,
                    "license": "GPL-2.0-or-later",
                    "disposition": "external",
                    **self.spec(tools["server_archive"], "server-root", {
                        "src/server/exp.c": "file", "src/server/skill_util.c": "file"}),
                },
            },
        }

    def valid_inputs(self) -> tuple[Path, Path, dict]:
        source = self.root / "source.tar.gz"
        runtime = self.root / "runtime.tar.gz"
        self.make_archive(
            source,
            "source-root",
            {"tools/world_content_audit.py": b"ROOT = 1\n", "maps": None},
        )
        self.make_archive(
            runtime,
            "runtime-root",
            {"lib/bmaps": b"maps\n", "maps": None},
        )
        return source, runtime, self.make_lock(source, runtime)

    @staticmethod
    def protocol_distribution(lock: dict, *, version: str = "5.48.0"):
        protocol = lock["inputs"]["protocol"]
        direct = json.dumps({
            "archive_info": {"hash": f"sha256={protocol['sha256']}"},
            "url": protocol["url"],
        })
        return SimpleNamespace(version=version, read_text=lambda name: direct)

    @staticmethod
    def protocol_module(*, version: int = 1085):
        return SimpleNamespace(
            PROTOCOL_VERSION=version,
            ClientToServerCommand=SimpleNamespace(ACCESS_AUTH=23),
            ServerToClientCommand=SimpleNamespace(
                ACCESS_RESULT=29, ACCESS_POLICY=31),
            TalkMode=SimpleNamespace(NPC_TARGET=7),
            TALK_NPC_TARGET_MESSAGE_MAX=4095,
        )

    def test_repository_lock_binds_current_classic_inputs(self) -> None:
        lock = compatibility.load_lock()
        content = lock["inputs"]["content"]
        self.assertEqual(content["branch"], "main")
        self.assertEqual(content["revision"],
                         "49f5aab195feb94820193b3fc835989582da7823")
        self.assertEqual(content["release"], "v1.14.0")
        self.assertEqual(
            content["classic_runtime"]["sha256"],
            "e7a761f328c23e9c596506dbb003610d56b6ff50bb33998db041c6da5018bc94",
        )
        pathfinding = lock["inputs"]["pathfinding"]
        self.assertEqual(pathfinding["repository"], "atrinik/classic")
        self.assertEqual(pathfinding["release"], "v5.48.0")
        self.assertEqual(pathfinding["revision"],
                         "a1af490e841891648015610a3418b0f5ba6daafb")
        protocol = lock["inputs"]["protocol"]
        self.assertEqual(protocol["distribution"], "atrinik-classic-protocol")
        self.assertEqual(protocol["release"], "v5.106.0")
        self.assertEqual(protocol["sha256"],
                         "d6567006ce0f815c6b1816fe19b5f3cc1739db755a6e77b899513359ad418368")
        analyzer = lock["inputs"]["farming_analyzer"]
        self.assertEqual((analyzer["repository"], analyzer["release"], analyzer["revision"]),
                         ("atrinik/tools", "v4.3.0", "e7c035cf3418be35498a4e347b64f6d99485e172"))
        self.assertEqual(analyzer["sha256"],
                         "794c19fba6660cb3823390f0757155a2fcaea1c6cb2d6ab4e8d5330c003397fc")
        server = lock["inputs"]["classic_server"]
        self.assertEqual((server["repository"], server["release"], server["revision"]),
                         ("atrinik/classic", "v5.99.0", "adcab31088a7ce02555d7a6f4f862034a982abbb"))
        self.assertEqual(server["sha256"],
                         "ea3fd518bacbad7b7f2ccc2ac1425cc32470abd1422ec91832dc07e7c63534e5")
        self.assertIn("src/server/exp.c", server["required_paths"])
        # The analyzer's encounter model reads ally calls and caster spells
        # from these; without them it warns and silently skips both.
        for path in ("src/server/living.c", "src/include/spellist.h",
                     "src/include/config.h"):
            self.assertEqual(server["required_paths"].get(path), "file", path)

    def test_github_token_is_sent_only_to_the_github_api(self) -> None:
        seen = []

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args) -> None:
                return None

            def read(self) -> bytes:
                return b"{}"

        def fake_open(request, timeout):
            seen.append(request.get_header("Authorization"))
            return Response()

        api = compatibility.GITHUB_API + "/repos/atrinik/content/releases/tags/v1.14.0"
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "ghs_example"}):
            compatibility._github_json(api, opener=fake_open)
            self.assertNotIn(
                "Authorization",
                compatibility._github_headers("https://example.invalid/api/repos"))
            self.assertNotIn(
                "Authorization",
                compatibility._github_headers("https://api.github.com.example.invalid/x"))
        with mock.patch.dict(os.environ, {}, clear=True):
            compatibility._github_json(api, opener=fake_open)
        self.assertEqual(seen, ["Bearer ghs_example", None])

    def test_preflight_verifies_release_assets_and_commit(self) -> None:
        lock = compatibility.load_lock()
        specs = compatibility._release_specs(lock)

        class Response:
            def __init__(self, value: dict) -> None:
                self.value = value

            def __enter__(self):
                return self

            def __exit__(self, *args) -> None:
                return None

            def read(self) -> bytes:
                return json.dumps(self.value).encode()

        grouped = {}
        for spec in specs:
            grouped.setdefault(
                (spec["repository"], spec["release"]), []
            ).append(spec)

        def fake_open(request, timeout):
            url = request.full_url
            for (repository, release), values in grouped.items():
                if f"/repos/{repository}/releases/tags/{release}" in url:
                    return Response({
                        "tag_name": release,
                        "assets": [
                            {
                                "name": value["artifact"],
                                "browser_download_url": value["url"],
                                "digest": f"sha256:{value['sha256']}",
                            }
                            for value in values
                        ],
                    })
                if f"/repos/{repository}/commits/{release}" in url:
                    return Response({"sha": values[0]["revision"]})
            raise AssertionError(url)

        result = compatibility.preflight_lock(
            lock, opener=fake_open, verify_installed_protocol=False)
        self.assertTrue(result["ok"])
        self.assertEqual(len(result["checks"]), 7)
        self.assertEqual(
            [check["artifact"] for check in result["checks"]][-3:],
            ["atrinik_classic_protocol-5.106.0-py3-none-any.whl",
             "atrinik-tools-farming-analyzer-4.3.0.tar.gz",
             "atrinik-classic-server-5.99.0.tar.gz"],
        )

        def missing_asset(request, timeout):
            url = request.full_url
            if "/releases/tags/" in url:
                return Response({"tag_name": "v1.14.0", "assets": []})
            return Response({"sha": specs[0]["revision"]})

        with self.assertRaisesRegex(compatibility.CompatibilityError, "missing asset"):
            compatibility.preflight_lock(
                lock, opener=missing_asset, verify_installed_protocol=False)

        def missing_repository(request, timeout):
            raise compatibility.urllib.error.HTTPError(
                request.full_url, 404, "not found", {}, None
            )

        with self.assertRaisesRegex(
            compatibility.CompatibilityError,
            "repository atrinik/content or tag v1.14.0 is unavailable",
        ):
            compatibility.preflight_lock(
                lock, opener=missing_repository,
                verify_installed_protocol=False)

        with mock.patch.object(
            compatibility, "protocol_compatibility",
            return_value="5.49.0 wire 1085 sha256:candidate",
        ):
            compatible = compatibility.preflight_lock(lock, opener=fake_open)
        self.assertEqual(len(compatible["checks"]), 8)
        self.assertEqual(
            compatible["checks"][-1]["name"], "protocol.compatibility")

        with mock.patch.object(
            compatibility, "protocol_compatibility",
            side_effect=compatibility.CompatibilityError(
                "installed protocol is incompatible: wire version 1080, expected 1085"
            ),
        ):
            incompatible = compatibility.preflight_lock(lock, opener=fake_open)
        self.assertFalse(incompatible["ok"])
        self.assertEqual(len(incompatible["checks"]), 8)
        self.assertEqual(incompatible["checks"][-1]["status"], "error")
        self.assertIn("wire version 1080", incompatible["error"])

    def test_lock_validation_rejects_malformed_content_and_digests(self) -> None:
        source, runtime, lock = self.valid_inputs()
        location = self.root / "lock.json"
        for mutation, message in (
            (lambda value: value["inputs"].__setitem__("content", None),
             "content lock is incomplete"),
            (lambda value: value["inputs"]["content"]["source"].__setitem__(
                "sha256", "z" * 64), "content source SHA-256 is invalid"),
            (lambda value: value["inputs"].pop("farming_analyzer"),
             "inputs are incomplete"),
            (lambda value: value["inputs"]["farming_analyzer"].__setitem__(
                "revision", "v4.3.0"), "farming_analyzer revision is invalid"),
            (lambda value: value["inputs"]["classic_server"].__setitem__(
                "url", "http://example.invalid/server.tar.gz"),
             "classic_server URL must use HTTPS"),
            (lambda value: value["inputs"]["classic_server"].__setitem__(
                "required_paths", {}), "classic_server lock has no required paths"),
        ):
            with self.subTest(message=message):
                candidate = json.loads(json.dumps(lock))
                mutation(candidate)
                location.write_text(json.dumps(candidate))
                with self.assertRaisesRegex(compatibility.CompatibilityError,
                                            message):
                    compatibility.load_lock(location)

    def test_dependencies_cli_forwards_every_offline_archive(self) -> None:
        from . import cli

        argv = ["atrinik-playtester", "dependencies", "--source-archive", "s.tar.gz",
                "--runtime-archive", "r.tar.gz", "--analyzer-archive", "a.tar.gz",
                "--server-archive", "c.tar.gz", "--offline"]
        captured = {}

        def fake_install(cache, lock, **kwargs):
            captured.update(kwargs)
            return {"root": Path("/b"), "runtime": Path("/b/runtime"),
                    "source": Path("/b/source")}

        with mock.patch.object(cli, "install_bundle", fake_install), \
                mock.patch.object(cli, "load_lock", return_value={
                    "inputs": {"content": {"revision": "7" * 40}}}), \
                mock.patch.object(sys, "argv", argv), \
                mock.patch("builtins.print"):
            cli.main()
        self.assertEqual(captured, {
            "source_archive": Path("s.tar.gz"), "runtime_archive": Path("r.tar.gz"),
            "analyzer_archive": Path("a.tar.gz"), "server_archive": Path("c.tar.gz"),
            "offline": True})

    def test_install_is_atomic_and_reusable_offline(self) -> None:
        source, runtime, lock = self.valid_inputs()
        cache = self.root / "cache"
        installed = compatibility.install_bundle(
            cache, lock, source_archive=source, runtime_archive=runtime,
                **self.tool_archives
        )
        self.assertEqual(
            (installed["source"] / "tools/world_content_audit.py").read_text(),
            "ROOT = 1\n",
        )
        self.assertTrue((installed["runtime"] / "lib/bmaps").is_file())
        self.assertTrue(
            (installed["analyzer"] / "farming_analyzer/__main__.py").is_file())
        self.assertTrue(
            (installed["classic_server"] / "src/server/exp.c").is_file())
        reused = compatibility.install_bundle(cache, lock, offline=True)
        self.assertEqual(reused["root"], installed["root"])
        marker = json.loads((installed["root"] / compatibility.MARKER_NAME).read_text())
        self.assertEqual(marker["content_revision"], "7" * 40)
        self.assertEqual(marker["inputs"]["farming_analyzer"]["release"], "v4.3.0")
        self.assertEqual(marker["inputs"]["classic_server"]["release"], "v5.99.0")
        self.assertEqual(
            sorted(path.name for path in (cache / "bundles").iterdir()),
            [installed["root"].name],
        )

    def test_atomic_publish_accepts_an_identical_concurrent_winner(self) -> None:
        source, runtime, lock = self.valid_inputs()
        cache = self.root / "cache"
        installed = compatibility.install_bundle(
            cache, lock, source_archive=source, runtime_archive=runtime,
                **self.tool_archives
        )
        staging = installed["root"].parent / "bundle-concurrent"
        staging.mkdir()
        reused = compatibility._publish_staging(
            staging, installed["root"], cache, lock)
        self.assertEqual(reused["root"], installed["root"])
        self.assertTrue(staging.exists())

    def test_failed_second_input_leaves_no_bundle(self) -> None:
        source, runtime, lock = self.valid_inputs()
        lock["inputs"]["content"]["classic_runtime"]["sha256"] = "0" * 64
        cache = self.root / "cache"
        with self.assertRaisesRegex(compatibility.CompatibilityError, "SHA-256 mismatch"):
            compatibility.install_bundle(
                cache, lock, source_archive=source, runtime_archive=runtime,
                **self.tool_archives
            )
        self.assertFalse(compatibility.bundle_root(cache, lock).exists())

    def test_doctor_detects_cached_corruption(self) -> None:
        source, runtime, lock = self.valid_inputs()
        cache = self.root / "cache"
        installed = compatibility.install_bundle(
            cache, lock, source_archive=source, runtime_archive=runtime,
                **self.tool_archives
        )
        bmaps = installed["runtime"] / "lib/bmaps"
        bmaps.chmod(0o600)
        bmaps.write_text("corrupt\n")
        result = compatibility.doctor(cache, lock)
        self.assertFalse(result["ok"])
        content = next(item for item in result["checks"]
                       if item["name"] == "content-bundle")
        self.assertEqual(content["status"], "error")
        self.assertIn("corrupt", content["detail"])

    def test_incomplete_marker_fails_closed(self) -> None:
        source, runtime, lock = self.valid_inputs()
        cache = self.root / "cache"
        installed = compatibility.install_bundle(
            cache, lock, source_archive=source, runtime_archive=runtime,
                **self.tool_archives
        )
        marker_path = installed["root"] / compatibility.MARKER_NAME
        marker = json.loads(marker_path.read_text())
        marker["inputs"] = {}
        marker_path.write_text(json.dumps(marker))
        with self.assertRaisesRegex(compatibility.CompatibilityError,
                                    "no source tree identity"):
            compatibility.configure_cached_bundle(cache, lock)

    def test_doctor_verifies_all_locked_inputs(self) -> None:
        source, runtime, lock = self.valid_inputs()
        cache = self.root / "cache"
        compatibility.install_bundle(
            cache, lock, source_archive=source, runtime_archive=runtime,
                **self.tool_archives
        )
        distribution = self.protocol_distribution(lock)
        protocol_module = self.protocol_module()
        extension = SimpleNamespace(
            __dependency_release__="v5.48.0",
            __dependency_sha256__=lock["inputs"]["pathfinding"]["sha256"],
        )
        def import_module(name):
            return protocol_module if name == "atrinik_protocol" else extension

        with mock.patch.object(compatibility.importlib.metadata, "distribution",
                               return_value=distribution), mock.patch.object(
                                   compatibility.importlib, "import_module",
                                   side_effect=import_module):
            result = compatibility.doctor(cache, lock)
        self.assertTrue(result["ok"], result)
        self.assertEqual(
            [item["name"] for item in result["checks"]],
            ["content-bundle", "content-tooling", "farming-analyzer", "protocol",
             "pathfinding"],
        )

    def test_protocol_compatibility_rejects_old_surface_and_accepts_candidate(
            self) -> None:
        _, _, lock = self.valid_inputs()
        distribution = self.protocol_distribution(lock)
        old_protocol = SimpleNamespace(
            PROTOCOL_VERSION=1080,
            ClientToServerCommand=SimpleNamespace(),
            ServerToClientCommand=SimpleNamespace(),
        )
        with mock.patch.object(
            compatibility.importlib.metadata, "distribution",
            return_value=distribution,
        ), mock.patch.object(
            compatibility.importlib, "import_module", return_value=old_protocol,
        ), self.assertRaisesRegex(
            compatibility.CompatibilityError,
            "wire version 1080.*missing ClientToServerCommand.ACCESS_AUTH.*"
            "missing ServerToClientCommand.ACCESS_RESULT.*"
            "missing ServerToClientCommand.ACCESS_POLICY.*"
            "missing TalkMode.NPC_TARGET.*"
            "missing TALK_NPC_TARGET_MESSAGE_MAX",
        ):
            compatibility.protocol_compatibility(lock)

        candidate = self.protocol_module()
        with mock.patch.object(
            compatibility.importlib.metadata, "distribution",
            return_value=distribution,
        ), mock.patch.object(
            compatibility.importlib, "import_module", return_value=candidate,
        ):
            detail = compatibility.protocol_compatibility(lock)
        self.assertIn("wire 1085", detail)
        self.assertIn(lock["inputs"]["protocol"]["sha256"], detail)

        for name, value in (("NPC_TARGET", 8),
                            ("TALK_NPC_TARGET_MESSAGE_MAX", 4094)):
            candidate = self.protocol_module()
            target = (candidate.TalkMode if name == "NPC_TARGET" else candidate)
            setattr(target, name, value)
            with mock.patch.object(
                compatibility.importlib.metadata, "distribution",
                return_value=distribution,
            ), mock.patch.object(
                compatibility.importlib, "import_module", return_value=candidate,
            ), self.assertRaisesRegex(compatibility.CompatibilityError, name):
                compatibility.protocol_compatibility(lock)

    def test_protocol_source_override_requires_the_configured_1085_package(self) -> None:
        _, _, lock = self.valid_inputs()
        source = self.root / "generated"
        package = source / "atrinik_protocol"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text(
            "from enum import IntEnum\n"
            "PROTOCOL_VERSION = 1085\n"
            "class ClientToServerCommand(IntEnum): ACCESS_AUTH = 23\n"
            "class ServerToClientCommand(IntEnum):\n"
            "    ACCESS_RESULT = 29\n"
            "    ACCESS_POLICY = 31\n"
            "class TalkMode(IntEnum): NPC_TARGET = 7\n"
            "TALK_NPC_TARGET_MESSAGE_MAX = 4095\n")
        previous = sys.modules.pop("atrinik_protocol", None)
        try:
            with mock.patch.dict(os.environ, {
                    "ATRINIK_PLAYTESTER_PROTOCOL_SOURCE": str(source)}):
                detail = compatibility.protocol_compatibility(lock)
            self.assertIn("wire 1085", detail)
            self.assertIn(str(source), detail)
        finally:
            sys.modules.pop("atrinik_protocol", None)
            if previous is not None:
                sys.modules["atrinik_protocol"] = previous
            while str(source) in sys.path:
                sys.path.remove(str(source))

    def test_protocol_source_override_rejects_preloaded_nested_package(self) -> None:
        _, _, lock = self.valid_inputs()
        source = self.root / "generated"
        expected = source / "atrinik_protocol"
        shadow = source / "shadow" / "atrinik_protocol"
        expected.mkdir(parents=True)
        shadow.mkdir(parents=True)
        (expected / "__init__.py").write_text("PROTOCOL_VERSION = 1085\n")
        shadow_file = shadow / "__init__.py"
        shadow_file.write_text("PROTOCOL_VERSION = 1085\n")
        previous = sys.modules.get("atrinik_protocol")
        fake = SimpleNamespace(__file__=str(shadow_file))
        sys.modules["atrinik_protocol"] = fake
        try:
            with mock.patch.dict(os.environ, {
                    "ATRINIK_PLAYTESTER_PROTOCOL_SOURCE": str(source)}), self.assertRaisesRegex(
                        compatibility.CompatibilityError, "imported before|was not imported"):
                compatibility.protocol_compatibility(lock)
        finally:
            sys.modules.pop("atrinik_protocol", None)
            if previous is not None:
                sys.modules["atrinik_protocol"] = previous
            while str(source) in sys.path:
                sys.path.remove(str(source))

    def test_protocol_compatibility_preserves_artifact_identity_checks(self) -> None:
        _, _, lock = self.valid_inputs()
        distribution = self.protocol_distribution(lock, version="0.0.0")
        with mock.patch.object(
            compatibility.importlib.metadata, "distribution",
            return_value=distribution,
        ), mock.patch.object(
            compatibility.importlib, "import_module",
            return_value=self.protocol_module(),
        ), self.assertRaisesRegex(
            compatibility.CompatibilityError, "expected 5.48.0, found 0.0.0"
        ):
            compatibility.protocol_compatibility(lock)

    def test_doctor_reports_missing_and_incompatible_inputs(self) -> None:
        source, runtime, lock = self.valid_inputs()
        cache = self.root / "cache"
        missing = compatibility.doctor(cache, lock)
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["checks"][0]["status"], "error")
        compatibility.install_bundle(
            cache, lock, source_archive=source, runtime_archive=runtime,
                **self.tool_archives
        )
        distribution = SimpleNamespace(version="0.0.0", read_text=lambda name: "")
        extension = SimpleNamespace(
            __dependency_release__="v0.0.0", __dependency_sha256__="0" * 64)
        with mock.patch.object(compatibility.importlib.metadata, "distribution",
                               return_value=distribution), mock.patch.object(
                                   compatibility.importlib, "import_module",
                                   return_value=extension):
            incompatible = compatibility.doctor(cache, lock)
        self.assertFalse(incompatible["ok"])
        by_name = {item["name"]: item for item in incompatible["checks"]}
        self.assertIn("expected 5.48.0", by_name["protocol"]["detail"])
        self.assertIn("expected v5.48.0", by_name["pathfinding"]["detail"])

    def test_doctor_remote_diagnostic_reports_preflight_failure(self) -> None:
        source, runtime, lock = self.valid_inputs()
        cache = self.root / "cache"
        compatibility.install_bundle(
            cache, lock, source_archive=source, runtime_archive=runtime,
                **self.tool_archives
        )
        with mock.patch.object(
            compatibility,
            "preflight_lock",
            side_effect=compatibility.CompatibilityError(
                "protocol: release atrinik/classic@v5.48.0 is missing asset"
            ),
        ):
            result = compatibility.doctor(cache, lock, verify_remote=True)
        self.assertFalse(result["ok"])
        remote = next(
            item for item in result["checks"] if item["name"] == "lock-availability"
        )
        self.assertEqual(remote["status"], "error")
        self.assertIn("missing asset", remote["detail"])

    def test_configure_uses_cache_without_ambient_checkout(self) -> None:
        source, runtime, lock = self.valid_inputs()
        cache = self.root / "cache"
        installed = compatibility.install_bundle(
            cache, lock, source_archive=source, runtime_archive=runtime,
                **self.tool_archives
        )
        old_path = list(sys.path)
        old_pycache_prefix = sys.pycache_prefix
        names = ("ATRINIK_RUNTIME_CONTENT", "ATRINIK_SERVER_SOURCE")
        old_environment = {name: os.environ.pop(name, None) for name in names}
        try:
            compatibility.configure_cached_bundle(cache, lock)
            self.assertEqual(sys.path[0], str(installed["source"]))
            self.assertEqual(sys.pycache_prefix, str(cache / "bytecode"))
            self.assertEqual(os.environ["ATRINIK_RUNTIME_CONTENT"],
                             str(installed["runtime"]))
            self.assertEqual(os.environ["ATRINIK_SERVER_SOURCE"],
                             str(installed["classic_server"]))
        finally:
            sys.path[:] = old_path
            sys.pycache_prefix = old_pycache_prefix
            for name, value in old_environment.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value

    def test_configure_keeps_an_explicit_server_source(self) -> None:
        source, runtime, lock = self.valid_inputs()
        cache = self.root / "cache"
        compatibility.install_bundle(
            cache, lock, source_archive=source, runtime_archive=runtime,
                **self.tool_archives
        )
        old_path = list(sys.path)
        old_pycache_prefix = sys.pycache_prefix
        names = ("ATRINIK_RUNTIME_CONTENT", "ATRINIK_SERVER_SOURCE")
        old_environment = {name: os.environ.pop(name, None) for name in names}
        os.environ["ATRINIK_SERVER_SOURCE"] = str(self.root / "server")
        try:
            compatibility.configure_cached_bundle(cache, lock)
            self.assertEqual(os.environ["ATRINIK_SERVER_SOURCE"],
                             str(self.root / "server"))
        finally:
            sys.path[:] = old_path
            sys.pycache_prefix = old_pycache_prefix
            for name, value in old_environment.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value

    def test_extraction_rejects_traversal_links_and_wrong_root(self) -> None:
        cases = {
            "traversal": ({"../escape": b"bad"}, None, "unsafe archive path"),
            "absolute": ({"/escape": b"bad"}, None, "unsafe archive path"),
            "link": ({"maps": None}, ("link", "../escape"), "not a regular"),
            "wrong-root": ({"maps": None}, None, "unexpected archive root"),
        }
        for name, (entries, link, message) in cases.items():
            with self.subTest(name=name):
                archive = self.root / f"{name}.tar.gz"
                archive_root = "other" if name == "wrong-root" else "expected"
                self.make_archive(archive, archive_root, entries, link=link)
                spec = self.spec(archive, "expected", {})
                with self.assertRaisesRegex(compatibility.CompatibilityError, message):
                    compatibility._extract_archive(
                        archive, self.root / f"out-{name}", spec
                    )

    def test_extraction_enforces_member_size_count_and_layout(self) -> None:
        archive = self.root / "bounded.tar.gz"
        self.make_archive(archive, "root", {"one": b"1234", "two": b"5678"})
        for override, message in (
            ({"max_members": 2}, "too many members"),
            ({"max_unpacked_bytes": 7}, "configured limit"),
            ({"required_paths": {"missing": "file"}}, "missing required file"),
        ):
            with self.subTest(override=override):
                spec = self.spec(archive, "root", {}, **override)
                with self.assertRaisesRegex(compatibility.CompatibilityError, message):
                    compatibility._extract_archive(
                        archive,
                        self.root / f"bounded-{len(list(self.root.iterdir()))}",
                        spec,
                    )

    def test_offline_mode_refuses_missing_download(self) -> None:
        source, _, lock = self.valid_inputs()
        spec = lock["inputs"]["content"]["source"]
        with self.assertRaisesRegex(compatibility.CompatibilityError,
                                    "offline cache is missing"):
            compatibility._download(spec, self.root / "downloads", offline=True)


if __name__ == "__main__":
    unittest.main()
