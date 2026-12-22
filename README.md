# Wisconsin DOA Budget & Legislative Tracker (v6.0.0)

Static, GitHub Pages-ready tracker aggregating **only official public Wisconsin government sources** (no The Wheeler Report, no paid/third-party news services, and no LinkedIn scraping).

## What's New in v6.0.0
- **Polite, Resumable OpenBook Wisconsin Crawler (`openbook_crawler.py`):** Targets `https://openbook.wi.gov/ExpenditureDetailReport.aspx`, starting with **FY2026** and stepping backward (`FY2025`, `FY2024`, ...). Stores deduplicated, indexed records in per-year SQLite archives (`openbook-fy{year}.sqlite.gz`) on a pinned **GitHub Releases** tag (`openbook-data`).
- **Separate Slow-Crawl Workflow (`.github/workflows/openbook-crawl.yml`):** Runs independently from the fast daily `update.yml` on an off-peak schedule (`40 3,15 * * *`, `timeout-minutes: 15`, configurable `fiscal_year` and `max_minutes` default `8`). Commits only compact `data/openbook_summary.json` + `data/openbook_crawl_state.json` to git.
- **Vendor-to-Lobbying Crosswalk & Spending Tab (`index.html`):** Adds a **Spending (OpenBook)** tab, Home quick-jump card, and newsletter line showing crawl progress, agency spend rollup, sortable top-vendors / IT-spend table, and **Lobbying Principal badges** when a vendor also lobbies Madison.
- Preserves **every** v5.4.0 feature intact (`Home` newsletter + menu, sortable `Lobbying` list, sortable `Officials CRM` list with `wi_tracker_crm_v5` localStorage untouched, visual Month/Week/List `Daybook Calendar`, Admin Rules HTML-first, and `update.yml` runtime budgets).

## Legal Notice & Copyright
© 2026 Wisconsin Dispatch / Wisconsin Budget & Legislative Tracker — All Rights Reserved.

Original software code, scraper architecture, UI design, Auggie Kowalski commentary, custom illustrations/banners, prompts, curated briefs, and dashboard layouts are protected by copyright. Underlying Wisconsin government records, statutes, bills, and public filings remain in the public domain and are provided strictly "as is" without warranty. This project is independent and unofficial, and **Auggie Kowalski** is a fictional editorial persona whose AI-assisted columns and briefs are for informational purposes only.
