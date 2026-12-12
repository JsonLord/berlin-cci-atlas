"""Tests for the Phase 5 automated event ingestion runner (`kiez_atlas.ingest`).

Run from the repository root with:

    PYTHONPATH=./pipelines/src python -m pytest pipelines/tests -v

What is pinned here, and why:

  * OFFLINE mode across all three qualified sources (p2-006 Divan, p2-020
    Lettrétage, p2-004 base44) reproduces the audited counts exactly. The
    offline run is a pure function of the committed fixtures, so a regression
    in any extractor or in the shared attribution gate shows up as a count
    change, not as a silent drift.
  * ATTRIBUTION filtering: the two-factor gate must keep every sibling-building
    and off-site event out of the published set. The Lettrétage K26 off-site
    events are the sharpest case — the Webflow template hard-codes
    Veteranenstr. 21 in streetAddress, so a naive parser would publish them at
    the wrong marker. The test asserts they are quarantined, not published.
  * HTTP error isolation: in live mode one source that 404s, times out, or
    returns a malformed payload must record an `error` for that source and let
    the other two complete. The weekly sync exists to keep the *other* sources
    fresh, so a single dead site must never abort the run.
  * SCHEMA validity of the produced events, including the required
    `venue_scope` (PR #7) and referential integrity against the published
    venue id space.

The tests never touch the network: offline mode reads the frozen fixtures, and
live mode is exercised with an injected `fetch` that serves those same fixture
bytes (or raises, to simulate a failure).
"""

from __future__ import annotations

import json
import re
import shutil
import gzip
import unittest
from pathlib import Path

import jsonschema

from kiez_atlas import ingest

REPO = Path(__file__).resolve().parents[2]


def _build_minimal_mirror(tmp: Path) -> Path:
    """Copy only the files `run_ingest` reads into a fresh temp repo.

    The runner needs the canonical source registry, the public/canonical venue
    products (for referential checks), the event schema, and the three frozen
    fixtures. It does not need the 80 MB of inherited site data, so a minimal
    mirror keeps the test suite fast. `data/public/events.json` is deliberately
    included in its *committed* state so the dry-run test can prove the runner
    left it byte-for-byte untouched.
    """
    def cp(rel: str) -> None:
        src = REPO / rel
        dst = tmp / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    for rel in (
        "data/canonical/event_sources.json",
        "data/canonical/venues.json",
        "data/public/venues.json",
        "data/public/events.json",
        "docs/feasibility/artifacts/event.schema.json",
        "docs/phase2/divan/fixtures/divan_kalender_snapshot.html.gz",
        "docs/phase2/divan/fixtures/divan_kalender_snapshot.html.sha256",
        "docs/phase2/pilot/fixtures/base44_event_api_p2_004.json.gz",
        "docs/phase2/pilot/fixtures/base44_event_api_p2_004.json.sha256",
        "docs/phase5/brotfabrik/fixtures/tribe_events_p2_018.json.gz",
        "docs/phase5/brotfabrik/fixtures/tribe_events_p2_018.json.sha256",
    ):
        cp(rel)
    # The Lettrétage and Kiez-Treff West fixtures are directories with manifests.
    shutil.copytree(REPO / "docs/phase5/lettretage/fixtures",
                    tmp / "docs/phase5/lettretage/fixtures")
    shutil.copytree(REPO / "docs/phase5/kieztreff_west/fixtures",
                    tmp / "docs/phase5/kieztreff_west/fixtures")
    return tmp


