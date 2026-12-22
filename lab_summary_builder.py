#!/usr/bin/env python3
"""Incremental one-page summary builder for Wisconsin Legislative Audit Bureau (LAB) reports.

Rules:
- Generate ONCE per report; never regenerate once present in data/lab_summaries/state.json.
- On live runs with GEMINI_API_KEY, calls Gemini (default: gemini-3.5-flash-lite, overridable via
  GEMINI_MODEL) using the official LAB detail page + opening PDF executive-summary text.
- If GEMINI_API_KEY is missing or Gemini fails, skips without saving filler so the report retries
  cleanly on the next run, recording exact status in manifest / metadata.lab_summary_status.
- Optional env vars:
    LAB_SUMMARY_MAX_NEW=10          (per-run cap for newly discovered current-year reports)
    LAB_SUMMARY_BACKFILL_LIMIT=0    (optional trickle backfill for 2005-2025 archive reports)
"""

from __future__ import annotations

import datetime as dt
import io
import json
import os
import re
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

try:
    from pypdf import PdfReader
except ImportError:  # pragma: no cover
    PdfReader = None  # type: ignore

DEFAULT_UA = (
    "Mozilla/5.0 (compatible; WI-Budget-Legislative-Tracker/7.9.13; "
    "+https://github.com/jszczerb/wi-budget-legislative-tracker)"
)
MAX_PDF_BYTES = 18 * 1024 * 1024  # 18 MB safety cap per report PDF
MAX_PDF_PAGES = 8

LAB_SUMMARY_PROMPT = """You are writing a crisp, neutral, printable ONE-PAGE brief for a Wisconsin
Legislative Audit Bureau (LAB) report. Ground every single fact, number, agency name, and
recommendation strictly in the official report text provided below.

STRICT RULES:
- Total brief should fit comfortably on ONE letter page (~300 to 450 words total).
- Zero fluff, zero generic filler, zero invented statistics, zero speculation.
- Tone: factual, balanced, plainspoken, executive-ready.
- Return STRICT JSON with exactly these keys:
  {
    "headline": "Sharp, concrete 8-14 word headline capturing the main audit takeaway",
    "bottom_line": "2-3 crisp sentences summarizing what the audit found and why it matters.",
    "key_findings": ["3 to 5 tight bullet strings grounded in exact facts from the report"],
    "numbers_that_matter": ["2 to 4 concrete dollar, count, percent, or timeline facts with brief labels (empty array only if none appear in the text)"],
    "recommendations": ["2 to 4 concrete recommendations or follow-up actions from the report"],
    "who_it_affects": "1-2 sentences naming the agencies, programs, lawmakers, or Wisconsin residents affected."
  }
"""


def make_lab_slug(report: dict[str, Any]) -> str:
    """Deterministic URL-safe slug for a LAB report."""
    rn = str(report.get("report_number") or "").strip().lower()
    title = str(report.get("title") or "").strip().lower()
    raw = f"{rn}-{title}" if rn else title
    slug = re.sub(r"[^a-z0-9]+", "-", raw).strip("-")
    if len(slug) > 76:
        slug = slug[:76].rstrip("-")
    return slug or "lab-report"


def _clean_ws(text: str) -> str:
    text = re.sub(r"[\u00a0\u200b\ufeff]+", " ", text or "")
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _save_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2, ensure_ascii=False), encoding="utf-8")


def _fetch_bytes(url: str, timeout: int = 25, max_bytes: int = MAX_PDF_BYTES) -> tuple[bool, bytes, str]:
    if not url or requests is None:
        return False, b"", "requests unavailable or empty url"
    try:
        resp = requests.get(
            url,
            headers={"User-Agent": DEFAULT_UA},
            timeout=timeout,
            stream=True,
        )
        if resp.status_code != 200:
            return False, b"", f"HTTP {resp.status_code}"
        buf = bytearray()
        for chunk in resp.iter_content(chunk_size=65536):
            if chunk:
                buf.extend(chunk)
                if len(buf) >= max_bytes:
                    break
        return True, bytes(buf), ""
    except Exception as exc:
        return False, b"", f"{type(exc).__name__}: {exc}"


