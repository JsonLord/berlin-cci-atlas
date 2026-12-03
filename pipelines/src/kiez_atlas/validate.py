"""Post-build validation. Every check is a hard assertion, not a warning.

The most important check is the last one: index.html must be byte-identical to
the committed blob. This pipeline is read-only with respect to the inherited
application, and that claim must be machine-enforced rather than promised.
"""

from __future__ import annotations

import csv
import json
import subprocess
from pathlib import Path

import jsonschema

from .vocab import EVENT_VENUE_SCOPE

SCHEMA_DIR = Path(__file__).resolve().parents[3] / "docs" / "feasibility" / "artifacts"

# Venue ids that `data/public/events.json` may reference without a matching
# record in `data/public/venues.json`. Declared, not inferred: an exception that
# is discovered by reading the data cannot be distinguished from a bug, and the
# whole point of this list is that adding to it is a visible, reviewable act.
#
# `ven_divan_nehring_26` is the second Divan building. It has a canonical venue
# record (and 36 real events) but no public one, because the public product is
# still the 251-record inherited directory. Publishing those 36 events against a
# marker that does not exist in the published product is the exact failure the
# Divan audit exists to prevent, so the reference is allowed only with
# `venue_scope: "canonical"` and the frontend must join through the canonical
# layer rather than assume a public match.
UNPUBLISHED_VENUE_REFS: frozenset[str] = frozenset({"ven_divan_nehring_26"})


class Check:
    def __init__(self) -> None:
        self.results: list[tuple[str, bool, str]] = []

    def add(self, name: str, ok: bool, detail: str = "") -> None:
        self.results.append((name, bool(ok), detail))

    @property
    def failed(self) -> list[tuple[str, bool, str]]:
        return [r for r in self.results if not r[1]]


def _load(p: Path):
    return json.loads(p.read_text(encoding="utf-8"))


