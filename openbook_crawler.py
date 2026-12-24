#!/usr/bin/env python3
"""Resumable OpenBook Wisconsin SSRS ReportViewer crawler (v7.9.24).

Fetches real expenditure records agency-by-agency from:
    https://openbook.wi.gov/ExpenditureDetailReport.aspx
via ASP.NET WebForms POSTBACK ("View Report") -> SSRS direct CSV export
(Reserved.ReportViewerWebControl.axd?...&Format=CSV), stores deduplicated
rows in per-fiscal-year SQLite archives (openbook-fy{year}.sqlite.gz),
checkpoints progress after every agency in data/openbook_crawl_state.json,
and emits a compact dashboard summary at data/openbook_summary.json.

No Playwright required — pure requests + BeautifulSoup.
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
import urllib.parse
from pathlib import Path
from typing import Any

try:
    import requests
except ImportError:  # pragma: no cover
    requests = None  # type: ignore

try:
    from bs4 import BeautifulSoup
except ImportError:  # pragma: no cover
    BeautifulSoup = None  # type: ignore

DEFAULT_ENDPOINT = "https://openbook.wi.gov/ExpenditureDetailReport.aspx"
DEFAULT_UA = (
    "Mozilla/5.0 (compatible; WI-Budget-Legislative-Tracker/7.9.24; "
    "+https://github.com/jszczerb/wi-budget-legislative-tracker)"
)
FY_SELECT_ID = "ExpReportViewer_ctl04_ctl03_ddValue"
FY_SELECT_NAME = "ExpReportViewer$ctl04$ctl03$ddValue"
AG_SELECT_ID = "ExpReportViewer_ctl04_ctl05_ddValue"
AG_SELECT_NAME = "ExpReportViewer$ctl04$ctl05$ddValue"
VIEW_REPORT_BTN = "ExpReportViewer$ctl04$ctl00"

AGENCY_PREFIX_MAP = {
    "505": "DOA/DET",
    "435": "DHS",
    "445": "DWD",
    "395": "DOT",
    "515": "ETF",
    "437": "DCF",
    "285": "UW System",
    "255": "DPI",
    "410": "DOC",
    "370": "DNR",
    "566": "DOR",
    "115": "DATCP",
    "165": "DSPS",
    "144": "DFI",
    "145": "OCI",
    "155": "PSC",
    "192": "WEDC",
    "485": "DVA",
    "455": "DOJ",
}

IT_VENDOR_KEYWORDS = (
    "microsoft", "salesforce", "deloitte", "accenture", "gainwell", "cdw",
    "gartner", "oracle", "ibm", "sap", "amazon", "aws", "google", "cisco",
    "software", "cloud", "cyber", "network", "telecom", "technology", "systems",
    "it ", "data", "analytics", "carahsoft", "shi international", "insight",
    "unisys", "maximus", "optum", "cgi", "capgemini", "kpmg", "pwc", "ey ",
)


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def log(msg: str) -> None:
    ts = dt.datetime.now(dt.timezone.utc).strftime("%H:%M:%SZ")
    print(f"[{ts}] {msg}", flush=True)


def normalize_agency_code(agency_name: str) -> str:
    raw = (agency_name or "").strip()
    m = re.match(r"^(\d{3})\b", raw)
    if m and m.group(1) in AGENCY_PREFIX_MAP:
        return AGENCY_PREFIX_MAP[m.group(1)]
    low = raw.lower()
    if "administration" in low or "enterprise technology" in low:
        return "DOA/DET"
    if "health services" in low:
        return "DHS"
    if "workforce development" in low:
        return "DWD"
    if "transportation" in low:
        return "DOT"
    if "employee trust" in low:
        return "ETF"
    if "children and families" in low:
        return "DCF"
    if "university" in low or "uw system" in low or "regents" in low:
        return "UW System"
    if "public instruction" in low:
        return "DPI"
    if "corrections" in low:
        return "DOC"
    if "natural resources" in low:
        return "DNR"
    if "revenue" in low:
        return "DOR"
    if raw:
        return raw[:40]
    return "Other"


def is_it_vendor(vendor: str, category: str = "", description: str = "") -> bool:
    hay = f"{vendor} {category} {description}".lower()
    return any(k in hay for k in IT_VENDOR_KEYWORDS)


def normalize_org_name(name: str) -> str:
    s = re.sub(r"[^a-z0-9\s]", " ", (name or "").lower())
    s = re.sub(r"\b(inc|llc|llp|corp|corporation|company|co|ltd|limited|group|the)\b", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def make_row_hash(
    fiscal_year: int,
    agency: str,
    vendor: str,
    category: str,
    tx_date: str,
    amount: float,
    description: str,
) -> str:
    raw = f"{fiscal_year}|{agency}|{vendor}|{category}|{tx_date}|{amount:.2f}|{description}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


_EXPENDITURES_COLUMNS_DDL = """
            row_hash TEXT PRIMARY KEY,
            fiscal_year INTEGER NOT NULL,
            agency_raw TEXT,
            agency_code TEXT,
            vendor TEXT,
            category TEXT,
            tx_date TEXT,
            amount REAL DEFAULT 0.0,
            description TEXT,
            is_it INTEGER DEFAULT 0,
            source_url TEXT,
            data_origin TEXT DEFAULT 'live'
