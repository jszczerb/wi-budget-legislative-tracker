# Wisconsin DOA Budget & Legislative Tracker (v1)

Public-data tracker aggregating Wisconsin DOA State Budget Office 2027–29 biennial budget requests and Wisconsin Legislature bills, committee notices, calendars, and administrative rules.

## Quick Start (Local)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Offline / seeded test build
python3 scraper.py --config config.json --output data/data.json --seed-only

# Live scrape (with automatic fallback to seeded data if an endpoint is unreachable)
python3 scraper.py --config config.json --output data/data.json --parse-pdfs

# Serve dashboard locally
python3 -m http.server 8000
# Open http://localhost:8000
```

## Repository Layout

- `config.json` — Verified DOA SBO 2027–29 URLs, Legislature endpoints, focus agencies, and IT/procurement keyword filters.
- `scraper.py` — Python scraper/aggregator producing `data/data.json`.
- `index.html` — Single-file static web dashboard (GitHub Pages ready) reading `data/data.json` with inline fallback.
- `data/data.json` — Generated JSON dataset (clearly marked when seeded fallback data is present).
- `.github/workflows/update.yml` — Scheduled GitHub Actions workflow refreshing `data/data.json` twice weekly (Tue/Thu).
- `requirements.txt` — Python dependencies (`requests`, `beautifulsoup4`, `pypdf`).

## Hosting Free on GitHub Pages

1. Push this directory to a GitHub repository.
2. Enable **Settings → Pages → Build and deployment → Deploy from a branch** (`main` / `/ (root)`).
3. Ensure **Settings → Actions → General → Workflow permissions** allows **Read and write permissions**.
4. Run the **Update Wisconsin Budget & Legislative Tracker Data** workflow manually once (or wait for the Tue/Thu schedule).
