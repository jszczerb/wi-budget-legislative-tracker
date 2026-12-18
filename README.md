# Wisconsin DOA Budget & Legislative Tracker (v5.2.0)

Static, GitHub Pages-ready tracker aggregating **only official public Wisconsin government sources** (no The Wheeler Report, no paid/third-party news services, and no LinkedIn scraping).

## What's New in v5.2.0 (Runtime Guards & Fast Daily Runs)
- **Target ~2–4 min daily runs (fixes 23+ min stall in v5.1):**
  - Hard wall-clock time budgets per slow stage: **`60s`** for Eye on Lobbying per-bill lookups (capped at top 20 focus bills) and **`90s`** for legislator profile enrichment, exiting cleanly while preserving already-fetched and cached items.
  - Shorter per-item sub-request timeouts (`timeout=10s`, `max_retries=1`) on individual legislator profiles and per-bill lobbying lookups, while keeping the **`45s`** timeout on the single Admin Rules `/code/chr/all` HTML-first request.
  - **7-day legislator profile cache:** Reuses cached `officials` profiles from `--cache-from data/data.json` when `< 7 days` old unless `--refresh-officials` is passed.
  - **Job guardrails & live logs:** Added `timeout-minutes: 10` and `refresh_officials` boolean input in `.github/workflows/update.yml`, plus flushed elapsed-time progress logs (`flush=True`) at every stage and every 20 sub-requests.
- Preserves all v5.1.0 features: Visual Month/Week/List Daybook Calendar, Admin Rules HTML-first speedup, Eye on Lobbying `2025REG`/`2027REG` two-way bill crosswalk, and `localStorage`-backed Officials CRM (`wi_tracker_crm_v5`).
