"""Tests for the p2-004 (Gutshaus Lichterfelde) base44 pilot attribution gate.

Run from the repository root with:

    PYTHONPATH=./pipelines/src python -m pytest pipelines/tests -v

These tests guard two different claims:

  1. The frozen fixture is intact and is what the pilot audited (fixture
     integrity + the committed results file still matches the fixture).
  2. The two-factor gate actually does its job. The attribution module is
     shared, so the interesting failures here are *gate-specific*: a copy of the
     gate that only read `facility_name` (ignoring the address) would publish
     every record the organisation labelled "Gutshaus Lichterfelde", and a copy
     that only read the address would miss the facility signal. The mutation
     tests below flip one factor on a real record and assert the bucket moves —
     so a gate that had dropped a factor fails here instead of silently
     over-publishing.
"""

from __future__ import annotations

import copy
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
PIPELINE_SRC = REPO_ROOT / "pipelines" / "src"
if str(PIPELINE_SRC) not in sys.path:
    sys.path.insert(0, str(PIPELINE_SRC))

from kiez_atlas import tribe_pilot as tp  # noqa: E402

RESULTS_PATH = REPO_ROOT / tp.RESULTS_REL
SUMMARY_PATH = REPO_ROOT / tp.SUMMARY_REL


def _records():
    recs, _ = tp.load_fixture(REPO_ROOT)
    return recs


def _attributed():
    return tp.attribute_events(_records())


def _stable_siblings():
    """The organisation's other facilities, derived from the unmutated data.

    Passed explicitly to the mutation tests so that mutating one record's
    `facility_name` cannot re-derive the sibling reference and mask the factor
    under test.
    """
    return tp._sibling_venues(_records())


class TestFixtureIntegrity(unittest.TestCase):
    def test_decompresses_to_the_recorded_digest(self):
        _recs, info = tp.load_fixture(REPO_ROOT)
        self.assertTrue(
            info["sha256_matches_recorded"],
            "fixture no longer matches its recorded sha256",
        )
        self.assertEqual(292570, info["raw_bytes"])
        self.assertEqual(49507, info["gz_bytes"])

    def test_digest_is_the_real_sha256_of_the_decompressed_bytes(self):
        """Guards against a self-consistent but meaningless digest file."""
        recs, info = tp.load_fixture(REPO_ROOT)
        raw = gzip_decompressed_bytes(REPO_ROOT / tp.FIXTURE_REL)
        self.assertEqual(hashlib.sha256(raw).hexdigest(), info["sha256"])
        self.assertEqual(len(recs), 184)

    def test_every_record_has_an_id_and_a_date(self):
        """A record without an id or a date could not be attributed or published."""
        for e in _records():
            self.assertTrue(e.get("id"), f"record missing id: {e.get('title')!r}")
            self.assertTrue(e.get("event_date"), f"record missing event_date: {e.get('title')!r}")
            self.assertTrue(e.get("is_published"))


def gzip_decompressed_bytes(path: Path) -> bytes:
    import gzip
    return gzip.decompress(path.read_bytes())


