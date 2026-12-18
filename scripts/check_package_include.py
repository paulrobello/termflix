#!/usr/bin/env python3
"""List the crate package and fail on a file outside the Cargo.toml include list.

Cargo packages every file git does not ignore unless `[package] include` says
otherwise, and no check stood between that rule and a publish: the published
termflix 0.8.0 carries agent hook configs, workflows, docs and a screenshot.
The include list landed later, and nothing but this gate notices it leaving
again. It runs `cargo package --list`, so cargo's own packaging rules decide
what the package holds, and fails when a listed file matches no include
pattern or the list is gone.

Cargo copies the manifest as written (`Cargo.toml.orig`) into every package
itself, so that one file is exempt. Everything else has to be listed.

Python 3.11+ stdlib only. Exits 0 when every packaged file is inside the
list, 1 when one is not or the list is missing, 2 when cargo failed or the
manifest does not parse.
"""

from __future__ import annotations

import subprocess
import sys
import tomllib
from fnmatch import fnmatchcase
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
# Cargo writes these into every package itself, whatever the list says: the
# manifest as written, and the VCS snapshot when packaging runs inside a git
# checkout.
CARGO_OWN_FILES = frozenset({"Cargo.toml.orig", ".cargo_vcs_info.json"})


class ToolFailure(RuntimeError):
    """A cargo failure that says nothing about the package contents."""


def expand_braces(pattern: str) -> list[str]:
    """`{a,b}` split into one pattern per alternative, as cargo's glob parser reads it.

    Only commas at alternation depth split; a nested `{c,d}` stays inside its
    part and is expanded by the recursive call. An unmatched brace is a
    literal brace: the pattern is written out as it came in.
    """
    if not braces_closes(pattern):
        return [pattern]
    start = pattern.find("{")
    if start == -1:
        return [pattern]
    depth = 0
    for index in range(start, len(pattern)):
        if pattern[index] == "{":
            depth += 1
        elif pattern[index] == "}":
            depth -= 1
            if depth == 0:
                head, body, tail = pattern[:start], pattern[start + 1 : index], pattern[index + 1 :]
                parts: list[str] = []
                part = ""
                inner = 0
                for char in body:
                    if char == "{":
                        inner += 1
                    elif char == "}":
                        inner -= 1
                    if char == "," and inner == 0:
                        parts.append(part)
                        part = ""
                    else:
                        part += char
                parts.append(part)
                return [expanded for piece in parts for expanded in expand_braces(head + piece + tail)]
    return [pattern]


def braces_closes(pattern: str) -> bool:
    """Whether the pattern's braces balance.

    An unmatched `{` or `}` means cargo's glob parser treats the braces as
    literal text, so the inner text is left as written by expand_braces.
    """
    depth = 0
    for char in pattern:
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def matches(pattern: str, path: str) -> bool:
    """Whether one Cargo.toml include pattern covers a packaged file.

    Cargo matches with the glob crate's defaults, where `*` and `**` also
    cross `/` (`*.md` covers `docs/ARCHITECTURE.md`; cargo 1.100.1). fnmatch
    reads a pattern the same way.
    """
    return any(fnmatchcase(path, expanded) for expanded in expand_braces(pattern))


def load_include(manifest: bytes) -> list[str] | None:
    """The `[package] include` patterns, or None when the manifest declares none."""
    try:
        document = tomllib.loads(manifest.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        raise ToolFailure(f"Cargo.toml does not parse: {error}") from error
    include = document.get("package", {}).get("include")
    if include is None:
        return None
    if not isinstance(include, list) or not all(isinstance(pattern, str) for pattern in include):
        raise ToolFailure("[package] include in Cargo.toml must be a list of strings")
    return include or None


def outside_include(listed: list[str], include: list[str] | None) -> list[str]:
    """The listed files that no include pattern covers: all of them when the list is missing."""
    if include is None:
        return listed
    return [
        path
        for path in listed
        if path not in CARGO_OWN_FILES and not any(matches(pattern, path) for pattern in include)
    ]


def package_list() -> list[str]:
    """The files `cargo package --list` names, `/`-separated and relative to the crate root.

    `--allow-dirty` checks the working tree as it stands (cargo otherwise
    refuses on uncommitted files); in CI the tree is clean anyway.
    """
    try:
        result = subprocess.run(
            ["cargo", "package", "--list", "--allow-dirty", "--manifest-path", str(REPO_ROOT / "Cargo.toml")],
            capture_output=True,
            encoding="utf-8",
            check=False,
        )
    except FileNotFoundError as error:
        raise ToolFailure("cargo not found on PATH") from error
    if result.returncode != 0:
        raise ToolFailure(
            f"`cargo package --list` exited {result.returncode}:\n{result.stdout}{result.stderr}"
        )
    return [line.replace("\\", "/") for line in result.stdout.splitlines() if line]


def main() -> int:
    try:
        include = load_include((REPO_ROOT / "Cargo.toml").read_bytes())
        listed = package_list()
    except (ToolFailure, OSError) as failure:
        print(f"error: {failure}", file=sys.stderr)
        return 2

    print(f"cargo package --list: {len(listed)} files")
    for path in listed:
        print(f"  {path}")
    if include is None:
        print("FAIL: Cargo.toml declares no [package] include list, so cargo packages every file git does not ignore.")
        return 1
    outside = outside_include(listed, include)
    if outside:
        print(f"FAIL: {len(outside)} of {len(listed)} packaged files match no Cargo.toml include pattern:")
        for path in outside:
            print(f"  {path}")
        return 1
    print(f"OK: every packaged file matches a Cargo.toml include pattern ({len(listed)} files)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
