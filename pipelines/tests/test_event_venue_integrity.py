"""`data/public/events.json` must not name a venue that does not exist.

Run from the repository root with:

    PYTHONPATH=./pipelines/src python -m pytest pipelines/tests -v

The defect this pins, found 2026-11-30 on `main` at `d503990`:

`data/public/venues.json` and `data/canonical/venues.json` do not share an id
space. The public product carries the 251 inherited ids
(`interkulturelles-stadtteilzentrum-divan`, `lettretage`); the canonical product
carries 304 `ven_…` ids. The sets are disjoint.

`events.json` referenced both spaces at once: 236 events used public ids and 36
used `ven_divan_nehring_26`, which exists only in the canonical product. Nothing
noticed. The event schema types `venue_id` as a bare string, `cli validate` did
not read `events.json` at all, and the frontend papered over the mismatch with a
hard-coded `placeId === "interkulturelles-stadtteilzentrum-divan"` special case.

That is the failure mode the Divan audit exists to prevent — an event shown
against a marker it does not belong to — arriving through a different door. The
test below is deliberately shaped so that a *new* dangling reference fails,
while the one known exception is required to stay declared and in use.
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PIPELINE_SRC = REPO / "pipelines" / "src"
if str(PIPELINE_SRC) not in sys.path:
    sys.path.insert(0, str(PIPELINE_SRC))

from kiez_atlas.validate import UNPUBLISHED_VENUE_REFS  # noqa: E402
from kiez_atlas.vocab import EVENT_VENUE_SCOPE  # noqa: E402

PUBLIC = REPO / "data" / "public"
CANONICAL = REPO / "data" / "canonical"


def _load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


class TestVenueReferenceIntegrity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.events = _load(PUBLIC / "events.json")
        cls.public_ids = {v["venue_id"] for v in _load(PUBLIC / "venues.json")["venues"]}
        cls.canonical_ids = {v["venue_id"] for v in _load(CANONICAL / "venues.json")["venues"]}
        cls.evs = cls.events["events"]

    def test_the_two_products_really_do_not_share_ids(self):
        """If this ever becomes false, the whole venue_scope field is pointless."""
        self.assertEqual(set(), self.public_ids & self.canonical_ids)

    def test_no_undeclared_dangling_reference(self):
        dangling = {e["venue_id"] for e in self.evs} - self.public_ids
        undeclared = dangling - UNPUBLISHED_VENUE_REFS
        self.assertEqual(set(), undeclared)

    def test_declared_exceptions_are_canonical_venues(self):
        """An exception must point at something real, not at a typo."""
        for venue_id in UNPUBLISHED_VENUE_REFS:
            self.assertIn(venue_id, self.canonical_ids)
            self.assertNotIn(venue_id, self.public_ids)

    def test_declared_exceptions_are_still_used(self):
        """A stale exception is how a guard quietly stops guarding."""
        used = {e["venue_id"] for e in self.evs}
        self.assertEqual(set(), UNPUBLISHED_VENUE_REFS - used)

    def test_venue_scope_matches_where_the_id_resolves(self):
        for e in self.evs:
            expected = "public" if e["venue_id"] in self.public_ids else "canonical"
            self.assertEqual(expected, e["venue_scope"], e["event_id"])

    def test_every_scope_is_in_the_vocabulary(self):
        self.assertEqual(set(), {e["venue_scope"] for e in self.evs} - set(EVENT_VENUE_SCOPE))

    def test_count_field_matches_the_array(self):
        self.assertEqual(len(self.evs), self.events["count"])


class TestTheKnownExceptionIsTheSecondDivanBuilding(unittest.TestCase):
    """The one declared exception, pinned to its reason."""

    def test_it_is_nehringstrasse_26(self):
        venue = next(
            v for v in _load(CANONICAL / "venues.json")["venues"]
            if v["venue_id"] == "ven_divan_nehring_26"
        )
        self.assertEqual("Nehringstraße", venue["street"])
        self.assertEqual("26", venue["house_number"])

    def test_it_carries_other_site_events_with_canonical_scope(self):
        evs = [e for e in _load(PUBLIC / "events.json")["events"] if e["venue_id"] == "ven_divan_nehring_26"]
        self.assertGreater(len(evs), 0, "expected Nehringstr. 26 events in data/public/events.json")
        self.assertTrue(all(e["venue_scope"] == "canonical" for e in evs))

    def test_the_mapped_building_carries_events_with_public_scope(self):
        evs = [
            e for e in _load(PUBLIC / "events.json")["events"]
            if e["venue_id"] == "interkulturelles-stadtteilzentrum-divan"
        ]
        self.assertGreater(len(evs), 0, "expected Nehringstr. 8 events in data/public/events.json")
        self.assertTrue(all(e["venue_scope"] == "public" for e in evs))


class TestSchemaRequiresTheScope(unittest.TestCase):
    def test_venue_scope_is_required_and_enumerated(self):
        schema = _load(REPO / "docs" / "feasibility" / "artifacts" / "event.schema.json")
        self.assertIn("venue_scope", schema["required"])
        self.assertEqual(
            sorted(EVENT_VENUE_SCOPE),
            sorted(schema["properties"]["venue_scope"]["enum"]),
        )


class TestFrontendHardCodedIdDoesNotDrift(unittest.TestCase):
    """`config.js` reaches for the second building by literal id.

    The frontend is not byte-checked (only `index.html` is) and no test covers
    it, so renaming `ven_divan_nehring_26` in the data would silently drop 36
    events from the Divan card with nothing failing. This does not test the
    rendering — it only pins the one string the two sides must agree on.
    """

    def test_config_js_references_only_declared_unpublished_ids(self):
        import re

        source = (REPO / "config.js").read_text(encoding="utf-8")
        # Every `ven_…` literal in the frontend must be a declared exception,
        # because a `ven_` id by definition has no public venue record.
        literals = set(re.findall(r'"(ven_[a-z0-9_]+)"', source))
        self.assertTrue(literals, "expected at least one ven_ literal in config.js")
        self.assertEqual(set(), literals - UNPUBLISHED_VENUE_REFS)


if __name__ == "__main__":
    unittest.main()
