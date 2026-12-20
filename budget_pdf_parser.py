#!/usr/bin/env python3
"""Incremental Wisconsin DOA Budget PDF parser & walkthrough dashboard generator (v7.7.0).

For every document in `budget_requests`, downloads the PDF (skipping unchanged PDFs
via ETag/Last-Modified/SHA-256 state cache), extracts structured Decision Items (DINs)
with FY28/FY29/Biennial totals, FTE positions, fund sources, narrative summaries, and
exact PDF page numbers (falling back to section-by-section walkthrough items for
statewide policy PDFs without DINs), and writes:

  - data/budget_dashboards/<slug>.json   (one compact dashboard JSON per document)
  - data/budget_dashboards/manifest.json (index of all built dashboards)
  - data/budget_dashboards/state.json    (incremental HTTP/hash cache state)
"""

from __future__ import annotations

import concurrent.futures
import datetime as dt
import hashlib
import io
import json
import re
from pathlib import Path
from typing import Any

try:
    import requests
except ImportError:
    requests = None

try:
    from pypdf import PdfReader
except ImportError:
    PdfReader = None

USER_AGENT = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"

_FUND_CODES = ("GPR", "FED", "PR-S", "PR-F", "PR", "SEG-S", "SEG-F", "SEG")
_FUND_RE = re.compile(r"\b(GPR|FED|PR-S|PR-F|PR|SEG-S|SEG-F|SEG)\b")
_DOLLAR_RE = re.compile(r"\(?\$[\d,]+(?:\.\d+)?\)?")
_FTE_RE = re.compile(r"\b\d+\.\d{2}\b")

# DIN header patterns used across Wisconsin DOA / BSO Budget Request PDFs
_DIN_DETAIL_RE = re.compile(
    r"^\s*DIN\s+([1-9]\d{3})\s*[-–—:]\s*(.+?)(?:\s+Total\b|\s+\(?\$[\d,]+|$)",
    re.I,
)
_DIN_TABLE_RE = re.compile(
    r"^\s*([1-9]\d{3})\s+([A-Z][A-Za-z0-9 ,.&'()/\-–—]+?)(?:\s+(\(?\$[\d,]+(?:\.\d+)?\)?)\s+(\(?\$[\d,]+(?:\.\d+)?\)?)(?:\s+(-?\d+\.\d{2})\s+(-?\d+\.\d{2}))?)?\s*$"
)
_DIN_SKIP_RANGE = range(2020, 2036)  # Avoid treating bare calendar years (e.g. 2027, 2029) as DINs


def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def make_dashboard_slug(doc: dict[str, Any]) -> str:
    """Deterministic URL-safe slug matching both scraper.py and index.html."""
    biennium = str(doc.get("biennium") or "2027-29").strip()
    stage = str(doc.get("budget_stage") or "agency_request").strip().replace("_", "-")
    anum = str(doc.get("agency_num") or "").strip()
    acode = str(doc.get("agency_code") or "").strip()
    if doc.get("doc_type") == "statewide_policy":
        raw_t = str(doc.get("title") or "statewide-policy")
        base = f"{biennium}-{stage}-statewide-{raw_t[:42]}"
    else:
        base = f"{biennium}-{stage}-{anum}-{acode}" if anum else f"{biennium}-{stage}-{acode or doc.get('title', 'doc')[:36]}"
    slug = re.sub(r"[^a-z0-9]+", "-", base.lower()).strip("-")
    return slug[:88] or "budget-doc"


def _parse_money(tok: str | None) -> float | None:
    if not tok:
        return None
    s = tok.strip()
    neg = s.startswith("(") and s.endswith(")")
    s = s.replace("(", "").replace(")", "").replace("$", "").replace(",", "").strip()
    if not s:
        return None
    try:
        val = float(s)
        return -val if neg else val
    except ValueError:
        return None


