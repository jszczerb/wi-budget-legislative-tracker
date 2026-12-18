# Wisconsin DOA Budget & Legislative Tracker (v2)

Public-data tracker aggregating Wisconsin DOA State Budget Office 2027–29 biennial budget requests and Wisconsin Legislature bills, committee notices, calendars, and administrative rules.

## What's New in v2
- **DOA 401 fix:** Uses public HTML landing page (`CurrentBiennialBudget.aspx`) and verifies direct 2027–29 PDF URLs instead of hitting the authenticated SharePoint directory (`/budget/SBO/`).
- **WI Legislature live parsing fix:** Pulls official RSS/Atom feeds (`/feed/...`) first, falls back to real subpages (`/proposals/reg`, `/committees/joint`, `/senate`, `/assembly`), and filters on full row/item text instead of short anchor labels.
- **Multi-session readiness:** Configures `legislative_sessions: ["2027", "2025"]` so the tracker automatically picks up the 2027–28 session in January 2027 while continuing to pull 2025 session data today.
- **Source diagnostics:** `sources_status` now logs `strategy`, `http_status`, `raw_links_found`, and `matched_count` (displayed in the dashboard Diagnostics panel and GitHub Actions logs).

## Quick Start (Local)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Offline / seeded test build
python3 scraper.py --config config.json --output data/data.json --seed-only

# Live scrape with PDF snippet extraction
python3 scraper.py --config config.json --output data/data.json --parse-pdfs

# Serve dashboard locally
python3 -m http.server 8000
```

## GitHub Pages Deployment
1. Push repository contents (preserving `.github/workflows/update.yml` and `data/data.json`).
2. Set **Settings → Pages** to deploy from `main` / `/ (root)`.
3. Ensure **Settings → Actions → General → Workflow permissions** enables **Read and write permissions**.
4. Trigger **Actions → Update Wisconsin Budget & Legislative Tracker Data → Run workflow** and inspect the new diagnostics summary step.
