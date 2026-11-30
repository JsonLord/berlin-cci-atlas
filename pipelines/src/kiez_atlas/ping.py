"""Liveness probe: is this checkout healthy enough to run the pipeline?

`ping` answers one question and nothing else — *can the documented commands
run here right now?* It is deliberately cheap and strictly read-only: it
opens files, reads git objects and imports modules, and it never builds,
regenerates or writes anything. That is what makes it safe to run before
`build`, before `validate`, or as the first step of a debugging session
where the failure might be the checkout rather than the code.

It is not a substitute for `cli validate`. `validate` asserts things about the
*products* (schemas, counts, the read-only guarantee). `ping` asserts things
about the *environment*: the files the pipeline reads are present, the
interpreter can parse the source, the third-party dependencies that
`validate` imports exist, and `index.html` still matches its committed blob.

A ping that reports OK and a validate that then fails means the code or the
data is wrong. A ping that fails means the code was never given a chance.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

# The source uses PEP 604 unions (`list[str] | None`) at runtime in default
# arguments, so 3.10 is a hard floor rather than a style preference.
MIN_PYTHON = (3, 10)

# Files the pipeline reads. Missing any of them means `build` or `validate`
# cannot even start, so they are checked before anything is imported.
REQUIRED_PATHS = (
    "index.html",
    "config.js",
    "data/public/venues.json",
    "data/public/metadata.json",
    "data/internal/venue_inventory.json",
    "docs/feasibility/artifacts/venue.schema.json",
)

# Imported at module scope by validate.py / geo.py. Kept as (module, why) so a
# missing wheel produces an actionable message instead of a traceback.
REQUIRED_MODULES = (
    ("jsonschema", "validate.py — schema checks"),
    ("shapely", "geo.py — LOR point-in-polygon lookups"),
)


class PingReport:
    """Ordered check results. `ok` is the conjunction of every check."""

    def __init__(self) -> None:
        self.results: list[tuple[str, bool, str]] = []

    def add(self, name: str, ok: bool, detail: str = "") -> None:
        self.results.append((name, bool(ok), detail))

    @property
    def ok(self) -> bool:
        return all(ok for _, ok, _ in self.results)

    @property
    def failed(self) -> list[tuple[str, bool, str]]:
        return [r for r in self.results if not r[1]]


def _check_python(c: PingReport) -> None:
    have = sys.version_info[:2]
    c.add(
        f"python >= {MIN_PYTHON[0]}.{MIN_PYTHON[1]}",
        have >= MIN_PYTHON,
        f"running {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
    )


def _check_paths(repo: Path, c: PingReport) -> None:
    missing = [p for p in REQUIRED_PATHS if not (repo / p).is_file()]
    c.add(
        "required files present",
        not missing,
        f"{len(REQUIRED_PATHS) - len(missing)}/{len(REQUIRED_PATHS)}"
        + (f"; missing: {', '.join(missing)}" if missing else ""),
    )


def _check_modules(c: PingReport) -> None:
    """Import each dependency in a subprocess-free way, reporting version.

    Importing is itself the check: a wheel that is installed but broken for
    this platform fails here, which is the failure mode that matters.
    """
    import importlib
    from importlib.metadata import PackageNotFoundError, version as dist_version

    for name, why in REQUIRED_MODULES:
        try:
            importlib.import_module(name)
        except Exception as exc:  # ImportError, OSError from a bad wheel, ...
            c.add(f"import {name}", False, f"{type(exc).__name__}: {exc} ({why})")
            continue
        # `module.__version__` is deprecated in jsonschema and absent in some
        # wheels; the distribution metadata is the supported source.
        try:
            v = dist_version(name)
        except PackageNotFoundError:
            v = "unknown"
        c.add(f"import {name}", True, f"{v} ({why})")


def _check_index_blob(repo: Path, c: PingReport) -> None:
    """index.html must still hash to the committed blob.

    This duplicates one assertion from `validate` on purpose: it is the
    cheapest signal that the checkout is not dirty in the way that matters,
    and it needs no schema files or geodata to answer.
    """
    try:
        committed = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD:index.html"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        actual = subprocess.run(
            ["git", "-C", str(repo), "hash-object", "index.html"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        c.add("index.html matches committed blob", False, str(exc)[:120])
        return
    c.add(
        "index.html matches committed blob",
        committed == actual,
        f"committed={committed[:12]} actual={actual[:12]}",
    )


def probe(repo: Path) -> PingReport:
    """Run every check against `repo`. Never raises for a bad checkout."""
    c = PingReport()
    _check_python(c)
    _check_paths(repo, c)
    _check_modules(c)
    _check_index_blob(repo, c)
    return c


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="kiez_atlas.ping")
    ap.add_argument("--repo", default=".")
    args = ap.parse_args(argv)

    repo = Path(args.repo).resolve()
    report = probe(repo)
    width = max(len(n) for n, _, _ in report.results)
    for name, ok, detail in report.results:
        print(f"  {'PASS' if ok else 'FAIL'}  {name:<{width}}  {detail}")
    print(f"\n{'pong' if report.ok else 'no pong'}: "
          f"{len(report.results) - len(report.failed)}/{len(report.results)} checks passed")
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
