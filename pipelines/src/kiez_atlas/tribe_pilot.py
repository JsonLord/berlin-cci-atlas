"""Phase 2 pilot audit for source p2-004 (Gutshaus Lichterfelde / STZ Steglitz).

WHY THIS MODULE EXISTS
----------------------
The Phase 2 registry (2026-11-14) recorded p2-004 as `tribe_events_present` /
`candidate`: the WordPress site carried The Events Calendar markers, but the
Tribe REST endpoint returned `count: 0` and the ICS link 404'd. This pilot
re-probes the source and finds the premise has changed:

  * The site has **migrated from WordPress to a base44 single-page app**.
    `/wp-json/tribe/events/v1/events` and `/wp-json/` no longer exist — every
    WordPress path now serves the SPA shell, and the JSON-LD on the page is only
    `WebSite` + `Organization`, with **no `schema.org/Event`**.
  * The old listing URL `/veranstaltungen/` (and `/gutshaus-lichterfelde/`) is a
    **dead SPA route** — the router renders a 404.
  * The live events are at `/angebote-events`, and they are served by a
    **publicly reachable base44 data API**:
        GET /api/apps/{app_id}/entities/Event?q={"is_published":true}
    which returns the full event table as JSON, no login required.

So the source is *alive and extractable* — the mechanism just changed from
"WordPress Tribe REST" to "base44 entity API". That is a status change, not a
dead source.

THE TWO-FACTOR ATTRIBUTION GATE
-------------------------------
The base44 table is an **organisation-level** feed: it publishes events for all
~25 facilities of Stadtteilzentrum Steglitz e.V. (12 distinct `facility_name`
values in the frozen sample), not just Gutshaus Lichterfelde. So "the feed has
184 events" is not "Gutshaus has 184 events" — the same failure the Divan audit
catalogued for a venue-anchored feed.

Attribution therefore uses the shared `kiez_atlas.attribution` module with two
factors, and an event is attributed to the mapped venue **only if both agree**:

  1. facility factor — `facility_name` normalises to "Gutshaus Lichterfelde"
     (supporting evidence: the record's own facility field).
  2. location factor — `classify_location(address, venue, other_venues)` yields
     `is_publishable_at_venue()` (strong evidence: the address matches the
     venue's verified street + house number, Hindenburgdamm 28, and no sibling).

Sibling venues are derived from the data itself (each other facility's address),
so the multi-venue guard in `classify_location` is active and a shared address
could not silently inflate the count.

The result buckets:
  gutshaus_lichterfelde   both factors agree  -> publishable at the marker
  sibling_site            location demonstrably at another facility
  ambiguous_or_offsite    no address, no match, or a factor disagreement
  conflict (flag)         the two factors disagree (0 in the frozen sample)

DETERMINISM
-----------
`attribute_events` is a pure function of the fixture records (emitted in fixture
order, which is the API's `sort=event_date` order). `summarise` is order-
independent. The JSON artefacts are written with a fixed indent,
`ensure_ascii=False`, and a single trailing newline, so a re-run reproduces the
committed bytes exactly — which is what the tests assert.

Run (read-only verify):   python -m kiez_atlas.tribe_pilot --repo .
Run (write artefacts):    python -m kiez_atlas.tribe_pilot --repo . --write
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

from kiez_atlas.attribution import OtherVenue, VenueAddress, classify_location, normalise_address

SOURCE_ID = "p2-004"
VENUE_NAME = "Gutshaus Lichterfelde"
# The mapped venue's verified address (data/canonical/venues.json:
# ven_gutshaus-lichterfelde). Street + house number is what the location factor
# matches; the postcode is carried for completeness.
VENUE_STREET_NUMBER = "Hindenburgdamm 28"
VENUE_POSTCODE = "12203"

FIXTURE_REL = Path("docs/phase2/pilot/fixtures/base44_event_api_p2_004.json.gz")
SHA_REL = Path("docs/phase2/pilot/fixtures/base44_event_api_p2_004.json.sha256")
RESULTS_REL = Path("docs/phase2/pilot/tribe_p2_004_results.json")
SUMMARY_REL = Path("docs/phase2/pilot/tribe_p2_004_summary.json")

AUDIT_DATE = "2026-12-03"
LIVE_ENTRY_URL = "https://stadtteilzentrum-steglitz.de/angebote-events"
DATA_API_URL = (
    "https://stadtteilzentrum-steglitz.de/api/apps/"
    "6a28097e73a046a255ce5541/entities/Event"
)
# The frozen fixture's raw (decompressed) sha256, recorded at capture time.
# Kept here so a reader can see the provenance without opening the .sha256 file;
# the authoritative check is the .sha256 file itself (load_fixture).
RECORDED_SHA256 = "94dc4d3590cde918a53d1b3039fd03cd0f33c87095f7cf2fce85055714308328"


def load_fixture(repo: Path) -> tuple[list[dict], dict]:
    """Decompress the frozen base44 Event API fixture and check its digest.

    Mirrors `divan_fixture.load_fixture_html`: the recorded sha256 is of the
    *decompressed* bytes, so a corrupt or tampered archive fails loudly rather
    than producing a misleading attribution from a mangled payload.
    """
    repo = Path(repo)
    gz_path = repo / FIXTURE_REL
    sha_path = repo / SHA_REL
    if not gz_path.exists():
        raise FileNotFoundError(f"fixture missing at {FIXTURE_REL}")
    if not sha_path.exists():
        raise FileNotFoundError(f"fixture digest missing at {SHA_REL}")

    expected = sha_path.read_text(encoding="utf-8").split()[0].strip()
    raw_gz = gz_path.read_bytes()
    raw = gzip.decompress(raw_gz)
    actual = hashlib.sha256(raw).hexdigest()
    records = json.loads(raw.decode("utf-8"))
    if not isinstance(records, list):
        raise ValueError("fixture is not a JSON array of event records")

    info = {
        "path": FIXTURE_REL.as_posix(),
        "sha256": actual,
        "sha256_expected": expected,
        "sha256_matches_recorded": actual == expected,
        "raw_bytes": len(raw),
        "gz_bytes": len(raw_gz),
    }
    return records, info


def _sibling_venues(records: list[dict]) -> list[OtherVenue]:
    """Derive the sibling venues from the data.

    Every facility other than the mapped one, with its address, becomes an
    `OtherVenue`. This is what lets `classify_location`'s multi-venue guard and
    its "only another venue -> other_site" rule do their job: a Gutshaus event
    whose address actually pointed at a sibling building would be caught, and a
    shared address could not inflate the count.
    """
    seen: dict[tuple[str, str], OtherVenue] = {}
    for e in records:
        fn = e.get("facility_name")
        addr = e.get("address")
        if not fn or not addr:
            continue
        if normalise_address(fn) == normalise_address(VENUE_NAME):
            continue
        key = (fn, addr)
        if key not in seen:
            seen[key] = OtherVenue(label=fn, address=VenueAddress.parse(addr))
    return [seen[k] for k in sorted(seen)]


def attribute_events(
    records: list[dict],
    sibling_venues: list[OtherVenue] | None = None,
) -> list[dict]:
    """Run the two-factor gate over the fixture records.

    Pure function of `records` (and the sibling reference); returns one result
    dict per record, in the same order. See the module docstring for the gate
    definition.

    `sibling_venues` is the organisation's other facilities as a *stable
    reference*. When omitted it is derived from `records` via `_sibling_venues`.
    The distinction matters: the sibling set is a property of the organisation
    (its facilities and their addresses), not of any single record. Deriving it
    from the very records being classified would let one record's `facility_name`
    mutate the reference — e.g. relabelling a Gutshaus record as a sibling would
    give that sibling the Gutshaus address and trip the multi-venue guard. The
    real-data path derives the reference from the (unmutated) data; the tests
    pin it so a single record cannot contaminate it.
    """
    venue = VenueAddress.parse(VENUE_STREET_NUMBER, VENUE_POSTCODE)
    others = _sibling_venues(records) if sibling_venues is None else sibling_venues

    results: list[dict] = []
    for e in records:
        facility_name = e.get("facility_name")
        address = e.get("address")

        # Factor 1: the record's own facility field.
        facility_factor = bool(facility_name) and normalise_address(facility_name) == normalise_address(VENUE_NAME)

        # Factor 2: the shared attribution classifier on the address.
        loc = classify_location(
            location_text=address,
            venue=venue,
            other_venues=others,
            title=e.get("title"),
            description=e.get("description"),
        )
        location_factor = loc.is_publishable_at_venue()

        conflict = facility_factor != location_factor
        if facility_factor and location_factor:
            bucket = "gutshaus_lichterfelde"
        elif (not facility_factor) and loc.site == "other_site":
            bucket = "sibling_site"
        else:
            bucket = "ambiguous_or_offsite"

        results.append({
            "id": e.get("id"),
            "title": (e.get("title") or "").strip(),
            "event_date": e.get("event_date"),
            "start_time": e.get("start_time"),
            "recurrence": e.get("recurrence"),
            "category": e.get("category"),
            "organizer": e.get("organizer"),
            "facility_name": facility_name,
            "address": address,
            "facility_factor": facility_factor,
            "location_factor": location_factor,
            "location_classification": loc.classification,
            "location_site": loc.site,
            "location_evidence": loc.evidence,
            "conflict": conflict,
            "bucket": bucket,
            "publishable_at_venue": facility_factor and location_factor,
        })
    return results


def summarise(results: list[dict], fixture_info: dict) -> dict:
    """Aggregate the per-event results into the pilot summary.

    Order-independent: counts and precision are functions of the multiset of
    results, not their order.
    """
    total = len(results)
    gutshaus = [r for r in results if r["bucket"] == "gutshaus_lichterfelde"]
    sibling = [r for r in results if r["bucket"] == "sibling_site"]
    ambiguous = [r for r in results if r["bucket"] == "ambiguous_or_offsite"]
    conflicts = [r for r in results if r["conflict"]]

    # Every publishable record must have both factors true by construction;
    # assert it so a regression that loosens the gate cannot silently pass.
    for r in gutshaus:
        assert r["facility_factor"] and r["location_factor"]

    def pct(n: int) -> float:
        return round(100.0 * n / total, 1) if total else 0.0

    return {
        "source_id": SOURCE_ID,
        "venue_id": "gutshaus-lichterfelde",
        "venue_name": VENUE_NAME,
        "audit_date": AUDIT_DATE,
        "live_entry_url": LIVE_ENTRY_URL,
        "data_api_url": DATA_API_URL,
        "source_status": "qualified_with_filter",
        "total_events": total,
        "events_at_gutshaus_lichterfelde": len(gutshaus),
        "events_at_sibling_sites": len(sibling),
        "events_ambiguous_or_offsite": len(ambiguous),
        "facility_location_conflicts": len(conflicts),
        "map_precision_pct": pct(len(gutshaus)),
        "distinct_titles": len({r["title"] for r in results}),
        "distinct_facilities": len({r["facility_name"] for r in results if r["facility_name"]}),
        "recurring_count": sum(1 for r in results if r["recurrence"]),
        "gutshaus_distinct_titles": len({r["title"] for r in gutshaus}),
        "gutshaus_recurring_count": sum(1 for r in gutshaus if r["recurrence"]),
        "sibling_facilities": sorted(
            [[name, count] for name, count in
             Counter(r["facility_name"] for r in sibling if r["facility_name"]).items()]
        ),
        "fixture": {
            "path": fixture_info["path"],
            "sha256": fixture_info["sha256"],
            "sha256_expected": fixture_info["sha256_expected"],
            "sha256_matches_recorded": fixture_info["sha256_matches_recorded"],
            "raw_bytes": fixture_info["raw_bytes"],
            "gz_bytes": fixture_info["gz_bytes"],
        },
    }


def write_artefacts(repo: Path, results: list[dict], summary: dict) -> tuple[Path, Path]:
    """Write the results and summary JSON. Deterministic bytes."""
    repo = Path(repo)
    rp = repo / RESULTS_REL
    sp = repo / SUMMARY_REL
    rp.parent.mkdir(parents=True, exist_ok=True)
    rp.write_text(json.dumps(results, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    sp.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return rp, sp


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="kiez_atlas.tribe_pilot")
    ap.add_argument("--repo", default=".")
    ap.add_argument("--write", action="store_true",
                    help="write the results and summary JSON (default is read-only verify)")
    args = ap.parse_args(argv)
    repo = Path(args.repo).resolve()

    records, info = load_fixture(repo)
    if not info["sha256_matches_recorded"]:
        print("ERROR: fixture no longer matches its recorded sha256", file=sys.stderr)
        return 2

    results = attribute_events(records)
    summary = summarise(results, info)

    if args.write:
        rp, sp = write_artefacts(repo, results, summary)
        print(f"wrote {rp.as_posix()} ({len(results)} records)")
        print(f"wrote {sp.as_posix()}")

    print(
        f"p2-004: {summary['total_events']} events -> "
        f"{summary['events_at_gutshaus_lichterfelde']} at Gutshaus Lichterfelde "
        f"({summary['map_precision_pct']}%), "
        f"{summary['events_at_sibling_sites']} sibling sites, "
        f"{summary['events_ambiguous_or_offsite']} ambiguous/off-site, "
        f"{summary['facility_location_conflicts']} conflicts"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
