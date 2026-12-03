# Immigration Tracker — Working Memory

Running log of decisions, rules and changes so work can be picked up later.

## Project layout
- `app/main.py` — entry point (`--send-alerts` = headless reminder run for Task Scheduler).
- `app/immigration_tracker/rules.py` — all business rules (pure functions, no DB/UI).
- `app/immigration_tracker/services.py` — joins DB records + rules; dashboard tiles, action items, events.
- `app/immigration_tracker/notifications.py` — which reminders are due, email body, Outlook/SMTP, scheduler.
- `app/immigration_tracker/db.py` — SQLite (only user inputs stored; derived fields always recomputed).
- `app/immigration_tracker/excel_io.py` — import/export of the client workbook (header-based matching).
- `app/immigration_tracker/ui/` — PySide6 UI (pages, dialogs, widgets, theme, notifications page).
- Tests: `cd app; python -m pytest -q`.
- Reference only: `C:\Users\iedeh\Downloads\ImmigrationTrackerv0.1` (older, larger architecture: stage-based
  reminders, clickable dashboard tiles with drill-down, explicit flags/messages per item).

## Agreed functional rules (client meeting 11 Nov 2026 — Adesina & team)
| Item | Rule |
|---|---|
| EQ Expiry | Most recent FMI approval + 2 years (user edits FMI date in the app) |
| EQ Notification | 7 months before EQ expiry (was "renewal lead time") |
| CERPAC Notification #1 | 4 months before CERPAC expiry |
| CERPAC Notification #2 | 1 month before CERPAC expiry |
| Blackout close | 6 months before EQ expiry |
| Non-renewable | Based on first grant + maximum lifespan (discussed: 4 years; configurable in Data & Settings, pending business confirmation by Ayodeji) |
| Labels | Always prefix quota items with "EQ"; keep EQ and CERPAC metrics separate |

Non-renewable distinction (lifecycle column "Renewal"):
- `Renewable` — active, EQ expiry is before the lifespan end.
- `Final term` — active now, becomes non-renewable when it expires (expiry ≥ lifespan end).
- `Expired – renewable` — expired, still inside the lifespan (renewal possible).
- `Expired – non-renewable` — expired and past lifespan; cannot be renewed.

## "11 expired quotas" investigation (meeting item 7/8)
- Old dashboard tile "Quotas expired / lifespan" = EEPNL expired + EEPNL "lifespan ended" (active!) → mixed
  non-expired records in. Old "Overdue milestones" mixed EQ + CERPAC + quota milestones.
- 11 at meeting time ≈ 10 expired EEPNL quotas + 1 expired EQ position (AREA OPERATIONS MANAGER - DWO).
- Fix: separate tiles: Expired EQs (EQ positions), Expired EEPNL quotas, Expired CERPACs; each tile hint splits
  renewable vs non-renewable; tiles are clickable and open the filtered list.

## Change log
### 2026-11-16 — v0.2 (meeting follow-up)
- Rules: EQ notification (7 mo), CERPAC notices (4 mo + 1 mo), lifecycle/renewal states, configurable lifespan
  (default 4 yrs) applied to EQ validity and EEPNL non-renewable date (manual override still wins).
- Status labels renamed with EQ/CERPAC prefixes; milestone events carry type, expiry date and a plain-English trigger.
- Notifications: notice-type milestones (EQ 7 mo, CERPAC 4 mo / 1 mo, EEPNL 7 mo) send once when the notice date
  is reached (catch-up until expiry; 1-month CERPAC notice supersedes 4-month). Day-countdown reminders
  (7/3/1 days) remain for expiry/blackout milestones. DB migration v3 remaps saved milestone names.
- Dashboard: "Action required" list with trigger + next step; tiles grouped EQ / CERPAC / EEPNL, clickable.
- EQ page: bulk "Update FMI approval" for selected positions with EQ expiry preview.
- Excel export: headers relabelled (EQ EXPIRY, EQ NOTIFICATION…), CERPAC 1-month column, lifespan from setting.
- Milestones page (was "Alerts"): states Upcoming / Due now / Expired / Passed + plain-English Details column.
- Tests: 32 passing (`cd app; python -m pytest -q`), incl. offscreen UI test that every dashboard tile's count
  equals the filtered list it opens (`tests/test_ui_dashboard.py`).
