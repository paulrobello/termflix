#!/usr/bin/env python3
"""Fail when the packaged crate differs from the crate crates.io holds at this version.

The release workflow treated cargo's "already published" error as success.
termflix stayed at 0.8.0 for 50 commits after v0.8.0 was published, so a
release dispatched at that version built new binaries from the later source
while crates.io kept the older files, and the run was green. Neither CI nor
`cargo publish --dry-run` sees this: both build the checkout.

The gate packages the crate, downloads the .crate crates.io holds at the
declared version, and compares the files:

  NEW        crates.io holds no crate at this version; the release publishes it
  IDENTICAL  the published crate matches; the release has nothing to publish
  STALE      the version is published and the files differ; bump the version

Cargo.lock, Cargo.toml.orig and .cargo_vcs_info.json describe the packaging,
not the crate, and are left out of the comparison. Cargo.toml is the
normalized manifest a consumer builds from and is compared.

Python 3.11+ stdlib only. Exits 0 for NEW or IDENTICAL, 1 for STALE, 2 when
cargo or the network failed: a failed lookup is never NEW.
"""

from __future__ import annotations

import argparse
import difflib
import http.client
import io
import json
import subprocess
import sys
import tarfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import NamedTuple

REPO_ROOT = Path(__file__).resolve().parent.parent

# Cargo writes these into every package; they describe the packaging, not the
# crate. Cargo.toml is the normalized manifest a consumer builds from.
IGNORED_FILES = frozenset({"Cargo.lock", "Cargo.toml.orig", ".cargo_vcs_info.json"})
CRATE_URL = "https://static.crates.io/crates/{name}/{name}-{version}.crate"
# crates.io rejects a request without a User-Agent.
USER_AGENT = "termflix-check-published"
DOWNLOAD_TIMEOUT_SECONDS = 60


class ToolFailure(RuntimeError):
    """A cargo or network failure that says nothing about the crate."""


class Package(NamedTuple):
    name: str
    version: str
    target_dir: Path


def crate_files(data: bytes) -> dict[str, bytes]:
    """Relative path -> content for every file in a .crate tarball."""
    files: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        for member in tar.getmembers():
            if not member.isfile():
                continue
            parts = member.name.split("/", 1)
            if len(parts) != 2 or parts[1] in IGNORED_FILES:
                continue
            stream = tar.extractfile(member)
            assert stream is not None  # every isfile() member carries a stream
            files[parts[1]] = stream.read()
    return files


def diff_files(packaged: dict[str, bytes], published: dict[str, bytes]) -> list[str]:
    """Relative paths whose content changed, appeared or disappeared, sorted."""
    return sorted(
        name
        for name in packaged.keys() | published.keys()
        if packaged.get(name) != published.get(name)
    )


def _section(lines: list[str], index: int) -> str:
    """The nearest table header at or above lines[index]."""
    for candidate in range(index, -1, -1):
        if lines[candidate].startswith("["):
            return lines[candidate]
    return ""


