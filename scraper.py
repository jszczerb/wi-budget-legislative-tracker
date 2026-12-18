#!/usr/bin/env python3
"""Wisconsin DOA Budget & Legislative Tracker - v1 Scraper & Aggregator.

Aggregates public Wisconsin State Budget Office (DOA/SBO) 2027-29 biennial budget
requests and Wisconsin Legislature bills, committee notices, calendars, and
administrative rules, filtering for focus agencies and IT modernization /
procurement keywords.

Outputs a normalized JSON payload consumed by the static GitHub Pages dashboard.
When live network access is unavailable (or --seed-only is passed), falls back to
clearly labeled seeded records built around verified public source URLs.
"""

from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import os
import re
import sys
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
    "WI-Budget-Legislative-Tracker/1.0 "
    "(Public-Data-Research; +https://github.com/example/wi-budget-legislative-tracker)"
)


def load_config(config_path: Path) -> dict[str, Any]:
    with config_path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def match_agencies(text: str, agencies: list[dict[str, Any]]) -> list[str]:
    """Return list of focus agency codes matched in text."""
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
    """Return list of topic categories matched by keyword list."""
    if not text:
        return []
    matched: list[str] = []
    for topic, words in keywords.items():
        for kw in words:
            pattern = rf"\b{re.escape(kw)}\b"
            if re.search(pattern, text, flags=re.IGNORECASE):
                matched.append(topic)
                break
    return sorted(set(matched))


def fetch_url(url: str, timeout: int = 20) -> tuple[bool, bytes | str, str]:
    """Fetch URL content safely. Returns (ok, body_bytes_or_empty, error_msg)."""
    if requests is None:
        return False, b"", "requests library not installed"
    try:
        resp = requests.get(
            url,
            headers={"User-Agent": USER_AGENT},
            timeout=timeout,
            allow_redirects=True,
        )
        resp.raise_for_status()
        return True, resp.content, ""
    except Exception as exc:  # noqa: BLE001
        return False, b"", str(exc)


def extract_pdf_snippet(pdf_bytes: bytes, max_pages: int = 5) -> str:
    """Extract concise text snippet from first few pages of a PDF."""
    if PdfReader is None:
        return ""
    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        chunks: list[str] = []
        for page in reader.pages[:max_pages]:
            txt = page.extract_text() or ""
            chunks.append(txt)
        return re.sub(r"\s+", " ", " ".join(chunks)).strip()[:2500]
    except Exception:  # noqa: BLE001
        return ""


