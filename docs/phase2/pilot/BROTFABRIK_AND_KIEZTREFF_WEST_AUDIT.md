# Phase 2 / Phase 5 Source Audits — `p2-018` Brotfabrik, `p2-001` Kiez-Treff West & `p2-017` Bärenzwinger

**Audit date:** 2026-12-11
**Method:** Polite individual endpoint inspection obeying `robots.txt`, frozen deterministic gzipped fixtures (`mtime=0`) with recorded raw SHA-256 digests, and two-factor physical-venue attribution via `kiez_atlas.attribution`.

---

## 1. `p2-018` — Brotfabrik (`brotfabrik`)

- **Atlas venue:** `brotfabrik` (`ven_brotfabrik`) — Caligariplatz 1, 13086 Berlin (LOR `035009` Weißensee)
- **Inherited URL:** `https://www.berlin.de/kunst-und-kultur-pankow/einrichtungen/brotfabrik/` (`directory_reference`, Imperia CMS, 0 structured events)
- **Discovered live endpoint:** `https://brotfabrik-berlin.de/wp-json/tribe/events/v1/events` (WordPress *The Events Calendar* REST API v1; `robots.txt` allows `*`)
- **Frozen fixture:** `docs/phase5/brotfabrik/fixtures/tribe_events_p2_018.json.gz`
  - Decompressed SHA-256: `c83ff20f6f6f271e197c583f99f24207db025cd5edc5eec7581c0b29d40814d8`
  - Paginated capture (`per_page=50`, pages 1–3): **140** event records (`status="publish"`, `timezone="Europe/Berlin"`)

### Typography Defect Found & Fixed (`U+00AD` Soft Hyphen)
131 of 137 venue objects encode the street string with Unicode soft hyphens:
`"Cali\u00adga\u00adri\u00adplatz 1"`.
Previously, `kiez_atlas.attribution.normalise_address` stripped only Unicode combining marks and replaced remaining non-alphanumeric code points with spaces, turning `"Cali\u00adga\u00adri\u00adplatz 1"` into `"cali ga ri platz 1"`. Stripping invisible Unicode format characters (`unicodedata.category(c) == "Cf"`) before punctuation folding preserves 100% of existing Divan and base44 outputs while restoring exact street matching.

### Two-Factor Attribution Breakdown (`qualified_with_filter`)
| Sub-venue (`venue.venue`) | Address | Count | Gate Outcome |
|---|---|---:|---|
| `KINO Brotfabrik` | `Cali­ga­ri­platz 1, 13086, Berlin` | 64 | **Publishable** (`public`) |
| `BÜHNE Brotfabrik` | `Cali­ga­ri­platz 1, 13086, Berlin` | 36 | **Publishable** (`public`) |
| `GALERIE Brotfabrik` | `Cali­ga­ri­platz 1, 13086, Berlin` | 31 | **Publishable** (`public`) |
| `ATELIER Brotfabrik` | `Caligariplatz 1, 13086, Berlin` | 6 | **Publishable** (`public`) |
| *(empty `venue: []`)* | *(none)* | 3 | **Quarantined (`ambiguous`)** |
| **Total** | | **140** | **137 publishable (97.9% map precision)** |

---

## 2. `p2-001` — Begegnungsstätte Kiez-Treff West (`begegnungsstatte-kiez-treff-west`)

- **Atlas venue:** `begegnungsstatte-kiez-treff-west` (`ven_begegnungsstatte-kiez-treff-west`) — Ahrensfelder Chaussee 148, 12689 Berlin (LOR `111001` Malchow, Wartenberg und Falkenberg)
- **Site:** `https://kieztreff-west.de/` (`robots.txt` explicitly declares `Allow: /wp-admin/admin-ajax.php`)
- **Discovered live mechanism:** Static HTML fetches of `/angebote/veranstaltungen/` and `/angebote/gruppen-und-kurse/` return 517–1,956 byte shells containing `<div class="r34ics-ajax-container loading" data-args="<sha1>">` and `r34ics_ajax_obj.r34ics_nonce` (Room 34 ICS Calendar v12.3.2). Submitting `action=r34ics_ajax&subaction=display_calendar&r34ics_nonce=<nonce>&args=<args>` to `/wp-admin/admin-ajax.php` returns the rendered 15-month iCalendar HTML DOM (`<li class="event dYYYYMMDD tHHMMSS">`).
- **Frozen fixtures (`docs/phase5/kieztreff_west/fixtures/MANIFEST.json`):**
  - `r34ics_veranstaltungen.html.gz` (10 records, SHA-256 `2cb8b45c4b97e2ca6ea49948532341f986782398d429394e513b99b498776546`)
  - `r34ics_gruppen_und_kurse.html.gz` (69 records, SHA-256 `c18e14867b970b13ec2fe1bba94b1729c3275d9bb050074d08628eaad43aaae7`)

### Strict Physical-Address Gate Breakdown (`qualified_with_filter`)
Per `kiez_atlas.attribution`, weak evidence (a bare venue label without the verified street and house number) never establishes `hosted`:
- **1 record** (`Eisbeinessen`, `2026-10-09T17:00:00+02:00`) carries `"Stadtteilzentrum Kiez-Treff West (Ahrensfelder Chaussee 148, , 12689 Berlin, Deutschland)"` → **Publishable** (`public`).
- **73 records** carry bare labels (`"Kiez-Treff West"`, `"Kiez-Treff-West"`, `"im Kiez-Treff"`) without a street address → **Quarantined (`ambiguous`)**.
- **5 records** omit `<div class="location">` entirely → **Quarantined (`ambiguous`)**.

Onboarding `p2-001` into `kiez_atlas.ingest` ensures every record with a populated iCalendar street address publishes automatically while keeping unverified bare-label records out of the public map pin.

---

## 3. `p2-017` — Bärenzwinger (`barenzwinger`)

- **Atlas venue:** `barenzwinger` (`ven_barenzwinger`) — Rungestraße 30, 10179 Berlin (LOR `011003` Alexanderplatz)
- **Empirical findings across both domains:**
  1. `https://baerenzwinger.berlin/alle-veranstaltungen/` publishes *"Informationen über kommende Veranstaltungen folgen demnächst"* (0 upcoming dated events); custom post type `/wp-json/wp/v2/prog` holds 14 multi-month annual themes without event start/end timestamps.
  2. `https://kgberlin.net/wp-json/wp/v2/event` links gallery ID `1341` on 2 records (`Furore` exhibition `20260605`–`20270221` with empty `time: ""`, and past event `Sunday Art Makers` `20261004` `14:00–17:00`), both with `acf.custom.adress: ""` (no per-event street address).
- **Verdict:** Remains `candidate` (`last_checked: "2026-12-11"`) because neither endpoint currently supplies per-event physical address evidence satisfying the two-factor publication gate.
