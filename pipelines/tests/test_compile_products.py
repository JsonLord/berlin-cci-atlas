"""Tests for Phase 3 compilation pipelines (relational entities and public events).

Both test classes compile into a throwaway `tempfile.TemporaryDirectory()`
mirror rather than `REPO_ROOT`. Running `compile_events(REPO_ROOT)` in place
would overwrite `data/public/events.json` with the static Phase 2/3 pilot
snapshot whenever `pytest` runs, clobbering live snapshots written by
`kiez_atlas.ingest --mode live --write-public`.
"""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

import jsonschema

from kiez_atlas.compile_events import compile_events
from kiez_atlas.compile_relational import compile_relational_entities

REPO_ROOT = Path(__file__).resolve().parents[2]
SCHEMA_PATH = REPO_ROOT / "docs" / "feasibility" / "artifacts" / "event.schema.json"


def _mirror_compile_inputs(dest: Path) -> Path:
    """Copy only the input files required by compile_relational and compile_events."""
    for rel in (
        "data/internal/venue_inventory.json",
        "docs/phase2/divan/DIVAN_ATTRIBUTION_RESULTS.json",
        "docs/phase2/pilot/lettretage_pilot_results.json",
        "docs/feasibility/artifacts/event.schema.json",
    ):
        src = REPO_ROOT / rel
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, target)
    (dest / "data" / "public").mkdir(parents=True, exist_ok=True)
    return dest


class TestCompileRelationalEntities(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.repo = _mirror_compile_inputs(Path(cls._tmp.name))
        cls.counts = compile_relational_entities(cls.repo)
        cls.orgs = json.loads((cls.repo / "data" / "canonical" / "organisations.json").read_text(encoding="utf-8"))
        cls.venues = json.loads((cls.repo / "data" / "canonical" / "venues.json").read_text(encoding="utf-8"))
        cls.roles = json.loads((cls.repo / "data" / "canonical" / "organisation_venue_roles.json").read_text(encoding="utf-8"))

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_entity_counts(self):
        self.assertEqual(303, self.counts["organisations"])
        self.assertEqual(304, self.counts["venues"])  # 303 original + Divan Nehringstr. 26
        self.assertEqual(304, self.counts["roles"])

    def test_committed_canonical_relational_files_match_generator(self):
        for name in ("organisations.json", "venues.json", "organisation_venue_roles.json"):
            generated = (self.repo / "data" / "canonical" / name).read_bytes()
            committed = (REPO_ROOT / "data" / "canonical" / name).read_bytes()
            self.assertEqual(committed, generated, f"data/canonical/{name} drifted from compile_relational")

    def test_divan_building_2_is_registered(self):
        v2 = next((v for v in self.venues["venues"] if v["venue_id"] == "ven_divan_nehring_26"), None)
        self.assertIsNotNone(v2, "ven_divan_nehring_26 missing from canonical venues.json")
        self.assertEqual("Nehringstraße", v2["street"])
        self.assertEqual("26", v2["house_number"])
        self.assertEqual("14059", v2["postcode"])
        self.assertEqual("043004", v2["lor_id"])
        self.assertEqual("04300413", v2["lor_plr_id"])
        self.assertTrue(v2["has_map_marker"])

    def test_divan_operates_both_buildings(self):
        divan_roles = [
            r for r in self.roles["roles"]
            if r["organisation_id"] == "org_interkulturelles-stadtteilzentrum-divan"
        ]
        self.assertEqual(2, len(divan_roles))
        venues_operated = {r["venue_id"] for r in divan_roles}
        self.assertIn("ven_interkulturelles-stadtteilzentrum-divan", venues_operated)
        self.assertIn("ven_divan_nehring_26", venues_operated)


class TestCompileEvents(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.repo = _mirror_compile_inputs(Path(cls._tmp.name))
        cls.result = compile_events(cls.repo)
        cls.pub_events = json.loads((cls.repo / "data" / "public" / "events.json").read_text(encoding="utf-8"))
        cls.series = json.loads((cls.repo / "data" / "canonical" / "event_series.json").read_text(encoding="utf-8"))
        cls.schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        cls.validator = jsonschema.Draft202012Validator(cls.schema)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_total_event_counts_and_breakdown(self):
        self.assertEqual(237, self.result["total_publishable_events"])
        counts = self.result["counts_by_venue"]
        self.assertEqual(175, counts["interkulturelles-stadtteilzentrum-divan"])
        self.assertEqual(36, counts["ven_divan_nehring_26"])
        self.assertEqual(26, counts["lettretage"])

    def test_all_public_events_validate_against_schema(self):
        events = self.pub_events["events"]
        self.assertEqual(237, len(events))
        errors = [err.message for ev in events for err in self.validator.iter_errors(ev)]
        self.assertEqual([], errors, f"Event validation errors: {errors[:3]}")

    def test_timezones_are_strictly_europe_berlin(self):
        for ev in self.pub_events["events"]:
            self.assertEqual("Europe/Berlin", ev["timezone"])

    def test_distinct_series_grouped(self):
        self.assertEqual(82, self.result["distinct_series"])
        self.assertEqual(82, self.series["count"])


if __name__ == "__main__":
    unittest.main()
