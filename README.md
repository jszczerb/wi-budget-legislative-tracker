# Wisconsin DOA Budget & Legislative Tracker (v5.3.0)

Static, GitHub Pages-ready tracker aggregating **only official public Wisconsin government sources** (no The Wheeler Report, no paid/third-party news services, and no LinkedIn scraping).

## What's New in v5.3.0
- **Salesforce-Style CRM List View (Default):** Replaces the stacked business card layout in **Officials CRM** with a dense, sortable contact table (`Name`, `Role / District`, `Party`, `Contact`, `Committees & Focus Tags`, inline `Status` dropdown saved immediately to `localStorage`, `Last Outreach`, and compact `LinkedIn` link/search icon).
- **Expandable Inline Row Drawer:** Click any row to expand full committee roles, Capitol room/address, staff/aides, term info, official profile link, custom tags, manual LinkedIn URL override, and personal notes.
- **View Toggle & Full Compatibility:** Keeps a lightweight `List` (default) / `Cards` toggle in the CRM toolbar, exact same `wi_tracker_crm_v5` `localStorage` key, CSV export, JSON Backup/Import, and 100% unchanged `data/data.json` schema.
- Preserves all v5.2.0 runtime guards (60s/90s budgets, 10s/1-retry sub-requests, 7-day profile cache, `timeout-minutes: 10`), Visual Month/Week/List Daybook Calendar, Admin Rules HTML-first speedup, and Eye on Lobbying two-way bill crosswalk.
