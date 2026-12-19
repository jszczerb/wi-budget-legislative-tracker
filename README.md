# Wisconsin DOA Budget & Legislative Tracker (v5.4.0)

Static, GitHub Pages-ready tracker aggregating **only official public Wisconsin government sources** (no The Wheeler Report, no paid/third-party news services, and no LinkedIn scraping).

## What's New in v5.4.0
- **Home Page = Navigation Menu + Daily State Newsletter Narrative (Default Tab):** Opens to a clean 9-item quick-jump menu, compact snapshot strip, and a readable editorial newsletter generated dynamically from `data/data.json` covering:
  - Capitol Schedule & Daybook
  - Bills & Legislative Action (cross-linking matched officials straight to the CRM tab!)
  - Budget & JFC/LFB Moves
  - Admin Rules & Agency Focus
  - Who's Lobbying What
  - Includes an **All State News / Focus Agencies Only** toggle.
- **Lobbying CRM-Style List View (Default on `Lobbying` Tab):** Dense, sortable contact-style table mirroring Officials CRM (`Principal`, `Lobbyists`, `Bills`, `Topics / Focus Agencies`, `Budget Subjects / Rules`, `Positions`) with expandable inline row drawers, `List` / `Cards` toggle, mobile horizontal scroll, and CSV export.
- **100% Compatible with v5.2/v5.3 Backend & Data:** Existing `data/data.json` renders out of the box with zero re-scrape required; `wi_tracker_crm_v5` localStorage notes are untouched.
