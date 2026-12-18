#!/usr/bin/env python3
"""Offline tests for the published-crate gate. Run with python3 -I scripts/test_check_published_crate.py."""

from __future__ import annotations

import importlib.util
import io
import tarfile
import unittest
from pathlib import Path
from types import ModuleType

GATE = Path(__file__).resolve().parent / "check_published_crate.py"

PUBLISHED_MANIFEST = b'[package]\nname = "probe"\nversion = "0.1.0"\n\n[dependencies]\nnoise = "0.9.0"\n'
PACKAGED_MANIFEST = PUBLISHED_MANIFEST.replace(b"0.9.0", b"0.9.1")


def load_gate() -> ModuleType:
    """Import the gate by path: -I keeps the script directory off sys.path."""
    spec = importlib.util.spec_from_file_location("check_published_crate", GATE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_crate(root: str, files: dict[str, bytes]) -> bytes:
    """An in-memory .crate tarball: a root directory entry plus the files under it."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        directory = tarfile.TarInfo(f"{root}/")
        directory.type = tarfile.DIRTYPE
        tar.addfile(directory)
        for name, content in files.items():
            member = tarfile.TarInfo(f"{root}/{name}")
            member.size = len(content)
            tar.addfile(member, io.BytesIO(content))
    return buffer.getvalue()


class CrateFilesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.gate = load_gate()

    def test_strips_the_root_directory_and_drops_packaging_bookkeeping(self) -> None:
        crate = make_crate(
            "probe-0.1.0",
            {
                "Cargo.toml": PUBLISHED_MANIFEST,
                "src/main.rs": b"fn main() {}\n",
                "src/nested/mod.rs": b"",
                "Cargo.lock": b"# lock\n",
                "Cargo.toml.orig": b"workspace = true\n",
                ".cargo_vcs_info.json": b"{}\n",
            },
        )
        self.assertEqual(
            self.gate.crate_files(crate),
            {
                "Cargo.toml": PUBLISHED_MANIFEST,
                "src/main.rs": b"fn main() {}\n",
                "src/nested/mod.rs": b"",
            },
        )


class DescribeTests(unittest.TestCase):
    """The stale-0.8.0 shape: the version is published and the files moved under it."""

    def setUp(self) -> None:
        self.gate = load_gate()
        self.published_crate = make_crate(
            "probe-0.1.0",
            {"Cargo.toml": PUBLISHED_MANIFEST, "src/main.rs": b"fn main() {}\n", "README.md": b"old\n"},
        )
        self.packaged = self.gate.crate_files(
            make_crate(
                "probe-0.1.0",
                {"Cargo.toml": PACKAGED_MANIFEST, "src/main.rs": b"fn main() {}\n", "README.md": b"new\n"},
            )
        )

    def test_crates_io_holding_the_version_with_differing_files_is_stale(self) -> None:
        kind, lines = self.gate.describe("probe", "0.1.0", self.packaged, self.published_crate)
        self.assertEqual(kind, "STALE")
        self.assertEqual(lines[0], "probe 0.1.0: STALE (crates.io holds this version and the packaged files differ)")
        self.assertIn("  Cargo.toml (content differs)", lines)
        self.assertIn("    [dependencies]", lines)
        self.assertIn('    - noise = "0.9.0"', lines)
        self.assertIn('    + noise = "0.9.1"', lines)
        self.assertIn("  README.md (content differs)", lines)

    def test_identical_files_are_identical(self) -> None:
        kind, lines = self.gate.describe(
            "probe", "0.1.0", self.gate.crate_files(self.published_crate), self.published_crate
        )
        self.assertEqual((kind, lines), ("IDENTICAL", ["probe 0.1.0: IDENTICAL to the crate on crates.io"]))

    def test_a_version_missing_from_crates_io_is_new(self) -> None:
        kind, lines = self.gate.describe("probe", "0.2.0", self.packaged, None)
        self.assertEqual(
            (kind, lines),
            ("NEW", ["probe 0.2.0: NEW (crates.io holds no crate at this version; the release publishes it)"]),
        )


class ManifestChangesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.gate = load_gate()

    def test_changes_name_the_dependency_table_the_version_sits_in(self) -> None:
        # The normalized manifest cargo writes: one table per dependency, the
        # version on its own line, so the changed line alone names nothing.
        published = b'[package]\nversion = "0.1.0"\n\n[dependencies.noise]\nversion = "0.9.0"\n'
        packaged = published.replace(b"0.9.0", b"0.9.1")
        self.assertEqual(
            self.gate.manifest_changes(published, packaged),
            ['[dependencies.noise]', '- version = "0.9.0"', '+ version = "0.9.1"'],
        )

    def test_identical_manifests_have_no_changes(self) -> None:
        self.assertEqual(self.gate.manifest_changes(PUBLISHED_MANIFEST, PUBLISHED_MANIFEST), [])


class DownloadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.gate = load_gate()

    def test_a_404_is_a_missing_crate_not_a_failure(self) -> None:
        import unittest.mock
        import urllib.error

        error = urllib.error.HTTPError("url", 404, "Not Found", {}, io.BytesIO(b""))
        with unittest.mock.patch("urllib.request.urlopen", side_effect=error):
            self.assertIsNone(self.gate.download("https://example.com/crate"))

    def test_a_500_is_a_tool_failure(self) -> None:
        import unittest.mock
        import urllib.error

        error = urllib.error.HTTPError("url", 500, "Server Error", {}, io.BytesIO(b""))
        with unittest.mock.patch("urllib.request.urlopen", side_effect=error):
            with self.assertRaises(self.gate.ToolFailure):
                self.gate.download("https://example.com/crate")

    def test_a_socket_error_is_a_tool_failure(self) -> None:
        import unittest.mock

        with unittest.mock.patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")):
            with self.assertRaises(self.gate.ToolFailure):
                self.gate.download("https://example.com/crate")

    def test_the_request_carries_a_user_agent(self) -> None:
        seen: dict = {}

        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_urlopen(request, timeout=None):
            seen["headers"] = dict(request.header_items())
            return Response(b"body")

        import unittest.mock

        with unittest.mock.patch("urllib.request.urlopen", fake_urlopen):
            self.assertEqual(self.gate.download("https://example.com/crate"), b"body")
        self.assertIn("User-agent", seen["headers"])
        self.assertEqual(seen["headers"]["User-agent"], self.gate.USER_AGENT)


if __name__ == "__main__":
    unittest.main(verbosity=2)