- Rebuild exe: double-click `build_app.bat` in the tool root. It checks Python/packages, refuses if the app is
  open, runs the tests, builds `app\ImmigrationTracker.spec` in `%TEMP%\it_build`, moves the old
  `ImmigrationTracker.exe` + `_internal\` to `_build_backup_<timestamp>\`, then copies the new build in.
  It also regenerates `Client Guide - Immigration Tracker.html` from the .md (`python app\make_guide_html.py`).
- Re-import (`immigration_tracker/reimport.py`): matches by S/N+title (then unique title), shows New/Updated/
  Unchanged/Not in file, user picks "Update and add" (keeps app-only records) or "Replace". Blank dates and
  blank notes/movement in the file never erase app data; tables missing from the workbook are left untouched;
  one transaction; each change logged to Activity History.
- Escalation (DB v5): recipients have role Owner/Manager/Partner; `matter_status` table keyed by
  `notifications.matter_key` (source|position|person|expiry). Milestones page buttons set Not started /
  In progress / Done. Not started N days after first email -> stage 1 Owners again (3d), 2 Manager cc Owners (7d),
  3 Partner cc Owners+Managers (14d); stored in sent_alerts as key "ESC|<matter>", threshold -stage. Done also
  suppresses normal reminders. `escalate_since` (set at v5 upgrade) stops old notices escalating at rollout.

### 2026-11-23 — v1.0.0 (production-readiness pass, before loading real data)
- Data safety: a *locked* DB (OperationalError) now raises `db.DatabaseBusy` and is never renamed as "damaged"
  (it used to set the real data aside and open an empty file). Single-instance lock (`app.lock`, QLockFile).
  Daily automatic backup at start-up (`Database.backup_if_due`), plus before delete/restore; 20 kept.
  `restore()` rejects files that aren't tracker backups and logs "Restored from backup".
- Audit trail: `_save`/`_delete`/`set_fmi_approval` and client/team CRUD log to `activity_log` (field-level old →
  new, same transaction). Item types: `db.ITEM_*`. `FIELD_LABELS`/`show_value` moved to db (reimport imports them).
- Dialogs: required dates imported blank show "Not set" (QDateEdit special value at 1900-01-01) instead of
  silently becoming today; inline `#FormError` validation + `confirmation()` for duplicate S/N / future FMI.
- UI: lazy page refresh (`MainWindow._dirty`, refreshed on `show_page`), 200 ms search debounce, cached
  action items/tiles in `TrackerService`, `RowTableModel.search_text` index, `schtasks` query cached 60 s.
  Email sends (auto check, test, send-now) run via `widgets.run_in_background` (own DB connection per job).
  Responsive dashboard (`ResponsiveGrid`, `SplitBar`), first-run welcome panel, full QPalette per theme
  (dark mode calendars/dialogs), focus outlines, keyboard shortcuts (Ctrl+1..7, Ctrl+F, Ctrl+N, F5, Enter, Del),
  status-bar confirmations (`Page.message`). Reminder rules tab is now real (was an empty stub).
  Archived clients can be restored. Activity History: readable types, full dates, client/team filter.
- Deliberately unchanged: status labels (On Track, EQ Notify…) and milestone names (they are part of sent-alert
  keys); Excel-parity date rules (blackout status uses EDATE like the workbook, blackout date uses DATE()).
- Tests: 73 passing (`tests/test_hardening.py` added; `tests/conftest.py` disposes windows between UI tests).

### 2026-11-23 — v1.1.0: track EQ and CERPAC only
- Decision (user, 23 Nov 2026): **EEPNL is the name of a client, not something to track.** Only EQ positions
  and their CERPACs are tracked for now; other things may be added later (user will say what).
- Removed: EEPNL Quotas page, quota dialog, quota tiles/charts/slicer, quota milestones and email notices
  (`EV_QUOTA_*`, `EV_NON_RENEWABLE`), EQ → quota link, quota import/export, `Quota` model, `compute_quota`.
- Import reads only the EQ & CERPAC sheet (other sheets ignored); "Vacant" expat cells import as blank.
  Export writes one sheet and now includes a NOTES column (EQ notes round-trip).