"""

_EXPECTED_COLUMNS = {
    "row_hash": "TEXT",
    "fiscal_year": "INTEGER",
    "agency_raw": "TEXT",
    "agency_code": "TEXT",
    "vendor": "TEXT",
    "category": "TEXT",
    "tx_date": "TEXT",
    "amount": "REAL DEFAULT 0.0",
    "description": "TEXT",
    "is_it": "INTEGER DEFAULT 0",
    "source_url": "TEXT",
    "data_origin": "TEXT DEFAULT 'live'",
}


def _migrate_expenditures_schema(conn: sqlite3.Connection) -> None:
    """Idempotently migrate legacy OpenBook SQLite schemas to the current layout."""
    info = conn.execute("PRAGMA table_info(expenditures)").fetchall()
    if not info:
        return
    cols = {row[1] for row in info}
    # Check for legacy NOT NULL columns not populated by insert_rows() (e.g. agency, ingested_at_utc)
    # or renamed columns (agency -> agency_raw) requiring a clean table rebuild.
    has_blocking_legacy = any(
        (row[1] not in _EXPECTED_COLUMNS and row[3] == 1)
        for row in info
    )
    if has_blocking_legacy or "agency_raw" not in cols:
        agency_expr = "agency_raw" if "agency_raw" in cols else ("agency" if "agency" in cols else "''")
        desc_expr = "description" if "description" in cols else "''"
        if "data_origin" in cols:
            origin_expr = "COALESCE(data_origin, 'cached')"
        else:
            origin_expr = (
                f"CASE WHEN lower(COALESCE({desc_expr}, '')) LIKE '%(sample record)%' "
                "THEN 'seeded_sample' ELSE 'cached' END"
            )
        def _col_or(name: str, default: str) -> str:
            return name if name in cols else default

        conn.execute("DROP TABLE IF EXISTS expenditures_v2")
        conn.execute(f"CREATE TABLE expenditures_v2 ({_EXPENDITURES_COLUMNS_DDL})")
        conn.execute(
            f"""
            INSERT OR IGNORE INTO expenditures_v2 (
                row_hash, fiscal_year, agency_raw, agency_code, vendor,
                category, tx_date, amount, description, is_it, source_url, data_origin
            )
            SELECT
                {_col_or('row_hash', "''")},
                {_col_or('fiscal_year', '0')},
                {agency_expr},
                {_col_or('agency_code', "'Other'")},
                {_col_or('vendor', "''")},
                {_col_or('category', "''")},
                {_col_or('tx_date', "''")},
                {_col_or('amount', '0.0')},
                {desc_expr},
                {_col_or('is_it', '0')},
                {_col_or('source_url', "''")},
                {origin_expr}
            FROM expenditures
            """
        )
        conn.execute("DROP TABLE expenditures")
        conn.execute("ALTER TABLE expenditures_v2 RENAME TO expenditures")
        log("  [migrate] rebuilt legacy expenditures table to current schema")
        return

    for col_name, col_def in _EXPECTED_COLUMNS.items():
        if col_name not in cols:
            conn.execute(f"ALTER TABLE expenditures ADD COLUMN {col_name} {col_def}")
            log(f"  [migrate] added missing column expenditures.{col_name}")


def init_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute(f"CREATE TABLE IF NOT EXISTS expenditures ({_EXPENDITURES_COLUMNS_DDL})")
    _migrate_expenditures_schema(conn)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_exp_fy ON expenditures(fiscal_year)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_exp_agency ON expenditures(agency_code)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_exp_vendor ON expenditures(vendor)")
    conn.commit()
    return conn


def insert_rows(conn: sqlite3.Connection, rows: list[dict[str, Any]]) -> int:
    if not rows:
        return 0
    before = conn.total_changes
    conn.executemany(
        """
        INSERT OR IGNORE INTO expenditures (
            row_hash, fiscal_year, agency_raw, agency_code, vendor,
            category, tx_date, amount, description, is_it, source_url, data_origin
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                r["row_hash"],
                int(r["fiscal_year"]),
                r.get("agency_raw", ""),
                r.get("agency_code", "Other"),
                r.get("vendor", ""),
                r.get("category", ""),
                r.get("tx_date", ""),
                float(r.get("amount", 0.0)),
                r.get("description", ""),
                1 if r.get("is_it") else 0,
                r.get("source_url", DEFAULT_ENDPOINT),
                r.get("data_origin", "live"),
            )
            for r in rows
        ],
    )
    conn.commit()
    return conn.total_changes - before


