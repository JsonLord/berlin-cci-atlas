"""Compile the canonical event-source registry, anchored to organisations.

Why this module exists
----------------------
`docs/phase2/PHASE2_SOURCE_REGISTRY.json` anchors every event source to a single
`venue_id`. That is the defect catalogued in
`docs/architecture/DATA_MODEL_MIGRATION.md` §2: `p2-006`
(`https://nachbarschaftszentrum-divan.de/kalender/`) is tied to
`interkulturelles-stadtteilzentrum-divan`, but the calendar it publishes covers
*two* buildings, Nehringstr. 8 and Nehringstr. 26. A source anchored to one
building cannot describe what it actually yields, so attribution fails for the
36 records that belong to the sibling site.

The migration remedy is to anchor sources to the *organisation* that publishes
them and let each extracted occurrence be attributed to a physical venue
individually. This module performs that re-anchoring as a compilation step:

    docs/phase2/PHASE2_SOURCE_REGISTRY.json   (input, unchanged, venue-anchored)
  + data/canonical/venues.json                (legacy_atlas_id -> venue_id)
  + data/canonical/organisation_venue_roles.json  (venue_id -> organisation_id)
  + data/canonical/organisations.json         (referential-integrity target)
  ------------------------------------------------------------------------------
  = data/canonical/event_sources.json         (output, organisation-anchored)

The Phase 2 registry and its CSV twin stay exactly as they are: they are the
audited record of what was probed and what it yielded, and rewriting them would
destroy that audit trail. The canonical file is a derived artefact, regenerated
byte-for-byte from its inputs, and CI asserts that by regenerating and diffing.

Resolution is deliberately strict
---------------------------------
Every source must resolve to exactly one organisation. A source whose legacy
venue is unknown, whose venue has no role, or whose venue is claimed by several
organisations is an error, not a `null` to be filtered downstream: a `null`
organisation_id would make the source silently unreachable by any
organisation-scoped consumer, which is precisely the failure mode this
migration exists to remove. `compile_sources` raises instead.

Determinism
-----------
Output is a pure function of the inputs: sources are emitted in registry order,
organisation ids inside a source are sorted, and the JSON is written with a
fixed indent and `ensure_ascii=False`. No timestamps, no dict-iteration order,
no set ordering. Two runs on the same inputs produce identical bytes.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "0.4.0"

REGISTRY_REL = Path("docs") / "phase2" / "PHASE2_SOURCE_REGISTRY.json"
ORGANISATIONS_REL = Path("data") / "canonical" / "organisations.json"
VENUES_REL = Path("data") / "canonical" / "venues.json"
ROLES_REL = Path("data") / "canonical" / "organisation_venue_roles.json"
OUTPUT_REL = Path("data") / "canonical" / "event_sources.json"


class SourceRegistryError(ValueError):
    """A source could not be re-anchored to exactly one organisation."""


def _load(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _index_venues(venues_doc: dict) -> dict[str, str]:
    """Map legacy Atlas id -> canonical venue_id.

    The legacy id is the only shared key between the Phase 2 registry and the
    canonical model; `legacy_atlas_id` is null for venues that never existed in
    the inherited inventory (e.g. the Divan sibling building), and those are
    simply not addressable from the registry.
    """
    index: dict[str, str] = {}
    for venue in venues_doc["venues"]:
        legacy = venue.get("legacy_atlas_id")
        if legacy:
            index[legacy] = venue["venue_id"]
    return index


def _index_venue_organisations(roles_doc: dict) -> dict[str, list[str]]:
    """Map venue_id -> the organisation ids that hold a role at that venue.

    A list, not a single id: the model explicitly allows N organisations at one
    venue (silent green hosts Musicboard and the Harun Farocki Institut). Today
    every venue has exactly one role, so the ambiguity branch is unreachable in
    the current data — but it is checked rather than assumed, because the day a
    second role is added the compiler must refuse to guess which one a feed
    belongs to.
    """
    index: dict[str, list[str]] = {}
    for role in roles_doc["roles"]:
        index.setdefault(role["venue_id"], []).append(role["organisation_id"])
    return {venue_id: sorted(set(org_ids)) for venue_id, org_ids in index.items()}


def build_event_sources(
    registry: list[dict],
    venues_doc: dict,
    roles_doc: dict,
    organisations_doc: dict,
) -> dict:
    """Return the canonical event-source document for the given inputs."""
    legacy_to_venue = _index_venues(venues_doc)
    venue_to_orgs = _index_venue_organisations(roles_doc)
    known_orgs = {o["organisation_id"] for o in organisations_doc["organisations"]}

    sources: list[dict] = []
    problems: list[str] = []

    for record in registry:
        source_id = record["source_id"]
        legacy_venue_id = record["venue_id"]

        venue_id = legacy_to_venue.get(legacy_venue_id)
        if venue_id is None:
            problems.append(
                f"{source_id}: legacy venue {legacy_venue_id!r} has no canonical "
                f"venue (no venue carries that legacy_atlas_id)"
            )
            continue

        organisation_ids = venue_to_orgs.get(venue_id, [])
        if not organisation_ids:
            problems.append(
                f"{source_id}: canonical venue {venue_id!r} has no "
                f"organisation_venue_role, so no organisation can be named"
            )
            continue
        if len(organisation_ids) > 1:
            problems.append(
                f"{source_id}: canonical venue {venue_id!r} is claimed by "
                f"{len(organisation_ids)} organisations {organisation_ids}; "
                f"the source cannot be re-anchored without a human decision"
            )
            continue

        organisation_id = organisation_ids[0]
        if organisation_id not in known_orgs:
            problems.append(
                f"{source_id}: role names organisation {organisation_id!r}, which "
                f"is absent from organisations.json"
            )
            continue

        sources.append({
            "source_id": source_id,
            # The organisation that publishes the feed. This is the anchor the
            # migration asks for; venue attribution happens per occurrence.
            "organisation_id": organisation_id,
            # The venue the Phase 2 probe was anchored to, kept as a hint for
            # consumers that still think in single-venue terms. Always populated
            # today, because every Phase 2 source was discovered through a
            # venue. An organisation-level feed discovered without one would
            # need this nullable and the schema changed with it, rather than
            # silently inventing a venue.
            "primary_venue_id": venue_id,
            "legacy_venue_id": legacy_venue_id,
            "venue_name": record["venue_name"],
            "event_listing_url": record["event_listing_url"],
            "atlas_website_url": record["atlas_website_url"],
            "source_type": record["source_type"],
            "parser_type": record["parser_type"],
            "extraction_method": record["extraction_method"],
            "source_status": record["source_status"],
            "evidence": record["evidence"],
            "last_checked": record["last_checked"],
            "probes_count": record["probes_count"],
        })

    if problems:
        raise SourceRegistryError(
            "cannot re-anchor event sources to organisations:\n  "
            + "\n  ".join(problems)
        )

    return {
        "schema_version": SCHEMA_VERSION,
        "count": len(sources),
        "sources": sources,
    }


def compile_sources(repo: Path) -> Path:
    """Compile `data/canonical/event_sources.json`; return the written path."""
    repo = Path(repo)
    document = build_event_sources(
        registry=_load(repo / REGISTRY_REL),
        venues_doc=_load(repo / VENUES_REL),
        roles_doc=_load(repo / ROLES_REL),
        organisations_doc=_load(repo / ORGANISATIONS_REL),
    )

    out_path = repo / OUTPUT_REL
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(document, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return out_path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="kiez_atlas.compile_sources")
    ap.add_argument("--repo", default=".")
    args = ap.parse_args(argv)
    repo = Path(args.repo).resolve()
    try:
        out_path = compile_sources(repo)
    except SourceRegistryError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    document = _load(out_path)
    orgs = {s["organisation_id"] for s in document["sources"]}
    print(
        f"wrote {OUTPUT_REL.as_posix()}: {document['count']} sources "
        f"across {len(orgs)} organisations"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
