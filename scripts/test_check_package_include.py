#!/usr/bin/env python3
"""Offline tests for the package include-list gate. Run with python3 -I scripts/test_check_package_include.py."""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path
from types import ModuleType

GATE = Path(__file__).resolve().parent / "check_package_include.py"

# The list in Cargo.toml.
INCLUDE = ["src/**", "Cargo.toml", "Cargo.lock", "README.md", "LICENSE", "CHANGELOG.md"]
PACKAGE = [
    ".cargo_vcs_info.json",
    "CHANGELOG.md",
    "Cargo.lock",
    "Cargo.toml",
    "Cargo.toml.orig",
    "LICENSE",
    "README.md",
    "src/main.rs",
    "src/render/snapshots/ascii-mono.txt",
]


def load_gate() -> ModuleType:
    """Import the gate by path: -I keeps the script directory off sys.path."""
    spec = importlib.util.spec_from_file_location("check_package_include", GATE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class MatchesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.gate = load_gate()

    def test_double_star_covers_the_tree_below_a_directory(self) -> None:
        self.assertTrue(self.gate.matches("src/**", "src/main.rs"))
        self.assertTrue(self.gate.matches("src/**", "src/render/snapshots/ascii-mono.txt"))
        self.assertFalse(self.gate.matches("src/**", "README.md"))
        self.assertFalse(self.gate.matches("src/**", "srcs/main.rs"))

    def test_a_star_crosses_directories_as_cargo_matches_it(self) -> None:
        # `cargo package --list` with include = ["*.md"] lists docs/ARCHITECTURE.md (cargo 1.100.1).
        self.assertTrue(self.gate.matches("*.md", "docs/ARCHITECTURE.md"))
        self.assertFalse(self.gate.matches("*.md", "screenshot.png"))

    def test_braces_list_alternatives(self) -> None:
        self.assertTrue(self.gate.matches("{README,LICENSE}.md", "README.md"))
        self.assertTrue(self.gate.matches("{README,LICENSE}.md", "LICENSE.md"))
        self.assertFalse(self.gate.matches("{README,LICENSE}.md", "CHANGELOG.md"))

    def test_an_unmatched_brace_is_read_literally(self) -> None:
        self.assertEqual(self.gate.expand_braces("a{b"), ["a{b"])
        self.assertEqual(self.gate.expand_braces("a{b{c,d},e}f"), ["abcf", "abdf", "aef"])


class OutsideIncludeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.gate = load_gate()

    def test_every_file_is_outside_when_the_list_is_missing(self) -> None:
        self.assertEqual(self.gate.outside_include(PACKAGE, None), PACKAGE)

    def test_the_cargo_toml_list_covers_the_package_and_cargos_own_manifest_copy(self) -> None:
        self.assertEqual(self.gate.outside_include(PACKAGE, INCLUDE), [])

    def test_cargos_vcs_snapshot_file_is_exempt_even_when_the_list_does_not_name_it(self) -> None:
        self.assertEqual(self.gate.outside_include([".cargo_vcs_info.json"], ["src/**"]), [])

    def test_a_file_the_list_does_not_name_is_outside(self) -> None:
        self.assertEqual(
            self.gate.outside_include(
                PACKAGE + ["CLAUDE.md", "Makefile", "docs/ARCHITECTURE.md", "screenshot.png"],
                INCLUDE,
            ),
            ["CLAUDE.md", "Makefile", "docs/ARCHITECTURE.md", "screenshot.png"],
        )

    def test_cargo_lock_is_outside_once_the_list_stops_naming_it(self) -> None:
        # Cargo packages Cargo.lock for a crate with a binary target whatever the list says.
        include = [pattern for pattern in INCLUDE if pattern != "Cargo.lock"]
        self.assertEqual(self.gate.outside_include(PACKAGE, include), ["Cargo.lock"])

    def test_cargo_toml_itself_has_to_stay_listed(self) -> None:
        include = [pattern for pattern in INCLUDE if pattern != "Cargo.toml"]
        self.assertEqual(self.gate.outside_include(PACKAGE, include), ["Cargo.toml"])


class LoadIncludeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.gate = load_gate()

    def test_reads_the_list(self) -> None:
        manifest = b'[package]\nname = "probe"\ninclude = ["src/**", "README.md"]\n'
        self.assertEqual(self.gate.load_include(manifest), ["src/**", "README.md"])

    def test_a_manifest_without_the_list_answers_none(self) -> None:
        self.assertIsNone(self.gate.load_include(b'[package]\nname = "probe"\n'))

    def test_an_empty_list_answers_none(self) -> None:
        self.assertIsNone(self.gate.load_include(b'[package]\nname = "probe"\ninclude = []\n'))

    def test_a_list_that_is_not_a_list_of_strings_is_a_tool_failure(self) -> None:
        with self.assertRaises(self.gate.ToolFailure):
            self.gate.load_include(b'[package]\nname = "probe"\ninclude = "src/**"\n')

    def test_a_manifest_that_does_not_parse_is_a_tool_failure(self) -> None:
        with self.assertRaises(self.gate.ToolFailure):
            self.gate.load_include(b"[package\n")


if __name__ == "__main__":
    unittest.main(verbosity=2)