def clear_seeded_rows(conn: sqlite3.Connection) -> int:
    cols = {row[1] for row in conn.execute("PRAGMA table_info(expenditures)").fetchall()}
    if "data_origin" not in cols:
        _migrate_expenditures_schema(conn)
        conn.commit()
        cols = {row[1] for row in conn.execute("PRAGMA table_info(expenditures)").fetchall()}
        if "data_origin" not in cols:
            return 0
    cur = conn.execute("DELETE FROM expenditures WHERE data_origin = 'seeded_sample'")
    conn.commit()
    return cur.rowcount or 0


def compress_db(db_path: Path, gz_path: Path | None = None) -> Path:
    out = gz_path or db_path.with_suffix(db_path.suffix + ".gz")
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(db_path, "rb") as src, gzip.open(out, "wb", compresslevel=6) as dst:
        shutil.copyfileobj(src, dst)
    return out


def decompress_db(gz_path: Path, db_path: Path) -> Path:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(gz_path, "rb") as src, open(db_path, "wb") as dst:
        shutil.copyfileobj(src, dst)
    return db_path


def load_state(state_path: Path) -> dict[str, Any]:
    if state_path.exists():
        try:
            obj = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    return {
        "version": "7.9.24",
        "current_year": 2026,
        "year_order": [2026, 2025, 2024, 2023, 2022],
        "agency_cursor": 0,
        "total_agencies": 0,
        "page_cursor": 1,
        "completed_years": [],
        "last_run_utc": "",
        "total_rows": 0,
        "status": "initialized",
        "endpoint": DEFAULT_ENDPOINT,
        "last_note": "Initialized resumable OpenBook SSRS CSV crawler.",
    }