def run(repo: Path) -> Check:
    c = Check()
    pub = repo / "data" / "public"
    internal = repo / "data" / "internal"

    venues = _load(pub / "venues.json")
    neighbourhoods = _load(pub / "neighbourhoods.geojson")
    metadata = _load(pub / "metadata.json")
    inventory = _load(internal / "venue_inventory.json")
    classification = _load(internal / "classification.json")
    review = _load(internal / "review_queue.json")

    # ---- schemas ----
    vschema = _load(SCHEMA_DIR / "venue.schema.json")
    ischema = _load(SCHEMA_DIR / "venue_inventory.schema.json")
    VV = jsonschema.Draft202012Validator(vschema)
    IV = jsonschema.Draft202012Validator(ischema)

    vbad = [e for v in venues["venues"] for e in VV.iter_errors(v)]
    c.add("public venues validate against venue.schema.json",
          not vbad, f"{len(venues['venues'])} records, {len(vbad)} errors"
          + (f"; first: {vbad[0].message}" if vbad else ""))

    ibad = [v for v in inventory["venues"] for e in IV.iter_errors(v)]
    c.add("internal inventory validates against venue_inventory.schema.json",
          not ibad, f"{len(inventory['venues'])} records, {len(ibad)} errors"
          + (f"; first: {ibad[0].message}" if ibad else ""))

    # ---- completeness ----
    c.add("all 303 original records preserved in the internal inventory",
          inventory["count"] == 303, f"count={inventory['count']}")
    c.add("classification trace covers every record",
          classification["count"] == 303, f"count={classification['count']}")
    c.add("statuses partition exactly",
          metadata["counts"]["included"] + metadata["counts"]["excluded"]
          + metadata["counts"]["pending_review"] == 303,
          str(metadata["counts"]))
    c.add("public venue count equals included count",
          venues["count"] == metadata["counts"]["included"] == len(venues["venues"]),
          f"{venues['count']} vs {metadata['counts']['included']}")
    c.add("review queue length equals pending_review count",
          review["count"] == metadata["counts"]["pending_review"],
          f"{review['count']} vs {metadata['counts']['pending_review']}")

    # ---- provenance ----
    prov_missing = [v["venue_id"] for v in inventory["venues"]
                    if not v["provenance"]["source_reference"]]
    c.add("every inventory record keeps atlas provenance",
          not prov_missing, f"{len(prov_missing)} missing")

    # inherited fields must be byte-equal to what index.html ships
    import sys
    sys.path.insert(0, str(repo / "pipelines" / "src"))
    from kiez_atlas.extract_embedded import load_atlas
    orig = {p["id"]: p for p in load_atlas(repo / "index.html")["PLACES"]}
    drift = []
    for v in inventory["venues"]:
        o = orig[v["venue_id"]]
        inh = v["inherited"]
        if (inh["cat"] != o["cat"] or inh["layer"] != o["layer"]
                or inh["desc"] != o["desc"] or inh["address"] != o["address"]
                or inh["url"] != o["url"] or inh["flag"] != o["flag"]
                or inh["lor_plr"] != o["lor"] or inh["coords"] != o["c"]
                or inh["sectors"] != o["sectors"] or inh["plz"] != o["plz"]
                or inh["district"] != o["d"]
                or v["provenance"]["source_reference"] != o["src"]):
            drift.append(v["venue_id"])
    c.add("inherited fields are unmodified copies of the source records",
          not drift, f"{len(drift)} drifted" + (f"; e.g. {drift[:3]}" if drift else ""))

    # ---- geography ----
    bzr_ids = {f["properties"]["lor_id"] for f in neighbourhoods["features"]}
    c.add("neighbourhoods.geojson has 143 unique Bezirksregionen",
          len(neighbourhoods["features"]) == 143 and len(bzr_ids) == 143,
          f"{len(neighbourhoods['features'])} features, {len(bzr_ids)} unique ids")
    orphans = [v["venue_id"] for v in venues["venues"]
               if v["lor_id"] and v["lor_id"] not in bzr_ids]
    c.add("every public venue lor_id resolves in neighbourhoods.geojson",
          not orphans, f"{len(orphans)} unresolved")
    badfmt = [v["venue_id"] for v in venues["venues"]
              if v["lor_id"] and (len(v["lor_id"]) != 6 or not v["lor_id"].isdigit())]
    c.add("every public venue lor_id is a 6-digit Bezirksregion id",
          not badfmt, f"{len(badfmt)} malformed")

    # the Heerstraße trap must be visible in metadata
    dupes = metadata["geography"]["duplicate_bzr_names"]
    c.add("metadata exposes non-unique Bezirksregion names (join-on-id guard)",
          "Heerstraße" in dupes and len(dupes["Heerstraße"]) == 2, str(dupes))

    # ---- classification integrity ----
    statuses = {v["venue_id"]: v["classification"]["product_status"]
                for v in inventory["venues"]}
    c.add("no record is included and excluded at once (unique status per id)",
          len(statuses) == 303, f"{len(statuses)} unique ids")

    # event_source_status must NOT be derived from product_status
    ess = {v["event_source_status"] for v in inventory["venues"]}
    c.add("event_source_status is independent (all records not_assessed at Phase 1)",
          ess == {"not_assessed"}, str(ess))

    # every decision names a rule and a substantive reason
    norule = [v["venue_id"] for v in inventory["venues"]
              if not v["classification"]["rule"]
              or len(v["classification"]["reason"]) < 20]
    c.add("every classification names its rule and gives a reason",
          not norule, f"{len(norule)} without")

    # vocab integrity: types/relevance must exist in the registries
    from kiez_atlas import vocab
    unknown_type = [v["venue_id"] for v in inventory["venues"]
                    if v["classification"]["venue_type"] not in vocab.VENUE_TYPES]
    unknown_rel = [v["venue_id"] for v in inventory["venues"]
                   for r in v["classification"]["community_relevance"]
                   if r not in vocab.COMMUNITY_RELEVANCE]
    c.add("all venue_type values exist in the vocabulary",
          not unknown_type, f"{len(unknown_type)} unknown")
    c.add("all community_relevance values exist in the vocabulary",
          not unknown_rel, f"{len(unknown_rel)} unknown")

    # public output must carry no internal keys
    leaked = []
    internal_keys = {"rule", "reason", "product_status", "event_source_status",
                     "classification", "inherited", "geography", "flag", "sectors",
                     "distance_green_m", "distance_water_m", "coordinate_quality"}
    for v in venues["venues"]:
        leaked += [k for k in v if k in internal_keys]
    c.add("public venues.json contains no internal classification fields",
          not leaked, f"{len(set(leaked))} leaked keys: {sorted(set(leaked))}")

    # ---- website honesty ----
    official = [v["venue_id"] for v in venues["venues"]
                if v["website"]["verification"] == "verified_official"]
    c.add("no public venue claims a verified official website",
          not official, f"{len(official)} claims")

    bad_kind = [v["venue_id"] for v in venues["venues"]
                if v["website"]["kind"] not in ("directory_reference",
                                                "shared_organisation_site",
                                                "venue_site_unverified")]
    c.add("every public website kind is a known value", not bad_kind,
          f"{len(bad_kind)} unknown")

    shared_mislabelled = [v["venue_id"] for v in venues["venues"]
                          if v["website"]["shared_by_venue_count"] > 1
                          and v["website"]["kind"] == "venue_site_unverified"]
    c.add("no shared URL is labelled as a venue's own site",
          not shared_mislabelled, f"{len(shared_mislabelled)} mislabelled")

    inherited_urls = {p["url"] for p in load_atlas(repo / "index.html")["PLACES"]}
    invented = [v["venue_id"] for v in venues["venues"]
                if v["website"]["url"] is not None
                and v["website"]["url"] not in inherited_urls]
    c.add("every published website URL exists in the inherited data",
          not invented, f"{len(invented)} invented")

    c.add("metadata declares zero official-website claims",
          metadata.get("websites", {}).get("official_claims") == 0,
          str(metadata.get("websites", {}).get("official_claims")))

    # ---- LOR attribution must stay provisional ----
    lor_entries = [a for a in metadata["attribution"]["added_by_this_pipeline"]
                   if "LOR" in a["title"]]
    c.add("exactly one provisional LOR attribution entry", len(lor_entries) == 1,
          f"{len(lor_entries)} entries")
    if lor_entries:
        e = lor_entries[0]
        c.add("LOR attribution is marked provisional",
              e.get("status") == "provisional", str(e.get("status")))
        c.add("LOR vintage and licence are recorded as unknown",
              e.get("vintage") == "unknown" and "unknown" in e.get("licence", ""),
              f"vintage={e.get('vintage')}")
        c.add("LOR attribution blocks publication until confirmed",
              e.get("blocks_publication") is True, str(e.get("blocks_publication")))
    c.add("metadata lists the LOR publication blocker",
          any("LOR" in b for b in metadata["attribution"].get("publication_blockers", [])),
          "")

    # ---- deploy boundary is executable, not advisory ----
    # ---- Phase 2 source registry ----
    # The registry is the only place a source's status is recorded, and until now
    # nothing read it back. `source_status` drives what a later pipeline may do
    # with a source, so an unrecognised value is not a typo to be tolerated: it is
    # a status no code can interpret, silently sitting among valid ones. The Divan
    # audit is the reason this exists — it downgraded p2-006 to a new status value,
    # and a vocabulary that nothing validates would have let that value drift, or
    # let the downgrade be recorded in prose while the field still said `qualified`.
    reg_json = repo / "docs" / "phase2" / "PHASE2_SOURCE_REGISTRY.json"
    reg_csv = repo / "docs" / "phase2" / "PHASE2_SOURCE_REGISTRY.csv"
    if reg_json.exists() and reg_csv.exists():
        registry = _load(reg_json)
        ids = [r["source_id"] for r in registry]
        c.add("source registry has unique source_ids",
              len(ids) == len(set(ids)),
              f"{len(ids)} records, {len(ids) - len(set(ids))} duplicate ids")

        from kiez_atlas import vocab as _vocab
        bad_status = [(r["source_id"], r["source_status"]) for r in registry
                      if r["source_status"] not in _vocab.EVENT_SOURCE_STATUS]
        c.add("every registry source_status exists in the vocabulary",
              not bad_status,
              f"{len(bad_status)} unknown"
              + (f"; e.g. {bad_status[:3]}" if bad_status else ""))

        # The two files are written by hand in parallel; agreement is asserted,
        # not assumed. A status changed in one and not the other means whichever
        # reader picks the stale copy gets the opposite answer.
        with reg_csv.open(newline="", encoding="utf-8") as fh:
            csv_rows = list(csv.DictReader(fh))
        csv_status = {r["source_id"]: r["source_status"] for r in csv_rows}
        json_status = {r["source_id"]: r["source_status"] for r in registry}
        disagree = sorted(k for k in set(csv_status) | set(json_status)
                          if csv_status.get(k) != json_status.get(k))
        c.add("registry JSON and CSV agree on every source_status",
              not disagree,
              f"{len(disagree)} disagree" + (f": {disagree[:5]}" if disagree else ""))

        # The audited correction must be present in the machine-readable field,
        # not only in the audit document. If this fails, the audit's verdict was
        # written as prose and the registry still advertises the old claim.
        divan = next((r for r in registry if r["source_id"] == "p2-006"), None)
        c.add("p2-006 carries the audited status",
              divan is not None
              and divan["source_status"] == "qualified_with_filter",
              f"status={divan['source_status'] if divan else 'record missing'}")
        # The record must cite the audited count and must no longer advertise the
        # superseded one as its yield. A bare "225 not in evidence" would be both
        # too strict and too loose: too strict, because a historical mention
        # explaining that 225 failed to reproduce is exactly the audit trail a
        # reviewer needs; too loose, because it would pass while the record still
        # led with 225. So the check targets the claim phrasing itself.
        c.add("p2-006 evidence cites the audited 221 and no longer claims 225 items",
              divan is not None
              and "221" in divan["evidence"]
              and "225 schema.org/Event items" not in divan["evidence"],
              (divan["evidence"][:60] if divan else "record missing"))
    else:
        c.add("Phase 2 source registry files exist", False,
              f"json={reg_json.exists()} csv={reg_csv.exists()}")

    # ---- deploy boundary is executable, not advisory ----
    from kiez_atlas.deploy import (DeployBoundaryError, assert_no_internal_leak,
                                   resolve_deploy_set)
    try:
        files = resolve_deploy_set(repo)
        rels = [f.relative_to(repo.resolve()).as_posix() for f in files]
        c.add("deploy set resolves to real files", bool(files), f"{len(files)} files")
        c.add("deploy set contains no internal path",
              not [r for r in rels if r.startswith("data/internal/")], str(rels))
    except DeployBoundaryError as e:
        c.add("deploy set resolves to real files", False, str(e)[:150])
    try:
        assert_no_internal_leak(repo / "data" / "public")
        c.add("staging data/public passes the leak check", True, "")
    except DeployBoundaryError as e:
        c.add("staging data/public passes the leak check", False, str(e)[:150])
    try:
        assert_no_internal_leak(repo / "data")
        c.add("staging all of data/ is refused (leak check works)", False,
              "no error raised — the guard is not firing")
    except DeployBoundaryError:
        c.add("staging all of data/ is refused (leak check works)", True, "")

    # ---- deploy allowlist ----
    allow = repo / "data" / "deploy-allowlist.txt"
    if allow.exists():
        paths = [ln.strip() for ln in allow.read_text(encoding="utf-8").splitlines()
                 if ln.strip() and not ln.strip().startswith("#")]
        internal_leaks = [p for p in paths if "internal" in p]
        c.add("deploy allowlist contains no internal paths",
              not internal_leaks, f"{len(paths)} entries; leaks={internal_leaks}")
        listed = set(paths)
        for f in ("venues.json", "neighbourhoods.geojson", "metadata.json"):
            c.add(f"deploy allowlist publishes data/public/{f}",
                  f"data/public/{f}" in listed, f"listed={f'data/public/{f}' in listed}")
        # every internal artefact must be absent from the allowlist
        for f in ("venue_inventory.json", "classification.json", "review_queue.json"):
            c.add(f"deploy allowlist excludes data/internal/{f}",
                  f"data/internal/{f}" not in listed, "")
    else:
        c.add("deploy allowlist exists", False, "data/deploy-allowlist.txt missing")

    # ---- events.json referential integrity ----
    # Until now nothing read events.json at all: the event schema types
    # `venue_id` as a bare string, so a reference to a venue that does not exist
    # in the published product validated cleanly and rendered nowhere.
    events_path = pub / "events.json"
    if events_path.exists():
        events = _load(events_path)
        evs = events["events"]
        public_ids = {v["venue_id"] for v in venues["venues"]}

        dangling = sorted({e["venue_id"] for e in evs} - public_ids)
        undeclared = [v for v in dangling if v not in UNPUBLISHED_VENUE_REFS]
        c.add("every event venue_id resolves in public venues.json or is declared",
              not undeclared,
              f"{len(evs)} events, {len(dangling)} unpublished refs, "
              f"undeclared={undeclared}")

        # The declaration above is only honest if the scope field agrees with it.
        scope_mismatch = [
            (e["event_id"], e["venue_id"], e.get("venue_scope"))
            for e in evs
            if (e["venue_id"] in public_ids and e.get("venue_scope") != "public")
            or (e["venue_id"] not in public_ids and e.get("venue_scope") != "canonical")
        ]
        c.add("event venue_scope agrees with where the venue_id resolves",
              not scope_mismatch,
              f"{len(scope_mismatch)} mismatches"
              + (f"; first: {scope_mismatch[0]}" if scope_mismatch else ""))

        bad_scope = sorted({e.get("venue_scope") for e in evs} - set(EVENT_VENUE_SCOPE))
        c.add("every event venue_scope exists in the vocabulary",
              not bad_scope, f"unknown={bad_scope}")

        # A declared exception that no longer occurs is stale, and a stale
        # exception is how a guard quietly stops guarding.
        stale = sorted(UNPUBLISHED_VENUE_REFS - set(dangling))
        c.add("declared unpublished venue refs are all still in use",
              not stale, f"stale={stale}")

        c.add("event count matches the declared count field",
              events.get("count") == len(evs),
              f"count={events.get('count')} actual={len(evs)}")
    else:
        c.add("data/public/events.json exists", False, "missing")

    # ---- the read-only guarantee ----
    try:
        committed = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD:index.html"],
            capture_output=True, text=True, check=True).stdout.strip()
        actual = subprocess.run(
            ["git", "-C", str(repo), "hash-object", "index.html"],
            capture_output=True, text=True, check=True).stdout.strip()
        c.add("index.html is byte-identical to the committed blob (read-only pipeline)",
              committed == actual, f"committed={committed[:12]} actual={actual[:12]}")
    except subprocess.CalledProcessError as e:
        c.add("index.html integrity check ran", False, str(e)[:120])

    return c
