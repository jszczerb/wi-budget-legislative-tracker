#!/usr/bin/env python3
"""Wisconsin DOA Budget & Legislative Tracker - v3 Scraper & Aggregator.

Changes in v3 (following Run #2 commit a16caeb):
- Preserves winning DOA State Budget Office (live, HTTP 200, 8 matched) and
  WI Legislature Admin Rules (live, HTTP 200, 30 matched) strategies untouched.
- Fixes WI Legislature Bills: targets real chamber bill subpaths
  (/reg/asm/bill, /reg/sen/bill, /reg) and matching RSS feeds
  (/feed/{session}/proposals/reg/asm/bill, /sen/bill, /proposals), scanning
  full row/entry context for relating clauses and agency/IT keywords.
- Fixes WI Legislature Committees: uses case-insensitive /committees/ URL
  matching (catches /Joint/2926 as well as /joint/2920), accepts numeric
  committee ID links (/committees/(joint|senate|assembly)/<id>), and evaluates
  priority_committees against full row context.
- Adds sample_unmatched_hrefs (up to 10 {href, text} entries) to sources_status
  whenever raw_links_found > 0 and matched_count == 0.
"""

from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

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
    "Mozilla/5.0 (compatible; WI-Budget-Legislative-Tracker/3.0; "
    "+https://github.com/jszczerb)"
)

COMMITTEE_ID_RE = re.compile(r"/committees/(?:joint|senate|assembly)/\d+", re.IGNORECASE)
BILL_PATH_RE = re.compile(r"/proposals/(?:reg/)?(?:asm|sen)?/?(?:bill/)?[as]b\d+", re.IGNORECASE)


def load_config(config_path: Path) -> dict[str, Any]:
    with config_path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def match_agencies(text: str, agencies: list[dict[str, Any]]) -> list[str]:
    if not text:
        return []
    matched: list[str] = []
    for agency in agencies:
        for alias in agency.get("aliases", []):
            pattern = rf"\b{re.escape(alias)}\b"
            if re.search(pattern, text, flags=re.IGNORECASE):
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


def record_unmatched(
    samples: list[dict[str, str]],
    href: str,
    text: str,
    limit: int = 10,
) -> None:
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


def fetch_url(
    url: str,
    timeout: int = 20,
    method: str = "GET",
    stream: bool = False,
) -> tuple[bool, int | None, bytes, str]:
    if requests is None:
        return False, None, b"", "requests library not installed"
    try:
        resp = requests.request(
            method,
            url,
            headers={"User-Agent": USER_AGENT},
            timeout=timeout,
            allow_redirects=True,
            stream=stream,
        )
        status = resp.status_code
        body = b"" if method == "HEAD" else resp.content
        if status >= 400:
            return False, status, b"", f"HTTP {status} for {resp.url}"
        return True, status, body, ""
    except Exception as exc:  # noqa: BLE001
        return False, None, b"", str(exc)


def extract_pdf_snippet(pdf_bytes: bytes, max_pages: int = 4) -> str:
    if PdfReader is None or not pdf_bytes:
        return ""
    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        chunks: list[str] = []
        for page in reader.pages[:max_pages]:
            chunks.append(page.extract_text() or "")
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
            entries.append(
                {"title": title, "link": link, "description": re.sub(r"\s+", " ", desc), "date": pub}
            )

    if not entries:
        for entry in root.findall(".//entry"):
            title = (entry.findtext("title") or "").strip()
            link_el = entry.find("link")
            link = link_el.attrib.get("href", "").strip() if link_el is not None else ""
            summary = re.sub(
                r"<[^>]+>",
                " ",
                (entry.findtext("summary") or entry.findtext("content") or "").strip(),
            )
            updated = (entry.findtext("updated") or entry.findtext("published") or "").strip()
            if title or link:
                entries.append(
                    {
                        "title": title,
                        "link": link,
                        "description": re.sub(r"\s+", " ", summary),
                        "date": updated,
                    }
                )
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


