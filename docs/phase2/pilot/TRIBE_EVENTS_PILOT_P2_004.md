# Pilot — p2-004 Gutshaus Lichterfelde / Stadtteilzentrum Steglitz (base44 migration)

**Verdict: the premise changed. The source is alive — the mechanism migrated from
WordPress Tribe Events to a base44 single-page app, and the events are now reachable
through a public data API. Status moves `candidate` → `qualified_with_filter`.**

Observation date 2026-12-03. Read-only probe plus a frozen fixture and a
reproducible attribution gate (`kiez_atlas.tribe_pilot`). No crawler, no workflow,
no published data.

---

## 1. What was hypothesised

The Phase 2 registry (2026-11-14) recorded p2-004 as:

| field | value |
|---|---|
| `source_type` | `tribe_events_present` |
| `source_status` | `candidate` |
| `event_listing_url` | `https://www.stadtteilzentrum-steglitz.de/veranstaltungen/` |
| evidence | "Tribe markers present but REST returned 0 events and ICS 404; /veranstaltungen/ shows 2026 dates" |

The Phase 2 discovery writeup listed this source as a **deliberate negative
control**: "Tribe Events markers in HTML, but `wp-json/tribe/events/v1/events`
returns `count: 0` even with `start_date`, and `/events/?ical=1` is 404. A 'TEC
detected → it will work' shortcut would produce an empty feed."

The hypothesis under test: *is p2-004 a dead end, or can it yield usable, dated
events?*

## 2. What the pilot found

### 2.1 The WordPress/Tribe premise is gone — the site migrated to base44

Between the 2026-11-14 probe and 2026-12-03 the site was rebuilt. Every
WordPress/Tribe surface is gone:

| probe | 2026-11-14 (registry) | 2026-12-03 (this pilot) |
|---|---|---|
| `/wp-json/tribe/events/v1/events` | 200, `count: 0` | **301 → 200 `text/html`** — the SPA shell, not JSON |
| `/wp-json/` (WP REST root) | present | **200 `text/html`** — the SPA shell |
| `/feed/` (WP RSS) | present | **200 `text/html`** — the SPA shell |
| JSON-LD on the page | — | two blocks: `WebSite` + `Organization`, **no `schema.org/Event`** |
| `/veranstaltungen/` | 200, 2026 dates | SPA shell loads, but the **router 404s** ("page could not be found in this application") |
| `/gutshaus-lichterfelde/` | the venue page | SPA shell loads, **router 404s** |

The page is a **base44** SPA (app id `6a28097e73a046a255ce5541`,
`public_settings: public_without_login`). The bundle (`/assets/index-II9WYC36.js`)
fetches events from a base44 entity API. The old WordPress URLs are dead routes in
the new router — a parser pointed at `/veranstaltungen/` today would find a shell
with no event markup, which is *worse* than the old `count: 0`: it looks like a
working page with no data.

### 2.2 The events are reachable through a public base44 data API

The live events page is `/angebote-events` ("Angebote und Events"). The bundle
fetches:

```
Ye.entities.Event.filter({is_published:true}, "-created_date", 150)
```

which resolves to a **publicly reachable, login-free** endpoint:

```
GET https://stadtteilzentrum-steglitz.de/api/apps/6a28097e73a046a255ce5541/entities/Event
    ?q={"is_published":true}&sort=event_date&limit=200
→ 200 application/json, 184 records
```

Two fetches 2 s apart returned byte-identical bodies, so the feed is stable enough
to freeze. Each record carries `title`, `event_date`, `start_time`/`end_time`,
`recurrence`, `category`, `organizer`, `facility_name`, `address`, `room`, and a
stable `id` (a base44 ObjectId — a per-event identity the old Tribe source never
provided).

**This is the mechanism change:** `tribe_events_present` → a base44 entity API.
The source is extractable; the old `candidate` status ("extraction unproven") no
longer holds.

### 2.3 The feed is organisation-level, so attribution is mandatory

The base44 table publishes **all** facilities of Stadtteilzentrum Steglitz e.V.,
not just Gutshaus Lichterfelde. The frozen sample of **184** published events spans
**12** distinct `facility_name` values (Stadtteilzentrum Marie-Li 31,
Gemeindezentrum Celsiusstraße 27, Nachbarschaftsladen Leonie 25, **Gutshaus
Lichterfelde 24**, KiJuNa 19, …). Treating "the feed has 184 events" as "Gutshaus
has 184 events" would be the exact venue-attribution failure the Divan audit
catalogued.