class TestTwoFactorGate(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.results = _attributed()
        cls.buckets = {r["id"]: r["bucket"] for r in cls.results}

    def test_total_population(self):
        self.assertEqual(184, len(self.results))

    def test_bucket_counts(self):
        from collections import Counter
        c = Counter(r["bucket"] for r in self.results)
        self.assertEqual(24, c["gutshaus_lichterfelde"])
        self.assertEqual(159, c["sibling_site"])
        self.assertEqual(1, c["ambiguous_or_offsite"])

    def test_no_facility_location_conflicts(self):
        self.assertEqual(0, sum(1 for r in self.results if r["conflict"]))

    def test_every_publishable_record_has_both_factors(self):
        for r in self.results:
            if r["bucket"] == "gutshaus_lichterfelde":
                self.assertTrue(r["facility_factor"])
                self.assertTrue(r["location_factor"])
                self.assertTrue(r["publishable_at_venue"])

    def test_publishable_records_are_exactly_the_both_factor_agreement(self):
        """The gate must not publish on a single factor alone."""
        for r in self.results:
            self.assertEqual(
                r["publishable_at_venue"],
                r["facility_factor"] and r["location_factor"],
                f"publishable flag disagrees with the two factors: {r['title']!r}",
            )

    # ---- mutation tests: each factor must actually fire ----

    def test_location_factor_fires(self):
        """Point a Gutshaus-labelled record at a sibling address: it must no
        longer be publishable. A gate that only read facility_name would still
        publish it and fail this test."""
        recs = _records()
        target = next(e for e in recs if e.get("facility_name") == tp.VENUE_NAME)
        mutated = copy.deepcopy(recs)
        m = next(e for e in mutated if e["id"] == target["id"])
        m["address"] = "Celsiusstraße 71/73, 12207 Berlin"  # a sibling facility
        out = tp.attribute_events(mutated, _stable_siblings())
        moved = next(r for r in out if r["id"] == target["id"])
        self.assertFalse(moved["publishable_at_venue"])
        self.assertTrue(moved["conflict"])
        self.assertNotEqual("gutshaus_lichterfelde", moved["bucket"])
        # and the population shrank by exactly one
        self.assertEqual(23, sum(1 for r in out if r["bucket"] == "gutshaus_lichterfelde"))

    def test_facility_factor_fires(self):
        """Relabel a Hindenburgdamm-28 record as a sibling facility: it must no
        longer be publishable. A gate that only read the address would still
        publish it and fail this test."""
        recs = _records()
        target = next(e for e in recs if e.get("facility_name") == tp.VENUE_NAME)
        mutated = copy.deepcopy(recs)
        m = next(e for e in mutated if e["id"] == target["id"])
        m["facility_name"] = "Stadtteilzentrum Marie-Li"
        out = tp.attribute_events(mutated, _stable_siblings())
        moved = next(r for r in out if r["id"] == target["id"])
        self.assertFalse(moved["publishable_at_venue"])
        # The address still proves the event is at Hindenburgdamm 28 (the
        # location factor still fires); the facility factor no longer does.
        # That is a genuine factor disagreement, so it is flagged as a conflict
        # and must not be published.
        self.assertTrue(moved["location_factor"])
        self.assertFalse(moved["facility_factor"])
        self.assertTrue(moved["conflict"])
        self.assertNotEqual("gutshaus_lichterfelde", moved["bucket"])

    def test_multi_venue_guard_fires(self):
        """An address naming both the venue and a sibling must be ambiguous, not
        publishable — the multi-venue guard runs before the positive match."""
        recs = _records()
        target = next(e for e in recs if e.get("facility_name") == tp.VENUE_NAME)
        mutated = copy.deepcopy(recs)
        m = next(e for e in mutated if e["id"] == target["id"])
        m["address"] = "Hindenburgdamm 28, 12203 Berlin / Celsiusstraße 71/73, 12207 Berlin"
        out = tp.attribute_events(mutated, _stable_siblings())
        moved = next(r for r in out if r["id"] == target["id"])
        self.assertFalse(moved["publishable_at_venue"])
        self.assertEqual("ambiguous", moved["location_classification"])
        self.assertNotEqual("gutshaus_lichterfelde", moved["bucket"])

    def test_wrong_venue_address_publishes_nothing(self):
        """If the venue's verified address were wrong, the location factor would
        match nothing and the gate would publish zero — proving the location
        factor is load-bearing, not decorative."""
        from kiez_atlas.attribution import VenueAddress
        # Reproduce the gate with a deliberately wrong venue address.
        venue = VenueAddress.parse("Hindenburgdamm 999", "12203")
        others = tp._sibling_venues(_records())
        from kiez_atlas.attribution import classify_location
        n = 0
        for e in _records():
            loc = classify_location(location_text=e.get("address"), venue=venue,
                                    other_venues=others)
            if loc.is_publishable_at_venue():
                n += 1
        self.assertEqual(0, n)


class TestArtefactReproducibility(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.recs, cls.info = tp.load_fixture(REPO_ROOT)
        cls.results = tp.attribute_events(cls.recs)
        cls.summary = tp.summarise(cls.results, cls.info)

    def test_committed_results_match_the_fixture(self):
        """The committed results file must be what the frozen fixture yields —
        otherwise the audit's counts are prose, not a reproducible computation."""
        committed = json.loads(RESULTS_PATH.read_text(encoding="utf-8"))
        self.assertEqual(len(self.results), len(committed))
        for fresh, old in zip(self.results, committed):
            self.assertEqual(fresh["id"], old["id"])
            self.assertEqual(fresh["bucket"], old["bucket"])
            self.assertEqual(fresh["facility_factor"], old["facility_factor"])
            self.assertEqual(fresh["location_factor"], old["location_factor"])

    def test_committed_summary_matches_recomputed(self):
        committed = json.loads(SUMMARY_PATH.read_text(encoding="utf-8"))
        self.assertEqual(self.summary, committed)

    def test_summary_counts_are_consistent(self):
        s = self.summary
        self.assertEqual(
            s["total_events"],
            s["events_at_gutshaus_lichterfelde"]
            + s["events_at_sibling_sites"]
            + s["events_ambiguous_or_offsite"],
        )
        self.assertEqual(24, s["events_at_gutshaus_lichterfelde"])
        self.assertEqual("qualified_with_filter", s["source_status"])

    def test_writing_twice_produces_identical_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / tp.RESULTS_REL.parent).mkdir(parents=True, exist_ok=True)
            (repo / tp.SUMMARY_REL.parent).mkdir(parents=True, exist_ok=True)
            tp.write_artefacts(repo, self.results, self.summary)
            first_r = (repo / tp.RESULTS_REL).read_bytes()
            first_s = (repo / tp.SUMMARY_REL).read_bytes()
            tp.write_artefacts(repo, self.results, self.summary)
            self.assertEqual(first_r, (repo / tp.RESULTS_REL).read_bytes())
            self.assertEqual(first_s, (repo / tp.SUMMARY_REL).read_bytes())

    def test_committed_bytes_equal_fresh_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / tp.RESULTS_REL.parent).mkdir(parents=True, exist_ok=True)
            (repo / tp.SUMMARY_REL.parent).mkdir(parents=True, exist_ok=True)
            tp.write_artefacts(repo, self.results, self.summary)
            self.assertEqual(RESULTS_PATH.read_bytes(), (repo / tp.RESULTS_REL).read_bytes())
            self.assertEqual(SUMMARY_PATH.read_bytes(), (repo / tp.SUMMARY_REL).read_bytes())


class TestRegistryStatus(unittest.TestCase):
    """The registry must record the migration finding, not the old candidate."""

    @classmethod
    def setUpClass(cls):
        cls.registry = json.loads(
            (REPO_ROOT / "docs/phase2/PHASE2_SOURCE_REGISTRY.json").read_text(encoding="utf-8")
        )
        cls.entry = next(r for r in cls.registry if r["source_id"] == "p2-004")

    def test_status_is_qualified_with_filter(self):
        self.assertEqual("qualified_with_filter", self.entry["source_status"])

    def test_mechanism_reflects_the_migration(self):
        self.assertEqual("base44_event_api", self.entry["source_type"])
        self.assertEqual("http_json", self.entry["extraction_method"])

    def test_evidence_records_the_migration_and_the_audit(self):
        ev = self.entry["evidence"]
        self.assertIn("base44", ev)
        self.assertIn("24 at Gutshaus Lichterfelde", ev)
        self.assertIn("159", ev)
        self.assertIn("13.0%", ev)
        self.assertIn("TRIBE_EVENTS_PILOT_P2_004.md", ev)

    def test_last_checked_is_the_pilot_date(self):
        self.assertEqual("2026-12-03", self.entry["last_checked"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