def scrape_doa_budget_requests(
    config: dict[str, Any],
    timeout: int,
    parse_pdfs: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Unchanged winning v2 strategy (Run #2: live, HTTP 200, 8 matched)."""
    sources = config["sources"]
    agencies = config["agencies"]
    keywords = config["keywords"]
    landing_url = sources["doa_current_budget_page"]

    status: dict[str, Any] = {
        "source": "DOA State Budget Office (2027-29)",
        "url": landing_url,
        "strategy": "html_index_follow+direct_pdf",
        "http_status": None,
        "raw_links_found": 0,
        "matched_count": 0,
        "mode": "live",
        "ok": False,
        "count": 0,
        "error": "",
    }
    samples: list[dict[str, str]] = []
    discovered_pdfs: dict[str, str] = {}
    ok, code, raw, err = fetch_url(landing_url, timeout=timeout)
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
            sub_ok, _, sub_raw, _ = fetch_url(sub_url, timeout=timeout)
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
            pdf_ok, pdf_code, pdf_raw, _ = fetch_url(pdf_url, timeout=timeout, method="GET")
            if pdf_ok:
                verified_live = True
                snippet = extract_pdf_snippet(pdf_raw, max_pages=4)
                status["ok"] = True
            elif status["http_status"] is None:
                status["http_status"] = pdf_code
        else:
            head_ok, head_code, _, _ = fetch_url(pdf_url, timeout=timeout, method="HEAD")
            if head_ok:
                verified_live = True
                status["ok"] = True
            elif head_code not in (403, 405) and status["http_status"] is None:
                status["http_status"] = head_code

        if not verified_live:
            continue

        title = discovered_pdfs.get(pdf_url, f"2027-29 {agency['code']} Biennial Budget Request")
        combined = f"{agency['name']} {agency['code']} {title} {snippet}"
        topics = match_topics(combined, keywords)
        items.append(
            {
                "id": f"doa-{agency['agency_num']}-2027-29",
                "agency_code": agency["code"],
                "agency_num": agency["agency_num"],
                "agency_name": agency["name"],
                "title": title,
                "biennium": config["biennium"],
                "date": "2026-09-15",
                "status": "Live Direct PDF Verified",
                "appropriation_ref": f"Wis. Stat. s. 20.{agency['agency_num']}",
                "summary": snippet[:340]
                if snippet
                else f"Official DOA 2027-29 biennial budget PDF for {agency['name']}.",
                "topics": topics or ["IT Modernization"],
                "url": pdf_url,
                "data_origin": "live",
            }
        )

    summary_pdf = sources.get("doa_agency_requests_summary_pdf")
    if summary_pdf and (summary_pdf in discovered_pdfs or parse_pdfs):
        items.append(
            {
                "id": "doa-policy-2027-29",
                "agency_code": "DOA/DET",
                "agency_num": "505",
                "agency_name": "DOA State Budget Office (Statewide Policy)",
                "title": discovered_pdfs.get(
                    summary_pdf, "2027-29 Agency Budget Requests & Revenue Estimates (Nov 20, 2026)"
                ),
                "biennium": config["biennium"],
                "date": "2026-11-20",
                "status": "Published",
                "appropriation_ref": "Wis. Stat. s. 16.423 / s. 16.43",
                "summary": "Statewide 2027-29 budget request summary and revenue estimates published by DOA State Budget Office.",
                "topics": ["IT Modernization", "Procurement & Contracting", "Cybersecurity & Risk"],
                "url": summary_pdf,
                "data_origin": "live",
            }
        )

    status["matched_count"] = len(items)
    status["count"] = len(items)
    finalize_samples(status, samples)
    return items, status


def scrape_legis_bills(
    config: dict[str, Any],
    timeout: int,
    max_items: int = 40,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Scrape WI Legislature bills via chamber RSS feeds and /reg/asm/bill, /reg/sen/bill."""
    sources = config["sources"]
    agencies = config["agencies"]
    keywords = config["keywords"]
    sessions = config.get("legislative_sessions", ["2025"])
    base = sources["legis_docs_base"]
    feed_base = sources["legis_feed_base"]

    status: dict[str, Any] = {
        "source": "WI Legislature - Bills",
        "url": f"{base}/{sessions[0]}/proposals/reg/asm/bill",
        "strategy": "chamber_rss+reg_asm_sen_bill_html",
        "http_status": None,
        "raw_links_found": 0,
        "matched_count": 0,
        "mode": "live",
        "ok": False,
        "count": 0,
        "error": "",
    }
    items: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    errors: list[str] = []
    samples: list[dict[str, str]] = []

    feed_subpaths = sources.get(
        "legis_proposals_feed_subpaths",
        ["/proposals/reg/asm/bill", "/proposals/reg/sen/bill", "/proposals"],
    )
    html_subpaths = sources.get(
        "legis_proposals_subpaths",
        ["/reg/asm/bill", "/reg/sen/bill", "/reg"],
    )

    for sess in sessions:
        if len(items) >= max_items:
            break

        # 1) Try chamber-level RSS/Atom feeds first
        for fsub in feed_subpaths:
            if len(items) >= max_items:
                break
            feed_url = f"{feed_base}/{sess}{fsub}"
            ok, code, raw, err = fetch_url(feed_url, timeout=timeout)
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
                if not link or link in seen_urls:
                    continue
                combined = f"{ent['title']} {ent['description']}"
                matched_ag = match_agencies(combined, agencies)
                matched_tp = match_topics(combined, keywords)
                if not matched_ag and not matched_tp:
                    record_unmatched(samples, link, combined)
                    continue
                seen_urls.add(link)
                items.append(
                    {
                        "id": f"bill-{sess}-{len(items) + 1}",
                        "bill_number": ent["title"][:40],
                        "title": ent["title"][:200],
                        "agencies": matched_ag or ["Cross-Agency"],
                        "topics": matched_tp or ["IT Modernization"],
                        "date": ent["date"][:16] if ent["date"] else dt.date.today().isoformat(),
                        "status": f"{sess} Session (RSS Feed)",
                        "summary": ent["description"][:320] or f"Matched from {feed_url}",
                        "url": link,
                        "data_origin": "live",
                    }
                )
                if len(items) >= max_items:
                    break

        # 2) Crawl real chamber bill HTML listings (/reg/asm/bill, /reg/sen/bill, /reg)
        if len(items) < max_items and BeautifulSoup is not None:
            for sub in html_subpaths:
                if len(items) >= max_items:
                    break
                sub_url = f"{base}/{sess}/proposals{sub}"
                s_ok, s_code, s_raw, s_err = fetch_url(sub_url, timeout=timeout)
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
                    if href in seen_urls or "/proposals/" not in href.lower():
                        continue
                    link_text = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
                    row_text = extract_row_context(a)
                    is_bill_link = bool(BILL_PATH_RE.search(href))
                    matched_ag = match_agencies(row_text, agencies)
                    matched_tp = match_topics(row_text, keywords)
                    if not (matched_ag or matched_tp):
                        if is_bill_link or "bill" in href.lower():
                            record_unmatched(samples, href, row_text or link_text)
                        continue
                    seen_urls.add(href)
                    items.append(
                        {
                            "id": f"bill-{sess}-{len(items) + 1}",
                            "bill_number": link_text[:32] or "Proposal",
                            "title": row_text[:200],
                            "agencies": matched_ag or ["Cross-Agency"],
                            "topics": matched_tp or ["Procurement & Contracting"],
                            "date": dt.date.today().isoformat(),
                            "status": f"{sess} Session ({sub.strip('/').upper()})",
                            "summary": row_text[:320],
                            "url": href,
                            "data_origin": "live",
                        }
                    )
                    if len(items) >= max_items:
                        break

    status["matched_count"] = len(items)
    status["count"] = len(items)
    status["error"] = "; ".join(errors[:3])
    finalize_samples(status, samples)
    return items, status


def scrape_legis_committees(
    config: dict[str, Any],
    timeout: int,
    max_items: int = 40,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Scrape WI Legislature committees with case-insensitive /committees/(joint|senate|assembly)/<id> matching."""
    sources = config["sources"]
    agencies = config["agencies"]
    keywords = config["keywords"]
    priority = config.get("priority_committees", [])
    sessions = config.get("legislative_sessions", ["2025"])
    base = sources["legis_docs_base"]
    feed_base = sources["legis_feed_base"]

    status: dict[str, Any] = {
        "source": "WI Legislature - Committees",
        "url": f"{base}/{sessions[0]}/committees/joint",
        "strategy": "rss_feed+case_insensitive_committee_ids",
        "http_status": None,
        "raw_links_found": 0,
        "matched_count": 0,
        "mode": "live",
        "ok": False,
        "count": 0,
        "error": "",
    }
    items: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    errors: list[str] = []
    samples: list[dict[str, str]] = []

    for sess in sessions:
        if len(items) >= max_items:
            break

        # 1) Try RSS feed first
        feed_url = f"{feed_base}/{sess}/committees"
        ok, code, raw, err = fetch_url(feed_url, timeout=timeout)
        status["http_status"] = code or status["http_status"]
        if ok:
            status["ok"] = True
            entries = parse_rss_or_atom(raw)
            status["raw_links_found"] += len(entries)
            for ent in entries:
                link = ent["link"]
                if not link or link in seen_urls:
                    continue
                combined = f"{ent['title']} {ent['description']}"
                matched_ag = match_agencies(combined, agencies)
                matched_tp = match_topics(combined, keywords)
                if not (matched_ag or matched_tp or is_priority_committee(combined, priority)):
                    record_unmatched(samples, link, ent["title"])
                    continue
                seen_urls.add(link)
                items.append(
                    {
                        "id": f"comm-{sess}-{len(items) + 1}",
                        "committee_name": ent["title"][:200],
                        "agencies": matched_ag or ["Cross-Agency"],
                        "topics": matched_tp or ["Procurement & Contracting"],
                        "date": ent["date"][:16] if ent["date"] else dt.date.today().isoformat(),
                        "status": f"{sess} Session (RSS)",
                        "summary": ent["description"][:280] or f"Committee feed entry from {feed_url}.",
                        "url": link,
                        "data_origin": "live",
                    }
                )
                if len(items) >= max_items:
                    break
        elif err and code != 404:
            errors.append(f"{sess} RSS: {err}")

        # 2) Crawl chamber subpages (/joint, /senate, /assembly) with case-insensitive matching
        if len(items) < max_items and BeautifulSoup is not None:
            for sub in sources.get("legis_committees_subpaths", ["/joint", "/senate", "/assembly"]):
                if len(items) >= max_items:
                    break
                sub_url = f"{base}/{sess}/committees{sub}"
                s_ok, s_code, s_raw, s_err = fetch_url(sub_url, timeout=timeout)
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
                    href_low = href.lower()
                    name = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
                    if href in seen_urls or len(name) < 4:
                        continue
                    if "/committees/" not in href_low:
                        continue
                    if href_low.rstrip("/") == sub_url.lower().rstrip("/"):
                        continue

                    row_text = extract_row_context(a)
                    matched_ag = match_agencies(row_text, agencies)
                    matched_tp = match_topics(row_text, keywords)
                    has_id_path = bool(COMMITTEE_ID_RE.search(href))
                    prio = is_priority_committee(name, priority) or is_priority_committee(row_text, priority)

                    if not (prio or matched_ag or matched_tp or has_id_path):
                        record_unmatched(samples, href, name)
                        continue
                    # If only generic id path matched, keep priority/agency/topic or clean committee names
                    if has_id_path and not (prio or matched_ag or matched_tp):
                        if len(name) < 8 or name.lower() in ("home", "menu", "feed", "back"):
                            record_unmatched(samples, href, name)
                            continue

                    seen_urls.add(href)
                    items.append(
                        {
                            "id": f"comm-{sess}-{len(items) + 1}",
                            "committee_name": name[:200],
                            "agencies": matched_ag or ["Cross-Agency"],
                            "topics": matched_tp or ["Procurement & Contracting"],
                            "date": dt.date.today().isoformat(),
                            "status": f"{sess} {sub.strip('/').title()} Committee",
                            "summary": f"Active Wisconsin Legislature {sub.strip('/')} committee page tracked for budget, IT, and agency oversight.",
                            "url": href,
                            "data_origin": "live",
                        }
                    )
                    if len(items) >= max_items:
                        break

    status["matched_count"] = len(items)
    status["count"] = len(items)
    status["error"] = "; ".join(errors[:3])
    finalize_samples(status, samples)
    return items, status


def scrape_admin_rules(
    config: dict[str, Any],
    timeout: int,
    max_items: int = 30,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Unchanged winning v2 strategy (Run #2: live, HTTP 200, 30 matched from 13,299 raw)."""
    sources = config["sources"]
    agencies = config["agencies"]
    keywords = config["keywords"]
    feed_url = sources.get("legis_admin_rules_feed", "https://docs.legis.wisconsin.gov/feed/code/chr/all")
    page_url = sources["legis_admin_rules_url"]

    status: dict[str, Any] = {
        "source": "WI Legislature - Admin Rules",
        "url": page_url,
        "strategy": "rss_feed+html_row_scan",
        "http_status": None,
        "raw_links_found": 0,
        "matched_count": 0,
        "mode": "live",
        "ok": False,
        "count": 0,
        "error": "",
    }
    items: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    errors: list[str] = []
    samples: list[dict[str, str]] = []

    ok, code, raw, err = fetch_url(feed_url, timeout=timeout)
    status["http_status"] = code
    if ok:
        status["ok"] = True
        entries = parse_rss_or_atom(raw)
        status["raw_links_found"] += len(entries)
        for ent in entries:
            link = ent["link"]
            if not link or link in seen_urls:
                continue
            combined = f"{ent['title']} {ent['description']}"
            matched_ag = match_agencies(combined, agencies)
            matched_tp = match_topics(combined, keywords)
            if not matched_ag and not matched_tp:
                record_unmatched(samples, link, ent["title"])
                continue
            seen_urls.add(link)
            items.append(
                {
                    "id": f"rule-{len(items) + 1}",
                    "rule_code": ent["title"][:40],
                    "title": ent["title"][:200],
                    "agencies": matched_ag or ["Cross-Agency"],
                    "topics": matched_tp or ["Citizen & Digital Services"],
                    "date": ent["date"][:16] if ent["date"] else dt.date.today().isoformat(),
                    "status": "Clearinghouse Rule (RSS)",
                    "summary": ent["description"][:280] or f"Matched from {feed_url}",
                    "url": link,
                    "data_origin": "live",
                }
            )
            if len(items) >= max_items:
                break
    elif err:
        errors.append(f"RSS: {err}")

    if not items and BeautifulSoup is not None:
        p_ok, p_code, p_raw, p_err = fetch_url(page_url, timeout=timeout)
        status["http_status"] = p_code or status["http_status"]
        if p_ok:
            status["ok"] = True
            soup = BeautifulSoup(p_raw, "html.parser")
            anchors = soup.find_all("a", href=True)
            status["raw_links_found"] += len(anchors)
            for a in anchors:
                href = urljoin(page_url, a["href"])
                if href in seen_urls or "/code/chr/" not in href.lower():
                    continue
                row_text = extract_row_context(a)
                matched_ag = match_agencies(row_text, agencies)
                matched_tp = match_topics(row_text, keywords)
                if not matched_ag and not matched_tp:
                    record_unmatched(samples, href, row_text)
                    continue
                seen_urls.add(href)
                label = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
                items.append(
                    {
                        "id": f"rule-{len(items) + 1}",
                        "rule_code": label[:40] or "Clearinghouse Rule",
                        "title": row_text[:200],
                        "agencies": matched_ag or ["Cross-Agency"],
                        "topics": matched_tp or ["Citizen & Digital Services"],
                        "date": dt.date.today().isoformat(),
                        "status": "Pending / Posted Rule",
                        "summary": row_text[:300],
                        "url": href,
                        "data_origin": "live",
                    }
                )
                if len(items) >= max_items:
                    break
        elif p_err:
            errors.append(f"HTML: {p_err}")

    status["matched_count"] = len(items)
    status["count"] = len(items)
    status["error"] = "; ".join(errors[:3])
    finalize_samples(status, samples)
    return items, status


def build_seeded_dataset(config: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    sources = config["sources"]
    budget_requests = [
        {
            "id": "doa-505-2027-29",
            "agency_code": "DOA/DET",
            "agency_num": "505",
            "agency_name": "Department of Administration / Division of Enterprise Technology",
            "title": "2027-29 DOA Biennial Budget Request (incl. DET Enterprise Security & Baseline Endpoint Program)",
            "biennium": "2027-29",
            "date": "2026-09-15",
            "status": "Submitted to SBO (Reviewed Nov 20, 2026)",
            "appropriation_ref": "Wis. Stat. s. 20.505",
            "summary": "Covers enterprise security program roadmap, agency compliance monitoring, centralized baseline security profile for state-owned endpoints, and DOA IT rate-setting.",
            "topics": ["IT Modernization", "Cybersecurity & Risk"],
            "url": config["agencies"][0]["budget_pdf_url"],
            "data_origin": "seeded_sample",
        },
        {
            "id": "doa-435-2027-29",
            "agency_code": "DHS",
            "agency_num": "435",
            "agency_name": "Department of Health Services",
            "title": "2027-29 DHS Biennial Budget Request (Medicaid, FoodShare & Care Programs)",
            "biennium": "2027-29",
            "date": "2026-09-15",
            "status": "Submitted to SBO",
            "appropriation_ref": "Wis. Stat. s. 20.435",
            "summary": "Biennial request addressing Medicaid intensity/caseload adjustments, FoodShare Employment and Training (FSET), and state health center program operations.",
            "topics": ["Citizen & Digital Services", "IT Modernization"],
            "url": config["agencies"][1]["budget_pdf_url"],
            "data_origin": "seeded_sample",
        },
        {
            "id": "doa-445-2027-29",
            "agency_code": "DWD",
            "agency_num": "445",
            "agency_name": "Department of Workforce Development",
            "title": "2027-29 DWD Biennial Budget Request",
            "biennium": "2027-29",
            "date": "2026-09-15",
            "status": "Submitted to SBO",
            "appropriation_ref": "Wis. Stat. s. 20.445",
            "summary": "Formal 2027-29 agency budget submittal for workforce programs and operations under DOA zero-growth / 5%-reduction scenario instructions.",
            "topics": ["IT Modernization", "Citizen & Digital Services"],
            "url": config["agencies"][2]["budget_pdf_url"],
            "data_origin": "seeded_sample",
        },
        {
            "id": "doa-395-2027-29",
            "agency_code": "DOT",
            "agency_num": "395",
            "agency_name": "Department of Transportation",
            "title": "2027-29 WisDOT Biennial Budget Request (Part 2 Submission)",
            "biennium": "2027-29",
            "date": "2026-11-13",
            "status": "Submitted to SBO",
            "appropriation_ref": "Wis. Stat. s. 20.395",
            "summary": "Second portion of WisDOT's 2027-29 biennial budget request transmitted to DOA State Budget Office.",
            "topics": ["Citizen & Digital Services", "Procurement & Contracting"],
            "url": config["agencies"][3]["budget_pdf_url"],
            "data_origin": "seeded_sample",
        },
        {
            "id": "doa-515-2027-29",
            "agency_code": "ETF",
            "agency_num": "515",
            "agency_name": "Department of Employee Trust Funds",
            "title": "2027-29 ETF Biennial Budget Request (Modernization & Performance Architecture)",
            "biennium": "2027-29",
            "date": "2026-09-15",
            "status": "Submitted to SBO",
            "appropriation_ref": "Wis. Stat. s. 20.515",
            "summary": "Highlights outcomes-driven performance measurement and optimizing processes to leverage modernization initiatives, including Performance Architecture Phase 1.",
            "topics": ["IT Modernization", "AI & Automation"],
            "url": config["agencies"][4]["budget_pdf_url"],
            "data_origin": "seeded_sample",
        },
        {
            "id": "doa-437-2027-29",
            "agency_code": "DCF",
            "agency_num": "437",
            "agency_name": "Department of Children and Families",
            "title": "2027-29 DCF Biennial Budget Request (Child Support & Early Care)",
            "biennium": "2027-29",
            "date": "2026-11-13",
            "status": "Submitted to SBO",
            "appropriation_ref": "Wis. Stat. s. 20.437",
            "summary": "Biennial request targeting child support court order/payment performance, out-of-home care permanency, and early care & education access.",
            "topics": ["Citizen & Digital Services", "IT Modernization"],
            "url": config["agencies"][5]["budget_pdf_url"],
            "data_origin": "seeded_sample",
        },
        {
            "id": "doa-285-2027-29",
            "agency_code": "UW System",
            "agency_num": "285",
            "agency_name": "Universities of Wisconsin (UW System)",
            "title": "2027-29 Universities of Wisconsin Biennial Budget Request",
            "biennium": "2027-29",
            "date": "2026-09-15",
            "status": "Submitted to SBO",
            "appropriation_ref": "Wis. Stat. s. 20.285",
            "summary": "Tracks undergraduate degrees conferred, access, retention, and 6-year graduation rate performance measures alongside Chapter 20 fund summaries.",
            "topics": ["IT Modernization", "Citizen & Digital Services"],
            "url": config["agencies"][6]["budget_pdf_url"],
            "data_origin": "seeded_sample",
        },
        {
            "id": "doa-policy-2027-29",
            "agency_code": "DOA/DET",
            "agency_num": "505",
            "agency_name": "DOA State Budget Office (Statewide Policy)",
            "title": "2027-29 Major Budget Policies & November 20 Summary Report",
            "biennium": "2027-29",
            "date": "2026-11-20",
            "status": "Published",
            "appropriation_ref": "Wis. Stat. s. 16.423 / s. 16.43",
            "summary": "Statewide instructions requiring 0% growth and 5% reduction scenarios, standard ROI calculations for IT projects, mandatory DET impact review, and nearly $2.1B Budget Stabilization Fund note.",
            "topics": ["IT Modernization", "Procurement & Contracting", "Cybersecurity & Risk"],
            "url": sources["doa_agency_requests_summary_pdf"],
            "data_origin": "seeded_sample",
        },
    ]

    bills = [
        {
            "id": "bill-2025-ab1078",
            "bill_number": "2025 AB 1078",
            "title": "2025 Assembly Bill 1078 (Verified Real Proposal URL Format)",
            "agencies": ["Cross-Agency"],
            "topics": ["IT Modernization"],
            "date": "2026-12-18",
            "status": "Seeded Reference Format",
            "summary": "Demonstrates the verified /2025/proposals/reg/asm/bill/ab1078 URL structure scraped in v3.",
            "url": "https://docs.legis.wisconsin.gov/2025/proposals/reg/asm/bill/ab1078",
            "data_origin": "seeded_sample",
        },
        {
            "id": "bill-2025-sb45",
            "bill_number": "2025 SB 45",
            "title": "State Biennial Budget Act Reference (2025-27 Biennium)",
            "agencies": ["DOA/DET", "DHS", "DOT"],
            "topics": ["IT Modernization", "Procurement & Contracting"],
            "date": "2025-06-30",
            "status": "Reference / Enacted Session Context",
            "summary": "Seeded reference bill link for DOA contracting duties, DHS pilot grants, and DOT appropriations.",
            "url": "https://docs.legis.wisconsin.gov/document/proposaltext/2025/REG/SB45,1645,22",
            "data_origin": "seeded_sample",
        },
    ]

    committees = [
        {
            "id": "comm-2025-jfc",
            "committee_name": "Joint Committee on Finance (JFC)",
            "date": "2026-12-18",
            "status": "Verified Committee URL Format",
            "agencies": ["DOA/DET", "DHS", "DWD", "DOT", "ETF", "DCF", "UW System"],
            "topics": ["IT Modernization", "Cybersecurity & Risk", "Procurement & Contracting"],
            "summary": "Verified Joint Committee on Finance URL (/2025/committees/joint/2920) used by v3 committee matcher.",
            "url": "https://docs.legis.wisconsin.gov/2025/committees/joint/2920",
            "data_origin": "seeded_sample",
        }
    ]

    admin_rules = [
        {
            "id": "rule-chr-watch",
            "rule_code": "Clearinghouse Rules (CR) Watch",
            "title": "Wisconsin Administrative Code & Clearinghouse Rules Index",
            "agencies": ["DOA/DET", "DHS", "DWD", "DOT", "ETF", "DCF"],
            "topics": ["Citizen & Digital Services", "Cybersecurity & Risk", "AI & Automation"],
            "date": "2026-12-18",
            "status": "Live Feed Endpoint Configured",
            "summary": "Monitors pending permanent and emergency administrative rules under Wis. Stat. ch. 227.",
            "url": sources["legis_admin_rules_url"],
            "data_origin": "seeded_sample",
        }
    ]

    return {
        "budget_requests": budget_requests,
        "bills": bills,
        "committees": committees,
        "admin_rules": admin_rules,
    }


def run_tracker(
    config_path: Path,
    output_path: Path,
    seed_only: bool = False,
    parse_pdfs: bool = False,
    timeout: int = 20,
    allow_seed_fallback: bool = True,
) -> dict[str, Any]:
    config = load_config(config_path)
    now_iso = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()
    seeded = build_seeded_dataset(config)
    source_statuses: list[dict[str, Any]] = []

    if seed_only:
        data_sections = seeded
        run_mode = "seeded_only"
        source_statuses.append(
            {
                "source": "All Sources",
                "url": config["sources"]["doa_current_budget_page"],
                "strategy": "seed_only",
                "http_status": None,
                "raw_links_found": 0,
                "matched_count": sum(len(v) for v in seeded.values()),
                "sample_unmatched_hrefs": [],
                "mode": "seeded_only",
                "ok": True,
                "count": sum(len(v) for v in seeded.values()),
                "error": "Run with --seed-only; using clearly labeled seeded baseline data.",
            }
        )
    else:
        budget_items, doa_status = scrape_doa_budget_requests(
            config, timeout=timeout, parse_pdfs=parse_pdfs
        )
        bill_items, bill_status = scrape_legis_bills(config, timeout=timeout)
        comm_items, comm_status = scrape_legis_committees(config, timeout=timeout)
        rule_items, rule_status = scrape_admin_rules(config, timeout=timeout)
        source_statuses = [doa_status, bill_status, comm_status, rule_status]

        if allow_seed_fallback:
            data_sections = {
                "budget_requests": budget_items if budget_items else seeded["budget_requests"],
                "bills": bill_items if bill_items else seeded["bills"],
                "committees": comm_items if comm_items else seeded["committees"],
                "admin_rules": rule_items if rule_items else seeded["admin_rules"],
            }
            if not budget_items:
                doa_status["mode"] = "seeded_fallback"
            if not bill_items:
                bill_status["mode"] = "seeded_fallback"
            if not comm_items:
                comm_status["mode"] = "seeded_fallback"
            if not rule_items:
                rule_status["mode"] = "seeded_fallback"
        else:
            data_sections = {
                "budget_requests": budget_items,
                "bills": bill_items,
                "committees": comm_items,
                "admin_rules": rule_items,
            }

        any_live = any(s["mode"] == "live" and s["ok"] and s["count"] > 0 for s in source_statuses)
        any_seed = any(s["mode"] == "seeded_fallback" for s in source_statuses)
        run_mode = "live" if (any_live and not any_seed) else ("hybrid" if any_live else "seeded_fallback")

    payload: dict[str, Any] = {
        "metadata": {
            "project": config["project"],
            "version": config["version"],
            "biennium": config["biennium"],
            "legislative_sessions": config.get("legislative_sessions", ["2025"]),
            "primary_session": config.get("primary_session", "2025"),
            "generated_at_utc": now_iso,
            "run_mode": run_mode,
            "contains_seeded_data": any(
                item.get("data_origin") == "seeded_sample"
                for section in data_sections.values()
                for item in section
            ),
            "focus_agencies": [a["code"] for a in config["agencies"]],
            "topic_categories": list(config["keywords"].keys()),
            "counts": {k: len(v) for k, v in data_sections.items()},
            "sources_status": source_statuses,
        },
        **data_sections,
    }

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, ensure_ascii=False)
    return payload


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Wisconsin DOA Budget & Legislative Tracker v3 scraper")
    parser.add_argument("--config", type=Path, default=Path("config.json"))
    parser.add_argument("--output", type=Path, default=Path("data/data.json"))
    parser.add_argument("--seed-only", action="store_true")
    parser.add_argument("--parse-pdfs", action="store_true")
    parser.add_argument("--timeout", type=int, default=20)
    return parser.parse_args(argv)


def main() -> int:
    args = parse_args()
    allow_seed = os.environ.get("ALLOW_SEED_FALLBACK", "true").lower() in ("1", "true", "yes")
    payload = run_tracker(
        config_path=args.config,
        output_path=args.output,
        seed_only=args.seed_only,
        parse_pdfs=args.parse_pdfs,
        timeout=args.timeout,
        allow_seed_fallback=allow_seed,
    )
    meta = payload["metadata"]
    print(
        f"[OK] v{meta['version']} generated {args.output} | mode={meta['run_mode']} | "
        f"counts={meta['counts']} | seeded={meta['contains_seeded_data']}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