def save_state(state_path: Path, state: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state["version"] = "7.9.24"
    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")


def parse_amount(raw: str) -> float:
    s = (raw or "").strip()
    if not s:
        return 0.0
    neg = False
    if s.startswith("(") and s.endswith(")"):
        neg = True
        s = s[1:-1]
    cleaned = re.sub(r"[^0-9.\-]", "", s)
    if not cleaned or cleaned in ("-", ".", "-."):
        return 0.0
    try:
        val = float(cleaned)
        return -abs(val) if neg else val
    except ValueError:
        return 0.0


def _extract_hidden_inputs(soup: Any) -> dict[str, str]:
    fields: dict[str, str] = {}
    for inp in soup.find_all("input", {"type": "hidden"}):
        name = inp.get("name")
        if name:
            fields[name] = inp.get("value") or ""
    return fields


def _extract_select_options(soup: Any, select_id: str) -> list[tuple[str, str]]:
    sel = soup.find("select", {"id": select_id})
    if not sel:
        return []
    out: list[tuple[str, str]] = []
    for opt in sel.find_all("option"):
        val = (opt.get("value") or "").strip()
        txt = " ".join(opt.get_text(" ", strip=True).split())
        if val and txt:
            out.append((val, txt))
    return out


def extract_export_url(html_text: str, base_url: str = DEFAULT_ENDPOINT) -> str | None:
    """Extract SSRS ReportViewer ExportUrlBase from POST HTML/JS and build CSV export URL."""
    m = re.search(r'"ExportUrlBase"\s*:\s*"([^"]+)"', html_text or "")
    if not m:
        m = re.search(r"ExportUrlBase[^\"']*[\"']([^\"']*Reserved\.ReportViewerWebControl\.axd[^\"']*)[\"']", html_text or "")
    if not m:
        return None
    raw_base = m.group(1)
    # Unescape JSON/JS \u0026 -> &
    unesc = raw_base.replace("\\u0026", "&").replace("\\/", "/")
    if re.search(r"[&?]Format=[^&]+", unesc):
        return urllib.parse.urljoin(base_url, unesc)
    if unesc.endswith("Format="):
        return urllib.parse.urljoin(base_url, unesc + "CSV")
    return urllib.parse.urljoin(base_url, unesc + ("CSV" if unesc.endswith("=") else "&Format=CSV"))


def parse_openbook_csv_rows(
    csv_text: str,
    fiscal_year: int,
    agency_label_fallback: str = "",
    source_url: str = DEFAULT_ENDPOINT,
) -> list[dict[str, Any]]:
    """Parse OpenBook SSRS CSV export (handles both named columns and textbox* layout)."""
    if not csv_text or not csv_text.strip():
        return []
    cleaned_text = csv_text.lstrip("\ufeff")
    reader = csv.DictReader(io.StringIO(cleaned_text))
    if not reader.fieldnames:
        return []

    raw_rows = list(reader)
    if not raw_rows:
        return []

    # Helper: pick first matching non-empty column by header substring
    fnames = [str(f or "") for f in reader.fieldnames]
    low_map = {f.lower().strip(): f for f in fnames}

    def _find_col(candidates: tuple[str, ...]) -> str | None:
        for c in candidates:
            if c in low_map:
                return low_map[c]
        for c in candidates:
            for lk, orig in low_map.items():
                if c in lk:
                    return orig
        return None

    col_agency = _find_col(("agency", "department"))
    col_program = _find_col(("program", "prog"))
    col_alpha = _find_col(("alpha",))
    col_title = _find_col(("title", "appropriation"))
    col_fund = _find_col(("fund_source_code", "fund", "source"))
    col_fy = _find_col(("fiscal_year", "fy"))
    col_qtr = _find_col(("quarter", "date", "qtr"))
    col_vendor = _find_col(("vendor", "payee", "supplier"))
    col_amount = _find_col(("amount", "expenditure", "total", "paid"))
    col_cat = _find_col(("category", "object", "class", "expense_type"))
    col_desc = _find_col(("description", "detail", "memo"))

    # If SSRS exported generic textbox* columns, infer amount column (most numeric currency values)
    textbox_cols = [f for f in fnames if f.lower().startswith("textbox")]
    if not col_amount and textbox_cols:
        best_col = None
        best_hits = 0
        for tc in textbox_cols:
            hits = 0
            for rr in raw_rows[:200]:
                v = (rr.get(tc) or "").strip()
                if v and re.match(r"^\(?-?\$?[0-9,]+\.?[0-9]*\)?$", v):
                    if parse_amount(v) != 0.0:
                        hits += 1
            if hits > best_hits:
                best_hits = hits
                best_col = tc
        col_amount = best_col

    rows_out: list[dict[str, Any]] = []
    for rr in raw_rows:
        # Skip empty separator rows like ",,,,,,,,,,"
        if not any((v or "").strip() for v in rr.values() if isinstance(v, str)):
            continue

        agency_raw = ((rr.get(col_agency) if col_agency else "") or agency_label_fallback).strip()
        agency_code = normalize_agency_code(agency_raw)
        program = (rr.get(col_program) if col_program else "") or ""
        title = (rr.get(col_title) if col_title else "") or ""
        alpha = (rr.get(col_alpha) if col_alpha else "") or ""
        fund = (rr.get(col_fund) if col_fund else "") or ""
        fy_raw = (rr.get(col_fy) if col_fy else "") or ""
        qtr = (rr.get(col_qtr) if col_qtr else "") or ""
        vendor = (rr.get(col_vendor) if col_vendor else "") or ""
        category = (rr.get(col_cat) if col_cat else "") or ""
        desc = (rr.get(col_desc) if col_desc else "") or ""
        amount_raw = (rr.get(col_amount) if col_amount else "") or ""
        amount = parse_amount(amount_raw)

        # Fallback labels from SSRS appropriation/program structure when vendor column isn't present
        if not vendor:
            # Look for non-numeric textbox description or fall back to Title / Program
            other_text = " ".join(
                (rr.get(tc) or "").strip()
                for tc in textbox_cols
                if tc != col_amount and (rr.get(tc) or "").strip() and not re.match(r"^\(?-?\$?[0-9,]+\.?[0-9]*\)?$", (rr.get(tc) or "").strip())
            ).strip()
            vendor = (other_text or title or program or agency_raw).strip()[:120]
        if not category:
            category = (f"Fund {fund}" if fund else (title or program or "State Expenditure")).strip()[:90]
        if not desc:
            parts = [p.strip() for p in (program, alpha, title, fund, qtr) if p and p.strip()]
            desc = " | ".join(parts)[:220]

        if not agency_raw and not title and amount == 0.0:
            continue

        row_fy = int(re.sub(r"[^0-9]", "", fy_raw)[:4]) if re.search(r"20\d{2}", fy_raw) else fiscal_year
        tx_date = qtr.strip() or f"FY{row_fy}"

        rh = make_row_hash(row_fy, agency_code, vendor, category, tx_date, amount, desc)
        rows_out.append({
            "row_hash": rh,
            "fiscal_year": row_fy,
            "agency_raw": agency_raw,
            "agency_code": agency_code,
            "vendor": vendor,
            "category": category,
            "tx_date": tx_date,
            "amount": amount,
            "description": desc,
            "is_it": is_it_vendor(vendor, category, desc),
            "source_url": source_url,
            "data_origin": "live",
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
        np = normalize_org_name(str(p.get("principal") or p.get("title") or ""))
        if len(np) >= 4 and (nv == np or nv in np or np in nv):
            return {
                "principal": p.get("principal") or p.get("title"),
                "url": p.get("url") or "",
                "total_spent": p.get("total_spent"),
            }
    return None


def build_summary(
    db_path: Path,
    state: dict[str, Any],
    data_json_path: Path | None,
    data_origin: str = "live",
) -> dict[str, Any]:
    conn = sqlite3.connect(str(db_path))
    total_rows, total_spend = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(amount), 0.0) FROM expenditures"
    ).fetchone()

    by_fy = [
        {"fiscal_year": int(fy), "rows": int(cnt), "total_amount": round(float(amt or 0.0), 2)}
        for fy, cnt, amt in conn.execute(
            "SELECT fiscal_year, COUNT(*), SUM(amount) FROM expenditures GROUP BY fiscal_year ORDER BY fiscal_year DESC"
        ).fetchall()
    ]

    focus_set = set(AGENCY_PREFIX_MAP.values())
    by_agency = [
        {
            "agency_code": ag or "Other",
            "rows": int(cnt),
            "total_amount": round(float(amt or 0.0), 2),
            "is_focus": (ag in focus_set),
        }
        for ag, cnt, amt in conn.execute(
            "SELECT agency_code, COUNT(*), SUM(amount) FROM expenditures GROUP BY agency_code ORDER BY SUM(amount) DESC LIMIT 40"
        ).fetchall()
    ]

    by_category = [
        {"category": cat or "Uncategorized", "rows": int(cnt), "total_amount": round(float(amt or 0.0), 2)}
        for cat, cnt, amt in conn.execute(
            "SELECT category, COUNT(*), SUM(amount) FROM expenditures GROUP BY category ORDER BY SUM(amount) DESC LIMIT 20"
        ).fetchall()
    ]

    principals = load_lobbying_principals(data_json_path)
    top_vendors = []
    lobbying_matches = 0
    for vendor, ag, cat, is_it_flag, tx_cnt, amt in conn.execute(
        """
        SELECT vendor, agency_code, category, MAX(is_it), COUNT(*), SUM(amount)
        FROM expenditures
        GROUP BY vendor, agency_code, category
        ORDER BY SUM(amount) DESC
        LIMIT 30
        """
    ).fetchall():
        lm = match_vendor_to_lobbying(vendor or "", principals)
        if lm:
            lobbying_matches += 1
        top_vendors.append({
            "vendor": vendor or "Unknown",
            "agency_code": ag or "Other",
            "category": cat or "",
            "is_it": bool(is_it_flag),
            "tx_count": int(tx_cnt),
            "total_amount": round(float(amt or 0.0), 2),
            "lobbying_principal": lm,
        })

    sample_rows = [
        {
            "fiscal_year": int(fy),
            "agency_code": ag or "Other",
            "vendor": v or "",
            "category": cat or "",
            "tx_date": td or "",
            "amount": round(float(amt or 0.0), 2),
            "description": desc or "",
        }
        for fy, ag, v, cat, td, amt, desc in conn.execute(
            "SELECT fiscal_year, agency_code, vendor, category, tx_date, amount, description FROM expenditures ORDER BY amount DESC LIMIT 25"
        ).fetchall()
    ]
    conn.close()

    return {
        "version": "7.9.24",
        "generated_at_utc": utc_now_iso(),
        "data_origin": data_origin,
        "endpoint": state.get("endpoint", DEFAULT_ENDPOINT),
        "crawl_state": {
            "current_year": state.get("current_year"),
            "year_order": state.get("year_order", [2026, 2025, 2024, 2023, 2022]),
            "agency_cursor": int(state.get("agency_cursor", 0)),
            "total_agencies": int(state.get("total_agencies", 0)),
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
        "by_fiscal_year": by_fy,
        "by_agency": by_agency,
        "by_category": by_category,
        "top_vendors": top_vendors,
        "sample_rows": sample_rows,
    }


def _fetch_agency_csv(
    sess: Any,
    endpoint: str,
    fy_val: str,
    ag_val: str,
    timeout_post: int = 60,
    timeout_csv: int = 90,
) -> tuple[bool, str, str]:
    """Perform fresh GET -> POST View Report -> SSRS CSV download for one (fiscal_year, agency)."""
    try:
        r1 = sess.get(endpoint, timeout=(15, 30))
        if r1.status_code != 200:
            return False, "", f"GET HTTP {r1.status_code}"
        soup = BeautifulSoup(r1.text, "html.parser")
        form_data = _extract_hidden_inputs(soup)
        form_data[FY_SELECT_NAME] = fy_val
        form_data[AG_SELECT_NAME] = ag_val
        form_data[VIEW_REPORT_BTN] = "View Report"

        r2 = sess.post(endpoint, data=form_data, timeout=(15, timeout_post))
        if r2.status_code != 200:
            return False, "", f"POST HTTP {r2.status_code}"

        csv_url = extract_export_url(r2.text, endpoint)
        if not csv_url:
            return False, "", "No SSRS ExportUrlBase found in POST response"

        r3 = sess.get(csv_url, timeout=(15, timeout_csv))
        if r3.status_code != 200:
            return False, "", f"CSV HTTP {r3.status_code}"
        return True, r3.text, ""
    except Exception as exc:
        return False, "", f"{type(exc).__name__}: {exc}"


def run_crawler(args: argparse.Namespace) -> int:
    state_path = Path(args.state)
    summary_path = Path(args.summary)
    data_json_path = Path(args.data_json)
    db_dir = Path(args.db_dir)

    state = load_state(state_path)
    year_order = state.get("year_order") or [2026, 2025, 2024, 2023, 2022]
    fy = int(args.fiscal_year or state.get("current_year") or 2026)
    state["current_year"] = fy
    db_path = db_dir / f"openbook-fy{fy}.sqlite"
    gz_path = db_dir / f"openbook-fy{fy}.sqlite.gz"

    if not db_path.exists() and gz_path.exists():
        log(f"Decompressing existing archive {gz_path} -> {db_path}")
        decompress_db(gz_path, db_path)

    conn = init_db(db_path)

    if args.dry_run:
        conn.close()
        state["last_run_utc"] = utc_now_iso()
        state["status"] = "dry_run"
        state["last_note"] = f"Dry run completed for FY{fy}; no network requests executed."
        save_state(state_path, state)
        summary = build_summary(db_path, state, data_json_path, data_origin="dry_run")
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
        log(f"[OK] Dry run FY{fy} complete")
        return 0

    if requests is None or BeautifulSoup is None:
        log("!! Missing requests or beautifulsoup4")
        conn.close()
        return 1

    endpoint = state.get("endpoint", DEFAULT_ENDPOINT)
    budget_sec = max(30.0, float(args.max_minutes) * 60.0)
    max_batches = int(args.max_batches or os.environ.get("OPENBOOK_MAX_BATCHES", "12") or "12")
    delay_sec = max(0.5, float(args.delay_sec))
    t0 = time.monotonic()

    sess = requests.Session()
    sess.headers.update({"User-Agent": DEFAULT_UA})

    log(f"-> Discovering OpenBook FY{fy} options from {endpoint}")
    try:
        r0 = sess.get(endpoint, timeout=(15, 30))
        if r0.status_code != 200:
            raise RuntimeError(f"HTTP {r0.status_code}")
        s0 = BeautifulSoup(r0.text, "html.parser")
    except Exception as exc:
        state["status"] = "endpoint_unreachable"
        state["last_note"] = f"GET failed: {type(exc).__name__}: {exc}. Preserved archive."
        state["last_run_utc"] = utc_now_iso()
        save_state(state_path, state)
        conn.close()
        log(f"!! OpenBook endpoint unreachable: {exc}")
        return 0

    fy_opts = _extract_select_options(s0, FY_SELECT_ID)
    fy_val = next((v for v, t in fy_opts if str(fy) in t), None)
    all_ag_opts = _extract_select_options(s0, AG_SELECT_ID)
    agencies = [
        (v, t) for v, t in all_ag_opts
        if v != "0" and "select a value" not in t.lower() and "all agencies" not in t.lower()
    ]
    state["total_agencies"] = len(agencies)

    if not fy_val or not agencies:
        state["status"] = "form_changed"
        state["last_note"] = f"FY{fy} option={fy_val!r}, agencies={len(agencies)}. Check live SSRS form IDs."
        state["last_run_utc"] = utc_now_iso()
        save_state(state_path, state)
        conn.close()
        log(f"!! Could not resolve FY{fy} or agency dropdowns.")
        return 0

    cursor = int(state.get("agency_cursor", 0))
    if cursor >= len(agencies):
        cursor = 0

    inserted_total = 0
    fetched_agencies = 0
    errors: list[str] = []
    seeded_cleared = False

    log(f"-> Resuming FY{fy} at agency {cursor + 1}/{len(agencies)} (max_batches={max_batches}, budget={args.max_minutes:.1f}m)")

    while cursor < len(agencies) and fetched_agencies < max_batches:
        elapsed = time.monotonic() - t0
        if elapsed >= (budget_sec - 30.0):
            log(f"Approaching {args.max_minutes:.1f}m wall-clock budget ({elapsed:.0f}s); checkpointing cleanly.")
            break

        ag_val, ag_label = agencies[cursor]
        t_ag = time.monotonic()
        ok, csv_text, err = _fetch_agency_csv(sess, endpoint, fy_val, ag_val)
        if not ok:
            errors.append(f"{ag_label}: {err}")
            log(f"  [{cursor + 1}/{len(agencies)}] FY{fy} {ag_label} -> ERR {err}")
        else:
            parsed = parse_openbook_csv_rows(csv_text, fy, agency_label_fallback=ag_label, source_url=endpoint)
            if parsed and not seeded_cleared:
                cleared = clear_seeded_rows(conn)
                if cleared:
                    log(f"  [cleanup] removed {cleared} seeded_sample placeholder rows")
                seeded_cleared = True
            new_cnt = insert_rows(conn, parsed)
            inserted_total += new_cnt
            log(f"  [{cursor + 1}/{len(agencies)}] FY{fy} {ag_label} -> parsed={len(parsed)} new={new_cnt} ({time.monotonic() - t_ag:.1f}s)")

        cursor += 1
        fetched_agencies += 1
        state["agency_cursor"] = cursor
        state["last_run_utc"] = utc_now_iso()
        save_state(state_path, state)
        if cursor < len(agencies) and fetched_agencies < max_batches:
            time.sleep(delay_sec)

    # Check if this fiscal year is complete
    completed_years = list(state.get("completed_years") or [])
    if cursor >= len(agencies):
        if fy not in completed_years:
            completed_years.append(fy)
        state["completed_years"] = completed_years
        remaining = [y for y in year_order if y not in completed_years]
        if remaining:
            state["current_year"] = remaining[0]
            state["agency_cursor"] = 0
            state["status"] = "in_progress"
            state["last_note"] = f"Completed FY{fy} ({len(agencies)} agencies). Next run starts FY{remaining[0]}."
        else:
            state["status"] = "complete"
            state["last_note"] = f"All {len(year_order)} fiscal years archived ({completed_years})."
    else:
        state["status"] = "in_progress"
        err_note = f"; {len(errors)} errors (e.g. {errors[0][:80]})" if errors else ""
        state["last_note"] = (
            f"FY{fy} {cursor}/{len(agencies)} agencies processed "
            f"(+{inserted_total} new rows in {time.monotonic() - t0:.1f}s){err_note}."
        )

    total_rows = conn.execute("SELECT COUNT(*) FROM expenditures").fetchone()[0]
    live_rows = conn.execute("SELECT COUNT(*) FROM expenditures WHERE data_origin = 'live'").fetchone()[0]
    conn.close()
    compress_db(db_path, gz_path)

    state["total_rows"] = int(total_rows)
    state["last_run_utc"] = utc_now_iso()
    save_state(state_path, state)

    origin = "live" if live_rows > 0 else ("cached" if total_rows > 0 else "seeded_sample")
    summary = build_summary(db_path, state, data_json_path, data_origin=origin)
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    log(f"[OK] Saved {gz_path.name}, {summary_path.name}, {state_path.name} (total_rows={total_rows}, live_rows={live_rows}, status={state['status']})")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Resumable OpenBook Wisconsin SSRS CSV crawler (v7.9.24)")
    p.add_argument("--fiscal-year", type=int, default=0, help="Override active fiscal year (e.g. 2026)")
    p.add_argument("--max-minutes", type=float, default=12.0, help="Hard wall-clock runtime budget (minutes)")
    p.add_argument("--max-batches", type=int, default=12, help="Max agencies to fetch per run")
    p.add_argument("--delay-sec", type=float, default=1.5, help="Polite delay between agency requests (seconds)")
    p.add_argument("--state", default="data/openbook_crawl_state.json", help="Resumable checkpoint JSON path")
    p.add_argument("--summary", default="data/openbook_summary.json", help="Compact dashboard summary JSON path")
    p.add_argument("--data-json", default="data/data.json", help="Tracker data.json for lobbying crosswalk")
    p.add_argument("--db-dir", default="data/openbook", help="Directory for per-FY SQLite archives")
    p.add_argument("--dry-run", action="store_true", help="No network calls; write state/summary only")
    return p.parse_args(argv)


if __name__ == "__main__":
    sys.exit(run_crawler(parse_args()))