def _parse_fte(tok: str | None) -> float | None:
    if not tok:
        return None
    try:
        return float(tok.strip())
    except ValueError:
        return None


def _din_category(din: str, title: str) -> str:
    try:
        n = int(din)
    except ValueError:
        n = 0
    low = title.lower()
    if n == 2000 or "adjusted base" in low:
        return "Adjusted Base"
    if 3000 <= n < 4000 or any(k in low for k in ("standard budget", "turnover", "continuing position", "overtime", "full funding", "reestimate")):
        return "Standard Budget Adjustment"
    if 4000 <= n < 5000:
        return "Agency Initiative"
    if 5000 <= n < 7000:
        return "Program / Policy Change"
    if 7000 <= n < 9000:
        return "Other / Technical"
    return "Decision Item"


def _clean_text(s: str, max_len: int = 380) -> str:
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    if len(s) > max_len:
        s = s[:max_len].rsplit(" ", 1)[0].rstrip(",;:") + "..."
    return s


def _extract_fund_sources(text: str) -> list[str]:
    found = []
    for m in _FUND_RE.findall(text or ""):
        code = m.upper()
        if code not in found:
            found.append(code)
    return found


def _extract_din_items(page_texts: list[str], doc: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    """Extract Wisconsin DOA Decision Items (DINs) with FY28/FY29/FTE/funds/page & summary."""
    by_din: dict[str, dict[str, Any]] = {}
    exec_summary_parts: list[str] = []

    for idx, txt in enumerate(page_texts, 1):
        if idx <= 6 and not exec_summary_parts and len(txt.strip()) > 120:
            if not re.search(r"table of contents|^\s*page\s+1\s+of", txt.lower()[:160]):
                exec_summary_parts.append(_clean_text(txt, 420))

        lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
        for li, ln in enumerate(lines):
            # 1) Explicit "DIN 4001 - Title..." detail heading
            md = _DIN_DETAIL_RE.match(ln)
            if md:
                din = md.group(1)
                if int(din) in _DIN_SKIP_RANGE:
                    continue
                title = _clean_text(md.group(2).strip(" -–—:"), 140)
                if len(title) < 4:
                    continue
                rec = by_din.setdefault(din, {
                    "id": f"DIN-{din}",
                    "din": din,
                    "title": title,
                    "category": _din_category(din, title),
                    "fy28": None,
                    "fy29": None,
                    "biennial": None,
                    "fte": None,
                    "fund_source": "",
                    "fund_sources": [],
                    "summary": "",
                    "page": idx,
                })
                # Capture narrative snippet below DIN heading if not yet set
                if not rec["summary"]:
                    chunk = " ".join(lines[li + 1:li + 8])
                    chunk = re.sub(r"\.{4,}", " ", chunk)
                    if len(chunk) > 30:
                        rec["summary"] = _clean_text(chunk, 360)
                # Try dollars / FTE on the same line or immediately after
                local_blob = " ".join(lines[li:li + 3])
                dollars = _DOLLAR_RE.findall(local_blob)
                if rec["fy28"] is None and len(dollars) >= 1:
                    rec["fy28"] = _parse_money(dollars[0])
                if rec["fy29"] is None and len(dollars) >= 2:
                    rec["fy29"] = _parse_money(dollars[1])
                ftes = _FTE_RE.findall(local_blob)
                if rec["fte"] is None and ftes:
                    rec["fte"] = _parse_fte(ftes[-1])
                fs = _extract_fund_sources(local_blob)
                if fs:
                    merged = list(dict.fromkeys(rec["fund_sources"] + fs))
                    rec["fund_sources"] = merged
                    rec["fund_source"] = ", ".join(merged[:3])
                # Prefer detail page over summary table page once found
                if "total" in ln.lower() or len(chunk := " ".join(lines[li + 1:li + 4])) > 40:
                    rec["page"] = min(rec["page"], idx) if rec.get("has_detail") else idx
                    rec["has_detail"] = True
                continue

            # 2) Summary table line: "4000 Safety and Security $274,100 $274,100 5.00 5.00"
            mt = _DIN_TABLE_RE.match(ln)
            if mt:
                din = mt.group(1)
                if int(din) in _DIN_SKIP_RANGE:
                    continue
                raw_title = re.sub(r"\s+", " ", mt.group(2)).strip(" .:-–—")
                if len(raw_title) < 4 or raw_title.lower().startswith(("fiscal year", "page ", "state of wisconsin", "biennium")):
                    continue
                # Skip obvious date/appropriation noise where title is mostly digits
                if sum(c.isdigit() for c in raw_title) > len(raw_title) * 0.45:
                    continue
                fy28 = _parse_money(mt.group(3))
                fy29 = _parse_money(mt.group(4))
                fte = _parse_fte(mt.group(6) or mt.group(5))
                if din not in by_din:
                    fs = _extract_fund_sources(ln)
                    by_din[din] = {
                        "id": f"DIN-{din}",
                        "din": din,
                        "title": _clean_text(raw_title, 140),
                        "category": _din_category(din, raw_title),
                        "fy28": fy28,
                        "fy29": fy29,
                        "biennial": None,
                        "fte": fte,
                        "fund_source": ", ".join(fs[:3]) if fs else "",
                        "fund_sources": fs,
                        "summary": "",
                        "page": idx,
                    }
                else:
                    rec = by_din[din]
                    if rec["fy28"] is None and fy28 is not None:
                        rec["fy28"] = fy28
                    if rec["fy29"] is None and fy29 is not None:
                        rec["fy29"] = fy29
                    if rec["fte"] is None and fte is not None:
                        rec["fte"] = fte
                    if len(raw_title) > len(rec["title"]) and len(raw_title) <= 130:
                        rec["title"] = raw_title
                    fs = _extract_fund_sources(ln)
                    if fs:
                        merged = list(dict.fromkeys(rec["fund_sources"] + fs))
                        rec["fund_sources"] = merged
                        rec["fund_source"] = ", ".join(merged[:3])

    items = []
    for din in sorted(by_din.keys(), key=lambda x: int(x)):
        rec = by_din[din]
        rec.pop("has_detail", None)
        fy28, fy29 = rec.get("fy28"), rec.get("fy29")
        if fy28 is not None or fy29 is not None:
            rec["biennial"] = round((fy28 or 0.0) + (fy29 or 0.0), 2)
        if not rec["summary"]:
            rec["summary"] = f"{rec['category']} item from {doc.get('agency_name') or doc.get('title') or 'Wisconsin DOA'} (PDF page {rec['page']})."
        items.append(rec)

    # Cap at 120 items to keep dashboard JSON ultra-snappy in browser
    exec_sum = exec_summary_parts[0] if exec_summary_parts else (doc.get("summary") or "")
    return items[:120], exec_sum


def _extract_section_items(page_texts: list[str], doc: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    """Fallback section-by-section walkthrough for statewide policy PDFs without DINs."""
    items: list[dict[str, Any]] = []
    for i, txt in enumerate(page_texts[:40], 1):
        clean = re.sub(r"\s+", " ", txt or "").strip()
        if len(clean) < 40:
            continue
        first_line = next((ln.strip() for ln in txt.splitlines() if 5 <= len(ln.strip()) <= 110), f"Page {i} Overview")
        fs = _extract_fund_sources(clean)
        items.append({
            "id": f"P-{i}",
            "din": f"p.{i}",
            "title": _clean_text(first_line, 120),
            "category": "Section / Page",
            "fy28": None,
            "fy29": None,
            "biennial": None,
            "fte": None,
            "fund_source": ", ".join(fs[:3]) if fs else "",
            "fund_sources": fs,
            "summary": _clean_text(clean, 380),
            "page": i,
        })
    exec_sum = items[0]["summary"] if items else (doc.get("summary") or "")
    return items, exec_sum


def parse_pdf_bytes_to_dashboard(pdf_bytes: bytes, doc: dict[str, Any], max_pages: int = 120) -> dict[str, Any]:
    """Parse raw PDF bytes into a compact walkthrough dashboard dictionary."""
    if PdfReader is None:
        raise RuntimeError("pypdf is not installed")
    sha256 = hashlib.sha256(pdf_bytes).hexdigest()
    slug = make_dashboard_slug(doc)
    reader = PdfReader(io.BytesIO(pdf_bytes))
    total_pages = len(reader.pages)
    read_pages = min(total_pages, max_pages)

    page_texts: list[str] = []
    for p_idx in range(read_pages):
        try:
            page_texts.append(reader.pages[p_idx].extract_text() or "")
        except Exception:
            page_texts.append("")

    total_chars = sum(len(t.strip()) for t in page_texts)
    if total_chars < 80:
        return {
            "slug": slug,
            "title": doc.get("title") or doc.get("agency_name") or slug,
            "agency": doc.get("agency_name") or doc.get("agency_code") or "Statewide",
            "agency_num": doc.get("agency_num") or "",
            "agency_code": doc.get("agency_code") or "",
            "budget_stage": doc.get("budget_stage") or "agency_request",
            "biennium": doc.get("biennium") or "2027-29",
            "pdf_url": doc.get("url") or "",
            "page_count": total_pages,
            "pages_scanned": read_pages,
            "parsed_at_utc": _utc_now(),
            "sha256": sha256,
            "parse_mode": "scanned_or_empty",
            "executive_summary": "This PDF appears to be scanned or image-only; use the Open Original PDF button to inspect it directly.",
            "kpis": {"items_count": 0, "total_fy28": None, "total_fy29": None, "total_biennial": None, "net_fte": None, "fund_sources": []},
            "items": [],
        }

    items, exec_sum = _extract_din_items(page_texts, doc)
    parse_mode = "decision_items"
    if not items:
        items, exec_sum = _extract_section_items(page_texts, doc)
        parse_mode = "sections"

    # Compute KPI totals cleanly (excluding Adjusted Base 2000 from net change if other DINs exist? Keep full total with note!)
    fy28_vals = [it["fy28"] for it in items if isinstance(it.get("fy28"), (int, float))]
    fy29_vals = [it["fy29"] for it in items if isinstance(it.get("fy29"), (int, float))]
    fte_vals = [it["fte"] for it in items if isinstance(it.get("fte"), (int, float))]
    all_funds: list[str] = []
    for it in items:
        for f in (it.get("fund_sources") or []):
            if f not in all_funds:
                all_funds.append(f)

    total_fy28 = round(sum(fy28_vals), 2) if fy28_vals else None
    total_fy29 = round(sum(fy29_vals), 2) if fy29_vals else None
    total_biennial = round((total_fy28 or 0.0) + (total_fy29 or 0.0), 2) if (total_fy28 is not None or total_fy29 is not None) else None
    net_fte = round(sum(fte_vals), 2) if fte_vals else None

    return {
        "slug": slug,
        "title": doc.get("title") or doc.get("agency_name") or slug,
        "agency": doc.get("agency_name") or doc.get("agency_code") or "Statewide",
        "agency_num": doc.get("agency_num") or "",
        "agency_code": doc.get("agency_code") or "",
        "budget_stage": doc.get("budget_stage") or "agency_request",
        "biennium": doc.get("biennium") or "2027-29",
        "pdf_url": doc.get("url") or "",
        "page_count": total_pages,
        "pages_scanned": read_pages,
        "parsed_at_utc": _utc_now(),
        "sha256": sha256,
        "parse_mode": parse_mode,
        "executive_summary": exec_sum,
        "kpis": {
            "items_count": len(items),
            "total_fy28": total_fy28,
            "total_fy29": total_fy29,
            "total_biennial": total_biennial,
            "net_fte": net_fte,
            "fund_sources": all_funds,
        },
        "items": items,
    }


def _process_one_doc(
    doc: dict[str, Any],
    out_dir: Path,
    prev_state: dict[str, Any],
    timeout: int = 35,
    max_pages: int = 120,
    force: bool = False,
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    slug = make_dashboard_slug(doc)
    url = str(doc.get("url") or "").strip()
    out_file = out_dir / f"{slug}.json"
    st_entry = dict(prev_state.get(url) or {})

    if not url or requests is None or PdfReader is None:
        return slug, {"ok": False, "error": "missing url/requests/pypdf"}, st_entry

    # Fast incremental check using cached ETag / Last-Modified if JSON already exists
    headers = {"User-Agent": USER_AGENT}
    if not force and out_file.exists() and st_entry.get("sha256"):
        if st_entry.get("etag"):
            headers["If-None-Match"] = st_entry["etag"]
        if st_entry.get("last_modified"):
            headers["If-Modified-Since"] = st_entry["last_modified"]

    try:
        resp = requests.get(url, headers=headers, timeout=timeout)
        if resp.status_code == 304 and out_file.exists():
            cached = json.loads(out_file.read_text(encoding="utf-8"))
            return slug, {
                "ok": True,
                "cached": True,
                "items_count": cached.get("kpis", {}).get("items_count", 0),
                "parse_mode": cached.get("parse_mode", ""),
                "page_count": cached.get("page_count", 0),
            }, st_entry
        if resp.status_code != 200 or not resp.content:
            # Keep existing dashboard if available
            if out_file.exists():
                cached = json.loads(out_file.read_text(encoding="utf-8"))
                return slug, {
                    "ok": True,
                    "cached": True,
                    "items_count": cached.get("kpis", {}).get("items_count", 0),
                    "error": f"HTTP {resp.status_code}; reused cache",
                }, st_entry
            return slug, {"ok": False, "error": f"HTTP {resp.status_code}"}, st_entry

        sha = hashlib.sha256(resp.content).hexdigest()
        if not force and out_file.exists() and st_entry.get("sha256") == sha:
            cached = json.loads(out_file.read_text(encoding="utf-8"))
            st_entry["etag"] = resp.headers.get("ETag") or st_entry.get("etag", "")
            st_entry["last_modified"] = resp.headers.get("Last-Modified") or st_entry.get("last_modified", "")
            return slug, {
                "ok": True,
                "cached": True,
                "items_count": cached.get("kpis", {}).get("items_count", 0),
                "parse_mode": cached.get("parse_mode", ""),
                "page_count": cached.get("page_count", 0),
            }, st_entry

        dash = parse_pdf_bytes_to_dashboard(resp.content, doc, max_pages=max_pages)
        out_file.write_text(json.dumps(dash, indent=2, ensure_ascii=False), encoding="utf-8")
        new_st = {
            "slug": slug,
            "sha256": sha,
            "etag": resp.headers.get("ETag", ""),
            "last_modified": resp.headers.get("Last-Modified", ""),
            "bytes": len(resp.content),
            "parsed_at_utc": dash["parsed_at_utc"],
            "items_count": dash["kpis"]["items_count"],
            "parse_mode": dash["parse_mode"],
        }
        return slug, {
            "ok": True,
            "cached": False,
            "items_count": dash["kpis"]["items_count"],
            "parse_mode": dash["parse_mode"],
            "page_count": dash["page_count"],
        }, new_st
    except Exception as exc:
        if out_file.exists():
            try:
                cached = json.loads(out_file.read_text(encoding="utf-8"))
                return slug, {
                    "ok": True,
                    "cached": True,
                    "items_count": cached.get("kpis", {}).get("items_count", 0),
                    "error": f"{type(exc).__name__}: {exc}; reused cache",
                }, st_entry
            except Exception:
                pass
        return slug, {"ok": False, "error": f"{type(exc).__name__}: {exc}"}, st_entry


def build_budget_dashboards(
    budget_requests: list[dict[str, Any]],
    out_dir: Path | str = "data/budget_dashboards",
    max_workers: int = 4,
    timeout: int = 35,
    max_pages: int = 120,
    force: bool = False,
) -> dict[str, Any]:
    """Build or incrementally refresh dashboard JSON files for all budget_requests docs."""
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    state_file = out_path / "state.json"
    manifest_file = out_path / "manifest.json"

    prev_state: dict[str, Any] = {}
    if state_file.exists():
        try:
            prev_state = json.loads(state_file.read_text(encoding="utf-8"))
        except Exception:
            prev_state = {}

    # Always attach deterministic dashboard_slug / url first
    for doc in budget_requests:
        slug = make_dashboard_slug(doc)
        doc["dashboard_slug"] = slug
        doc["dashboard_url"] = f"#budget/dashboard/{slug}"

    results: dict[str, dict[str, Any]] = {}
    new_state = dict(prev_state)
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = {
            pool.submit(_process_one_doc, doc, out_path, prev_state, timeout, max_pages, force): doc
            for doc in budget_requests
            if doc.get("url")
        }
        for fut in concurrent.futures.as_completed(futs):
            doc = futs[fut]
            slug, info, st_entry = fut.result()
            results[slug] = info
            if doc.get("url") and st_entry:
                new_state[doc["url"]] = st_entry
            doc["dashboard_ready"] = bool(info.get("ok"))
            doc["dashboard_items_count"] = int(info.get("items_count") or 0)
            doc["dashboard_parse_mode"] = str(info.get("parse_mode") or "")

    state_file.write_text(json.dumps(new_state, indent=2, ensure_ascii=False), encoding="utf-8")

    built = sum(1 for r in results.values() if r.get("ok"))
    cached = sum(1 for r in results.values() if r.get("ok") and r.get("cached"))
    failed = sum(1 for r in results.values() if not r.get("ok"))
    total_items = sum(int(r.get("items_count") or 0) for r in results.values() if r.get("ok"))

    manifest = {
        "generated_at_utc": _utc_now(),
        "total_docs": len(budget_requests),
        "dashboards_ready": built,
        "cached_reused": cached,
        "failed": failed,
        "total_items_extracted": total_items,
        "dashboards": [
            {
                "slug": d.get("dashboard_slug"),
                "title": d.get("title"),
                "agency_num": d.get("agency_num"),
                "agency_code": d.get("agency_code"),
                "budget_stage": d.get("budget_stage"),
                "biennium": d.get("biennium"),
                "ready": bool(d.get("dashboard_ready")),
                "items_count": int(d.get("dashboard_items_count") or 0),
                "parse_mode": d.get("dashboard_parse_mode") or "",
                "pdf_url": d.get("url") or "",
            }
            for d in budget_requests
        ],
    }
    manifest_file.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    return manifest


if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser(description="Build incremental WI DOA budget walkthrough dashboards")
    p.add_argument("--data", type=Path, default=Path("data/data.json"))
    p.add_argument("--out-dir", type=Path, default=Path("data/budget_dashboards"))
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--timeout", type=int, default=35)
    p.add_argument("--max-pages", type=int, default=120)
    p.add_argument("--force", action="store_true")
    args = p.parse_args()

    payload = json.loads(args.data.read_text(encoding="utf-8"))
    summary = build_budget_dashboards(
        payload.get("budget_requests") or [],
        out_dir=args.out_dir,
        max_workers=args.workers,
        timeout=args.timeout,
        max_pages=args.max_pages,
        force=args.force,
    )
    args.data.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({k: v for k, v in summary.items() if k != "dashboards"}, indent=2))