### 2.4 Two-factor attribution gate (`kiez_atlas.attribution`)

The gate attributes an event to the mapped venue **only if two independent factors
agree**:

1. **facility factor** — `facility_name` normalises to "Gutshaus Lichterfelde"
   (the record's own facility field; supporting evidence).
2. **location factor** — `classify_location(address, venue, other_venues)` yields
   `is_publishable_at_venue()` (strong evidence: the address matches the venue's
   verified street + house number, **Hindenburgdamm 28**, and no sibling venue).

Sibling venues are derived from the data itself (each other facility's address), so
the multi-venue guard in `classify_location` is active and a shared address could
not silently inflate the count.

Result over the frozen 184:

| bucket | count | meaning |
|---|---|---|
| `gutshaus_lichterfelde` | **24** | both factors agree → publishable at the marker |
| `sibling_site` | 159 | location demonstrably at one of the other 11 facilities |
| `ambiguous_or_offsite` | 1 | a Spielmobil record with no address (`insufficient_data`) |
| facility/location conflict | 0 | the two factors never disagreed |

All 24 Gutshaus records carry address `Hindenburgdamm 28, 12203 Berlin` (one
variant omits the postcode) and facility `Gutshaus Lichterfelde`. **Map precision
13.0%** (24/184) — the feed is heavily organisation-level, so a raw publish would
attribute 160 of 184 records to the wrong venue. This is precisely why the status
is `qualified_with_filter`, not `qualified`: extraction works, but the records must
be filtered by the two-factor gate before publication.

The 24 are mostly recurring weekly/bi-weekly programmes (Qi-Gong, Sprach-Café,
Suppenbus, Queer-Café, offenes Angebot, Beratung) plus a handful of one-off
December events. 16 of 24 carry a `recurrence` value, so the recurrence/series
model (a standing Phase 2 gap) is needed before these can be published as
individual occurrences.

## 3. Reproducibility

- **Fixture:** `docs/phase2/pilot/fixtures/base44_event_api_p2_004.json.gz` — the
  raw base44 Event API response, gzipped with `mtime=0` for reproducibility.
  Recorded digest `docs/phase2/pilot/fixtures/base44_event_api_p2_004.json.sha256`
  = `94dc4d35…4308328` (sha256 of the **decompressed** bytes, per the Divan
  convention).
- **Gate:** `pipelines/src/kiez_atlas/tribe_pilot.py` — pure, deterministic.
  `python -m kiez_atlas.tribe_pilot --repo .` verifies the fixture digest and
  recomputes the attribution; `--write` regenerates the artefacts byte-for-byte.
- **Artefacts:** `tribe_p2_004_results.json` (184 per-event records with both
  factors and the bucket) and `tribe_p2_004_summary.json` (counts, precision,
  fixture digest).

The stale WordPress-era fixture `tribe_lichterfelde.html.gz` (a base44 SPA shell
mislabeled as a Tribe page) was removed; it no longer reflects the source.

## 4. Consequences for the registry

`p2-004` moves `candidate` → **`qualified_with_filter`**:

- `source_type` `tribe_events_present` → `base44_event_api` (what was actually seen).
- `parser_type` `html_listing` → `json_api`.
- `extraction_method` `http_html` → `http_json`.
- `event_listing_url` → the live entry `/angebote-events` (the old
  `/veranstaltungen/` is a dead SPA route).
- `last_checked` → `2026-12-03`; evidence updated to the migration finding.

This is the second `qualified_with_filter` source after Divan (p2-006), and it is
the same shape: an extractable organisation-level feed that is **not raw-publishable
** because per-event venue attribution is required. It also re-confirms the
Phase 3 re-anchoring (PR #8): p2-004 is organisation-anchored
(`org_gutshaus-lichterfelde`), and the 159 sibling-site records belong to other
facilities of the same parent organisation — which is exactly the case the
organisation-anchored model exists to handle.

## 5. Limitations

- The 184 are the `is_published` records visible at probe time; the API is
  paginated (`limit=200`) and the feed changes as the organisation edits events,
  so the count is a point-in-time sample, not a population.
- The base44 data API is an undocumented, login-free endpoint. It could be gated
  or renamed at any time; the fixture is the frozen evidence, not a live guarantee.
- `facility_name` and `address` are free-text fields the organisation maintains;
  the gate trusts them. A record with a wrong address would be misattributed —
  the two-factor agreement (0 conflicts) is the current check against that.
