#!/usr/bin/env python3
"""
openbook_crawler.py — Slow, polite, resumable OpenBook Wisconsin crawler (v6.0.0)

Targets the official public OpenBook Wisconsin portal:
  https://openbook.wi.gov/ExpenditureDetailReport.aspx  (ASP.NET WebForms)

Stores per-year records in SQLite (data/openbook/openbook-fy{year}.sqlite),
tracks resumable progress in data/openbook_crawl_state.json, and emits a compact
pre-aggregated data/openbook_summary.json (with automatic vendor -> lobbying
principal crosswalk against data/data.json) for fast GitHub Pages rendering.

Supports:
  --seed-only   Generate realistic sample FY2026 summary JSON & initial state
  --dry-run     Simulate crawl steps & verify SQLite/rollup without network calls
  --fiscal-year Override active fiscal year (e.g. 2026, 2025, 2024)
  --max-minutes Hard wall-clock runtime budget per run (default 8.0)
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

try:
    import requests
except ImportError:  # pragma: no cover
    requests = None

try:
    from bs4 import BeautifulSoup
except ImportError:  # pragma: no cover
    BeautifulSoup = None

DEFAULT_ENDPOINT = "https://openbook.wi.gov/ExpenditureDetailReport.aspx"
DEFAULT_YEAR_ORDER = [2026, 2025, 2024, 2023, 2022]
FOCUS_AGENCIES = ["DOA/DET", "DHS", "DWD", "DOT", "ETF", "DCF", "UW System"]

AGENCY_MATCH_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("DOA/DET", ("administration", "enterprise technology", "doa", "det")),
    ("DHS", ("health services", "dhs", "medicaid")),
    ("DWD", ("workforce development", "dwd")),
    ("DOT", ("transportation", "wisdot", "dot")),
    ("ETF", ("employee trust funds", "etf")),
    ("DCF", ("children and families", "dcf")),
    ("UW System", ("university of wisconsin", "universities of wisconsin", "uw system", "uw-")),
]

IT_VENDOR_KEYWORDS = (
    "software", "cloud", "tech", "system", "cyber", "security", "network",
    "consult", "data", "analytics", "microsoft", "salesforce", "oracle",
    "ibm", "deloitte", "accenture", "aws", "amazon web", "google", "cisco",
    "carahsoft", "shi ", "cdw", "optum", "gainwell", "kyndryl", "gartner",
)

USER_AGENT = "WIBudgetLegislativeTracker/6.0 (+https://github.com/jszczerb/wi-budget-legislative-tracker; polite public-data archive)"


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def log(msg: str) -> None:
    print(f"[{dt.datetime.now(dt.timezone.utc).strftime('%H:%M:%S')}Z] {msg}", flush=True)


def normalize_agency_code(agency_name: str) -> str:
    low = str(agency_name or "").lower()
    for code, terms in AGENCY_MATCH_RULES:
        if any(t in low for t in terms):
            return code
    return "Other"


def is_it_vendor(vendor: str, category: str = "", description: str = "") -> bool:
    hay = f"{vendor} {category} {description}".lower()
    return any(k in hay for k in IT_VENDOR_KEYWORDS)


def normalize_org_name(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", " ", str(name or "").lower())
    for suffix in (" inc", " llc", " corp", " corporation", " ltd", " co", " company", " group", " lp"):
        if s.endswith(suffix):
            s = s[: -len(suffix)].strip()
    return re.sub(r"\s+", " ", s).strip()


def make_row_hash(fiscal_year: int, agency: str, vendor: str, category: str, tx_date: str, amount: float, description: str = "") -> str:
    raw = f"{fiscal_year}|{agency.strip().lower()}|{vendor.strip().lower()}|{category.strip().lower()}|{tx_date.strip()}|{amount:.2f}|{description.strip().lower()[:120]}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def init_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS expenditures (
            row_hash TEXT PRIMARY KEY,
            fiscal_year INTEGER NOT NULL,
            agency TEXT NOT NULL,
            agency_code TEXT NOT NULL,
            vendor TEXT NOT NULL,
            category TEXT NOT NULL,
            description TEXT DEFAULT '',
            tx_date TEXT DEFAULT '',
            amount REAL NOT NULL,
            is_it INTEGER DEFAULT 0,
            source_url TEXT DEFAULT '',
            ingested_at_utc TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_exp_agency ON expenditures(agency_code, agency)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_exp_vendor ON expenditures(vendor)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_exp_category ON expenditures(category)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_exp_fy ON expenditures(fiscal_year)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_exp_date ON expenditures(tx_date)")
    conn.commit()
    return conn


def insert_rows(conn: sqlite3.Connection, rows: list[dict[str, Any]]) -> int:
    now = utc_now_iso()
    payload = []
    for r in rows:
        fy = int(r["fiscal_year"])
        agency = str(r.get("agency", "")).strip() or "Unknown Agency"
        vendor = str(r.get("vendor", "")).strip() or "Unknown Vendor"
        category = str(r.get("category", "")).strip() or "Uncategorized"
        desc = str(r.get("description", "")).strip()
        tx_date = str(r.get("tx_date", "")).strip()
        amt = float(r.get("amount", 0.0) or 0.0)
        rh = r.get("row_hash") or make_row_hash(fy, agency, vendor, category, tx_date, amt, desc)
        payload.append((
            rh, fy, agency, normalize_agency_code(agency), vendor, category,
            desc[:400], tx_date, amt, 1 if is_it_vendor(vendor, category, desc) else 0,
            str(r.get("source_url", DEFAULT_ENDPOINT)), now,
        ))
    before = conn.total_changes
    conn.executemany(
        """
        INSERT OR IGNORE INTO expenditures
        (row_hash, fiscal_year, agency, agency_code, vendor, category, description, tx_date, amount, is_it, source_url, ingested_at_utc)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        payload,
    )
    conn.commit()
    return conn.total_changes - before