def _fake_live_fetcher() -> "callable":
    """A `fetch` that serves the frozen fixture bytes for every live URL.

    This lets the *live* code path (URL discovery, query building, multi-page
    Tribe REST pagination, r34ics AJAX param extraction, listing crawl) run
    end-to-end without a network: each source's live endpoint is answered with
    the same bytes its offline fixture holds, so a live run must produce
    exactly the offline counts.
    """
    manifest = json.loads(
        (REPO / "docs/phase5/lettretage/fixtures/MANIFEST.json").read_text(encoding="utf-8")
    )
    lettretage = {
        p["url"]: gzip.decompress(
            (REPO / "docs/phase5/lettretage/fixtures" / p["file"]).read_bytes())
        for p in manifest["pages"]
    }
    divan = gzip.decompress(
        (REPO / "docs/phase2/divan/fixtures/divan_kalender_snapshot.html.gz").read_bytes())
    base44 = gzip.decompress(
        (REPO / "docs/phase2/pilot/fixtures/base44_event_api_p2_004.json.gz").read_bytes())
    brotfabrik_all = json.loads(gzip.decompress(
        (REPO / "docs/phase5/brotfabrik/fixtures/tribe_events_p2_018.json.gz").read_bytes()
    ).decode("utf-8"))

    ktw_manifest = json.loads(
        (REPO / "docs/phase5/kieztreff_west/fixtures/MANIFEST.json").read_text(encoding="utf-8")
    )
    ktw_pages: dict[str, bytes] = {}
    ktw_ajax_by_args: dict[str, bytes] = {}
    for cal in ktw_manifest["calendars"]:
        page_bytes = gzip.decompress(
            (REPO / "docs/phase5/kieztreff_west/fixtures" / cal["page_file"]).read_bytes()
        )
        cal_bytes = gzip.decompress(
            (REPO / "docs/phase5/kieztreff_west/fixtures" / cal["file"]).read_bytes()
        )
        ktw_pages[cal["page_url"]] = page_bytes
        _, _, data_args = ingest.extract_r34ics_ajax_params(
            page_bytes.decode("utf-8", "replace"), cal["ajax_url"]
        )
        ktw_ajax_by_args[data_args] = cal_bytes

    def fetch(url: str) -> bytes:
        if url in lettretage:
            return lettretage[url]
        if "divan" in url:
            return divan
        if "base44" in url or "entities/Event" in url:
            return base44
        if "brotfabrik-berlin.de/wp-json/tribe/events/v1/events" in url:
            m_page = re.search(r"[?&]page=(\d+)", url)
            page = int(m_page.group(1)) if m_page else 1
            per_page = 50
            total_pages = (len(brotfabrik_all) + per_page - 1) // per_page
            chunk = brotfabrik_all[(page - 1) * per_page : page * per_page]
            return json.dumps({
                "events": chunk,
                "total": len(brotfabrik_all),
                "total_pages": total_pages,
            }).encode("utf-8")
        if url in ktw_pages:
            return ktw_pages[url]
        if "kieztreff-west.de/wp-admin/admin-ajax.php" in url:
            m_args = re.search(r"[?&]args=([a-f0-9]+)", url)
            if m_args and m_args.group(1) in ktw_ajax_by_args:
                return ktw_ajax_by_args[m_args.group(1)]
        raise AssertionError(f"unexpected live URL in test: {url}")

    return fetch


