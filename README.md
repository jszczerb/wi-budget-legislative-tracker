# Wisconsin DOA Budget & Legislative Tracker (v4)

Public-data tracker aggregating **only official Wisconsin government sources** (no paid or third-party news feeds): DOA State Budget Office 2027–29 budget requests, WI Legislature bills, committees, administrative rules, Capitol Daybook/calendars, JFC/LFB motions & papers, executive/floor actions, and Wisconsin Ethics Commission Eye on Lobbying public lookup signals.

## What's New in v4
- **Retry & timeout hardening:** Exponential backoff (`3` retries, `1.5s/3s/6s`), polite `1.0s` delay between `docs.legis.wisconsin.gov` requests, and a `45s` timeout for the Admin Rules `/code/chr/all` HTML fallback.
- **Cached fallback:** Pass `--cache-from data/data.json` (enabled in GitHub Actions) to preserve previously scraped live rows (`mode: "cached"`) if an endpoint temporarily times out.
- **5 new official public data sections:** Capitol Daybook & Calendars, JFC/LFB Budget Motions & Papers, Executive & Floor Actions, Eye on Lobbying (Ethics Commission), and a focus-agency **Daily Digest**.
- **Dashboard health strip:** Per-source health badges (`live`, `cached`, `seeded_fallback`) and timestamps displayed directly above the tabs alongside the full collapsible diagnostics table.

## Quick Start (Local)
```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python3 scraper.py --config config.json --output data/data.json --seed-only
python3 scraper.py --config config.json --output data/data.json --cache-from data/data.json --parse-pdfs
python3 -m http.server 8000
```