- DB v8 (`_upgrade_tracking_v8`): strips EEPNL milestones from the saved `notify_kinds`. The `quotas` table and
  `eq_positions.quota_id` are left in the file, unused (nothing deleted). Setting key `quota_lifespan_years`
  kept, now labelled "Maximum EQ lifespan".
- Adding a tracked item later: `rules.SOURCES` + its milestones/`ALL_KINDS`, events in
  `TrackerService._build_events`, tiles/`TILE_GROUPS`, a page, and `db.RECORD_TABLES` (+ `_LABEL_COLUMN`).
  The CERPAC split (v1.2.0, below) is a worked example of all of these.

### 2026-11-23 — v1.2.0: EQ and CERPAC are separate registers
- Decision (user, 23 Nov 2026): CERPAC must not be merged into the EQ table; each gets its own sidebar page,
  view and table. Model: one CERPAC per expat (`cerpacs` table: sn, expat, eq_id → eq_positions ON DELETE SET
  NULL, cerpac_expiry, notes, client_id). An EQ position with no linked CERPAC is vacant; its "Expat" column is
  derived from the linked CERPAC(s). One expat per position is expected (dialog asks to confirm a second one).
- DB v9 (`_upgrade_cerpacs_v9`): copies eq_positions.expat / cerpac_expiry into `cerpacs` (linked by eq_id;
  'Vacant'/blank without a date = no CERPAC). Old columns left in the file, unused. Live data on upgrade:
  49 EQ positions, 40 CERPACs, 9 vacant. Pre-upgrade copy: `%APPDATA%\ImmigrationTracker\backups\
  tracker-20261123-150319-before-cerpac-split.db`.
- Rules: `compute_eq(first_grant, fmi, today, lifespan, expat)` (EQ only); `compute_cerpac(expiry, today)`.
  `R.NO_EQ_POSITION` for unlinked CERPACs.
- Services: `eq_rows` (EQRow.expat = holders) and `cerpac_rows` (CerpacRow.eq = linked EQRow). CERPAC events use
  position = linked EQ title and person = expat, so reminder/matter keys are unchanged (verified identical on the
  live data, 310 milestones). Event/action `record_id` is the CERPAC id; `_stamp_clients` keys by (source, id).
  CERPAC next steps warn when the linked EQ is in blackout/expired or the CERPAC has no position.
- UI: sidebar "EQ Positions" (key `eq`) and "CERPAC" (key `cerpac`, `CerpacPage`, `CerpacDialog`). Dashboard CERPAC
  tiles/chart drill to the CERPAC page with filter key `status`. Activity History type `cerpac` (ITEM_CERPAC).
- Excel: import still reads the combined sheet; each non-vacant row → EQ position + linked CERPAC
  (`ImportReport.cerpacs` = [(position index, Cerpac)]). Export keeps the combined sheet (EXPAT/CERPAC columns from
  the linked CERPAC) and adds a read-only "CERPAC" sheet. Re-import matches CERPACs by expat name and relinks them;
  a position the file shows vacant/held by someone else unlinks the app's CERPAC (kept unless Replace).
- Tests: 80 passing. `tests/records.add_eq()` creates a position + linked CERPAC. `IT_WORKBOOK=<path>` runs the
  workbook tests against another file (the uploaded "Updated - …" workbook was recalculated in Nov, so the
  cached shelf-life check, tied to CACHE_TODAY 15 Oct, differs; everything else matches except Excel error cells
  and rows 51–56 whose EQ expiry is typed 1 day before FMI + 2 years).

### 2026-11-23 — v1.3.0: Notifications in Settings, table filters and search
- Notifications is no longer a sidebar page: it is the "Notifications" tab of Data & Settings
  (`DataPage.notifications`, `NotificationsPage(embedded=True)` = no own scroll area; refreshed only while its
  tab is open). Navigate with `("data", {"tab": "Notifications"})`.
- Search: the top-bar search box is gone; every `TablePage` has its own `search` box (all columns; placeholder
  from `search_hint`). Navigation's {"search": text} calls `page.set_search(text)` (applies immediately).