class TestOfflineMode(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import tempfile
        cls._tmp = tempfile.TemporaryDirectory()
        cls.repo = _build_minimal_mirror(Path(cls._tmp.name))
        cls.result = ingest.run_ingest(cls.repo, mode="offline", observed_at="2026-12-03T12:00:00+01:00")
        cls.report = cls.result.report

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_all_qualified_sources_present_and_ok(self):
        self.assertEqual(set(self.report["sources"]), set(ingest.QUALIFIED_SOURCE_IDS))
        for sid, s in self.report["sources"].items():
            self.assertEqual("ok", s["status"], f"{sid} not ok: {s['error']}")

    def test_report_has_required_per_source_counts(self):
        for s in self.report["sources"].values():
            for key in ("fetched", "publishable", "sibling_site", "ambiguous", "errors"):
                self.assertIn(key, s)

    def test_divan_counts_match_the_audit(self):
        s = self.report["sources"]["p2-006"]
        self.assertEqual(221, s["fetched"])
        self.assertEqual(175, s["publishable"])
        self.assertEqual(36, s["sibling_site"])
        self.assertEqual(10, s["ambiguous"])
        self.assertEqual(0, s["errors"])

    def test_lettretage_counts_match_the_audit(self):
        s = self.report["sources"]["p2-020"]
        self.assertEqual(25, s["fetched"])
        self.assertEqual(21, s["publishable"])
        self.assertEqual(4, s["ambiguous"])
        self.assertEqual(0, s["errors"])

    def test_base44_counts_match_the_pilot(self):
        s = self.report["sources"]["p2-004"]
        self.assertEqual(184, s["fetched"])
        self.assertEqual(24, s["publishable"])
        self.assertEqual(159, s["sibling_site"])
        self.assertEqual(1, s["ambiguous"])
        self.assertEqual(0, s["errors"])

    def test_brotfabrik_counts_match_the_audit(self):
        s = self.report["sources"]["p2-018"]
        self.assertEqual(140, s["fetched"])
        self.assertEqual(137, s["publishable"])
        self.assertEqual(0, s["sibling_site"])
        self.assertEqual(3, s["ambiguous"])
        self.assertEqual(0, s["errors"])

    def test_kieztreff_west_counts_match_the_audit(self):
        s = self.report["sources"]["p2-001"]
        self.assertEqual(79, s["fetched"])
        self.assertEqual(1, s["publishable"])
        self.assertEqual(0, s["sibling_site"])
        self.assertEqual(78, s["ambiguous"])
        self.assertEqual(0, s["errors"])

    def test_totals(self):
        t = self.report["totals"]
        self.assertEqual(649, t["fetched"])
        self.assertEqual(358, t["publishable"])
        self.assertEqual(195, t["sibling_site"])
        self.assertEqual(96, t["ambiguous"])
        self.assertEqual(0, t["errors"])
        # 358 mapped-venue + 36 canonical Divan-sibling = 394 published.
        self.assertEqual(394, t["published"])

    def test_dry_run_leaves_events_json_untouched(self):
        committed = (self.repo / "data/public/events.json").read_bytes()
        ingest.run_ingest(self.repo, mode="offline",
                          observed_at="2026-12-03T12:00:00+01:00")
        self.assertEqual(committed, (self.repo / "data/public/events.json").read_bytes())


class TestAttributionFiltering(unittest.TestCase):
    """The two-factor gate must keep sibling-building and off-site events out
    of the published set. These tests target the *produced* event list."""

    @classmethod
    def setUpClass(cls):
        import tempfile
        cls._tmp = tempfile.TemporaryDirectory()
        cls.repo = _build_minimal_mirror(Path(cls._tmp.name))
        cls.result = ingest.run_ingest(cls.repo, mode="offline",
                                       observed_at="2026-12-03T12:00:00+01:00")
        cls.events = cls.result.events

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_no_lettretage_event_is_published_at_the_wrong_marker(self):
        """The K26 off-site events must not be published at the Lettrétage pin.

        The Webflow template hard-codes Veteranenstr. 21 in streetAddress, so a
        parser that trusts streetAddress alone would publish all 25. The gate
        must quarantine the 4 K26 events (their location.name names K26 /
        Kolonnenstr. 26) and publish only the 21 on-site ones.
        """
        manifest = json.loads(
            (REPO / "docs/phase5/lettretage/fixtures/MANIFEST.json").read_text(encoding="utf-8")
        )
        pages = {p["url"]: (REPO / "docs/phase5/lettretage/fixtures" / p["file"])
                 for p in manifest["pages"]}
        listing = pages[manifest["listing_url"]].read_bytes()
        listing_html = gzip.decompress(listing).decode("utf-8")
        k26_titles = set()
        for slug in ingest.extract_lettretage_listing(listing_html):
            url = f"https://www.lettretage.de{slug}"
            rec = ingest.extract_lettretage_detail(
                gzip.decompress(pages[url].read_bytes()).decode("utf-8"), slug)
            name = rec.get("location_name") or ""
            if "K26" in name or "Kolonnen" in name:
                k26_titles.add(rec["title"])
        self.assertEqual(4, len(k26_titles), "fixture should carry 4 K26 off-site events")

        published_lettretage_titles = {
            e["title"] for e in self.events if e["venue_id"] == "lettretage"
        }
        self.assertEqual(21, len(published_lettretage_titles))
        leaked = k26_titles & published_lettretage_titles
        self.assertEqual(set(), leaked, f"off-site K26 events published: {leaked}")

    def test_divan_sibling_building_is_canonical_not_public(self):
        """The 36 Nehringstr. 26 events publish under venue_scope 'canonical'."""
        sib = [e for e in self.events if e["venue_id"] == "ven_divan_nehring_26"]
        self.assertEqual(36, len(sib))
        self.assertTrue(all(e["venue_scope"] == "canonical" for e in sib))

    def test_base44_sibling_facilities_are_not_published(self):
        """Only the 24 Gutshaus events publish; the 159 sibling facilities do not."""
        gutshaus = [e for e in self.events if e["venue_id"] == "gutshaus-lichterfelde"]
        self.assertEqual(24, len(gutshaus))
        self.assertTrue(all(e["venue_scope"] == "public" for e in gutshaus))

    def test_brotfabrik_missing_venue_events_are_quarantined(self):
        """Only the 137 stage-and-address-verified Brotfabrik events publish; the 3 venue=[] records do not."""
        bf = [e for e in self.events if e["venue_id"] == "brotfabrik"]
        self.assertEqual(137, len(bf))
        self.assertTrue(all(e["venue_scope"] == "public" for e in bf))
        bf_titles = {e["title"] for e in bf}
        self.assertNotIn("Inklusiver Musikalischer Salon", bf_titles)
        self.assertNotIn("Aktzeichnen", bf_titles)

    def test_kieztreff_west_bare_venue_names_are_quarantined(self):
        """Only the 1 record with explicit Ahrensfelder Chaussee 148 address publishes."""
        ktw = [e for e in self.events if e["venue_id"] == "begegnungsstatte-kiez-treff-west"]
        self.assertEqual(1, len(ktw))
        self.assertEqual("Eisbeinessen", ktw[0]["title"])
        self.assertEqual("public", ktw[0]["venue_scope"])


class TestHttpErrorIsolation(unittest.TestCase):
    """One failing source must not abort the run; the others still complete."""

    @classmethod
    def setUpClass(cls):
        import tempfile
        cls._tmp = tempfile.TemporaryDirectory()
        cls.repo = _build_minimal_mirror(Path(cls._tmp.name))

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_one_dead_source_is_isolated(self):
        base = _fake_live_fetcher()
        divan_url = "https://nachbarschaftszentrum-divan.de/kalender/"

        def flaky(url: str) -> bytes:
            if "divan" in url:
                raise OSError("simulated 503 from the Divan calendar")
            return base(url)

        result = ingest.run_ingest(self.repo, mode="live",
                                   observed_at="2026-12-03T12:00:00+01:00", fetch=flaky)
        rep = result.report
        # The failing source is isolated...
        self.assertEqual("error", rep["sources"]["p2-006"]["status"])
        self.assertIn("simulated 503", rep["sources"]["p2-006"]["error"])
        # ...and the other two still run to completion with their full counts.
        self.assertEqual("ok", rep["sources"]["p2-020"]["status"])
        self.assertEqual("ok", rep["sources"]["p2-004"]["status"])
        self.assertEqual(21, rep["sources"]["p2-020"]["publishable"])
        self.assertEqual(24, rep["sources"]["p2-004"]["publishable"])
        # The run did not raise, and the surviving events are still valid.
        self.assertGreater(len(result.events), 0)

    def test_malformed_payload_is_isolated(self):
        base = _fake_live_fetcher()

        def corrupt(url: str) -> bytes:
            if "base44" in url or "entities/Event" in url:
                return b"<html>502 Bad Gateway</html>"  # not JSON
            return base(url)

        result = ingest.run_ingest(self.repo, mode="live",
                                   observed_at="2026-12-03T12:00:00+01:00", fetch=corrupt)
        self.assertEqual("error", result.report["sources"]["p2-004"]["status"])
        self.assertEqual("ok", result.report["sources"]["p2-006"]["status"])
        self.assertEqual("ok", result.report["sources"]["p2-020"]["status"])

    def test_lettretage_single_bad_page_is_isolated(self):
        """One 404 detail page is a per-record error, not a source failure."""
        base = _fake_live_fetcher()
        bad = "https://www.lettretage.de/programm/alias-alice"

        def flaky_page(url: str) -> bytes:
            if url == bad:
                raise OSError("simulated 404 on one detail page")
            return base(url)

        result = ingest.run_ingest(self.repo, mode="live",
                                   observed_at="2026-12-03T12:00:00+01:00", fetch=flaky_page)
        s = result.report["sources"]["p2-020"]
        # The source still completes; the one bad page is a recorded error and
        # its event is simply absent (25 fetched -> 24, 21 -> 20 publishable).
        self.assertEqual("ok", s["status"])
        self.assertEqual(1, s["errors"])
        self.assertEqual(24, s["fetched"])
        self.assertEqual(20, s["publishable"])


class TestLiveModeMatchesOffline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import tempfile
        cls._tmp = tempfile.TemporaryDirectory()
        cls.repo = _build_minimal_mirror(Path(cls._tmp.name))
        cls.live = ingest.run_ingest(cls.repo, mode="live",
                                     observed_at="2026-12-03T12:00:00+01:00",
                                     fetch=_fake_live_fetcher())

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_live_counts_equal_offline_counts(self):
        rep = self.live.report
        self.assertEqual(175, rep["sources"]["p2-006"]["publishable"])
        self.assertEqual(21, rep["sources"]["p2-020"]["publishable"])
        self.assertEqual(24, rep["sources"]["p2-004"]["publishable"])
        self.assertEqual(137, rep["sources"]["p2-018"]["publishable"])
        self.assertEqual(1, rep["sources"]["p2-001"]["publishable"])
        self.assertEqual(394, rep["totals"]["published"])


class TestSchemaValidity(unittest.TestCase):
    """Every produced event must satisfy the public event schema, including the
    required venue_scope (PR #7), and reference a resolvable venue."""

    @classmethod
    def setUpClass(cls):
        import tempfile
        cls._tmp = tempfile.TemporaryDirectory()
        cls.repo = _build_minimal_mirror(Path(cls._tmp.name))
        cls.result = ingest.run_ingest(cls.repo, mode="offline",
                                       observed_at="2026-12-03T12:00:00+01:00")
        cls.events = cls.result.events
        cls.schema = json.loads(
            (cls.repo / "docs/feasibility/artifacts/event.schema.json").read_text(encoding="utf-8"))
        cls.validator = jsonschema.Draft202012Validator(cls.schema)
        cls.public_ids = {v["venue_id"] for v in
                          json.loads((cls.repo / "data/public/venues.json").read_text())["venues"]}
        cls.canonical_ids = {v["venue_id"] for v in
                             json.loads((cls.repo / "data/canonical/venues.json").read_text())["venues"]}

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_every_event_validates_against_the_schema(self):
        errors = [err.message for ev in self.events for err in self.validator.iter_errors(ev)]
        self.assertEqual([], errors, f"schema errors: {errors[:3]}")

    def test_venue_scope_is_present_and_matches_the_id_space(self):
        for e in self.events:
            self.assertIn("venue_scope", e, e["event_id"])
            expected = "public" if e["venue_id"] in self.public_ids else "canonical"
            self.assertEqual(expected, e["venue_scope"], e["event_id"])
            # Every venue_id must resolve in one of the two id spaces.
            self.assertTrue(e["venue_id"] in self.public_ids
                            or e["venue_id"] in self.canonical_ids, e["event_id"])

    def test_event_ids_are_stable_and_well_formed(self):
        for e in self.events:
            self.assertRegex(e["event_id"], r"^evt_[a-z0-9]{16}$")
        # The id is a pure function of (venue_id, start_datetime, title). The
        # Divan source legitimately lists one record twice (221 records, 220
        # distinct tuples), so the published set carries one duplicate id — and
        # the committed events.json does too. The invariant is therefore not
        # global uniqueness, but that an id never maps to two *different*
        # occurrences: two events sharing an id must share venue, start and title.
        by_id: dict[str, tuple] = {}
        for e in self.events:
            key = (e["venue_id"], e["start_datetime"], e["title"])
            if e["event_id"] in by_id:
                self.assertEqual(by_id[e["event_id"]], key,
                                 f"event_id {e['event_id']} maps to two occurrences")
            by_id[e["event_id"]] = key

    def test_timezone_is_europe_berlin(self):
        self.assertTrue(all(e["timezone"] == "Europe/Berlin" for e in self.events))


class TestWritePublic(unittest.TestCase):
    """--write-public recompiles data/public/events.json and the result must be
    schema- and referentially valid (this is what the weekly sync commits)."""

    @classmethod
    def setUpClass(cls):
        import tempfile
        cls._tmp = tempfile.TemporaryDirectory()
        cls.repo = _build_minimal_mirror(Path(cls._tmp.name))
        cls.result = ingest.run_ingest(cls.repo, mode="offline", write_public=True,
                                       observed_at="2026-12-03T12:00:00+01:00")
        cls.written = json.loads(
            (cls.repo / "data/public/events.json").read_text(encoding="utf-8"))

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_written_count_matches_published_total(self):
        self.assertEqual(394, self.written["count"])
        self.assertEqual(394, len(self.written["events"]))
        self.assertEqual(self.result.report["totals"]["published"], self.written["count"])

    def test_written_events_validate_against_the_schema(self):
        schema = json.loads(
            (self.repo / "docs/feasibility/artifacts/event.schema.json").read_text(encoding="utf-8"))
        validator = jsonschema.Draft202012Validator(schema)
        errors = [err.message for ev in self.written["events"] for err in validator.iter_errors(ev)]
        self.assertEqual([], errors, f"schema errors: {errors[:3]}")

    def test_written_referential_integrity(self):
        public_ids = {v["venue_id"] for v in
                      json.loads((self.repo / "data/public/venues.json").read_text())["venues"]}
        dangling = {e["venue_id"] for e in self.written["events"]} - public_ids
        # The only allowed dangling ref is the declared second Divan building.
        self.assertEqual({"ven_divan_nehring_26"}, dangling)
        # The declared exception must still be in use (36 events).
        self.assertEqual(36, sum(1 for e in self.written["events"]
                                 if e["venue_id"] == "ven_divan_nehring_26"))


if __name__ == "__main__":
    unittest.main()
