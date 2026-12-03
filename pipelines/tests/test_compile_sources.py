"""The canonical source registry must be organisation-anchored and reproducible.

Run from the repository root with:

    PYTHONPATH=./pipelines/src python -m pytest pipelines/tests -v

What this file is guarding
--------------------------
`docs/architecture/DATA_MODEL_MIGRATION.md` §2 names `event_listing_url` as a
defect: `p2-006` anchors the Divan calendar to one building, while that calendar
publishes events for Nehringstr. 8 *and* Nehringstr. 26. The migration remedy is
to anchor sources to the organisation and attribute occurrences to venues
individually. `compile_sources` performs that re-anchoring, and these tests hold
it to three claims:

1. **Referential integrity.** Every `organisation_id` in the output exists in
   `data/canonical/organisations.json`, and every `primary_venue_id` exists in
   `data/canonical/venues.json`. A dangling id here would not fail loudly at
   runtime; it would make a source invisible to an organisation-scoped consumer,
   which is the exact defect the migration removes. So it is asserted, not
   assumed.

2. **Byte-deterministic regeneration.** The committed artefact must equal what
   the compiler produces. This is the same discipline the CI workflow applies to
   the Divan summary: regenerate, then certify the committed bytes were right.

3. **The guards actually fire.** A test that only exercises the happy path
   cannot distinguish a working check from a vacuous one. Each rejection path
   (unknown legacy venue, venue with no role, venue claimed by two
   organisations, role naming an unknown organisation) is driven with a
   synthetic input and asserted to raise.

The Phase 2 registry and its CSV are read here but never written: they are the
audited probe record, and rewriting them would destroy the audit trail.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

import jsonschema

REPO_ROOT = Path(__file__).resolve().parents[2]
PIPELINE_SRC = REPO_ROOT / "pipelines" / "src"
if str(PIPELINE_SRC) not in sys.path:
    sys.path.insert(0, str(PIPELINE_SRC))

from kiez_atlas.compile_sources import (  # noqa: E402
    OUTPUT_REL,
    REGISTRY_REL,
    SourceRegistryError,
    build_event_sources,
    compile_sources,
)
from kiez_atlas.vocab import EVENT_SOURCE_STATUS  # noqa: E402

CANONICAL = REPO_ROOT / "data" / "canonical"
ORGANISATIONS = CANONICAL / "organisations.json"
VENUES = CANONICAL / "venues.json"
ROLES = CANONICAL / "organisation_venue_roles.json"
SCHEMA = REPO_ROOT / "docs" / "architecture" / "schemas" / "event_source.schema.json"

DIVAN_ORG = "org_interkulturelles-stadtteilzentrum-divan"
DIVAN_VENUE_8 = "ven_interkulturelles-stadtteilzentrum-divan"
DIVAN_VENUE_26 = "ven_divan_nehring_26"


def _load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _mirror_repo(dest: Path) -> Path:
    """Build a throwaway repo containing only the compiler's input files.

    Compiling against REPO_ROOT would rewrite the committed artefact in place.
    That is fine when it succeeds and misleading when it fails, so every test
    that needs to run the compiler points it at a copy instead.
    """
    for source in (REPO_ROOT / REGISTRY_REL, VENUES, ROLES, ORGANISATIONS):
        target = dest / source.relative_to(REPO_ROOT)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(source.read_bytes())
    return dest


class TestCommittedArtefact(unittest.TestCase):
    """The file in the repository, not a freshly compiled one."""

    @classmethod
    def setUpClass(cls):
        cls.document = _load(REPO_ROOT / OUTPUT_REL)
        cls.sources = cls.document["sources"]
        cls.by_id = {s["source_id"]: s for s in cls.sources}

    def test_artefact_is_committed(self):
        path = REPO_ROOT / OUTPUT_REL
        self.assertTrue(path.exists(), f"missing {path}")

    def test_count_field_matches_the_array(self):
        self.assertEqual(len(self.sources), self.document["count"])

    def test_document_and_every_record_validate_against_the_schema(self):
        schema = _load(SCHEMA)
        jsonschema.Draft202012Validator.check_schema(schema)
        errors = [e.message for e in
                  jsonschema.Draft202012Validator(schema).iter_errors(self.document)]
        self.assertEqual([], errors)
        record_validator = jsonschema.Draft202012Validator(schema["$defs"]["event_source"])
        for source in self.sources:
            self.assertEqual([], [e.message for e in record_validator.iter_errors(source)],
                             f"record {source['source_id']} is not schema-valid")

    def test_every_source_id_is_unique(self):
        ids = [s["source_id"] for s in self.sources]
        self.assertEqual(len(ids), len(set(ids)))

    def test_every_registry_source_is_carried_over(self):
        """The migration re-anchors sources; it does not drop any."""
        registry_ids = {r["source_id"] for r in _load(REPO_ROOT / REGISTRY_REL)}
        self.assertEqual(registry_ids, {s["source_id"] for s in self.sources})

    def test_every_status_exists_in_the_vocabulary(self):
        """source_status is not a closed enum in the schema, so the vocabulary
        is the only guard on it. It is checked here rather than left to the
        schema, which cannot see vocab.py."""
        unknown = sorted({s["source_status"] for s in self.sources}
                         - set(EVENT_SOURCE_STATUS))
        self.assertEqual([], unknown)

    def test_evidence_is_carried_over_verbatim(self):
        """The audit trail is the point of the source registry. If the compiler
        reworded evidence, the refuted 225 figure could quietly disappear."""
        registry = {r["source_id"]: r for r in _load(REPO_ROOT / REGISTRY_REL)}
        for source in self.sources:
            self.assertEqual(registry[source["source_id"]]["evidence"],
                             source["evidence"], source["source_id"])


class TestReferentialIntegrity(unittest.TestCase):
    """Every id in the output must resolve in the canonical model."""

    @classmethod
    def setUpClass(cls):
        cls.document = _load(REPO_ROOT / OUTPUT_REL)
        cls.sources = cls.document["sources"]
        cls.organisation_ids = {o["organisation_id"]
                                for o in _load(ORGANISATIONS)["organisations"]}
        cls.venue_ids = {v["venue_id"] for v in _load(VENUES)["venues"]}
        cls.roles = _load(ROLES)["roles"]

    def test_every_organisation_id_resolves(self):
        dangling = sorted({s["organisation_id"] for s in self.sources}
                          - self.organisation_ids)
        self.assertEqual([], dangling,
                         "organisation_id values absent from organisations.json")

    def test_every_primary_venue_id_resolves(self):
        dangling = sorted({s["primary_venue_id"] for s in self.sources}
                          - self.venue_ids)
        self.assertEqual([], dangling,
                         "primary_venue_id values absent from venues.json")

    def test_every_legacy_venue_id_resolves(self):
        legacy = {v["legacy_atlas_id"] for v in _load(VENUES)["venues"]
                  if v.get("legacy_atlas_id")}
        dangling = sorted({s["legacy_venue_id"] for s in self.sources} - legacy)
        self.assertEqual([], dangling, "legacy_venue_id values not in venues.json")

    def test_organisation_really_holds_a_role_at_the_named_venue(self):
        """The link must be the role table's, not a name coincidence. This is
        what makes the anchor organisation-level rather than decorative."""
        pairs = {(r["organisation_id"], r["venue_id"]) for r in self.roles}
        bad = [(s["source_id"], s["organisation_id"], s["primary_venue_id"])
               for s in self.sources
               if (s["organisation_id"], s["primary_venue_id"]) not in pairs]
        self.assertEqual([], bad, "source names an org/venue pair with no role")

    def test_no_source_is_left_without_an_organisation(self):
        """A null organisation_id would be silently unreachable downstream."""
        orphans = [s["source_id"] for s in self.sources if not s["organisation_id"]]
        self.assertEqual([], orphans)


class TestMultiVenueOrganisation(unittest.TestCase):
    """The Divan case, which is the reason the migration exists."""

    @classmethod
    def setUpClass(cls):
        cls.sources = {s["source_id"]: s for s in _load(REPO_ROOT / OUTPUT_REL)["sources"]}
        cls.roles = _load(ROLES)["roles"]

    def test_divan_calendar_is_anchored_to_the_organisation(self):
        self.assertEqual(DIVAN_ORG, self.sources["p2-006"]["organisation_id"])

    def test_divan_organisation_operates_both_buildings(self):
        venues = {r["venue_id"] for r in self.roles
                  if r["organisation_id"] == DIVAN_ORG}
        self.assertEqual({DIVAN_VENUE_8, DIVAN_VENUE_26}, venues)

    def test_primary_venue_is_the_mapped_building_not_the_sibling(self):
        """p2-006's probe was anchored at Nehringstr. 8. The sibling building is
        reachable through the organisation, not through the source's hint —
        which is exactly why the anchor had to move up a level."""
        self.assertEqual(DIVAN_VENUE_8, self.sources["p2-006"]["primary_venue_id"])
        self.assertNotEqual(DIVAN_VENUE_26, self.sources["p2-006"]["primary_venue_id"])

    def test_divan_status_survives_the_migration(self):
        self.assertEqual("qualified_with_filter",
                         self.sources["p2-006"]["source_status"])


class TestDeterministicRegeneration(unittest.TestCase):
    """Regenerating must reproduce the committed bytes exactly.

    Every compile here targets a temporary repository, never REPO_ROOT. A test
    that rewrites a tracked artefact in the working tree is a test that can
    leave the tree dirty on failure — and the CI workflow's final step asserts
    the worktree is clean, so a test which dirties it would fail the build for
    a reason that has nothing to do with the code under test.
    """

    def test_compiling_twice_produces_identical_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _mirror_repo(Path(tmp))
            compile_sources(repo)
            first = (repo / OUTPUT_REL).read_bytes()
            compile_sources(repo)
            second = (repo / OUTPUT_REL).read_bytes()
        self.assertEqual(first, second)

    def test_committed_artefact_equals_freshly_compiled_bytes(self):
        committed = (REPO_ROOT / OUTPUT_REL).read_bytes()
        with tempfile.TemporaryDirectory() as tmp:
            repo = _mirror_repo(Path(tmp))
            compile_sources(repo)
            regenerated = (repo / OUTPUT_REL).read_bytes()
        self.assertEqual(committed, regenerated,
                         "committed event_sources.json drifted from its compiler")

    def test_output_ends_with_a_single_newline(self):
        raw = (REPO_ROOT / OUTPUT_REL).read_bytes()
        self.assertTrue(raw.endswith(b"\n"))
        self.assertFalse(raw.endswith(b"\n\n"))

    def test_output_does_not_depend_on_input_array_order(self):
        """The canonical model's arrays are not ordered contracts. If the output
        changed when venues.json or the role table was reordered, every
        regeneration would produce a spurious diff and the CI byte-check would
        fail for a reason that has nothing to do with the data. Registry order
        is the one deliberate exception: it defines output order, so it is not
        shuffled here."""
        baseline = build_event_sources(
            registry=_load(REPO_ROOT / REGISTRY_REL),
            venues_doc=_load(VENUES),
            roles_doc=_load(ROLES),
            organisations_doc=_load(ORGANISATIONS),
        )

        venues = json.loads(json.dumps(_load(VENUES)))
        roles = json.loads(json.dumps(_load(ROLES)))
        venues["venues"].reverse()
        roles["roles"].reverse()

        shuffled = build_event_sources(
            registry=_load(REPO_ROOT / REGISTRY_REL),
            venues_doc=venues,
            roles_doc=roles,
            organisations_doc=_load(ORGANISATIONS),
        )
        self.assertEqual(
            json.dumps(baseline, indent=2, ensure_ascii=False),
            json.dumps(shuffled, indent=2, ensure_ascii=False),
            "output changed when input arrays were reordered",
        )


class TestCompileInputsUnchanged(unittest.TestCase):
    """The Phase 2 registry is the audited probe record: read, never written."""

    def test_registry_json_and_csv_are_untouched_by_compilation(self):
        json_path = REPO_ROOT / REGISTRY_REL
        csv_path = REPO_ROOT / "docs" / "phase2" / "PHASE2_SOURCE_REGISTRY.csv"
        before = (json_path.read_bytes(), csv_path.read_bytes())
        with tempfile.TemporaryDirectory() as tmp:
            compile_sources(_mirror_repo(Path(tmp)))
        after = (json_path.read_bytes(), csv_path.read_bytes())
        self.assertEqual(before, after)

    def test_registry_still_anchors_sources_to_venues(self):
        """Backward compatibility: the old shape must remain readable by the
        code and documents that still expect it."""
        registry = _load(REPO_ROOT / REGISTRY_REL)
        self.assertTrue(registry)
        for record in registry:
            self.assertIn("venue_id", record)
            self.assertNotIn("organisation_id", record)


class TestGuardsFire(unittest.TestCase):
    """Each rejection path is driven, so a broken guard cannot pass silently."""

    def setUp(self):
        self.registry = _load(REPO_ROOT / REGISTRY_REL)
        self.venues = _load(VENUES)
        self.roles = _load(ROLES)
        self.organisations = _load(ORGANISATIONS)

    def _build(self, registry=None, venues=None, roles=None, organisations=None):
        return build_event_sources(
            registry=self.registry if registry is None else registry,
            venues_doc=self.venues if venues is None else venues,
            roles_doc=self.roles if roles is None else roles,
            organisations_doc=self.organisations if organisations is None else organisations,
        )

    def test_baseline_build_succeeds(self):
        """Without this, every rejection test below could pass because the
        builder rejects everything."""
        document = self._build()
        self.assertEqual(len(self.registry), document["count"])

    def test_unknown_legacy_venue_is_rejected(self):
        registry = [dict(self.registry[0], venue_id="no-such-legacy-venue")]
        with self.assertRaises(SourceRegistryError) as ctx:
            self._build(registry=registry)
        self.assertIn("no canonical", str(ctx.exception))

    def test_venue_without_a_role_is_rejected(self):
        roles = {"schema_version": self.roles["schema_version"], "count": 0, "roles": []}
        with self.assertRaises(SourceRegistryError) as ctx:
            self._build(roles=roles)
        self.assertIn("no organisation_venue_role", str(ctx.exception))

    def test_venue_claimed_by_two_organisations_is_rejected(self):
        """N organisations at one venue is legal in the model, so the compiler
        must refuse to guess which one publishes the feed."""
        roles = json.loads(json.dumps(self.roles))
        roles["roles"].append({
            "role_id": "ovr_test_second_tenant",
            "organisation_id": "org_silent-green-kulturquartier-gmbh",
            "venue_id": DIVAN_VENUE_8,
            "role_type": "resident_tenant",
            "is_primary_headquarters": False,
            "valid_from": None,
            "valid_until": None,
            "verification_status": "provisional",
            "evidence_description": "synthetic, for the ambiguity guard",
        })
        roles["count"] = len(roles["roles"])
        # Reversed deliberately: the synthetic tenant is inserted first, so a
        # message that simply echoed insertion order would name it first. The
        # assertion below is therefore sensitive to the sort, not to luck.
        roles["roles"].reverse()
        with self.assertRaises(SourceRegistryError) as ctx:
            self._build(roles=roles)
        message = str(ctx.exception)
        self.assertIn("claimed by", message)
        self.assertLess(message.index(DIVAN_ORG),
                        message.index("org_silent-green-kulturquartier-gmbh"),
                        "claimants are reported in insertion order, not sorted order")

    def test_role_naming_an_unknown_organisation_is_rejected(self):
        roles = json.loads(json.dumps(self.roles))
        for role in roles["roles"]:
            if role["venue_id"] == DIVAN_VENUE_8:
                role["organisation_id"] = "org_does-not-exist"
        with self.assertRaises(SourceRegistryError) as ctx:
            self._build(roles=roles)
        self.assertIn("absent from organisations.json", str(ctx.exception))

    def test_all_problems_are_reported_together(self):
        """One pass should tell a maintainer everything that is wrong, not the
        first thing."""
        registry = [
            dict(self.registry[0], venue_id="no-such-legacy-venue"),
            dict(self.registry[1], venue_id="also-missing"),
        ]
        with self.assertRaises(SourceRegistryError) as ctx:
            self._build(registry=registry)
        message = str(ctx.exception)
        self.assertIn(self.registry[0]["source_id"], message)
        self.assertIn(self.registry[1]["source_id"], message)


class TestCompilerWritesWhereItSays(unittest.TestCase):
    def test_compile_returns_the_canonical_output_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _mirror_repo(Path(tmp))
            path = compile_sources(repo)
            self.assertEqual((repo / OUTPUT_REL).resolve(), Path(path).resolve())
            self.assertTrue(Path(path).exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