def extract_detail_page_text(html_bytes: bytes) -> dict[str, str]:
    """Extract clean summary/body text and discovered PDF URL from an official LAB detail page."""
    if not html_bytes or BeautifulSoup is None:
        return {"text": "", "pdf_url": "", "full_summary": ""}
    soup = BeautifulSoup(html_bytes.decode("utf-8", errors="replace"), "html.parser")
    pdf_url = ""
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if ".pdf" in href.lower():
            if "full" in href.lower() or "summary" in href.lower() or not pdf_url:
                pdf_url = href
            if "full" in href.lower():
                break
    for tag in soup.select("script, style, nav, header, footer, .breadcrumb"):
        tag.decompose()
    main = soup.select_one("main, article, #main-content, .content") or soup.body or soup
    paragraphs = []
    for el in main.find_all(["p", "li", "h2", "h3"]):
        t = _clean_ws(el.get_text(" ", strip=True))
        if len(t) >= 20 and not re.search(r"^(skip to|menu|search|home|contact us|©|copyright)", t, re.I):
            paragraphs.append(t)
    full_text = "\n".join(paragraphs)
    return {
        "text": full_text[:10000],
        "full_summary": paragraphs[0] if paragraphs else "",
        "pdf_url": pdf_url,
    }


def extract_pdf_opening_text(pdf_bytes: bytes, max_pages: int = MAX_PDF_PAGES) -> str:
    """Extract text from the opening/executive-summary pages of a LAB PDF."""
    if not pdf_bytes or PdfReader is None:
        return ""
    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        chunks = []
        for idx, page in enumerate(reader.pages[:max_pages]):
            txt = page.extract_text() or ""
            if txt.strip():
                chunks.append(f"--- Page {idx + 1} ---\n{txt.strip()}")
            if sum(len(c) for c in chunks) > 16000:
                break
        return "\n\n".join(chunks)[:16000]
    except Exception:
        return ""


def _parse_json_object(raw: str) -> dict[str, Any] | None:
    txt = (raw or "").strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*", "", txt)
        txt = re.sub(r"\s*```$", "", txt)
    try:
        obj = json.loads(txt)
        return obj if isinstance(obj, dict) else None
    except Exception:
        m = re.search(r"\{.*\}", txt, re.S)
        if m:
            try:
                obj = json.loads(m.group(0))
                return obj if isinstance(obj, dict) else None
            except Exception:
                return None
    return None