def manifest_changes(published: bytes, packaged: bytes) -> list[str]:
    """Changed manifest lines under their table header: `- published`, `+ packaged`.

    Cargo writes each dependency as its own `[dependencies.<name>]` table with
    `version` on the next line, so a bare `- version = "..."` would not say
    which dependency moved.
    """
    before = published.decode("utf-8", errors="replace").splitlines()
    after = packaged.decode("utf-8", errors="replace").splitlines()
    changes: list[str] = []
    section = ""
    matcher = difflib.SequenceMatcher(None, before, after, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        for sign, lines, start, stop in (("-", before, i1, i2), ("+", after, j1, j2)):
            for index in range(start, stop):
                header = _section(lines, index)
                if header != section:
                    changes.append(header)
                    section = header
                changes.append(f"{sign} {lines[index]}")
    return changes


def describe(
    name: str, version: str, packaged: dict[str, bytes], published_crate: bytes | None
) -> tuple[str, list[str]]:
    """(class, report lines) for the package: its status line, then its differences."""
    label = f"{name} {version}"
    if published_crate is None:
        return "NEW", [f"{label}: NEW (crates.io holds no crate at this version; the release publishes it)"]
    published = crate_files(published_crate)
    differing = diff_files(packaged, published)
    if not differing:
        return "IDENTICAL", [f"{label}: IDENTICAL to the crate on crates.io"]
    lines = [
        f"{label}: STALE (crates.io holds this version and the packaged files differ)",
        f"  {len(differing)} files differ:",
    ]
    for path in differing:
        if path not in published:
            lines.append(f"  {path} (only in the packaged crate)")
        elif path not in packaged:
            lines.append(f"  {path} (only on crates.io)")
        else:
            lines.append(f"  {path} (content differs)")
            if path == "Cargo.toml":
                lines.extend(f"    {change}" for change in manifest_changes(published[path], packaged[path]))
    return "STALE", lines


def download(url: str) -> bytes | None:
    """The body at url, or None when it answers 404."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT_SECONDS) as response:
            return response.read()
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise ToolFailure(f"crates.io answered HTTP {error.code} for {url}") from error
    except (OSError, http.client.HTTPException) as error:
        # URLError, DNS failures and socket timeouts are all OSError subclasses.
        raise ToolFailure(f"could not download {url}: {error}") from error


def fetch_crate(name: str, version: str) -> bytes | None:
    """The .crate crates.io holds at this exact version, or None when there is none."""
    return download(CRATE_URL.format(name=name, version=version))


def run_cargo_or_fail(args: list[str]) -> str:
    """Run cargo against this crate and return its output; a failed command raises with it."""
    try:
        result = subprocess.run(
            ["cargo", *args, "--manifest-path", str(REPO_ROOT / "Cargo.toml")],
            capture_output=True,
            encoding="utf-8",
            check=False,
        )
    except FileNotFoundError as error:
        raise ToolFailure("cargo not found on PATH") from error
    if result.returncode != 0:
        raise ToolFailure(f"`cargo {' '.join(args)}` exited {result.returncode}:\n{result.stdout}{result.stderr}")
    return result.stdout


def load_package() -> Package:
    """The crate's name, declared version and target directory, from cargo metadata."""
    metadata = json.loads(run_cargo_or_fail(["metadata", "--no-deps", "--format-version", "1"]))
    packages = metadata["packages"]
    if len(packages) != 1:
        raise ToolFailure(f"expected one package, found {len(packages)}")
    return Package(packages[0]["name"], packages[0]["version"], Path(metadata["target_directory"]))


def package_crate() -> None:
    """Write the crate's .crate under <target dir>/package without building anything."""
    run_cargo_or_fail(["package", "--no-verify", "--allow-dirty"])


def crate_path(package: Package) -> Path:
    return package.target_dir / "package" / f"{package.name}-{package.version}.crate"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fail when the packaged crate differs from the crate crates.io holds at the declared version."
    )
    parser.add_argument(
        "--github-output",
        type=Path,
        metavar="FILE",
        help="also append `state=<NEW|IDENTICAL>` to FILE on exit 0",
    )
    args = parser.parse_args(argv)
    try:
        package = load_package()
        package_crate()
        packaged = crate_files(crate_path(package).read_bytes())
        published = fetch_crate(package.name, package.version)
    except (ToolFailure, OSError, tarfile.TarError) as failure:
        print(f"error: {failure}", file=sys.stderr)
        return 2

    kind, lines = describe(package.name, package.version, packaged, published)
    print("\n".join(lines))
    if kind == "STALE":
        print(
            f"FAIL: {package.name} {package.version} is on crates.io with different files; "
            "bump the version in Cargo.toml before releasing."
        )
        return 1
    if args.github_output is not None:
        with args.github_output.open("a", encoding="utf-8") as handle:
            handle.write(f"state={kind}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
