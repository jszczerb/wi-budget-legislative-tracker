#!/usr/bin/env python3
"""Wisconsin DOA Budget & Legislative Tracker - v4 Scraper & Aggregator.

Strictly official public Wisconsin government sources only (no paid or
third-party news services).

v4 enhancements over v3:
1. Reliability:
   - Exponential backoff retries (default 3 retries, 1.5s/3s/6s) on timeouts,
     connection errors, HTTP 429, and HTTP 5xx.
   - Polite 1.0s delay between requests to Wisconsin Legislature hosts.
   - Dedicated 45s timeout for Admin Rules /code/chr/all HTML fallback.
   - Optional --cache-from previous data.json for graceful `cached` fallback.
2. Expanded official public sources:
   - Capitol Daybook & Calendars (legis.wisconsin.gov/today, insession.*)
   - JFC & LFB Budget Motions & Papers (docs.legis.wisconsin.gov/misc/lfb/)
   - Executive Actions & Floor Summaries (acts, vetoes, floor calendars)
   - Eye on Lobbying (Wisconsin Ethics Commission, lobbying.wi.gov)
   - Daily Digest section (`digest`) tailored to focus agencies
"""

from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

try:
    import requests
except ImportError:  # pragma: no cover
    requests = None

try:
    from bs4 import BeautifulSoup
except ImportError:  # pragma: no cover
    BeautifulSoup = None

try:
    from pypdf import PdfReader
except ImportError:  # pragma: no cover
    PdfReader = None

USER_AGENT = (
    "Mozilla/5.0 (compatible; WI-Budget-Legislative-Tracker/4.0; "
    "+https://github.com/jszczerb/wi-budget-legislative-tracker)"
)

COMMITTEE_ID_RE = re.compile(r"/committees/(?:joint|senate|assembly)/\d+", re.IGNORECASE)
BILL_PATH_RE = re.compile(r"/proposals/(?:reg/)?(?:asm|sen)?/?(?:bill/)?[as]b\d+", re.IGNORECASE)
LEGIS_HOSTS = ("docs.legis.wisconsin.gov", "legis.wisconsin.gov", "insession.legis.wisconsin.gov")

_LAST_LEGIS_REQ_TS = 0.0


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def load_config(config_path: Path) -> dict[str, Any]:
    with config_path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def load_cache(cache_path: Path | None) -> dict[str, Any]:
    if cache_path is None or not cache_path.exists():
        return {}
    try:
        with cache_path.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:  # noqa: BLE001
        return {}


def match_agencies(text: str, agencies: list[dict[str, Any]]) -> list[str]:
    if not text:
        return []
    matched: list[str] = []
    for agency in agencies:
        for alias in agency.get("aliases", []):
            if re.search(rf"\b{re.escape(alias)}\b", text, flags=re.IGNORECASE):
                matched.append(agency["code"])
                break
    return sorted(set(matched))


def match_topics(text: str, keywords: dict[str, list[str]]) -> list[str]:
    if not text:
        return []
    matched: list[str] = []
    for topic, words in keywords.items():
        for kw in words:
            pattern = rf"\b{re.escape(kw.strip())}\b" if kw.strip().isalpha() else re.escape(kw)
            if re.search(pattern, text, flags=re.IGNORECASE):
                matched.append(topic)
                break
    return sorted(set(matched))


def is_priority_committee(text: str, priority_terms: list[str]) -> bool:
    low = (text or "").lower()
    return any(term.lower() in low for term in priority_terms)


def record_unmatched(samples: list[dict[str, str]], href: str, text: str, limit: int = 10) -> None:
    if len(samples) >= limit:
        return
    clean_text = re.sub(r"\s+", " ", (text or "").strip())[:100]
    if not href or href.startswith("#") or href.lower().startswith("javascript:"):
        return
    if any(s["href"] == href for s in samples):
        return
    samples.append({"href": href[:180], "text": clean_text})


def finalize_samples(status: dict[str, Any], samples: list[dict[str, str]]) -> None:
    if status.get("raw_links_found", 0) > 0 and status.get("matched_count", 0) == 0:
        status["sample_unmatched_hrefs"] = samples[:10]
    else:
        status["sample_unmatched_hrefs"] = []


def _polite_wait(url: str, delay_sec: float) -> None:
    global _LAST_LEGIS_REQ_TS
    host = (urlparse(url).hostname or "").lower()
    if delay_sec > 0 and any(host.endswith(h) for h in LEGIS_HOSTS):
        elapsed = time.monotonic() - _LAST_LEGIS_REQ_TS
        if elapsed < delay_sec:
            time.sleep(delay_sec - elapsed)
        _LAST_LEGIS_REQ_TS = time.monotonic()


def fetch_url(
    url: str,
    timeout: int = 20,
    method: str = "GET",
    max_retries: int = 3,
    backoff_base_sec: float = 1.5,
    legis_delay_sec: float = 1.0,
) -> tuple[bool, int | None, bytes, str]:
    """Fetch URL with polite delay for WI Legislature hosts and exponential backoff."""
    if requests is None:
        return False, None, b"", "requests library not installed"

    last_err = ""
    last_status: int | None = None
    attempts = max(1, max_retries)
    for attempt in range(attempts):
        _polite_wait(url, legis_delay_sec)
        try:
            resp = requests.request(
                method,
                url,
                headers={"User-Agent": USER_AGENT},
                timeout=timeout,
                allow_redirects=True,
            )
            last_status = resp.status_code
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < attempts - 1:
                last_err = f"HTTP {resp.status_code} for {resp.url}"
                time.sleep(backoff_base_sec * (2 ** attempt))
                continue
            if resp.status_code >= 400:
                return False, resp.status_code, b"", f"HTTP {resp.status_code} for {resp.url}"
            return True, resp.status_code, (b"" if method == "HEAD" else resp.content), ""
        except Exception as exc:  # noqa: BLE001
            last_err = str(exc)
            if attempt < attempts - 1:
                time.sleep(backoff_base_sec * (2 ** attempt))
                continue
    return False, last_status, b"", last_err


def extract_pdf_snippet(pdf_bytes: bytes, max_pages: int = 4) -> str:
    if PdfReader is None or not pdf_bytes:
        return ""
    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        chunks = [page.extract_text() or "" for page in reader.pages[:max_pages]]
        return re.sub(r"\s+", " ", " ".join(chunks)).strip()[:2500]
    except Exception:  # noqa: BLE001
        return ""