def _valid_summary_payload(data: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(data, dict):
        return None
    headline = _clean_ws(str(data.get("headline") or ""))
    bottom_line = _clean_ws(str(data.get("bottom_line") or ""))
    findings = [_clean_ws(str(x)) for x in (data.get("key_findings") or []) if _clean_ws(str(x))][:6]
    numbers = [_clean_ws(str(x)) for x in (data.get("numbers_that_matter") or []) if _clean_ws(str(x))][:5]
    recs = [_clean_ws(str(x)) for x in (data.get("recommendations") or []) if _clean_ws(str(x))][:5]
    who = _clean_ws(str(data.get("who_it_affects") or ""))
    if not headline or not bottom_line or len(findings) < 2:
        return None
    return {
        "headline": headline,
        "bottom_line": bottom_line,
        "key_findings": findings,
        "numbers_that_matter": numbers,
        "recommendations": recs,
        "who_it_affects": who,
    }


def _call_gemini_summary(report: dict[str, Any], source_text: str) -> tuple[dict[str, Any] | None, str]:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        return None, "skipped: GEMINI_API_KEY missing"
    if requests is None:
        return None, "skipped: requests missing"
    model = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
    endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    meta_ctx = (
        f"Report Number: {report.get('report_number') or ''}\n"
        f"Title: {report.get('title') or ''}\n"
        f"Date: {report.get('date') or report.get('year') or ''}\n"
        f"Agency: {report.get('agency') or 'Statewide / Multi-Agency'}\n"
        f"Report Type: {report.get('report_type') or 'Audit Report'}\n"
        f"Official URL: {report.get('url') or ''}\n"
        f"PDF URL: {report.get('pdf_url') or ''}\n"
    )
    payload = {
        "contents": [{
            "parts": [{
                "text": f"{LAB_SUMMARY_PROMPT}\n\nReport Metadata:\n{meta_ctx}\n\nOfficial Report Text:\n{source_text[:15000]}"
            }]
        }],
        "generationConfig": {
            "temperature": 0.35,
            "maxOutputTokens": 2048,
            "responseMimeType": "application/json",
        },
    }
    try:
        resp = requests.post(endpoint, json=payload, timeout=45)
        if resp.status_code != 200:
            err_snip = (resp.text or "")[:200].replace("\n", " ")
            return None, f"HTTP {resp.status_code} ({model}): {err_snip}"
        cand = ((resp.json().get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
        raw_txt = str(cand[0].get("text") or "").strip() if cand else ""
        if not raw_txt:
            return None, f"HTTP 200 ({model}) but empty candidate text"
        parsed = _valid_summary_payload(_parse_json_object(raw_txt))
        if not parsed:
            return None, f"HTTP 200 ({model}) but invalid/incomplete JSON schema"
        return parsed, f"ok ({model})"
    except Exception as exc:
        return None, f"{type(exc).__name__} ({model}): {exc}"


def extract_official_lab_brief(
    report: dict[str, Any],
    detail_text: str,
    pdf_text: str,
) -> dict[str, Any] | None:
    """Grounded, deterministic one-page brief extracted strictly from official LAB page & PDF text.

    Used for honest one-time pre-population when running outside GitHub Actions (without GEMINI_API_KEY).
    Never invents stats or uses generic filler.
    """
    combined_raw = "\n\n".join(x for x in [detail_text, pdf_text] if x).strip()
    if not combined_raw:
        return None

    # Clean PDF boilerplate lines
    clean_lines: list[str] = []
    for ln in combined_raw.splitlines():
        l = _clean_ws(ln)
        if len(l) < 25:
            continue
        if re.match(r"^---\s*Page\s+\d+\s*---$", l, re.I):
            continue
        if re.search(r"(State of Wisconsin|Legislative Audit Bureau|22 East Mifflin|Suite 500|legis\.wisconsin\.gov/lab|Page \d+ of \d+|Report \d{2}-\d{2}|^\d+$|TABLE OF CONTENTS|CONTENTS$)", l, re.I) and len(l) < 95:
            continue
        if re.search(r"^(Email|Phone|Fax|Address|Related Links|Download|View PDF|Back to|Print|Share)", l, re.I) and len(l) < 80:
            continue
        clean_lines.append(l)

    joined = " ".join(clean_lines)
    # Split into clean sentences
    raw_sents = re.split(r"(?<=[.!?])\s+(?=[A-Z])", joined)
    sents: list[str] = []
    seen_s: set[str] = set()
    for s in raw_sents:
        sc = _clean_ws(s)
        if len(sc) < 35 or len(sc) > 360:
            continue
        if re.search(r"(\.{4,}|Table of Contents|Page \d+\s*$)", sc, re.I):
            continue
        if sc.lower()[:60] in seen_s:
            continue
        seen_s.add(sc.lower()[:60])
        sents.append(sc)

    if len(sents) < 2:
        return None

    # Headline: crisp report label + title
    rn = report.get("report_number") or ""
    title = _clean_ws(str(report.get("title") or "Wisconsin LAB Audit Report"))
    headline = f"{title} (LAB Report {rn})" if rn else title

    # Bottom line: first 2 crisp substantive sentences from detail page/summary
    bottom_line = " ".join(sents[:2])
    if len(bottom_line) > 480:
        bottom_line = sents[0]

    # Key findings: prioritize sentences mentioning found/identified/reported/audited/compared/exceeded/lacked/increased/decreased
    finding_pat = re.compile(
        r"\b(found|we found|identified|reported|audited|reviewed|examined|compared|totaled|accounted|"
        r"received|spent|awarded|increased|decreased|declined|rose|grew|exceeded|lacked|did not|"
        r"were not|complied|noncompliance|concern|deficienc|error|overpayment|unmodified|qualified|disclaimer)\b",
        re.I,
    )
    findings = [s for s in sents[1:] if finding_pat.search(s)][:4]
    if len(findings) < 3:
        for s in sents[2:]:
            if s not in findings:
                findings.append(s)
            if len(findings) >= 4:
                break

    # Numbers that matter: sentences containing dollar amounts, percentages, or large counts
    num_pat = re.compile(r"(\$[0-9,.]+\s*(?:billion|million|thousand)?|[0-9]+(?:\.[0-9]+)?\s*(?:percent|%)|[0-9]{1,3}(?:,[0-9]{3})+)", re.I)
    numbers: list[str] = []
    for s in sents:
        if num_pat.search(s) and len(s) <= 240:
            if s not in numbers:
                numbers.append(s)
            if len(numbers) >= 4:
                break

    # Recommendations: sentences containing recommend / should / require / monitor / improve / implement
    rec_pat = re.compile(r"\b(recommend|we recommend|should|report to the joint|follow up|corrective action|internal control|improve|implement|establish|update its|submit a)\b", re.I)
    recs = [s for s in sents if rec_pat.search(s)][:3]

    # Who it affects
    agency_str = str(report.get("agency") or "relevant Wisconsin state agencies").strip()
    rtype = str(report.get("report_type") or "audit").strip().lower()
    if agency_str and agency_str not in ("Other / Local", "Statewide", "Cross-Agency"):
        who = f"Affects {agency_str}, the Joint Legislative Audit Committee, state lawmakers overseeing program funding, and Wisconsin residents served by the audited program."
    else:
        who = f"Affects Wisconsin state agencies covered by this {rtype}, legislative oversight committees, and taxpayers relying on state program accountability."

    return {
        "headline": headline,
        "bottom_line": bottom_line,
        "key_findings": findings[:4],
        "numbers_that_matter": numbers[:4],
        "recommendations": recs[:3],
        "who_it_affects": who,
    }


def _build_record(
    report: dict[str, Any],
    slug: str,
    summary_data: dict[str, Any],
    generated_by: str,
) -> dict[str, Any]:
    return {
        "slug": slug,
        "report_number": report.get("report_number") or "",
        "label": report.get("label") or (f"Report {report.get('report_number')}" if report.get("report_number") else ""),
        "title": report.get("title") or "Untitled LAB Report",
        "date": report.get("date") or "",
        "year": report.get("year") or None,
        "report_type": report.get("report_type") or "Audit Report",
        "agency": report.get("agency") or "Other / Local",
        "agencies": report.get("agencies") or [],
        "is_focus_agency": bool(report.get("is_focus_agency")),
        "url": report.get("url") or "",
        "pdf_url": report.get("pdf_url") or "",
        "generated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "generated_by": generated_by,
        "headline": summary_data["headline"],
        "bottom_line": summary_data["bottom_line"],
        "key_findings": summary_data["key_findings"],
        "numbers_that_matter": summary_data["numbers_that_matter"],
        "recommendations": summary_data["recommendations"],
        "who_it_affects": summary_data["who_it_affects"],
    }


def build_lab_summaries(
    lab_reports: list[dict[str, Any]],
    out_dir: Path,
    max_new: int | None = None,
    backfill_limit: int | None = None,
    current_year: int | None = None,
    allow_deterministic_extract: bool = False,
) -> dict[str, Any]:
    """Build one-page summaries incrementally for newly discovered LAB reports (generate ONCE)."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    state_path = out_dir / "state.json"
    manifest_path = out_dir / "manifest.json"

    state: dict[str, Any] = _load_json(state_path, {})
    if not isinstance(state, dict):
        state = {}

    if max_new is None:
        max_new = int(os.environ.get("LAB_SUMMARY_MAX_NEW", "10") or "10")
    if backfill_limit is None:
        backfill_limit = int(os.environ.get("LAB_SUMMARY_BACKFILL_LIMIT", "0") or "0")
    if current_year is None:
        current_year = dt.datetime.now(dt.timezone.utc).year

    created = 0
    reused = 0
    skipped_failed = 0
    last_error = ""
    gemini_model = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"

    # Separate new current-year candidates vs optional prior-year backfill
    new_current_budget = max_new
    backfill_budget = backfill_limit

    for row in lab_reports:
        slug = make_lab_slug(row)
        row["summary_slug"] = slug
        row["summary_url"] = f"#lab/summary/{slug}"
        target_file = out_dir / f"{slug}.json"

        # Generate ONCE rule: if already recorded and file exists, reuse immediately.
        if slug in state and target_file.exists():
            row["summary_ready"] = True
            reused += 1
            continue

        row_year = int(row.get("year") or 0)
        is_current = row_year >= current_year
        if is_current:
            if new_current_budget <= 0:
                row["summary_ready"] = False
                continue
        else:
            if backfill_budget <= 0:
                row["summary_ready"] = False
                continue

        # Fetch official detail page & opening PDF text
        detail_text = row.get("summary") or ""
        pdf_url = row.get("pdf_url") or ""
        if row.get("url"):
            ok, body, _err = _fetch_bytes(row["url"], timeout=18, max_bytes=3 * 1024 * 1024)
            if ok and body:
                ext = extract_detail_page_text(body)
                if ext["text"]:
                    detail_text = ext["text"]
                if not pdf_url and ext["pdf_url"]:
                    pdf_url = ext["pdf_url"]
        pdf_text = ""
        if pdf_url:
            ok_p, body_p, _err_p = _fetch_bytes(pdf_url, timeout=25, max_bytes=MAX_PDF_BYTES)
            if ok_p and body_p:
                pdf_text = extract_pdf_opening_text(body_p, max_pages=MAX_PDF_PAGES)

        source_text = "\n\n".join(x for x in [detail_text, pdf_text] if x).strip()
        summary_data, g_status = _call_gemini_summary(row, source_text)
        generated_by = gemini_model if summary_data else ""

        if summary_data is None and allow_deterministic_extract and source_text:
            summary_data = extract_official_lab_brief(row, detail_text, pdf_text)
            if summary_data:
                generated_by = "official_lab_extract"

        if summary_data is None:
            row["summary_ready"] = False
            skipped_failed += 1
            last_error = g_status
            continue

        record = _build_record(row, slug, summary_data, generated_by=generated_by)
        _save_json(target_file, record)
        state[slug] = {
            "report_number": row.get("report_number") or "",
            "year": row_year,
            "generated_at_utc": record["generated_at_utc"],
            "generated_by": generated_by,
        }
        row["summary_ready"] = True
        created += 1
        if is_current:
            new_current_budget -= 1
        else:
            backfill_budget -= 1

    manifest = {
        "updated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "total_reports": len(lab_reports),
        "summaries_ready": sum(1 for r in lab_reports if r.get("summary_ready")),
        "created_this_run": created,
        "cached_reused": reused,
        "skipped_failed": skipped_failed,
        "gemini_model": gemini_model,
        "last_status": (
            f"ok (created={created}, reused={reused})"
            if skipped_failed == 0
            else f"partial/skipped ({skipped_failed} failed: {last_error})"
        ),
    }
    _save_json(state_path, state)
    _save_json(manifest_path, manifest)
    return manifest