- Filters: `TablePage(..., filters=[...])` takes `Filter(key, all_label, options, test(row, value))` objects and/or
  the old column tuples; `FilterProxy.set_row_filter(key, fn)`. `options` may be a function of the rows
  (rebuilt on refresh, e.g. years present). `date_filters(svc, date_of, what)` gives year / month / upcoming
  expiry ("expiring": -1 = already expired, else within N days). EQ status filter also offers Vacant / Filled
  (key "status", values R.VACANT / "Filled"); the dashboard Vacant card opens it. CERPAC page has the same date
  filters on CERPAC expiry.
- Tests: 82 passing.

### 2026-11-23 — v1.4.0: readable reminder emails and real test emails
- Email layout (`notifications.py` "Email content"): header band (client + date), headline ("N items need
  attention" / escalation), one-line summary with the soonest expiry, then one table per register (EQ positions,
  CERPACs) sorted by days to expiry: who | where | notice | [no action for] | expiry date + coloured time-left
  marker (red <= 31 days, orange <= 124), next step on a muted line under each row (`_action` strips the repeated
  expiry date from Event.detail). Tables + inline styles only, `bgcolor` attributes, MSO conditional 680px
  wrapper, `@media (max-width:480px)` padding tweaks (classes o / px / c). Verified at 760px and in a 375px
  iframe (headless Edge's minimum window is 504px, so test phone widths inside an iframe). Plain-text part mirrors it.
- Subjects unchanged in shape; "(N already expired)" replaces "next expiry N days ago".
- Test emails: `build_test_email(db, client_id, stage, today)` (stage 0 reminder, 1 second reminder, 2/3
  escalation) from the client's current milestones (`_sample_events`, examples if none), marked [TEST] with a
  banner; `send_test_email(db, client_id, to, stage, today)` never touches sent_alerts. UI: `TestEmailDialog`
  (type, recipients, in-app preview, Open in browser).
- Tests: 86 passing.

### 2026-11-24 — v1.5.0: TWP and business visa registers; EQ day-before expiry
- Source: `Updated (TWP) - Expatriate Quota  CERPAC Tracker.xlsx` (tests run against it; `records.WORKBOOK`).
- `rules.PermitType` (TWP: 90-day stay, 30-day notice; BUSINESS_VISA: 30 / 14) drives DB tables (`twps`,
  `business_visas`), pages (`PermitPage`), tiles, charts, events, emails, import/export. Stay days are from the
  template; notice days are OUR assumption. `departed` (actual departure) is app-only: it closes a stay.
- Milestones: departure if arrival is recorded, else expiry of the unused document; both if it expires first (conflict).
- DB v10: permit tables, `eq_positions.day_before` (workbook rows 51-56: FMI + 2 years - 1 day; detected on import
  from the EXPIRY value, or its formula when not calculated), permit kinds appended to notify_kinds.
- Export writes (FMI+2y)-1 instead of the template's DAY(D-1), and compares the anniversary for Renewable.
- Tests: 97 passing.

### 2026-11-26 — v1.6.0: shared tracker (OneDrive workbook as the central database)
- Constraints from the user: free only; SharePoint needs an IT request so it is out; everyone has organisation
  OneDrive + Excel. Decision: one Excel workbook per client in a shared OneDrive folder is the source of truth.
  Editing happens in Excel (co-authoring merges concurrent edits); OneDrive folder sharing = editors/viewers.
- `shared.py`: per-client link in settings (`shared_file:<cid>` etc.); `sync_client` mirrors the workbook into the
  local DB (reimport `plan_import(mirror=True)`: blank cells clear values) when its mtime/size changed; checked every
  30 s in the UI (background thread), and before every reminder run (UI and `--send-alerts`).
- The app NEVER writes the shared workbook (writing while others co-author would create OneDrive conflict copies).
  Record pages are read-only for shared clients (`Page.shared_block`).
- Action status columns in the workbook drive `matter_status`. `shared_actions` table (DB v11) remembers which
  matters a status was applied to, so a stale "Done" isn't carried to a renewed expiry (new matters stay Not started).
- Reminders: only the laptop named in `<workbook stem> - reminder sender.txt` sends a shared client's emails
  (`may_send` in `run_alerts`). Creator becomes sender.
- Safety: a sync removing ≥5 records and more than half is held ("Apply removal"); backup before removals.
- Workbook layout (export `shared=True`): extra CERPAC NOTES / EQ ACTION STATUS / CERPAC ACTION STATUS columns,
  'Other CERPACs' sheet (unlinked or second expat; EQ POSITION title links it) instead of the CERPAC read sheet,
  200 spare formula rows, dropdown + date validation, header rows locked (no password).
- Checked in real Excel (COM): opens without repair, 0 error cells; re-sync after Excel save = no changes.
- Tests: 104 passing (`tests/test_shared.py`).

### 2026-12-01 — v1.7.0: EQ notice 12 months before expiry; CERPAC expiry on the EQ table
- User asked for the EQ notice at 12 months (was 7). EQ expiry itself unchanged (FMI + 2 years). Status order is now
  On Track → EQ Notify (12) → Heads-up (8) → Blackout (6) → Expired. Milestone renamed "EQ notification (12 months)".
- DB v12 (`_upgrade_eq_notice_v12`): renames the kind in notify_kinds and moves sent 7-month notices onto the
  12-month key of the same expiry (no duplicate email; escalation keeps its start date).
- Export writes MONTH(E)-12 and the header "(12 months to EQ expiry)". test_rules compares the template's L column - 5.
- EQ Positions table: "CERPAC expiry" column (holder's earliest CERPAC expiry; EQRow.cerpac_expiry).
- Checked: live data (copy) has no shared link, so Excel edits do NOT reach the app until a shared tracker is set up.
  End-to-end on an email-disabled copy: Excel edits reached the app's 30-second auto-update in 13 s.
- Tests: 105 passing.

### 2026-12-01 — dashboard: no "Vacant" card (client feedback at demo)
- Clients read "Vacant" as "can be refilled", so the headline card is gone. Five cards in All / EQ / CERPAC views; the
  TWP / Business visa views add "In country" (key `in_country`). EQ page still filters Vacant / Filled positions.
- ResponsiveGrid: equal cards with a short last row (5 as 3 + 2) share the last row evenly (finer grid).

### 2026-12-03 — dashboard cards selectable (supersedes the "no Vacant card" entry above)
- User changed their mind: Vacant card back, Expired / overstay hidden by default, and a choice in Preferences.
- Setting `dashboard_cards` (default "records,actions,due,vacant,health") applies to the All / EQ / CERPAC views;
  TWP / visa views always show PERMIT_CARDS (with in_country, incl. expired). Preferences → "Dashboard cards"
  tick boxes (at least one stays on). `DashboardPage._show_cards()` runs at build time and on each refresh.
- Tests: 106 passing.

## Gotchas
- `EQPosition` no longer has expat/cerpac_expiry: its 6th positional field is now `notes`. Use keywords.
- `run_in_background` threads must have NO Qt parent: deleting a parent while its QThread runs aborts the app.
- A widget not yet placed in a window reports `isHidden()`; check `WA_WState_ExplicitShowHide` too.
- Layout-driven widgets that must reflow (`ResponsiveGrid`, `SplitBar`) need an explicit small minimum width,
  otherwise the current layout's minimum stops them from ever getting the narrower size.
- Tab titles: "&" is a mnemonic; write "&&" (and compare with `.replace("&&", "&")`).
- Don't pipe Python patch scripts containing non-ASCII (·, −, ≤) through PowerShell stdin — they get mangled.
- `QStackedLayout` inside cards with word-wrapped labels ignores child minimum heights → use visibility toggling.
- Offscreen screenshots need `QT_QPA_PLATFORM=offscreen` and `QT_QPA_FONTDIR=C:\Windows\Fonts`.
- Combo filters keep their values in a Python list (`TablePage._filter_data`); Qt `findData` can't match tuples.

## Open items / to confirm with client
- TWP / business visa: notice periods (30 / 14 days), and whether the stay may run past the document's expiry.
- Whether the day-before EQ expiry (rows 51-56) should apply to every position.
- Ayodeji to confirm maximum quota lifespan (4 vs 6 years) — change in Data & Settings, no code change needed.
- Whether EEPNL register notifications should be on by default (currently on).
