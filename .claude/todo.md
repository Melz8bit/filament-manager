# Todo — FilamentTracker

## Pending

### Deployment
- [x] Add more hostname entries to `/etc/cloudflared/config.yml` ingress rules as future webapps are deployed to this Pi — done

### Quality / UX
- [ ] Forgot password link on login page (requires email backend setup)
- [ ] Live printer integration (2026-12-18) — **Deployed and confirmed live (production Pi connects to both printers independently):** Stage 1 read-only status monitoring via Bambu's local MQTT feed (LAN Only Mode, no cloud); AMS slot → Spool assignment (`PrinterSlotAssignment`) so the status page shows real spool identity instead of just printer-reported color/material (the printer's API has no custom-SKU field — confirmed from real payload fields — so this mapping is user-set); write-back (`tracker/bambu_commands.py`) pushes the assigned spool's real color/material to the printer's own AMS slot so Bambu Studio/Handy stay in sync — needs Developer Mode in addition to LAN Only Mode (confirmed empirically), now enabled on both printers, best-effort/never blocks saving. Both printers fully slot-mapped (A1 Mini: Slots 1+3; P1S: Slots 1–4). Two real bugs found via actual use and fixed: color swatch not matching the assigned spool, and wrong material shown in Bambu Studio (`tray_info_idx` hardcoded to a PLA profile code regardless of material — real material→"Generic X" lookup added).
  **Status as of 2026-12-19 (all deployed, `e54f0ce`):** Stage 2 verified live (P1S print #296 auto-created + linked to its printer). Auto-fail on printer-reported failure. Slot mapping trusted over gcode color (the color safety net described below was removed). Edit Spools in Print History. Auto-confirm at print start — no dashboard confirm step unless a slot is unmapped or there isn't enough matching filament. Dashboard Recent Prints link to each print's Edit Spools panel. Active-tray check at layer 1 (`ams.tray_now`, 254 = External) re-points single-filament prints to the tray actually feeding. AMS backup rollover (same material + exact color, other AMS slots, slot order; never External). Auto-fail credits split prints backup-first.
  - [ ] Verify live: auto-fail on the next real failed print
  - [ ] Verify live: External-spool print moves to the External slot's spool at layer 1
  - [ ] Verify live: a short spool rolls over to a matching AMS backup (or goes to the dashboard pending card when none)
  - [ ] Assign the External slot's spool on the Printers tab for both printers
  - [ ] Verify live: first auto-logged multi-color print charges the right spools via the printer's AMS mapping (`.bbl` sidecar, fixed 2026-12-21 in `e1fdaa3`)
  - [ ] Assign a spool to the A1 Mini's Slot 2 on the Printers tab
  - [ ] Check P1S Slot 4: printer reports it empty but the Printers tab still maps SUNLU Red FT-2MKTWK — clear it if the spool was removed
  - [ ] Optional: manual Fail form (`PrintFailedView`) still credits continuation spools proportionally — switch to backup-first like auto-fail
  - [ ] Optional: assignment screen allows only one overflow spool per slot (can't combine a partial AMS backup + a third spool)
  **History — Stage 2 build notes (commit `7d9686d`):** `tracker/bambu_ftp.py` (FTPS fetch, stem-matches the gcode filename against the printer's `cache/` listing since the live-reported filename never matches the on-disk one exactly), `tracker/auto_print.py` (`auto_create_print_log()` — fetches + parses the sliced file, creates a `pending_assignment` PrintLog/PrintSpool), wired into `printer_listener.py`'s MQTT handler via `is_fresh_print_start()` (fires once on a genuine RUNNING transition, not on resume-from-pause or reconnect-mid-print). Found and fixed a real pre-existing bug in `parse_gcode()` along the way: single-color prints never emit the per-slot `; filament used [g]` line, only a colon-separated total — silently returned zero results for any single-color print (affected manual `.gcode` uploads too, not just Stage 2) — already deployed separately in `e94e2e6`.
  **Slot-index correctness issue found and fixed:** a live test against a real single-color print showed `parse_gcode()`'s `ams_slot` field (derived from the gcode's internal tool index) does NOT reliably correspond to the physical AMS tray actually used — the test print was yellow but auto-assigned to a green spool via Slot 1's mapping, and no physically-loaded tray was yellow at all (Bambu's AMS auto-mapping likely reassigns trays at print time, at least for single-color jobs). Fixed with a safety net in `auto_print.py`: a slot's mapped spool is only trusted when its color closely matches what the gcode reports (`hex_distance` vs. `AMS_SLOT_COLOR_MATCH_THRESHOLD`); otherwise left unassigned, falling back to the existing material/color ranking already used on the Spool Assignment screen for every manually-uploaded print. 14 new tests (88 total, all passing).
- [x] Log a Print: filament selection dropdown should not show 0g spools — `remaining_g__gt=0` filter applied to all 4 spool-selection query sites in `views.py` (main assignment, slot restore, split GET/POST)
- [x] Spool assignment default selection now material-aware (2026-09-08) — was defaulting a plain PLA print to e.g. a "Black HT-PLA" spool just because it was closer alphabetically/color-wise; now prefers an exact material match, falls back to plain PLA, then any spool, ranked by color distance within that group. `PrintSpool.slicer_material` field added to persist the gcode's parsed filament type (was previously parsed but discarded); `rank_spools_by_material_and_color()` in `utils.py`
- [x] Spool assignment: insufficient-filament guard (2026-09-18) — selecting a spool with less than the slot needs now shows an at-a-glance red badge/ring + expanded "replacement spool needed" panel computed server-side (not dependent on JS timing), and `SpoolAssignmentView.post` validates every slot before saving anything — a submission where the chosen spool(s) can't fully cover the grams needed is rejected with a specific error instead of silently flooring `remaining_g` to 0. Client-side submit guard added too as a faster feedback layer. `_build_slot_dict()` helper in `views.py` shared across all 3 slot-rendering call sites; 6 new regression tests
- [x] Print History: "Undo Failed" button (2026-11-05 or earlier, undated) — reverses a mistakenly-marked-failed print: restores status to confirmed, pulls the credited grams back out of each assigned spool, clears the failure fields. Exact inverse of the Failed Print flow (`PrintUnfailView` in `views.py`), confirm-guarded button in Print History (desktop + mobile). Used live to fix a real misclick (print #210).

### Features
- [x] Inventory: Mark Empty (2026-11-11) — one-click way to zero out a spool's `remaining_g` without deleting it, so the roll's purchase history/SKU/cost data stays around for reference. `SpoolMarkEmptyView` (POST, `request.htmx`-aware like Delete); button sits between Edit and Delete on both the standalone card and the grouped-view row, using htmx's built-in `hx-confirm` (lighter than a full swap-based confirm, since this is trivially reversible by editing the weight back up). Hidden once a spool is already at 0g. 5 new regression tests.
- [x] Print History: Duplicate + Cancel/Fail (2026-11-10) — **Duplicate**: copies the source file + each slot's color/material/grams into a new `pending_assignment` print and redirects straight to spool assignment, pre-selecting the same physical spool used last time as the default (falls back to normal ranking if it's no longer available); doesn't touch the original print or deduct any inventory until confirmed. `PrintDuplicateView`. **Cancel**: new one-click action for a print sent to the printer but never actually started — credits 100% of every assigned spool back (vs. Fail's partial layer/percent credit), new `cancelled` status distinct from `failed`. `PrintCancelView`; `PrintUnfailView` widened to undo either. The old standalone "Failed Print" button/row is now "Cancel / Fail", opening one panel with both the one-click Cancel action and the existing Layer/Percent Fail form (its own internal dismiss button renamed to avoid colliding with the new Cancel feature). `PrintHistoryView`/`SpoolAssignmentView.get` updated for the new status and the preferred-spool default. 9 new regression tests.
- [x] Process to handle failed prints (2026-09-08) — "Failed Print" button on confirmed prints in history, expands an inline row for layer number (preferred) or percent complete; `estimate_remaining_by_layer()` in `parsers.py` walks the actual gcode extrusion per color between `; CHANGE_LAYER` markers to credit back the real unused amount per spool (not just a naive uniform fraction), falling back to percent-based uniform credit when no per-layer gcode data is available. `PrintLog.failed_at_layer/failed_total_layers/failed_at_percent` + `PrintSpool.grams_returned` fields; 15 regression tests in `tracker/tests.py` including one against a real 4-color 405-layer fixture file
- [x] Print cost calculator, logged to the project — `/calculator/` (Material/Electricity/Depreciation/Labor breakdown, live totals, Bambu A1 Mini/P1S presets) + `/sales-log/` (saved entries with summary stats, mirrors the user's spreadsheet: total prints, revenue, profit, avg margin, most-used printer); `PrintSale` model, edit/delete per entry
- [x] Per-spool SKU + printable labels (2026-11-05) — every physical spool now gets its own unique SKU (not the shared product SKU): bulk-generated unique `FT-XXXXXX` codes for the 18 spools that had none (all 43 spools now have one, verified no duplicates). SKU/Generate/Scan/QR section on the spool form was Add-only (`{% if not form.instance.pk %}`) — un-gated so it works on Edit too, with a "Saved label" preview + download link once a spool actually has an SKU on file. Spool-selection dropdowns (Log a Print, spool assignment, split) now show `[SKU]` in the option text so identical-color spools can be told apart. New server-side `generate_spool_label_png()` in `utils.py` (`qrcode` + `pillow`, newly added to `requirements.txt`) composes a QR + SKU + brand/color/material into one downloadable PNG per spool — `SpoolLabelView` (`/inventory/<pk>/label.png`, `?download=1` for attachment) and a bulk `/inventory/labels/` page (`SpoolLabelsListView`) listing every spool's label with a one-click download, flagging any spool still missing an SKU. User has a small Bluetooth label printer (phone app, not browser print) — labels are downloadable PNGs to import into that app, not a browser `@media print` layout. 7 new regression tests.

### Bug Fixes (2026-08-19)
- [x] Uploading a `.3mf` with an 8-digit slicer color (`RRGGBBAA`, includes alpha) crashed with a 500 — `PrintSpool.slicer_hex` is `CharField(max_length=7)` and Postgres/Supabase enforces that length on insert, unlike SQLite. `parse_3mf`/`parse_gcode` in `parsers.py` now truncate parsed hex colors to 6 digits before returning them

---

## Completed

### Features (Phases 1–7)
- [x] Phase 1 — Project scaffolding (Django, Tailwind, HTMX, auth, base template)
- [x] Phase 2 — Spool inventory CRUD (cards, progress bars, low-stock indicator, HTMX delete confirm)
- [x] Phase 3 — Print logging (PrintLog + PrintSpool models, .3mf and .gcode parsers, file upload view)
- [x] Phase 4 — Spool assignment screen: hex proximity matching, formset confirm, atomic inventory deduction
- [x] Phase 5 — Print queue: mobile URL-paste form, desktop file-upload-to-queue flow
- [x] Phase 6 — Dashboard + print history: live stats, cost estimates, filterable history
- [x] Phase 7 — Manual entry + deployment prep: HTMX slot rows, Procfile, Railway config
- [x] SKU/product library: FilamentProduct model, CRUD, SKU HTMX lookup on spool form, QR code generation
- [x] User account management: username/email update, password change view
- [x] Date fields: flatpickr altInput mm/dd/yyyy display, digit-mask entry, 2-digit year auto-expansion

### Security / Hardening
- [x] Server-side MIME validation on file uploads (`.3mf`, `.gcode`)
- [x] `MAX_UPLOAD_SIZE` check in upload views (50 MB)
- [x] Production security settings (HTTPS headers, HSTS, CSRF trusted origins)

### Infrastructure
- [x] Supabase migration (SQLite → PostgreSQL via Session Pooler)
- [x] DB-level FK cascade migration (RunSQL 0004) for direct Supabase table editor deletes
- [x] GitHub repo setup and initial push (github.com/Melz8bit/filament-manager)
- [x] CLAUDE.md and .claude/settings.json initialized

### Deployment & CI/CD (2026-07-22)
- [x] Deployed to Raspberry Pi via Docker (OMV Pi, `compose.yml`, `restart: unless-stopped`)
- [x] Public access migrated from ngrok to Cloudflare Tunnel on purchased domain `8bitcode.net` — `filament.8bitcode.net` → `cloudflared` (systemd service, tunnel `homepi`) → `localhost:8000`; barcode/camera scanning confirmed working over the tunnel's HTTPS
- [x] ngrok fully removed (service, package, apt source, config, `.env.production` references)
- [x] CI/CD: GitHub Actions self-hosted runner on the Pi (`.github/workflows/deploy.yml`), auto-deploys on push to `main`
- [x] CI gate: `docker compose run --rm web python manage.py check` runs before the deploy step — a failing check blocks production

### UX / Polish
- [x] Remove UTF-8 BOM from base.html (was displacing head content into body DOM)
- [x] HTMX history caching disabled (belt-and-suspenders fix for DOM corruption)
- [x] Spool delete Cancel button: HTMX restore to spool card (no page navigation)
- [x] Mobile nav: Account link with username in bottom section
- [x] Site title "Filament Tracker" links to dashboard
- [x] Dashboard stat cards clickable (Spools → inventory, Prints/Filament Used → history)
- [x] Add Spool form: Product Library dropdown to pre-fill from existing products
- [x] Add Spool form: color name → hex auto-fill from ~700 XKCD color names
- [x] Add Spool form: full_weight_g defaults to 1000g if left blank
- [x] Spool assignment dropdown sorted alphabetically (color pre-selection preserved)
- [x] Queue mobile layout: stacks vertically on small screens
- [x] Queue: shows "Assign Spools" button + color swatches when MakerWorld filament data pre-fetched; otherwise shows file upload form
- [x] Queue: status stays "queued" until spool assignment confirmed
- [x] Log a Print: URL input field with MakerWorld auto-fetch or redirect to manual entry for other sites
- [x] URL title extraction: MakerWorld (API), Printables (GraphQL), Thangs (slug decode), Thingiverse (HTML fallback)
- [x] Spool assignment: split a slot into multiple sub-slots with live remaining counter; spool selected from inventory
- [x] Spool assignment: confirm redirects to print history (not inventory)
- [x] Spool assignment: continuation spool selector when primary spool can't cover slot grams
- [x] Inventory: hide 0g spools when a live sibling of same brand/color/material exists
- [x] Inventory: low-stock filter and dashboard exclude spools with a well-stocked sibling
- [x] Dashboard Low Stock card hides empty spools the inventory hides (2026-12-21) — shared `_visible_spools()`/`_low_stock()` helpers in `views.py`
- [x] Dashboard: Recent Prints moved to a full-width card right below the stat strip (2026-12-21)
- [x] Printers page: time left + estimated finish per printing printer (2026-12-25, `78dc535`) — `Printer.remaining_minutes` from `mc_remaining_time`
- [x] Printer name on Print History + dashboard Recent Prints; optional Printer picker on Log a Print, Manual Entry and the History edit panel (2026-12-25, `78dc535`). `PrintLog.auto_logged` flag keeps auto-fail to prints the listener created
- [x] Installable from Chrome on Android (2026-12-25, `cd11f4c`) — manifest + icons, root-scoped service worker with a fetch handler (network-first, offline notice only), Install app button in the top bar. Confirmed installed on the user's phone with the purple icon
- [x] Inventory: grouped view (Cards / Grouped toggle, persists in session)
- [x] Docker deployment files: Dockerfile, compose.yml, .dockerignore

### Mobile UI fixes (2026-07-22)
- [x] Inventory: top bar stacks on mobile instead of crowding; view-mode picker hidden below `sm` breakpoint, mobile sessions default to grouped view (detected via User-Agent)
- [x] Log a Print: "No file? Enter manually" link moved to its own line above Cancel/Continue
- [x] Print History: mobile-only card layout (name + colors on one line, date/grams/cost below) replaces the table on small screens; long unspaced names wrap inside the card instead of overflowing it
- [x] Print names capped at 60 chars (`PRINT_NAME_MAX_LENGTH`) everywhere a name gets set — file upload, URL fetch, queue add/edit, manual entry, HTMX title-fetch — with matching `maxlength` on the inputs

### Cost Calculator & Sales Log (2026-07-30)
- [x] Spool assignment dropdowns: same-color spools ordered least-remaining-first (least-depleted spool becomes the default pick, via `remaining_g` tiebreaker + stable color-distance sort)
- [x] Calculator defaults (spool cost, filament used, print duration, printer cost, lifespan) zeroed out instead of sample values
- [x] Calculator "Save to Sales Log" Printer field always syncs to the selected printer preset
- [x] Print History: "Calculate cost" link per row opens the calculator pre-filled with item name, total grams, and the priciest assigned spool's $/kg (conservative estimate for multi-color prints)

### Dashboard Graphs (2026-07-30)
- [x] Filament Usage line charts — last 12 weeks and last 30 days, hover tooltip + crosshair, shared `usage_chart.html` partial + `_usage_chart(period, periods)` view helper
- [x] Top Materials & Colors ranked bar chart (real filament colors as bar fill, with a visibility ring so white/light colors don't disappear against the track)
- [x] Fixed week-chart tooltip label ("Week of Jul 13–19" instead of a bare start date that read as a single day with no prints)
- [x] Fixed end-of-line value label colliding with a steep incoming line (white halo via SVG `paint-order="stroke"`)

### Bug Fixes (2026-07-30)
- [x] Timezone: `TIME_ZONE` was `UTC`, causing late-night local prints to display as the next day; changed to `America/New_York` (inferred from the FPL electricity-rate default in the calculator — confirm if wrong)

### Dark Mode (2026-07-30)
- [x] Site-wide dark mode: sun/moon toggle in nav, persisted via Django session (same mechanism as the existing Inventory Cards/Grouped toggle — resets on logout, not tied to the user account)
- [x] Tailwind `darkMode: 'class'` + `dark:` variants applied across all 28 templates, shared form-input classes (`forms.py`), and the flatpickr date-picker popup (re-skinned manually — ships light-only by default)
- [x] Spool color swatches deliberately unaffected (raw inline `background-color` styles, untouched by theme classes) — verified visually
- [x] Fixed ~46 hand-coded `<input>`/`<select>` elements across 13 templates that had no explicit background color set (would have stayed white boxes in dark mode)

### Polish & Fixes (2026-08-11)
- [x] Added `static/favicon.svg` (simple indigo spool icon) — was 404ing on every page load, no favicon existed anywhere in the app
- [x] Dashboard usage charts: fixed the end-of-line value label clipping against the chart's top edge when the highest value in the series is also the most recent point (very large day/week totals) — added dedicated top headroom (`_CHART_PAD_TOP`) separate from the side/bottom padding
- [x] Nav: added a third responsive tier for medium widths (~768–1024px — tablets, foldable-interior screens) where the full link row didn't fit but the desktop breakpoint had already activated, causing "Log a Print" to wrap onto 3 lines. New "Menu ▾" trigger opens a compact 2-column dropdown card (styled like a desktop dropdown, not a reused mobile sheet); true mobile hamburger and full desktop row both untouched

### Polish & Fixes (2026-08-12)
- [x] Swapped favicon from the placeholder SVG to a user-supplied `static/filament-icon.png` (64x64, transparent, actual spool icon); removed the now-unused `favicon.svg`
