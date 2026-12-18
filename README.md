# Wisconsin DOA Budget & Legislative Tracker (v5.1.0)

Static, GitHub Pages-ready tracker aggregating **only official public Wisconsin government sources** (no The Wheeler Report, no paid/third-party news services, and no LinkedIn scraping).

## What's New in v5.1.0
- **Real Visual Calendar UI (`Daybook Calendar` tab):** Switch seamlessly between **Month Grid** (Sun–Sat, Prev/Next/Today buttons, highlighted current day), **Week / Agenda View**, and the classic **List / Table** view.
- **Color-coded event pills:** Floor Session, Committee Hearing, JFC / Budget, Executive Action, and Admin Rule / Deadline — click any day or pill to open a crisp detail drawer/panel with full title, parsed time, agency tags, summary, and official source link.
- **Quick calendar filter chips:** All, Floor, Hearings, Budget/JFC, Exec/Rules, Focus Agencies only, plus a collapsible **Upcoming / Undated Items** strip so zero scraped records disappear.
- **Normalized ISO dates & times in `scraper.py`:** Automatically parses `YYYY-MM-DD`, `MM/DD/YYYY`, and `Month D, YYYY` plus times across `daybook`, `lfb_motions`, `executive_actions`, and `admin_rules`.
- Preserves all v5.0.0 capabilities: Admin Rules HTML-first (`45s` timeout), Eye on Lobbying `2025REG`/`2027REG` two-way bill crosswalk, and `localStorage`-backed Officials CRM.
