"""Phase 5 — automated event ingestion runner for the three qualified sources.

WHY THIS MODULE EXISTS
----------------------
Phase 2 proved, one source at a time, that the three currently *qualified*
sources (p2-006 Divan SimCal microdata, p2-020 Lettrétage JSON-LD, p2-004
Gutshaus Lichterfelde / STZ Steglitz base44 Event API) are extractable and
that none of them is *raw-publishable*: every one of them mixes events from the
mapped building with events from sibling buildings or off-site partners, and
publishing the whole feed would place events at a marker they do not belong to.
The Divan audit, the base44 pilot and the Lettrétage pilot each derived that
verdict by hand. This module turns the verdict into a repeatable run:

  * it fetches (or, in offline mode, reads the frozen fixtures for) the three
    sources,
  * it applies the *shared* two-factor venue-attribution gate
    (`kiez_atlas.attribution` / `kiez_atlas.tribe_pilot`) to every record, and
  * it emits a structured per-source report (fetched / publishable /
    sibling_site / ambiguous / errors) and, only when asked, recompiles
    `data/public/events.json`.

TWO MODES
---------
--mode offline (default, reproducible)
    Every source reads its frozen fixture from disk. No network, no timer, no
    third-party site is touched. This is what the test suite and the per-change
    CI gate run, so a run's output is a pure function of the committed fixtures
    and can be diffed.

--mode live
    Each source fetches its `event_listing_url` from
    `data/canonical/event_sources.json` with a polite User-Agent, a timeout, and
    *per-source failure isolation*: one site that 404s, times out, or returns a
    malformed payload records an `error` for that source and the run continues
    with the others. A single failing site must never abort the run, because the
    weekly sync exists to keep the *other* sources fresh.

THE TWO-FACTOR GATE
-------------------
No adapter re-implements venue matching. Each source's records are classified by
the shared `kiez_atlas.attribution.classify_location` (Divan, Lettrétage) or the
`kiez_atlas.tribe_pilot` two-factor gate (base44: facility_name AND address). A
record is *publishable* only when the gate says the event is at the mapped
building. Everything else lands in `sibling_site`, `ambiguous`, or `error`, and
is reported but never published. This is the same gate the audits used, so the
offline run reproduces their counts: 175/36/10 (Divan), 24/159/1 (base44), and
Lettrétage's 86.7% on-site share.

--write-public
--------------
By default the run is a *dry run*: it computes the report and the publishable
events but writes nothing, so CI tests never dirty the worktree. With
`--write-public` it recompiles `data/public/events.json` from the publishable
records of all three sources. The recompile is the *only* write path, and it is
opt-in precisely so the default run — and the test suite — leave the tree clean.

Run (offline, dry):   python -m kiez_atlas.ingest --repo .
Run (offline, write): python -m kiez_atlas.ingest --repo . --write-public
Run (live, write):    python -m kiez_atlas.ingest --repo . --mode live --write-public
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import html as html_mod
import json
import re
import sys
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from kiez_atlas.attribution import OtherVenue, VenueAddress, classify_location
from kiez_atlas import tribe_pilot
from kiez_atlas import divan_fixture

BERLIN_TZ = ZoneInfo("Europe/Berlin")

# Polite client identity, carried on every live request. The contact URL is the
# repo, so a site operator can find out who is fetching and why.
USER_AGENT = "kiez-atlas-ingest/0.1 (+https://github.com/JsonLord/berlin-cci-atlas)"

# Per-request timeout. A source that is slow is treated as a failure and
# isolated, not a reason to hang the whole run.
REQUEST_TIMEOUT = 30

# The three sources this runner covers. They are the only ones whose
# `source_status` is a `qualified*` value in data/canonical/event_sources.json.
# The runner *reads* that file to discover the live URLs; it never hard-codes a
# third-party endpoint here, so a URL change in the registry is picked up
# without a code change.
QUALIFIED_SOURCE_IDS: tuple[str, ...] = ("p2-006", "p2-020", "p2-004")

# The canonical venue each source's mapped building resolves to. These are the
# `primary_venue_id` values in event_sources.json; the runner cross-checks them
# against that file rather than trusting this table alone.
SOURCE_PRIMARY_VENUE: dict[str, str] = {
    "p2-006": "ven_interkulturelles-stadtteilzentrum-divan",
    "p2-020": "ven_lettretage",
    "p2-004": "ven_gutshaus-lichterfelde",
}

# Where each source's frozen offline fixture lives. The Divan and base44
# fixtures are the audited Phase 2 fixtures (reused, not copied, so the runner
# and the audit agree byte-for-byte). The Lettrétage fixture is the Phase 5
# frozen capture: a listing page plus every detail page it links to.
DIVAN_FIXTURE = Path("docs/phase2/divan/fixtures/divan_kalender_snapshot.html.gz")
DIVAN_SHA = Path("docs/phase2/divan/fixtures/divan_kalender_snapshot.html.sha256")
BASE44_FIXTURE = Path("docs/phase2/pilot/fixtures/base44_event_api_p2_004.json.gz")
BASE44_SHA = Path("docs/phase2/pilot/fixtures/base44_event_api_p2_004.json.sha256")
LETTRETAGE_DIR = Path("docs/phase5/lettretage/fixtures")
LETTRETAGE_MANIFEST = Path("docs/phase5/lettretage/fixtures/MANIFEST.json")

# The two Divan buildings. The mapped building (Nehringstr. 8) is the Atlas
# marker; the sibling (Nehringstr. 26) is a real, canonical venue whose events
# are published under `venue_scope: "canonical"` (see validate.py's declared
# exception). Both addresses feed classify_location's multi-venue guard.
DIVAN_VENUE = "Nehringstr. 8"
DIVAN_VENUE_POSTCODE = "14059"
DIVAN_SIBLING = "Nehringstr. 26"
DIVAN_SIBLING_POSTCODE = "14059"

# Lettrétage's mapped venue and the one off-site partner space the pilot found
# (K26 – Raum für Ideen, Kolonnenstr. 26). The Webflow template bug hard-codes
# Veteranenstr. 21 in streetAddress, so the *name* is what carries the off-site
# signal; feeding name + streetAddress to classify_location trips the
# multi-venue guard and quarantines those events instead of misattributing them.
LETTRETAGE_VENUE = "Veteranenstr. 21"
LETTRETAGE_VENUE_POSTCODE = "10119"
LETTRETAGE_K26 = "Kolonnenstr. 26"
LETTRETAGE_K26_POSTCODE = "10829"

EVENT_SCHEMA_REL = Path("docs/feasibility/artifacts/event.schema.json")
PUBLIC_EVENTS_REL = Path("data/public/events.json")


# ---------------------------------------------------------------------------
# small shared helpers
# ---------------------------------------------------------------------------

def _event_id(venue_id: str, start: str, title: str) -> str:
    """Deterministic 16-hex id satisfying ^evt_[a-z0-9]{16}$ (compile_events)."""
    raw = f"{venue_id}|{start}|{title}".encode("utf-8")
    return f"evt_{hashlib.sha256(raw).hexdigest()[:16]}"


def _infer_category(title: str, default: str = "neighbourhood_gathering") -> str:
    """Conservative category inference (mirrors compile_events._infer_category)."""
    t = title.lower()
    if any(w in t for w in ["lesung", "buch", "poesie", "poetry", "show", "konzert", "autor", "verlag"]):
        return "arts_culture"
    if any(w in t for w in ["yoga", "sport", "bewegung", "tanzen", "gymnastik", "qigong", "taiji"]):
        return "sport_outdoor"
    if any(w in t for w in ["frühstück", "essen", "kochen", "cafe", "café", "mittag", "essen"]):
        return "community_meal"
    if any(w in t for w in ["sprache", "deutsch", "arabisch", "türkisch", "englisch"]):
        return "language_exchange"
    if any(w in t for w in ["workshop", "kurs", "lernen", "seminar", "kurs"]):
        return "participatory_workshop"
    if any(w in t for w in ["beratung", "sprechstunde", "hilfe", "eltern"]):
        return "civic_participation"
    return default


def _utc_to_berlin(iso: str) -> str:
    """Convert an ISO-8601 timestamp (with Z or an offset) to Europe/Berlin."""
    s = iso.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=BERLIN_TZ)
    return dt.astimezone(BERLIN_TZ).isoformat()


def _base44_time(value: str | None) -> str | None:
    """Normalise a base44 `start_time`/`end_time` to HH:MM.

    The live table is human-maintained, so the field is not strictly typed.
    The frozen fixture contains "15:00", "18:30 " (trailing space), "15"
    (hour only) and "15 Uhr" (German prose). All four are parseable; a value
    that is not is returned as None so the *record* is isolated, not the
    whole source — one bad time must not abort the run.
    """
    if not value:
        return None
    t = str(value).strip().lower().replace("uhr", "").strip()
    m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?", t)
    if not m:
        return None
    hour, minute = int(m.group(1)), m.group(2)
    if hour > 23 or (minute is not None and int(minute) > 59):
        return None
    return f"{hour:02d}:{minute or '00'}"


def _local_berlin(date: str, hhmm: str) -> str:
    """A base44 date + local time as an ISO-8601 Europe/Berlin timestamp.

    The base44 table stores the date and the (local) time separately, with no
    timezone. The site is a Berlin venue, so the time is Berlin local time and
    must be *attached* to Europe/Berlin, not converted from UTC — tagging it
    +01:00 would shift every summer event by an hour under DST.
    """
    y, mo, d = (int(x) for x in date.split("-")[:3])
    h, mi = (int(x) for x in hhmm.split(":"))
    return datetime(y, mo, d, h, mi, tzinfo=BERLIN_TZ).isoformat()


def _clean_html(text: str | None, limit: int = 4000) -> str | None:
    """Strip markup, decode entities, collapse whitespace, cap length."""
    if not text:
        return None
    t = re.sub(r"<[^>]+>", " ", text)
    t = re.sub(r"\s+", " ", html_mod.unescape(t)).strip()
    return t[:limit] or None


def _http_get(url: str, timeout: int = REQUEST_TIMEOUT) -> bytes:
    """A single polite GET with the shared User-Agent. Raises on any failure."""
    req = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


# ---------------------------------------------------------------------------
# per-source record extraction
#
# Each extractor takes raw bytes (already fetched or read from a fixture) and
# returns a list of *normalised* event dicts with the fields the gate and the
# publisher need: title, start, end, location text, and any source-specific
# attribution factor. Extraction is pure; attribution is applied separately.
# ---------------------------------------------------------------------------

def extract_divan(html: str) -> list[dict]:
    """Divan SimCal microdata -> normalised records.

    Reuses the audited extraction rules from `divan_fixture.extract_records` so
    the runner and the audit cannot drift apart.
    """
    out = []
    for r in divan_fixture.extract_records(html):
        out.append({
            "title": r["title"],
            "start": r["start"],
            "end": r["end"],
            "location": r["location"],
        })
    return out


def extract_base44(raw: bytes) -> list[dict]:
    """base44 Event API JSON -> normalised records (keeps the facility factor)."""
    records = json.loads(raw.decode("utf-8"))
    if not isinstance(records, list):
        raise ValueError("base44 payload is not a JSON array of event records")
    out = []
    for r in records:
        out.append({
            "id": r.get("id"),
            "title": (r.get("title") or "").strip(),
            "event_date": r.get("event_date"),
            "start_time": r.get("start_time"),
            "end_time": r.get("end_time"),
            "facility_name": r.get("facility_name"),
            "address": r.get("address"),
            "category": r.get("category"),
            "recurrence": r.get("recurrence"),
            "organizer": r.get("organizer"),
            "price": r.get("price"),
            "description": r.get("description"),
        })
    return out


_LD_JSON = re.compile(r'<script[^>]*ld\+json[^>]*>(.*?)</script>', re.S)


def extract_jsonld_event(html: str) -> dict | None:
    """Pull the first schema.org/Event JSON-LD object from a detail page."""
    for block in _LD_JSON.findall(html):
        try:
            data = json.loads(block)
        except (json.JSONDecodeError, ValueError):
            continue
        items = data if isinstance(data, list) else [data]
        for it in items:
            if isinstance(it, dict) and it.get("@type") == "Event":
                return it
    return None


def extract_lettretage_listing(html: str) -> list[str]:
    """The /programm/ listing -> the ordered, de-duplicated detail slugs."""
    slugs = re.findall(r'href="(/programm/[^"]+)"', html)
    seen: set[str] = set()
    ordered: list[str] = []
    for s in slugs:
        s = s.rstrip("/")
        if s == "/programm" or s in seen:
            continue
        seen.add(s)
        ordered.append(s)
    return ordered


def extract_lettretage_detail(html: str, slug: str) -> dict | None:
    """A /programm/<slug> detail page -> one normalised record (or None)."""
    ev = extract_jsonld_event(html)
    if ev is None:
        return None
    loc = ev.get("location") or {}
    addr = loc.get("address") or {}
    return {
        "slug": slug,
        "title": (ev.get("name") or "").strip(),
        "start": ev.get("startDate"),
        "end": ev.get("endDate"),
        "location_name": loc.get("name"),
        "street": addr.get("streetAddress"),
        "url": ev.get("url") or f"https://www.lettretage.de{slug}",
        "description": ev.get("description"),
        "price": (ev.get("offers") or {}).get("price") if isinstance(ev.get("offers"), dict) else None,
    }


# ---------------------------------------------------------------------------
# per-source attribution (the two-factor gate)
#
# classify_<source>(records) -> (publishable, sibling_site, ambiguous)
# where each bucket is a list of the *normalised* records that landed there.
# ---------------------------------------------------------------------------

def classify_divan(records: list[dict]) -> tuple[list[dict], list[dict], list[dict]]:
    venue = VenueAddress.parse(DIVAN_VENUE, DIVAN_VENUE_POSTCODE)
    sibling = OtherVenue(
        label="Divan Mehrgenerationenhaus (Nehringstr. 26)",
        address=VenueAddress.parse(DIVAN_SIBLING, DIVAN_SIBLING_POSTCODE),
    )
    pub, sib, amb = [], [], []
    for r in records:
        a = classify_location(
            location_text=r["location"], venue=venue, other_venues=[sibling],
            title=r["title"],
        )
        if a.is_publishable_at_venue():
            pub.append(r)
        elif a.site == "other_site":
            sib.append(r)
        else:
            amb.append(r)
    return pub, sib, amb


def classify_lettretage(records: list[dict]) -> tuple[list[dict], list[dict], list[dict]]:
    venue = VenueAddress.parse(LETTRETAGE_VENUE, LETTRETAGE_VENUE_POSTCODE)
    k26 = OtherVenue(
        label="K26 – Raum für Ideen (Kolonnenstr. 26)",
        address=VenueAddress.parse(LETTRETAGE_K26, LETTRETAGE_K26_POSTCODE),
    )
    pub, sib, amb = [], [], []
    for r in records:
        # The template hard-codes Veteranenstr. 21 in streetAddress, so the
        # off-site signal lives in location.name. Feed both to the classifier:
        # when name names K26 and streetAddress names Lettrétage, the
        # multi-venue guard fires and the event is quarantined, not misattributed.
        text = " ".join(x for x in (r.get("location_name"), r.get("street")) if x)
        a = classify_location(
            location_text=text, venue=venue, other_venues=[k26], title=r["title"],
        )
        if a.is_publishable_at_venue():
            pub.append(r)
        elif a.site == "other_site":
            sib.append(r)
        else:
            amb.append(r)
    return pub, sib, amb


def classify_base44(records: list[dict]) -> tuple[list[dict], list[dict], list[dict]]:
    """Delegate to the audited two-factor gate (facility_name AND address)."""
    results = tribe_pilot.attribute_events(records)
    pub, sib, amb = [], [], []
    for r, res in zip(records, results):
        if res["publishable_at_venue"]:
            pub.append(r)
        elif res["bucket"] == "sibling_site":
            sib.append(r)
        else:
            amb.append(r)
    return pub, sib, amb


# ---------------------------------------------------------------------------
# per-source fetching (offline fixture vs live endpoint)
# ---------------------------------------------------------------------------

def _load_gz_fixture(repo: Path, fixture_rel: Path, sha_rel: Path) -> bytes:
    """Read a frozen gz fixture and verify its recorded sha256 (decompressed)."""
    gz_path = repo / fixture_rel
    sha_path = repo / sha_rel
    if not gz_path.exists():
        raise FileNotFoundError(f"fixture missing at {fixture_rel}")
    if not sha_path.exists():
        raise FileNotFoundError(f"fixture digest missing at {sha_rel}")
    expected = sha_path.read_text(encoding="utf-8").split()[0].strip()
    raw = gzip.decompress(gz_path.read_bytes())
    actual = hashlib.sha256(raw).hexdigest()
    if actual != expected:
        raise ValueError(f"fixture digest mismatch for {fixture_rel}: {actual} != {expected}")
    return raw


@dataclass
class SourceResult:
    source_id: str
    venue_id: str
    status: str = "ok"          # ok | error
    error: str | None = None
    fetched: int = 0
    publishable: int = 0
    sibling_site: int = 0
    ambiguous: int = 0
    errors: int = 0
    events: list[dict] = field(default_factory=list)   # publishable at the mapped venue
    # Records at a *sibling building of the same organisation* that are still
    # published (venue_scope: "canonical"). Only Divan's second building
    # (Nehringstr. 26) qualifies: it is a real, canonical venue whose 36 events
    # are part of the published product, and `cli validate` requires that
    # reference to stay in use. base44 and Lettrétage siblings are off-site
    # partner spaces, not canonical venues, and are reported but not published.
    sibling_events: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "source_id": self.source_id,
            "venue_id": self.venue_id,
            "status": self.status,
            "error": self.error,
            "fetched": self.fetched,
            "publishable": self.publishable,
            "sibling_site": self.sibling_site,
            "ambiguous": self.ambiguous,
            "errors": self.errors,
            "publishable_event_ids": [e["event_id"] for e in self.events],
            "publishable_sibling_event_ids": [e["event_id"] for e in self.sibling_events],
            "notes": self.notes,
        }


# ---------------------------------------------------------------------------
# the runner
# ---------------------------------------------------------------------------

def _load_sources(repo: Path) -> dict[str, dict]:
    """Read data/canonical/event_sources.json -> {source_id: source}."""
    data = json.loads((repo / "data" / "canonical" / "event_sources.json").read_text(encoding="utf-8"))
    return {s["source_id"]: s for s in data["sources"]}


def _build_event(
    *, source_id: str, title: str, start: str, end: str | None,
    venue_id: str, venue_scope: str, venue_name: str, lor_id: str, lor_name: str,
    source_url: str, original_event_url: str, extraction_method: str,
    extraction_evidence: str, observed_at: str, description: str | None = None,
    price_status: str = "unknown", price_amount: float | None = None,
    price_note: str | None = None,
) -> dict:
    """Assemble one public event record in the exact shape compile_events emits."""
    evt_id = _event_id(venue_id, start, title)
    srs = f"srs_{source_id[3:]}_{re.sub(r'[^a-z0-9]+', '_', title.lower()).strip('_')}"
    return {
        "schema_version": "0.1.0",
        "event_id": evt_id,
        "series_id": srs,
        "title": title[:300],
        "description": description,
        "start_datetime": start,
        "end_datetime": end,
        "timezone": "Europe/Berlin",
        "venue_id": venue_id,
        "venue_scope": venue_scope,
        "venue_name": venue_name,
        "lor_id": lor_id,
        "lor_name": lor_name,
        "category": _infer_category(title),
        "price_status": price_status,
        "price_amount": price_amount,
        "price_amount_max": None,
        "price_currency": "EUR",
        "price_note": price_note,
        "original_event_url": original_event_url,
        "source_url": source_url,
        "observed_at": observed_at,
        "verified_at": None,
        "extraction_method": extraction_method,
        "extraction_evidence": extraction_evidence[:500],
        "event_status": "scheduled",
        "source_freshness": "fresh",
        "language": "de",
    }


def _ingest_divan(repo: Path, mode: str, source: dict, observed_at: str,
                  fetch: Callable[[str], bytes]) -> SourceResult:
    venue_id = "interkulturelles-stadtteilzentrum-divan"
    res = SourceResult(source_id="p2-006", venue_id=venue_id)
    try:
        if mode == "offline":
            raw = _load_gz_fixture(repo, DIVAN_FIXTURE, DIVAN_SHA)
        else:
            raw = fetch(source["event_listing_url"])
        records = extract_divan(raw.decode("utf-8"))
        res.fetched = len(records)
        pub, sib, amb = classify_divan(records)
        res.publishable, res.sibling_site, res.ambiguous = len(pub), len(sib), len(amb)
        for r in pub:
            res.events.append(_build_event(
                source_id="p2-006", title=r["title"], start=r["start"],
                end=r["end"] or None, venue_id=venue_id, venue_scope="public",
                venue_name="Interkulturelles Stadtteilzentrum Divan",
                lor_id="043004", lor_name="Schloss Charlottenburg",
                source_url=source["event_listing_url"],
                original_event_url=f"{source['event_listing_url']}#{_event_id(venue_id, r['start'], r['title'])}",
                extraction_method="simcal_microdata",
                extraction_evidence="li.simcal-event microdata with verified address",
                observed_at=observed_at,
            ))
        # The second Divan building (Nehringstr. 26) is a real, canonical venue
        # whose events are part of the published product. They are published
        # under venue_scope: "canonical" (they have no public venue record), so
        # the recompile keeps the reference `cli validate` requires to stay in
        # use. The event_id is derived from the *sibling* venue_id, so it never
        # collides with the mapped-building id for the same occurrence.
        for r in sib:
            res.sibling_events.append(_build_event(
                source_id="p2-006", title=r["title"], start=r["start"],
                end=r["end"] or None, venue_id="ven_divan_nehring_26",
                venue_scope="canonical",
                venue_name="Divan Mehrgenerationenhaus (Nehringstr. 26)",
                lor_id="043004", lor_name="Schloss Charlottenburg",
                source_url=source["event_listing_url"],
                original_event_url=f"{source['event_listing_url']}#{_event_id('ven_divan_nehring_26', r['start'], r['title'])}",
                extraction_method="simcal_microdata",
                extraction_evidence="li.simcal-event microdata at the second Divan building",
                observed_at=observed_at,
            ))
    except Exception as e:  # noqa: BLE001 — isolate per source
        res.status, res.error, res.errors = "error", f"{type(e).__name__}: {e}", 1
    return res


def _ingest_base44(repo: Path, mode: str, source: dict, observed_at: str,
                   fetch: Callable[[str], bytes]) -> SourceResult:
    venue_id = "gutshaus-lichterfelde"
    res = SourceResult(source_id="p2-004", venue_id=venue_id)
    try:
        if mode == "offline":
            raw = _load_gz_fixture(repo, BASE44_FIXTURE, BASE44_SHA)
        else:
            # The registry stores the bare entity endpoint; the live feed is the
            # published-events query.
            url = source["event_listing_url"]
            if "q=" not in url:
                url += "?q=" + urllib.parse.quote('{"is_published":true}')
            raw = fetch(url)
        records = extract_base44(raw)
        res.fetched = len(records)
        pub, sib, amb = classify_base44(records)
        res.publishable, res.sibling_site, res.ambiguous = len(pub), len(sib), len(amb)
        for r in pub:
            start_time = _base44_time(r.get("start_time"))
            if not r.get("event_date") or start_time is None:
                # A missing date or an unparseable time isolates this one
                # record (counted as an error) rather than aborting the source.
                res.errors += 1
                res.notes.append(f"skipped {r.get('id')}: no parseable start")
                continue
            start = _local_berlin(r["event_date"], start_time)
            end = None
            end_time = _base44_time(r.get("end_time"))
            if end_time is not None:
                end = _local_berlin(r["event_date"], end_time)
            price_status = "unknown"
            if r.get("price") and "spende" in str(r["price"]).lower():
                price_status = "donation"
            res.events.append(_build_event(
                source_id="p2-004", title=r["title"], start=start, end=end,
                venue_id=venue_id, venue_scope="public",
                venue_name="Gutshaus Lichterfelde",
                lor_id="063006", lor_name="Drakestraße",
                source_url=source["event_listing_url"],
                original_event_url=f"https://stadtteilzentrum-steglitz.de/angebote-events#{r.get('id') or _event_id(venue_id, start, r['title'])}",
                extraction_method="jsonld",
                extraction_evidence="base44 Event API, two-factor gate (facility + address)",
                observed_at=observed_at,
                description=_clean_html(r.get("description")),
                price_status=price_status,
                price_note="No structured price field on source calendar" if price_status == "unknown" else None,
            ))
    except Exception as e:  # noqa: BLE001
        res.status, res.error, res.errors = "error", f"{type(e).__name__}: {e}", 1
    return res


def _ingest_lettretage(repo: Path, mode: str, source: dict, observed_at: str,
                       fetch: Callable[[str], bytes]) -> SourceResult:
    venue_id = "lettretage"
    res = SourceResult(source_id="p2-020", venue_id=venue_id)
    try:
        if mode == "offline":
            manifest = json.loads((repo / LETTRETAGE_MANIFEST).read_text(encoding="utf-8"))
            pages = {p["url"]: (repo / LETTRETAGE_DIR / p["file"]) for p in manifest["pages"]}
            listing_url = manifest["listing_url"]
            listing_html = _read_fixture_page(repo, pages[listing_url])
            slugs = extract_lettretage_listing(listing_html)
            records = []
            for slug in slugs:
                detail_url = f"https://www.lettretage.de{slug}"
                page = pages.get(detail_url)
                if page is None:
                    res.errors += 1
                    res.notes.append(f"no fixture for {detail_url}")
                    continue
                rec = extract_lettretage_detail(_read_fixture_page(repo, page), slug)
                if rec is None:
                    res.errors += 1
                    res.notes.append(f"no JSON-LD Event on {detail_url}")
                    continue
                records.append(rec)
        else:
            listing_url = source["event_listing_url"]
            listing_html = fetch(listing_url).decode("utf-8")
            slugs = extract_lettretage_listing(listing_html)
            records = []
            for slug in slugs:
                detail_url = f"https://www.lettretage.de{slug}"
                try:
                    rec = extract_lettretage_detail(fetch(detail_url).decode("utf-8"), slug)
                except Exception as e:  # noqa: BLE001 — one bad page is not fatal
                    res.errors += 1
                    res.notes.append(f"{detail_url}: {type(e).__name__}: {e}")
                    continue
                if rec is None:
                    res.errors += 1
                    res.notes.append(f"no JSON-LD Event on {detail_url}")
                    continue
                records.append(rec)
        res.fetched = len(records)
        pub, sib, amb = classify_lettretage(records)
        res.publishable, res.sibling_site, res.ambiguous = len(pub), len(sib), len(amb)
        for r in pub:
            start = _utc_to_berlin(r["start"]) if r.get("start") else None
            if not start:
                res.errors += 1
                continue
            end = _utc_to_berlin(r["end"]) if r.get("end") else None
            price_status = "unknown"
            if r.get("price") and str(r["price"]).lower() in ("frei", "free", "0", "0.0"):
                price_status = "free"
            res.events.append(_build_event(
                source_id="p2-020", title=r["title"], start=start, end=end,
                venue_id=venue_id, venue_scope="public", venue_name="Lettrétage",
                lor_id="011004", lor_name="Brunnenstraße Süd",
                source_url=source["event_listing_url"],
                original_event_url=r["url"],
                extraction_method="jsonld",
                extraction_evidence="schema.org/Event JSON-LD with verified Veteranenstr. 21 address",
                observed_at=observed_at,
                description=_clean_html(r.get("description")),
                price_status=price_status,
            ))
    except Exception as e:  # noqa: BLE001
        res.status, res.error, res.errors = "error", f"{type(e).__name__}: {e}", 1
    return res


def _read_fixture_page(repo: Path, path: Path) -> str:
    raw = gzip.decompress(path.read_bytes())
    return raw.decode("utf-8")


@dataclass
class RunResult:
    """The outcome of one run: the structured report plus the event list.

    `events` is the exact list that would be written to
    data/public/events.json under --write-public (mapped-venue plus canonical
    sibling-building events, sorted). Keeping it on the result — rather than
    recomputing it in a test — is what lets the test suite assert schema and
    referential validity of the *produced* events without touching the repo.
    """

    report: dict
    events: list[dict]


def run_ingest(
    repo: Path,
    mode: str = "offline",
    write_public: bool = False,
    observed_at: str | None = None,
    fetch: Callable[[str], bytes] | None = None,
) -> RunResult:
    """Run the three-source ingestion and return a RunResult (report + events).

    `fetch` is the live HTTP getter; in offline mode it is never called. It is
    injectable so tests can simulate per-source failures (HTTP error isolation)
    without touching the network.
    """
    repo = Path(repo)
    if mode not in ("offline", "live"):
        raise ValueError(f"unknown mode {mode!r}")
    fetch = fetch or _http_get
    observed_at = observed_at or datetime.now(BERLIN_TZ).isoformat(timespec="seconds")

    sources = _load_sources(repo)
    missing = [s for s in QUALIFIED_SOURCE_IDS if s not in sources]
    if missing:
        raise ValueError(f"qualified sources missing from event_sources.json: {missing}")

    # Cross-check the registry's primary_venue_id against this module's table:
    # the runner must not publish under a venue id the registry does not agree
    # on. A mismatch is a configuration error, not something to paper over.
    for sid in QUALIFIED_SOURCE_IDS:
        expected = SOURCE_PRIMARY_VENUE[sid]
        actual = sources[sid].get("primary_venue_id")
        if actual != expected:
            raise ValueError(
                f"{sid}: registry primary_venue_id {actual!r} != expected {expected!r}"
            )

    results: list[SourceResult] = [
        _ingest_divan(repo, mode, sources["p2-006"], observed_at, fetch),
        _ingest_lettretage(repo, mode, sources["p2-020"], observed_at, fetch),
        _ingest_base44(repo, mode, sources["p2-004"], observed_at, fetch),
    ]

    # Publishable events across all sources, in a stable order (source id, then
    # start time) so a recompile is deterministic and diff-able. This includes
    # both the mapped-venue events and the canonical sibling-building events
    # (Divan Nehringstr. 26), because the published product carries both.
    all_events: list[dict] = []
    for r in sorted(results, key=lambda x: x.source_id):
        all_events.extend(r.events)
        all_events.extend(r.sibling_events)
    all_events.sort(key=lambda e: (e["venue_id"], e["start_datetime"], e["title"]))

    report = {
        "schema_version": "0.1.0",
        "mode": mode,
        "observed_at": observed_at,
        "write_public": write_public,
        "sources": {r.source_id: r.to_dict() for r in results},
        "totals": {
            "fetched": sum(r.fetched for r in results),
            "publishable": sum(r.publishable for r in results),
            "sibling_site": sum(r.sibling_site for r in results),
            "ambiguous": sum(r.ambiguous for r in results),
            "errors": sum(r.errors for r in results),
            # Events that will actually be written to data/public/events.json
            # when --write-public is set: mapped-venue plus canonical siblings.
            "published": len(all_events),
        },
    }

    # Validate the publishable events against the public event schema *before*
    # deciding to write, so a run never dirties data/public/events.json with a
    # record the schema rejects.
    _validate_events(repo, all_events)

    if write_public:
        _write_public_events(repo, all_events, observed_at)

    return RunResult(report=report, events=all_events)


def _validate_events(repo: Path, events: list[dict]) -> None:
    import jsonschema
    schema = json.loads((repo / EVENT_SCHEMA_REL).read_text(encoding="utf-8"))
    validator = jsonschema.Draft202012Validator(schema)
    errors = [err.message for ev in events for err in validator.iter_errors(ev)]
    if errors:
        raise ValueError(f"ingested events failed schema validation ({len(errors)}): {errors[:3]}")


def _write_public_events(repo: Path, events: list[dict], observed_at: str) -> None:
    payload = {
        "schema_version": "0.1.0",
        "generated_at": observed_at,
        "count": len(events),
        "events": events,
    }
    out = repo / PUBLIC_EVENTS_REL
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="kiez_atlas.ingest")
    ap.add_argument("--repo", default=".")
    ap.add_argument("--mode", choices=["offline", "live"], default="offline",
                    help="offline (default) reads frozen fixtures; live fetches the endpoints")
    ap.add_argument("--write-public", action="store_true",
                    help="recompile data/public/events.json (default is a dry run)")
    ap.add_argument("--report", default=None,
                    help="optional path to write the structured report JSON")
    ap.add_argument("--observed-at", default=None,
                    help="override the observed_at timestamp (ISO-8601)")
    args = ap.parse_args(argv)

    repo = Path(args.repo).resolve()
    result = run_ingest(
        repo, mode=args.mode, write_public=args.write_public,
        observed_at=args.observed_at,
    )
    report = result.report

    if args.report:
        rp = repo / args.report
        rp.parent.mkdir(parents=True, exist_ok=True)
        rp.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"wrote report {args.report}")

    for sid in QUALIFIED_SOURCE_IDS:
        s = report["sources"][sid]
        if s["status"] == "error":
            print(f"{sid}: ERROR {s['error']}")
        else:
            print(
                f"{sid}: fetched={s['fetched']} publishable={s['publishable']} "
                f"sibling_site={s['sibling_site']} ambiguous={s['ambiguous']} errors={s['errors']}"
            )
    t = report["totals"]
    print(
        f"totals: fetched={t['fetched']} publishable={t['publishable']} "
        f"sibling_site={t['sibling_site']} ambiguous={t['ambiguous']} errors={t['errors']}"
    )
    print(f"would publish {t['published']} events to {PUBLIC_EVENTS_REL}"
          + ("" if args.write_public else " (dry run; pass --write-public to write)"))
    if args.write_public:
        print(f"wrote {PUBLIC_EVENTS_REL} ({t['published']} events)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
