# Wisconsin DOA Budget & Legislative Tracker (v3)

Public-data tracker aggregating Wisconsin DOA State Budget Office 2027–29 biennial budget requests and Wisconsin Legislature bills, committee notices, calendars, and administrative rules.

## What Changed in v3
- **WI Legislature Bills fix:** Targets real chamber bill listing paths (`/2025/proposals/reg/asm/bill`, `/2025/proposals/reg/sen/bill`, and `/2027/...`) and their RSS feeds (`/feed/{session}/proposals/reg/asm/bill`, `/sen/bill`) instead of stopping at `/proposals/reg`.
- **WI Legislature Committees fix:** Uses case-insensitive `/committees/` matching (handles `/Joint/...` vs `/joint/...`), recognizes real numeric committee pages (`/committees/{chamber}/{id}`), and extracts full row/heading context when matching `priority_committees`.
- **Unmatched-link diagnostics:** Whenever `raw_links_found > 0` and `matched_count == 0`, `sources_status` captures up to 10 `sample_unmatched_hrefs` (`{href, text}`) so debugging never flies blind.
- **Node 24 Actions bump:** Upgraded `actions/checkout@v5` and `actions/setup-python@v6` in `.github/workflows/update.yml`.
- **Preserved live sources:** DOA State Budget Office (`CurrentBiennialBudget.aspx` + direct PDFs) and Admin Rules (`/code/chr/all`) remain untouched from Run #2 (`a16caeb`).

## Quick Start
```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python3 scraper.py --config config.json --output data/data.json --seed-only
python3 scraper.py --config config.json --output data/data.json --parse-pdfs
python3 -m http.server 8000
```