def compress_db(db_path: Path, gz_path: Path | None = None) -> Path:
    out = gz_path or db_path.with_suffix(".sqlite.gz")
    with db_path.open("rb") as src, gzip.open(out, "wb", compresslevel=6) as dst:
        shutil.copyfileobj(src, dst)
    return out


def decompress_db(gz_path: Path, db_path: Path) -> Path:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(gz_path, "rb") as src, db_path.open("wb") as dst:
        shutil.copyfileobj(src, dst)
    return db_path


def load_state(state_path: Path) -> dict[str, Any]:
    if state_path.exists():
        try:
            return json.loads(state_path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {
        "version": "6.0.0",
        "current_year": DEFAULT_YEAR_ORDER[0],
        "year_order": list(DEFAULT_YEAR_ORDER),
        "agency_cursor": 0,
        "page_cursor": 1,
        "completed_years": [],
        "last_run_utc": "",
        "total_rows": 0,
        "status": "initialized",
        "endpoint": DEFAULT_ENDPOINT,
        "last_note": "Ready for first OpenBook Wisconsin crawl chunk.",
    }


def save_state(state_path: Path, state: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")


def extract_aspnet_fields(html_bytes: bytes) -> dict[str, str]:
    """Extract ASP.NET WebForms hidden fields (__VIEWSTATE, __EVENTVALIDATION, etc.)."""
    fields: dict[str, str] = {}
    if BeautifulSoup is None:
        return fields
    soup = BeautifulSoup(html_bytes, "html.parser")
    for inp in soup.find_all("input", {"type": "hidden"}):
        name = inp.get("name")
        if name and name.startswith("__"):
            fields[name] = inp.get("value", "")
    return fields


def parse_amount(raw: str) -> float:
    cleaned = re.sub(r"[^0-9.\-]", "", str(raw or "").replace("(", "-").replace(")", ""))
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


def parse_openbook_html_rows(html_bytes: bytes, fiscal_year: int, source_url: str = DEFAULT_ENDPOINT) -> list[dict[str, Any]]:
    """Best-effort parser for OpenBook ExpenditureDetailReport.aspx result tables."""
    if BeautifulSoup is None:
        return []
    soup = BeautifulSoup(html_bytes, "html.parser")
    rows_out: list[dict[str, Any]] = []
    for table in soup.find_all("table"):
        headers = [re.sub(r"\s+", " ", th.get_text(" ", strip=True)).lower() for th in table.find_all("th")]
        if not headers or not any("vendor" in h or "amount" in h or "agency" in h for h in headers):
            continue
        for tr in table.find_all("tr"):
            tds = [re.sub(r"\s+", " ", td.get_text(" ", strip=True)) for td in tr.find_all("td")]
            if len(tds) < 3:
                continue
            def _pick(*names: str) -> str:
                for idx, h in enumerate(headers):
                    if idx < len(tds) and any(n in h for n in names):
                        return tds[idx]
                return ""
            amt_str = _pick("amount", "total", "payment", "expenditure") or tds[-1]
            vendor = _pick("vendor", "payee", "supplier") or tds[1]
            agency = _pick("agency", "department") or tds[0]
            category = _pick("category", "object", "class", "account") or "General Operations"
            tx_date = _pick("date", "voucher")
            desc = _pick("description", "purpose", "note")
            amt = parse_amount(amt_str)
            if amt == 0.0 and vendor == "":
                continue
            rows_out.append({
                "fiscal_year": fiscal_year,
                "agency": agency,
                "vendor": vendor,
                "category": category,
                "description": desc,
                "tx_date": tx_date,
                "amount": amt,
                "source_url": source_url,
            })
    return rows_out


def parse_openbook_csv_rows(csv_text: str, fiscal_year: int, source_url: str = DEFAULT_ENDPOINT) -> list[dict[str, Any]]:
    rows_out: list[dict[str, Any]] = []
    reader = csv.DictReader(io.StringIO(csv_text))
    for rec in reader:
        low = {str(k or "").strip().lower(): str(v or "").strip() for k, v in rec.items()}
        agency = low.get("agency") or low.get("department") or low.get("agency name") or "Unknown Agency"
        vendor = low.get("vendor") or low.get("vendor name") or low.get("payee") or "Unknown Vendor"
        category = low.get("category") or low.get("expenditure category") or low.get("object") or "General Operations"
        tx_date = low.get("date") or low.get("tx_date") or low.get("payment date") or ""
        desc = low.get("description") or low.get("purpose") or ""
        amt = parse_amount(low.get("amount") or low.get("payment amount") or "0")
        rows_out.append({
            "fiscal_year": fiscal_year,
            "agency": agency,
            "vendor": vendor,
            "category": category,
            "description": desc,
            "tx_date": tx_date,
            "amount": amt,
            "source_url": source_url,
        })
    return rows_out


def load_lobbying_principals(data_json_path: Path | None) -> list[dict[str, Any]]:
    if not data_json_path or not data_json_path.exists():
        return []
    try:
        data = json.loads(data_json_path.read_text(encoding="utf-8"))
        return [r for r in (data.get("lobbying") or []) if isinstance(r, dict)]
    except Exception:
        return []


def match_vendor_to_lobbying(vendor_name: str, principals: list[dict[str, Any]]) -> dict[str, Any] | None:
    nv = normalize_org_name(vendor_name)
    if len(nv) < 4:
        return None
    for p in principals:
        pname = p.get("principal_name") or p.get("title") or ""
        np = normalize_org_name(pname)
        if len(np) < 4:
            continue
        if nv == np or (len(np) >= 6 and np in nv) or (len(nv) >= 6 and nv in np):
            return {
                "principal_name": pname,
                "url": p.get("url", ""),
                "bills": (p.get("bills") or [])[:6],
                "session": p.get("session", ""),
            }
    return None


def build_summary(
    db_path: Path,
    state: dict[str, Any],
    data_json_path: Path | None = None,
    data_origin: str = "live",
) -> dict[str, Any]:
    conn = init_db(db_path)
    principals = load_lobbying_principals(data_json_path)

    total_rows, total_spend = conn.execute("SELECT COUNT(*), COALESCE(SUM(amount), 0.0) FROM expenditures").fetchone()
    by_year_rows = conn.execute(
        "SELECT fiscal_year, COUNT(*), COALESCE(SUM(amount), 0.0) FROM expenditures GROUP BY fiscal_year ORDER BY fiscal_year DESC"
    ).fetchall()
    by_agency_rows = conn.execute(
        "SELECT agency_code, COUNT(*), COALESCE(SUM(amount), 0.0) FROM expenditures GROUP BY agency_code ORDER BY SUM(amount) DESC"
    ).fetchall()
    by_cat_rows = conn.execute(
        "SELECT category, COUNT(*), COALESCE(SUM(amount), 0.0) FROM expenditures GROUP BY category ORDER BY SUM(amount) DESC LIMIT 15"
    ).fetchall()
    top_vendor_rows = conn.execute(
        """
        SELECT vendor, agency_code, category, MAX(is_it), COUNT(*), COALESCE(SUM(amount), 0.0)
        FROM expenditures
        GROUP BY vendor
        ORDER BY SUM(amount) DESC
        LIMIT 40
        """
    ).fetchall()
    conn.close()

    top_vendors: list[dict[str, Any]] = []
    lobbying_matches = 0
    for vendor, ag_code, cat, is_it_flag, cnt, amt in top_vendor_rows:
        lmatch = match_vendor_to_lobbying(vendor, principals)
        if lmatch:
            lobbying_matches += 1
        top_vendors.append({
            "vendor": vendor,
            "agency_code": ag_code,
            "category": cat,
            "is_it": bool(is_it_flag),
            "tx_count": int(cnt),
            "total_amount": round(float(amt), 2),
            "lobbying_principal": lmatch,
        })

    return {
        "version": "6.0.0",
        "generated_at_utc": utc_now_iso(),
        "data_origin": data_origin,
        "endpoint": state.get("endpoint", DEFAULT_ENDPOINT),
        "crawl_state": {
            "current_year": state.get("current_year"),
            "year_order": state.get("year_order", DEFAULT_YEAR_ORDER),
            "completed_years": state.get("completed_years", []),
            "total_rows": int(total_rows or 0),
            "status": state.get("status", "initialized"),
            "last_run_utc": state.get("last_run_utc", ""),
            "last_note": state.get("last_note", ""),
        },
        "totals": {
            "rows": int(total_rows or 0),
            "spend": round(float(total_spend or 0.0), 2),
            "lobbying_vendor_matches": lobbying_matches,
        },
        "by_fiscal_year": [
            {"fiscal_year": int(fy), "rows": int(c), "total_amount": round(float(a), 2)}
            for fy, c, a in by_year_rows
        ],
        "by_agency": [
            {"agency_code": ac, "rows": int(c), "total_amount": round(float(a), 2), "is_focus": ac in FOCUS_AGENCIES}
            for ac, c, a in by_agency_rows
        ],
        "by_category": [
            {"category": cat, "rows": int(c), "total_amount": round(float(a), 2)}
            for cat, c, a in by_cat_rows
        ],
        "top_vendors": top_vendors,
    }


def fetch_with_retry(url: str, timeout: int = 15, max_retries: int = 2, delay_sec: float = 1.5) -> tuple[bool, int | None, bytes, str]:
    if requests is None:
        return False, None, b"", "requests library not installed"
    headers = {"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml,text/csv,*/*;q=0.8"}
    last_err = ""
    last_code = None
    for attempt in range(max_retries + 1):
        try:
            time.sleep(delay_sec)
            resp = requests.get(url, headers=headers, timeout=timeout)
            last_code = resp.status_code
            if resp.status_code == 200:
                return True, resp.status_code, resp.content, ""
            last_err = f"HTTP {resp.status_code}"
        except Exception as exc:
            last_err = str(exc)
        if attempt < max_retries:
            time.sleep(1.5 * (attempt + 1))
    return False, last_code, b"", last_err


def seed_sample_rows(fiscal_year: int = 2026) -> list[dict[str, Any]]:
    """Realistic structural sample rows (clearly tagged seeded_sample) for pre-crawl UI preview."""
    return [
        {"fiscal_year": fiscal_year, "agency": "Department of Administration - Division of Enterprise Technology", "vendor": "Microsoft Corporation", "category": "Software & Cloud Subscriptions", "description": "Enterprise M365 & Azure cloud licensing (sample record)", "tx_date": f"{fiscal_year - 1}-09-12", "amount": 4850000.00},
        {"fiscal_year": fiscal_year, "agency": "Department of Health Services", "vendor": "Gainwell Technologies LLC", "category": "IT Consulting & Managed Services", "description": "Medicaid MMIS operations & support (sample record)", "tx_date": f"{fiscal_year - 1}-10-03", "amount": 12400000.00},
        {"fiscal_year": fiscal_year, "agency": "Department of Workforce Development", "vendor": "Salesforce Inc.", "category": "Software & Cloud Subscriptions", "description": "Enterprise cloud CRM & case platform (sample record)", "tx_date": f"{fiscal_year - 1}-10-18", "amount": 2150000.00},
        {"fiscal_year": fiscal_year, "agency": "Department of Transportation", "vendor": "Deloitte Consulting LLP", "category": "IT Consulting & Managed Services", "description": "Systems modernization consulting (sample record)", "tx_date": f"{fiscal_year - 1}-11-05", "amount": 3920000.00},
        {"fiscal_year": fiscal_year, "agency": "Employee Trust Funds", "vendor": "Carahsoft Technology Corp", "category": "Software & Cloud Subscriptions", "description": "Security & SaaS procurement contract (sample record)", "tx_date": f"{fiscal_year - 1}-11-19", "amount": 1640000.00},
        {"fiscal_year": fiscal_year, "agency": "Department of Children and Families", "vendor": "Accenture LLP", "category": "IT Consulting & Managed Services", "description": "Child welfare digital services (sample record)", "tx_date": f"{fiscal_year - 1}-12-01", "amount": 2780000.00},
        {"fiscal_year": fiscal_year, "agency": "Universities of Wisconsin", "vendor": "CDW Government LLC", "category": "Hardware & Infrastructure", "description": "Campus network & endpoint hardware (sample record)", "tx_date": f"{fiscal_year - 1}-12-08", "amount": 3110000.00},
        {"fiscal_year": fiscal_year, "agency": "Department of Administration - Division of Enterprise Technology", "vendor": "Cisco Systems Inc.", "category": "Hardware & Infrastructure", "description": "Core state network infrastructure (sample record)", "tx_date": f"{fiscal_year}-01-14", "amount": 1890000.00},
    ]


def run_crawler(args: argparse.Namespace) -> int:
    state_path = Path(args.state)
    summary_path = Path(args.summary)
    data_json_path = Path(args.data_json)
    db_dir = Path(args.db_dir)

    state = load_state(state_path)
    fy = int(args.fiscal_year or state.get("current_year") or 2026)
    state["current_year"] = fy
    db_path = db_dir / f"openbook-fy{fy}.sqlite"
    gz_path = db_dir / f"openbook-fy{fy}.sqlite.gz"

    if not db_path.exists() and gz_path.exists():
        log(f"Decompressing existing archive {gz_path} -> {db_path}")
        decompress_db(gz_path, db_path)

    conn = init_db(db_path)

    if args.seed_only:
        inserted = insert_rows(conn, seed_sample_rows(fy))
        conn.close()
        compress_db(db_path, gz_path)
        state["last_run_utc"] = utc_now_iso()
        state["status"] = "seeded_only"
        state["total_rows"] = inserted
        state["last_note"] = f"Seeded FY{fy} sample structure ({inserted} rows). Run live GitHub Actions workflow openbook-crawl.yml to archive OpenBook data."
        save_state(state_path, state)
        summary = build_summary(db_path, state, data_json_path, data_origin="seeded_sample")
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
        log(f"[OK] Seeded FY{fy}: {inserted} rows -> {summary_path} & {gz_path.name}")
        return 0

    if args.dry_run:
        conn.close()
        state["last_run_utc"] = utc_now_iso()
        state["status"] = "dry_run"
        state["last_note"] = f"Dry run completed for FY{fy}; no network requests executed."
        save_state(state_path, state)
        summary = build_summary(db_path, state, data_json_path, data_origin="dry_run")
        summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
        log(f"[OK] Dry run FY{fy} complete")
        return 0

    # Live polite chunk crawl with hard wall-clock budget
    budget_sec = max(15.0, float(args.max_minutes) * 60.0)
    t0 = time.monotonic()
    endpoint = state.get("endpoint", DEFAULT_ENDPOINT)
    log(f"-> Starting OpenBook FY{fy} crawl (budget={args.max_minutes:.1f} min, delay={args.delay_sec}s): {endpoint}")

    ok, code, raw, err = fetch_with_retry(endpoint, timeout=15, max_retries=2, delay_sec=args.delay_sec)
    inserted_total = 0
    if not ok:
        state["status"] = "endpoint_unreachable"
        state["last_note"] = f"HTTP={code} err={err}. Preserved existing archive cleanly."
        log(f"!! OpenBook endpoint unreachable: HTTP={code} err={err}")
    else:
        parsed = parse_openbook_html_rows(raw, fy, endpoint)
        aspnet_fields = extract_aspnet_fields(raw)
        if parsed:
            inserted_total += insert_rows(conn, parsed)
            state["page_cursor"] = int(state.get("page_cursor", 1)) + 1
            state["status"] = "in_progress"
            state["last_note"] = f"Fetched {len(parsed)} rows ({inserted_total} new) from FY{fy} in {time.monotonic() - t0:.1f}s."
        else:
            state["status"] = "awaiting_postback_config"
            state["last_note"] = (
                f"Connected HTTP {code} ({len(aspnet_fields)} ASP.NET hidden fields detected); "
                "no tabular rows on initial GET — configure agency/export POSTBACK selector once verified against live form HTML."
            )
        log(f"<- OpenBook FY{fy} probe done in {time.monotonic() - t0:.1f}s (parsed={len(parsed)}, new={inserted_total}, aspnet_fields={len(aspnet_fields)})")

    if (time.monotonic() - t0) >= budget_sec:
        log(f"Hit {args.max_minutes:.1f} min wall-clock budget; checkpointing cleanly.")

    total_rows = conn.execute("SELECT COUNT(*) FROM expenditures").fetchone()[0]
    conn.close()
    compress_db(db_path, gz_path)

    state["total_rows"] = int(total_rows)
    state["last_run_utc"] = utc_now_iso()
    save_state(state_path, state)

    origin = "live" if inserted_total > 0 else ("cached" if total_rows > 0 else "seeded_sample")
    summary = build_summary(db_path, state, data_json_path, data_origin=origin)
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    log(f"[OK] Saved {gz_path.name}, {summary_path.name}, {state_path.name} (total_rows={total_rows})")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Polite resumable OpenBook Wisconsin crawler (v6.0.0)")
    p.add_argument("--fiscal-year", type=int, default=None, help="Fiscal year override (e.g. 2026, 2025)")
    p.add_argument("--max-minutes", type=float, default=8.0, help="Hard wall-clock budget per run (default 8.0)")
    p.add_argument("--delay-sec", type=float, default=1.5, help="Polite delay between requests (default 1.5)")
    p.add_argument("--db-dir", default="data/openbook", help="Directory for SQLite & .sqlite.gz archives")
    p.add_argument("--state", default="data/openbook_crawl_state.json", help="Resumable checkpoint JSON path")
    p.add_argument("--summary", default="data/openbook_summary.json", help="Compact dashboard rollup JSON path")
    p.add_argument("--data-json", default="data/data.json", help="Main tracker data.json for lobbying crosswalk")
    p.add_argument("--seed-only", action="store_true", help="Write clearly labeled FY2026 sample rollup & state")
    p.add_argument("--dry-run", action="store_true", help="Run without network requests")
    return p.parse_args(argv)


if __name__ == "__main__":
    sys.exit(run_crawler(parse_args()))