def scrape_doa_budget_requests(
    config: dict[str, Any],
    timeout: int,
    parse_pdfs: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Scrape DOA SBO 2027-29 agency budget request links and optional PDF text."""
    sources = config["sources"]
    agencies = config["agencies"]
    keywords = config["keywords"]
    items: list[dict[str, Any]] = []
    status: dict[str, Any] = {
        "source": "DOA State Budget Office (2027-29)",
        "url": sources["doa_sbo_base"],
        "mode": "live",
        "ok": False,
        "count": 0,
        "error": "",
    }

    ok, raw, err = fetch_url(sources["doa_sbo_base"], timeout=timeout)
    discovered_links: dict[str, str] = {}
    if ok and BeautifulSoup is not None:
        soup = BeautifulSoup(raw, "html.parser")
        for a in soup.find_all("a", href=True):
            href = urljoin(sources["doa_sbo_base"], a["href"])
            if "2027-29" in href and href.lower().endswith(".pdf"):
                label = re.sub(r"\s+", " ", a.get_text(" ", strip=True)) or Path(href).name
                discovered_links[href] = label
        status["ok"] = True
    else:
        status["error"] = err or "BeautifulSoup unavailable"

    # Check each configured focus agency PDF directly if live
    for idx, agency in enumerate(agencies, start=1):
        pdf_url = agency["budget_pdf_url"]
        snippet = ""
        live_hit = pdf_url in discovered_links
        if parse_pdfs:
            pdf_ok, pdf_raw, _ = fetch_url(pdf_url, timeout=timeout)
            if pdf_ok:
                live_hit = True
                snippet = extract_pdf_snippet(pdf_raw, max_pages=4)
                status["ok"] = True

        if not live_hit and not ok:
            continue

        title = discovered_links.get(
            pdf_url, f"2027-29 {agency['code']} Biennial Budget Request"
        )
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
                "status": "Submitted to SBO",
                "appropriation_ref": f"Wis. Stat. s. 20.{agency['agency_num']}",
                "summary": snippet[:320] if snippet else f"Official DOA State Budget Office 2027-29 biennial budget submission for {agency['name']}.",
                "topics": topics or ["IT Modernization"],
                "url": pdf_url,
                "data_origin": "live",
            }
        )

    status["count"] = len(items)
    return items, status


def scrape_legis_page_links(
    url: str,
    item_type: str,
    config: dict[str, Any],
    timeout: int,
    max_items: int = 40,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Scrape structured links from docs.legis.wisconsin.gov listing pages."""
    agencies = config["agencies"]
    keywords = config["keywords"]
    items: list[dict[str, Any]] = []
    status: dict[str, Any] = {
        "source": f"WI Legislature - {item_type}",
        "url": url,
        "mode": "live",
        "ok": False,
        "count": 0,
        "error": "",
    }

    ok, raw, err = fetch_url(url, timeout=timeout)
    if not ok or BeautifulSoup is None:
        status["error"] = err or "BeautifulSoup unavailable"
        return items, status

    soup = BeautifulSoup(raw, "html.parser")
    seen_urls: set[str] = set()
    for a in soup.find_all("a", href=True):
        text = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
        if len(text) < 6:
            continue
        href = urljoin(url, a["href"])
        if href in seen_urls or not href.startswith(config["sources"]["legis_docs_base"]):
            continue
        matched_ag = match_agencies(text, agencies)
        matched_tp = match_topics(text, keywords)
        if not matched_ag and not matched_tp:
            continue
        seen_urls.add(href)
        items.append(
            {
                "id": f"legis-{item_type.lower().replace(' ', '-')}-{len(items) + 1}",
                "title": text[:200],
                "item_type": item_type,
                "agencies": matched_ag or ["Cross-Agency"],
                "topics": matched_tp or ["Procurement & Contracting"],
                "date": dt.date.today().isoformat(),
                "status": "Active / Posted",
                "summary": f"Matched from {url} based on focus agency or IT/procurement keyword rules.",
                "url": href,
                "data_origin": "live",
            }
        )
        if len(items) >= max_items:
            break

    status["ok"] = True
    status["count"] = len(items)
    return items, status


def build_seeded_dataset(config: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Return clearly labeled seeded dataset referencing verified public WI URLs.

    Budget request URLs and policy notes reflect verified public 2027-29 DOA SBO
    documents; legislative bill/committee/rule entries illustrate the normalized
    schema when live scraping is blocked or run offline.
    """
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
            "summary": "Covers enterprise security program roadmap, agency compliance monitoring, centralized baseline security profile for state-owned endpoints, and DOA IT rate-setting. Policy guidance excludes speculative STAR project changes from base agency requests.",
            "topics": ["IT Modernization", "Cybersecurity & Risk"],
            "url": sources["doa_sbo_base"] + "2027-29%20505%20DOA%20Budget%20Request.pdf",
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
            "summary": "Biennial request addressing Medicaid intensity/caseload adjustments, FoodShare Employment and Training (FSET), and state health center program operations. IT investments require ROI documentation and DET impact review.",
            "topics": ["Citizen & Digital Services", "IT Modernization"],
            "url": sources["doa_sbo_base"] + "2027-29%20435%20DHS%20Budget%20Request.pdf",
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
            "summary": "Formal 2027-29 agency budget submittal for workforce programs and operations under DOA zero-growth / 5%-reduction scenario instructions. Monitor decision items for Unemployment Insurance (UI) modernization and contact center support.",
            "topics": ["IT Modernization", "Citizen & Digital Services"],
            "url": sources["doa_sbo_base"] + "2027-29%20445%20DWD%20Budget%20Request.pdf",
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
            "summary": "Second portion of WisDOT's 2027-29 biennial budget request transmitted to DOA State Budget Office. Track for DMV digital service delivery, SEG-funded operations, and systems modernization line items.",
            "topics": ["Citizen & Digital Services", "Procurement & Contracting"],
            "url": sources["doa_sbo_base"] + "2027-29%20395%20DOT%20Budget%20Request.pdf",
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
            "summary": "Highlights outcomes-driven performance measurement and optimizing processes to leverage modernization initiatives, including Performance Architecture Phase 1 capabilities and insurance program sustainability.",
            "topics": ["IT Modernization", "AI & Automation"],
            "url": sources["doa_sbo_base"] + "2027-29%20515%20ETF%20Budget%20Request.pdf",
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
            "summary": "Biennial request targeting child support court order/payment performance, out-of-home care permanency outcomes, and early care & education access. Monitor case management and data-sharing platform investments.",
            "topics": ["Citizen & Digital Services", "IT Modernization"],
            "url": sources["doa_sbo_base"] + "2027-29%20437%20DCF%20Budget%20Request.pdf",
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
            "summary": "Tracks undergraduate degrees conferred, access, retention, and 6-year graduation rate performance measures alongside Chapter 20 fund summaries. Relevant for campus IT, student experience, and analytics modernization.",
            "topics": ["IT Modernization", "Citizen & Digital Services"],
            "url": sources["doa_sbo_base"] + "2027-29%20285%20UWS%20Budget%20Request.pdf",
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
            "summary": "Statewide budget instructions requiring 0% growth and 5% reduction scenarios, standard ROI calculations for IT projects, mandatory DET operational impact review, and nearly $2.1B Budget Stabilization Fund balance note.",
            "topics": ["IT Modernization", "Procurement & Contracting", "Cybersecurity & Risk"],
            "url": sources["doa_agency_requests_summary_pdf"],
            "data_origin": "seeded_sample",
        },
    ]

    bills = [
        {
            "id": "bill-2025-sb45",
            "bill_number": "2025 SB 45",
            "title": "State Biennial Budget Act Reference (2025-27 Biennium Appropriations & IT Provisions)",
            "agencies": ["DOA/DET", "DHS", "DOT"],
            "topics": ["IT Modernization", "Procurement & Contracting", "Citizen & Digital Services"],
            "date": "2025-06-30",
            "status": "Reference / Enacted Session Context",
            "summary": "Seeded reference bill link for tracking DOA contracting duties, DHS pilot grants, DOT appropriations, and statutory emergency rule sunset dates through July 1, 2027.",
            "url": "https://docs.legis.wisconsin.gov/document/proposaltext/2025/REG/SB45,1645,22",
            "data_origin": "seeded_sample",
        },
        {
            "id": "bill-2025-ab860",
            "bill_number": "2025 AB 860",
            "title": "DOA Contracting for Written Resource Guides (s. 20.505(1)(a) Appropriation)",
            "agencies": ["DOA/DET"],
            "topics": ["Procurement & Contracting"],
            "date": "2026-01-16",
            "status": "Introduced (Sample Tracking Item)",
            "summary": "Illustrative legislative item showing how DOA procurement and contracting authority ($200,000 FY25-26 increase under s. 20.505(1)(a)) is parsed and tagged for vendor monitoring.",
            "url": "https://docs.legis.wisconsin.gov/document/proposaltext/2025/REG/AB860",
            "data_origin": "seeded_sample",
        },
        {
            "id": "bill-2025-ab1153",
            "bill_number": "2025 AB 1153",
            "title": "2025 Assembly Proposal Tracking Entry (Sample)",
            "agencies": ["Cross-Agency"],
            "topics": ["IT Modernization"],
            "date": "2026-03-13",
            "status": "Introduced (Sample Tracking Item)",
            "summary": "Placeholder schema record pointing to live docs.legis.wisconsin.gov proposal structure; replaced automatically with keyword-matched proposals when live scraping runs in GitHub Actions.",
            "url": "https://docs.legis.wisconsin.gov/2025/related/proposals/ab1153/_9",
            "data_origin": "seeded_sample",
        },
    ]

    committees = [
        {
            "id": "comm-assembly-cal",
            "committee_name": "Wisconsin State Assembly Floor & Rules Calendar",
            "date": "2026-01-13",
            "status": "Live Feed Endpoint Configured",
            "agencies": ["DOA/DET", "DHS", "DWD", "DOT", "ETF", "DCF", "UW System"],
            "topics": ["Procurement & Contracting", "IT Modernization"],
            "summary": "Representative link to the public Assembly calendar feed structure (/2025/related/calendars/assembly/). Automated workflow scans new calendar postings for focus-agency bills.",
            "url": "https://docs.legis.wisconsin.gov/2025/related/calendars/assembly/assembly_calendar_26_01_13",
            "data_origin": "seeded_sample",
        },
        {
            "id": "comm-jfc-sample",
            "committee_name": "Joint Committee on Finance (JFC) - 2027-29 Budget Cycle Watch",
            "date": "2026-12-18",
            "status": "Monitoring Configured",
            "agencies": ["DOA/DET", "DHS", "DWD", "DOT", "ETF", "DCF", "UW System"],
            "topics": ["IT Modernization", "Cybersecurity & Risk", "Procurement & Contracting"],
            "summary": "Monitors Joint Committee on Finance notices, s. 13.10 requests, and executive budget deliberations following the DOA November 20 agency request summary.",
            "url": "https://docs.legis.wisconsin.gov/2025/committees",
            "data_origin": "seeded_sample",
        },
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
            "summary": "Monitors pending permanent and emergency administrative rules under Wis. Stat. ch. 227 for compliance, data reporting, digital licensing, or vendor requirements affecting focus agencies.",
            "url": "https://docs.legis.wisconsin.gov/code/chr/all",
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
    source_statuses: list[dict[str, Any]] = []
    seeded = build_seeded_dataset(config)

    if seed_only:
        data_sections = seeded
        run_mode = "seeded_only"
        source_statuses.append(
            {
                "source": "All Sources",
                "url": config["sources"]["doa_sbo_base"],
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
        bill_items, bill_status = scrape_legis_page_links(
            config["sources"]["legis_proposals_url"], "Bills", config, timeout=timeout
        )
        comm_items, comm_status = scrape_legis_page_links(
            config["sources"]["legis_committees_url"], "Committees", config, timeout=timeout
        )
        rule_items, rule_status = scrape_legis_page_links(
            config["sources"]["legis_admin_rules_url"], "Admin Rules", config, timeout=timeout
        )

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
            "legislative_session": config["legislative_session"],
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
    parser = argparse.ArgumentParser(
        description="Wisconsin DOA Budget & Legislative Tracker v1 scraper"
    )
    parser.add_argument("--config", type=Path, default=Path("config.json"))
    parser.add_argument("--output", type=Path, default=Path("data/data.json"))
    parser.add_argument(
        "--seed-only",
        action="store_true",
        help="Skip HTTP requests and generate clearly labeled seeded baseline JSON.",
    )
    parser.add_argument(
        "--parse-pdfs",
        action="store_true",
        help="Download and parse text snippets from the first pages of DOA budget PDFs.",
    )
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
        f"[OK] Generated {args.output} | mode={meta['run_mode']} | "
        f"counts={meta['counts']} | seeded={meta['contains_seeded_data']}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