def parse_rss_or_atom(xml_bytes: bytes) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    if not xml_bytes:
        return entries
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return entries
    for elem in root.iter():
        if "}" in elem.tag:
            elem.tag = elem.tag.split("}", 1)[1]
    for item in root.findall(".//item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        desc = re.sub(r"<[^>]+>", " ", item.findtext("description") or "").strip()
        pub = (item.findtext("pubDate") or "").strip()
        if title or link:
            entries.append({"title": title, "link": link, "description": re.sub(r"\s+", " ", desc), "date": pub})
    if not entries:
        for entry in root.findall(".//entry"):
            title = (entry.findtext("title") or "").strip()
            link_el = entry.find("link")
            link = link_el.attrib.get("href", "").strip() if link_el is not None else ""
            summary = re.sub(r"<[^>]+>", " ", (entry.findtext("summary") or entry.findtext("content") or "").strip())
            updated = (entry.findtext("updated") or entry.findtext("published") or "").strip()
            if title or link:
                entries.append({"title": title, "link": link, "description": re.sub(r"\s+", " ", summary), "date": updated})
    return entries


def extract_row_context(anchor: Any) -> str:
    if anchor is None:
        return ""
    for parent_name in ("tr", "li", "p", "article", "dd", "div"):
        parent = anchor.find_parent(parent_name)
        if parent is not None:
            txt = re.sub(r"\s+", " ", parent.get_text(" ", strip=True))
            if 10 <= len(txt) <= 800:
                return txt
    return re.sub(r"\s+", " ", anchor.get_text(" ", strip=True))


def make_status(source: str, url: str, strategy: str) -> dict[str, Any]:
    return {
        "source": source,
        "url": url,
        "strategy": strategy,
        "http_status": None,
        "raw_links_found": 0,
        "matched_count": 0,
        "mode": "live",
        "ok": False,
        "count": 0,
        "checked_at_utc": utc_now_iso(),
        "error": "",
    }


def _net_kwargs(config: dict[str, Any], timeout_override: int | None = None) -> dict[str, Any]:
    net = config.get("network", {})
    return {
        "timeout": timeout_override or int(net.get("default_timeout", 20)),
        "max_retries": int(net.get("max_retries", 3)),
        "backoff_base_sec": float(net.get("backoff_base_sec", 1.5)),
        "legis_delay_sec": float(net.get("legis_request_delay_sec", 1.0)),
    }


def scrape_doa_budget_requests(config: dict[str, Any], parse_pdfs: bool = False) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    sources, agencies, keywords = config["sources"], config["agencies"], config["keywords"]
    landing_url = sources["doa_current_budget_page"]
    kw = _net_kwargs(config)
    status = make_status("DOA State Budget Office (2027-29)", landing_url, "html_index_follow+direct_pdf")
    samples: list[dict[str, str]] = []
    discovered_pdfs: dict[str, str] = {}

    ok, code, raw, err = fetch_url(landing_url, **kw)
    status["http_status"] = code
    if not ok:
        status["error"] = err
    elif BeautifulSoup is not None:
        status["ok"] = True
        soup = BeautifulSoup(raw, "html.parser")
        all_links = soup.find_all("a", href=True)
        status["raw_links_found"] = len(all_links)
        subpage_urls: list[str] = []
        for a in all_links:
            href = urljoin(landing_url, a["href"])
            txt = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
            if "2027-29" in (href + " " + txt) and href.lower().endswith(".pdf"):
                discovered_pdfs[href] = txt or Path(href).name
            elif (
                ("agency budget requests" in txt.lower() or "budget-agency-requests" in href.lower())
                and ("2027-29" in href or "2027-29" in txt or "9/15/2026" in txt)
                and "doa.wi.gov" in href.lower()
                and "allitems.aspx" not in href.lower()
            ):
                if href not in subpage_urls:
                    subpage_urls.append(href)
            else:
                record_unmatched(samples, href, txt)
        for sub_url in subpage_urls[:2]:
            sub_ok, _, sub_raw, _ = fetch_url(sub_url, **kw)
            if sub_ok:
                sub_soup = BeautifulSoup(sub_raw, "html.parser")
                sub_links = sub_soup.find_all("a", href=True)
                status["raw_links_found"] += len(sub_links)
                for a in sub_links:
                    href = urljoin(sub_url, a["href"])
                    txt = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
                    if href.lower().endswith(".pdf"):
                        discovered_pdfs[href] = txt or Path(href).name

    items: list[dict[str, Any]] = []
    for agency in agencies:
        pdf_url = agency["budget_pdf_url"]
        snippet = ""
        verified_live = pdf_url in discovered_pdfs
        if parse_pdfs:
            pdf_ok, pdf_code, pdf_raw, _ = fetch_url(pdf_url, method="GET", **kw)
            if pdf_ok:
                verified_live = True
                snippet = extract_pdf_snippet(pdf_raw, max_pages=4)
                status["ok"] = True
            elif status["http_status"] is None:
                status["http_status"] = pdf_code
        else:
            head_ok, head_code, _, _ = fetch_url(pdf_url, method="HEAD", **kw)
            if head_ok:
                verified_live = True
                status["ok"] = True
            elif head_code not in (403, 405) and status["http_status"] is None:
                status["http_status"] = head_code
        if not verified_live:
            continue
        title = discovered_pdfs.get(pdf_url, f"2027-29 {agency['code']} Biennial Budget Request")
        combined = f"{agency['name']} {agency['code']} {title} {snippet}"
        items.append({
            "id": f"doa-{agency['agency_num']}-2027-29",
            "agency_code": agency["code"],
            "agency_num": agency["agency_num"],
            "agency_name": agency["name"],
            "title": title,
            "biennium": config["biennium"],
            "date": "2026-09-15",
            "status": "Live Direct PDF Verified",
            "appropriation_ref": f"Wis. Stat. s. 20.{agency['agency_num']}",
            "summary": snippet[:340] if snippet else f"Official DOA 2027-29 biennial budget PDF for {agency['name']}.",
            "topics": match_topics(combined, keywords) or ["IT Modernization"],
            "url": pdf_url,
            "data_origin": "live",
        })

    summary_pdf = sources.get("doa_agency_requests_summary_pdf")
    if summary_pdf and (summary_pdf in discovered_pdfs or parse_pdfs):
        items.append({
            "id": "doa-policy-2027-29",
            "agency_code": "DOA/DET",
            "agency_num": "505",
            "agency_name": "DOA State Budget Office (Statewide Policy)",
            "title": discovered_pdfs.get(summary_pdf, "2027-29 Agency Budget Requests & Revenue Estimates (Nov 20, 2026)"),
            "biennium": config["biennium"],
            "date": "2026-11-20",
            "status": "Published",
            "appropriation_ref": "Wis. Stat. s. 16.423 / s. 16.43",
            "summary": "Statewide 2027-29 budget request summary and revenue estimates published by DOA State Budget Office.",
            "topics": ["IT Modernization", "Procurement & Contracting", "Cybersecurity & Risk"],
            "url": summary_pdf,
            "data_origin": "live",
        })

    status["matched_count"] = status["count"] = len(items)
    finalize_samples(status, samples)
    return items, status


def scrape_legis_bills(config: dict[str, Any], max_items: int = 40) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    sources, agencies, keywords = config["sources"], config["agencies"], config["keywords"]
    sessions = config.get("legislative_sessions", ["2025"])
    base, feed_base = sources["legis_docs_base"], sources["legis_feed_base"]
    kw = _net_kwargs(config)
    status = make_status("WI Legislature - Bills", f"{base}/{sessions[0]}/proposals/reg/asm/bill", "chamber_rss+reg_asm_sen_bill_html")
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    errors: list[str] = []
    samples: list[dict[str, str]] = []

    for sess in sessions:
        if len(items) >= max_items:
            break
        for fsub in sources.get("legis_proposals_feed_subpaths", ["/proposals/reg/asm/bill", "/proposals/reg/sen/bill", "/proposals"]):
            if len(items) >= max_items:
                break
            feed_url = f"{feed_base}/{sess}{fsub}"
            ok, code, raw, err = fetch_url(feed_url, **kw)
            status["http_status"] = code or status["http_status"]
            if not ok:
                if err and code != 404:
                    errors.append(f"{sess} {fsub} RSS: {err}")
                continue
            status["ok"] = True
            entries = parse_rss_or_atom(raw)
            status["raw_links_found"] += len(entries)
            for ent in entries:
                link = ent["link"]
                if not link or link in seen:
                    continue
                combined = f"{ent['title']} {ent['description']}"
                m_ag, m_tp = match_agencies(combined, agencies), match_topics(combined, keywords)
                if not m_ag and not m_tp:
                    record_unmatched(samples, link, combined)
                    continue
                seen.add(link)
                items.append({
                    "id": f"bill-{sess}-{len(items) + 1}",
                    "bill_number": ent["title"][:40],
                    "title": ent["title"][:200],
                    "agencies": m_ag or ["Cross-Agency"],
                    "topics": m_tp or ["IT Modernization"],
                    "date": ent["date"][:16] if ent["date"] else dt.date.today().isoformat(),
                    "status": f"{sess} Session (RSS Feed)",
                    "summary": ent["description"][:320] or f"Matched from {feed_url}",
                    "url": link,
                    "data_origin": "live",
                })
                if len(items) >= max_items:
                    break
        if len(items) < max_items and BeautifulSoup is not None:
            for sub in sources.get("legis_proposals_subpaths", ["/reg/asm/bill", "/reg/sen/bill", "/reg"]):
                if len(items) >= max_items:
                    break
                sub_url = f"{base}/{sess}/proposals{sub}"
                s_ok, s_code, s_raw, s_err = fetch_url(sub_url, **kw)
                if not s_ok:
                    if s_err and s_code != 404:
                        errors.append(f"{sub_url}: {s_err}")
                    continue
                status["ok"] = True
                status["http_status"] = s_code
                soup = BeautifulSoup(s_raw, "html.parser")
                anchors = soup.find_all("a", href=True)
                status["raw_links_found"] += len(anchors)
                for a in anchors:
                    href = urljoin(sub_url, a["href"])
                    if href in seen or "/proposals/" not in href.lower():
                        continue
                    row_text = extract_row_context(a)
                    link_text = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
                    m_ag, m_tp = match_agencies(row_text, agencies), match_topics(row_text, keywords)
                    if not (m_ag or m_tp):
                        if BILL_PATH_RE.search(href) or "bill" in href.lower():
                            record_unmatched(samples, href, row_text or link_text)
                        continue
                    seen.add(href)
                    items.append({
                        "id": f"bill-{sess}-{len(items) + 1}",
                        "bill_number": link_text[:32] or "Proposal",
                        "title": row_text[:200],
                        "agencies": m_ag or ["Cross-Agency"],
                        "topics": m_tp or ["Procurement & Contracting"],
                        "date": dt.date.today().isoformat(),
                        "status": f"{sess} Session ({sub.strip('/').upper()})",
                        "summary": row_text[:320],
                        "url": href,
                        "data_origin": "live",
                    })
                    if len(items) >= max_items:
                        break

    status["matched_count"] = status["count"] = len(items)
    status["error"] = "; ".join(errors[:3])
    finalize_samples(status, samples)
    return items, status


def scrape_legis_committees(config: dict[str, Any], max_items: int = 40) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    sources, agencies, keywords = config["sources"], config["agencies"], config["keywords"]
    priority = config.get("priority_committees", [])
    sessions = config.get("legislative_sessions", ["2025"])
    base, feed_base = sources["legis_docs_base"], sources["legis_feed_base"]
    kw = _net_kwargs(config)
    status = make_status("WI Legislature - Committees", f"{base}/{sessions[0]}/committees/joint", "rss_feed+case_insensitive_committee_ids")
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    errors: list[str] = []
    samples: list[dict[str, str]] = []

    for sess in sessions:
        if len(items) >= max_items:
            break
        feed_url = f"{feed_base}/{sess}/committees"
        ok, code, raw, err = fetch_url(feed_url, **kw)
        status["http_status"] = code or status["http_status"]
        if ok:
            status["ok"] = True
            entries = parse_rss_or_atom(raw)
            status["raw_links_found"] += len(entries)
            for ent in entries:
                link = ent["link"]
                if not link or link in seen:
                    continue
                combined = f"{ent['title']} {ent['description']}"
                m_ag, m_tp = match_agencies(combined, agencies), match_topics(combined, keywords)
                if not (m_ag or m_tp or is_priority_committee(combined, priority)):
                    record_unmatched(samples, link, ent["title"])
                    continue
                seen.add(link)
                items.append({
                    "id": f"comm-{sess}-{len(items) + 1}",
                    "committee_name": ent["title"][:200],
                    "agencies": m_ag or ["Cross-Agency"],
                    "topics": m_tp or ["Procurement & Contracting"],
                    "date": ent["date"][:16] if ent["date"] else dt.date.today().isoformat(),
                    "status": f"{sess} Session (RSS)",
                    "summary": ent["description"][:280] or f"Committee feed entry from {feed_url}.",
                    "url": link,
                    "data_origin": "live",
                })
                if len(items) >= max_items:
                    break
        elif err and code != 404:
            errors.append(f"{sess} RSS: {err}")

        if len(items) < max_items and BeautifulSoup is not None:
            for sub in sources.get("legis_committees_subpaths", ["/joint", "/senate", "/assembly"]):
                if len(items) >= max_items:
                    break
                sub_url = f"{base}/{sess}/committees{sub}"
                s_ok, s_code, s_raw, s_err = fetch_url(sub_url, **kw)
                if not s_ok:
                    if s_err and s_code != 404:
                        errors.append(f"{sub_url}: {s_err}")
                    continue
                status["ok"] = True
                status["http_status"] = s_code
                soup = BeautifulSoup(s_raw, "html.parser")
                anchors = soup.find_all("a", href=True)
                status["raw_links_found"] += len(anchors)
                for a in anchors:
                    href = urljoin(sub_url, a["href"])
                    name = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
                    if href in seen or len(name) < 4 or "/committees/" not in href.lower():
                        continue
                    if href.lower().rstrip("/") == sub_url.lower().rstrip("/"):
                        continue
                    row_text = extract_row_context(a)
                    m_ag, m_tp = match_agencies(row_text, agencies), match_topics(row_text, keywords)
                    has_id = bool(COMMITTEE_ID_RE.search(href))
                    prio = is_priority_committee(name, priority) or is_priority_committee(row_text, priority)
                    if not (prio or m_ag or m_tp or has_id):
                        record_unmatched(samples, href, name)
                        continue
                    if has_id and not (prio or m_ag or m_tp) and (len(name) < 8 or name.lower() in ("home", "menu", "feed", "back")):
                        record_unmatched(samples, href, name)
                        continue
                    seen.add(href)
                    items.append({
                        "id": f"comm-{sess}-{len(items) + 1}",
                        "committee_name": name[:200],
                        "agencies": m_ag or ["Cross-Agency"],
                        "topics": m_tp or ["Procurement & Contracting"],
                        "date": dt.date.today().isoformat(),
                        "status": f"{sess} {sub.strip('/').title()} Committee",
                        "summary": f"Active Wisconsin Legislature {sub.strip('/')} committee page tracked for budget, IT, and agency oversight.",
                        "url": href,
                        "data_origin": "live",
                    })
                    if len(items) >= max_items:
                        break

    status["matched_count"] = status["count"] = len(items)
    status["error"] = "; ".join(errors[:3])
    finalize_samples(status, samples)
    return items, status


def scrape_admin_rules(config: dict[str, Any], max_items: int = 30) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Uses 45s timeout for /code/chr/all HTML fallback to eliminate Run #3 timeout."""
    sources, agencies, keywords = config["sources"], config["agencies"], config["keywords"]
    feed_url = sources.get("legis_admin_rules_feed", "https://docs.legis.wisconsin.gov/feed/code/chr/all")
    page_url = sources["legis_admin_rules_url"]
    html_timeout = int(config.get("network", {}).get("admin_rules_html_timeout", 45))
    status = make_status("WI Legislature - Admin Rules", page_url, "rss_feed+html_row_scan_45s")
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    errors: list[str] = []
    samples: list[dict[str, str]] = []

    ok, code, raw, err = fetch_url(feed_url, **_net_kwargs(config))
    status["http_status"] = code
    if ok:
        status["ok"] = True
        entries = parse_rss_or_atom(raw)
        status["raw_links_found"] += len(entries)
        for ent in entries:
            link = ent["link"]
            if not link or link in seen:
                continue
            combined = f"{ent['title']} {ent['description']}"
            m_ag, m_tp = match_agencies(combined, agencies), match_topics(combined, keywords)
            if not m_ag and not m_tp:
                record_unmatched(samples, link, ent["title"])
                continue
            seen.add(link)
            items.append({
                "id": f"rule-{len(items) + 1}",
                "rule_code": ent["title"][:40],
                "title": ent["title"][:200],
                "agencies": m_ag or ["Cross-Agency"],
                "topics": m_tp or ["Citizen & Digital Services"],
                "date": ent["date"][:16] if ent["date"] else dt.date.today().isoformat(),
                "status": "Clearinghouse Rule (RSS)",
                "summary": ent["description"][:280] or f"Matched from {feed_url}",
                "url": link,
                "data_origin": "live",
            })
            if len(items) >= max_items:
                break
    elif err:
        errors.append(f"RSS: {err}")

    if not items and BeautifulSoup is not None:
        p_ok, p_code, p_raw, p_err = fetch_url(page_url, **_net_kwargs(config, timeout_override=html_timeout))
        status["http_status"] = p_code or status["http_status"]
        if p_ok:
            status["ok"] = True
            soup = BeautifulSoup(p_raw, "html.parser")
            anchors = soup.find_all("a", href=True)
            status["raw_links_found"] += len(anchors)
            for a in anchors:
                href = urljoin(page_url, a["href"])
                if href in seen or "/code/chr/" not in href.lower():
                    continue
                row_text = extract_row_context(a)
                m_ag, m_tp = match_agencies(row_text, agencies), match_topics(row_text, keywords)
                if not m_ag and not m_tp:
                    record_unmatched(samples, href, row_text)
                    continue
                seen.add(href)
                label = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
                items.append({
                    "id": f"rule-{len(items) + 1}",
                    "rule_code": label[:40] or "Clearinghouse Rule",
                    "title": row_text[:200],
                    "agencies": m_ag or ["Cross-Agency"],
                    "topics": m_tp or ["Citizen & Digital Services"],
                    "date": dt.date.today().isoformat(),
                    "status": "Pending / Posted Rule",
                    "summary": row_text[:300],
                    "url": href,
                    "data_origin": "live",
                })
                if len(items) >= max_items:
                    break
        elif p_err:
            errors.append(f"HTML({html_timeout}s): {p_err}")

    status["matched_count"] = status["count"] = len(items)
    status["error"] = "; ".join(errors[:3])
    finalize_samples(status, samples)
    return items, status


def scrape_daybook(config: dict[str, Any], max_items: int = 25) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Scrape Capitol Daybook & InSession chamber pages (legis.wisconsin.gov/today, insession.*)."""
    sources, agencies, keywords = config["sources"], config["agencies"], config["keywords"]
    urls = sources.get("daybook_urls", ["https://legis.wisconsin.gov/today"])
    kw = _net_kwargs(config)
    status = make_status("Capitol Daybook & Calendars", urls[0], "html_agenda_scan")
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    errors: list[str] = []
    samples: list[dict[str, str]] = []

    for url in urls:
        ok, code, raw, err = fetch_url(url, **kw)
        status["http_status"] = code or status["http_status"]
        if not ok:
            if err:
                errors.append(f"{url}: {err}")
            continue
        status["ok"] = True
        if BeautifulSoup is None:
            continue
        soup = BeautifulSoup(raw, "html.parser")
        anchors = soup.find_all("a", href=True)
        status["raw_links_found"] += len(anchors)
        chamber = "Assembly" if "assembly" in url.lower() else ("Senate" if "senate" in url.lower() else "Capitol Today")
        for a in anchors:
            href = urljoin(url, a["href"])
            if href in seen or "legis.wisconsin.gov" not in href.lower():
                continue
            row_text = extract_row_context(a)
            txt = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
            if len(txt) < 5:
                continue
            is_cal = any(k in (href + " " + row_text).lower() for k in ("calendar", "hearing", "agenda", "session", "floor", "notice", "schedule", "bill"))
            m_ag, m_tp = match_agencies(row_text, agencies), match_topics(row_text, keywords)
            if not (m_ag or m_tp or is_cal):
                record_unmatched(samples, href, txt)
                continue
            seen.add(href)
            items.append({
                "id": f"daybook-{len(items) + 1}",
                "title": (row_text if len(txt) < 18 else txt)[:200],
                "agencies": m_ag or ["Cross-Agency"],
                "topics": m_tp or ["Procurement & Contracting"],
                "date": dt.date.today().isoformat(),
                "status": chamber,
                "summary": row_text[:300] or f"Official schedule item from {url}.",
                "url": href,
                "data_origin": "live",
            })
            if len(items) >= max_items:
                break

    status["matched_count"] = status["count"] = len(items)
    status["error"] = "; ".join(errors[:3])
    finalize_samples(status, samples)
    return items, status


def scrape_lfb_motions(config: dict[str, Any], max_items: int = 30) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Scrape JFC & LFB budget motions and papers (docs.legis.wisconsin.gov/misc/lfb/)."""
    sources, agencies, keywords = config["sources"], config["agencies"], config["keywords"]
    urls = [sources["lfb_jfc_motions_url"], sources.get("lfb_budget_url", "")]
    kw = _net_kwargs(config)
    status = make_status("JFC & LFB Motions & Papers", urls[0], "html_pdf_index_scan")
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    errors: list[str] = []
    samples: list[dict[str, str]] = []

    for url in [u for u in urls if u]:
        ok, code, raw, err = fetch_url(url, **kw)
        status["http_status"] = code or status["http_status"]
        if not ok:
            if err and code != 404:
                errors.append(f"{url}: {err}")
            continue
        status["ok"] = True
        if BeautifulSoup is None:
            continue
        soup = BeautifulSoup(raw, "html.parser")
        anchors = soup.find_all("a", href=True)
        status["raw_links_found"] += len(anchors)
        for a in anchors:
            href = urljoin(url, a["href"])
            if href in seen or "/misc/lfb/" not in href.lower():
                continue
            row_text = extract_row_context(a)
            txt = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
            if len(txt) < 4:
                continue
            m_ag, m_tp = match_agencies(row_text, agencies), match_topics(row_text, keywords)
            is_motion = any(k in (href + " " + txt).lower() for k in ("motion", "paper", "2027", "2025", "budget", "pdf"))
            if not (m_ag or m_tp or is_motion):
                record_unmatched(samples, href, txt)
                continue
            seen.add(href)
            items.append({
                "id": f"lfb-{len(items) + 1}",
                "title": (txt if len(txt) > 12 else row_text)[:200],
                "agencies": m_ag or ["Cross-Agency"],
                "topics": m_tp or ["Procurement & Contracting"],
                "date": dt.date.today().isoformat(),
                "status": "LFB / JFC Public Doc",
                "summary": row_text[:300],
                "url": href,
                "data_origin": "live",
            })
            if len(items) >= max_items:
                break

    status["matched_count"] = status["count"] = len(items)
    status["error"] = "; ".join(errors[:3])
    finalize_samples(status, samples)
    return items, status


def scrape_executive_actions(config: dict[str, Any], max_items: int = 30) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Scrape Wisconsin Acts, Veto Messages, and Floor Calendars from docs.legis.wisconsin.gov."""
    sources, agencies, keywords = config["sources"], config["agencies"], config["keywords"]
    sessions = config.get("legislative_sessions", ["2025"])
    base, feed_base = sources["legis_docs_base"], sources["legis_feed_base"]
    kw = _net_kwargs(config)
    status = make_status("Executive & Floor Actions", f"{base}/{sessions[0]}/related/acts", "rss_feed+related_html")
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    errors: list[str] = []
    samples: list[dict[str, str]] = []

    for sess in sessions:
        for sub in sources.get("exec_actions_subpaths", ["/related/acts", "/related/vetoes", "/related/calendars/assembly", "/related/calendars/senate"]):
            if len(items) >= max_items:
                break
            feed_url = f"{feed_base}/{sess}{sub}"
            ok, code, raw, err = fetch_url(feed_url, **kw)
            status["http_status"] = code or status["http_status"]
            if ok:
                status["ok"] = True
                entries = parse_rss_or_atom(raw)
                status["raw_links_found"] += len(entries)
                for ent in entries[:25]:
                    link = ent["link"]
                    if not link or link in seen:
                        continue
                    combined = f"{ent['title']} {ent['description']}"
                    m_ag, m_tp = match_agencies(combined, agencies), match_topics(combined, keywords)
                    label = "Act / Signed" if "act" in sub else ("Veto Message" if "veto" in sub else "Floor Calendar")
                    seen.add(link)
                    items.append({
                        "id": f"exec-{sess}-{len(items) + 1}",
                        "title": ent["title"][:200] or label,
                        "agencies": m_ag or ["Cross-Agency"],
                        "topics": m_tp or ["Procurement & Contracting"],
                        "date": ent["date"][:16] if ent["date"] else dt.date.today().isoformat(),
                        "status": f"{sess} {label}",
                        "summary": ent["description"][:280] or f"Official {label.lower()} feed entry from {feed_url}.",
                        "url": link,
                        "data_origin": "live",
                    })
                    if len(items) >= max_items:
                        break
            elif err and code != 404:
                errors.append(f"{feed_url}: {err}")

    status["matched_count"] = status["count"] = len(items)
    status["error"] = "; ".join(errors[:3])
    finalize_samples(status, samples)
    return items, status


def scrape_lobbying(config: dict[str, Any], max_items: int = 15) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Fetch public links/signals from Wisconsin Ethics Commission Eye on Lobbying."""
    url = config["sources"]["lobbying_home_url"]
    agencies, keywords = config["agencies"], config["keywords"]
    kw = _net_kwargs(config)
    status = make_status("Eye on Lobbying (Ethics Commission)", url, "public_html_scan")
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    samples: list[dict[str, str]] = []

    ok, code, raw, err = fetch_url(url, **kw)
    status["http_status"] = code
    if not ok:
        status["error"] = err
    elif BeautifulSoup is not None:
        status["ok"] = True
        soup = BeautifulSoup(raw, "html.parser")
        anchors = soup.find_all("a", href=True)
        status["raw_links_found"] = len(anchors)
        for a in anchors:
            href = urljoin(url, a["href"])
            txt = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
            if href in seen or len(txt) < 5:
                continue
            low = (href + " " + txt).lower()
            if not any(t in low for t in ("principal", "lobby", "bill", "search", "report", "spending", "session", "client", "topic")):
                record_unmatched(samples, href, txt)
                continue
            seen.add(href)
            row_text = extract_row_context(a)
            items.append({
                "id": f"lobby-{len(items) + 1}",
                "title": txt[:180],
                "agencies": match_agencies(row_text, agencies) or ["Cross-Agency"],
                "topics": match_topics(row_text, keywords) or ["Procurement & Contracting"],
                "date": dt.date.today().isoformat(),
                "status": "Public Ethics Lookup",
                "summary": row_text[:280] or "Official Wisconsin Ethics Commission Eye on Lobbying public resource.",
                "url": href,
                "data_origin": "live",
            })
            if len(items) >= max_items:
                break

    status["matched_count"] = status["count"] = len(items)
    finalize_samples(status, samples)
    return items, status


def build_digest(sections: dict[str, list[dict[str, Any]]], focus_agencies: list[str]) -> dict[str, Any]:
    """Generate a focus-agency Daily Digest rollup from all collected sections."""
    candidates: list[dict[str, Any]] = []
    for section_name, rows in sections.items():
        for row in rows:
            ags = row.get("agencies") or ([row["agency_code"]] if row.get("agency_code") else [])
            focus_hits = [a for a in ags if a in focus_agencies]
            score = (3 if row.get("data_origin") == "live" else 1) + (2 if focus_hits else 0) + (1 if row.get("topics") else 0)
            if focus_hits or row.get("data_origin") == "live":
                candidates.append({
                    "section": section_name,
                    "title": row.get("title") or row.get("committee_name") or row.get("rule_code") or "Update",
                    "agencies": ags or ["Cross-Agency"],
                    "topics": row.get("topics", []),
                    "date": row.get("date", ""),
                    "status": row.get("status", ""),
                    "data_origin": row.get("data_origin", "seeded_sample"),
                    "url": row.get("url", ""),
                    "_score": score,
                })
    candidates.sort(key=lambda r: (r["_score"], r.get("date", "")), reverse=True)
    highlights = [{k: v for k, v in c.items() if k != "_score"} for c in candidates[:18]]

    by_agency: dict[str, dict[str, Any]] = {}
    for ag in focus_agencies:
        ag_rows = [c for c in candidates if ag in c["agencies"]]
        by_agency[ag] = {
            "count": len(ag_rows),
            "top_items": [
                {"section": r["section"], "title": r["title"], "url": r["url"], "date": r["date"]}
                for r in ag_rows[:3]
            ],
        }
    return {"generated_at_utc": utc_now_iso(), "highlights": highlights, "by_agency": by_agency}


def build_seeded_dataset(config: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    sources = config["sources"]
    ag = config["agencies"]
    return {
        "budget_requests": [
            {"id": "doa-505-2027-29", "agency_code": "DOA/DET", "agency_num": "505", "agency_name": ag[0]["name"], "title": "2027-29 DOA Biennial Budget Request (incl. DET Security & Endpoints)", "biennium": "2027-29", "date": "2026-09-15", "status": "Submitted to SBO", "appropriation_ref": "Wis. Stat. s. 20.505", "summary": "Enterprise security program roadmap, compliance monitoring, and baseline endpoint security profile.", "topics": ["IT Modernization", "Cybersecurity & Risk"], "url": ag[0]["budget_pdf_url"], "data_origin": "seeded_sample"},
            {"id": "doa-435-2027-29", "agency_code": "DHS", "agency_num": "435", "agency_name": ag[1]["name"], "title": "2027-29 DHS Biennial Budget Request (Medicaid & FoodShare)", "biennium": "2027-29", "date": "2026-09-15", "status": "Submitted to SBO", "appropriation_ref": "Wis. Stat. s. 20.435", "summary": "Medicaid caseload/intensity adjustments, FSET, and state health center operations.", "topics": ["Citizen & Digital Services", "IT Modernization"], "url": ag[1]["budget_pdf_url"], "data_origin": "seeded_sample"},
            {"id": "doa-445-2027-29", "agency_code": "DWD", "agency_num": "445", "agency_name": ag[2]["name"], "title": "2027-29 DWD Biennial Budget Request", "biennium": "2027-29", "date": "2026-09-15", "status": "Submitted to SBO", "appropriation_ref": "Wis. Stat. s. 20.445", "summary": "Workforce program operations and UI modernization watch items.", "topics": ["IT Modernization", "Citizen & Digital Services"], "url": ag[2]["budget_pdf_url"], "data_origin": "seeded_sample"},
            {"id": "doa-395-2027-29", "agency_code": "DOT", "agency_num": "395", "agency_name": ag[3]["name"], "title": "2027-29 WisDOT Biennial Budget Request (Part 2)", "biennium": "2027-29", "date": "2026-11-13", "status": "Submitted to SBO", "appropriation_ref": "Wis. Stat. s. 20.395", "summary": "Transportation operations, DMV digital services, and modernization items.", "topics": ["Citizen & Digital Services", "Procurement & Contracting"], "url": ag[3]["budget_pdf_url"], "data_origin": "seeded_sample"},
            {"id": "doa-515-2027-29", "agency_code": "ETF", "agency_num": "515", "agency_name": ag[4]["name"], "title": "2027-29 ETF Biennial Budget Request (Performance Architecture)", "biennium": "2027-29", "date": "2026-09-15", "status": "Submitted to SBO", "appropriation_ref": "Wis. Stat. s. 20.515", "summary": "Modernization initiatives including Performance Architecture Phase 1.", "topics": ["IT Modernization", "AI & Automation"], "url": ag[4]["budget_pdf_url"], "data_origin": "seeded_sample"},
            {"id": "doa-437-2027-29", "agency_code": "DCF", "agency_num": "437", "agency_name": ag[5]["name"], "title": "2027-29 DCF Biennial Budget Request (Child Support & Early Care)", "biennium": "2027-29", "date": "2026-11-13", "status": "Submitted to SBO", "appropriation_ref": "Wis. Stat. s. 20.437", "summary": "Child support performance, out-of-home care, and early care & education access.", "topics": ["Citizen & Digital Services", "IT Modernization"], "url": ag[5]["budget_pdf_url"], "data_origin": "seeded_sample"},
            {"id": "doa-285-2027-29", "agency_code": "UW System", "agency_num": "285", "agency_name": ag[6]["name"], "title": "2027-29 Universities of Wisconsin Biennial Budget Request", "biennium": "2027-29", "date": "2026-09-15", "status": "Submitted to SBO", "appropriation_ref": "Wis. Stat. s. 20.285", "summary": "Degree, access, retention, and graduation performance measures and Chapter 20 funds.", "topics": ["IT Modernization", "Citizen & Digital Services"], "url": ag[6]["budget_pdf_url"], "data_origin": "seeded_sample"},
            {"id": "doa-policy-2027-29", "agency_code": "DOA/DET", "agency_num": "505", "agency_name": "DOA State Budget Office (Statewide Policy)", "title": "2027-29 Agency Budget Requests & Revenue Estimates (Nov 20, 2026)", "biennium": "2027-29", "date": "2026-11-20", "status": "Published", "appropriation_ref": "Wis. Stat. s. 16.423 / s. 16.43", "summary": "Statewide 0%/5% scenarios, IT ROI rule, DET review requirement, and Budget Stabilization Fund summary.", "topics": ["IT Modernization", "Procurement & Contracting", "Cybersecurity & Risk"], "url": sources["doa_agency_requests_summary_pdf"], "data_origin": "seeded_sample"},
        ],
        "bills": [
            {"id": "bill-2025-ab1078", "bill_number": "2025 AB 1078", "title": "2025 Assembly Bill 1078 (Reference Proposal)", "agencies": ["Cross-Agency"], "topics": ["IT Modernization"], "date": "2026-12-18", "status": "Seeded Reference", "summary": "Replaced by live /reg/asm/bill and /reg/sen/bill records during online runs.", "url": "https://docs.legis.wisconsin.gov/2025/proposals/reg/asm/bill/ab1078", "data_origin": "seeded_sample"},
        ],
        "committees": [
            {"id": "comm-2025-jfc", "committee_name": "Joint Committee on Finance (JFC)", "agencies": ["DOA/DET", "DHS", "DWD", "DOT", "ETF", "DCF", "UW System"], "topics": ["Procurement & Contracting", "IT Modernization"], "date": "2026-12-18", "status": "Seeded Reference", "summary": "Monitors budget motions, s. 13.10 requests, and executive budget hearings.", "url": "https://docs.legis.wisconsin.gov/2025/committees/joint/2920", "data_origin": "seeded_sample"},
        ],
        "admin_rules": [
            {"id": "rule-chr-watch", "rule_code": "Clearinghouse Rules (CR)", "title": "Wisconsin Administrative Code & Clearinghouse Rules Index", "agencies": ["DOA/DET", "DHS", "DWD", "DOT", "ETF", "DCF"], "topics": ["Citizen & Digital Services", "Cybersecurity & Risk"], "date": "2026-12-18", "status": "Seeded Reference", "summary": "Tracks pending permanent and emergency rules under Wis. Stat. ch. 227.", "url": sources["legis_admin_rules_url"], "data_origin": "seeded_sample"},
        ],
        "daybook": [
            {"id": "daybook-today", "title": "Wisconsin Legislature Today — Floor & Committee Schedule", "agencies": ["DOA/DET", "DHS", "DWD", "DOT", "ETF", "DCF", "UW System"], "topics": ["Procurement & Contracting"], "date": dt.date.today().isoformat(), "status": "Capitol Today", "summary": "Official daily schedule portal for Wisconsin Senate, Assembly, and committee hearings.", "url": "https://legis.wisconsin.gov/today", "data_origin": "seeded_sample"},
            {"id": "daybook-asm", "title": "Assembly InSession Calendar & Floor Agenda", "agencies": ["Cross-Agency"], "topics": ["Procurement & Contracting"], "date": dt.date.today().isoformat(), "status": "Assembly", "summary": "Official Wisconsin State Assembly InSession daily calendar.", "url": "https://insession.legis.wisconsin.gov/assembly", "data_origin": "seeded_sample"},
            {"id": "daybook-sen", "title": "Senate InSession Calendar & Floor Agenda", "agencies": ["Cross-Agency"], "topics": ["Procurement & Contracting"], "date": dt.date.today().isoformat(), "status": "Senate", "summary": "Official Wisconsin State Senate InSession daily calendar.", "url": "https://insession.legis.wisconsin.gov/senate", "data_origin": "seeded_sample"},
        ],
        "lfb_motions": [
            {"id": "lfb-jfc-motions", "title": "Legislative Fiscal Bureau — JFC Budget Motions Archive", "agencies": ["DOA/DET", "DHS", "DWD", "DOT", "ETF", "DCF", "UW System"], "topics": ["IT Modernization", "Procurement & Contracting"], "date": "2026-12-18", "status": "LFB / JFC Public Doc", "summary": "Adopted Joint Committee on Finance budget motions and LFB agency papers.", "url": sources["lfb_jfc_motions_url"], "data_origin": "seeded_sample"},
        ],
        "executive_actions": [
            {"id": "exec-acts-ref", "title": "Wisconsin Acts & Governor Veto Messages (Official Index)", "agencies": ["DOA/DET", "DHS", "DWD", "DOT", "ETF", "DCF", "UW System"], "topics": ["Procurement & Contracting"], "date": "2026-12-18", "status": "Executive / Floor Reference", "summary": "Official enacted acts, veto messages, and daily floor passage calendars.", "url": "https://docs.legis.wisconsin.gov/2025/related/acts", "data_origin": "seeded_sample"},
        ],
        "lobbying": [
            {"id": "lobby-ethics-home", "title": "Wisconsin Ethics Commission — Eye on Lobbying Public Portal", "agencies": ["DOA/DET", "DHS", "DWD", "DOT", "ETF", "DCF", "UW System"], "topics": ["Procurement & Contracting", "IT Modernization"], "date": "2026-12-18", "status": "Public Ethics Lookup", "summary": "Search registered principals, lobbyists, lobbying efforts by bill, and spending disclosures.", "url": sources["lobbying_home_url"], "data_origin": "seeded_sample"},
        ],
    }


def _apply_fallback(
    key: str,
    live_items: list[dict[str, Any]],
    status: dict[str, Any],
    cache_data: dict[str, Any],
    seeded_data: dict[str, list[dict[str, Any]]],
    allow_fallback: bool,
) -> list[dict[str, Any]]:
    if live_items:
        return live_items
    if not allow_fallback:
        return []
    cached_rows = [r for r in (cache_data.get(key) or []) if r.get("data_origin") in ("live", "cached")]
    if cached_rows:
        reused = [{**r, "data_origin": "cached"} for r in cached_rows]
        status["mode"] = "cached"
        status["count"] = len(reused)
        return reused
    status["mode"] = "seeded_fallback"
    return seeded_data[key]


def run_tracker(
    config_path: Path,
    output_path: Path,
    seed_only: bool = False,
    parse_pdfs: bool = False,
    cache_from: Path | None = None,
    allow_seed_fallback: bool = True,
) -> dict[str, Any]:
    config = load_config(config_path)
    seeded = build_seeded_dataset(config)
    cache_data = load_cache(cache_from)
    focus_agencies = [a["code"] for a in config["agencies"]]

    if seed_only:
        data_sections = seeded
        source_statuses = [
            {
                **make_status("All Sources (8 official feeds)", config["sources"]["doa_current_budget_page"], "seed_only"),
                "mode": "seeded_only",
                "ok": True,
                "count": sum(len(v) for v in seeded.values()),
                "matched_count": sum(len(v) for v in seeded.values()),
                "sample_unmatched_hrefs": [],
                "error": "Run with --seed-only; using clearly labeled seeded baseline data.",
            }
        ]
        run_mode = "seeded_only"
    else:
        jobs = [
            ("budget_requests", scrape_doa_budget_requests(config, parse_pdfs=parse_pdfs)),
            ("bills", scrape_legis_bills(config)),
            ("committees", scrape_legis_committees(config)),
            ("admin_rules", scrape_admin_rules(config)),
            ("daybook", scrape_daybook(config)),
            ("lfb_motions", scrape_lfb_motions(config)),
            ("executive_actions", scrape_executive_actions(config)),
            ("lobbying", scrape_lobbying(config)),
        ]
        data_sections = {}
        source_statuses = []
        for key, (rows, st) in jobs:
            final_rows = _apply_fallback(key, rows, st, cache_data, seeded, allow_seed_fallback)
            data_sections[key] = final_rows
            source_statuses.append(st)

        any_live = any(s["mode"] == "live" and s["ok"] and s["count"] > 0 for s in source_statuses)
        all_live = all(s["mode"] == "live" and s["ok"] and s["count"] > 0 for s in source_statuses)
        run_mode = "live" if all_live else ("hybrid" if any_live else "seeded_fallback")

    digest = build_digest(data_sections, focus_agencies)
    payload: dict[str, Any] = {
        "metadata": {
            "project": config["project"],
            "version": config["version"],
            "biennium": config["biennium"],
            "legislative_sessions": config.get("legislative_sessions", ["2025"]),
            "primary_session": config.get("primary_session", "2025"),
            "generated_at_utc": utc_now_iso(),
            "run_mode": run_mode,
            "contains_seeded_data": any(
                item.get("data_origin") == "seeded_sample"
                for rows in data_sections.values()
                for item in rows
            ),
            "focus_agencies": focus_agencies,
            "topic_categories": list(config["keywords"].keys()),
            "counts": {k: len(v) for k, v in data_sections.items()},
            "sources_status": source_statuses,
        },
        "digest": digest,
        **data_sections,
    }

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, ensure_ascii=False)
    return payload


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Wisconsin DOA Budget & Legislative Tracker v4 scraper")
    p.add_argument("--config", type=Path, default=Path("config.json"))
    p.add_argument("--output", type=Path, default=Path("data/data.json"))
    p.add_argument("--cache-from", type=Path, default=None)
    p.add_argument("--seed-only", action="store_true")
    p.add_argument("--parse-pdfs", action="store_true")
    return p.parse_args(argv)


def main() -> int:
    args = parse_args()
    allow_seed = os.environ.get("ALLOW_SEED_FALLBACK", "true").lower() in ("1", "true", "yes")
    payload = run_tracker(
        config_path=args.config,
        output_path=args.output,
        seed_only=args.seed_only,
        parse_pdfs=args.parse_pdfs,
        cache_from=args.cache_from,
        allow_seed_fallback=allow_seed,
    )
    m = payload["metadata"]
    print(f"[OK] v{m['version']} generated {args.output} | mode={m['run_mode']} | counts={m['counts']} | digest={len(payload['digest']['highlights'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
