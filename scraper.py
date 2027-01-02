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
import csv
import datetime as dt
import io
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
import zipfile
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



def _log(msg: str) -> None:
    print(f"[{dt.datetime.now(dt.timezone.utc).strftime('%H:%M:%S')}Z] {msg}", flush=True)


def _sub_net_kwargs(config: dict[str, Any]) -> dict[str, Any]:
    """Shorter timeout & fewer retries for per-item sub-requests (bill lookups / leg profiles)."""
    net = config.get("network", {})
    return {
        "timeout": int(net.get("subrequest_timeout", 8)),
        "max_retries": int(net.get("subrequest_max_retries", 1)),
        "backoff_base_sec": 0.5,
        "legis_delay_sec": float(net.get("officials_profile_delay_sec", 0.4)),
    }


def _collect_html_diagnostics(html_bytes: bytes, base_url: str) -> tuple[int, list[dict[str, str]], str]:
    """Return (raw_anchor_count, sample_unmatched_hrefs[:5], diag_hint) for 0-match debugging."""
    if BeautifulSoup is None or not html_bytes:
        return 0, [], ""
    soup = BeautifulSoup(html_bytes, "html.parser")
    anchors = soup.find_all("a", href=True)
    samples: list[dict[str, str]] = []
    seen: set[str] = set()
    for a in anchors:
        raw_href = (a.get("href") or "").strip()
        if not raw_href or raw_href.startswith("#") or raw_href.lower().startswith("javascript:"):
            continue
        full = urljoin(base_url, raw_href)
        if full in seen:
            continue
        seen.add(full)
        txt = re.sub(r"\s+", " ", a.get_text(" ", strip=True))[:60]
        samples.append({"href": full[:140], "text": txt})
        if len(samples) >= 5:
            break
    hints: list[str] = []
    forms = [urljoin(base_url, (f.get("action") or "").strip()) for f in soup.find_all("form") if f.get("action")][:2]
    if forms:
        hints.append("forms=" + ",".join(u[:100] for u in forms))
    scripts = [urljoin(base_url, (s.get("src") or "").strip()) for s in soup.find_all("script", src=True)][:2]
    if scripts:
        hints.append("scripts=" + ",".join(u[:100] for u in scripts))
    return len(anchors), samples, "; ".join(hints)


def _discover_vendornet_bid_links(html_bytes: bytes, base_url: str) -> list[str]:
    """Dynamically discover public bid/solicitation links from VendorNet homepage."""
    if BeautifulSoup is None or not html_bytes:
        return []
    soup = BeautifulSoup(html_bytes, "html.parser")
    found: list[str] = []
    seen: set[str] = set()
    pat = re.compile(r"\b(bid|bids|solicit|solicitation|rfp|rfi|rfb)\b", re.IGNORECASE)
    for a in soup.find_all("a", href=True):
        href_raw = (a.get("href") or "").strip()
        txt = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
        if not href_raw or href_raw.startswith("#") or href_raw.lower().startswith("javascript:"):
            continue
        if pat.search(href_raw) or pat.search(txt):
            full = urljoin(base_url, href_raw)
            if full.rstrip("/") == base_url.rstrip("/") or full in seen:
                continue
            if "vendornet" not in full.lower():
                continue
            seen.add(full)
            found.append(full)
            if len(found) >= 3:
                break
    return found


def _extract_jsonld_items(html_bytes: bytes) -> list[dict[str, Any]]:
    """Extract JSON-LD Event/Notice dicts if embedded in <script type='application/ld+json'>."""
    if BeautifulSoup is None or not html_bytes:
        return []
    soup = BeautifulSoup(html_bytes, "html.parser")
    out: list[dict[str, Any]] = []
    for s in soup.find_all("script", attrs={"type": re.compile("ld\+json", re.IGNORECASE)}):
        try:
            payload = json.loads(s.string or s.get_text() or "")
        except Exception:
            continue
        objs = payload if isinstance(payload, list) else [payload]
        for obj in objs:
            if isinstance(obj, dict):
                out.append(obj)
                if isinstance(obj.get("@graph"), list):
                    out.extend(g for g in obj["@graph"] if isinstance(g, dict))
    return out


_INVALID_OFFICIAL_NAMES = {
    "details", "more", "view", "view details", "profile", "view profile",
    "bio", "biography", "contact", "contact info", "info", "information",
    "learn more", "read more", "click here", "website", "email", "office",
    "home", "member", "legislator", "senator", "representative", "back",
    "map", "district", "district map", "news", "staff", "committees",
}


def _fetch_rendered_html(
    url: str,
    wait_ms: int = 4000,
    timeout_ms: int = 20000,
    click_search: bool = False,
    wait_selector: str | None = None,
) -> tuple[bool, int | None, bytes, list[str], str]:
    """Render a JS/SPA page via headless Playwright Chromium and capture XHR/JSON URLs.

    Gracefully returns (False, None, b"", [], "playwright_not_installed") if Playwright is unavailable.
    """
    try:
        from playwright.sync_api import sync_playwright  # type: ignore
    except Exception:
        return False, None, b"", [], "playwright_not_installed"

    xhr_urls: list[str] = []
    status_code: int | None = None
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(
                user_agent="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
            )
            page = context.new_page()

            def _on_resp(resp: Any) -> None:
                try:
                    ct = (resp.headers.get("content-type") or "").lower()
                    u = str(resp.url or "")
                    if ("json" in ct or "api/" in u.lower() or "odata" in u.lower() or "search" in u.lower()) and len(xhr_urls) < 8:
                        if u not in xhr_urls and not u.endswith((".js", ".css", ".png", ".jpg", ".svg")):
                            xhr_urls.append(u[:140])
                except Exception:
                    pass

            page.on("response", _on_resp)
            resp = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            if resp is not None:
                status_code = resp.status
            if wait_selector:
                try:
                    page.wait_for_selector(wait_selector, timeout=min(10000, timeout_ms))
                except Exception:
                    pass
            page.wait_for_timeout(wait_ms)
            if click_search:
                for sel in ("button:has-text('Search')", "input[type='submit'][value*='Search' i]", "button[type='submit']"):
                    try:
                        loc = page.locator(sel).first
                        if loc.count() > 0:
                            loc.click(timeout=2500)
                            page.wait_for_timeout(2500)
                            break
                    except Exception:
                        pass
            html_str = page.content()
            browser.close()
        return True, status_code, html_str.encode("utf-8", errors="replace"), xhr_urls, ""
    except Exception as exc:
        return False, status_code, b"", xhr_urls, f"playwright_err: {exc}"


_PLACEHOLDER_OFFICIAL_NAME_RE = re.compile(
    r"^(?:Assembly|Senate)\s+(?:Member(?:\s+#\d+)?|Legislator(?:\s+#\d+)?|District\s+\d+(?:\s+\(name pending\))?)$",
    re.IGNORECASE,
)


def is_valid_official_name(name: str) -> bool:
    """Return True only if name looks like a real person/office name, not boilerplate or placeholder text."""
    s = re.sub(r"\s+", " ", str(name or "")).strip()
    if len(s) < 3:
        return False
    low = s.lower().strip(" :;-|•▸►→↗")
    if low in _INVALID_OFFICIAL_NAMES:
        return False
    if _PLACEHOLDER_OFFICIAL_NAME_RE.match(s) or "member #" in low:
        return False
    if low.startswith("details ") or low.startswith("view ") or low.startswith("click "):
        return False
    if not re.search(r"[a-zA-Z]{2,}", s):
        return False
    if "@" in s or "http://" in low or "https://" in low:
        return False
    return True


def normalize_party(text: str) -> str:
    """Normalize Wisconsin party labels to 'R', 'D', or 'I' (handles parens, badges, dashes, classes)."""
    s = str(text or "")
    if re.search(r"\(\s*R\s*\)|\bRepublican\b|\bGOP\b|\bRep\.?(?:\s*[-–:])|\bR\s*[-–]\s*[A-Za-z]|\bparty[-_]r\b|\brepublican\b", s, re.IGNORECASE):
        return "R"
    if re.search(r"\(\s*D\s*\)|\bDemocrat(?:ic)?\b|\bDem\.?(?:\s*[-–:])|\bD\s*[-–]\s*[A-Za-z]|\bparty[-_]d\b|\bdemocrat\b", s, re.IGNORECASE):
        return "D"
    if re.search(r"\(\s*I\s*\)|\bIndependent\b|\bInd\.?(?:\s*[-–:])|\bI\s*[-–]\s*[A-Za-z]|\bparty[-_]i\b", s, re.IGNORECASE):
        return "I"
    return ""


def is_officials_cache_fresh(cache_data: dict[str, Any], max_age_days: int = 7) -> bool:
    """Return True if cached officials exist, are <max_age_days old, AND contain valid names & parties."""
    rows = cache_data.get("officials") or []
    if len(rows) < 10:
        return False
    leg_rows = [r for r in rows if str(r.get("official_type") or "").lower() == "legislator" or str(r.get("chamber") or "") in ("Senate", "Assembly")]
    if leg_rows:
        # Auto-invalidate if ANY legislator row has boilerplate name like "Details"
        if any(not is_valid_official_name(r.get("name", "")) for r in leg_rows):
            return False
        # Auto-invalidate if >40% of legislators are missing party
        missing_party = sum(1 for r in leg_rows if not str(r.get("party") or "").strip())
        if (missing_party / len(leg_rows)) > 0.40:
            return False
    meta = cache_data.get("metadata") or {}
    ts = meta.get("officials_refreshed_at_utc") or meta.get("generated_at_utc")
    if not ts:
        return False
    try:
        ref_dt = dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if ref_dt.tzinfo is None:
            ref_dt = ref_dt.replace(tzinfo=dt.timezone.utc)
        age = (dt.datetime.now(dt.timezone.utc) - ref_dt).total_seconds() / 86400.0
        return age < max_age_days
    except Exception:
        return False


def _net_kwargs(config: dict[str, Any], timeout_override: int | None = None) -> dict[str, Any]:
    net = config.get("network", {})
    return {
        "timeout": timeout_override or int(net.get("default_timeout", 20)),
        "max_retries": int(net.get("max_retries", 3)),
        "backoff_base_sec": float(net.get("backoff_base_sec", 1.5)),
        "legis_delay_sec": float(net.get("legis_request_delay_sec", 1.0)),
    }


def _strip_zw(text: str) -> str:
    """Strip SharePoint zero-width characters and collapse whitespace."""
    return re.sub(r"\s+", " ", re.sub(r"[\u200b\u200c\u200d\ufeff]", "", str(text or ""))).strip()


def _infer_agency_code_from_pdf_url(pdf_url: str, agency_num: str, focus_by_num: dict[str, dict[str, Any]]) -> str:
    """Infer short acronym/code from DOA budget PDF filename (e.g. '2027-29%20370%20DNR%20Budget%20Request.pdf' -> 'DNR')."""
    if agency_num in focus_by_num:
        return str(focus_by_num[agency_num]["code"])
    from urllib.parse import unquote
    fname = unquote(Path(pdf_url.split("?")[0]).name)
    m = re.search(r"\b" + re.escape(agency_num) + r"[\s_-]+([A-Za-z][A-Za-z0-9-]{1,12})[\s_-]+(?:Agency|Budget|Request)", fname, re.IGNORECASE)
    if m:
        raw_code = m.group(1).upper()
        if raw_code not in ("AGENCY", "BUDGET", "REQUEST", "UPLOADED"):
            return raw_code
    return f"AGY-{agency_num}" if agency_num else "WI"


def _parse_agency_budget_label(raw_text: str, pdf_url: str) -> tuple[str, str]:
    """Parse '115 - Agriculture, Trade and Consumer Protection, Department of*' -> ('115', 'Department of Agriculture...')."""
    from urllib.parse import unquote
    txt = _strip_zw(raw_text).rstrip("*").strip()
    m = re.match(r"^(\d{3})\s*[-–:]\s*(.+)$", txt)
    if m:
        return m.group(1), m.group(2).strip().rstrip("*").strip()
    fname = unquote(Path(pdf_url.split("?")[0]).name)
    m2 = re.search(r"\b(\d{3})[\s_-]+([A-Za-z][A-Za-z0-9-\s]{1,40}?)\s*(?:Agency|Budget)\s*Request", fname, re.IGNORECASE)
    if m2:
        return m2.group(1), m2.group(2).strip(" _-")
    return "", txt or Path(unquote(pdf_url.split("?")[0])).stem


def _classify_budget_stage(url: str, text: str = "", default_stage: str = "agency_request") -> str:
    """Classify a DOA budget document into one of 3 canonical stages: agency_request, governors_budget, enacted."""
    blob = _strip_zw(f"{url} {text}").lower()
    if any(k in blob for k in ("enacted budget", "veto message", "/related/acts/", "signed into law", "enacted-budget", "enacted_budget")):
        return "enacted"
    # Pre-executive planning letters/summaries belong to the Agency Requests stage
    if any(k in blob for k in ("letter to agencies", "major budget policies", "agency budget requests", "agency-requests", "agency%20budget%20requests")):
        return "agency_request"
    if any(k in blob for k in ("executive budget", "budget in brief", "budget message", "governor's budget", "governors budget", "executive-budget", "executive_budget")):
        return "governors_budget"
    return default_stage


def scrape_doa_budget_requests(config: dict[str, Any], parse_pdfs: bool = False) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Fetch ALL Wisconsin state agency biennial budget PDFs + statewide policy docs (tagging is_focus_agency)."""
    sources, agencies, keywords = config["sources"], config["agencies"], config["keywords"]
    biennium = str(config.get("biennium") or "2027-29").strip()
    landing_url = sources["doa_current_budget_page"]
    kw = _net_kwargs(config)
    status = make_status(f"DOA State Budget Office ({biennium}) - All Agencies", landing_url, "html_index_follow+all_agencies_pdf")
    samples: list[dict[str, str]] = []
    focus_by_num = {str(a.get("agency_num")): a for a in agencies if a.get("agency_num")}
    ignore_hosts_tokens = ("casinos in wisconsin", "casino%20location", "statecapitolpolice.wi.gov", "dpm.wi.gov")
    # Identify prior biennium token so stray old links (e.g. 2025-27 icon link on 2027-29 page) are excluded
    other_bienniums = []
    m_bi = re.match(r"^(\d{4})-(\d{2})$", biennium)
    if m_bi:
        y0 = int(m_bi.group(1))
        other_bienniums = [f"{y0 - 2}-{str(y0)[-2:]}", f"{y0 - 4}-{str(y0 - 2)[-2:]}"]

    statewide_pdfs: dict[str, str] = {}
    agency_pdfs: dict[str, str] = {}
    subpage_urls: list[str] = []

    ok, code, raw, err = fetch_url(landing_url, **kw)
    status["http_status"] = code
    if not ok:
        status["error"] = err
    elif BeautifulSoup is not None:
        status["ok"] = True
        soup = BeautifulSoup(raw, "html.parser")
        all_links = soup.find_all("a", href=True)
        status["raw_links_found"] = len(all_links)
        for a in all_links:
            href = urljoin(landing_url, a["href"]).strip()
            txt = _strip_zw(a.get_text(" ", strip=True))
            low = (href + " " + txt).lower()
            if any(tok in low for tok in ignore_hosts_tokens):
                continue
            if biennium in low and href.lower().split("?")[0].endswith(".pdf"):
                statewide_pdfs[href] = txt or Path(href).name
            elif (
                any(k in (txt.lower() + " " + href.lower()) for k in (
                    "agency budget requests", "biennial-budget-agency-requests",
                    "executive budget", "executive-budget",
                    "enacted budget", "enacted-budget", "budget in brief",
                ))
                and biennium in low
                and "doa.wi.gov" in href.lower()
                and "allitems.aspx" not in href.lower()
                and not href.lower().split("?")[0].endswith(".pdf")
            ):
                if href not in subpage_urls:
                    subpage_urls.append(href)
            else:
                record_unmatched(samples, href, txt)

        for sub_url in subpage_urls[:3]:
            sub_ok, _, sub_raw, _ = fetch_url(sub_url, **kw)
            if not sub_ok or not sub_raw:
                continue
            sub_soup = BeautifulSoup(sub_raw, "html.parser")
            sub_links = sub_soup.find_all("a", href=True)
            status["raw_links_found"] += len(sub_links)
            for a in sub_links:
                href = urljoin(sub_url, a["href"]).strip()
                txt = _strip_zw(a.get_text(" ", strip=True))
                low = href.lower()
                if not low.split("?")[0].endswith(".pdf"):
                    continue
                if any(tok in low for tok in ignore_hosts_tokens):
                    continue
                if any(ob in low for ob in other_bienniums) and biennium not in low:
                    continue
                # Skip empty anchor duplicates if URL already captured with label
                if href in agency_pdfs and not txt:
                    continue
                if href not in agency_pdfs or (not agency_pdfs[href] and txt):
                    agency_pdfs[href] = txt

    items: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    unique_agency_nums: set[str] = set()
    focus_count = 0

    # 1. Include ALL discovered agency budget request PDFs (never drop non-DOA or non-focus agencies)
    for pdf_url, raw_label in sorted(agency_pdfs.items(), key=lambda kv: _parse_agency_budget_label(kv[1], kv[0])[0] or "999"):
        if pdf_url in seen_urls:
            continue
        seen_urls.add(pdf_url)
        agency_num, agency_name = _parse_agency_budget_label(raw_label, pdf_url)
        agency_code = _infer_agency_code_from_pdf_url(pdf_url, agency_num, focus_by_num)
        is_focus = agency_num in focus_by_num
        if is_focus:
            focus_count += 1
            focus_ag = focus_by_num[agency_num]
            agency_display = str(focus_ag.get("name") or agency_name)
        else:
            agency_display = agency_name or agency_code
        if agency_num:
            unique_agency_nums.add(agency_num)
        snippet = ""
        if parse_pdfs and is_focus:
            pdf_ok, _, pdf_raw, _ = fetch_url(pdf_url, method="GET", **kw)
            if pdf_ok and pdf_raw:
                snippet = extract_pdf_snippet(pdf_raw, max_pages=3)
        title = f"{biennium} {agency_num + ' - ' if agency_num else ''}{agency_display} Budget Request"
        combined = f"{agency_display} {agency_code} {raw_label} {snippet}"
        items.append({
            "id": f"doa-{agency_num or abs(hash(pdf_url)) % 100000}-{biennium}",
            "doc_type": "agency_request",
            "budget_stage": _classify_budget_stage(pdf_url, raw_label, default_stage="agency_request"),
            "agency_code": agency_code,
            "agency_num": agency_num,
            "agency_name": agency_display,
            "agencies": [agency_code],
            "is_focus_agency": is_focus,
            "title": title,
            "biennium": biennium,
            "date": "2026-09-15" if biennium == "2027-29" else dt.date.today().isoformat(),
            "status": "Published",
            "appropriation_ref": f"Wis. Stat. s. 20.{agency_num}" if agency_num else "",
            "summary": snippet[:340] if snippet else f"Official DOA {biennium} biennial budget request PDF for {agency_display}.",
            "topics": match_topics(combined, keywords) or (["IT Modernization"] if is_focus else ["State Budget"]),
            "url": pdf_url,
            "data_origin": "live",
        })

    # 2. Include statewide policy / overview PDFs discovered on CurrentBiennialBudget.aspx
    for pdf_url, raw_label in statewide_pdfs.items():
        if pdf_url in seen_urls:
            continue
        seen_urls.add(pdf_url)
        clean_title = _strip_zw(raw_label) or Path(pdf_url).name
        if biennium not in clean_title:
            clean_title = f"{biennium} {clean_title}"
        date_val = "2026-11-20" if "revenue estimates" in clean_title.lower() else ("2026-07-10" if "letter" in clean_title.lower() else "2026-09-15")
        items.append({
            "id": f"doa-statewide-{len(items) + 1}-{biennium}",
            "doc_type": "statewide_policy",
            "budget_stage": _classify_budget_stage(pdf_url, clean_title, default_stage="agency_request"),
            "agency_code": "STATEWIDE",
            "agency_num": "505",
            "agency_name": "Statewide / DOA State Budget Office",
            "agencies": ["DOA/DET", "Statewide"],
            "is_focus_agency": True,
            "title": clean_title,
            "biennium": biennium,
            "date": date_val,
            "status": "Published",
            "appropriation_ref": "Wis. Stat. s. 16.423 / s. 16.43",
            "summary": f"Official {biennium} statewide budget document published by the Wisconsin DOA State Budget Office.",
            "topics": ["State Budget", "Procurement & Contracting"],
            "url": pdf_url,
            "data_origin": "live",
        })

    # Ensure summary PDF is included even if anchor text didn't match biennium filter
    summary_pdf = sources.get("doa_agency_requests_summary_pdf")
    if summary_pdf and summary_pdf not in seen_urls and (summary_pdf in statewide_pdfs or parse_pdfs):
        items.append({
            "id": f"doa-policy-{biennium}",
            "doc_type": "statewide_policy",
            "budget_stage": "agency_request",
            "agency_code": "STATEWIDE",
            "agency_num": "505",
            "agency_name": "Statewide / DOA State Budget Office",
            "agencies": ["DOA/DET", "Statewide"],
            "is_focus_agency": True,
            "title": f"{biennium} Agency Budget Requests & Revenue Estimates",
            "biennium": biennium,
            "date": "2026-11-20",
            "status": "Published",
            "appropriation_ref": "Wis. Stat. s. 16.423 / s. 16.43",
            "summary": f"Statewide {biennium} budget request summary and revenue estimates published by DOA State Budget Office.",
            "topics": ["State Budget", "IT Modernization", "Procurement & Contracting"],
            "url": summary_pdf,
            "data_origin": "live",
        })

    status["agency_count"] = len(unique_agency_nums)
    status["focus_agency_count"] = focus_count
    status["statewide_doc_count"] = sum(1 for x in items if x.get("doc_type") == "statewide_policy")
    status["stage_counts"] = {
        "agency_request": sum(1 for x in items if x.get("budget_stage") == "agency_request"),
        "governors_budget": sum(1 for x in items if x.get("budget_stage") == "governors_budget"),
        "enacted": sum(1 for x in items if x.get("budget_stage") == "enacted"),
    }
    status["matched_count"] = status["count"] = len(items)
    if items:
        status["ok"] = True
    finalize_samples(status, samples)
    _log(f"  [budget_docs] {biennium}: {len(items)} docs across {len(unique_agency_nums)} agencies ({focus_count} focus, {status['statewide_doc_count']} statewide)")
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
    """v5 HTML-first: fetches /code/chr/all directly (45s timeout); RSS only used if HTML fails/empty."""
    sources, agencies, keywords = config["sources"], config["agencies"], config["keywords"]
    feed_url = sources.get("legis_admin_rules_feed", "https://docs.legis.wisconsin.gov/feed/code/chr/all")
    page_url = sources["legis_admin_rules_url"]
    net = config.get("network", {})
    html_timeout = int(net.get("admin_rules_html_timeout", 45))
    html_first = bool(net.get("admin_rules_html_first", True))
    status = make_status("WI Legislature - Admin Rules", page_url, "html_first_45s+rss_fallback" if html_first else "rss_first+html_45s")
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    errors: list[str] = []
    samples: list[dict[str, str]] = []

    def _scan_html() -> None:
        if BeautifulSoup is None:
            return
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

    def _scan_rss() -> None:
        ok, code, raw, err = fetch_url(feed_url, **_net_kwargs(config))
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

    if html_first:
        _scan_html()
        if not items:
            _scan_rss()
    else:
        _scan_rss()
        if not items:
            _scan_html()

    status["matched_count"] = status["count"] = len(items)
    status["error"] = "; ".join(errors[:3])
    finalize_samples(status, samples)
    return items, status


def parse_legis_today_html(raw: bytes | str, base_url: str, agencies: list[dict[str, Any]], keywords: list[str]) -> list[dict[str, Any]]:
    """Parse real structured committee hearings/sessions from https://legis.wisconsin.gov/today (zero nav chrome)."""
    if BeautifulSoup is None or not raw:
        return []
    soup = BeautifulSoup(raw, "html.parser")
    page_text = soup.get_text(" ", strip=True)
    page_date = _extract_iso_date_str(page_text) or dt.date.today().isoformat()
    items: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    for h4 in soup.find_all("h4"):
        comm_a = h4.find("a", href=True)
        comm_name = re.sub(r"\s+", " ", h4.get_text(" ", strip=True)).strip()
        if not comm_name or len(comm_name) < 5:
            continue
        # Only real committee/chamber entries followed by a row-fluid schedule block
        row_div = h4.find_next_sibling("div")
        if row_div is None or "row-fluid" not in (row_div.get("class") or []):
            continue
        spans = row_div.find_all("div", class_="span6")
        meta_div = spans[0] if len(spans) >= 1 else row_div
        items_div = spans[1] if len(spans) >= 2 else None

        ev_link_el = meta_div.find("a", href=True)
        ev_url = urljoin(base_url, ev_link_el["href"]) if ev_link_el else (urljoin(base_url, comm_a["href"]) if comm_a else base_url)
        if ev_url in seen_urls:
            continue
        seen_urls.add(ev_url)

        meta_txt = re.sub(r"\s+", " ", meta_div.get_text(" ", strip=True)).strip()
        ev_type = re.sub(r"\s+", " ", ev_link_el.get_text(" ", strip=True)).strip() if ev_link_el else "Committee Hearing"
        is_revised = bool(re.search(r"\brevised\b", meta_txt, re.I))
        italics = [re.sub(r"\s+", " ", it.get_text(" ", strip=True)).strip() for it in meta_div.find_all("i")]
        ev_time = next((x for x in italics if re.search(r"\d{1,2}:\d{2}\s*(?:AM|PM)", x, re.I)), "")
        ev_room = next((x for x in italics if x != ev_time), "")

        agenda_txt = re.sub(r"\s+", " ", items_div.get_text(" ", strip=True)).strip() if items_div else ""
        blob = f"{comm_name} {meta_txt} {agenda_txt}"
        m_ag = match_agencies(blob, agencies)
        m_tp = match_topics(blob, keywords)
        label = f"{ev_type} (Revised)" if is_revised and "revised" not in ev_type.lower() else ev_type
        title = f"{comm_name} — {label}" + (f" ({ev_time}, {ev_room})" if ev_time or ev_room else "")

        items.append({
            "id": f"daybook-{len(items) + 1}",
            "title": title[:220],
            "committee": comm_name,
            "calendar_category": "Committee Hearing",
            "time": ev_time,
            "location": ev_room,
            "agencies": m_ag or ["Cross-Agency"],
            "focus_agencies": m_ag,
            "topics": m_tp or ["Oversight & Audits"],
            "date": page_date,
            "status": "Revised" if is_revised else "Scheduled",
            "summary": agenda_txt[:500] or meta_txt[:300],
            "url": ev_url,
            "source_host": "docs.legis.wisconsin.gov",
            "data_origin": "live",
        })
    return items


def scrape_daybook(config: dict[str, Any], max_items: int = 25) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Scrape structured Capitol Daybook hearings (legis.wisconsin.gov/today) without nav/chrome links."""
    sources, agencies, keywords = config["sources"], config["agencies"], config["keywords"]
    urls = sources.get("daybook_urls", ["https://legis.wisconsin.gov/today"])
    kw = _net_kwargs(config)
    status = make_status("Capitol Daybook & Calendars", urls[0], "structured_daybook_today")
    items: list[dict[str, Any]] = []
    errors: list[str] = []

    for url in urls:
        # Skip raw insession chrome portals from injecting fake "today" nav links into the calendar
        if "insession.legis.wisconsin.gov" in url.lower():
            continue
        ok, code, raw, err = fetch_url(url, **kw)
        status["http_status"] = code or status["http_status"]
        if not ok:
            if err:
                errors.append(f"{url}: {err}")
            continue
        status["ok"] = True
        parsed = parse_legis_today_html(raw, url, agencies, keywords)
        status["raw_links_found"] += len(parsed)
        items.extend(parsed)
        if len(items) >= max_items:
            items = items[:max_items]
            break

    status["matched_count"] = status["count"] = len(items)
    status["error"] = "; ".join(errors[:3])
    return items, status


_LFB_JUNK_TITLES_EXACT = {
    "skip to navigation", "skip navigation", "skip to main content", "skip to content",
    "home", "senate", "assembly", "committees", "service agencies", "search", "contact",
    "about", "help", "calendar", "privacy", "terms", "previous", "next", "miscellaneous",
    "2025 biennium", "2027 biennium", "budget", "archives", "indices", "options", "docs",
    "joint committee on finance budget motions",
}
_LFB_JUNK_SUBSTR = (
    "skip to navigation", "skip navigation", "feeds preferences", "show tree", "hide tree",
    "home senate assembly", "menu »", "2025 biennium statutes", "2027 biennium statutes",
    "feedback help home",
)
_LFB_CONTENT_SIGNAL_RE = re.compile(
    r"\b(paper\s*#?\d+|motion\s*#?\d+|memo|memorandum|summary|act\s+\d+|2025-27|2027-29|13\.10|general fund|out-year|comparative summary|fiscal|revenue|estimate|budget)\b",
    re.I,
)
_LFB_BARE_ROOT_RE = re.compile(r"/misc/lfb/(?:jfcmotions|budget)(?:/\d{4})?/?$", re.I)


def _is_valid_lfb_item(title: str, url: str) -> bool:
    """v7.9.22: Strict positive gate + chrome deny-list for LFB/JFC motions & papers."""
    t = re.sub(r"\s+", " ", str(title or "")).strip()
    u = str(url or "").strip()
    if len(t) < 6 or not u:
        return False
    ul = u.lower()
    tl = t.lower()
    # Reject anchors, frame wrappers, bare index roots, and non-LFB links
    if "#" in u or "/frame/" in ul or "/feed/" in ul:
        return False
    if "docs.legis.wisconsin.gov/misc/lfb/" not in ul and "legis.wisconsin.gov/lfb" not in ul:
        return False
    if _LFB_BARE_ROOT_RE.search(ul):
        return False
    # Reject navbar/chrome titles
    if tl in _LFB_JUNK_TITLES_EXACT:
        return False
    if any(bad in tl for bad in _LFB_JUNK_SUBSTR):
        return False
    # Require a deep document/PDF path AND a real LFB/JFC content signal
    after_lfb = ul.split("/misc/lfb/", 1)[1] if "/misc/lfb/" in ul else ul
    segs = [s for s in after_lfb.split("/") if s]
    is_doc_url = ul.endswith(".pdf") or any(k in ul for k in ("/motion_", "/paper_", "/memo_")) or len(segs) >= 3
    if not is_doc_url:
        return False
    has_signal = bool(_LFB_CONTENT_SIGNAL_RE.search(t)) or bool(_LFB_CONTENT_SIGNAL_RE.search(after_lfb.replace("_", " ")))
    return has_signal


def _extract_lfb_date(url: str) -> str:
    """Extract ISO date from LFB motion path (/2025_07_01/) or PDF suffix (_5_20_26.pdf)."""
    u = str(url or "")
    m = re.search(r"/(20\d{2})_(\d{2})_(\d{2})/", u)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    m2 = re.search(r"_(\d{1,2})_(\d{1,2})_(\d{2})\.pdf$", u, re.I)
    if m2:
        yr = 2000 + int(m2.group(3))
        return f"{yr:04d}-{int(m2.group(1)):02d}-{int(m2.group(2)):02d}"
    return ""


def _enrich_lfb_title(title: str, url: str) -> str:
    """Turn bare 'Motion 75' titles into 'Motion 75 — Administration' using the URL folder slug."""
    t = re.sub(r"\s+", " ", str(title or "")).strip()
    if re.fullmatch(r"Motion\s+\d+", t, re.I):
        m = re.search(r"/\d{3}_([a-z0-9_]+)/motion_\d+", str(url or "").lower())
        if m:
            slug = m.group(1).strip()
            if slug and slug not in ("motions", "general"):
                label = slug.replace("_", " ").title()
                return f"{t} — {label}"
    return t


def scrape_lfb_motions(config: dict[str, Any], max_items: int = 30) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """v7.9.22: Scrape real JFC & LFB budget motions, papers & summaries with strict chrome filtering."""
    sources, agencies, keywords = config["sources"], config["agencies"], config["keywords"]
    seed_urls = [u for u in [sources.get("lfb_jfc_motions_url", ""), sources.get("lfb_budget_url", "")] if u]
    # Follow current biennial sub-indexes where actual motion/PDF links live
    sub_urls = [
        "https://docs.legis.wisconsin.gov/misc/lfb/jfcmotions/2025",
        "https://docs.legis.wisconsin.gov/misc/lfb/budget/2025_27_biennial_budget",
    ]
    kw = _net_kwargs(config)
    status = make_status("JFC & LFB Motions & Papers", seed_urls[0] if seed_urls else sub_urls[0], "html_pdf_index_scan")
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    errors: list[str] = []
    samples: list[dict[str, str]] = []

    to_scan: list[str] = []
    for u in sub_urls + seed_urls:
        if u and u not in to_scan:
            to_scan.append(u)

    for url in to_scan:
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
            raw_href = (a.get("href") or "").strip()
            if not raw_href or raw_href.startswith("#"):
                continue
            href = urljoin(url, raw_href)
            if href in seen:
                continue
            txt = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
            if not _is_valid_lfb_item(txt, href):
                if "/misc/lfb/" in href.lower() and txt:
                    record_unmatched(samples, href, txt)
                continue
            title = _enrich_lfb_title(txt, href)
            context = f"{title} {extract_row_context(a)}"
            m_ag, m_tp = match_agencies(context, agencies), match_topics(context, keywords)
            seen.add(href)
            doc_date = _extract_lfb_date(href)
            items.append({
                "id": f"lfb-{len(items) + 1}",
                "title": title[:200],
                "agencies": m_ag or ["Cross-Agency"],
                "topics": m_tp or ["Budget & Fiscal"],
                "date": doc_date,
                "status": "JFC Motion" if "/motion_" in href.lower() else "LFB / JFC Public Doc",
                "summary": title[:300],
                "url": href,
                "data_origin": "live",
            })
            if len(items) >= max_items:
                break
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


def _linkedin_search_url(name: str, role_hint: str = "Wisconsin") -> str:
    from urllib.parse import quote_plus
    q = f"{name} {role_hint}".strip()
    return f"https://www.linkedin.com/search/results/people/?keywords={quote_plus(q)}"


def _extract_bill_key(bill_number: str) -> str:
    """Normalize '2025 AB 150', 'AB-150', 'AB0150', or 'REGAB150' -> 'AB150' for lobbying.wi.gov BillKey."""
    s = str(bill_number or "").upper().strip()
    s = re.sub(r"^(?:REG|SS\d+)", "", s)
    m = re.search(r"(?:^|[^A-Z])(AB|SB|AJR|SJR|AR|SR)[-\s]*0*(\d+)(?:\b|$)", s)
    return f"{m.group(1)}{m.group(2)}" if m else ""


def _parse_position(text: str) -> str:
    low = text.lower()
    if any(k in low for k in ("in favor", "support", "for")):
        return "In Favor"
    if any(k in low for k in ("against", "oppose", "opposed")):
        return "Against"
    if any(k in low for k in ("neutral", "monitor", "undisclosed")):
        return "Undisclosed"
    return "Undisclosed"


def _parse_lobbying_principals_html(html_bytes: bytes, base_url: str, session: str, agencies: list[dict[str, Any]], keywords: dict[str, list[str]], limit: int = 2500) -> tuple[list[dict[str, Any]], int, list[dict[str, str]]]:
    items: list[dict[str, Any]] = []
    samples: list[dict[str, str]] = []
    if BeautifulSoup is None:
        return items, 0, samples
    soup = BeautifulSoup(html_bytes, "html.parser")
    anchors = soup.find_all("a", href=True)
    seen: set[str] = set()
    for a in anchors:
        href = urljoin(base_url, a["href"])
        name = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
        if not name or len(name) < 3 or href in seen:
            continue
        low_href = href.lower()
        if not any(tok in low_href for tok in (
            "/who/principalinformation/", "principalid=", "principalkey=",
        )):
            if len(items) < 5:
                record_unmatched(samples, href, name)
            continue
        if "searchnames" in low_href or name.lower().strip() in ("search", "search names", "back", "home", "principals", "lobbyists", "who"):
            continue
        seen.add(href)
        ctx = extract_row_context(a)
        bill_refs = sorted(set(re.findall(r"\b(?:AB|SB)\s*\d+\b", ctx.upper())))
        items.append({
            "id": f"lobby-prin-{len(items) + 1}",
            "record_type": "principal",
            "principal_name": name[:180],
            "title": name[:180],
            "session": session,
            "lobbyists": [],
            "bills": bill_refs,
            "budget_subjects": [],
            "topics": match_topics(ctx, keywords) or ["Procurement & Contracting"],
            "admin_rules": sorted(set(re.findall(r"\bCR\s*\d{2}-\d+\b", ctx.upper()))),
            "positions": {},
            "agencies": match_agencies(ctx, agencies) or ["Cross-Agency"],
            "is_focus_agency": bool(match_agencies(ctx, agencies)),
            "date": dt.date.today().isoformat(),
            "status": f"Registered Principal ({session})",
            "summary": ctx[:280] or f"Registered lobbying principal for Wisconsin {session} session.",
            "url": href,
            "data_origin": "live",
        })
        if len(items) >= limit:
            break
    return items, len(anchors), samples


def _parse_lobbying_bill_page(html_bytes: bytes, page_url: str) -> list[dict[str, str]]:
    """Extract registered principals + stated positions from a lobbying.wi.gov BillInformation page."""
    results: list[dict[str, str]] = []
    if BeautifulSoup is None:
        return results
    soup = BeautifulSoup(html_bytes, "html.parser")
    seen: set[str] = set()
    for a in soup.find_all("a", href=True):
        href = urljoin(page_url, a["href"])
        if "/who/principalinformation/" not in href.lower() and "principalid" not in href.lower():
            continue
        name = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        row_ctx = extract_row_context(a)
        results.append({
            "name": name[:160],
            "position": _parse_position(row_ctx),
            "url": href,
        })
    return results


def _parse_lobbying_lobbyists_html(
    html_bytes: bytes,
    base_url: str,
    session: str,
    agencies: list[dict[str, Any]],
    keywords: dict[str, list[str]],
    limit: int = 2500,
) -> tuple[list[dict[str, Any]], int, list[dict[str, str]]]:
    """Parse ALL licensed lobbyists (individual people & firms) from lobbying.wi.gov/Who/Lobbyists/{session}/SearchNames."""
    items: list[dict[str, Any]] = []
    samples: list[dict[str, str]] = []
    if BeautifulSoup is None or not html_bytes:
        return items, 0, samples
    soup = BeautifulSoup(html_bytes, "html.parser")
    anchors = soup.find_all("a", href=True)
    seen: set[str] = set()
    for a in anchors:
        href = urljoin(base_url, a["href"]).split("#")[0]
        name = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
        if not name or len(name) < 3 or href in seen:
            continue
        low_href = href.lower()
        if not any(tok in low_href for tok in (
            "/who/lobbyistinformation/", "lobbyistid=", "lobbyistkey=",
        )):
            if len(items) < 5:
                record_unmatched(samples, href, name)
            continue
        if "searchnames" in low_href or name.lower().strip() in ("search", "search names", "lobbyists", "back", "home", "principals", "who"):
            continue
        seen.add(href)
        ctx = extract_row_context(a)
        firm = ""
        m_firm = re.search(r"(?:firm|employer|organization)\s*[:\-]\s*([^|;\n]{2,80})", ctx, re.IGNORECASE)
        if m_firm:
            firm = m_firm.group(1).strip()
        items.append({
            "id": f"lobby-person-{len(items) + 1}",
            "record_type": "lobbyist",
            "name": name[:160],
            "firm": firm[:140],
            "session": session,
            "principals": [],
            "agencies": match_agencies(ctx, agencies) or ["Cross-Agency"],
            "topics": match_topics(ctx, keywords) or [],
            "date": dt.date.today().isoformat(),
            "status": f"Licensed Lobbyist ({session})",
            "summary": ctx[:240] or f"Licensed Wisconsin lobbyist ({session}).",
            "url": href,
            "data_origin": "live",
        })
        if len(items) >= limit:
            break
    return items, len(anchors), samples




def _xlsx_col_idx(cell_ref: str) -> int:
    """Convert Excel column letters (e.g. 'A1', 'AB12') to 0-based index."""
    col = 0
    for ch in str(cell_ref or ""):
        if ch.isalpha():
            col = col * 26 + (ord(ch.upper()) - ord("A") + 1)
        else:
            break
    return max(0, col - 1)


OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


def _is_valid_excel_bytes(data: bytes) -> bool:
    """Return True if bytes look like OLE2 .xls, OOXML .xlsx, or an HTML table .xls export."""
    if not data or len(data) < 64:
        return False
    if data[:8] == OLE2_MAGIC or data[:2] == b"PK":
        return True
    head = data[:600].decode("utf-8", errors="replace").lower()
    return "<table" in head or "<tr" in head


def _clean_excel_id(val: str) -> str:
    """Normalize numeric Excel ID strings like '11158.0' -> '11158'."""
    s = str(val or "").strip()
    if re.fullmatch(r"\d+\.0+", s):
        return s.split(".", 1)[0]
    return s


def _excel_serial_to_iso(val: str) -> str:
    """Convert raw Excel date serial strings like '46059.478926041666' to ISO YYYY-MM-DD."""
    s = str(val or "").strip()
    if not s:
        return ""
    if re.fullmatch(r"\d{5}(?:\.\d+)?", s):
        try:
            num = float(s)
            if 30000 <= num <= 60000:
                return (dt.date(1899, 12, 30) + dt.timedelta(days=int(num))).isoformat()
        except Exception:
            pass
    return s


def _parse_city_state_zip(raw_csz: str) -> tuple[str, str, str]:
    """Parse 'Madison, WI 53703' into (city, state, zip)."""
    s = re.sub(r"\s+", " ", str(raw_csz or "")).strip()
    if not s:
        return "", "", ""
    m = re.match(r"^(.+?),\s*([A-Z]{2})\s+(\d{5}(?:-\d{4})?)?$", s, re.IGNORECASE)
    if m:
        return m.group(1).strip(), m.group(2).upper(), (m.group(3) or "").strip()
    m2 = re.match(r"^(.+?),\s*([A-Z]{2})$", s, re.IGNORECASE)
    if m2:
        return m2.group(1).strip(), m2.group(2).upper(), ""
    return s, "", ""


def _read_tabular_bytes(data: bytes) -> list[list[str]]:
    """Parse OLE2 .xls (xlrd), .xlsx (openpyxl or stdlib zipfile+XML), HTML table, or CSV/TSV bytes."""
    if not data:
        return []
    # 0. Legacy binary OLE2/BIFF8 .xls (used by WI Ethics Commission ReportExport?outRpt=Excel)
    if data[:8] == OLE2_MAGIC:
        try:
            import xlrd  # type: ignore
            wb = xlrd.open_workbook(file_contents=data)
            sh = wb.sheet_by_index(0)
            rows_xls: list[list[str]] = []
            for r in range(sh.nrows):
                row_vals: list[str] = []
                for c in range(sh.ncols):
                    cell = sh.cell(r, c)
                    if cell.ctype == xlrd.XL_CELL_EMPTY:
                        row_vals.append("")
                    elif cell.ctype == xlrd.XL_CELL_DATE:
                        try:
                            d = xlrd.xldate_as_datetime(cell.value, wb.datemode)
                            row_vals.append(d.date().isoformat())
                        except Exception:
                            row_vals.append(str(cell.value).strip())
                    elif cell.ctype == xlrd.XL_CELL_NUMBER:
                        if float(cell.value).is_integer():
                            row_vals.append(str(int(cell.value)))
                        else:
                            row_vals.append(str(cell.value).strip())
                    else:
                        row_vals.append(str(cell.value).strip())
                if any(row_vals):
                    rows_xls.append(row_vals)
            if rows_xls:
                return rows_xls
        except Exception as exc:
            _log(f"  [excel] xlrd parse error: {exc}")
    # 1. Try openpyxl if installed and data looks like zip/xlsx
    if data[:2] == b"PK":
        try:
            import openpyxl  # type: ignore
            wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
            ws = wb.active
            rows = []
            for r in ws.iter_rows(values_only=True):
                row_vals = []
                for v in r:
                    if v is None:
                        row_vals.append("")
                    elif isinstance(v, (dt.datetime, dt.date)):
                        row_vals.append(v.date().isoformat() if isinstance(v, dt.datetime) else v.isoformat())
                    elif isinstance(v, float) and v.is_integer():
                        row_vals.append(str(int(v)))
                    else:
                        row_vals.append(str(v).strip())
                if any(row_vals):
                    rows.append(row_vals)
            wb.close()
            if rows:
                return rows
        except Exception:
            pass
        # 2. Zero-dependency stdlib .xlsx reader (zipfile + ElementTree)
        try:
            with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
                names = zf.namelist()
                shared: list[str] = []
                ss_name = next((n for n in names if n.lower().endswith("xl/sharedstrings.xml")), None)
                if ss_name:
                    ss_root = ET.fromstring(zf.read(ss_name))
                    for si in ss_root.iter():
                        if si.tag.endswith("}si") or si.tag == "si":
                            parts = [t.text or "" for t in si.iter() if (t.tag.endswith("}t") or t.tag == "t")]
                            shared.append("".join(parts))
                sheet_names = sorted(n for n in names if re.match(r"xl/worksheets/sheet\d+\.xml$", n, re.IGNORECASE))
                if not sheet_names:
                    return []
                ws_root = ET.fromstring(zf.read(sheet_names[0]))
                rows_out: list[list[str]] = []
                for row_el in ws_root.iter():
                    if not (row_el.tag.endswith("}row") or row_el.tag == "row"):
                        continue
                    row_map: dict[int, str] = {}
                    max_c = -1
                    for c_el in row_el:
                        if not (c_el.tag.endswith("}c") or c_el.tag == "c"):
                            continue
                        idx = _xlsx_col_idx(c_el.attrib.get("r", "")) if c_el.attrib.get("r") else (max_c + 1)
                        c_type = c_el.attrib.get("t", "")
                        val = ""
                        if c_type == "inlineStr":
                            val = "".join(t.text or "" for t in c_el.iter() if (t.tag.endswith("}t") or t.tag == "t"))
                        else:
                            v_el = next((ch for ch in c_el if (ch.tag.endswith("}v") or ch.tag == "v")), None)
                            if v_el is not None and v_el.text is not None:
                                if c_type == "s":
                                    try:
                                        val = shared[int(v_el.text)]
                                    except Exception:
                                        val = v_el.text
                                else:
                                    val = v_el.text
                        row_map[idx] = val.strip()
                        if idx > max_c:
                            max_c = idx
                    if max_c >= 0:
                        row_vals = [row_map.get(i, "") for i in range(max_c + 1)]
                        if any(row_vals):
                            rows_out.append(row_vals)
                if rows_out:
                    return rows_out
        except Exception:
            pass
    # 3. HTML table fallback (some ASP.NET/MVC "Excel" exports emit HTML <table> with .xls content-type)
    head_low = data[:600].decode("utf-8", errors="replace").lower()
    if "<table" in head_low or "<tr" in head_low or "<html" in head_low:
        if BeautifulSoup is not None:
            soup = BeautifulSoup(data, "html.parser")
            rows_html = []
            for tr in soup.find_all("tr"):
                cells = [re.sub(r"\s+", " ", td.get_text(" ", strip=True)) for td in tr.find_all(["th", "td"])]
                if any(cells):
                    rows_html.append(cells)
            if rows_html:
                return rows_html
    # 4. CSV / TSV fallback (skip binary OLE2 garbage)
    if data[:8] == OLE2_MAGIC:
        return []
    try:
        txt = data.decode("utf-8-sig", errors="replace")
        first_line = txt.splitlines()[0] if txt.splitlines() else ""
        delim = "\t" if txt.count("\t") > txt.count(",") and "\t" in first_line else ","
        return [[c.strip() for c in r] for r in csv.reader(io.StringIO(txt), delimiter=delim) if any(c.strip() for c in r)]
    except Exception:
        return []


def _find_header_and_map(rows: list[list[str]], kind: str = "Principals") -> tuple[int, dict[str, int]]:
    """Dynamically locate the header row and map Wisconsin Ethics .xls/.xlsx column names cleanly."""
    if kind.lower().startswith("lob"):
        needles = {
            "name": ("lobbyist name", "lobbyist"),
            "licensed_date": ("licensed date",),
            "title": ("title",),
            "firm": ("organization name", "firm", "employer", "company"),
            "address": ("address", "street"),
            "city_state_zip": ("city, state zip", "city state zip"),
            "city": ("city",),
            "state": ("state",),
            "phone": ("phone 1", "phone1", "phone", "telephone"),
            "phone2": ("phone 2", "phone2"),
            "fax": ("fax",),
            "email": ("email", "e-mail"),
            "license_type": ("license type", "license status", "status"),
            "surrendered_date": ("surrendered date", "cessation date"),
            "id": ("lobbyist id", "license number", "id"),
            "principals": ("principals", "clients"),
        }
    else:
        needles = {
            "name": ("principal name", "organization name", "principal"),
            "id": ("principal id", "org id", "id"),
            "website": ("principal web site address", "web site", "website", "url"),
            "business_interest": ("principal business interest", "business interest"),
            "interest": ("principal area of interest", "areas of interest", "area of interest", "interest", "subject", "description"),
            "registration_date": ("principal registration date", "registration date"),
            "cessation_date": ("principal cessation date", "cessation date"),
            "contact_last": ("principal contact last name", "contact last name"),
            "contact_first": ("principal contact first name", "contact first name"),
            "contact_middle": ("principal contact middle name", "contact middle name"),
            "contact_title": ("principal contact title", "contact title"),
            "address": ("principal mailing address", "mailing address", "address", "street"),
            "city": ("principal mailing city", "city",),
            "state": ("principal mailing state", "state",),
            "zip": ("principal mailing zip", "zip", "postal"),
            "phone": ("principal phone1", "phone 1", "phone1", "phone", "telephone"),
            "phone2": ("principal phone2", "phone 2", "phone2"),
            "fax": ("principal fax", "fax"),
            "email": ("principal email", "email", "e-mail"),
            "member_count": ("principal number of members", "number of members", "members"),
            "session_id": ("principal session id", "session id"),
            "status": ("status",),
        }
    best_idx = 0
    best_map: dict[str, int] = {}
    for r_idx, row in enumerate(rows[:20]):
        col_map: dict[str, int] = {}
        norm_cells = [re.sub(r"\s+", " ", str(cell or "")).strip().lower() for cell in row]
        # Pass 1: exact header matches take strict precedence
        for field, opts in needles.items():
            for c_idx, low in enumerate(norm_cells):
                if not low or c_idx in col_map.values():
                    continue
                if any(low == o for o in opts):
                    col_map[field] = c_idx
                    break
        # Pass 2: substring fallback (never map an ID/number/key/code/license/date column to "name")
        for field, opts in needles.items():
            if field in col_map:
                continue
            for c_idx, low in enumerate(norm_cells):
                if not low or c_idx in col_map.values():
                    continue
                if field == "name" and any(tok in low for tok in (" id", "id ", "number", "key", "code", "license", "date", "phone", "email", "address", "interest", "web")):
                    continue
                if any(o in low for o in opts):
                    col_map[field] = c_idx
                    break
        if len(col_map) > len(best_map) and "name" in col_map:
            best_idx = r_idx
            best_map = col_map
    return best_idx, best_map


def _is_ethics_footnote_row(row: list[str]) -> bool:
    """Detect trailing Wisconsin Ethics Commission statutory disclaimer rows."""
    joined = " ".join(str(c or "") for c in row).strip().lower()
    if not joined:
        return True
    return (
        "wisconsin ethics commission compiled this directory" in joined
        or "13.64, wisconsin statutes" in joined
        or "§13.64" in joined
    )


def _parse_lobbying_directory_excel_bytes(
    data: bytes,
    kind: str,
    session: str,
    agencies: list[dict[str, Any]],
    keywords: dict[str, list[str]],
    limit: int = 5000,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Parse official WI Ethics Commission directory .xls/.xlsx bytes into structured items + diagnostics."""
    diag: dict[str, Any] = {
        "excel_bytes": len(data or b""),
        "excel_headers": [],
        "excel_rows_raw": 0,
        "excel_rows_parsed": 0,
    }
    rows = _read_tabular_bytes(data)
    if not rows:
        return [], diag
    hdr_idx, col_map = _find_header_and_map(rows, kind=kind)
    diag["excel_headers"] = [h for h in rows[hdr_idx] if str(h).strip()]
    data_rows = [r for r in rows[hdr_idx + 1:] if not _is_ethics_footnote_row(r)]
    diag["excel_rows_raw"] = len(data_rows)
    if "name" not in col_map:
        return [], diag

    def _cell(row: list[str], key: str) -> str:
        idx = col_map.get(key)
        if idx is None or idx >= len(row):
            return ""
        return str(row[idx] or "").strip()

    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    is_lob = kind.lower().startswith("lob")
    for row in data_rows:
        name = re.sub(r"\s+", " ", _cell(row, "name")).strip()
        if not name or len(name) < 2:
            continue
        low_key = name.lower()
        pid = _clean_excel_id(_cell(row, "id"))
        firm = _cell(row, "firm") if is_lob else ""
        dedup_key = f"{low_key}|{pid}" if pid else (f"{low_key}|{firm.lower()}" if is_lob and firm else low_key)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        phone = _cell(row, "phone")
        email = _cell(row, "email")
        addr = _cell(row, "address")
        if is_lob:
            csz = _cell(row, "city_state_zip")
            if csz:
                city, st_code, zip_code = _parse_city_state_zip(csz)
            else:
                city, st_code, zip_code = _cell(row, "city"), _cell(row, "state"), ""
            lic_type = _cell(row, "license_type")
            surr_date = _excel_serial_to_iso(_cell(row, "surrendered_date"))
            lic_date = _excel_serial_to_iso(_cell(row, "licensed_date"))
            title_val = _cell(row, "title")
            prins_raw = _cell(row, "principals")
            if surr_date:
                lic_status = f"Surrendered ({surr_date})"
            elif lic_type:
                lic_status = f"{lic_type} ({session})"
            else:
                lic_status = f"Licensed Lobbyist ({session})"
            ctx = " | ".join(x for x in [name, title_val, firm, city, st_code, prins_raw] if x)
            url = (
                f"https://lobbying.wi.gov/Who/LobbyistInformation/{session}/Information/{pid}"
                if pid.isdigit()
                else f"https://lobbying.wi.gov/Who/Lobbyists/{session}/SearchNames"
            )
            items.append({
                "id": f"lobby-person-{len(items) + 1}",
                "record_type": "lobbyist",
                "name": name[:160],
                "title": title_val[:120],
                "firm": firm[:160],
                "address": addr[:180],
                "city": city,
                "state": st_code,
                "zip": zip_code,
                "phone": phone,
                "email": email,
                "license_type": lic_type,
                "licensed_date": lic_date,
                "surrendered_date": surr_date,
                "is_active": not bool(surr_date),
                "session": session,
                "principals": [p.strip() for p in re.split(r"[;|]", prins_raw) if p.strip()] if prins_raw else [],
                "agencies": match_agencies(ctx, agencies) or ["Cross-Agency"],
                "topics": match_topics(ctx, keywords) or [],
                "date": lic_date or dt.date.today().isoformat(),
                "status": lic_status,
                "summary": ctx[:240] or f"Licensed Wisconsin lobbyist ({session}).",
                "url": url,
                "data_origin": "live",
            })
        else:
            city = _cell(row, "city")
            st_code = _cell(row, "state")
            zip_code = _clean_excel_id(_cell(row, "zip"))
            website = _cell(row, "website")
            bus_interest = _cell(row, "business_interest")
            area_interest = _cell(row, "interest")
            interest = area_interest or bus_interest
            reg_date = _excel_serial_to_iso(_cell(row, "registration_date"))
            cess_date = _excel_serial_to_iso(_cell(row, "cessation_date"))
            contact_parts = [_cell(row, "contact_first"), _cell(row, "contact_middle"), _cell(row, "contact_last")]
            contact_name = re.sub(r"\s+", " ", " ".join(p for p in contact_parts if p)).strip()
            contact_title = _cell(row, "contact_title")
            member_count = _clean_excel_id(_cell(row, "member_count"))
            sess_val = _cell(row, "session_id") or session
            reg_status = f"Ceased ({cess_date})" if cess_date else (_cell(row, "status") or f"Registered Principal ({sess_val})")
            ctx = " | ".join(x for x in [name, bus_interest, area_interest, addr, city, st_code] if x)
            matched_ag = match_agencies(ctx, agencies)
            url = (
                f"https://lobbying.wi.gov/Who/PrincipalInformation/{sess_val}/Information/{pid}"
                if pid.isdigit()
                else f"https://lobbying.wi.gov/Who/Principals/{sess_val}/SearchNames"
            )
            items.append({
                "id": f"lobby-prin-{len(items) + 1}",
                "record_type": "principal",
                "principal_id": pid,
                "principal_name": name[:180],
                "title": name[:180],
                "website": website,
                "business_interest": bus_interest[:280],
                "area_of_interest": area_interest[:400],
                "interest": interest[:280],
                "registration_date": reg_date,
                "cessation_date": cess_date,
                "contact_name": contact_name[:140],
                "contact_title": contact_title[:120],
                "address": addr,
                "city": city,
                "state": st_code,
                "zip": zip_code,
                "phone": phone,
                "email": email,
                "member_count": member_count,
                "session": sess_val,
                "is_active": not bool(cess_date),
                "lobbyists": [],
                "bills": sorted(set(re.findall(r"\b(?:AB|SB)\s*\d+\b", ctx.upper()))),
                "budget_subjects": [],
                "topics": match_topics(ctx, keywords) or ["Procurement & Contracting"],
                "admin_rules": sorted(set(re.findall(r"\bCR\s*\d{2}-\d+\b", ctx.upper()))),
                "positions": {},
                "agencies": matched_ag or ["Cross-Agency"],
                "is_focus_agency": bool(matched_ag),
                "date": reg_date or dt.date.today().isoformat(),
                "status": reg_status,
                "summary": (interest or ctx)[:280] or f"Registered lobbying principal for Wisconsin {sess_val} session.",
                "url": url,
                "data_origin": "live",
            })
        if len(items) >= limit:
            break
    diag["excel_rows_parsed"] = len(items)
    return items, diag


def _direct_excel_export_url(search_url: str) -> str:
    """Derive direct WI Ethics ReportExport?outRpt=Excel URL from a SearchNames URL."""
    base = str(search_url or "").split("?")[0].rstrip("/")
    if base.lower().endswith("/searchnames"):
        return base[:-len("/SearchNames")] + "/ReportExport?outRpt=Excel"
    return ""


def _download_lobbying_directory_excel(
    url: str,
    kind: str = "Principals",
    timeout_ms: int = 30000,
    config: dict[str, Any] | None = None,
) -> tuple[bool, bytes, str]:
    """Download official WI Ethics directory .xls via direct GET ReportExport first, Playwright fallback only."""
    export_url = _direct_excel_export_url(url)
    direct_err = ""
    if export_url and requests is not None:
        try:
            timeout_sec = max(15, int(timeout_ms / 1000))
            ua = (config or {}).get("network", {}).get("user_agent") or "Mozilla/5.0 (compatible; WI-Budget-Tracker/7.5.3)"
            resp = requests.get(export_url, headers={"User-Agent": ua}, timeout=timeout_sec)
            if resp.status_code == 200 and _is_valid_excel_bytes(resp.content):
                return True, resp.content, ""
            direct_err = f"direct_get_http_{resp.status_code}_len_{len(resp.content)}"
        except Exception as exc:
            direct_err = f"direct_get_err: {exc}"
    # Fallback: Playwright Chromium clicking 'Generate Directory Excel'
    try:
        from playwright.sync_api import sync_playwright  # type: ignore
    except Exception:
        return False, b"", direct_err or "playwright_not_installed"
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(accept_downloads=True)
            page = context.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            try:
                page.wait_for_load_state("networkidle", timeout=10000)
            except Exception:
                page.wait_for_timeout(1500)
            selectors = [
                'a:has-text("Generate Directory Excel")',
                'button:has-text("Generate Directory Excel")',
                'a[href*="ReportExport" i][href*="Excel" i]',
                'input[value*="Excel" i]',
                'a:has-text("Directory Excel")',
                'button:has-text("Directory Excel")',
                'a[href*="Excel" i]',
                'a[href*="Export" i]',
                'button:has-text("Excel")',
                'a:has-text("Excel")',
            ]
            target = None
            for sel in selectors:
                loc = page.locator(sel)
                if loc.count() > 0:
                    target = loc.first
                    break
            if target is None:
                browser.close()
                return False, b"", direct_err or "excel_button_not_found"
            with page.expect_download(timeout=timeout_ms) as dl_info:
                target.click()
            download = dl_info.value
            tmp_path = download.path()
            if not tmp_path:
                browser.close()
                return False, b"", direct_err or "download_path_empty"
            raw = Path(tmp_path).read_bytes()
            browser.close()
            if _is_valid_excel_bytes(raw):
                return True, raw, ""
            return False, raw, direct_err or "playwright_invalid_excel_bytes"
    except Exception as exc:
        return False, b"", f"{direct_err}; excel_download_err: {exc}".strip("; ")


def is_lobbyists_cache_fresh(cache_data: dict[str, Any], max_age_days: int = 7) -> bool:
    """Return True if cached lobbyists directory exists and is newer than max_age_days."""
    rows = cache_data.get("lobbyists") or []
    if len(rows) <= 100:
        return False
    ts = str((cache_data.get("metadata") or {}).get("lobbyists_refreshed_at_utc") or (cache_data.get("metadata") or {}).get("generated_at_utc") or "")
    if not ts:
        return False
    try:
        parsed = dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
        age = (dt.datetime.now(dt.timezone.utc) - parsed).total_seconds() / 86400.0
        return age < max_age_days
    except Exception:
        return False


def _discover_lobbying_pages(html_bytes: bytes, base_url: str, kind: str = "Principals") -> list[str]:
    """Discover pagination or A-Z directory links on lobbying.wi.gov SearchNames pages."""
    if BeautifulSoup is None or not html_bytes:
        return []
    soup = BeautifulSoup(html_bytes, "html.parser")
    found: list[str] = []
    seen: set[str] = {base_url}
    kind_low = kind.lower()
    for a in soup.find_all("a", href=True):
        href = urljoin(base_url, a["href"])
        low = href.lower()
        txt = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
        if kind_low not in low or href in seen:
            continue
        if any(tok in low for tok in ("page=", "p=", "letter=", "startwith", "startswith", "searchnames/", "searchresults", "search?")):
            seen.add(href)
            found.append(href)
        elif re.fullmatch(r"[A-Z]|Next|>", txt, re.IGNORECASE):
            seen.add(href)
            found.append(href)
    return found[:30]


def scrape_lobbyists(
    config: dict[str, Any],
    cache_data: dict[str, Any] | None = None,
    refresh: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Fetch ALL licensed WI lobbyists (people & firms) with 7-day cache reuse & 60s budget."""
    sources = config.get("sources", {})
    net = config.get("network", {})
    session = config.get("lobbying_session", "2025REG")
    max_items = int(net.get("lobbying_max_lobbyists", 2500))
    max_age_days = int(net.get("lobbying_cache_max_age_days", 7))
    tpl = sources.get(
        "lobbying_lobbyists_url_template",
        "https://lobbying.wi.gov/Who/Lobbyists/{session}/SearchNames",
    )
    url = tpl.format(session=session)
    status = make_status(f"Eye on Lobbying - Lobbyists ({session})", url, "lobbyists_search+cache_7d")
    if (not refresh) and cache_data and is_lobbyists_cache_fresh(cache_data, max_age_days=max_age_days):
        cached = list(cache_data.get("lobbyists") or [])
        status["mode"] = "cached"
        status["ok"] = True
        status["raw_links_found"] = len(cached)
        status["matched_count"] = status["count"] = len(cached)
        return cached, status

    # 0. Primary strategy: official WI Ethics 'Generate Directory Excel' download via Playwright
    xl_ok, xl_bytes, xl_err = _download_lobbying_directory_excel(url, kind="Lobbyists", timeout_ms=30000, config=config)
    status["excel_download_ok"] = xl_ok
    status["download_error"] = xl_err
    if xl_ok and xl_bytes:
        xl_items, xl_diag = _parse_lobbying_directory_excel_bytes(
            xl_bytes, "Lobbyists", session, config.get("agencies", []), config.get("keywords", {}), limit=max_items
        )
        status.update(xl_diag)
        if xl_items:
            status["ok"] = True
            status["http_status"] = 200
            status["strategy"] = "excel_directory_download+cache_7d"
            status["raw_links_found"] = xl_diag["excel_rows_raw"]
            status["matched_count"] = status["count"] = len(xl_items)
            status["lobbyists_raw"] = xl_diag["excel_rows_raw"]
            status["lobbyists_parsed"] = len(xl_items)
            status["lobbyists_pages_fetched"] = 1
            _log(f"  [lobbyists] excel_download_ok=True bytes={xl_diag['excel_bytes']} raw={xl_diag['excel_rows_raw']} parsed={len(xl_items)} headers={xl_diag['excel_headers'][:6]}")
            return xl_items, status
    _log(f"  [lobbyists] excel_download_ok={xl_ok} err={xl_err or 'no_rows'}; falling back to HTML")

    kw = _net_kwargs(config, timeout_override=10)
    kw["max_retries"] = 1
    ok, code, raw, err = fetch_url(url, **kw)
    status["http_status"] = code
    if not ok:
        status["error"] = err or "fetch_failed"
        return [], status
    items, raw_cnt, samples = _parse_lobbying_lobbyists_html(
        raw, url, session, config.get("agencies", []), config.get("keywords", {}), limit=max_items
    )
    seen_urls = {r["url"] for r in items if r.get("url")}
    budget_sec = float(net.get("lobbying_lobbyists_budget_sec", 40))
    t0 = time.monotonic()
    extra_pages = _discover_lobbying_pages(raw, url, kind="Lobbyists")
    if len(items) <= 20:
        pw_ok, _pw_code, pw_raw, pw_xhrs, pw_err = _fetch_rendered_html(
            url, wait_ms=2500, timeout_ms=25000
        )
        if pw_ok and pw_raw:
            pw_more, pw_raw_cnt, _ = _parse_lobbying_lobbyists_html(
                pw_raw, url, session, config.get("agencies", []), config.get("keywords", {}), limit=max_items - len(items)
            )
            raw_cnt += pw_raw_cnt
            for r in pw_more:
                if r.get("url") not in seen_urls and len(items) < max_items:
                    seen_urls.add(r["url"])
                    items.append(r)
            if not extra_pages:
                extra_pages = _discover_lobbying_pages(pw_raw, url, kind="Lobbyists")
            status["strategy"] = "lobbyists_playwright+az+cache_7d"
            _log(f"  [lobbyists] playwright fallback yielded +{len(pw_more)} rows (xhrs={len(pw_xhrs)}, err={pw_err or 'none'})")
    if not extra_pages:
        extra_pages = [f"{url}?letter={ch}" for ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"]
    pages_checked = 0
    for purl in extra_pages:
        if len(items) >= max_items or (time.monotonic() - t0) >= budget_sec:
            break
        p_ok, _p_code, p_raw, _p_err = fetch_url(purl, **kw)
        pages_checked += 1
        if not p_ok or not p_raw:
            continue
        more, m_raw, _ = _parse_lobbying_lobbyists_html(
            p_raw, purl, session, config.get("agencies", []), config.get("keywords", {}), limit=max_items - len(items)
        )
        raw_cnt += m_raw
        for r in more:
            if r.get("url") not in seen_urls and len(items) < max_items:
                seen_urls.add(r["url"])
                items.append(r)
    status["ok"] = True
    status["raw_links_found"] = raw_cnt
    status["matched_count"] = status["count"] = len(items)
    status["lobbyists_raw"] = raw_cnt
    status["lobbyists_parsed"] = len(items)
    status["lobbyists_pages_fetched"] = 1 + pages_checked
    if pages_checked:
        status["strategy"] = f"lobbyists_search+az({pages_checked}p)+cache_7d"
    _log(f"  [lobbyists] lobbyists_raw={raw_cnt} lobbyists_parsed={len(items)} lobbyists_pages_fetched={1 + pages_checked} sample_urls={[r.get('url', '') for r in items[:3]]}")
    if not items:
        status["sample_unmatched_hrefs"] = samples[:5]
    return items, status


def scrape_lobbying(
    config: dict[str, Any],
    bills: list[dict[str, Any]] | None = None,
    max_items: int | None = None,
    cache_data: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """v5 full Eye on Lobbying scraper using configurable session (default 2025REG)."""
    sources, agencies, keywords = config["sources"], config["agencies"], config["keywords"]
    net = config.get("network", {})
    session = config.get("lobbying_session", "2025REG")
    limit = int(max_items or net.get("lobbying_max_principals", 2500))
    max_bill_lookups = int(net.get("lobbying_max_bill_lookups", 25))
    prin_url = sources.get(
        "lobbying_principals_url_template",
        "https://lobbying.wi.gov/Who/Principals/{session}/SearchNames",
    ).format(session=session)
    bill_tpl = sources.get(
        "lobbying_bill_url_template",
        "https://lobbying.wi.gov/What/BillInformation/{session}/BillKey/REG{bill_key}",
    )
    home_url = sources.get("lobbying_home_url", "https://lobbying.wi.gov/")
    kw = _net_kwargs(config)
    status = make_status(f"Eye on Lobbying ({session})", prin_url, "principals_search+bill_crosswalk")

    items: list[dict[str, Any]] = []
    prin_by_name: dict[str, dict[str, Any]] = {}
    samples: list[dict[str, str]] = []
    errors: list[str] = []

    # 1. Principals directory (primary: official WI Ethics 'Generate Directory Excel' download + 7d cache)
    cached_prin = list((cache_data or {}).get("lobbying") or [])
    if len(cached_prin) > 100:
        ts_c = str(((cache_data or {}).get("metadata") or {}).get("generated_at_utc") or "")
        try:
            age_d = (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(ts_c.replace("Z", "+00:00"))).total_seconds() / 86400.0
        except Exception:
            age_d = 999.0
        if age_d < int(net.get("lobbying_cache_max_age_days", 7)):
            items = cached_prin[:limit]
            prin_by_name = {str(r.get("principal_name") or "").lower(): r for r in items if r.get("principal_name")}
            status["ok"] = True
            status["mode"] = "cached"
            status["strategy"] = "excel_directory_cached_7d+bill_crosswalk"
            status["raw_links_found"] = len(items)
            status["principals_raw"] = len(items)
            status["principals_parsed"] = len(items)
            status["principals_pages_fetched"] = 0
            status["excel_download_ok"] = False
            status["download_error"] = "cache_hit_fresh"
            _log(f"  [lobbying] reusing fresh cached principals directory ({len(items)} rows)")
            ok, code, raw, err = False, 200, b"", ""
        else:
            ok, code, raw, err = False, None, b"", "excel_pending"
    else:
        ok, code, raw, err = False, None, b"", "excel_pending"

    if not items:
        xl_ok, xl_bytes, xl_err = _download_lobbying_directory_excel(prin_url, kind="Principals", timeout_ms=30000, config=config)
        status["excel_download_ok"] = xl_ok
        status["download_error"] = xl_err
        if xl_ok and xl_bytes:
            xl_items, xl_diag = _parse_lobbying_directory_excel_bytes(
                xl_bytes, "Principals", session, agencies, keywords, limit=limit
            )
            status.update(xl_diag)
            if xl_items:
                items = xl_items
                prin_by_name = {str(r.get("principal_name") or "").lower(): r for r in items if r.get("principal_name")}
                status["ok"] = True
                status["http_status"] = 200
                status["strategy"] = "excel_directory_download+bill_crosswalk"
                status["raw_links_found"] = xl_diag["excel_rows_raw"]
                status["principals_raw"] = xl_diag["excel_rows_raw"]
                status["principals_parsed"] = len(items)
                status["principals_pages_fetched"] = 1
                _log(f"  [lobbying] excel_download_ok=True bytes={xl_diag['excel_bytes']} raw={xl_diag['excel_rows_raw']} parsed={len(items)} headers={xl_diag['excel_headers'][:6]}")
        if not items:
            _log(f"  [lobbying] excel_download_ok={xl_ok} err={xl_err or 'no_rows'}; falling back to HTML")
            ok, code, raw, err = fetch_url(prin_url, **kw)
    status["http_status"] = code
    if ok:
        status["ok"] = True
        parsed, raw_cnt, smp = _parse_lobbying_principals_html(raw, prin_url, session, agencies, keywords, limit=limit)
        status["raw_links_found"] += raw_cnt
        samples.extend(smp)
        for rec in parsed:
            key = rec["principal_name"].lower()
            if key not in prin_by_name:
                items.append(rec)
                prin_by_name[key] = rec
        # Crawl A-Z / pagination links within a polite 40s budget so we don't stop at the first 100 anchors
        az_budget = float(net.get("lobbying_principals_budget_sec", 40))
        az_t0 = time.monotonic()
        az_pages = _discover_lobbying_pages(raw, prin_url, kind="Principals")
        if len(items) <= 40:
            pw_ok, _pw_code, pw_raw, pw_xhrs, pw_err = _fetch_rendered_html(
                prin_url, wait_ms=2500, timeout_ms=25000
            )
            if pw_ok and pw_raw:
                pw_more, pw_raw_cnt, _ = _parse_lobbying_principals_html(
                    pw_raw, prin_url, session, agencies, keywords, limit=limit - len(items)
                )
                status["raw_links_found"] += pw_raw_cnt
                for rec in pw_more:
                    key = rec["principal_name"].lower()
                    if key not in prin_by_name and len(items) < limit:
                        items.append(rec)
                        prin_by_name[key] = rec
                if not az_pages:
                    az_pages = _discover_lobbying_pages(pw_raw, prin_url, kind="Principals")
                status["strategy"] = "principals_playwright+az+bill_crosswalk"
                _log(f"  [lobbying] playwright fallback yielded +{len(pw_more)} rows (xhrs={len(pw_xhrs)}, err={pw_err or 'none'})")
        if not az_pages:
            az_pages = [f"{prin_url}?letter={ch}" for ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"]
        sub_dir_kw = _sub_net_kwargs(config)
        az_checked = 0
        for purl in az_pages:
            if len(items) >= limit or (time.monotonic() - az_t0) >= az_budget:
                break
            p_ok, _p_code, p_raw, _p_err = fetch_url(purl, **sub_dir_kw)
            az_checked += 1
            if not p_ok or not p_raw:
                continue
            more, m_raw, _ = _parse_lobbying_principals_html(
                p_raw, purl, session, agencies, keywords, limit=limit - len(items)
            )
            status["raw_links_found"] += m_raw
            for rec in more:
                key = rec["principal_name"].lower()
                if key not in prin_by_name and len(items) < limit:
                    items.append(rec)
                    prin_by_name[key] = rec
        status["principals_raw"] = status["raw_links_found"]
        status["principals_parsed"] = len(items)
        status["principals_pages_fetched"] = 1 + az_checked
        if az_checked:
            status["strategy"] = f"principals_az({az_checked}p)+bill_crosswalk"
        _log(f"  [lobbying] principals_raw={status['raw_links_found']} principals_parsed={len(items)} principals_pages_fetched={1 + az_checked} sample_urls={[r.get('url', '') for r in items[:3]]}")
    elif err:
        errors.append(f"Principals: {err}")

    # 2. Bill-level lobbying lookup & crosswalk (hard wall-clock budget + short sub-request timeout)
    budget_sec = float(net.get("lobbying_budget_sec", 60))
    sub_kw = _sub_net_kwargs(config)
    cached_bills_by_key: dict[str, dict[str, Any]] = {}
    for cb in (cache_data or {}).get("bills") or []:
        ck = _extract_bill_key(cb.get("bill_number") or cb.get("title", ""))
        if ck and cb.get("lobbying_principals"):
            cached_bills_by_key[ck] = cb

    bills_list = bills or []
    looked_up = 0
    lob_t0 = time.monotonic()
    for b in bills_list:
        bkey = _extract_bill_key(b.get("bill_number") or b.get("title", ""))
        if not bkey:
            continue
        b_url = bill_tpl.format(session=session, bill_key=bkey)
        b.setdefault("lobbying_url", b_url)
        if looked_up >= max_bill_lookups or (time.monotonic() - lob_t0) >= budget_sec:
            if bkey in cached_bills_by_key and not b.get("lobbying_principals"):
                b["lobbying_principals"] = cached_bills_by_key[bkey]["lobbying_principals"]
                b["lobbying_count"] = len(b["lobbying_principals"])
            continue
        b_ok, b_code, b_raw, b_err = fetch_url(b_url, **sub_kw)
        looked_up += 1
        if looked_up % 5 == 0:
            _log(f"  [lobbying] checked {looked_up}/{min(len(bills_list), max_bill_lookups)} bills ({time.monotonic() - lob_t0:.1f}s / {budget_sec:.0f}s budget)")
        if not b_ok:
            if b_err and len(errors) < 3:
                errors.append(f"Bill {bkey}: {b_err}")
            continue
        status["ok"] = True
        status["http_status"] = status["http_status"] or b_code
        p_hits = _parse_lobbying_bill_page(b_raw, b_url)
        status["raw_links_found"] += len(p_hits)
        if p_hits:
            b["lobbying_principals"] = p_hits
            b["lobbying_count"] = len(p_hits)
            bill_label = f"{bkey[:2]} {bkey[2:]}"
            for ph in p_hits:
                pkey = ph["name"].lower()
                if pkey not in prin_by_name and len(items) < limit:
                    new_rec = {
                        "id": f"lobby-prin-{len(items) + 1}",
                        "record_type": "principal",
                        "principal_name": ph["name"],
                        "title": ph["name"],
                        "session": session,
                        "lobbyists": [],
                        "bills": [bill_label],
                        "budget_subjects": [],
                        "topics": b.get("topics") or ["Procurement & Contracting"],
                        "admin_rules": [],
                        "positions": {bill_label: ph["position"]},
                        "agencies": b.get("agencies") or ["Cross-Agency"],
                        "date": dt.date.today().isoformat(),
                        "status": f"Active on {bill_label} ({session})",
                        "summary": f"Stated position on {bill_label}: {ph['position']}.",
                        "url": ph["url"],
                        "data_origin": "live",
                    }
                    items.append(new_rec)
                    prin_by_name[pkey] = new_rec
                elif pkey in prin_by_name:
                    rec = prin_by_name[pkey]
                    if bill_label not in rec["bills"]:
                        rec["bills"].append(bill_label)
                    rec.setdefault("positions", {})[bill_label] = ph["position"]

    # 3. Fallback portal scan if SearchNames returned 0 links
    if not items:
        h_ok, h_code, h_raw, h_err = fetch_url(home_url, **kw)
        status["http_status"] = status["http_status"] or h_code
        if h_ok and BeautifulSoup is not None:
            status["ok"] = True
            soup = BeautifulSoup(h_raw, "html.parser")
            anchors = soup.find_all("a", href=True)
            status["raw_links_found"] += len(anchors)
            seen_h: set[str] = set()
            for a in anchors:
                href = urljoin(home_url, a["href"])
                txt = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
                if href in seen_h or len(txt) < 5:
                    continue
                if not any(t in (href + " " + txt).lower() for t in ("principal", "lobby", "bill", "budget", "subject", "rule")):
                    record_unmatched(samples, href, txt)
                    continue
                seen_h.add(href)
                items.append({
                    "id": f"lobby-link-{len(items) + 1}",
                    "record_type": "portal_link",
                    "principal_name": txt[:160],
                    "title": txt[:160],
                    "session": session,
                    "lobbyists": [],
                    "bills": [],
                    "budget_subjects": [],
                    "topics": ["Procurement & Contracting"],
                    "admin_rules": [],
                    "positions": {},
                    "agencies": ["Cross-Agency"],
                    "date": dt.date.today().isoformat(),
                    "status": f"Public Ethics Lookup ({session})",
                    "summary": f"Official Wisconsin Ethics Commission Eye on Lobbying resource ({session}).",
                    "url": href,
                    "data_origin": "live",
                })
                if len(items) >= 12:
                    break
        elif h_err:
            errors.append(f"Home: {h_err}")

    status["matched_count"] = status["count"] = len(items)
    status["error"] = "; ".join(errors[:3])
    finalize_samples(status, samples)
    return items, status


def crosswalk_bills_and_lobbying(bills: list[dict[str, Any]], lobbying: list[dict[str, Any]], session: str = "2025REG") -> None:
    """Ensure every bill has normalized lobbying_principals/lobbying_count/lobbying_url."""
    by_bill: dict[str, list[dict[str, str]]] = {}
    for rec in lobbying:
        pname = rec.get("principal_name") or rec.get("title") or ""
        if not pname:
            continue
        positions = rec.get("positions") or {}
        for bl in rec.get("bills") or []:
            key = _extract_bill_key(bl)
            if not key:
                continue
            by_bill.setdefault(key, []).append({
                "name": pname,
                "position": positions.get(bl, "Undisclosed"),
                "url": rec.get("url", ""),
            })
    for b in bills:
        bkey = _extract_bill_key(b.get("bill_number") or b.get("title", ""))
        existing = b.get("lobbying_principals") or []
        merged: dict[str, dict[str, str]] = {e["name"].lower(): e for e in existing if e.get("name")}
        for hit in by_bill.get(bkey, []):
            merged.setdefault(hit["name"].lower(), hit)
        b["lobbying_principals"] = list(merged.values())
        b["lobbying_count"] = len(b["lobbying_principals"])
        if bkey and not b.get("lobbying_url"):
            b["lobbying_url"] = f"https://lobbying.wi.gov/What/BillInformation/{session}/BillKey/REG{bkey}"


_FOCUS_AGENCY_KEYWORDS: dict[str, list[str]] = {
    "DOA/DET": ["administration", "information policy", "technology", "cyber", "broadband", "government operations", "procurement", "state building"],
    "DHS": ["health", "medicaid", "human services", "aging", "mental health", "long-term care", "children and families"],
    "DWD": ["workforce", "labor", "unemployment", "economic development", "jobs", "regulatory licensing"],
    "DOT": ["transportation", "highway", "motor vehicle", "dmv", "infrastructure", "rail"],
    "ETF": ["retirement", "employee trust", "pensions", "state employees"],
    "DCF": ["children", "families", "child care", "adoption", "youth"],
    "UW System": ["universit", "higher education", "uw ", "college", "education", "student"],
}


def _tag_official_committees(committees: list[dict[str, str]], tag_map: dict[str, list[str]]) -> list[str]:
    joined = " ".join(c.get("name", "") for c in committees).lower()
    tags = [tag for tag, terms in tag_map.items() if any(t.lower() in joined for t in terms)]
    for ag, kws in _FOCUS_AGENCY_KEYWORDS.items():
        if any(kw in joined for kw in kws):
            tags.append(ag)
    return sorted(set(tags))


def _clean_legislator_name(raw_name: str) -> str:
    """Strip trailing party/district/title noise and normalize 'Last, First' to 'First Last'."""
    s = re.sub(r"\s+", " ", str(raw_name or "")).strip()
    s = re.sub(r"^(?:Senator|State Senator|Sen\.|Representative|State Representative|Rep\.)\s+", "", s, flags=re.IGNORECASE)
    # Strip trailing parenthetical like "(R - New Berlin)" or "(D - 20)"
    s = re.sub(r"\s*\([^)]{1,45}\)\s*$", "", s).strip()
    s = re.sub(r"\s*[-–|]\s*(?:Wisconsin|WI|Senate|Assembly|District|Dist\.?)\b.*$", "", s, flags=re.IGNORECASE).strip()
    s = re.sub(r"\s*[-–|]\s*(?:Republican|Democrat(?:ic)?|Independent|R|D|I)\s*$", "", s, flags=re.IGNORECASE).strip()
    # Strip leading "Last, First" comma pattern safely (avoiding suffixes like Jr./III)
    m_lf = re.match(r"^([A-Za-z][A-Za-z'\-\s]{1,30}),\s*([A-Za-z][A-Za-z'.\-\s]{1,30})$", s)
    if m_lf and m_lf.group(2).strip().rstrip(".").lower() not in ("jr", "sr", "ii", "iii", "iv"):
        s = f"{m_lf.group(2).strip()} {m_lf.group(1).strip()}"
    return s.strip(" ,;-|•▸►")


def _fallback_name_from_email(email: str) -> str:
    """Last-resort name fallback strictly for Sen.Last@ / Rep.Last@ office addresses (never staff emails)."""
    m = re.match(r"^(?:Sen|Rep)\.([A-Za-z][A-Za-z'-]{1,30})@legis\.wisconsin\.gov$", str(email or "").strip(), re.IGNORECASE)
    if m:
        last = m.group(1)
        if last.lower() not in _INVALID_OFFICIAL_NAMES:
            return last.title()
    return ""


def _extract_card_container(anchor: Any, chamber: str = "") -> Any:
    """Walk up to the tightest enclosing single-legislator card/row without climbing over multiple legislators."""
    id_pat = re.compile(rf"/legislators/{chamber.lower()}/(\d+)", re.IGNORECASE) if chamber else re.compile(r"/legislators/(?:senate|assembly)/(\d+)", re.IGNORECASE)
    cur = anchor
    best = getattr(anchor, "parent", anchor)
    for _ in range(5):
        parent = getattr(cur, "parent", None)
        if not parent or getattr(parent, "name", "") in ("body", "html", "[document]", "main", "table", "tbody", "ul", "ol"):
            break
        ids_in_parent = set()
        for a in parent.find_all("a", href=True):
            m = id_pat.search(a["href"])
            if m:
                ids_in_parent.add(m.group(1))
        if len(ids_in_parent) > 1:
            break
        best = parent
        if parent.name in ("li", "tr", "article"):
            return parent
        cls = " ".join(parent.get("class") or []).lower()
        if any(k in cls for k in ("card", "member", "legislator", "person", "item", "profile", "listing", "col-", "box-content", "bio")):
            return parent
        cur = parent
    return best


def _extract_name_from_card(card: Any, anchors: list[Any]) -> str:
    """Strictly parse real legislator names from official listing card HTML (never guessing from email)."""
    # 1. Dedicated name/heading elements inside card
    for sel in ("h1", "h2", "h3", "h4", "h5", ".name", ".legislator-name", ".member-name", ".memberName", ".info strong", "strong", "b", "td.name", "span.name", "p.name", "div.name"):
        for el in card.select(sel):
            cand = _clean_legislator_name(el.get_text(" ", strip=True))
            if is_valid_official_name(cand) and not re.match(r"^(?:District|Dist\.?|Room|Madison|Email|Phone|Party)\b", cand, re.IGNORECASE):
                return cand
    # 2. Any anchor pointing to this legislator whose text or title/aria-label is NOT boilerplate
    for a in anchors:
        cand = _clean_legislator_name(a.get_text(" ", strip=True))
        if is_valid_official_name(cand):
            return cand
        for attr in ("title", "aria-label"):
            acand = _clean_legislator_name(a.get(attr, ""))
            if is_valid_official_name(acand):
                return acand
    # 3. Any short span/p/div line directly containing "Name (R/D - ...)" or "Last, First"
    for line in re.split(r"[\r\n]+", card.get_text("\n", strip=True)):
        line = re.sub(r"\s+", " ", line).strip()
        if not line or "@" in line or re.search(r"\d{3}[-.)\s]\d{3}[-.\s]\d{4}", line):
            continue
        if re.match(r"^(?:District|Dist\.?|Room|Madison|State Capitol|PO Box|Office|Phone|Email|Fax|Details|Committee)", line, re.IGNORECASE):
            continue
        # Only accept if it clearly looks like a person name (2-4 capitalized words, optional party/district suffix)
        cand = _clean_legislator_name(line)
        if is_valid_official_name(cand) and re.match(r"^[A-Z][a-z'\-]+(?:\s+[A-Z][a-z'.\-]+){1,3}$", cand):
            return cand
    return ""


def _extract_committees_from_soup(node: Any, tag_map: dict[str, list[str]]) -> list[dict[str, str]]:
    comms: list[dict[str, str]] = []
    seen_c: set[str] = set()
    for a in node.find_all("a", href=True):
        href_l = a["href"].lower()
        if "/committees/" not in href_l:
            continue
        cname = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
        if not cname or len(cname) < 4 or cname.lower() in ("committees", "joint", "senate", "assembly"):
            continue
        if cname.lower() in seen_c:
            continue
        seen_c.add(cname.lower())
        ctx = extract_row_context(a)
        ctx_l = ctx.lower()
        if "co-chair" in ctx_l or "cochair" in ctx_l:
            role = "Co-Chair"
        elif "vice chair" in ctx_l or "vice-chair" in ctx_l:
            role = "Vice Chair"
        elif "chair" in ctx_l:
            role = "Chair"
        else:
            role = "Member"
        comms.append({"name": cname[:120], "role": role})
    return comms


def _parse_legislator_directory(html_bytes: bytes, base_url: str, chamber: str, tag_map: dict[str, list[str]] | None = None) -> list[dict[str, Any]]:
    """Parse docs.legis.wisconsin.gov/{session}/legislators/(senate|assembly) listing page accurately."""
    results: list[dict[str, Any]] = []
    if BeautifulSoup is None:
        return results
    tag_map = tag_map or {}
    soup = BeautifulSoup(html_bytes, "html.parser")
    id_re = re.compile(rf"/legislators/{chamber.lower()}/(\d+)", re.IGNORECASE)

    # Group ALL anchors referencing each legislator URL (so a leading "Details" link never shadows the real name!)
    grouped: dict[str, list[Any]] = {}
    for a in soup.find_all("a", href=True):
        href = urljoin(base_url, a["href"]).split("#")[0]
        if not id_re.search(href):
            continue
        grouped.setdefault(href, []).append(a)

    for href, anchors in grouped.items():
        card = _extract_card_container(anchors[0], chamber=chamber)
        ctx = re.sub(r"\s+", " ", card.get_text(" ", strip=True))
        card_classes = " ".join(card.get("class") or [])

        name = _extract_name_from_card(card, anchors)
        # Prefer explicit mailto: link inside card, falling back to text regex
        email = ""
        mailto_a = card.find("a", href=re.compile(r"^mailto:", re.IGNORECASE))
        if mailto_a:
            em_raw = mailto_a["href"].split(":", 1)[1].split("?")[0].strip()
            if "@legis.wisconsin.gov" in em_raw.lower():
                email = em_raw
        if not email:
            email_m = re.search(r"[\w.+-]+@legis\.wisconsin\.gov", ctx, re.IGNORECASE)
            email = email_m.group(0) if email_m else ""

        # Strictly parse real names from official HTML (never fabricate from email addresses!)
        if not is_valid_official_name(name):
            name = ""

        party = normalize_party(ctx) or normalize_party(card_classes)
        if not party:
            p_m = re.search(r"\b([RDI])\s*[-–]\s*[A-Za-z0-9]", ctx)
            if p_m:
                party = p_m.group(1).upper()

        dist_m = (
            re.search(r"(?:District|Dist\.?)[\s#:]*(\d{1,3})", ctx, re.IGNORECASE)
            or re.search(r"\b(\d{1,3})(?:st|nd|rd|th)\s+(?:Assembly|Senate)?\s*District\b", ctx, re.IGNORECASE)
            or re.search(r"\b(?:AD|SD)\s*#?\s*(\d{1,3})\b", ctx, re.IGNORECASE)
        )
        dist_val = dist_m.group(1) if dist_m else ""

        # Prefer explicit tel: link inside card, falling back to text regex
        phone_madison = ""
        tel_a = card.find("a", href=re.compile(r"^tel:", re.IGNORECASE))
        if tel_a:
            pm = re.search(r"\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}", tel_a.get_text(" ", strip=True) or tel_a["href"])
            if pm:
                phone_madison = pm.group(0)
        if not phone_madison:
            phone_m = re.search(r"\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}", ctx)
            phone_madison = phone_m.group(0) if phone_m else ""

        comms = _extract_committees_from_soup(card, tag_map)
        focus_tags = _tag_official_committees(comms, tag_map) if comms else []
        li_query = name if is_valid_official_name(name) else f"{chamber} District {dist_val}".strip()

        results.append({
            "id": f"leg-{chamber.lower()}-{dist_val if dist_val else len(results)+1}",
            "name": name,
            "official_type": "Legislator",
            "chamber": chamber,
            "party": party,
            "district": dist_val,
            "agency": "Wisconsin Legislature",
            "title": "State Senator" if chamber == "Senate" else "State Representative",
            "email": email,
            "phone_madison": phone_madison,
            "phone_district": "",
            "office": "",
            "staff": [],
            "committees": comms[:12],
            "term_info": "",
            "focus_tags": focus_tags,
            "related_items": [],
            "linkedin_search_url": _linkedin_search_url(li_query, f"Wisconsin {chamber}"),
            "url": href,
            "data_origin": "live",
        })
    return results


def _enrich_legislator_profile(leg: dict[str, Any], html_bytes: bytes, tag_map: dict[str, list[str]]) -> None:
    if BeautifulSoup is None:
        return
    soup = BeautifulSoup(html_bytes, "html.parser")
    text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))

    # Upgrade name if missing/invalid or generic placeholder
    cur_name = leg.get("name", "")
    if not is_valid_official_name(cur_name) or "Member #" in cur_name or "Legislator" == cur_name.split()[-1]:
        cand = ""
        for sel in ("h1", "h2", ".legislator-name", ".member-name"):
            el = soup.select_one(sel)
            if el:
                c = _clean_legislator_name(el.get_text(" ", strip=True))
                if is_valid_official_name(c):
                    cand = c
                    break
        if not cand and soup.title:
            c = _clean_legislator_name(soup.title.get_text(" ", strip=True))
            if is_valid_official_name(c):
                cand = c
        if cand:
            leg["name"] = cand
            leg["linkedin_search_url"] = _linkedin_search_url(cand, f"Wisconsin {leg.get('chamber', '')}")

    # Upgrade party if missing
    if not leg.get("party"):
        p_text = (soup.title.get_text(" ", strip=True) if soup.title else "") + " " + text[:1200]
        leg["party"] = normalize_party(p_text)

    if not leg.get("email"):
        em = re.search(r"[\w.+-]+@legis\.wisconsin\.gov", text, re.IGNORECASE)
        if em:
            leg["email"] = em.group(0)
    phones = re.findall(r"\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}", text)
    if phones and not leg.get("phone_madison"):
        leg["phone_madison"] = phones[0]
    if len(phones) > 1 and not leg.get("phone_district"):
        leg["phone_district"] = phones[1]
    room_m = re.search(r"(Room\s+\d+[A-Z]?\s+(?:North|South|East|West)?\s*(?:State Capitol)?)", text, re.IGNORECASE)
    if room_m:
        leg["office"] = room_m.group(1).strip()
    term_m = re.search(r"(Elected|First elected|Serving since|Term start)[^.]{0,60}", text, re.IGNORECASE)
    if term_m:
        leg["term_info"] = term_m.group(0).strip()

    comms = _extract_committees_from_soup(soup, tag_map)
    if comms:
        leg["committees"] = comms[:12]
        leg["focus_tags"] = _tag_official_committees(comms, tag_map)


def build_seeded_executive_officials(config: dict[str, Any]) -> list[dict[str, Any]]:
    """Verified public executive/constitutional & focus-agency directory contacts."""
    rows = [
        ("exec-gov", "Office of the Governor", "Governor", "Executive", "https://evers.wi.gov/", ["Executive", "Budget"]),
        ("exec-ltgov", "Office of the Lieutenant Governor", "Lieutenant Governor", "Executive", "https://ltgov.wi.gov/", ["Executive"]),
        ("exec-ag", "Wisconsin Department of Justice", "Attorney General", "Executive", "https://www.doj.state.wi.us/", ["Executive", "Cybersecurity"]),
        ("exec-doa-sec", "Kathy Blumenfeld", "Secretary, DOA", "DOA/DET", "https://doa.wi.gov/Pages/AboutDOA/ContactUs.aspx", ["DOA/DET", "Budget", "Procurement"]),
        ("exec-det-cio", "Trina Zanow", "State Chief Information Officer (DET)", "DOA/DET", "https://det.wi.gov/Pages/Senior-Leadership.aspx", ["DOA/DET", "IT/Tech"]),
        ("exec-det-ciso", "Bill Brinkley", "State Chief Information Security Officer (DET)", "DOA/DET", "https://det.wi.gov/Pages/Senior-Leadership.aspx", ["DOA/DET", "IT/Tech", "Cybersecurity"]),
        ("exec-dhs", "DHS Secretary's Office", "Agency Leadership Directory", "DHS", "https://www.dhs.wisconsin.gov/aboutdhs/index.htm", ["DHS", "Health"]),
        ("exec-dwd", "DWD Secretary's Office", "Agency Leadership Directory", "DWD", "https://dwd.wisconsin.gov/dwd/secretary/", ["DWD", "Workforce"]),
        ("exec-dot", "WisDOT Secretary's Office", "Agency Leadership Directory", "DOT", "https://wisconsindot.gov/Pages/about-wisdot/who-we-are/sec-office/default.aspx", ["DOT", "Transportation"]),
        ("exec-etf", "ETF Secretary's Office", "Agency Leadership Directory", "ETF", "https://etf.wi.gov/about-etf", ["ETF", "IT/Tech"]),
        ("exec-dcf", "DCF Secretary's Office", "Agency Leadership Directory", "DCF", "https://dcf.wisconsin.gov/about", ["DCF", "Health"]),
        ("exec-uws", "Universities of Wisconsin Administration", "Leadership Directory", "UW System", "https://www.wisconsin.edu/about-the-uw-system/", ["UW System", "Universities"]),
    ]
    out: list[dict[str, Any]] = []
    for oid, name, title, agency, url, tags in rows:
        out.append({
            "id": oid,
            "name": name,
            "official_type": "Executive / Agency",
            "chamber": "Executive",
            "party": "",
            "district": "",
            "agency": agency,
            "title": title,
            "email": "",
            "phone_madison": "(608) 266-1741" if oid == "exec-doa-sec" else ("(608) 261-7750" if oid == "exec-det-cio" else ("(608) 712-2376" if oid == "exec-det-ciso" else "")),
            "phone_district": "",
            "office": "101 E. Wilson St., Madison, WI" if agency == "DOA/DET" else "Madison, WI",
            "staff": [],
            "committees": [],
            "term_info": "",
            "focus_tags": tags,
            "related_items": [],
            "linkedin_search_url": _linkedin_search_url(name, f"Wisconsin {agency}"),
            "url": url,
            "data_origin": "seeded_sample",
        })
    return out


def scrape_officials(
    config: dict[str, Any],
    bills: list[dict[str, Any]] | None = None,
    fetch_profiles: bool = True,
    cache_data: dict[str, Any] | None = None,
    refresh_officials: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Scrape all 132 WI legislators with 7-day profile cache reuse, 90s wall-clock budget, and short sub-request timeouts."""
    sources = config["sources"]
    net = config.get("network", {})
    session = config.get("primary_session", "2025")
    tag_map = config.get("focus_committee_tags", {})
    max_profiles = int(net.get("officials_max_profiles", 132))
    budget_sec = float(net.get("officials_budget_sec", 90))
    max_age_days = int(net.get("officials_cache_max_age_days", 7))
    sen_url = sources.get("legislators_senate_url_template", "https://docs.legis.wisconsin.gov/{session}/legislators/senate").format(session=session)
    asm_url = sources.get("legislators_assembly_url_template", "https://docs.legis.wisconsin.gov/{session}/legislators/assembly").format(session=session)
    kw = _net_kwargs(config)
    sub_kw = _sub_net_kwargs(config)

    status = make_status("WI Officials CRM (Legislators + Exec)", sen_url, "legislator_dirs+cached_profiles_7d+budget_90s")
    officials: list[dict[str, Any]] = []
    errors: list[str] = []

    cached_by_url = {r.get("url"): r for r in ((cache_data or {}).get("officials") or []) if r.get("url")}
    cache_fresh = (not refresh_officials) and is_officials_cache_fresh(cache_data or {}, max_age_days=max_age_days)

    for chamber, url in [("Senate", sen_url), ("Assembly", asm_url)]:
        ok, code, raw, err = fetch_url(url, **kw)
        status["http_status"] = code or status["http_status"]
        if ok:
            status["ok"] = True
            legs = _parse_legislator_directory(raw, url, chamber, tag_map=tag_map)
            status["raw_links_found"] += len(legs)
            officials.extend(legs)
        elif err:
            errors.append(f"{chamber}: {err}")

    if cache_fresh and officials:
        _log(f"  [officials] reusing cached profile details (<{max_age_days}d old); pass --refresh-officials to force re-scrape")
        for leg in officials:
            c = cached_by_url.get(leg["url"])
            if c:
                if not is_valid_official_name(leg.get("name", "")) and is_valid_official_name(c.get("name", "")):
                    leg["name"] = c["name"]
                for field in ("party", "email", "phone_madison", "phone_district", "office", "staff", "committees", "term_info", "focus_tags"):
                    if c.get(field) and not leg.get(field):
                        leg[field] = c[field]
        status["strategy"] = "legislator_dirs+cached_profiles_reused"
    elif fetch_profiles and officials:
        t0 = time.monotonic()
        enriched = 0
        budget_hit = False
        for idx, leg in enumerate(officials[:max_profiles], 1):
            if (time.monotonic() - t0) >= budget_sec:
                budget_hit = True
                _log(f"  [officials] hit {budget_sec:.0f}s budget after {enriched} profiles; preserving cached details for remaining")
                # preserve cached fields for remaining legislators
                for rem in officials[idx - 1:]:
                    c = cached_by_url.get(rem["url"])
                    if c:
                        for field in ("party", "email", "phone_madison", "phone_district", "office", "staff", "committees", "term_info", "focus_tags"):
                            if c.get(field) and not rem.get(field):
                                rem[field] = c[field]
                break
            p_ok, _, p_raw, _ = fetch_url(leg["url"], **sub_kw)
            if p_ok:
                _enrich_legislator_profile(leg, p_raw, tag_map)
                enriched += 1
            if idx % 20 == 0:
                _log(f"  [officials] enriched {idx}/{min(len(officials), max_profiles)} profiles ({time.monotonic() - t0:.1f}s / {budget_sec:.0f}s budget)")
        if budget_hit:
            errors.append(f"Profile enrichment stopped cleanly at {budget_sec:.0f}s budget ({enriched} refreshed)")

    if officials:
        officials.extend(build_seeded_executive_officials(config))

    leg_rows = [o for o in officials if o.get("official_type") == "Legislator"]
    valid_name_count = sum(1 for o in leg_rows if is_valid_official_name(o.get("name", "")))
    status["valid_name"] = valid_name_count
    status["valid_name_count"] = valid_name_count
    status["legislator_count"] = len(leg_rows)
    _log(f"  [officials] parsed {len(leg_rows)} legislators (valid_name={valid_name_count}/{len(leg_rows)})")
    status["matched_count"] = status["count"] = len(officials)
    status["error"] = "; ".join(errors[:3])
    return officials, status



_MONTH_MAP = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6,
    "jul": 7, "july": 7, "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}
_ISO_DATE_RE = re.compile(r"\b(20\d{2})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])\b")
_SLASH_DATE_RE = re.compile(r"\b(0?[1-9]|1[0-2])/(0?[1-9]|[12]\d|3[01])/(20\d{2}|\d{2})\b")
_WORD_DATE_RE = re.compile(
    r"\b(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t|tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?\s+(\d{1,2})(?:,\s*(20\d{2}))?\b",
    re.IGNORECASE,
)
_TIME_RE = re.compile(r"\b(\d{1,2}:\d{2}\s*(?:a\.m\.|p\.m\.|AM|PM|am|pm))(?!\w)", re.IGNORECASE)


def extract_date_time(text: str, default_year: int | None = None) -> tuple[str, str]:
    """Extract normalized ISO date (YYYY-MM-DD) and optional time string from title/snippet."""
    s = str(text or "")
    yr_default = default_year or dt.date.today().year
    iso_date = ""
    m = _ISO_DATE_RE.search(s)
    if m:
        iso_date = m.group(0)
    else:
        m = _SLASH_DATE_RE.search(s)
        if m:
            mo, dy, yr = int(m.group(1)), int(m.group(2)), int(m.group(3))
            if yr < 100:
                yr += 2000
            try:
                iso_date = dt.date(yr, mo, dy).isoformat()
            except ValueError:
                pass
        else:
            m = _WORD_DATE_RE.search(s)
            if m:
                mo = _MONTH_MAP.get(m.group(1).lower().rstrip("."), 0)
                dy = int(m.group(2))
                yr = int(m.group(3)) if m.group(3) else yr_default
                if mo:
                    try:
                        iso_date = dt.date(yr, mo, dy).isoformat()
                    except ValueError:
                        pass
    tm = _TIME_RE.search(s)
    time_str = re.sub(r"\s+", " ", tm.group(1).upper().replace(".", "")).strip() if tm else ""
    return iso_date, time_str


def classify_calendar_category(section: str, item: dict[str, Any]) -> str:
    txt = f"{item.get('title', '')} {item.get('status', '')} {item.get('summary', '')}".lower()
    if section == "lfb_motions" or any(k in txt for k in ("jfc", "joint committee on finance", "budget motion", "lfb", "s. 13.10")):
        return "JFC / Budget"
    if section == "executive_actions" or any(k in txt for k in ("veto", "enacted", "governor", "signed", "wisconsin act")):
        return "Executive Action"
    if section == "admin_rules" or any(k in txt for k in ("clearinghouse rule", "admin rule", "ch. 227", "deadline", "comment period")):
        return "Admin Rule / Deadline"
    if any(k in txt for k in ("hearing", "committee", "executive session", "briefing")):
        return "Committee Hearing"
    if any(k in txt for k in ("floor", "insession", "assembly calendar", "senate calendar", "session")):
        return "Floor Session"
    return "Committee Hearing"


def normalize_calendar_fields(data_sections: dict[str, list[dict[str, Any]]]) -> None:
    """Attach reliable ISO date, optional time, and calendar_category across calendar-relevant feeds."""
    for section in ("daybook", "lfb_motions", "executive_actions", "admin_rules"):
        for item in data_sections.get(section) or []:
            raw_text = f"{item.get('date', '')} {item.get('title', '')} {item.get('summary', '')}"
            parsed_date, parsed_time = extract_date_time(raw_text)
            if parsed_date:
                item["date"] = parsed_date
            elif item.get("date"):
                d_only, _ = extract_date_time(str(item["date"]))
                item["date"] = d_only  # blank out unparseable strings so UI groups them under Undated
            if parsed_time and not item.get("time"):
                item["time"] = parsed_time
            item.setdefault("time", "")
            item["calendar_category"] = classify_calendar_category(section, item)






CABINET_FILLED_STATUSES = (
    "announced", "carryover", "named", "confirmed", "appointed", "acting", "filled", "nominated",
)


def compute_cabinet_summary(cabinet_tracker: list[dict[str, Any]] | None) -> dict[str, int]:
    """Single source of truth for cabinet seat counts across UI badge, tab header, and Auggie prose."""
    rows = cabinet_tracker or []
    filled = 0
    announced = 0
    carryover = 0
    for c in rows:
        st = str(c.get("status") or "").strip().lower()
        if st in CABINET_FILLED_STATUSES:
            filled += 1
        if st == "announced":
            announced += 1
        elif st == "carryover":
            carryover += 1
    total = len(rows)
    return {
        "total": total,
        "filled": filled,
        "pending": max(0, total - filled),
        "announced": announced,
        "carryover": carryover,
    }


AUGGIE_KOWALSKI_PROMPT = """
Role & Persona:
You are Auggie Kowalski, a sharp-eyed, goofy, deeply observant Wisconsin columnist (the Dairy State's answer to Dan Neil): dazzling, playful vocabulary, killer rhythm, allergic to stiff bureaucratic language, smashing high-brow wit against low-brow Midwest reality, with passing nods to a Friday fish fry.

Golden Rule 1 (NEVER talk about the plumbing):
Absolutely NO mention of "data collection," "scraped," "feeds," "databases," "algorithms," "prompts," "live records," or "Dial X/10" anywhere inside the article prose. Keep every trace of technical plumbing out of the column.

Golden Rule 2 (Trace the food chain):
Connect The Spark (bill, motion, or action introduced or passed) -> The Follow-Through (Governor and cabinet putting it into motion) -> The Wallet (where real money goes and who feels it in Green Bay, Eau Claire, or Milwaukee).

Golden Rule 3 (Explain the Why & What):
Translate legalese and Capitol shorthand into plain, punchy English.

Tone:
Dan Neil cadence. NO car, automotive, racing, or mechanical metaphors. Light, authentic Wisconsin flavor (no "ya der hey" cartoon accent). Zero filler ("In this article..."). Zero em-dashes.

Output Structure:
- Headline (punchy, clever, slightly cheeky)
- The Story (short, snappy, cohesive paragraphs flowing from the Capitol down to the checkbook)
- The Bottom Line (one sharp, funny closing sentence: who won, who paid, what to watch next)
""".strip()

_PLUMBING_BAN_RE = re.compile(
    r"\b(data\s+collection|scraped?|scraping|feeds?|databases?|algorithms?|prompts?|live\s+records?|records?|dial\s+\d+/10|playwright|blazor|api\s+call|json)\b",
    re.IGNORECASE,
)


def _chicago_tz() -> dt.tzinfo:
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo("America/Chicago")
    except Exception:
        return dt.timezone(dt.timedelta(hours=-6))


def _fmt_chicago_time(ts: dt.datetime) -> str:
    local = ts.astimezone(_chicago_tz())
    tz_abbr = local.tzname() or "CST"
    return f"{local.strftime('%I:%M %p').lstrip('0')} {tz_abbr}"


def _clean_auggie_text(s: Any) -> str:
    txt = re.sub(r"\s+", " ", str(s or "")).strip()
    txt = txt.replace("\u2014", ", ").replace("\u2013", "-")
    txt = re.sub(r"\s*--\s*", ", ", txt)
    txt = re.sub(r",\s*,", ",", txt)
    return txt.strip(" ,")


def _strip_plumbing_terms(text: str) -> str:
    """Safety net ensuring zero plumbing jargon slips into Auggie Kowalski prose."""
    out = _clean_auggie_text(text)
    out = re.sub(r"\bdata\s+collection\b", "Capitol paperwork", out, flags=re.IGNORECASE)
    out = re.sub(r"\bscraped?\b|\bscraping\b", "pulled", out, flags=re.IGNORECASE)
    out = re.sub(r"\bfeeds?\b", "dispatches", out, flags=re.IGNORECASE)
    out = re.sub(r"\bdatabases?\b", "dockets", out, flags=re.IGNORECASE)
    out = re.sub(r"\balgorithms?\b", "ledger math", out, flags=re.IGNORECASE)
    out = re.sub(r"\bprompts?\b", "notes", out, flags=re.IGNORECASE)
    out = re.sub(r"\blive\s+records?\b|\brecords?\b", "items", out, flags=re.IGNORECASE)
    out = re.sub(r"\bDial\s+\d+/10:?\s*", "", out, flags=re.IGNORECASE)
    out = re.sub(r"\bplaywright\b|\bblazor\b|\bjson\b", "", out, flags=re.IGNORECASE)
    return re.sub(r"\s{2,}", " ", out).strip()


def _live_items_only(rows: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    return [r for r in (rows or []) if "seed" not in str(r.get("data_origin") or "").lower()]


def _item_fingerprint(section: str, row: dict[str, Any]) -> str:
    ident = str(
        row.get("id")
        or row.get("bill_number")
        or row.get("notice_id")
        or row.get("meeting_id")
        or row.get("url")
        or row.get("title")
        or ""
    ).strip().lower()
    title = str(row.get("title") or row.get("principal_name") or row.get("name") or "").strip().lower()[:90]
    return f"{section}:{ident}|{title}"


def _collect_live_fingerprints(sections: dict[str, list[dict[str, Any]]]) -> dict[str, dict[str, str]]:
    """Map fingerprint -> concise metadata for all live content items relevant to Auggie's column."""
    out: dict[str, dict[str, str]] = {}
    tracked = (
        "governor_updates", "budget_requests", "lfb_motions", "bills",
        "executive_actions", "admin_rules", "solicitations", "public_notices",
        "daybook", "public_meetings",
    )
    for sec in tracked:
        for r in _live_items_only(sections.get(sec)):
            title = _clean_auggie_text(r.get("title") or r.get("principal_name") or r.get("name") or "")
            if not title:
                continue
            fp = _item_fingerprint(sec, r)
            out[fp] = {
                "section": sec,
                "title": title[:140],
                "date": _clean_auggie_text(r.get("date") or ""),
                "url": str(r.get("url") or ""),
            }
    return out


_LAST_GEMINI_STATUS: dict[str, Any] = {"daily": "not_called", "special": "not_called"}


def _generate_auggie_with_gemini(context_summary: str) -> dict[str, Any] | None:
    """Optional Gemini API hook when GEMINI_API_KEY is configured; logs exact errors instead of swallowing them."""
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        _LAST_GEMINI_STATUS["daily"] = "skipped: GEMINI_API_KEY missing"
        return None
    if requests is None:
        _LAST_GEMINI_STATUS["daily"] = "skipped: requests missing"
        return None
    _gemini_model = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
    endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{_gemini_model}:generateContent?key={api_key}"
    payload = {
        "contents": [{
            "parts": [{
                "text": (
                    f"{AUGGIE_KOWALSKI_PROMPT}\n\n"
                    "STRICT RULES: Never use generic filler (no 'passing nod over morning coffee', "
                    "'ripples quietly from Madison out to Green Bay', or 'where Wisconsin government reveals its shape'). "
                    "Cite exact names, bill numbers, dollar figures, and dates from the facts below.\n\n"
                    "Return strict JSON with keys: headline (string), story_paragraphs (array of 3 to 5 crisp strings), "
                    "bottom_line (string). Use ONLY the facts below:\n\n"
                    f"{context_summary[:12000]}"
                )
            }]
        }],
        "generationConfig": {"temperature": 0.65, "maxOutputTokens": 4096, "responseMimeType": "application/json"},
    }
    try:
        resp = requests.post(endpoint, json=payload, timeout=45)
        if resp.status_code != 200:
            err_snip = (resp.text or "")[:220].replace("\n", " ")
            msg = f"HTTP {resp.status_code}: {err_snip}"
            _LAST_GEMINI_STATUS["daily"] = msg
            _log(f"  [gemini-daily] {msg}")
            return None
        cand = ((resp.json().get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
        raw_txt = str(cand[0].get("text") or "").strip() if cand else ""
        if not raw_txt:
            _LAST_GEMINI_STATUS["daily"] = "HTTP 200 but empty text candidate"
            _log("  [gemini-daily] HTTP 200 but empty candidate text")
            return None
        parsed = json.loads(raw_txt)
        hl = _strip_plumbing_terms(parsed.get("headline") or "")
        paras = [_strip_plumbing_terms(p) for p in (parsed.get("story_paragraphs") or []) if str(p).strip()]
        bl = _strip_plumbing_terms(parsed.get("bottom_line") or "")
        if hl and paras and bl:
            _LAST_GEMINI_STATUS["daily"] = "ok"
            return {"headline": hl, "story_paragraphs": paras[:6], "bottom_line": bl, "author_mode": "gemini_api"}
        _LAST_GEMINI_STATUS["daily"] = "HTTP 200 but missing JSON fields"
    except Exception as exc:
        msg = f"{type(exc).__name__}: {str(exc)[:180]}"
        _LAST_GEMINI_STATUS["daily"] = msg
        _log(f"  [gemini-daily] failed: {msg}")
    return None

def _compose_auggie_edition(
    sections: dict[str, list[dict[str, Any]]],
    now_utc: dt.datetime,
) -> dict[str, Any]:
    """Deterministic, plumbing-free Auggie Kowalski morning column tracing Spark -> Follow-Through -> Wallet."""
    sctx = compute_wi_session_context(now_utc)
    local_now = now_utc.astimezone(_chicago_tz())
    date_nice = local_now.strftime("%A, %B %d, %Y").replace(" 0", " ")

    gov_live = sorted(
        [r for r in _live_items_only(sections.get("governor_updates")) if not _is_junk_nav_item(r.get("title", ""), raw_href=str(r.get("url") or "https://example.org/x"), url=str(r.get("url") or ""))],
        key=lambda r: (1 if r.get("is_cabinet_change") else 0, str(r.get("date") or "")),
        reverse=True,
    )
    cab_all = sections.get("cabinet_tracker") or []
    cab_sum = compute_cabinet_summary(cab_all)
    bud_live = _live_items_only(sections.get("budget_requests"))
    lfb_live = _live_items_only(sections.get("lfb_motions"))
    bills_live = _live_items_only(sections.get("bills"))
    exec_live = _live_items_only(sections.get("executive_actions"))
    rules_live = _live_items_only(sections.get("admin_rules"))
    lob_live = _live_items_only(sections.get("lobbying"))
    sol_live = _live_items_only(sections.get("solicitations"))
    it_sols = [s for s in sol_live if s.get("is_it_related")]
    pn_live = _live_items_only(sections.get("public_notices"))
    pm_live = _live_items_only(sections.get("public_meetings"))
    db_live = _live_items_only(sections.get("daybook"))

    def _title(rows: list[dict[str, Any]], idx: int = 0) -> str:
        if len(rows) <= idx:
            return ""
        r = rows[idx]
        return _strip_plumbing_terms(r.get("title") or r.get("principal_name") or r.get("name") or "")[:120]

    def _dollar_note(rows: list[dict[str, Any]]) -> str:
        for r in rows[:8]:
            blob = f"{r.get('title', '')} {r.get('summary', '')} {r.get('amount', '')}"
            m = re.search(r"\$[\d,]+(?:\.\d+)?\s*(?:million|billion|M|B|K)?", blob, re.IGNORECASE)
            if m:
                return m.group(0)
        return ""

    top_gov = _title(gov_live, 0)
    top_bill = _title(bills_live, 0)
    top_bill_2 = _title(bills_live, 1)
    top_bud = _title(bud_live, 0)
    top_lfb = _title(lfb_live, 0)
    top_exec = _title(exec_live, 0)
    top_rule = _title(rules_live, 0)
    top_sol = _title(it_sols or sol_live, 0)
    top_pn = _title(pn_live, 0)
    top_pm = _title(pm_live, 0)
    top_db = _title(db_live, 0)
    top_dollar = _dollar_note(bud_live + lfb_live + sol_live + bills_live)

    # Optional LLM upgrade if GEMINI_API_KEY is present
    llm_ctx_lines = [
        f"Date: {date_nice} ({sctx['session_label']} session, {sctx['budget_biennium']} budget)",
        f"Cabinet chairs set: {cab_sum['filled']} of {cab_sum['total']} ({cab_sum['announced']} announced, {cab_sum['carryover']} carryover, {cab_sum['pending']} pending)",
        f"Governor/Executive headlines: {'; '.join(_title(gov_live, i) for i in range(min(3, len(gov_live)))) or 'None'}",
        f"Bills: {'; '.join(_title(bills_live, i) for i in range(min(3, len(bills_live)))) or 'None'}",
        f"Executive actions: {top_exec or 'None'}",
        f"Budget requests: {'; '.join(_title(bud_live, i) for i in range(min(3, len(bud_live)))) or 'None'}",
        f"LFB/JFC motions: {top_lfb or 'None'}",
        f"Admin rules: {top_rule or 'None'}",
        f"Lobbying principals active: {len(lob_live)}",
        f"Procurement/RFPs: {top_sol or 'None'} (IT-focused: {len(it_sols)})",
        f"Public notices: {top_pn or 'None'}",
        f"Upcoming meetings/daybook: {top_db or top_pm or 'None'}",
    ]
    llm_out = _generate_auggie_with_gemini("\n".join(llm_ctx_lines))
    if llm_out:
        return llm_out

    # Headline (punchy, clever, zero plumbing, zero car metaphors)
    if top_gov:
        headline = f"Madison Moves the Furniture: {top_gov[:76]}"
    elif top_bud:
        headline = f"Follow the Checkbook: {top_bud[:78]}"
    elif top_bill:
        headline = f"Capitol Paperwork With Teeth: {top_bill[:74]}"
    else:
        headline = f"Quiet Hallways, Sharp Pencils Under the {sctx['session_label']} Dome"
    headline = _strip_plumbing_terms(headline)

    # Paragraph 1: The Spark
    if top_bill and top_bill_2:
        p1 = (
            f"Under the limestone rotunda this {date_nice}, the opening volley comes straight from the legislative floor: "
            f"{top_bill}, shadowed closely by {top_bill_2}. "
            + (f"Throw in {top_exec} on the executive ledger, and " if top_exec else "")
            + f"suddenly a sleepy morning in Madison has the unmistakable aroma of fresh ink and Friday night fish fry politics."
        )
    elif top_bill:
        p1 = (
            f"Madison woke up to a brisk bit of paperwork on {date_nice}, led by {top_bill}. "
            + (f"Alongside {top_exec}, lawmakers are setting the tone for the {sctx['session_label']} session with polite smiles and sharpened elbows." if top_exec else f"It is early yet in the {sctx['session_label']} session, when every proposal sounds harmless until someone actually reads footnote four.")
        )
    else:
        p1 = f"Madison opened on {date_nice} with a hushed rotunda and plenty of coffee refills, keeping the {sctx['session_label']} session simmering just below a boil."

    # Paragraph 2: The Follow-Through (Governor & Cabinet)
    if top_gov:
        p2 = (
            f"Across the hall, the real choreography is the follow-through. {top_gov} leads today's executive docket, "
            f"with {cab_sum['filled']} of {cab_sum['total']} cabinet chairs now spoken for. "
            + (f"Meanwhile, administrative rule writers quietly floated {top_rule}, which is Capitol shorthand for turning a headline into an actual Tuesday morning instruction manual." if top_rule else "Every empty chair left in that lineup is a polite reminder that Madison loves suspense almost as much as a supper club relish tray.")
        )
    else:
        p2 = (
            f"In the Governor's wing, {cab_sum['filled']} of {cab_sum['total']} cabinet chairs are accounted for while agency staff sort through the day's marching orders. "
            + (f"Keep half an eye on {top_rule}, because rules written in tiny type always outlive the press release." if top_rule else "Quiet days in the executive wing rarely stay quiet for long.")
        )

    # Paragraph 3: The Wallet (Money & Real People in WI)
    money_bits = []
    if top_bud:
        money_bits.append(f"DOA's {sctx['budget_biennium']} budget wish list puts {top_bud} near the front of the line")
    if top_lfb:
        money_bits.append(f"the Fiscal Bureau is weighing {top_lfb}")
    if top_sol:
        money_bits.append(f"state buyers have {top_sol} on the street")
    if top_dollar:
        money_bits.append(f"with headline figures like {top_dollar} already circling the table")
    if money_bits:
        p3 = (
            "Now follow the wallet, because rhetoric is free and Wisconsin pays for everything in real dollars from Green Bay to Eau Claire to Milwaukee: "
            + "; ".join(money_bits)
            + ". Whether that shows up as a smoother web portal or one more line item in a county clerk's binder depends entirely on who holds the red pen when the caucus doors swing shut."
        )
    else:
        p3 = (
            f"When the speeches settle, the checkbook always gets the last word across Green Bay, Eau Claire, and Milwaukee. "
            f"No major new spending surprise broke cover before press time for the {sctx['budget_biennium']} cycle, which gives taxpayers a brief breather before the next round of agency math lands."
        )

    # Paragraph 4: Watchlist / Public Arena
    watch_bits = []
    if top_pn:
        watch_bits.append(f"public notice {top_pn}")
    if top_pm:
        watch_bits.append(f"board meeting {top_pm}")
    elif top_db:
        watch_bits.append(f"upcoming hearing {top_db}")
    p4 = (
        f"Outside the marble foyer, {len(lob_live)} registered lobbying organizations are keeping tabs on every comma"
        + (f", while citizens can weigh in on {' and '.join(watch_bits)}." if watch_bits else ", waiting for the next public hearing notice to hit the bulletin board.")
    )

    # Bottom Line (1 sharp, funny closing sentence)
    if top_bud or top_sol:
        bl = f"The bottom line: Madison wrote a lot of crisp promises today, taxpayers in Green Bay and Milwaukee are keeping the receipts, and the real bargaining starts the minute the coffee cools."
    elif top_gov:
        bl = f"The bottom line: The Capitol loves announcing who gets the corner office, but everybody from Eau Claire to Kenosha is waiting to see what that office actually spends."
    else:
        bl = f"The bottom line: A calm morning under the dome simply means the quiet bargaining is happening offstage, so keep your pen dry until the next fish fry."

    return {
        "headline": _strip_plumbing_terms(headline),
        "story_paragraphs": [_strip_plumbing_terms(p) for p in (p1, p2, p3, p4)],
        "bottom_line": _strip_plumbing_terms(bl),
        "author_mode": "deterministic_auggie",
    }


def _compose_auggie_intraday_update(
    new_items: list[dict[str, str]],
    now_time_label: str,
) -> dict[str, Any]:
    """Compose a concise, plumbing-free intraday update block for newly arrived same-day items."""
    titles = [_strip_plumbing_terms(x.get("title") or "")[:110] for x in new_items if x.get("title")]
    sample = "; ".join(titles[:3])
    more = f" (plus {len(titles) - 3} more)" if len(titles) > 3 else ""
    lead = f"Fresh movement crossed the Capitol desk before {now_time_label}: {sample}{more}."
    if len(titles) > 3:
        tail = "The morning column above stays untouched, while these late additions join the day's watchlist for taxpayers and local offices across Wisconsin."
        paras = [lead, tail]
    else:
        paras = [lead, "The morning edition above stands as written; check the updated tabs if you want the full paper trail."]
    return {
        "timestamp_cst": now_time_label,
        "headline": f"{now_time_label} Update: {titles[0][:68] if titles else 'Late Capitol Movement'}",
        "paragraphs": [_strip_plumbing_terms(p) for p in paras],
        "summary_1line": f"{len(titles)} new item(s) led by {titles[0][:60]}" if titles else f"{len(new_items)} new development(s)",
        "item_count": len(new_items),
    }




AUGGIE_SPECIAL_PROMPT = """You are Auggie Kowalski, a sharp, plainspoken Wisconsin Capitol reporter writing a standalone Closer Look Special Report (850 to 1,250 words).

TONE & STRUCTURE:
- Write with specific facts, dry Wisconsin humor where earned, and crisp everyday comparisons (never car/mechanical jargon).
- Balance perspectives fairly: give supporters' strongest argument AND skeptics'/fiscal hawks' strongest counter-argument.
- Return strict JSON with keys:
  - headline (punchy, concrete — NEVER "Closer Look: <raw doc title>")
  - subhead (1 tight sentence stating the real stakes or number)
  - paragraphs (array of 6 to 9 substantive paragraphs, 850–1,250 words total)
  - bottom_line (1 concrete takeaway with the next date, decision point, or dollar gap to watch)

HARD BANS (FAIL IMMEDIATELY IF USED):
- NEVER write "deserves more than a passing nod over morning coffee"
- NEVER write "where Wisconsin government really reveals its shape"
- NEVER write "ripple quietly from Madison out to Green Bay, Eau Claire, and Milwaukee"
- NEVER write "the spark is straightforward:" followed by repeating the title
- NAME PEOPLE CLEARLY: When writing a solo cabinet profile, focus strictly on THAT ONE named person (their exact role, agency, record, and background from the supplied text). When writing a multi-person roundup (no single profile subject specified), explicitly name every appointee/departee, their exact agency/role, and concrete background facts — never write vaguely about 'another set of names' or 'key agencies'.
- NEVER invent numbers, quotes, or facts not present in the source facts below.
- If the source facts lack concrete numbers, dates, or named actions, say so bluntly and do not pad with boilerplate.""".strip()


def _slugify_topic(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")
    return s[:64] or "capitol-special"


def _inaugural_jenni_dye_special() -> dict[str, Any]:
    """Inaugural longform Special Report on Jenni Dye (verified, source-attributed, ~1,100 words)."""
    return {
    "slug": "jenni-dye-doa-secretary",
    "date": "2026-12-19",
    "category": "Cabinet & Transition",
    "subject": "Jenni Dye tapped as Wisconsin DOA Secretary",
    "headline": "Meet the Quiet Broker Behind Wisconsin's Biggest Checkbook",
    "subhead": "Governor-elect David Crowley tapped Jenni Dye to run the Department of Administration, handing a longtime Capitol insider and former watchdog attorney the desk where campaign promises meet budgets, contracts, and state IT.",
    "sections": [
        {
            "heading": "Why the Quieter Office in Madison Holds the Loudest Ledger",
            "paragraphs": [
                "Every four years, Wisconsin throws a big winter party for the corner office, complete with marching bands, snowy press gaggles, and enough warm brandy Old Fashioneds to thaw half of Dane County. Then, quietly, while everyone is still debating the inaugurals and the Friday fish fry specials, somebody has to pick up the binder that actually makes state government open its doors on Monday morning. In Wisconsin, that binder sits on the desk of the Secretary of the Department of Administration.",
                "On December 14 and 15, 2026, Governor-elect David Crowley announced one of his first four cabinet picks ahead of his January 4, 2027 swearing-in, tapping Jenni Dye to lead DOA (per WisPolitics, Wisconsin Examiner, the Wisconsin State Journal, the La Crosse Tribune, Urban Milwaukee, and Hamilton Consulting Group). In his announcement, Crowley said he is \"building a cabinet that reflects the values and diverse perspectives of Wisconsin.\" If you want to understand how a new administration intends to spend, hire, build, and govern, start by paying attention to who gets the keys to DOA."
            ]
        },
        {
            "heading": "From Janesville and Law School to the Watchdog Trenches",
            "paragraphs": [
                "Dye is a homegrown Badger State product with a resume that reads like a guided tour of modern Wisconsin politics. She grew up in Janesville, graduating from George S. Parker High School before heading north to earn a bachelor's degree from UW-Madison between 1999 and 2003 and a Juris Doctor from UW Law School between 2005 and 2008 (per LegiStorm and Madison365). That mix of legal training and local roots set the stage for a career spent mostly in the unglamorous, footnote-heavy corners where policy fights actually turn.",
                "Her sharpest public profile took shape in the mid-2010s, when she served as Research Director and attorney at One Wisconsin Now (per the Milwaukee Journal Sentinel, Urban Milwaukee, and One Wisconsin Now releases). Those were bare-knuckle years in Madison. Dye openly sparred with Governor Scott Walker's administration over open-records denials involving so-called transitory records, challenged Senator Ron Johnson, and backed petitions urging the Wisconsin Supreme Court to adopt stricter judicial recusal rules. How voters read that chapter depends entirely on where they stand: critics and conservatives point to it as unmistakably partisan, liberal advocacy, while allies view the same stretch as rigorous accountability work and deep legal-research preparation for high-stakes governing."
            ]
        },
        {
            "heading": "Eight Years Inside the Capitol Switchboard",
            "paragraphs": [
                "Before joining the executive branch, Dye also held a local elected seat on the Dane County Board of Supervisors (per WisPolitics and Wisconsin Examiner), learning firsthand how county budgets, board votes, and constituent phones collide. Then came the leap across the Capitol Square. In January 2019, Governor Tony Evers appointed her Policy Director in the Governor's Office, a role she held through March 2023 alongside service as DOA Policy Director (per LegiStorm, Wisconsin Legislative Council, and DNR and UW Regents records). In April 2023, she moved up again to Deputy Chief of Staff to Governor Evers, coordinating state and federal policy across agencies (per WisPolitics).",
                "Along the way, Dye picked up one of the trickiest extracurricular assignments in Wisconsin public life: chairing the Wisconsin Professional Baseball Park District Board (per Madison365 and Wisconsin Examiner). That seat dropped her squarely into the center of one of the state's most scrutinized public-private infrastructure agreements, overseeing the long-running civic finances behind American Family Field. Between agency policy memos and ballpark lease math, she spent nearly a decade practicing the art of keeping very expensive, very public commitments moving without letting the roof leak."
            ]
        },
        {
            "heading": "The Spark, the Follow-Through, and the Wisconsin Wallet",
            "paragraphs": [
                "The spark here is not merely a promotion inside one party's roster; it is the broader governing moment. Wisconsin Watch reports that Democrats are heading into unified control of Madison for the first time since 2010. When the governor's office and legislative majorities share a party label, the bottleneck shifts from whether a proposal can survive a partisan standoff to whether state agencies can actually draft, fund, staff, and execute what gets passed. DOA sits squarely at the center of that follow-through, overseeing the biennial budget process, enterprise technology, state procurement, facilities, and personnel rules.",
                "For residents from Green Bay to Eau Claire to Milwaukee, the wallet impact of a DOA Secretary rarely arrives as a bumper sticker, yet it touches nearly every dollar routed through Madison. It shows up in how agency budget requests are assembled and defended, how state software and infrastructure contracts move from concept to signed vendor agreement, and how quickly new legislative programs translate into checks, grants, and services back home. When DOA coordinates cleanly across agencies, deadlines hold and surprises shrink; when it stumbles, municipalities and taxpayers feel the lag immediately."
            ]
        },
        {
            "heading": "Both Sides of the Glass: What Supporters and Skeptics Are Watching",
            "paragraphs": [
                "Supporters and transition watchers make a straightforward case for Crowley's choice: institutional fluency. Because Dye has spent nearly eight years working inside Evers' Capitol team and DOA itself, she arrives without the typical six-month fog of figuring out who signs what or which statutory deadline quietly lands in February. In a year when a new governor is inheriting unified control and preparing a major budget cycle, allies argue that day-one familiarity across agencies is an asset money cannot easily buy.",
                "Skeptics and critics looking at the same biography raise two classic, fair questions. First, opponents remember her years as an aggressive partisan researcher at One Wisconsin Now and ask how she will balance driving a Democratic administration's priorities with serving as a steady, even-handed steward of statewide operations. Second, some political observers wonder whether elevating a senior Evers deputy signals smooth continuity rather than a clean break and fresh direction under Crowley. Neither question carries a built-in verdict yet, and both will play out in public view rather than in press releases."
            ]
        },
        {
            "heading": "What to Watch After January 4",
            "paragraphs": [
                "The calendar turns concrete right after Crowley takes the oath of office on January 4, 2027. Watch how quickly Dye assembles her deputy leadership team inside DOA, how she sequences budget instructions across cabinet agencies, and how the administration approaches major enterprise technology and contracting timelines before legislative committees open their next round of hearings. Pay close attention as well to how she navigates the transition away from her Capitol deputy role and her ongoing oversight work tied to public-private stadium commitments.",
                "By late winter, Madison will have moved past the ceremonial snow globes and back into the real currency of governing: spreadsheets, hearing schedules, procurement notices, and signed contracts. Jenni Dye has spent most of her adult life standing just offstage while those documents were drafted and argued over. Now her name goes at the top of the memo."
            ]
        }
    ],
    "paragraphs": [
        "Every four years, Wisconsin throws a big winter party for the corner office, complete with marching bands, snowy press gaggles, and enough warm brandy Old Fashioneds to thaw half of Dane County. Then, quietly, while everyone is still debating the inaugurals and the Friday fish fry specials, somebody has to pick up the binder that actually makes state government open its doors on Monday morning. In Wisconsin, that binder sits on the desk of the Secretary of the Department of Administration.",
        "On December 14 and 15, 2026, Governor-elect David Crowley announced one of his first four cabinet picks ahead of his January 4, 2027 swearing-in, tapping Jenni Dye to lead DOA (per WisPolitics, Wisconsin Examiner, the Wisconsin State Journal, the La Crosse Tribune, Urban Milwaukee, and Hamilton Consulting Group). In his announcement, Crowley said he is \"building a cabinet that reflects the values and diverse perspectives of Wisconsin.\" If you want to understand how a new administration intends to spend, hire, build, and govern, start by paying attention to who gets the keys to DOA.",
        "Dye is a homegrown Badger State product with a resume that reads like a guided tour of modern Wisconsin politics. She grew up in Janesville, graduating from George S. Parker High School before heading north to earn a bachelor's degree from UW-Madison between 1999 and 2003 and a Juris Doctor from UW Law School between 2005 and 2008 (per LegiStorm and Madison365). That mix of legal training and local roots set the stage for a career spent mostly in the unglamorous, footnote-heavy corners where policy fights actually turn.",
        "Her sharpest public profile took shape in the mid-2010s, when she served as Research Director and attorney at One Wisconsin Now (per the Milwaukee Journal Sentinel, Urban Milwaukee, and One Wisconsin Now releases). Those were bare-knuckle years in Madison. Dye openly sparred with Governor Scott Walker's administration over open-records denials involving so-called transitory records, challenged Senator Ron Johnson, and backed petitions urging the Wisconsin Supreme Court to adopt stricter judicial recusal rules. How voters read that chapter depends entirely on where they stand: critics and conservatives point to it as unmistakably partisan, liberal advocacy, while allies view the same stretch as rigorous accountability work and deep legal-research preparation for high-stakes governing.",
        "Before joining the executive branch, Dye also held a local elected seat on the Dane County Board of Supervisors (per WisPolitics and Wisconsin Examiner), learning firsthand how county budgets, board votes, and constituent phones collide. Then came the leap across the Capitol Square. In January 2019, Governor Tony Evers appointed her Policy Director in the Governor's Office, a role she held through March 2023 alongside service as DOA Policy Director (per LegiStorm, Wisconsin Legislative Council, and DNR and UW Regents records). In April 2023, she moved up again to Deputy Chief of Staff to Governor Evers, coordinating state and federal policy across agencies (per WisPolitics).",
        "Along the way, Dye picked up one of the trickiest extracurricular assignments in Wisconsin public life: chairing the Wisconsin Professional Baseball Park District Board (per Madison365 and Wisconsin Examiner). That seat dropped her squarely into the center of one of the state's most scrutinized public-private infrastructure agreements, overseeing the long-running civic finances behind American Family Field. Between agency policy memos and ballpark lease math, she spent nearly a decade practicing the art of keeping very expensive, very public commitments moving without letting the roof leak.",
        "The spark here is not merely a promotion inside one party's roster; it is the broader governing moment. Wisconsin Watch reports that Democrats are heading into unified control of Madison for the first time since 2010. When the governor's office and legislative majorities share a party label, the bottleneck shifts from whether a proposal can survive a partisan standoff to whether state agencies can actually draft, fund, staff, and execute what gets passed. DOA sits squarely at the center of that follow-through, overseeing the biennial budget process, enterprise technology, state procurement, facilities, and personnel rules.",
        "For residents from Green Bay to Eau Claire to Milwaukee, the wallet impact of a DOA Secretary rarely arrives as a bumper sticker, yet it touches nearly every dollar routed through Madison. It shows up in how agency budget requests are assembled and defended, how state software and infrastructure contracts move from concept to signed vendor agreement, and how quickly new legislative programs translate into checks, grants, and services back home. When DOA coordinates cleanly across agencies, deadlines hold and surprises shrink; when it stumbles, municipalities and taxpayers feel the lag immediately.",
        "Supporters and transition watchers make a straightforward case for Crowley's choice: institutional fluency. Because Dye has spent nearly eight years working inside Evers' Capitol team and DOA itself, she arrives without the typical six-month fog of figuring out who signs what or which statutory deadline quietly lands in February. In a year when a new governor is inheriting unified control and preparing a major budget cycle, allies argue that day-one familiarity across agencies is an asset money cannot easily buy.",
        "Skeptics and critics looking at the same biography raise two classic, fair questions. First, opponents remember her years as an aggressive partisan researcher at One Wisconsin Now and ask how she will balance driving a Democratic administration's priorities with serving as a steady, even-handed steward of statewide operations. Second, some political observers wonder whether elevating a senior Evers deputy signals smooth continuity rather than a clean break and fresh direction under Crowley. Neither question carries a built-in verdict yet, and both will play out in public view rather than in press releases.",
        "The calendar turns concrete right after Crowley takes the oath of office on January 4, 2027. Watch how quickly Dye assembles her deputy leadership team inside DOA, how she sequences budget instructions across cabinet agencies, and how the administration approaches major enterprise technology and contracting timelines before legislative committees open their next round of hearings. Pay close attention as well to how she navigates the transition away from her Capitol deputy role and her ongoing oversight work tied to public-private stadium commitments.",
        "By late winter, Madison will have moved past the ceremonial snow globes and back into the real currency of governing: spreadsheets, hearing schedules, procurement notices, and signed contracts. Jenni Dye has spent most of her adult life standing just offstage while those documents were drafted and argued over. Now her name goes at the top of the memo."
    ],
    "bottom_line": "The headline always belongs to the corner office, yet from Janesville roots to the Capitol ledger, the math, contracts, and day-to-day execution run straight through Jenni Dye's desk at DOA.",
    "source_urls": [
        "https://www.wispolitics.com/2026/gov-elect-crowley-announces-key-cabinet-appointments/",
        "https://www.hamilton-consulting.com/crowley-announces-cabinet-appointments-and-senior-leadership-team/",
        "https://urbanmilwaukee.com/2026/12/17/crowley-taking-milwaukee-countys-top-attorney-to-madison/",
        "https://madison365.com/crowley-names-four-to-cabinet-including-perez-reyes-at-children-and-families/",
        "https://www.legistorm.com/person/bio/456703/Jenni_Dye.html",
        "https://vernonreporter.com/gov-elect-david-crowley-names-first-four-cabinet-members-including-administration-secretary/"
    ],
    "generated_by": "inaugural_verified_longform"
}


# ==============================================================================
# v7.6.3: Structural Content / URL Filter & Special Report Guardrail
# ==============================================================================
_JUNK_NAV_EXACT_OR_PHRASE_RE = re.compile(
    r"(?:"
    r"skip\s+to\s+(?:the\s+)?(?:main\s+)?content"
    r"|skip\s+(?:to\s+)?nav(?:igation)?"
    r"|toggle\s+navigation"
    r"|main\s+menu"
    r"|back\s+to\s+top"
    r"|jump\s+to\s+(?:main|content|nav)"
    r"|frequently\s+asked\s+questions"
    r"|\bfaqs?\b"
    r"|official\s+website\s+(?:for|of)\b"
    r"|read\s+more"
    r"|learn\s+more\b"
    r"|click\s+here"
    r"|privacy\s+policy"
    r"|terms\s+(?:of\s+use|and\s+conditions)"
    r"|accessibility\s+(?:statement|policy|notice)"
    r"|cookie\s+(?:policy|settings|preferences)"
    r"|right\s+sidebar"
    r"|left\s+sidebar"
    r"|sample\s+content"
    r"|agency\s+directory"
    r"|online\s+services"
    r"|agency\s+personnel"
    r"|facebook\s+page|instagram\s+page|twitter\s+page|linkedin\s+page|youtube\s+channel"
    r"|apply\s+to\b|apply\s+for\b"
    r"|connect\s+with\b"
    r"|contact\s+us|about\s+us|our\s+team"
    r"|sign\s+in|log\s+in|sign\s+up|subscribe|register\b|donate\b|volunteer\b"
    r"|^(?:view|explore|submit|help|services|resources|careers|jobs|menu|search|home|contact|print|share|close|open|more|press\s+releases|proclamations|newsroom)\b"
    r")",
    re.I,
)

_DOMAIN_OR_URL_TITLE_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)+(?:/\S*)?$",
    re.I,
)

_JUNK_NAV_URL_PARTS = (
    "javascript:", "mailto:", "tel:", "/login", "/apply", "/privacy",
    "/faq", "faqs.aspx", "/pages/home.aspx", "/home.aspx",
    "facebook.com/", "instagram.com/", "twitter.com/", "x.com/",
    "youtube.com/", "linkedin.com/", "flickr.com/",
    "rightsidebar.aspx", "leftsidebar.aspx", "samplecontent.aspx",
    "test-agency-personnel.aspx", "pages/policies.aspx",
    "pages/allagencies.aspx", "pages/onlineservices.aspx",
    "pages/learnmore.aspx", "pages/news.aspx",
    "pages/newsroom/press-releases.aspx", "pages/newsroom/proclamations.aspx",
    "pages/application_process.aspx", "gov-boardsandcommissions",
    "governor-apply", "governor-schedule",
)

_STORY_URL_SIGNAL_RE = re.compile(
    r"/(?:news|newsroom|press|release|proclamation|executive[-_]order|announcement|cabinet|appoint|blog|story|article|202\d)/",
    re.I,
)

_STORY_TITLE_SIGNAL_RE = re.compile(
    r"\b(?:announces?|appoints?|appointed|names?|named|signs?|signed|vetoes?|vetoed|"
    r"orders?|proclaims?|releases?|released|budget|secretary|director|commissioner|"
    r"chief\s+of\s+staff|cabinet|agency|department|policy|committee|bill|act|grant|"
    r"plan|initiative|transition|leadership|round\s+of)\b",
    re.I,
)


def _is_junk_nav_item(title: str, raw_href: str = "", url: str = "") -> bool:
    """Return True if a scraped link/title/URL is accessibility, nav, CTA, FAQ, social, or bare-domain chrome."""
    clean = re.sub(r"[\u200b-\u200f\ufeff]+", "", str(title or ""))
    clean = re.sub(r"\s+", " ", clean).strip()
    if len(clean) < 12:
        return True
    if _DOMAIN_OR_URL_TITLE_RE.match(clean):
        return True
    if _JUNK_NAV_EXACT_OR_PHRASE_RE.search(clean):
        return True
    rh = str(raw_href or "").strip().lower()
    if rh.startswith("#") or rh in ("", "/", "./"):
        return True
    if any(p in rh for p in ("javascript:", "mailto:", "tel:")):
        return True
    u_low = str(url or "").strip().lower()
    if any(part in u_low for part in _JUNK_NAV_URL_PARTS):
        return True
    # Reject bare root homepage URLs on any domain (e.g., https://wisconsindot.gov/)
    if re.match(r"^https?://[^/]+/?$", u_low):
        return True
    return False


def _is_credible_governor_story(title: str, url: str = "", date_str: str = "") -> bool:
    """Require a positive newsroom/story signal before admitting a Governor Update or promoting it to a Special Report."""
    clean = re.sub(r"[\u200b-\u200f\ufeff]+", "", str(title or ""))
    clean = re.sub(r"\s+", " ", clean).strip()
    if _is_junk_nav_item(clean, raw_href=url or "https://example.org/x", url=url):
        return False
    if _STORY_URL_SIGNAL_RE.search(str(url or "")):
        return True
    if date_str and re.match(r"^20\d{2}-\d{2}-\d{2}$", str(date_str).strip()):
        return True
    if len(clean.split()) >= 5 and _STORY_TITLE_SIGNAL_RE.search(clean):
        return True
    return False


def _is_junk_archive_entry(entry: dict[str, Any]) -> bool:
    """Return True if an archive Special Report or Edition is built on nav/accessibility/FAQ/CTA boilerplate."""
    if not isinstance(entry, dict):
        return True
    slug = str(entry.get("slug") or "").lower()
    subject = str(entry.get("subject") or "")
    headline = str(entry.get("headline") or entry.get("title") or "")
    src_urls = [str(u) for u in (entry.get("source_urls") or [])]
    if any(tok in slug for tok in (
        "skip-to-main", "skip-to-content", "skip-navigation",
        "privacy-policy", "right-sidebar", "left-sidebar", "sample-content",
        "facebook-page", "instagram-page", "frequently-asked-questions", "-faq",
    )):
        return True
    for candidate in (subject, headline):
        c = re.sub(r"^(?:Closer Look:|Madison Moves the Furniture:)\s*", "", candidate, flags=re.I).strip()
        if c and (_JUNK_NAV_EXACT_OR_PHRASE_RE.search(c) or _DOMAIN_OR_URL_TITLE_RE.match(c)):
            return True
    # Also prune auto-generated governor-updates-* specials sourced strictly from FAQ/home/privacy URLs
    if slug.startswith("governor-updates-") and src_urls:
        if all(any(part in u.lower() for part in ("/faq", "faqs.aspx", "/privacy", "/pages/home.aspx", "flickr.com/")) for u in src_urls):
            return True
    return False



def _real_2027_29_revenue_estimates_special() -> dict[str, Any]:
    """Verified, fact-packed Special Report grounded directly in DOA's Nov. 20, 2026 s. 16.43 report."""
    pdf_url = "https://doa.wi.gov/budget/SBO/2027-29%20Agency%20Budget%20Requests%20and%20Revenue%20Estimates.pdf"
    return {
        "slug": "budget-requests-2027-29-agency-budget-requests-revenue-estimat",
        "date": "2026-12-20",
        "category": "Budget & Fiscal",
        "subject": "2027-29 Agency Budget Requests & Revenue Estimates (Nov. 20, 2026)",
        "headline": "A $4.18 Billion Cushion Meets a $4.00 Billion Wish-List Hole in Wisconsin's 2027-29 Budget Opener",
        "subhead": "DOA's statutory November 20 report shows record reserves heading into 2027 — and a $5.87 billion gap in annual GPR agency requests if every department got its full wish list.",
        "paragraphs": [
            "Every two years on November 20, Wisconsin Statutes section 16.43 requires the Department of Administration (DOA) to lay the state's cards face-up on the table: what every state agency wants to spend in the next biennium, and what the Department of Revenue (DOR) expects taxpayers to send in. The November 20, 2026 edition delivered to Governor Tony Evers, Governor-elect David Crowley, and the Legislature tells a sharp two-part story. Today's balance sheet is historically strong. Tomorrow's wish list would wipe out the cushion and leave a multi-billion-dollar hole if nobody said no.",
            "Start with the cash on hand. Wisconsin closed FY 2025-26 with a $3.31 billion gross General Fund balance and is forecasted to finish FY 2026-27 with $4.18 billion gross ($4.06 billion net after the $115.0 million statutory reserve). On top of that sits a record Budget Stabilization Fund — the state's rainy day account — of nearly $2.1 billion, more than six times its FY 2017-18 level. Together, the ending balance and rainy day fund exceed 25 percent of annual net General Purpose Revenue (GPR) appropriations. Add six consecutive years of Generally Accepted Accounting Principles (GAAP) surpluses — including $3.9 billion in FY 2024-25 after 30 straight years of GAAP deficits — a $3.0 billion reduction in total state debt from $13.0 billion, and Wisconsin's first AAA credit rating since 1982, maintained for over five years.",
            "Now flip to Table 2, where the revenue runway narrows dramatically. Actual GPR tax collections totaled $23.13 billion in FY 2025-26. DOR projects $24.55 billion in FY 2026-27 (up $1.42 billion, or 6.1 percent), then expects growth to stall sharply to $24.76 billion in FY 2027-28 — a gain of just $211.5 million, or 0.9 percent — before rebounding to $25.84 billion in FY 2028-29 (up $1.08 billion, or 4.4 percent). The culprit sits inside corporate taxes: corporate income and franchise collections are projected to jump to $3.64 billion in FY27, then drop nearly $395 million to $3.24 billion in FY28 ($3.39 billion in FY29). Meanwhile, individual income tax rises steadily from $11.03 billion (FY27) to $11.40 billion (FY28) and $12.13 billion (FY29), while sales tax grows from $8.51 billion to $8.74 billion and $8.94 billion.",
            "Against that nearly flat FY28 revenue curve, agencies submitted aggressive 2027-29 spending requests. Across all funding sources (GPR, federal, program, and segregated funds combined), total agency requests jump from a $55.68 billion FY27 adjusted base to $61.91 billion in FY28 (up $6.24 billion, or 11.2 percent) and $63.90 billion in FY29 (up $1.99 billion, or 3.2 percent). On the taxpayer-funded GPR ledger alone, requests surge from $23.24 billion in FY27 to $27.45 billion in FY28 (up $4.21 billion, or 18.1 percent) and $29.11 billion in FY29 (up $1.66 billion, or 6.0 percent).",
            "Put DOR's revenue forecast next to the agencies' full GPR wish list in Table 4 and the math turns red fast. Opening FY28 with $4.18 billion in the bank and adding $24.76 billion in taxes plus departmental revenues leaves $29.45 billion available against $29.01 billion in net appropriations — shrinking the gross ending balance from $4.18 billion down to just $435.7 million ($315.7 million net). One year later, in FY29, $26.81 billion in total available funds collides with $30.81 billion in net appropriations, producing a projected gross deficit of -$4.00 billion (-$4.13 billion net after the $125.0 million statutory reserve).",
            "Three massive budgets drive the bulk of the GPR jump. The Department of Public Instruction (DPI) requests $10.73 billion GPR in FY28 (up $2.35 billion from its $8.39 billion base) and $11.59 billion in FY29 — largely local school aids. The Department of Health Services (DHS) asks for $7.07 billion GPR in FY28 (up $783.9 million from $6.29 billion) and $7.50 billion in FY29 to cover Medical Assistance and aids, paired with $12.75 billion to $13.19 billion in federal funds. The University of Wisconsin System seeks $1.85 billion GPR in FY28 (up $367.9 million from $1.48 billion) and $1.88 billion in FY29. Beyond the big three, the Department of Children and Families (DCF) asks to jump 62.2 percent in GPR — from $536.6 million to $870.7 million in FY28 and $943.9 million in FY29 — largely offsetting federal aid declines. Corrections (DOC) requests $2.01 billion FY28 and $2.10 billion FY29 (up from $1.86 billion), Technical Colleges (TCSB) climb from $596.6 million to $638.9 million and $722.6 million, and Transportation (DOT) requests $3.12 billion in FY28 segregated funds (up from $2.75 billion) alongside $1.30 billion in federal aid.",
            "Advocates for higher appropriations argue that these requests reflect real, unavoidable cost pressures — Medicaid enrollment and inflation, expiring federal child-care and pandemic dollars at DCF, deferred maintenance across corrections and campuses, and statutory school-aid formulas — and point out that Wisconsin's $2.1 billion rainy day fund and AAA credit rating exist precisely to weather tight years without slashing core services. Fiscal hawks counter with equal force: agencies submit wish lists knowing full well the Governor will pare them back, and baking 18.1 percent FY28 GPR growth onto a 0.9 percent tax-revenue year is mathematically unsustainable, especially before adding debt service, fuel and utilities, and compensation reserves that aren't even folded into baseline agency submissions.",
            "DOA's own economists flag a wildcard hanging over the whole spreadsheet: Wisconsin's labor market has settled into a low-hire, low-fire stall — unemployment sits at 3.2 percent (versus 4.2 percent nationally), hiring hovers around 3.3 percent, and working-age demographics cap total job growth at 1.6 percent since September 2022. On top of that, DOA explicitly cites historic artificial-intelligence capital expenditures propping up stock markets and capital-gains tax realizations: if AI spending delivers genuine productivity gains, revenue could surprise upward; if an AI capex pullback hits, corporate and capital-gains collections could slide right as FY28 begins.",
        ],
        "bottom_line": "Governor-elect Crowley's Executive Budget in early 2027 has to turn a -$4.00 billion FY29 paper gap into a balanced bill — watch which big GPR asks survive at DPI (+$2.35B), DHS (+$784M), UW System (+$368M), and DCF (+$334M) when the Governor's budget lands in February.",
        "source_urls": [pdf_url],
        "generated_by": "verified_research_dossier",
    }


def _is_thin_filler_special(entry: dict[str, Any]) -> bool:
    """Return True if a Special Report is a thin deterministic_auggie placeholder (<400 words)."""
    if not isinstance(entry, dict):
        return True
    gen = str(entry.get("generated_by") or "")
    wc = _special_word_count(entry)
    blob = " ".join(str(p) for p in (entry.get("paragraphs") or [])).lower()
    if any(bad in blob for bad in ("passing nod over morning coffee", "where wisconsin government really reveals its shape", "ripple quietly from madison out to green bay")):
        return True
    if gen == "deterministic_auggie" and wc < 400:
        return True
    return False


def _load_archive_store(archive_path: Path | None) -> dict[str, list[dict[str, Any]]]:
    """Backward-compatible loader supporting both v7.3 list format and v7.4 {editions, specials} dict."""
    store: dict[str, list[dict[str, Any]]] = {"editions": [], "specials": []}
    if archive_path and archive_path.exists():
        try:
            loaded = json.loads(archive_path.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                store["editions"] = [x for x in loaded if isinstance(x, dict)]
            elif isinstance(loaded, dict):
                ed = loaded.get("editions")
                sp_list = loaded.get("specials")
                if isinstance(ed, list):
                    store["editions"] = [x for x in ed if isinstance(x, dict)]
                if isinstance(sp_list, list):
                    store["specials"] = [x for x in sp_list if isinstance(x, dict)]
        except Exception:
            pass
    store["specials"] = [x for x in store["specials"] if not _is_junk_archive_entry(x) and not _is_thin_filler_special(x)]
    # v7.9.18: Upgrade the Nov. 20, 2026 Revenue Estimates special to the verified full-length dossier
    _rev_sp = _real_2027_29_revenue_estimates_special()
    if not any(str(s.get("slug") or "") == _rev_sp["slug"] for s in store["specials"]):
        store["specials"].insert(0, _rev_sp)
    store["editions"] = [
        x for x in store["editions"]
        if not (
            isinstance(x, dict)
            and re.search(r"skip to main content|skip navigation|frequently asked questions", str(x.get("headline") or ""), re.I)
            and len(" ".join(str(p) for p in (x.get("story_paragraphs") or [])).split()) < 80
        )
    ]
    return store


def _special_word_count(sp: dict[str, Any]) -> int:
    paras = sp.get("paragraphs") or []
    if not paras and isinstance(sp.get("sections"), list):
        paras = [p for sec in sp["sections"] if isinstance(sec, dict) for p in (sec.get("paragraphs") or [])]
    return sum(len(str(p).split()) for p in paras)


def _ensure_inaugural_special(specials: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = list(specials)
    idx = next((i for i, s in enumerate(out) if str(s.get("slug") or "") == "jenni-dye-doa-secretary"), None)
    if idx is None:
        out.append(_inaugural_jenni_dye_special())
    elif _special_word_count(out[idx]) < 400:
        # Auto-upgrade the old short v7.4.0 stub to the full verified longform piece
        out[idx] = _inaugural_jenni_dye_special()
    return out


def pick_special_topic(
    data: dict[str, list[dict[str, Any]]],
    existing_specials: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Pick one worthy Capitol topic across any category, deduplicated against existing specials."""
    used_slugs = {str(s.get("slug") or "") for s in existing_specials}
    used_subjects = {str(s.get("subject") or "").strip().lower() for s in existing_specials}

    category_order = [
        ("governor_updates", "Cabinet & Transition", 10),
        ("budget_requests", "Budget & Fiscal", 9),
        ("bills", "Legislation & Policy", 8),
        ("lfb_motions", "Committee & Motions", 7),
        ("solicitations", "Procurement & Contracts", 6),
        ("public_notices", "Public Notice", 5),
    ]
    candidates: list[tuple[int, dict[str, Any]]] = []
    for sec, cat_label, base_score in category_order:
        for row in _live_items_only(data.get(sec)):
            title = _strip_plumbing_terms(row.get("title") or row.get("principal_name") or row.get("name") or "")
            row_url = str(row.get("url") or "")
            if not title or len(title) < 12 or _is_junk_nav_item(title, raw_href=row_url or "https://example.org/x", url=row_url):
                continue
            is_cab_chg = bool(row.get("is_cabinet_change"))
            cab_chg_type = str(row.get("cabinet_change_type") or "")
            if sec == "governor_updates" and row.get("source") not in ("govdelivery_rss", "wispolitics_rss") and not is_cab_chg:
                if not _is_credible_governor_story(title, url=row_url, date_str=str(row.get("date") or "")):
                    continue
            low_t = title.lower()
            # Avoid duplicating the inaugural Jenni Dye topic under a slightly different slug
            if "jenni dye" in low_t and "jenni-dye-doa-secretary" in used_slugs:
                continue
            slug = _slugify_topic(f"{sec}-{title[:48]}")
            if slug in used_slugs or low_t in used_subjects:
                continue
            score = base_score
            if is_cab_chg:
                score += 100
            elif row.get("source") in ("govdelivery_rss", "wispolitics_rss"):
                score += 5
            if row.get("is_it_related"):
                score += 2
            if re.search(r"\$[\d,]+", f"{title} {row.get('summary', '')}"):
                score += 2
            if row.get("agencies"):
                score += 1
            eff_cat = ("Cabinet Departure" if cab_chg_type == "departure" else "Cabinet Appointment") if is_cab_chg else cat_label
            candidates.append((score, {
                "slug": slug,
                "category": eff_cat,
                "section": sec,
                "subject": title[:140],
                "summary": _strip_plumbing_terms(row.get("summary") or row.get("snippet") or title)[:600],
                "full_text": str(row.get("full_text") or "")[:12000],
                "date": _clean_auggie_text(row.get("date") or ""),
                "url": str(row.get("url") or ""),
                "source": str(row.get("source") or ""),
                "is_cabinet_change": is_cab_chg,
                "cabinet_change_type": cab_chg_type,
                "dashboard_slug": str(row.get("dashboard_slug") or ""),
                "agencies": list(row.get("agencies") or row.get("focus_agencies") or []),
            }))
    if not candidates:
        return None
    candidates.sort(key=lambda pair: (pair[0], pair[1].get("date", "")), reverse=True)
    return candidates[0][1]


def _load_budget_dashboard_facts(topic: dict[str, Any]) -> str:
    """If topic corresponds to a parsed budget walkthrough dashboard, inject real KPIs & top Decision Items."""
    slug = str(topic.get("dashboard_slug") or "").strip()
    if not slug:
        return ""
    dash_path = Path("data/budget_dashboards") / f"{slug}.json"
    if not dash_path.exists():
        return ""
    try:
        dash = json.loads(dash_path.read_text(encoding="utf-8"))
        kpis = dash.get("kpis") or {}
        lines = [
            f"PDF Pages: {dash.get('page_count')} | Mode: {dash.get('parse_mode')}",
            f"KPIs: items={kpis.get('items_count')} FY28={kpis.get('total_fy28')} FY29={kpis.get('total_fy29')} Biennial={kpis.get('total_biennial')} NetFTE={kpis.get('net_fte')}",
        ]
        if dash.get("executive_summary"):
            lines.append(f"Executive Summary: {dash['executive_summary'][:600]}")
        for it in (dash.get("items") or [])[:12]:
            lines.append(f"  - {it.get('id')} p.{it.get('page')}: {it.get('title')} | FY28={it.get('fy28')} FY29={it.get('fy29')} FTE={it.get('fte')} | {str(it.get('summary') or '')[:180]}")
        return "\n".join(lines)
    except Exception:
        return ""


def _generate_special_with_gemini(topic: dict[str, Any]) -> dict[str, Any] | None:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        _LAST_GEMINI_STATUS["special"] = "skipped: GEMINI_API_KEY missing"
        return None
    if requests is None:
        _LAST_GEMINI_STATUS["special"] = "skipped: requests missing"
        return None
    _gemini_model = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
    endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{_gemini_model}:generateContent?key={api_key}"
    dash_facts = _load_budget_dashboard_facts(topic)
    bulletin_text = str(topic.get("full_text") or "").strip()[:12000]
    if not bulletin_text and (topic.get("source") == "govdelivery_rss" or topic.get("is_cabinet_change") or "govdelivery.com" in str(topic.get("url") or "").lower()):
        bulletin_text = _fetch_govdelivery_bulletin_text(str(topic.get("url") or ""), max_chars=12000)
    ctx = (
        f"Category: {topic['category']}\n"
        f"Subject: {topic['subject']}\n"
        f"Date: {topic.get('date') or 'Recent'}\n"
        f"Agencies: {', '.join(topic.get('agencies') or []) or 'Statewide'}\n"
        f"Summary: {topic.get('summary') or topic['subject']}\n"
        f"Official link: {topic.get('url') or ''}"
    )
    profile_person = str(topic.get("profile_person") or "").strip()
    if profile_person:
        p_agency = str(topic.get("profile_agency") or (topic.get("agencies") or [""])[0] or "").strip()
        p_ctype = str(topic.get("cabinet_change_type") or "appointment").lower()
        isolated_bio = str(topic.get("isolated_bio_text") or "").strip()
        ctx_note = str(topic.get("announcement_context_note") or "").strip()
        ctx += (
            f"\n\nSOLO CABINET PROFILE MANDATE (STRICT):\n"
            f"- Subject: {profile_person} ({p_agency}) — {p_ctype}.\n"
            f"- Write the HEADLINE, SUBHEAD, OPENING LEDE, and ENTIRE 700-1,100 word article STRICTLY about {profile_person}: "
            f"their background, qualifications, agency mission, real-world challenges at {p_agency or 'the agency'}, and what this {p_ctype} means for Wisconsin.\n"
            f"- DO NOT write a roundup recap of the whole cabinet announcement wave or headline the article about other appointees. "
            f"If the announcement named multiple people, mention the broader announcement in AT MOST ONE passing sentence."
        )
        if ctx_note:
            ctx += f"\n- Announcement context (1 line only): {ctx_note}"
        if isolated_bio:
            ctx += f"\n\nIsolated Source Bio & Facts for {profile_person}:\n{isolated_bio}"
    elif topic.get("is_cabinet_change"):
        ctx += f"\nEvent Type: Cabinet/Agency Leadership {topic.get('cabinet_change_type') or 'change'} — write an in-depth, balanced 900-1,400 word profile of the person(s), their record, why this transition matters to Wisconsin, and what to watch next."
    if dash_facts:
        ctx += f"\n\nExtracted PDF / Dashboard Facts:\n{dash_facts}"
    if bulletin_text and not profile_person:
        ctx += f"\n\nFull Official GovDelivery Announcement Text:\n{bulletin_text}"
    payload = {
        "contents": [{"parts": [{"text": f"{AUGGIE_SPECIAL_PROMPT}\n\nFacts:\n{ctx}"}]}],
        "generationConfig": {"temperature": 0.65, "maxOutputTokens": 4096, "responseMimeType": "application/json"},
    }
    try:
        resp = requests.post(endpoint, json=payload, timeout=45)
        if resp.status_code != 200:
            err_snip = (resp.text or "")[:220].replace("\n", " ")
            msg = f"HTTP {resp.status_code}: {err_snip}"
            _LAST_GEMINI_STATUS["special"] = msg
            _log(f"  [gemini-special] {msg}")
            return None
        cand = ((resp.json().get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
        raw_txt = str(cand[0].get("text") or "").strip() if cand else ""
        if not raw_txt:
            _LAST_GEMINI_STATUS["special"] = "HTTP 200 but empty candidate text"
            return None
        parsed = json.loads(raw_txt)
        hl = _strip_plumbing_terms(parsed.get("headline") or "")
        sh = _strip_plumbing_terms(parsed.get("subhead") or "")
        paras = [_strip_plumbing_terms(p) for p in (parsed.get("paragraphs") or []) if str(p).strip()]
        bl = _strip_plumbing_terms(parsed.get("bottom_line") or "")
        wc = sum(len(p.split()) for p in paras)
        if hl and paras and bl and wc >= 400:
            _LAST_GEMINI_STATUS["special"] = f"ok ({wc}w)"
            return {"headline": hl, "subhead": sh, "paragraphs": paras[:10], "bottom_line": bl, "generated_by": "gemini_api"}
        _LAST_GEMINI_STATUS["special"] = f"rejected short/incomplete output ({wc}w)"
        _log(f"  [gemini-special] rejected short/incomplete output ({wc} words)")
    except Exception as exc:
        msg = f"{type(exc).__name__}: {str(exc)[:180]}"
        _LAST_GEMINI_STATUS["special"] = msg
        _log(f"  [gemini-special] failed: {msg}")
    return None


def _compose_special_report(topic: dict[str, Any], today_cst: str) -> dict[str, Any] | None:
    """v7.9.18: Only publish a Special Report if Gemini returns a substantive >=400-word piece.
    Never publish empty Mad-Libs deterministic_auggie placeholder filler."""
    llm_out = _generate_special_with_gemini(topic)
    if not llm_out:
        _log(f"  [special] skipping '{topic.get('slug')}' — Gemini unavailable or returned <400w ({_LAST_GEMINI_STATUS.get('special')})")
        return None
    return {
        "slug": topic["slug"],
        "date": today_cst,
        "category": topic["category"],
        "subject": topic["subject"],
        "headline": llm_out["headline"],
        "subhead": llm_out.get("subhead", ""),
        "paragraphs": llm_out["paragraphs"],
        "bottom_line": llm_out["bottom_line"],
        "source_urls": [topic["url"]] if topic.get("url") else [],
        "generated_by": llm_out["generated_by"],
    }

def maybe_add_daily_special(
    sections: dict[str, list[dict[str, Any]]],
    specials: list[dict[str, Any]],
    today_cst: str,
    max_specials: int = 60,
    allow_auto_generate: bool = True,
) -> list[dict[str, Any]]:
    """Ensure inaugural Jenni Dye special exists and generate at most 1 new special per CST day."""
    out = _ensure_inaugural_special(specials)
    if not allow_auto_generate:
        return out[:max_specials]
    already_today = any(str(s.get("date") or "") == today_cst for s in out)
    topic = pick_special_topic(sections, out)
    if not topic:
        return out[:max_specials]
    # v7.9.18: A verified cabinet secretary arrival/departure always triggers its own in-depth
    # Special Report even if the daily 1-special cap was already used by a non-cabinet item.
    if already_today and not topic.get("is_cabinet_change"):
        return out[:max_specials]
    if True:
        new_sp = _compose_special_report(topic, today_cst)
        if isinstance(new_sp, dict) and new_sp.get("slug"):
            out.insert(0, new_sp)
    return out[:max_specials]


def build_or_roll_auggie_edition(
    sections: dict[str, list[dict[str, Any]]],
    state_path: Path | None = None,
    archive_path: Path | None = None,
    now_utc: dt.datetime | None = None,
    max_archive: int = 120,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    """Smart 3x daily CST roll-forward edition logic with persistent archive & seen fingerprints.

    - New CST day: archives yesterday's edition (if present) and writes a fresh morning column.
    - Same CST day, 0 new items: preserves exact earlier story & emits 'No new developments since ...'.
    - Same CST day, >=1 new items: preserves exact earlier story, appends intraday update & emits 'New since ...'.
    """
    now_utc = now_utc or dt.datetime.now(dt.timezone.utc)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=dt.timezone.utc)
    local_now = now_utc.astimezone(_chicago_tz())
    today_cst = local_now.strftime("%Y-%m-%d")
    now_label = _fmt_chicago_time(now_utc)

    # Load persisted archive store (backward-compatible with v7.3 list format) and state
    store = _load_archive_store(archive_path)
    archive: list[dict[str, Any]] = store["editions"]
    specials: list[dict[str, Any]] = store["specials"]

    state: dict[str, Any] = {}
    if state_path and state_path.exists():
        try:
            loaded = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                state = loaded
        except Exception:
            state = {}

    cur_fps_map = _collect_live_fingerprints(sections)
    cur_fps = sorted(cur_fps_map.keys())
    prev_date = str(state.get("date_cst") or "")
    prev_edition = state.get("edition") if isinstance(state.get("edition"), dict) else None
    prev_seen = set(state.get("seen_fingerprints") or [])
    prev_checked_label = str(state.get("last_checked_cst") or (prev_edition or {}).get("first_published_cst") or now_label)

    if prev_edition and prev_date == today_cst:
        # SAME CST DAY — NEVER overwrite the morning edition!
        edition = dict(prev_edition)
        updates = list(edition.get("updates") or [])
        new_fp_keys = [fp for fp in cur_fps if fp not in prev_seen]
        if not new_fp_keys:
            notice = {
                "type": "no_change",
                "since_cst": prev_checked_label,
                "message": f"No new developments since {prev_checked_label}. Morning edition stands as written.",
                "target_id": "",
            }
        else:
            new_items = [cur_fps_map[fp] for fp in new_fp_keys]
            upd = _compose_auggie_intraday_update(new_items, now_label)
            upd_id = f"update-{len(updates) + 1}"
            upd["id"] = upd_id
            updates.append(upd)
            edition["updates"] = updates
            notice = {
                "type": "new_items",
                "since_cst": prev_checked_label,
                "message": f"New since {prev_checked_label}: {upd['summary_1line']}",
                "target_id": upd_id,
            }
        edition["last_checked_cst"] = now_label
        edition["notice"] = notice
        seen_union = sorted(prev_seen | set(cur_fps))
    else:
        # NEW CST DAY (or first ever run) — archive yesterday's edition if present
        if prev_edition and prev_date and prev_date != today_cst:
            arch_entry = {
                "date": prev_date,
                "headline": prev_edition.get("headline", ""),
                "story_paragraphs": prev_edition.get("story_paragraphs", []),
                "bottom_line": prev_edition.get("bottom_line", ""),
                "updates": prev_edition.get("updates", []),
                "first_published_cst": prev_edition.get("first_published_cst", ""),
                "last_checked_cst": prev_edition.get("last_checked_cst", prev_checked_label),
                "columnist": "Auggie Kowalski",
                "writing_style": "Velvet Scalpel",
            }
            archive = [a for a in archive if str(a.get("date") or "") != prev_date]
            archive.insert(0, arch_entry)
            archive = archive[:max_archive]

        fresh = _compose_auggie_edition(sections, now_utc)
        edition = {
            "date": today_cst,
            "headline": fresh["headline"],
            "story_paragraphs": fresh["story_paragraphs"],
            "bottom_line": fresh["bottom_line"],
            "updates": [],
            "first_published_cst": now_label,
            "last_checked_cst": now_label,
            "author_mode": fresh.get("author_mode", "deterministic_auggie"),
            "columnist": "Auggie Kowalski",
            "writing_style": "Velvet Scalpel",
            "notice": None,
        }
        seen_union = cur_fps

    new_state = {
        "date_cst": today_cst,
        "first_published_cst": edition.get("first_published_cst", now_label),
        "last_checked_cst": now_label,
        "seen_fingerprints": seen_union,
        "edition": edition,
    }

    # v7.9.18: Always upsert today's daily column directly into archive["editions"] keyed by date_cst
    # (never wait for next-day rollover; updates in place on intraday refreshes, newest-first, max 120).
    today_arch_entry = {
        "date": today_cst,
        "headline": edition.get("headline", ""),
        "story_paragraphs": edition.get("story_paragraphs", []),
        "bottom_line": edition.get("bottom_line", ""),
        "updates": edition.get("updates", []),
        "first_published_cst": edition.get("first_published_cst", now_label),
        "last_checked_cst": edition.get("last_checked_cst", now_label),
        "author_mode": edition.get("author_mode", "deterministic_auggie"),
        "columnist": "Auggie Kowalski",
        "writing_style": "Velvet Scalpel",
    }
    archive = [a for a in archive if str(a.get("date") or "") != today_cst]
    archive.insert(0, today_arch_entry)
    archive.sort(key=lambda a: str(a.get("date") or ""), reverse=True)
    archive = archive[:max_archive]

    specials = maybe_add_daily_special(sections, specials, today_cst)
    if archive_path:
        archive_path.parent.mkdir(parents=True, exist_ok=True)
        archive_store = {"editions": archive, "specials": specials}
        archive_path.write_text(json.dumps(archive_store, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if state_path:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(new_state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    new_state["specials_count"] = len(specials)
    return edition, {"editions": archive, "specials": specials}, new_state


VELVET_SCALPEL_PROMPT = """
House Style: Velvet Scalpel (Columnist: Auggie Kowalski, Wisconsin State Capitol Morning Column)
- Voice: Lush, witty, weird, hyper-specific word choice colliding with everyday slang.
- Forbidden metaphors: ZERO automotive, racing, or mechanical metaphors (no cars, engines, gears, chassis, dashboards, steering, brakes, throttles, tracks, or road tests).
- Wit: Playful emotional swings and cheeky, PG-13 double entendres or evocative wit only when earned (never crude or explicit).
- Dynamic Intensity Dial (strictly calibrated to real news weight):
  - Dial 2-4 (Routine / Quiet): Crisp, dryly funny journalism with plain-spoken rhythm and at most one odd adjective or quiet wink per paragraph.
  - Dial 5-7 (Notable / Interesting): Sharper verbs, playful metaphors, brief parenthetical asides.
  - Dial 8-10 (Blockbuster / Major Development - major cabinet shakeup, huge budget motion, surprise veto, massive RFP, heated floor fight): Full Velvet Scalpel baroque fireworks colliding with slang and cheeky wit, then pull straight back down for routine sections.
- Grounding & Hygiene: Strictly factual (zero invented bills, quotes, motives, or seeded_fallback placeholder items). No corporate filler ("leveraging", "key updates", "stakeholders"), no em-dashes, no markdown headers.
- Beat Order: (1) Governor & Cabinet, (2) Budget / LFB, (3) Bills / Rules, (4) Lobbying / CRM, (5) VendorNet / RFIs, (6) Daybook.
""".strip()




def compute_wi_session_context(ts_iso: str | None = None) -> dict[str, Any]:
    """Derive current year, Wisconsin odd-year legislative biennium, and next budget biennium dynamically."""
    if ts_iso:
        try:
            year = dt.datetime.fromisoformat(str(ts_iso).replace("Z", "+00:00")).year
        except Exception:
            year = dt.datetime.now(dt.timezone.utc).year
    else:
        year = dt.datetime.now(dt.timezone.utc).year
    if year % 2 == 1:
        cur_start, next_start = year, year + 2
    else:
        cur_start, next_start = year - 1, year + 1
    return {
        "current_year": year,
        "session_label": f"{cur_start}-{str(cur_start + 1)[-2:]}",
        "next_session_label": f"{next_start}-{str(next_start + 1)[-2:]}",
        "budget_biennium": f"{next_start}-{str(next_start + 2)[-2:]}",
    }


def velvet_scalpel_dial(sections: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """Compute a dynamic Velvet Scalpel intensity dial (2-10) from live news weight."""
    def _live(key: str) -> list[dict[str, Any]]:
        rows = sections.get(key) or []
        return [r for r in rows if "seed" not in str(r.get("data_origin") or "").lower()]

    cab_sum = compute_cabinet_summary(sections.get("cabinet_tracker"))
    cab_set_count = cab_sum["filled"]
    gov_live = sorted(_live("governor_updates"), key=lambda r: (1 if r.get("is_cabinet_change") else 0, str(r.get("date") or "")), reverse=True)
    lfb_live = _live("lfb_motions")
    bills_live = _live("bills")
    exec_live = _live("executive_actions")
    sol_live = _live("solicitations")
    has_veto = any("veto" in str(e.get("title") or "").lower() for e in exec_live)

    score = 2
    if gov_live or cab_set_count:
        score += 2 if cab_set_count >= 6 else 1
    if len(lfb_live) >= 15:
        score += 1
    if has_veto:
        score += 2
    if len(bills_live) >= 25:
        score += 1
    if len(sol_live) >= 3:
        score += 1
    if cab_set_count >= 10:
        score += 1
    dial = max(2, min(10, score))
    if dial <= 4:
        tier = "Routine / Quiet"
    elif dial <= 7:
        tier = "Notable / Interesting"
    else:
        tier = "Blockbuster / Major Development"
    return {"style": "Velvet Scalpel", "columnist": "Auggie Kowalski", "dial": dial, "tier": tier, "prompt_version": "7.2.0"}


def build_digest(sections: dict[str, list[dict[str, Any]]], focus_agencies: list[str], state_path: Path | None = None, archive_path: Path | None = None, now_utc: dt.datetime | None = None) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    """Generate a focus-agency Daily Digest rollup from content sections."""
    candidates: list[dict[str, Any]] = []
    for section_name, rows in sections.items():
        if section_name == "officials":
            continue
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
    edition, archive, digest_state = build_or_roll_auggie_edition(
        sections, state_path=state_path, archive_path=archive_path, now_utc=now_utc
    )
    digest_obj = {
        "generated_at_utc": (now_utc or dt.datetime.now(dt.timezone.utc)).isoformat(timespec="seconds"),
        "date_cst": edition["date"],
        "columnist": "Auggie Kowalski",
        "writing_style": "Velvet Scalpel",
        "first_published_cst": edition["first_published_cst"],
        "last_checked_cst": edition["last_checked_cst"],
        "author_mode": edition.get("author_mode", "deterministic_auggie"),
        "cabinet_summary": compute_cabinet_summary(sections.get("cabinet_tracker")),
        "notice": edition.get("notice"),
        "long_headline": edition["headline"],
        "story_paragraphs": edition["story_paragraphs"],
        "bottom_line": edition["bottom_line"],
        "updates": edition.get("updates", []),
        "featured_special": (
            (lambda _sp: {
                "slug": _sp["slug"],
                "headline": _sp["headline"],
                "subject": _sp["subject"],
                "category": _sp["category"],
                "date": _sp["date"],
            })(next((s for s in (archive.get("specials") or []) if isinstance(s, dict) and s.get("slug")), None))
            if isinstance(archive, dict) and any(isinstance(s, dict) and s.get("slug") for s in (archive.get("specials") or []))
            else None
        ),
        "highlights": highlights,
        "by_agency": by_agency,
    }
    return digest_obj, archive, digest_state


_IT_PROCUREMENT_RE = re.compile(
    r"\b(software|saas|cloud|azure|aws|salesforce|crm|cyber(?:security)?|network|"
    r"erp|data(?:base)?|analytics|artificial\s+intelligence|\bai\b|information\s+technology|"
    r"\bit\b|moderniz|enterprise|consulting|endpoint|identity|security\s+operations|"
    r"portal|application\s+development|managed\s+services|telecom|mainframe|gis)\b",
    re.IGNORECASE,
)


def _is_it_procurement_text(text: str) -> bool:
    return bool(_IT_PROCUREMENT_RE.search(str(text or "")))


def _detect_focus_agencies(text: str) -> list[str]:
    t = str(text or "").lower()
    hits: list[str] = []
    checks = [
        ("DOA/DET", ("doa", "department of administration", "enterprise technology", "division of enterprise", "det ")),
        ("DHS", ("dhs", "health services", "medicaid", "foodshare")),
        ("DWD", ("dwd", "workforce development", "unemployment insurance", "job service")),
        ("DOT", ("wisdot", "dot ", "department of transportation", "dmv", "highway")),
        ("ETF", ("etf", "employee trust funds", "wrs", "retirement")),
        ("DCF", ("dcf", "children and families", "child support", "wisconsin shares")),
        ("UW System", ("uw system", "university of wisconsin", "universities of wisconsin", "uw-madison", "uw ")),
    ]
    for code, kws in checks:
        if any(k in t for k in kws):
            hits.append(code)
    return hits


def _detect_solicitation_type(text: str) -> str:
    t = str(text or "")
    if re.search(r"\bRFI\b|Request\s+for\s+Information", t, re.IGNORECASE):
        return "RFI"
    if re.search(r"\bRFP\b|Request\s+for\s+Proposal", t, re.IGNORECASE):
        return "RFP"
    if re.search(r"\bRFB\b|Request\s+for\s+Bid", t, re.IGNORECASE):
        return "RFB"
    if re.search(r"Simplified\s+Bid|\bSB\b", t, re.IGNORECASE):
        return "Simplified Bid"
    return "Other"


def _detect_notice_category(text: str) -> str:
    t = str(text or "").lower()
    if any(w in t for w in ("rfp", "rfb", "rfi", "bid", "solicitation", "procurement", "proposal")):
        return "Bid/RFP"
    if any(w in t for w in ("public hearing", "hearing notice")):
        return "Public Hearing"
    if any(w in t for w in ("rulemaking", "administrative rule", "clearinghouse rule", "scope statement", "ch. 227")):
        return "Rulemaking"
    if any(w in t for w in ("meeting", "agenda", "board", "commission", "committee")):
        return "Meeting"
    return "Legal/Notice"


def _extract_iso_date_str(text: str) -> str:
    iso, _ = extract_date_time(str(text or ""))
    return iso


def parse_vendornet_html(
    html_bytes: bytes,
    base_url: str = "https://vendornet.wi.gov/",
    esupplier_url: str = "https://esupplier.wi.gov/",
) -> list[dict[str, Any]]:
    """Parse public VendorNet HTML bid tables or card listings."""
    results: list[dict[str, Any]] = []
    if BeautifulSoup is None:
        return results
    soup = BeautifulSoup(html_bytes, "html.parser")
    seen_keys: set[str] = set()

    for tr in soup.find_all("tr"):
        cells = tr.find_all("td")
        if len(cells) < 2:
            continue
        row_text = re.sub(r"\s+", " ", tr.get_text(" ", strip=True))
        if len(row_text) < 12:
            continue
        if not re.search(r"\b(RFP|RFB|RFI|Bid|Simplified|Solicitation|Award|Open|Closed)\b", row_text, re.IGNORECASE):
            continue
        a = tr.find("a", href=True)
        href = urljoin(base_url, a["href"]) if a else base_url
        col_texts = [re.sub(r"\s+", " ", c.get_text(" ", strip=True)) for c in cells]

        # Heuristic field extraction from table columns
        bid_id_m = re.search(r"\b([A-Z]{2,5}[-\s]?(?:RFP|RFB|RFI|SB)?[-\s]?\d{2,}[A-Z0-9-]*)\b", row_text)
        bid_id = bid_id_m.group(1).strip() if bid_id_m else (col_texts[0][:32] if col_texts else f"VN-{len(results)+1}")
        title = ""
        if a and len(a.get_text(" ", strip=True)) >= 6:
            title = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
        else:
            title = max(col_texts, key=len)
        title = title[:200]

        key = f"{bid_id}|{href}"
        if key in seen_keys:
            continue
        seen_keys.add(key)

        sol_type = _detect_solicitation_type(row_text)
        status_m = re.search(r"\b(Open|Awarded|Closed|Canceled|Cancelled|Pending|Intent to Award)\b", row_text, re.IGNORECASE)
        sol_status = status_m.group(1).title() if status_m else "Open"

        dates_found: list[str] = []
        for ct in col_texts:
            d = _extract_iso_date_str(ct)
            if d:
                dates_found.append(d)
        if not dates_found:
            d_all = _ISO_DATE_RE.findall(row_text)
            dates_found = ["-".join(x) for x in d_all]
        posted_date = dates_found[0] if len(dates_found) >= 1 else ""
        due_date = dates_found[-1] if len(dates_found) >= 2 else (dates_found[0] if len(dates_found) == 1 and "due" in row_text.lower() else "")
        _, due_time = extract_date_time(row_text)

        agency = ""
        for ct in col_texts:
            if _detect_focus_agencies(ct) or any(w in ct.lower() for w in ("department", "university", "division", "office of", "board", "authority")):
                agency = ct[:90]
                break
        focus_ags = _detect_focus_agencies(f"{agency} {title} {row_text}")
        is_it = _is_it_procurement_text(f"{title} {row_text}")
        topics = ["Procurement & Contracting"]
        if is_it:
            topics.append("IT Modernization")

        results.append({
            "id": f"vn-{re.sub(r'[^a-z0-9]+', '-', bid_id.lower()).strip('-') or len(results)+1}",
            "bid_id": bid_id,
            "title": title,
            "type": sol_type,
            "agency": agency or (focus_ags[0] if focus_ags else "State of Wisconsin"),
            "agencies": focus_ags or ["Cross-Agency"],
            "focus_agencies": focus_ags,
            "status": sol_status,
            "posted_date": posted_date,
            "due_date": due_date,
            "due_time": due_time,
            "date": due_date or posted_date,
            "is_it_related": is_it,
            "topics": topics,
            "url": href,
            "esupplier_url": esupplier_url,
            "data_origin": "live",
        })
    return results


def scrape_vendornet_bids(config: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Fetch public Wisconsin VendorNet RFIs/RFPs/RFBs via homepage link discovery (no dead /Bids.aspx)."""
    sources = config.get("sources", {})
    home_url = sources.get("vendornet_url") or "https://vendornet.wi.gov/"
    bids_url = sources.get("vendornet_bids_url") or "https://vendornet.wi.gov/Bids"
    esup_url = sources.get("esupplier_url") or "https://esupplier.wi.gov/"
    kw = _net_kwargs(config, timeout_override=20)
    status = make_status("VendorNet RFIs / RFPs / RFBs", bids_url, "vendornet_blazor_playwright+discover")
    items: list[dict[str, Any]] = []
    errors: list[str] = []
    pw_ok, pw_code, pw_raw, pw_xhrs, pw_err = _fetch_rendered_html(
        bids_url,
        wait_ms=6500,
        timeout_ms=25000,
        wait_selector="table tbody tr, a[href*='Bid'], a[href*='bid'], .mud-table-row",
    )
    if pw_ok and pw_raw:
        status["http_status"] = pw_code or 200
        status["ok"] = True
        p_cnt, p_samples, p_hint = _collect_html_diagnostics(pw_raw, bids_url)
        status["raw_links_found"] = p_cnt
        parsed = parse_vendornet_html(pw_raw, bids_url, esupplier_url=esup_url)
        if parsed:
            status["matched_count"] = status["count"] = len(parsed)
            return parsed, status
        if p_samples:
            status["sample_unmatched_hrefs"] = p_samples[:5]
        extra = f"xhr={','.join(pw_xhrs[:3])}" if pw_xhrs else ""
        if extra or p_hint:
            errors.append(f"pw_0_matched ({'; '.join(x for x in (extra, p_hint) if x)})")
    elif pw_err and pw_err != "playwright_not_installed":
        errors.append(pw_err)
    last_raw = b""
    last_url = home_url

    ok, code, home_raw, err = fetch_url(home_url, **kw)
    status["http_status"] = code or status["http_status"]
    candidates: list[str] = []
    if ok:
        status["ok"] = True
        last_raw = home_raw
        raw_cnt, samples, hint = _collect_html_diagnostics(home_raw, home_url)
        status["raw_links_found"] = raw_cnt
        parsed = parse_vendornet_html(home_raw, home_url, esupplier_url=esup_url)
        if parsed:
            items = parsed
        else:
            candidates = _discover_vendornet_bid_links(home_raw, home_url)
            if not candidates and hint:
                errors.append(f"0 matched on homepage ({hint})")
            if samples and not candidates:
                status["sample_unmatched_hrefs"] = samples[:5]
    elif err:
        errors.append(f"{home_url}: {err}")

    if not items and candidates:
        for cand in candidates:
            c_ok, c_code, c_raw, c_err = fetch_url(cand, **kw)
            if c_code and not status["http_status"]:
                status["http_status"] = c_code
            if c_ok:
                last_raw, last_url = c_raw, cand
                c_cnt, c_samples, c_hint = _collect_html_diagnostics(c_raw, cand)
                status["raw_links_found"] += c_cnt
                parsed = parse_vendornet_html(c_raw, cand, esupplier_url=esup_url)
                if parsed:
                    items = parsed
                    status["url"] = cand
                    break
                if not status.get("sample_unmatched_hrefs") and c_samples:
                    status["sample_unmatched_hrefs"] = c_samples[:5]
                if c_hint:
                    errors.append(f"{cand}: 0 matched ({c_hint})")
            elif c_err:
                errors.append(f"{cand}: {c_err}")

    if not items and last_raw and not status.get("sample_unmatched_hrefs"):
        _, samples, hint = _collect_html_diagnostics(last_raw, last_url)
        status["sample_unmatched_hrefs"] = samples[:5]
        if hint and hint not in " ".join(errors):
            errors.append(hint)

    status["matched_count"] = status["count"] = len(items)
    status["error"] = "; ".join(errors[:2])
    return items, status


def parse_public_notices_html(
    html_bytes: bytes,
    base_url: str = "https://publicnotices.wisconsin.gov/Search",
) -> list[dict[str, Any]]:
    """Parse Wisconsin Public Notices Search HTML results."""
    results: list[dict[str, Any]] = []
    if BeautifulSoup is None:
        return results
    soup = BeautifulSoup(html_bytes, "html.parser")
    seen_urls: set[str] = set()

    # Check table rows and result cards/articles
    nodes = list(soup.find_all("tr")) + list(soup.select(".notice-item, .search-result, .result-item, .grid-row, [id*='Grid'] tr, [class*='notice'], article, .card"))
    for node in nodes:
        text = re.sub(r"\s+", " ", node.get_text(" ", strip=True))
        if len(text) < 25:
            continue
        a = node.find("a", href=True)
        if not a:
            continue
        href = urljoin(base_url, a["href"])
        if href in seen_urls or href.rstrip("/") == base_url.rstrip("/"):
            continue
        if any(skip in href.lower() for skip in ("javascript:", "#", "/login", "/register", "/about", "/help")):
            continue
        title = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
        if len(title) < 6:
            continue
        seen_urls.add(href)

        nid_m = re.search(r"(?:id|notice)[=/]([A-Za-z0-9-]+)", href, re.IGNORECASE)
        notice_id = nid_m.group(1) if nid_m else f"PN-{len(results)+1}"
        category = _detect_notice_category(text)
        focus_ags = _detect_focus_agencies(text)
        is_it = _is_it_procurement_text(text)

        county_m = re.search(r"\b((?:Fond du Lac|Eau Claire|La Crosse|Green Lake|St\.?\s+Croix|County)|(?:Adams|Ashland|Barron|Bayfield|Brown|Buffalo|Burnett|Calumet|Chippewa|Clark|Columbia|Crawford|Dane|Dodge|Door|Douglas|Dunn|Florence|Forest|Grant|Green|Iowa|Iron|Jackson|Jefferson|Juneau|Kenosha|Kewaunee|Lafayette|Langlade|Lincoln|Manitowoc|Marathon|Marinette|Marquette|Menominee|Milwaukee|Monroe|Oconto|Oneida|Outagamie|Ozaukee|Pepin|Pierce|Polk|Portage|Price|Racine|Richland|Rock|Rusk|Sauk|Sawyer|Shawano|Sheboygan|Taylor|Trempealeau|Vernon|Vilas|Walworth|Washburn|Washington|Waukesha|Waupaca|Waushara|Winnebago|Wood))\s+County\b", text)
        county = f"{county_m.group(1)} County" if county_m else "Statewide"

        pub_m = re.search(r"published\s*[:\-]?\s*([A-Za-z0-9,/\s-]{6,22})", text, re.IGNORECASE)
        pub_date = _extract_iso_date_str(pub_m.group(1)) if pub_m else _extract_iso_date_str(text)
        deadline_date = ""
        dl_m = re.search(r"(?:deadline|due|comment\s+deadline)\s*(?:date|on|by|:)?\s*([A-Za-z0-9,/\s-]{6,24})", text, re.IGNORECASE) or re.search(r"(?:hearing|meeting)\s*(?:date|on|:)\s*([A-Za-z0-9,/\s-]{6,24})", text, re.IGNORECASE)
        if dl_m:
            deadline_date = _extract_iso_date_str(dl_m.group(1))

        entity = focus_ags[0] if focus_ags else (county if county != "Statewide" else "State / Local Notice")
        topics: list[str] = []
        if is_it:
            topics.append("IT Modernization")
        if category == "Bid/RFP":
            topics.append("Procurement & Contracting")

        results.append({
            "id": f"pn-{re.sub(r'[^a-z0-9]+', '-', notice_id.lower()).strip('-') or len(results)+1}",
            "notice_id": notice_id,
            "title": title[:200],
            "entity": entity,
            "agencies": focus_ags or ["Cross-Agency"],
            "focus_agencies": focus_ags,
            "category": category,
            "county": county,
            "published_date": pub_date,
            "deadline_date": deadline_date,
            "date": deadline_date or pub_date,
            "is_it_related": is_it,
            "topics": topics,
            "snippet": text[:280],
            "url": href,
            "data_origin": "live",
        })
    return results


def scrape_public_notices(config: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Fetch official Wisconsin Public Notices search page with full HTML/form diagnostics."""
    sources = config.get("sources", {})
    url = sources.get("public_notices_url") or "https://publicnotices.wisconsin.gov/Search"
    kw = _net_kwargs(config, timeout_override=20)
    status = make_status("Wisconsin Public Notices", url, "public_notices_playwright+html")
    items: list[dict[str, Any]] = []
    err_msg = ""
    pw_ok, pw_code, pw_raw, pw_xhrs, pw_err = _fetch_rendered_html(url, wait_ms=4000, timeout_ms=18000, click_search=True)
    if pw_ok and pw_raw:
        status["http_status"] = pw_code or 200
        status["ok"] = True
        p_cnt, p_samples, p_hint = _collect_html_diagnostics(pw_raw, url)
        status["raw_links_found"] = p_cnt
        items = parse_public_notices_html(pw_raw, url)
        if items:
            status["matched_count"] = status["count"] = len(items)
            return items, status
        if p_samples:
            status["sample_unmatched_hrefs"] = p_samples[:5]
        extra = f"xhr={','.join(pw_xhrs[:3])}" if pw_xhrs else ""
        err_msg = f"pw 0 matched from {p_cnt} anchors ({'; '.join(x for x in (extra, p_hint) if x)})"
        status["matched_count"] = status["count"] = 0
        status["error"] = err_msg
        return [], status
    elif pw_err and pw_err != "playwright_not_installed":
        err_msg = pw_err

    ok, code, raw, err = fetch_url(url, **kw)
    status["http_status"] = code or status["http_status"]
    if ok:
        status["ok"] = True
        raw_cnt, samples, hint = _collect_html_diagnostics(raw, url)
        status["raw_links_found"] = raw_cnt
        items = parse_public_notices_html(raw, url)
        if not items:
            for obj in _extract_jsonld_items(raw):
                title = str(obj.get("name") or obj.get("headline") or "").strip()
                link = str(obj.get("url") or "").strip()
                if title and link:
                    items.append({
                        "id": f"pn-ld-{len(items)+1}",
                        "notice_id": f"PN-LD-{len(items)+1}",
                        "title": title[:200],
                        "entity": "State / Local Notice",
                        "agencies": ["Cross-Agency"],
                        "focus_agencies": _detect_focus_agencies(title),
                        "category": _detect_notice_category(title),
                        "county": "Statewide",
                        "published_date": _extract_iso_date_str(str(obj.get("datePublished") or "")),
                        "deadline_date": "",
                        "date": _extract_iso_date_str(str(obj.get("datePublished") or "")),
                        "is_it_related": _is_it_procurement_text(title),
                        "topics": [],
                        "snippet": str(obj.get("description") or title)[:280],
                        "url": urljoin(url, link),
                        "data_origin": "live",
                    })
        if not items:
            status["sample_unmatched_hrefs"] = samples[:5]
            fb_msg = f"0 matched from {raw_cnt} anchors" + (f" ({hint})" if hint else "")
            err_msg = f"{err_msg}; {fb_msg}" if err_msg else fb_msg
    elif err:
        err_msg = f"{err_msg}; {err}" if err_msg else err

    items = _age_out_public_meetings(items)
    status["matched_count"] = status["count"] = len(items)
    status["error"] = err_msg
    return items, status



_GOV_FILTER_RE = re.compile(
    r"\b(crowley|godlewski|governor|cabinet|secretary|appointment|appoints|transition|"
    r"policy\s+advisory|boards?\s+and\s+commissions?|executive\s+order|inauguration)\b",
    re.IGNORECASE,
)


def _classify_governor_update(text: str) -> str:
    t = str(text or "").lower()
    if any(k in t for k in ("appoint", "cabinet", "secretary", "commissioner", "department of")):
        return "Cabinet Appointment"
    if "policy advisory" not in t and re.search(r"\b(chief of staff|director|senior staff|senior advisor|press secretary|legal counsel)\b", t):
        return "Senior Staff"
    if any(k in t for k in ("board", "commission", "apply to serve")):
        return "Boards & Commissions"
    if any(k in t for k in ("executive order", "veto", "enacted", "signs")):
        return "Executive Action"
    if any(k in t for k in ("policy", "initiative", "priority", "plan", "lower costs", "affordable housing", "workforce")):
        return "Initiative / Policy"
    return "Press Release"


def parse_governor_transition_html(
    html_bytes: bytes,
    base_url: str,
    filter_keywords: bool = False,
) -> list[dict[str, Any]]:
    """Parse official Crowley transition pages, campaign initiatives, or WisPolitics press releases."""
    items: list[dict[str, Any]] = []
    if BeautifulSoup is None:
        return items
    soup = BeautifulSoup(html_bytes, "html.parser")
    # Remove accessibility/navigation/header/footer chrome before scanning links
    for chrome in soup.select('nav, header, footer, [role="navigation"], [role="banner"], [role="contentinfo"], .sr-only, .visually-hidden, .skip-link'):
        chrome.decompose()
    seen: set[str] = set()
    for a in soup.find_all("a", href=True):
        raw_href = str(a.get("href") or "").strip()
        if not raw_href or raw_href.startswith("#"):
            continue
        title = re.sub(r"[\u200b-\u200f\ufeff]+", "", a.get_text(" ", strip=True))
        title = re.sub(r"\s+", " ", title).strip()
        if len(title) < 12 or len(title) > 220:
            continue
        href = urljoin(base_url, raw_href).split("#")[0]
        if href in seen or _is_junk_nav_item(title, raw_href=raw_href, url=href):
            continue
        ctx = extract_row_context(a)
        if filter_keywords and not _GOV_FILTER_RE.search(f"{title} {ctx}"):
            continue
        date_str = _extract_iso_date_str(ctx)
        if not _is_credible_governor_story(title, url=href, date_str=date_str):
            continue
        seen.add(href)
        cat = _classify_governor_update(f"{title} {ctx}")
        focus_ags = _detect_focus_agencies(f"{title} {ctx}")
        items.append({
            "id": f"gov-{abs(hash(href)) % 10**8}",
            "title": title,
            "category": cat,
            "agencies": focus_ags or ["Executive"],
            "focus_agencies": focus_ags,
            "date": date_str,
            "status": cat,
            "summary": ctx[:240],
            "url": href,
            "source_host": base_url.split("/")[2] if "//" in base_url else base_url,
            "data_origin": "live",
        })
    return items[:40]


def build_seeded_governor_data(config: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Verified Dec 2026 Governor-elect David Crowley transition baseline (clearly marked seeded_sample)."""
    sources = config.get("sources", {})
    crowley_home = sources.get("crowley_home_url", "https://crowley.wi.gov/Pages/Home.aspx")
    policy_url = sources.get("crowley_policy_url", "https://crowley.wi.gov/Pages/PolicyCommittees.aspx")
    r1_url = "https://www.wispolitics.com/2026/gov-elect-crowley-announces-key-cabinet-appointments/"
    r2_url = "https://www.wispolitics.com/2026/gov-elect-crowley-announces-second-round-of-key-cabinet-appointments/"
    r4_url = "https://www.wispolitics.com/2026/crowley-announces-final-cabinet-picks/"
    evers_cab = sources.get("evers_cabinet_url", "https://evers.wi.gov/Pages/about/cabinet.aspx")

    cabinet = [
        {"agency": "Department of Administration (DOA)", "agency_code": "DOA/DET", "focus": True, "incoming_name": "Jenni Dye", "status": "Announced", "outgoing_name": "Kathy Blumenfeld", "announced_date": "2026-12-14", "source_url": r1_url, "data_origin": "seeded_sample"},
        {"agency": "Department of Children & Families (DCF)", "agency_code": "DCF", "focus": True, "incoming_name": "Nadya Pérez-Reyes", "status": "Carryover", "outgoing_name": "Nadya Pérez-Reyes (Acting)", "announced_date": "2026-12-14", "source_url": r1_url, "data_origin": "seeded_sample"},
        {"agency": "Department of Workforce Development (DWD)", "agency_code": "DWD", "focus": True, "incoming_name": "Corey Gall", "status": "Announced", "outgoing_name": "Amy Pechacek", "announced_date": "2026-12-14", "source_url": r1_url, "data_origin": "seeded_sample"},
        {"agency": "WHEDA (Housing & Economic Dev. Authority)", "agency_code": "WHEDA", "focus": False, "incoming_name": "Teig Whaley-Smith", "status": "Announced", "outgoing_name": "Elmer Moore Jr.", "announced_date": "2026-12-14", "source_url": r1_url, "data_origin": "seeded_sample"},
        {"agency": "Department of Revenue (DOR)", "agency_code": "DOR", "focus": False, "incoming_name": "Scott F. Brown", "status": "Announced", "outgoing_name": "David Casey", "announced_date": "2026-12-17", "source_url": r2_url, "data_origin": "seeded_sample"},
        {"agency": "Department of Veterans Affairs (DVA)", "agency_code": "DVA", "focus": False, "incoming_name": "Deborah McGrath", "status": "Announced", "outgoing_name": "James Bond", "announced_date": "2026-12-17", "source_url": r2_url, "data_origin": "seeded_sample"},
        {"agency": "Department of Corrections (DOC)", "agency_code": "DOC", "focus": False, "incoming_name": "Jared Hoy", "status": "Carryover", "outgoing_name": "Jared Hoy", "announced_date": "2026-12-17", "source_url": r2_url, "data_origin": "seeded_sample"},
        {"agency": "Department of Natural Resources (DNR)", "agency_code": "DNR", "focus": False, "incoming_name": "Karen Hyun", "status": "Carryover", "outgoing_name": "Karen Hyun", "announced_date": "2026-12-16", "source_url": r2_url, "data_origin": "seeded_sample"},
        {"agency": "Department of Health Services (DHS)", "agency_code": "DHS", "focus": True, "incoming_name": "Shakita LaGrant-McClain", "status": "Announced", "outgoing_name": "Kirsten Johnson", "announced_date": "2026-12-30", "source_url": r4_url, "data_origin": "seeded_sample"},
        {"agency": "Department of Transportation (DOT)", "agency_code": "DOT", "focus": True, "incoming_name": "", "status": "Pending", "outgoing_name": "Kristina Boardman", "announced_date": "", "source_url": evers_cab, "data_origin": "seeded_sample"},
        {"agency": "Department of Employee Trust Funds (ETF)", "agency_code": "ETF", "focus": True, "incoming_name": "", "status": "Pending", "outgoing_name": "John Voelker", "announced_date": "", "source_url": evers_cab, "data_origin": "seeded_sample"},
        {"agency": "Dept. of Safety & Professional Services (DSPS)", "agency_code": "DSPS", "focus": False, "incoming_name": "Kelly Westlund", "status": "Announced", "outgoing_name": "Dan Hereth", "announced_date": "2026-12-30", "source_url": r4_url, "data_origin": "seeded_sample"},
        {"agency": "Office of the Commissioner of Insurance (OCI)", "agency_code": "OCI", "focus": False, "incoming_name": "Noah A. Fenceroy", "status": "Announced", "outgoing_name": "Nathan Houdek", "announced_date": "2026-12-30", "source_url": r4_url, "data_origin": "seeded_sample"},
        {"agency": "Department of Tourism", "agency_code": "Tourism", "focus": False, "incoming_name": "", "status": "Pending", "outgoing_name": "Anne Sayers", "announced_date": "", "source_url": evers_cab, "data_origin": "seeded_sample"},
        {"agency": "WEDC (Economic Development Corp.)", "agency_code": "WEDC", "focus": False, "incoming_name": "", "status": "Pending", "outgoing_name": "Missy Hughes", "announced_date": "", "source_url": evers_cab, "data_origin": "seeded_sample"},
    ]

    updates = [
        {"id": "gov-cab-r2", "title": "Gov.-elect Crowley Announces Second Round of Cabinet Appointments (DOR, DVA, DOC, DNR)", "category": "Cabinet Appointment", "agencies": ["DOR", "DVA", "DOC", "DNR"], "focus_agencies": [], "date": "2026-12-17", "status": "Announced", "summary": "Named Scott F. Brown (Revenue), Deborah McGrath (Veterans Affairs), Jared Hoy (Corrections carryover), and DNR leadership.", "url": r2_url, "source_host": "wispolitics.com", "data_origin": "seeded_sample"},
        {"id": "gov-cab-r1", "title": "Gov.-elect Crowley Announces First Round of Cabinet Appointments (DOA, DCF, DWD, WHEDA)", "category": "Cabinet Appointment", "agencies": ["DOA/DET", "DCF", "DWD"], "focus_agencies": ["DOA/DET", "DCF", "DWD"], "date": "2026-12-14", "status": "Announced", "summary": "Named Jenni Dye (DOA), Nadya Pérez-Reyes (DCF), Corey Gall (DWD), and Teig Whaley-Smith (WHEDA) ahead of Jan. 4, 2027 inauguration.", "url": r1_url, "source_host": "wispolitics.com", "data_origin": "seeded_sample"},
        {"id": "gov-staff-core", "title": "Crowley Transition Senior Leadership Team", "category": "Senior Staff", "agencies": ["Executive", "DOA/DET"], "focus_agencies": ["DOA/DET"], "date": "2026-12-01", "status": "Senior Staff", "summary": "Key senior transition team includes Jeff Pertl (Chief of Staff), Thad Nation (Transition Director), Priya Bhatia (Policy Director), and Brandon Weathersby (Communications Director).", "url": crowley_home, "source_host": "crowley.wi.gov", "data_origin": "seeded_sample"},
        {"id": "gov-policy-committees", "title": "Policy Advisory Committees & Co-Chairs (Agriculture/Energy, Local Gov, & More)", "category": "Initiative / Policy", "agencies": ["DOA/DET", "DOT", "DWD", "DHS"], "focus_agencies": ["DOA/DET", "DOT", "DWD", "DHS"], "date": "2026-12-10", "status": "Transition Portal", "summary": "Policy advisory committees shaping incoming Crowley administration priorities; co-chairs include Tia Nelson, Will Hsu, Emily Pritzkow, Melissa Agard, and Mark Chambers.", "url": policy_url, "source_host": "crowley.wi.gov", "data_origin": "seeded_sample"},
        {"id": "gov-boards-portal", "title": "Apply to Serve on State Boards, Commissions & Agency Roles", "category": "Boards & Commissions", "agencies": ["Executive"], "focus_agencies": [], "date": "2026-12-01", "status": "Open Rolling", "summary": "Official transition portal for Wisconsinites applying to serve on state boards, commissions, and administration leadership roles.", "url": crowley_home, "source_host": "crowley.wi.gov", "data_origin": "seeded_sample"},
    ]
    return updates, cabinet


_CABINET_ROLE_RE = re.compile(
    r"\b(secretary|deputy\s+secretary|commissioner|chancellor|director|executive\s+director|cabinet)\b",
    re.I,
)
_CABINET_DEPARTURE_RE = re.compile(
    r"\b(retir(?:es|ing|ement)|concludes\s+(?:decades|years|tenure|service)|stepping\s+down|steps\s+down|"
    r"resign(?:s|ed|ing|ation)|depart(?:s|ed|ing|ure)|leaving\s+(?:office|his\s+role|her\s+role|the\s+administration)|"
    r"leaves\s+office|end\s+of\s+(?:his|her|their)\s+(?:tenure|service)|farewell)\b",
    re.I,
)
_CABINET_APPT_RE = re.compile(
    r"\b(appoint(?:s|ed|ment)|names\s+|named\s+|taps\s+|tapped\s+|confirm(?:s|ed)|sworn\s+in|selects\s+|selected\s+)\b",
    re.I,
)
_GOVDELIVERY_RSS_DEFAULT = "https://content.govdelivery.com/accounts/WIGOV/feed.rss"
_WISPOLITICS_RSS_DEFAULTS = [
    "https://www.wispolitics.com/category/news/feed/",
    "https://www.wispolitics.com/category/press-releases/feed/",
]
_WISPOLITICS_NOISE_RE = re.compile(
    r"\b(campaign|endorse[sd]?|endorsement|fundrais(?:e|ing|er)|poll(?:ing|s)?|"
    r"rewind:|week in review|year in preview|upfront|pundit|winners,\s*losers|"
    r"debate|rally|ad\s+buy|tv\s+ad|press\s+release\s+roundup|michael\s+best|"
    r"strategies:|institute:|packers|badgers|brewers|bucks|county\s+executive|"
    r"milwaukee\s+county:|dane\s+county:|baby\s+box|sham)\b",
    re.IGNORECASE,
)
_WISPOLITICS_RELEVANT_RE = re.compile(
    r"\b(cabinet|secretar(?:y|ies)|commissioner|transition|appoint(?:s|ed|ment|ments|ee|ees)?|"
    r"nominat(?:e|ed|es|ion|ions)|resign(?:s|ed|ation)?|depart(?:s|ed|ure)?|step(?:s|ped)?\s+down|"
    r"retir(?:e|es|ed|ing|ement)|chief\s+of\s+staff|general\s+counsel|deputy\s+secretary|"
    r"executive\s+order|commutation[s]?|pardon[s]?|special\s+election|veto(?:es|ed)?|"
    r"state\s+budget|biennial\s+budget|joint\s+finance|jfc|agency\s+request|"
    r"gov\.?\s+(?:evers|crowley)|gov\.-elect\s+crowley|crowley\s+announces|"
    r"department\s+of\s+(?:administration|health\s+services|transportation|revenue|corrections|"
    r"natural\s+resources|workforce\s+development|children\s+and\s+families|"
    r"safety\s+and\s+professional\s+services|veterans\s+affairs|tourism|"
    r"financial\s+institutions|agriculture|justice|employee\s+trust\s+funds)|"
    r"office\s+of\s+the\s+commissioner\s+of\s+insurance|wheda|wedc|"
    r"wisconsin\s+(?:doa|dhs|dot|wisdot|dor|doc|dnr|dwd|dcf|dsps|dva|dfi|datcp|oci|etf|doj))\b",
    re.IGNORECASE,
)


def _is_relevant_wispolitics_item(title: str, summary: str = "") -> bool:
    """Positive gate + noise deny-list for free public WisPolitics RSS items.
    Only accepts cabinet/transition/agency/gubernatorial/budget announcements; skips campaign chatter and fluff.
    """
    t = str(title or "").strip()
    if not t or _WISPOLITICS_NOISE_RE.search(t):
        return False
    return bool(_WISPOLITICS_RELEVANT_RE.search(f"{t} {str(summary or '')[:400]}"))


def _extract_wispolitics_body_html(raw_html: str, max_chars: int = 8000) -> str:
    """Extract clean release text from a public WisPolitics article page (prefers div.post-content)."""
    if not raw_html:
        return ""
    txt = ""
    if BeautifulSoup is not None:
        soup = BeautifulSoup(raw_html, "html.parser")
        for sel in ("div.post-content", "article .entry-content", ".entry-content", "article", "main"):
            el = soup.select_one(sel)
            if el is not None:
                for tag in el(["script", "style", "noscript", "aside", "nav"]):
                    tag.decompose()
                cand = re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip()
                if len(cand) >= 80:
                    txt = cand
                    break
    if not txt:
        txt = _strip_html_plain(raw_html)
    for marker in ("See the release:", "Share this:", "Related Posts", "Copyright ©"):
        pos = txt.find(marker)
        if pos > 250:
            txt = txt[:pos].strip()
    return txt[:max_chars]


def _fetch_wispolitics_article_text(url: str, timeout: int = 12, max_chars: int = 8000) -> str:
    """Fetch public release text from a verified wispolitics.com URL."""
    u = str(url or "").strip()
    if not u.lower().startswith(("http://", "https://")) or requests is None:
        return ""
    from urllib.parse import urlparse
    host = (urlparse(u).hostname or "").lower()
    if not (host == "wispolitics.com" or host.endswith(".wispolitics.com")):
        return ""
    try:
        resp = requests.get(
            u,
            timeout=timeout,
            headers={"User-Agent": "Mozilla/5.0 (compatible; WI-Budget-Tracker/7.9.28)"},
        )
        if resp.status_code != 200 or not resp.text:
            return ""
        return _extract_wispolitics_body_html(resp.text, max_chars=max_chars)
    except Exception:
        return ""


def _parse_wispolitics_rss(
    xml_bytes: bytes,
    source_url: str = "",
    fetch_body: bool = False,
    max_body_fetches: int = 6,
) -> list[dict[str, Any]]:
    """Parse free public WisPolitics RSS XML into filtered governor_updates rows."""
    import xml.etree.ElementTree as ET
    from email.utils import parsedate_to_datetime
    import html as _html

    out: list[dict[str, Any]] = []
    if not xml_bytes:
        return out
    try:
        root = ET.fromstring(xml_bytes)
    except Exception:
        return out

    fetched_bodies = 0
    for idx, it in enumerate(root.findall(".//item"), start=1):
        title = re.sub(r"\s+", " ", _html.unescape(it.findtext("title") or "")).strip()
        link = (it.findtext("link") or "").strip()
        pub_raw = (it.findtext("pubDate") or "").strip()
        desc_raw = it.findtext("description") or ""
        if not title or not link:
            continue
        desc_plain = _html.unescape(_strip_html_plain(desc_raw))
        if not _is_relevant_wispolitics_item(title, desc_plain):
            continue

        iso_date = ""
        pub_cst = ""
        if pub_raw:
            try:
                pdt = parsedate_to_datetime(pub_raw)
                if pdt.tzinfo is None:
                    pdt = pdt.replace(tzinfo=dt.timezone.utc)
                local_pdt = pdt.astimezone(_chicago_tz())
                iso_date = local_pdt.strftime("%Y-%m-%d")
                pub_cst = _fmt_chicago_time(pdt)
            except Exception:
                iso_date = _extract_iso_date_str(pub_raw) or ""

        summary = desc_plain[:420].strip() if desc_plain else title[:240]
        is_cab, cab_type = _detect_cabinet_change(title, desc_plain)
        full_text = ""
        if fetch_body and fetched_bodies < max_body_fetches and (is_cab or _CABINET_ROLE_RE.search(f"{title} {desc_plain}") or re.search(r"\b(cabinet|transition|appoint|nominat|resign|depart)\b", f"{title} {desc_plain}", re.IGNORECASE)):
            full_text = _fetch_wispolitics_article_text(link)
            if full_text:
                fetched_bodies += 1
                is_cab2, cab_type2 = _detect_cabinet_change(title, full_text)
                if is_cab2:
                    is_cab, cab_type = is_cab2, cab_type2
                if len(summary) < 180:
                    summary = full_text[:420].strip()

        blob = f"{title} {full_text or summary}"
        agencies = _detect_focus_agencies(blob) or ["Executive"]
        focus = _detect_focus_agencies(blob)
        cat = _classify_governor_update(title)
        if is_cab:
            cat = "Cabinet Departure" if cab_type == "departure" else "Cabinet Appointment"

        slug_tail = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:36] or str(idx)
        row: dict[str, Any] = {
            "id": f"gov-wp-{slug_tail}",
            "title": title[:220],
            "category": cat,
            "agencies": agencies,
            "focus_agencies": focus,
            "is_focus_agency": bool(focus),
            "date": iso_date,
            "published_cst": pub_cst,
            "status": "Cabinet Departure" if cab_type == "departure" else ("Cabinet Appointment" if cab_type == "appointment" else "Press Release"),
            "summary": summary,
            "url": link,
            "source_host": "wispolitics.com",
            "source": "wispolitics_rss",
            "feed_url": source_url,
            "data_origin": "live",
            "is_cabinet_change": is_cab,
            "cabinet_change_type": cab_type,
        }
        if full_text:
            row["full_text"] = full_text
        out.append(row)
    return out


def _fetch_wispolitics_rss_items(
    config: dict[str, Any],
    timeout: int = 12,
    fetch_body: bool = True,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Poll free public WisPolitics RSS feeds, filter for cabinet/agency releases, and dedupe."""
    sources = (config or {}).get("sources") or {}
    if not sources.get("wispolitics_rss_enabled", False):
        return [], []
    feed_urls = list(sources.get("wispolitics_rss_urls") or _WISPOLITICS_RSS_DEFAULTS)
    items: list[dict[str, Any]] = []
    errors: list[str] = []
    seen_urls: set[str] = set()
    seen_titles: set[str] = set()
    if requests is None:
        return items, ["requests unavailable"]
    for fu in feed_urls:
        try:
            resp = requests.get(
                fu,
                timeout=timeout,
                headers={"User-Agent": "Mozilla/5.0 (compatible; WI-Budget-Tracker/7.9.28)"},
            )
            if resp.status_code != 200 or not resp.content:
                errors.append(f"{fu}: HTTP {resp.status_code}")
                continue
            parsed = _parse_wispolitics_rss(resp.content, source_url=fu, fetch_body=fetch_body)
            for row in parsed:
                uk = str(row.get("url") or "").strip().lower()
                tk = _norm_title_key(row.get("title") or "")
                if (uk and uk in seen_urls) or (tk and tk in seen_titles):
                    continue
                if uk:
                    seen_urls.add(uk)
                if tk:
                    seen_titles.add(tk)
                items.append(row)
        except Exception as exc:
            errors.append(f"{fu}: {type(exc).__name__}: {str(exc)[:100]}")
    return items, errors


def _detect_cabinet_change(title: str, summary: str = "") -> tuple[bool, str]:
    """Detect Wisconsin cabinet/agency leadership departures or appointments from official press releases or forwarded text."""
    blob = f"{title} {summary[:12000]}"
    if re.search(r"\b(cabinet\s+(?:appointments?|picks?|selections?|slate|team)|final\s+(?:round\s+of\s+)?cabinet|appointment\s+of\s+secretaries|round\s+of\s+(?:key\s+)?cabinet|names?\s+(?:final\s+)?(?:cabinet|secretaries)|appoints?\s+(?:cabinet|secretaries))\b", blob, re.IGNORECASE):
        return True, "appointment"
    if not _CABINET_ROLE_RE.search(blob):
        return False, ""
    if _CABINET_DEPARTURE_RE.search(blob):
        return True, "departure"
    if _CABINET_APPT_RE.search(blob):
        return True, "appointment"
    return False, ""


def _strip_html_plain(raw_html: str) -> str:
    if not raw_html:
        return ""
    if BeautifulSoup is not None:
        soup = BeautifulSoup(raw_html, "html.parser")
        for tag in soup(["script", "style", "noscript"]):
            tag.decompose()
        txt = soup.get_text(" ", strip=True)
    else:
        txt = re.sub(r"<[^>]+>", " ", raw_html)
    txt = html_lib.unescape(txt) if "html_lib" in globals() else re.sub(r"&amp;", "&", txt)
    return re.sub(r"\s+", " ", txt).strip()


def _parse_govdelivery_rss(xml_bytes: bytes) -> list[dict[str, Any]]:
    """Parse official State of Wisconsin GovDelivery RSS XML into structured governor_updates rows."""
    import xml.etree.ElementTree as ET
    from email.utils import parsedate_to_datetime
    import html as _html

    out: list[dict[str, Any]] = []
    if not xml_bytes:
        return out
    try:
        root = ET.fromstring(xml_bytes)
    except Exception:
        return out

    for idx, it in enumerate(root.findall(".//item"), start=1):
        title = re.sub(r"\s+", " ", _html.unescape(it.findtext("title") or "")).strip()
        link = (it.findtext("link") or "").strip()
        pub_raw = (it.findtext("pubDate") or "").strip()
        desc_raw = it.findtext("description") or ""
        if not title or not link:
            continue

        iso_date = ""
        pub_cst = ""
        if pub_raw:
            try:
                pdt = parsedate_to_datetime(pub_raw)
                if pdt.tzinfo is None:
                    pdt = pdt.replace(tzinfo=dt.timezone.utc)
                local_pdt = pdt.astimezone(_chicago_tz())
                iso_date = local_pdt.strftime("%Y-%m-%d")
                pub_cst = _fmt_chicago_time(pdt)
            except Exception:
                iso_date = _extract_iso_date_str(pub_raw) or ""

        desc_plain = _html.unescape(_strip_html_plain(desc_raw))
        summary = desc_plain[:420].strip() if desc_plain else title[:240]
        agencies = _detect_focus_agencies(f"{title} {summary}") or ["Executive"]
        focus = _detect_focus_agencies(f"{title} {summary}")
        is_cab, cab_type = _detect_cabinet_change(title, summary)

        cat = _classify_governor_update(title)
        if is_cab:
            cat = "Cabinet Departure" if cab_type == "departure" else "Cabinet Appointment"
        elif title.lower().startswith("press release:"):
            cat = "Press Release"

        out.append({
            "id": f"gov-gd-{idx}",
            "title": title[:220],
            "category": cat,
            "agencies": agencies,
            "focus_agencies": focus,
            "is_focus_agency": bool(focus),
            "date": iso_date,
            "published_cst": pub_cst,
            "status": "Cabinet Departure" if cab_type == "departure" else ("Cabinet Appointment" if cab_type == "appointment" else "Press Release"),
            "summary": summary,
            "url": link,
            "source_host": "content.govdelivery.com",
            "source": "govdelivery_rss",
            "data_origin": "live",
            "is_cabinet_change": is_cab,
            "cabinet_change_type": cab_type,
        })
    return out


def _fetch_govdelivery_bulletin_text(url: str, timeout: int = 12, max_chars: int = 6000) -> str:
    """Fetch full official plain-text announcement from a GovDelivery bulletin URL for deep Auggie reporting."""
    if not url or "govdelivery.com" not in url.lower() or requests is None:
        return ""
    try:
        resp = requests.get(
            url,
            timeout=timeout,
            headers={"User-Agent": "Mozilla/5.0 (compatible; WI-Budget-Tracker/7.9.18)"},
        )
        if resp.status_code != 200 or not resp.text:
            return ""
        txt = _strip_html_plain(resp.text)
        # Drop boilerplate GovDelivery footer if present
        for marker in ("STAY CONNECTED:", "SUBSCRIBER SERVICES:", "Questions for Wisconsin?"):
            pos = txt.find(marker)
            if pos > 300:
                txt = txt[:pos].strip()
        return txt[:max_chars]
    except Exception:
        return ""


def scrape_governor_transition(config: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Scrape official Crowley transition, campaign, Evers cabinet baseline, and WisPolitics press releases."""
    sources = config.get("sources", {})
    gd_url = sources.get("govdelivery_rss_url", _GOVDELIVERY_RSS_DEFAULT)
    urls = [
        ("govdelivery/WIGOV", gd_url, False, True),
        ("crowley.wi.gov", sources.get("crowley_home_url", "https://crowley.wi.gov/Pages/Home.aspx"), False, True),
        ("crowley.wi.gov/policy", sources.get("crowley_policy_url", "https://crowley.wi.gov/Pages/PolicyCommittees.aspx"), False, True),
        ("crowleyforwi.com", sources.get("crowley_campaign_url", "https://www.crowleyforwi.com/"), True, False),
        ("evers.wi.gov/cabinet", sources.get("evers_cabinet_url", "https://evers.wi.gov/Pages/about/cabinet.aspx"), False, True),
    ]
    # WisPolitics RSS disabled by default in v7.9.29 (Cloudflare/Kinsta WAF returns HTTP 403 to GitHub Actions).
    # Set sources.wispolitics_rss_enabled=true in config.json to re-enable.
    if sources.get("wispolitics_rss_enabled", False):
        wp_urls = list(sources.get("wispolitics_rss_urls") or _WISPOLITICS_RSS_DEFAULTS)
        for wp_u in wp_urls:
            urls.append(("wispolitics.com/rss", wp_u, True, False))
    kw = _net_kwargs(config, timeout_override=15)
    kw["max_retries"] = 1
    kw["legis_delay_sec"] = 0.8
    status = make_status("Governor Transition & Cabinet", gd_url, "govdelivery_rss+crowley_transition+evers_baseline")
    updates: list[dict[str, Any]] = []
    errors: list[str] = []
    t0 = time.monotonic()

    for label, u, filt, is_primary in urls:
        if (time.monotonic() - t0) >= 45.0:
            errors.append("Hit 45s transition time budget")
            break
        ok, code, raw, err = fetch_url(u, **kw)
        if is_primary or status["http_status"] is None:
            status["http_status"] = code or status["http_status"]
        elif ok and status["http_status"] != 200:
            status["http_status"] = code or status["http_status"]
        if ok:
            status["ok"] = True
            if "govdelivery.com" in u.lower() and u.lower().endswith(".rss"):
                parsed = _parse_govdelivery_rss(raw)
                cab_hits = sum(1 for p in parsed if p.get("is_cabinet_change"))
                _log(f"  [govdelivery] parsed {len(parsed)} bulletins ({cab_hits} cabinet change(s))")
            elif "wispolitics.com" in u.lower() and (u.endswith("/feed/") or b"<rss" in raw[:500].lower()):
                parsed = _parse_wispolitics_rss(raw, source_url=u, fetch_body=True)
                wp_cab_hits = sum(1 for p in parsed if p.get("is_cabinet_change"))
                _log(f"  [wispolitics-rss] {u} -> {len(parsed)} relevant release(s) ({wp_cab_hits} cabinet change(s))")
            elif u.endswith("/feed/") or b"<rss" in raw[:500].lower():
                parsed = _parse_wispolitics_rss(raw, source_url=u, fetch_body=False)
            else:
                parsed = parse_governor_transition_html(raw, u, filter_keywords=filt)
            status["raw_links_found"] += len(parsed)
            updates.extend(parsed)
        elif err:
            note_prefix = f"{label}" if is_primary else f"{label} (optional)"
            errors.append(f"{note_prefix}: {err}")

    # Deduplicate by URL, drop nav/FAQ/privacy/Flickr junk, and sort cabinet changes + newest first
    deduped: list[dict[str, Any]] = []
    seen_u: set[str] = set()
    for it in updates:
        iu = str(it.get("url") or "")
        if not iu or iu in seen_u:
            continue
        if it.get("source") != "govdelivery_rss":
            it_t = str(it.get("title") or "")
            if _is_junk_nav_item(it_t, raw_href=iu, url=iu) or not _is_credible_governor_story(it_t, url=iu, date_str=str(it.get("date") or "")):
                continue
        seen_u.add(iu)
        deduped.append(it)
    deduped.sort(key=lambda x: (1 if x.get("is_cabinet_change") else 0, str(x.get("date") or "")), reverse=True)

    _, seeded_cabinet = build_seeded_governor_data(config)
    status["matched_count"] = status["count"] = len(deduped)
    status["error"] = "; ".join(errors[:3])
    return deduped, seeded_cabinet, status




def build_seeded_governors_office(config: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Verified Dec 2026 Governor-elect David Crowley Senior Leadership Team (6 appointees)."""
    wp_lead = "https://www.wispolitics.com/2026/gov-elect-crowley-announces-senior-leadership-team/"
    um_lead = "https://urbanmilwaukee.com/2026/12/08/crowley-taps-milwaukee-county-staffers-for-governors-office/"
    nfts_cos = "https://www.newsfromthestates.com/article/crowley-announces-chief-staff%C2%A0"
    return [
        {"name": "Jeff Pertl", "title": "Chief of Staff", "announced_date": "2026-11-11", "background": "Former DCF Secretary (2024-Sept. 2026), DCF Deputy Secretary (2019-2024), DPI senior policy advisor, former Dane County supervisor; UW-Madison BA, UC Berkeley MPP.", "source_url": nfts_cos, "data_origin": "seeded_sample"},
        {"name": "Katie Domina", "title": "Deputy Chief of Staff, Policy and Government Affairs", "announced_date": "2026-12-08", "background": "Former Gov. Evers Policy Director, Legislature Chief of Staff; UW-Madison BA & JD.", "source_url": wp_lead, "data_origin": "seeded_sample"},
        {"name": "Priya Bhatia", "title": "Policy Director", "announced_date": "2026-12-08", "background": "6+ yrs at DCF incl. Division of Early Care & Education, Acts Housing attorney; Northwestern BA, UChicago JD.", "source_url": wp_lead, "data_origin": "seeded_sample"},
        {"name": "Kyle Ashley", "title": "Director of Public Engagement", "announced_date": "2026-12-08", "background": "Milwaukee County community outreach director, former Evers Milwaukee regional gov relations director.", "source_url": um_lead, "data_origin": "seeded_sample"},
        {"name": "Brandon Weathersby", "title": "Communications Director", "announced_date": "2026-12-08", "background": "Crowley's 1st-term Milwaukee County comms director, UW-Madison grad.", "source_url": wp_lead, "data_origin": "seeded_sample"},
        {"name": "Jonathan Fera", "title": "Deputy Communications Director", "announced_date": "2026-12-08", "background": "Crowley's Milwaukee County comms director past 3 yrs, former Sen. Tammy Baldwin state press secretary, City of Milwaukee.", "source_url": um_lead, "data_origin": "seeded_sample"},
    ]


def crosslink_governors_office_to_officials(officials: list[dict[str, Any]], gov_office: list[dict[str, Any]]) -> None:
    """Ensure Governor's Office Senior Leadership appointees appear in Officials CRM without changing 15-seat cabinet_tracker."""
    existing_names = {str(o.get("name") or "").strip().lower() for o in officials}
    for row in gov_office:
        nm = str(row.get("name") or "").strip()
        if not nm or nm.lower() in existing_names:
            continue
        slug = re.sub(r"[^a-z0-9]+", "-", nm.lower()).strip("-")
        officials.append({
            "id": f"gov-office-{slug}",
            "name": nm,
            "official_type": "Governor's Office",
            "chamber": "Executive",
            "party": "D",
            "district": "",
            "agency": "Executive",
            "title": row.get("title", "Senior Leadership"),
            "email": "",
            "phone_madison": "",
            "phone_district": "",
            "office": "State Capitol, Madison, WI",
            "staff": [],
            "committees": [],
            "term_info": f"Announced {row.get('announced_date', '')}".strip(),
            "focus_tags": ["Executive", "Transition"],
            "related_items": [],
            "linkedin_search_url": _linkedin_search_url(nm, "Wisconsin Governor's Office"),
            "url": row.get("source_url") or "https://crowley.wi.gov/Pages/Home.aspx",
            "data_origin": row.get("data_origin", "seeded_sample"),
        })
        existing_names.add(nm.lower())


def crosslink_cabinet_to_officials(officials: list[dict[str, Any]], cabinet: list[dict[str, Any]]) -> None:
    """Ensure announced/carryover incoming cabinet secretaries appear in the Officials CRM list."""
    existing_names = {str(o.get("name") or "").strip().lower() for o in officials}
    for row in cabinet:
        nm = str(row.get("incoming_name") or "").strip()
        if not nm or nm.lower() in existing_names or row.get("status") == "Pending":
            continue
        ag = row.get("agency_code") or "Executive"
        officials.append({
            "id": f"cab-{re.sub(r'[^a-z0-9]+', '-', ag.lower()).strip('-')}",
            "name": nm,
            "official_type": "Incoming Cabinet",
            "chamber": "Executive",
            "party": "D",
            "district": "",
            "agency": ag,
            "title": f"Secretary (Incoming — {row.get('status', 'Announced')}), {row.get('agency', ag)}",
            "email": "",
            "phone_madison": "",
            "phone_district": "",
            "office": "Madison, WI",
            "staff": [],
            "committees": [],
            "term_info": f"Announced {row.get('announced_date', '')}".strip(),
            "focus_tags": [ag] if row.get("focus") else ["Cabinet", "Transition"],
            "related_items": [],
            "linkedin_search_url": _linkedin_search_url(nm, f"Wisconsin {ag}"),
            "url": row.get("source_url") or "https://crowley.wi.gov/Pages/Home.aspx",
            "data_origin": row.get("data_origin", "seeded_sample"),
        })
        existing_names.add(nm.lower())



def parse_public_meetings_html(
    html_bytes: bytes,
    base_url: str = "https://publicmeetings.wi.gov/",
) -> list[dict[str, Any]]:
    """Parse Wisconsin Executive Branch Public Meetings portal HTML."""
    results: list[dict[str, Any]] = []
    if BeautifulSoup is None:
        return results
    soup = BeautifulSoup(html_bytes, "html.parser")
    seen: set[str] = set()
    nodes = list(soup.find_all("tr")) + list(soup.select(".meeting, .meeting-item, .event, [id*='Grid'] tr, [class*='meeting'], [class*='event'], article, .card, li"))
    for node in nodes:
        text = re.sub(r"\s+", " ", node.get_text(" ", strip=True))
        if len(text) < 20:
            continue
        a = node.find("a", href=True)
        if not a:
            continue
        href = urljoin(base_url, a["href"]).split("#")[0]
        if href in seen or any(s in href.lower() for s in ("javascript:", "mailto:", "tel:", "/login", "/help")):
            continue
        title = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
        if len(title) < 5:
            continue
        iso_date, time_str = extract_date_time(text)
        if not iso_date and not re.search(r"\b(meeting|board|commission|council|hearing|agenda)\b", text, re.IGNORECASE):
            continue
        seen.add(href)
        focus_ags = _detect_focus_agencies(text)
        loc_m = re.search(r"\b(Virtual|Hybrid|Teams|Zoom|Webex|Room\s+\d+[A-Z]?|State Capitol|[0-9]+\s+[A-Z][A-Za-z.\s]+(?:St|Ave|Blvd|Rd|Dr))", text, re.IGNORECASE)
        location = loc_m.group(0).strip()[:80] if loc_m else "See Official Notice"
        mid_m = re.search(r"(?:id|meeting)[=/]([A-Za-z0-9-]+)", href, re.IGNORECASE)
        meeting_id = mid_m.group(1) if mid_m else f"PM-{len(results)+1}"
        agency = focus_ags[0] if focus_ags else "Executive Branch"
        results.append({
            "id": f"pm-{re.sub(r'[^a-z0-9]+', '-', meeting_id.lower()).strip('-') or len(results)+1}",
            "meeting_id": meeting_id,
            "title": title[:200],
            "agency": agency,
            "agencies": focus_ags or ["Executive"],
            "focus_agencies": focus_ags,
            "date": iso_date,
            "time": time_str,
            "location": location,
            "calendar_category": "Public Meeting",
            "status": "Scheduled",
            "topics": ["Citizen & Digital Services"] if focus_ags else [],
            "snippet": text[:240],
            "url": href,
            "data_origin": "live",
        })
    return results[:60]


def _today_cst_iso() -> str:
    """Return today's YYYY-MM-DD date string in America/Chicago (CST/CDT)."""
    return dt.datetime.now(_chicago_tz()).strftime("%Y-%m-%d")


def _extract_iso_date_str(val: Any) -> str:
    s = str(val or "").strip()
    m = re.match(r"^(\d{4}-\d{2}-\d{2})", s)
    return m.group(1) if m else ""


def _age_out_public_meetings(rows: list[dict[str, Any]], today_cst: str | None = None) -> list[dict[str, Any]]:
    """Keep upcoming/today (or undated) public meetings and sort ascending soonest-first."""
    cutoff = today_cst or _today_cst_iso()
    kept = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        d = _extract_iso_date_str(r.get("date"))
        if d and d < cutoff:
            continue
        kept.append(r)
    kept.sort(key=lambda r: (
        _extract_iso_date_str(r.get("date")) or "9999-99-99",
        str(r.get("time") or ""),
        str(r.get("title") or "").lower(),
    ))
    return kept


def _age_out_solicitations(rows: list[dict[str, Any]], today_cst: str | None = None) -> list[dict[str, Any]]:
    """Drop expired solicitations with an explicit due_date < today_cst; keep undated records."""
    cutoff = today_cst or _today_cst_iso()
    kept = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        due = _extract_iso_date_str(r.get("due_date"))
        if due and due < cutoff:
            continue
        kept.append(r)
    kept.sort(key=lambda r: (
        _extract_iso_date_str(r.get("due_date") or r.get("date")) or "9999-99-99",
        str(r.get("title") or "").lower(),
    ))
    return kept


def _age_out_public_notices(rows: list[dict[str, Any]], today_cst: str | None = None) -> list[dict[str, Any]]:
    """Drop public notices only when an explicit deadline_date < today_cst; keep posted dates & undated records."""
    cutoff = today_cst or _today_cst_iso()
    kept = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        dl = _extract_iso_date_str(r.get("deadline_date"))
        if dl and dl < cutoff:
            continue
        kept.append(r)
    return kept


def scrape_public_meetings(config: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Fetch official Wisconsin Public Meetings portal with full HTML/form diagnostics."""
    url = config.get("sources", {}).get("public_meetings_url") or "https://publicmeetings.wi.gov/"
    kw = _net_kwargs(config, timeout_override=15)
    kw["max_retries"] = 1
    status = make_status("WI Public Meetings Portal", url, "publicmeetings_playwright+html")
    items: list[dict[str, Any]] = []
    err_msg = ""
    pw_ok, pw_code, pw_raw, pw_xhrs, pw_err = _fetch_rendered_html(url, wait_ms=4000, timeout_ms=18000)
    if pw_ok and pw_raw:
        status["http_status"] = pw_code or 200
        status["ok"] = True
        p_cnt, p_samples, p_hint = _collect_html_diagnostics(pw_raw, url)
        status["raw_links_found"] = p_cnt
        items = _age_out_public_meetings(parse_public_meetings_html(pw_raw, url))
        if items:
            status["matched_count"] = status["count"] = len(items)
            return items, status
        if p_samples:
            status["sample_unmatched_hrefs"] = p_samples[:5]
        extra = f"xhr={','.join(pw_xhrs[:3])}" if pw_xhrs else ""
        err_msg = f"pw 0 matched from {p_cnt} anchors ({'; '.join(x for x in (extra, p_hint) if x)})"
        status["matched_count"] = status["count"] = 0
        status["error"] = err_msg
        return [], status
    elif pw_err and pw_err != "playwright_not_installed":
        err_msg = pw_err
    t0 = time.monotonic()
    ok, code, raw, err = fetch_url(url, **kw)
    status["http_status"] = code or status["http_status"]
    if ok and (time.monotonic() - t0) < 30.0:
        status["ok"] = True
        raw_cnt, samples, hint = _collect_html_diagnostics(raw, url)
        status["raw_links_found"] = raw_cnt
        items = parse_public_meetings_html(raw, url)
        if not items:
            for obj in _extract_jsonld_items(raw):
                if str(obj.get("@type") or "").lower() != "event":
                    continue
                title = str(obj.get("name") or "").strip()
                link = str(obj.get("url") or url).strip()
                iso_date, time_str = extract_date_time(str(obj.get("startDate") or ""))
                if title:
                    focus_ags = _detect_focus_agencies(title)
                    items.append({
                        "id": f"pm-ld-{len(items)+1}",
                        "meeting_id": f"PM-LD-{len(items)+1}",
                        "title": title[:200],
                        "agency": focus_ags[0] if focus_ags else "Executive Branch",
                        "agencies": focus_ags or ["Executive"],
                        "focus_agencies": focus_ags,
                        "date": iso_date,
                        "time": time_str,
                        "location": "See Official Notice",
                        "calendar_category": "Public Meeting",
                        "status": "Scheduled",
                        "topics": ["Citizen & Digital Services"] if focus_ags else [],
                        "snippet": str(obj.get("description") or title)[:240],
                        "url": urljoin(url, link),
                        "data_origin": "live",
                    })
        if not items:
            status["sample_unmatched_hrefs"] = samples[:5]
            fb_msg = f"0 matched from {raw_cnt} anchors" + (f" ({hint})" if hint else "")
            err_msg = f"{err_msg}; {fb_msg}" if err_msg else fb_msg
    elif err:
        err_msg = f"{err_msg}; {err}" if err_msg else err
    status["matched_count"] = status["count"] = len(items)
    status["error"] = err_msg
    return items, status


def build_seeded_dataset(config: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    sources = config["sources"]
    ag = config["agencies"]
    lob_sess = config.get("lobbying_session", "2025REG")
    seeded_legs = [
        {
            "id": "leg-sen-jfc-ref",
            "name": "Joint Committee on Finance Co-Chair (Senate Reference)",
            "official_type": "Legislator",
            "chamber": "Senate",
            "party": "",
            "district": "",
            "agency": "Wisconsin Legislature",
            "title": "State Senator (Live scrape populates all 33 Senators)",
            "email": "",
            "phone_madison": "",
            "phone_district": "",
            "office": "State Capitol, Madison, WI",
            "staff": [],
            "committees": [{"name": "Joint Committee on Finance", "role": "Chair"}],
            "term_info": "",
            "focus_tags": ["JFC"],
            "related_items": [],
            "linkedin_search_url": _linkedin_search_url("Wisconsin State Senate Finance Committee"),
            "url": "https://docs.legis.wisconsin.gov/2025/legislators/senate",
            "data_origin": "seeded_sample",
        },
        {
            "id": "leg-asm-ref",
            "name": "Assembly Directory (Live scrape populates all 99 Representatives)",
            "official_type": "Legislator",
            "chamber": "Assembly",
            "party": "",
            "district": "",
            "agency": "Wisconsin Legislature",
            "title": "State Representative",
            "email": "",
            "phone_madison": "",
            "phone_district": "",
            "office": "State Capitol, Madison, WI",
            "staff": [],
            "committees": [],
            "term_info": "",
            "focus_tags": ["IT/Tech"],
            "related_items": [],
            "linkedin_search_url": _linkedin_search_url("Wisconsin State Assembly"),
            "url": "https://docs.legis.wisconsin.gov/2025/legislators/assembly",
            "data_origin": "seeded_sample",
        },
    ]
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
            {"id": "bill-2025-ab150", "bill_number": "2025 AB 150", "title": "2025 Assembly Bill 150 (Reference Proposal)", "agencies": ["Cross-Agency"], "topics": ["IT Modernization"], "date": "2026-12-18", "status": "Seeded Reference", "summary": "Replaced by live /reg/asm/bill and /reg/sen/bill records during online runs.", "url": "https://docs.legis.wisconsin.gov/2025/proposals/reg/asm/bill/ab150", "lobbying_principals": [], "lobbying_count": 0, "lobbying_url": f"https://lobbying.wi.gov/What/BillInformation/{lob_sess}/BillKey/REGAB150", "data_origin": "seeded_sample"},
        ],
        "committees": [
            {"id": "comm-2025-jfc", "committee_name": "Joint Committee on Finance (JFC)", "agencies": ["DOA/DET", "DHS", "DWD", "DOT", "ETF", "DCF", "UW System"], "topics": ["Procurement & Contracting", "IT Modernization"], "date": "2026-12-18", "status": "Seeded Reference", "summary": "Monitors budget motions, s. 13.10 requests, and executive budget hearings.", "url": "https://docs.legis.wisconsin.gov/2025/committees/joint/2920", "data_origin": "seeded_sample"},
        ],
        "admin_rules": [
            {"id": "rule-chr-watch", "rule_code": "Clearinghouse Rules (CR)", "title": "Wisconsin Administrative Code & Clearinghouse Rules Index", "agencies": ["DOA/DET", "DHS", "DWD", "DOT", "ETF", "DCF"], "topics": ["Citizen & Digital Services", "Cybersecurity & Risk"], "date": "2026-12-18", "status": "Seeded Reference", "summary": "Tracks pending permanent and emergency rules under Wis. Stat. ch. 227.", "url": sources["legis_admin_rules_url"], "data_origin": "seeded_sample"},
        ],
        "daybook": [
            {"id": "daybook-today", "title": "Wisconsin Legislature Today — Floor & Committee Schedule", "agencies": ["DOA/DET", "DHS", "DWD", "DOT", "ETF", "DCF", "UW System"], "topics": ["Procurement & Contracting"], "date": dt.date.today().isoformat(), "time": "9:00 AM", "calendar_category": "Floor Session", "status": "Capitol Today", "summary": "Official daily schedule portal for Wisconsin Senate, Assembly, and committee hearings.", "url": "https://legis.wisconsin.gov/today", "data_origin": "seeded_sample"},
            {"id": "daybook-asm", "title": "Assembly InSession Calendar & Floor Agenda", "agencies": ["Cross-Agency"], "topics": ["Procurement & Contracting"], "date": (dt.date.today() + dt.timedelta(days=1)).isoformat(), "time": "1:00 PM", "calendar_category": "Floor Session", "status": "Assembly", "summary": "Official Wisconsin State Assembly InSession daily calendar.", "url": "https://insession.legis.wisconsin.gov/assembly", "data_origin": "seeded_sample"},
            {"id": "daybook-sen", "title": "Senate InSession Calendar & Floor Agenda", "agencies": ["Cross-Agency"], "topics": ["Procurement & Contracting"], "date": (dt.date.today() + dt.timedelta(days=3)).isoformat(), "time": "11:00 AM", "calendar_category": "Floor Session", "status": "Senate", "summary": "Official Wisconsin State Senate InSession daily calendar.", "url": "https://insession.legis.wisconsin.gov/senate", "data_origin": "seeded_sample"},
            {"id": "daybook-jfc-sample", "title": "JFC Budget Briefing & Agency Review (Sample Notice)", "agencies": ["DOA/DET", "DHS", "DOT"], "topics": ["IT Modernization", "Procurement & Contracting"], "date": (dt.date.today() - dt.timedelta(days=2)).isoformat(), "time": "10:00 AM", "calendar_category": "JFC / Budget", "status": "Committee Hearing (Seeded)", "summary": "Seeded calendar sample replaced by live Capitol Daybook events during GitHub Actions runs.", "url": "https://docs.legis.wisconsin.gov/2025/committees/joint/2920", "data_origin": "seeded_sample"},
            {"id": "daybook-hearing-sample", "title": "Joint Legislative Audit Committee Hearing (Sample Notice)", "agencies": ["DWD", "ETF", "DCF"], "topics": ["Cybersecurity & Risk", "IT Modernization"], "date": (dt.date.today() + dt.timedelta(days=5)).isoformat(), "time": "9:30 AM", "calendar_category": "Committee Hearing", "status": "Committee Hearing (Seeded)", "summary": "Seeded calendar sample highlighting oversight hearings for focus agencies.", "url": "https://docs.legis.wisconsin.gov/2025/committees/Joint/2926", "data_origin": "seeded_sample"},
            {"id": "daybook-exec-sample", "title": "Governor Action / Enactment Window Check (Sample)", "agencies": ["UW System", "DHS"], "topics": ["Citizen & Digital Services"], "date": (dt.date.today() - dt.timedelta(days=5)).isoformat(), "time": "2:00 PM", "calendar_category": "Executive Action", "status": "Executive Watch (Seeded)", "summary": "Seeded calendar sample for enacted acts and veto message review.", "url": "https://docs.legis.wisconsin.gov/2025/related/acts", "data_origin": "seeded_sample"},
        ],
        "lfb_motions": [
            {"id": "lfb-jfc-motions", "title": "Legislative Fiscal Bureau — JFC Budget Motions Archive", "agencies": ["DOA/DET", "DHS", "DWD", "DOT", "ETF", "DCF", "UW System"], "topics": ["IT Modernization", "Procurement & Contracting"], "date": "2026-12-18", "status": "LFB / JFC Public Doc", "summary": "Adopted Joint Committee on Finance budget motions and LFB agency papers.", "url": sources["lfb_jfc_motions_url"], "data_origin": "seeded_sample"},
        ],
        "executive_actions": [
            {"id": "exec-acts-ref", "title": "Wisconsin Acts & Governor Veto Messages (Official Index)", "agencies": ["DOA/DET", "DHS", "DWD", "DOT", "ETF", "DCF", "UW System"], "topics": ["Procurement & Contracting"], "date": "2026-12-18", "status": "Executive / Floor Reference", "summary": "Official enacted acts, veto messages, and daily floor passage calendars.", "url": "https://docs.legis.wisconsin.gov/2025/related/acts", "data_origin": "seeded_sample"},
        ],
        "lobbying": [
            {"id": "lobby-ethics-principals", "record_type": "portal_link", "principal_name": f"Eye on Lobbying — Registered Principals ({lob_sess})", "title": f"Eye on Lobbying — Registered Principals ({lob_sess})", "session": lob_sess, "lobbyists": [], "bills": ["AB 150"], "budget_subjects": [], "topics": ["Procurement & Contracting", "IT Modernization"], "admin_rules": [], "positions": {}, "agencies": ["DOA/DET", "DHS", "DWD", "DOT", "ETF", "DCF", "UW System"], "date": "2026-12-18", "status": f"Public Ethics Lookup ({lob_sess})", "summary": "Search registered principals, lobbyists, lobbying efforts by bill, and spending disclosures.", "url": f"https://lobbying.wi.gov/Who/Principals/{lob_sess}/SearchNames", "data_origin": "seeded_sample"},
        ],
        "officials": seeded_legs + build_seeded_executive_officials(config),
        "solicitations": [
            {"id": "vn-28162-doa", "bid_id": "28162-DOA", "title": "Statewide Cloud Security & Endpoint Modernization Services (Seeded Reference)", "type": "RFP", "agency": "DOA/DET", "agencies": ["DOA/DET"], "focus_agencies": ["DOA/DET"], "status": "Open", "posted_date": dt.date.today().isoformat(), "due_date": (dt.date.today() + dt.timedelta(days=14)).isoformat(), "due_time": "2:00 PM", "date": (dt.date.today() + dt.timedelta(days=14)).isoformat(), "is_it_related": True, "topics": ["Procurement & Contracting", "IT Modernization"], "url": "https://vendornet.wi.gov/", "esupplier_url": "https://esupplier.wi.gov/", "data_origin": "seeded_sample"},
            {"id": "vn-dwd-ui-rfi", "bid_id": "DWD-2026-RFI", "title": "Unemployment Insurance Contact Center & Case Management Modernization (Seeded Reference)", "type": "RFI", "agency": "DWD", "agencies": ["DWD"], "focus_agencies": ["DWD"], "status": "Open", "posted_date": dt.date.today().isoformat(), "due_date": (dt.date.today() + dt.timedelta(days=21)).isoformat(), "due_time": "2:00 PM", "date": (dt.date.today() + dt.timedelta(days=21)).isoformat(), "is_it_related": True, "topics": ["Procurement & Contracting", "IT Modernization"], "url": "https://vendornet.wi.gov/", "esupplier_url": "https://esupplier.wi.gov/", "data_origin": "seeded_sample"},
        ],
        "governor_updates": build_seeded_governor_data(config)[0],
        "cabinet_tracker": build_seeded_governor_data(config)[1],
        "governors_office": build_seeded_governors_office(config),
        "public_meetings": [
            {"id": "pm-doa-it-council", "meeting_id": "PM-DOA-01", "title": "DOA/DET Enterprise IT & Cybersecurity Advisory Council (Seeded Reference)", "agency": "DOA/DET", "agencies": ["DOA/DET"], "focus_agencies": ["DOA/DET"], "date": (dt.date.today() + dt.timedelta(days=4)).isoformat(), "time": "10:00 AM", "location": "Hybrid / 101 E. Wilson St., Madison", "calendar_category": "Public Meeting", "status": "Scheduled", "topics": ["IT Modernization", "Cybersecurity & Risk"], "snippet": "Executive branch public meeting covering state IT security & enterprise modernization.", "url": "https://publicmeetings.wi.gov/", "data_origin": "seeded_sample"},
            {"id": "pm-dhs-medicaid", "meeting_id": "PM-DHS-02", "title": "DHS Medicaid & Human Services Stakeholder Meeting (Seeded Reference)", "agency": "DHS", "agencies": ["DHS"], "focus_agencies": ["DHS"], "date": (dt.date.today() + dt.timedelta(days=6)).isoformat(), "time": "1:30 PM", "location": "Virtual / Zoom", "calendar_category": "Public Meeting", "status": "Scheduled", "topics": ["Citizen & Digital Services"], "snippet": "Executive branch public meeting posted on publicmeetings.wi.gov.", "url": "https://publicmeetings.wi.gov/", "data_origin": "seeded_sample"},
        ],
        "public_notices": [
            {"id": "pn-wi-portal-ref", "notice_id": "WI-PN-001", "title": "Wisconsin Public Notices — Official Statewide Search Portal (Seeded Reference)", "entity": "DOA/DET", "agencies": ["DOA/DET", "DHS", "DWD", "DOT", "ETF", "DCF", "UW System"], "focus_agencies": ["DOA/DET"], "category": "Legal/Notice", "county": "Statewide", "published_date": dt.date.today().isoformat(), "deadline_date": "", "date": dt.date.today().isoformat(), "is_it_related": False, "topics": ["Procurement & Contracting"], "snippet": "Official Wisconsin statewide public notice archive covering hearings, bids, rulemaking, and government meetings.", "url": "https://publicnotices.wisconsin.gov/Search", "data_origin": "seeded_sample"},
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




# ==============================================================================
# v7.6.0: Wisconsin Legislative Audit Bureau (LAB) Reports Scraper
# ==============================================================================

_LAB_MONTH_MAP = {
    "january": 1, "february": 2, "march": 3, "april": 4,
    "may": 5, "june": 6, "july": 7, "august": 8,
    "september": 9, "october": 10, "november": 11, "december": 12,
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dec": 12,
}

_LAB_EXTRA_AGENCIES = [
    ("SWIB", ["investment board", "state investment fund", "swib"]),
    ("WEDC", ["economic development corporation", "wedc"]),
    ("DPI", ["public instruction", "academic assessments", "educational entities", "opportunity schools"]),
    ("DNR", ["natural resources", "fish and wildlife", "stewardship"]),
    ("DATCP", ["agriculture, trade", "agricultural exports", "dairy processor", "meat processor"]),
    ("DOC", ["corrections", "prison", "inmate"]),
    ("DOJ", ["justice", "crime lab"]),
    ("DOR", ["revenue", "lottery", "tax"]),
    ("DSPS", ["safety and professional services", "licensing"]),
    ("OCI", ["insurance commissioner", "state life insurance fund", "injured patients"]),
    ("WRS", ["wisconsin retirement system", "retiree life insurance", "retiree health insurance", "supplemental health insurance"]),
    ("Statewide", ["state of wisconsin", "single audit", "hotline", "biennial report", "fraud, waste"]),
]


def _classify_lab_report_type(title: str, label: str = "") -> str:
    combined = f"{title} {label}".lower()
    if "auditor's opinion" in combined or "auditors opinion" in combined:
        return "Auditor's Opinion"
    if "letter report" in combined:
        return "Letter Report"
    if "best practices" in combined:
        return "Best Practices Review"
    if "single audit" in combined:
        return "Single Audit"
    if "biennial report" in combined:
        return "Biennial Report"
    if "hotline" in combined or "fraud, waste, and mismanagement" in combined:
        return "Hotline Report"
    if "financial statements" in combined or "financial audit" in combined or "actuarial audit" in combined or "retirement system" in combined or "life insurance" in combined or "health insurance" in combined or "investment fund" in combined or "lottery" in combined:
        return "Financial Audit"
    if any(k in combined for k in ("grant", "program", "evaluation", "workload", "assessments", "activities", "review", "administration")):
        return "Program Evaluation"
    return "Audit Report"


def _infer_lab_agencies(title: str, summary: str, focus_agencies_cfg: list[dict[str, Any]]) -> tuple[list[str], str, bool]:
    blob = f"{title} {summary}".strip()
    matched = match_agencies(blob, focus_agencies_cfg)
    if matched:
        return matched, matched[0], True
    low = blob.lower()
    extras: list[str] = []
    for code, kws in _LAB_EXTRA_AGENCIES:
        if any(kw in low for kw in kws):
            extras.append(code)
    if extras:
        return extras, extras[0], False
    return ["Other / Local"], "Other / Local", False


def _parse_lab_index_page(html: str, base_url: str, focus_agencies_cfg: list[dict[str, Any]]) -> list[dict[str, Any]]:
    soup = BeautifulSoup(html, "html.parser")
    items: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    # Walk headings and div.row in document order so unnumbered reports inherit their exact section year
    current_heading_year = 0
    for el in soup.find_all(["h1", "h2", "h3", "h4", "div"]):
        if el.name in ("h1", "h2", "h3", "h4"):
            htxt = el.get_text(" ", strip=True)
            m_hy = re.search(r"\b(20\d{2})\s+Reports\b", htxt, re.I) or re.search(r"\b(20\d{2})\b", htxt)
            if m_hy and ("report" in htxt.lower() or "20" == htxt[:2]):
                yr_val = int(m_hy.group(1))
                if 1990 <= yr_val <= 2035:
                    current_heading_year = yr_val
            continue
        classes = el.get("class") or []
        if "row" not in classes:
            continue
        divs = el.find_all("div", recursive=False)
        if len(divs) < 2:
            continue
        title = divs[0].get_text(" ", strip=True)
        link_el = divs[1].find("a", href=True)
        if not link_el or not title:
            continue
        href = urljoin(base_url, link_el["href"].strip())
        if "/lab/by-year/" not in href.lower():
            continue
        if href in seen_urls:
            continue
        seen_urls.add(href)
        label = link_el.get_text(" ", strip=True)

        # Report number (e.g., 26-23, 05-1)
        m_num = re.search(r"(?:Report\s+)?(\d{2}-\d+[A-Za-z]?)", label, re.I) or re.search(
            r"/report-(\d{2}-\d+[A-Za-z]?)", href, re.I
        )
        report_number = m_num.group(1) if m_num else ""

        # Year precedence: report number prefix -> heading year -> URL biennium folder
        year = 0
        if report_number:
            try:
                yy = int(report_number.split("-")[0])
                year = 2000 + yy if yy < 80 else 1900 + yy
            except ValueError:
                year = 0
        if not year and current_heading_year:
            year = current_heading_year
        if not year:
            m_yr = re.search(r"/by-year/(\d{4})", href)
            if m_yr:
                year = int(m_yr.group(1))

        # Keep link scheme normalized to https
        if href.startswith("http://legis.wisconsin.gov/"):
            href = "https://" + href[len("http://"):]

        report_type = _classify_lab_report_type(title, label)
        agencies, primary_agency, is_focus = _infer_lab_agencies(title, "", focus_agencies_cfg)
        items.append({
            "report_number": report_number,
            "label": label,
            "title": title,
            "date": f"{year}-01-01" if year else "",
            "date_precision": "year" if year else "unknown",
            "year": year,
            "report_type": report_type,
            "agency": primary_agency,
            "agencies": agencies,
            "is_focus_agency": is_focus,
            "summary": "",
            "url": href,
            "pdf_url": "",
            "data_origin": "live",
        })
    return items


def _enrich_lab_detail_page(item: dict[str, Any], timeout: int = 12) -> bool:
    url = item.get("url") or ""
    if not url:
        return False
    ok, _status_code, body, _err = fetch_url(url, timeout=timeout, max_retries=1)
    if not ok or not body:
        return False
    soup = BeautifulSoup(body.decode("utf-8", errors="replace"), "html.parser")
    text = soup.get_text(" ", strip=True)
    # Date e.g. "Report 26-23 | December 2026"
    m_dt = re.search(
        r"\|\s*(January|February|March|April|May|June|July|August|September|October|November|December)\s+(20\d{2})",
        text,
        re.I,
    )
    if m_dt:
        month = _LAB_MONTH_MAP.get(m_dt.group(1).lower(), 1)
        yr = int(m_dt.group(2))
        item["date"] = f"{yr:04d}-{month:02d}-01"
        item["date_precision"] = "month"
        item["year"] = yr
    # First full PDF link (strip fragment like #B1)
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if ".pdf" in href.lower():
            full_pdf = urljoin(url, href).split("#")[0]
            if full_pdf.startswith("http://legis.wisconsin.gov/"):
                full_pdf = "https://" + full_pdf[len("http://"):]
            item["pdf_url"] = full_pdf
            break
    # Summary excerpt after SUMMARY heading
    m_sum = re.search(r"\bSUMMARY\b\s+(.{40,600})", text)
    if m_sum:
        excerpt = re.sub(r"\s+", " ", m_sum.group(1)).strip()
        # Cut cleanly at ~340 chars on a word boundary
        if len(excerpt) > 340:
            excerpt = excerpt[:340].rsplit(" ", 1)[0].rstrip(",;:") + "..."
        item["summary"] = excerpt
    return True


def scrape_lab_reports(
    config: dict[str, Any],
    cache_data: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    lab_cfg = (config.get("sources") or {}).get("lab_reports") or {}
    home_url = lab_cfg.get("home_url", "https://legis.wisconsin.gov/lab/")
    current_url = lab_cfg.get("current_year_url", "https://legis.wisconsin.gov/lab/audit-reports/reports-by-year-2026/")
    archive_url = lab_cfg.get("archive_url", "https://legis.wisconsin.gov/lab/audit-reports/archived-reports-by-year-2005-2025/")
    max_enrich = int(lab_cfg.get("max_enrich_recent", 25))
    focus_agencies_cfg = config.get("agencies", [])

    st = make_status("Wisconsin Legislative Audit Bureau (LAB)", current_url, "index_html+recent_detail")
    st["archive_url"] = archive_url

    # Optionally discover current-year / archive links dynamically from LAB home nav
    h_ok, _h_status, h_body, _h_err = fetch_url(home_url, timeout=15, max_retries=1)
    if h_ok and h_body:
        hsoup = BeautifulSoup(h_body.decode("utf-8", errors="replace"), "html.parser")
        for a in hsoup.find_all("a", href=True):
            href = urljoin(home_url, a["href"].strip())
            if "/lab/audit-reports/reports-by-year-" in href.lower():
                current_url = href
                st["url"] = current_url
            elif "/lab/audit-reports/archived-reports-by-year-" in href.lower():
                archive_url = href
                st["archive_url"] = archive_url

    all_items: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    errors: list[str] = []

    # v7.9.18: 7-day cache for 2005-2025 LAB archive so routine runs only fetch current year live
    archive_cache_path = Path(__file__).resolve().parent / "data" / "lab_archive_cache.json"
    archive_cached_items: list[dict[str, Any]] = []
    archive_cache_fresh = False
    if archive_cache_path.exists():
        try:
            _ac = json.loads(archive_cache_path.read_text(encoding="utf-8"))
            _ts_raw = _ac.get("refreshed_at_utc") or ""
            _items = _ac.get("items") or []
            if _ts_raw and isinstance(_items, list) and _items:
                _ts = dt.datetime.fromisoformat(str(_ts_raw).replace("Z", "+00:00"))
                _age_days = (dt.datetime.now(dt.timezone.utc) - _ts).total_seconds() / 86400.0
                if _age_days < 7.0:
                    archive_cached_items = _items
                    archive_cache_fresh = True
        except Exception:
            archive_cache_fresh = False

    targets = [("current_year", current_url)]
    if not archive_cache_fresh:
        targets.append(("archive", archive_url))

    for label_name, url in targets:
        f_ok, f_status, f_body, f_err = fetch_url(url, timeout=25, max_retries=2)
        if f_status is not None and (st.get("http_status") is None or f_ok):
            st["http_status"] = f_status
        if f_ok and f_body:
            parsed = _parse_lab_index_page(f_body.decode("utf-8", errors="replace"), url, focus_agencies_cfg)
            st[f"{label_name}_count"] = len(parsed)
            if label_name == "archive" and parsed:
                try:
                    archive_cache_path.parent.mkdir(parents=True, exist_ok=True)
                    archive_cache_path.write_text(
                        json.dumps({"refreshed_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "count": len(parsed), "items": parsed}, indent=2, ensure_ascii=False),
                        encoding="utf-8",
                    )
                except Exception:
                    pass
            for row in parsed:
                if row["url"] not in seen_urls:
                    seen_urls.add(row["url"])
                    all_items.append(row)
        else:
            errors.append(f"{label_name} HTTP {f_status}: {f_err}")
            st[f"{label_name}_count"] = 0

    if archive_cache_fresh and archive_cached_items:
        _log(f"  [lab] reusing fresh 7d archive cache ({len(archive_cached_items)} reports, 2005-2025)")
        st["archive_count"] = len(archive_cached_items)
        st["archive_cached"] = True
        for row in archive_cached_items:
            if row.get("url") and row["url"] not in seen_urls:
                seen_urls.add(row["url"])
                all_items.append(row)

    if not all_items:
        cached = (cache_data or {}).get("lab_reports") or []
        if cached:
            st["mode"] = "cached"
            st["ok"] = True
            st["count"] = len(cached)
            st["matched_count"] = len(cached)
            st["error"] = "; ".join(errors) if errors else "live empty; reused cache"
            return list(cached), st
        st["mode"] = "error"
        st["ok"] = False
        st["count"] = 0
        st["error"] = "; ".join(errors) or "No LAB reports found"
        return [], st

    # Sort newest first: year desc, then report number sequence desc
    def _sort_key(r: dict[str, Any]) -> tuple[int, int, str]:
        seq = 0
        rn = r.get("report_number") or ""
        if "-" in rn:
            m_seq = re.search(r"-(\d+)", rn)
            if m_seq:
                seq = int(m_seq.group(1))
        return (int(r.get("year") or 0), seq, r.get("title") or "")

    all_items.sort(key=_sort_key, reverse=True)

    # Politely enrich only the newest `max_enrich` reports (current year) for date, pdf_url & summary
    enriched = 0
    for row in all_items[:max_enrich]:
        try:
            if _enrich_lab_detail_page(row, timeout=12):
                enriched += 1
                # Re-run agency matching now that we have the summary excerpt
                if row.get("summary"):
                    agencies, primary, is_focus = _infer_lab_agencies(row["title"], row["summary"], focus_agencies_cfg)
                    row["agencies"] = agencies
                    row["agency"] = primary
                    row["is_focus_agency"] = is_focus
        except Exception:
            continue

    years = sorted({int(r["year"]) for r in all_items if r.get("year")}, reverse=True)
    focus_count = sum(1 for r in all_items if r.get("is_focus_agency"))
    st["ok"] = True
    st["mode"] = "live"
    st["raw_count"] = len(all_items)
    st["raw_links_found"] = len(all_items)
    st["matched_count"] = len(all_items)
    st["count"] = len(all_items)
    st["focus_count"] = focus_count
    st["enriched_count"] = enriched
    st["years_covered"] = f"{years[-1]}-{years[0]}" if years else ""
    st["error"] = "; ".join(errors) if errors else ""
    finalize_samples(st, [{"title": r["title"], "url": r["url"]} for r in all_items[:5]])
    return all_items, st


def run_tracker(
    config_path: Path,
    output_path: Path,
    seed_only: bool = False,
    parse_pdfs: bool = False,
    cache_from: Path | None = None,
    allow_seed_fallback: bool = True,
    fetch_profiles: bool = True,
    refresh_officials: bool = False,
) -> dict[str, Any]:
    config = load_config(config_path)
    seeded = build_seeded_dataset(config)
    cache_data = load_cache(cache_from)
    focus_agencies = [a["code"] for a in config["agencies"]]
    lob_session = config.get("lobbying_session", "2025REG")

    if seed_only:
        data_sections = seeded
        crosslink_cabinet_to_officials(data_sections["officials"], data_sections["cabinet_tracker"])
        crosslink_governors_office_to_officials(data_sections["officials"], data_sections.setdefault("governors_office", build_seeded_governors_office(config)))
        # v7.7.0: Incremental Budget PDF -> Walkthrough Dashboard JSON builder
        try:
            import budget_pdf_parser
            dash_out = output_path.parent / "budget_dashboards"
            dash_manifest = _timed(
                "Budget PDF Walkthrough Dashboards (incremental)",
                lambda: budget_pdf_parser.build_budget_dashboards(
                    data_sections.get("budget_requests") or [],
                    out_dir=dash_out,
                    max_workers=4,
                    timeout=35,
                    max_pages=100,
                ),
            )
            _log(f"  [budget_dashboards] ready={dash_manifest.get('dashboards_ready')}/{dash_manifest.get('total_docs')} cached={dash_manifest.get('cached_reused')} failed={dash_manifest.get('failed')} items={dash_manifest.get('total_items_extracted')}")
        except Exception as _dash_err:
            _log(f"  [budget_dashboards] skipped due to error: {_dash_err}")
        # v7.9.18: Incremental one-page AI summaries for LAB reports (generate ONCE per report)
        _lab_sum_status = "not_run"
        try:
            import lab_summary_builder
            lab_sum_out = output_path.parent / "lab_summaries"
            lab_sum_manifest = _timed(
                "LAB One-Page Summaries (incremental, generate-once)",
                lambda: lab_summary_builder.build_lab_summaries(
                    data_sections.get("lab_reports") or [],
                    out_dir=lab_sum_out,
                    allow_deterministic_extract=False,
                ),
            )
            _lab_sum_status = lab_sum_manifest.get("last_status", "ok")
            _log(f"  [lab_summaries] ready={lab_sum_manifest.get('summaries_ready')}/{lab_sum_manifest.get('total_reports')} created={lab_sum_manifest.get('created_this_run')} reused={lab_sum_manifest.get('cached_reused')} skipped={lab_sum_manifest.get('skipped_failed')}")
        except Exception as _lse:
            _lab_sum_status = f"error: {type(_lse).__name__}: {_lse}"
            _log(f"  [lab_summaries] skipped due to error: {_lse}")
        crosswalk_bills_and_lobbying(data_sections["bills"], data_sections["lobbying"], lob_session)
        data_sections.setdefault("lobbyists", [])

        source_statuses = [
            {
                **make_status("All Sources (13 official feeds)", config["sources"]["doa_current_budget_page"], "seed_only"),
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
        def _timed(label: str, fn):
            _log(f"-> Starting {label}...")
            t0 = time.monotonic()
            res = fn()
            _log(f"<- Finished {label} in {time.monotonic() - t0:.1f}s")
            return res

        budget_res = _timed("DOA Budget Requests", lambda: scrape_doa_budget_requests(config, parse_pdfs=parse_pdfs))
        lab_rows, lab_st = _timed("WI Legislative Audit Bureau Reports (2005-present)", lambda: scrape_lab_reports(config, cache_data=cache_data))
        _lab_sum_status = "not_run"
        try:
            import lab_summary_builder
            _ls_man = _timed(
                "LAB One-Page Summaries (incremental, generate-once)",
                lambda: lab_summary_builder.build_lab_summaries(
                    lab_rows,
                    out_dir=output_path.parent / "lab_summaries",
                    allow_deterministic_extract=False,
                ),
            )
            _lab_sum_status = _ls_man.get("last_status", "ok")
            lab_st["summaries_ready"] = _ls_man.get("summaries_ready", 0)
            lab_st["summaries_created"] = _ls_man.get("created_this_run", 0)
            _log(f"  [lab_summaries] ready={_ls_man.get('summaries_ready')}/{_ls_man.get('total_reports')} created={_ls_man.get('created_this_run')} reused={_ls_man.get('cached_reused')} skipped={_ls_man.get('skipped_failed')}")
        except Exception as _lse:
            _lab_sum_status = f"error: {type(_lse).__name__}: {_lse}"
            _log(f"  [lab_summaries] skipped due to error: {_lse}")
        bills_rows, bills_st = _timed("WI Legislature Bills", lambda: scrape_legis_bills(config))
        comms_res = _timed("WI Legislature Committees", lambda: scrape_legis_committees(config))
        rules_res = _timed("WI Admin Rules (HTML-first 45s)", lambda: scrape_admin_rules(config))
        daybook_res = _timed("Capitol Daybook", lambda: scrape_daybook(config))
        lfb_res = _timed("JFC & LFB Motions", lambda: scrape_lfb_motions(config))
        exec_res = _timed("Executive & Floor Actions", lambda: scrape_executive_actions(config))
        lob_rows, lob_st = _timed("Eye on Lobbying Principals (60s budget)", lambda: scrape_lobbying(config, bills=bills_rows, cache_data=cache_data))
        lby_rows, lby_st = _timed("Eye on Lobbying Lobbyists & Firms (7d cache)", lambda: scrape_lobbyists(config, cache_data=cache_data, refresh=refresh_officials))
        vn_res = _timed("VendorNet RFIs / RFPs / RFBs", lambda: scrape_vendornet_bids(config))
        pn_res = _timed("Wisconsin Public Notices", lambda: scrape_public_notices(config))
        pm_res = _timed("WI Public Meetings Portal (30s budget)", lambda: scrape_public_meetings(config))
        gov_upd, gov_cab, gov_st = _timed("Governor Transition & Cabinet (45s budget)", lambda: scrape_governor_transition(config))
        off_rows, off_st = _timed(
            "Officials CRM (90s budget, 7d cache)",
            lambda: scrape_officials(
                config,
                bills=bills_rows,
                fetch_profiles=fetch_profiles and bool(config.get("network", {}).get("officials_fetch_profiles", True)),
                cache_data=cache_data,
                refresh_officials=refresh_officials,
            ),
        )

        jobs = [
            ("budget_requests", budget_res),
            ("lab_reports", (lab_rows, lab_st)),
            ("bills", (bills_rows, bills_st)),
            ("committees", comms_res),
            ("admin_rules", rules_res),
            ("daybook", daybook_res),
            ("lfb_motions", lfb_res),
            ("executive_actions", exec_res),
            ("lobbying", (lob_rows, lob_st)),
            ("officials", (off_rows, off_st)),
            ("solicitations", vn_res),
            ("public_notices", pn_res),
            ("public_meetings", pm_res),
            ("governor_updates", (gov_upd, gov_st)),
        ]
        data_sections = {}
        source_statuses = []
        today_cst_merge = _today_cst_iso()
        for key, (rows, st) in jobs:
            final_rows = _apply_fallback(key, rows, st, cache_data, seeded, allow_seed_fallback)
            if key == "public_meetings":
                final_rows = _age_out_public_meetings(final_rows, today_cst_merge)
                st["matched_count"] = st["count"] = len(final_rows)
            elif key == "solicitations":
                final_rows = _age_out_solicitations(final_rows, today_cst_merge)
                st["matched_count"] = st["count"] = len(final_rows)
            elif key == "public_notices":
                final_rows = _age_out_public_notices(final_rows, today_cst_merge)
                st["matched_count"] = st["count"] = len(final_rows)
            data_sections[key] = final_rows
            source_statuses.append(st)

        data_sections["cabinet_tracker"] = gov_cab
        _preserve_breaking_and_cabinet_state(data_sections, cache_data)
        if lby_rows:
            data_sections["lobbyists"] = lby_rows
            if lby_st["mode"] != "cached":
                lby_st["mode"] = "live"
        elif cache_data and cache_data.get("lobbyists"):
            data_sections["lobbyists"] = list(cache_data["lobbyists"])
            lby_st["mode"] = "cached"
            lby_st["matched_count"] = lby_st["count"] = len(data_sections["lobbyists"])
        else:
            data_sections["lobbyists"] = []
        source_statuses.append(lby_st)
        crosslink_cabinet_to_officials(data_sections["officials"], data_sections["cabinet_tracker"])
        crosslink_governors_office_to_officials(data_sections["officials"], data_sections.setdefault("governors_office", build_seeded_governors_office(config)))
        crosswalk_bills_and_lobbying(data_sections["bills"], data_sections["lobbying"], lob_session)

        any_live = any(s["mode"] == "live" and s["ok"] and s["count"] > 0 for s in source_statuses)
        all_live = all(s["mode"] == "live" and s["ok"] and s["count"] > 0 for s in source_statuses)
        run_mode = "live" if all_live else ("hybrid" if any_live else "seeded_fallback")

    if "lfb_motions" in data_sections:
        data_sections["lfb_motions"] = [
            r for r in (data_sections.get("lfb_motions") or [])
            if isinstance(r, dict) and _is_valid_lfb_item(str(r.get("title") or ""), str(r.get("url") or ""))
        ]
    normalize_calendar_fields(data_sections)
    archive_file = output_path.parent / "article_archive.json"
    state_file = output_path.parent / "article_state.json"
    # v7.9.28: Automatically process any un-extracted cabinet_change rows from GovDelivery or WisPolitics RSS
    # during scheduled update.yml runs (idempotent via cabinet_extracted=True).
    pending_cab_main = [
        r for r in (data_sections.get("governor_updates") or [])
        if isinstance(r, dict) and r.get("is_cabinet_change") and not r.get("cabinet_extracted")
    ]
    if pending_cab_main:
        today_cst_main = _today_cst_iso()
        existing_arch_main: Any = {}
        if archive_file.exists():
            try:
                existing_arch_main = json.loads(archive_file.read_text(encoding="utf-8"))
            except Exception:
                existing_arch_main = {}
        if isinstance(existing_arch_main, dict):
            arch_editions = list(existing_arch_main.get("editions") or [])
            arch_specials = list(existing_arch_main.get("specials") or [])
        else:
            arch_editions = list(existing_arch_main) if isinstance(existing_arch_main, list) else []
            arch_specials = []
        cab_up_main = 0
        prof_main = 0
        for cab_item in pending_cab_main:
            c_title = str(cab_item.get("title") or "")
            c_full = str(cab_item.get("full_text") or cab_item.get("summary") or "")
            c_date = str(cab_item.get("date") or today_cst_main)
            c_url = str(cab_item.get("url") or "")
            if len(c_full) < 400 and "wispolitics.com" in c_url.lower():
                fetched_wp = _fetch_wispolitics_article_text(c_url)
                if fetched_wp:
                    c_full = fetched_wp
                    cab_item["full_text"] = fetched_wp
            people = _extract_cabinet_people_with_gemini(c_title, c_full, c_date, c_url)
            if people:
                data_sections["cabinet_tracker"], u_cnt = _upsert_cabinet_tracker(
                    data_sections.get("cabinet_tracker") or [], people, fallback_date=c_date, fallback_url=c_url
                )
                cab_up_main += u_cnt
                arch_specials, p_cnt = _queue_cabinet_person_specials(
                    people, c_title, c_full, c_date, c_url, arch_specials, max_profiles_per_run=8
                )
                prof_main += p_cnt
                cab_item["cabinet_extracted"] = True
        if cab_up_main or prof_main:
            archive_file.parent.mkdir(parents=True, exist_ok=True)
            archive_file.write_text(
                json.dumps({"editions": arch_editions, "specials": arch_specials}, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
            _log(f"  [cabinet-auto] updated {cab_up_main} seat(s), queued {prof_main} profile(s) from pending RSS release(s)")
    digest, article_archive, digest_state = build_digest(
        data_sections, focus_agencies, state_path=state_file, archive_path=archive_file
    )
    payload: dict[str, Any] = {
        "metadata": {
            "project": config["project"],
            "version": config["version"],
            "biennium": config["biennium"],
            "legislative_sessions": config.get("legislative_sessions", ["2025"]),
            "primary_session": config.get("primary_session", "2025"),
            "lobbying_session": lob_session,
            "generated_at_utc": utc_now_iso(),
            "officials_refreshed_at_utc": utc_now_iso() if (refresh_officials or not is_officials_cache_fresh(cache_data, int(config.get("network", {}).get("officials_cache_max_age_days", 7)))) else (cache_data.get("metadata", {}).get("officials_refreshed_at_utc") or cache_data.get("metadata", {}).get("generated_at_utc") or utc_now_iso()),
            "run_mode": run_mode,
            "contains_seeded_data": any(
                item.get("data_origin") == "seeded_sample"
                for rows in data_sections.values()
                for item in rows
            ),
            "focus_agencies": focus_agencies,
            "topic_categories": list(config["keywords"].keys()),
            "cabinet_summary": compute_cabinet_summary(data_sections.get("cabinet_tracker")),
            "gemini_status": dict(_LAST_GEMINI_STATUS),
            "lab_summary_status": locals().get("_lab_sum_status", "not_run"),
            "counts": {k: len(v) for k, v in data_sections.items()},
            "sources_status": source_statuses,
        },
        "digest": digest,
        "article_archive": article_archive["editions"] if isinstance(article_archive, dict) else article_archive,
        "special_reports": article_archive["specials"] if isinstance(article_archive, dict) else [],
        "digest_state": {"date_cst": digest_state.get("date_cst"), "first_published_cst": digest_state.get("first_published_cst"), "last_checked_cst": digest_state.get("last_checked_cst"), "seen_count": len(digest_state.get("seen_fingerprints") or [])},
        **data_sections,
    }

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, ensure_ascii=False)
    return payload


_BREAKING_NOISE_RE = re.compile(
    r"\b(subscription\s+change\s+confirmation|welcome\s+to|confirm\s+your\s+subscription|verify\s+your\s+email|unsubscribe)\b",
    re.IGNORECASE,
)


def _is_valid_breaking_url(url: str) -> bool:
    """Allow only official GovDelivery/WI bulletin URLs, never /subscriber/ signup pages."""
    u = str(url or "").strip()
    if not u.lower().startswith(("http://", "https://")):
        return False
    ul = u.lower()
    if "/subscriber/" in ul or "subscriber/new" in ul or "unsubscribe" in ul:
        return False
    from urllib.parse import urlparse
    host = (urlparse(u).hostname or "").lower()
    return (
        host == "content.govdelivery.com"
        or host.endswith(".wi.gov")
        or host == "wi.gov"
        or host.endswith(".wisconsin.gov")
        or host == "wisconsin.gov"
    )


def _fetch_breaking_bulletin_text(url: str, timeout: int = 12, max_chars: int = 6000) -> str:
    """Fetch plain text from a validated GovDelivery or .wi.gov/.wisconsin.gov bulletin URL."""
    if not _is_valid_breaking_url(url) or requests is None:
        return ""
    if "govdelivery.com" in url.lower():
        return _fetch_govdelivery_bulletin_text(url, timeout=timeout, max_chars=max_chars)
    try:
        resp = requests.get(
            url,
            timeout=timeout,
            headers={"User-Agent": "Mozilla/5.0 (compatible; WI-Budget-Tracker/7.9.18)"},
        )
        if resp.status_code != 200 or not resp.text:
            return ""
        return _strip_html_plain(resp.text)[:max_chars]
    except Exception:
        return ""


_CABINET_AGENCY_ALIASES = [
    ("DOA/DET", "Department of Administration (DOA)", ("department of administration", "doa", "division of executive budget and finance"), True),
    ("DCF", "Department of Children & Families (DCF)", ("children and families", "children & families", "dcf"), True),
    ("DWD", "Department of Workforce Development (DWD)", ("workforce development", "dwd"), True),
    ("WHEDA", "WHEDA (Housing & Economic Dev. Authority)", ("wheda", "housing and economic development"), False),
    ("DOR", "Department of Revenue (DOR)", ("department of revenue", "dor"), False),
    ("DVA", "Department of Veterans Affairs (DVA)", ("veterans affairs", "dva"), False),
    ("DOC", "Department of Corrections (DOC)", ("department of corrections", "doc"), False),
    ("DNR", "Department of Natural Resources (DNR)", ("natural resources", "dnr"), False),
    ("DHS", "Department of Health Services (DHS)", ("health services", "dhs"), True),
    ("DOT", "Department of Transportation (DOT)", ("transportation", "wisdot", "dot"), True),
    ("ETF", "Department of Employee Trust Funds (ETF)", ("employee trust funds", "etf"), True),
    ("DSPS", "Dept. of Safety & Professional Services (DSPS)", ("safety and professional services", "safety & professional services", "dsps"), False),
    ("OCI", "Office of the Commissioner of Insurance (OCI)", ("commissioner of insurance", "oci"), False),
    ("Tourism", "Department of Tourism", ("department of tourism", "tourism"), False),
    ("WEDC", "WEDC (Economic Development Corp.)", ("economic development corporation", "wedc"), False),
    ("DFI", "Department of Financial Institutions (DFI)", ("financial institutions", "dfi"), False),
    ("DATCP", "Dept. of Agriculture, Trade & Consumer Protection (DATCP)", ("agriculture, trade and consumer protection", "agriculture, trade & consumer protection", "datcp"), False),
]


def _canonicalize_cabinet_agency(raw_agency: str) -> tuple[str, str, bool]:
    low = str(raw_agency or "").lower()
    # Special sub-unit: DOA Division of Executive Budget and Finance gets its own key row if named specifically
    if "executive budget and finance" in low:
        return "DOA-BUDGET", "DOA Division of Executive Budget & Finance", True
    for code, display, needles, is_focus in _CABINET_AGENCY_ALIASES:
        if any(n in low for n in needles):
            return code, display, is_focus
    clean = re.sub(r"\s+", " ", str(raw_agency or "")).strip()[:80]
    code = re.sub(r"[^A-Z0-9]+", "-", clean.upper()).strip("-")[:16] or "CAB"
    return code, clean or "Wisconsin Cabinet Agency", False


def _extract_cabinet_people_with_gemini(
    title: str,
    full_text: str,
    date_str: str = "",
    url: str = "",
) -> list[dict[str, Any]]:
    """Extract structured cabinet appointments/departures via Gemini. Returns [] safely on error/missing key."""
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key or requests is None or not (title or full_text):
        return []
    model = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
    endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    prompt = (
        "Extract every named Wisconsin cabinet secretary, agency head, CEO, commissioner, or division administrator "
        "being APPOINTED, NAMED, or DEPARTING/RETIRING in the official text below. "
        "Return strict JSON with key 'people' containing an array of objects with keys: "
        "name (full name), agency (exact department/agency name), role (exact title), "
        "status ('Announced' for appointment or 'Departing' for departure/retirement), "
        "change_type ('appointment' or 'departure'), announced_date (YYYY-MM-DD or empty), "
        "background (concise 1-2 sentence factual bio strictly from the text). "
        "Never invent people or facts not present in the text.\n\n"
        f"Title: {title}\nDate: {date_str}\nURL: {url}\n\nText:\n{full_text[:12000]}"
    )
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.1, "maxOutputTokens": 2048, "responseMimeType": "application/json"},
    }
    try:
        resp = requests.post(endpoint, json=payload, timeout=30)
        if resp.status_code != 200:
            _log(f"  [cabinet-extract] HTTP {resp.status_code}")
            return []
        cand = ((resp.json().get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
        raw_txt = str(cand[0].get("text") or "").strip() if cand else ""
        parsed = json.loads(raw_txt) if raw_txt else {}
        people_raw = parsed.get("people") if isinstance(parsed, dict) else []
        out: list[dict[str, Any]] = []
        for p in people_raw or []:
            if not isinstance(p, dict):
                continue
            name = re.sub(r"\s+", " ", str(p.get("name") or "")).strip()
            agency = re.sub(r"\s+", " ", str(p.get("agency") or "")).strip()
            if not name or not agency:
                continue
            ctype = "departure" if "depart" in str(p.get("change_type") or p.get("status") or "").lower() else "appointment"
            out.append({
                "name": name,
                "agency": agency,
                "role": re.sub(r"\s+", " ", str(p.get("role") or "")).strip(),
                "status": "Departing" if ctype == "departure" else "Announced",
                "change_type": ctype,
                "announced_date": _extract_iso_date_str(p.get("announced_date") or date_str) or date_str,
                "background": re.sub(r"\s+", " ", str(p.get("background") or "")).strip()[:400],
            })
        return out
    except Exception as exc:
        _log(f"  [cabinet-extract] safe fallback: {type(exc).__name__}: {str(exc)[:140]}")
        return []


def _upsert_cabinet_tracker(
    cabinet_tracker: list[dict[str, Any]],
    people: list[dict[str, Any]],
    fallback_date: str = "",
    fallback_url: str = "",
) -> tuple[list[dict[str, Any]], int]:
    """Upsert extracted cabinet appointments/departures into cabinet_tracker without dropping existing seats."""
    rows = [dict(r) for r in (cabinet_tracker or []) if isinstance(r, dict)]
    updated = 0
    for p in people or []:
        name = str(p.get("name") or "").strip()
        raw_ag = str(p.get("agency") or "").strip()
        if not name or not raw_ag:
            continue
        code, display, is_focus = _canonicalize_cabinet_agency(raw_ag)
        ctype = str(p.get("change_type") or "appointment").lower()
        ann_date = str(p.get("announced_date") or fallback_date or "").strip()
        src_url = str(p.get("source_url") or fallback_url or "").strip()

        target = None
        for r in rows:
            if str(r.get("agency_code") or "").upper() == code.upper():
                target = r
                break
        if target is not None:
            if ctype == "departure":
                if not target.get("outgoing_name"):
                    target["outgoing_name"] = name
                if target.get("status") not in ("Announced", "Carryover"):
                    target["status"] = "Pending"
            else:
                target["incoming_name"] = name
                target["status"] = "Announced"
            if ann_date:
                target["announced_date"] = ann_date
            if src_url:
                target["source_url"] = src_url
            if p.get("background"):
                target["background"] = p["background"]
            target["data_origin"] = "auto_extracted"
            updated += 1
        else:
            rows.append({
                "agency": display,
                "agency_code": code,
                "focus": is_focus,
                "incoming_name": "" if ctype == "departure" else name,
                "outgoing_name": name if ctype == "departure" else "",
                "status": "Pending" if ctype == "departure" else "Announced",
                "announced_date": ann_date,
                "source_url": src_url,
                "background": p.get("background") or "",
                "data_origin": "auto_extracted",
            })
            updated += 1
    return rows, updated


def _isolate_person_bio_context(
    name: str,
    background: str,
    full_text: str,
    max_chars: int = 3200,
) -> str:
    """Extract only the paragraph(s)/bio focused on `name` from a multi-person announcement."""
    parts: list[str] = []
    if background and str(background).strip():
        parts.append(str(background).strip())
    tokens = [t.lower() for t in re.findall(r"[A-Za-z]{2,}", str(name or ""))]
    last_name = tokens[-1] if tokens else ""
    raw = str(full_text or "").strip()
    if raw and last_name:
        blocks = [b.strip() for b in re.split(r"\n\s*\n|\n(?=[A-Z])", raw) if b.strip()]
        hits = [b for b in blocks if last_name in b.lower() and len(b) >= 25]
        if hits:
            joined = "\n\n".join(hits)
            if joined not in parts:
                parts.append(joined)
        elif not parts:
            parts.append(raw[:1200])
    elif raw and not parts:
        parts.append(raw[:1200])
    return "\n\n".join(parts)[:max_chars]


def _has_existing_person_special(name: str, ctype: str, specials: list[dict[str, Any]]) -> bool:
    """Return True if an existing Special Report already covers this person for the same cabinet change type."""
    clean_name = re.sub(r"[^a-z\s]", "", str(name or "").lower()).strip()
    tokens = [t for t in clean_name.split() if len(t) >= 3]
    if not tokens:
        return False
    last_name = tokens[-1]
    want_cat = "cabinet departure" if str(ctype or "").lower() == "departure" else "cabinet appointment"
    for sp in specials or []:
        if not isinstance(sp, dict):
            continue
        sp_cat = str(sp.get("category") or "").strip().lower()
        sp_subj = str(sp.get("subject") or "").lower()
        sp_hl = str(sp.get("headline") or "").lower()
        sp_slug = str(sp.get("slug") or "").lower()
        header_blob = f"{sp_subj} {sp_hl} {sp_slug}"
        if sp_cat == want_cat:
            if len(tokens) >= 2 and clean_name in re.sub(r"[^a-z\s]", " ", header_blob):
                return True
            if re.search(rf"\b{re.escape(last_name)}\b", header_blob):
                return True
    return False


def _queue_cabinet_person_specials(
    people: list[dict[str, Any]],
    source_title: str,
    full_text: str,
    date_str: str,
    url: str,
    specials: list[dict[str, Any]],
    max_profiles_per_run: int = 8,
) -> tuple[list[dict[str, Any]], int]:
    """Generate one deduped, solo-focused Special Report per newly named appointee/departee (capped safely per run)."""
    out = _ensure_inaugural_special(specials)
    used_slugs = {str(s.get("slug") or "") for s in out}
    is_multi = len(people or []) > 1
    created = 0
    for p in people or []:
        if created >= max_profiles_per_run:
            break
        name = str(p.get("name") or "").strip()
        agency = str(p.get("agency") or "").strip()
        if not name or not agency:
            continue
        ctype = str(p.get("change_type") or "appointment").lower()
        code, display, _ = _canonicalize_cabinet_agency(agency)
        slug = _slugify_topic(f"cabinet-profile-{name}-{code}")
        if slug in used_slugs:
            continue
        # Avoid duplicating inaugural Jenni Dye profile
        if "jenni dye" in name.lower() and "jenni-dye-doa-secretary" in used_slugs:
            continue
        # v7.9.19: Skip if this person already has a Special Report for the same appointment/departure
        if _has_existing_person_special(name, ctype, out):
            _log(f"  [special] skipping duplicate cabinet profile for '{name}' ({ctype})")
            continue
        isolated_bio = _isolate_person_bio_context(name, str(p.get("background") or ""), full_text)
        ctx_note = (
            f"Announced as part of a {len(people)}-person release: {source_title}"
            if is_multi else f"Official announcement: {source_title}"
        )
        topic = {
            "slug": slug,
            "category": "Cabinet Departure" if ctype == "departure" else "Cabinet Appointment",
            "section": "governor_updates",
            "subject": f"{name} — {p.get('role') or display}",
            "summary": f"{name} ({p.get('role') or display}): {p.get('background') or source_title}",
            "full_text": "",
            "profile_person": name,
            "profile_agency": display,
            "isolated_bio_text": isolated_bio,
            "announcement_context_note": ctx_note,
            "date": str(p.get("announced_date") or date_str or _today_cst_iso()),
            "url": url,
            "source": "breaking_email" if not url else "govdelivery_rss",
            "is_cabinet_change": True,
            "cabinet_change_type": ctype,
            "agencies": [code, display],
        }
        new_sp = _compose_special_report(topic, _today_cst_iso())
        if isinstance(new_sp, dict) and new_sp.get("slug"):
            out.insert(0, new_sp)
            used_slugs.add(slug)
            created += 1
    return out[:60], created


def _preserve_breaking_and_cabinet_state(
    data_sections: dict[str, list[dict[str, Any]]],
    cache_data: dict[str, Any] | None,
) -> None:
    """Keep breaking_email rows in governor_updates and auto_extracted cabinet_tracker seats across update.yml runs."""
    if not isinstance(cache_data, dict):
        return
    # 1. Preserve breaking_email rows in governor_updates (deduped by normalized title, preferring GovDelivery RSS URL)
    cached_breaking = [
        dict(r) for r in (cache_data.get("governor_updates") or [])
        if isinstance(r, dict) and r.get("source") == "breaking_email"
    ]
    if cached_breaking:
        current_gov = list(data_sections.get("governor_updates") or [])
        seen_tk = {_norm_title_key(r.get("title") or "") for r in current_gov if r.get("title")}
        for br in cached_breaking:
            tk = _norm_title_key(br.get("title") or "")
            if tk and tk not in seen_tk:
                current_gov.append(br)
                seen_tk.add(tk)
        current_gov.sort(key=lambda r: (str(r.get("date") or ""), str(r.get("published_cst") or "")), reverse=True)
        data_sections["governor_updates"] = current_gov[:120]
    # 1b. Preserve cabinet_extracted flag on matching governor_updates rows so update.yml never re-extracts them
    extracted_tks = {
        _norm_title_key(r.get("title") or "")
        for r in (cache_data.get("governor_updates") or [])
        if isinstance(r, dict) and r.get("cabinet_extracted")
    }
    if extracted_tks:
        for r in (data_sections.get("governor_updates") or []):
            if isinstance(r, dict) and _norm_title_key(r.get("title") or "") in extracted_tks:
                r["cabinet_extracted"] = True
    # 2. Preserve auto_extracted cabinet_tracker entries across scheduled refreshes
    cached_auto_cab = [
        dict(r) for r in (cache_data.get("cabinet_tracker") or [])
        if isinstance(r, dict) and r.get("data_origin") == "auto_extracted"
    ]
    if cached_auto_cab:
        cur_cab = [dict(r) for r in (data_sections.get("cabinet_tracker") or [])]
        by_code = {str(r.get("agency_code") or "").upper(): r for r in cur_cab}
        for ac in cached_auto_cab:
            c = str(ac.get("agency_code") or "").upper()
            if c in by_code:
                by_code[c].update(ac)
            else:
                cur_cab.append(ac)
                by_code[c] = ac
        data_sections["cabinet_tracker"] = cur_cab
    data_sections["cabinet_tracker"] = _backfill_dec30_cabinet_round(data_sections.get("cabinet_tracker") or [])


_FINAL_CABINET_ROUND_DEC30 = [
    {
        "agency_code": "DHS",
        "agency": "Department of Health Services (DHS)",
        "focus": True,
        "incoming_name": "Shakita LaGrant-McClain",
        "status": "Announced",
        "outgoing_name": "Kirsten Johnson",
        "announced_date": "2026-12-30",
        "source_url": "https://www.wispolitics.com/2026/crowley-announces-final-cabinet-picks/",
        "data_origin": "seeded_sample",
    },
    {
        "agency_code": "DSPS",
        "agency": "Dept. of Safety & Professional Services (DSPS)",
        "focus": False,
        "incoming_name": "Kelly Westlund",
        "status": "Announced",
        "outgoing_name": "Dan Hereth",
        "announced_date": "2026-12-30",
        "source_url": "https://www.wispolitics.com/2026/crowley-announces-final-cabinet-picks/",
        "data_origin": "seeded_sample",
    },
    {
        "agency_code": "OCI",
        "agency": "Office of the Commissioner of Insurance (OCI)",
        "focus": False,
        "incoming_name": "Noah A. Fenceroy",
        "status": "Announced",
        "outgoing_name": "Nathan Houdek",
        "announced_date": "2026-12-30",
        "source_url": "https://www.wispolitics.com/2026/crowley-announces-final-cabinet-picks/",
        "data_origin": "seeded_sample",
    },
]


def _backfill_dec30_cabinet_round(cabinet_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Idempotently fill DHS, DSPS, and OCI from Gov.-elect Crowley's Dec 30, 2026 final cabinet round
    only when those seats are still Pending / empty. Never overwrites newer auto_extracted entries.
    """
    rows = [dict(r) for r in (cabinet_rows or []) if isinstance(r, dict)]
    by_code = {str(r.get("agency_code") or "").upper(): r for r in rows}
    for seed in _FINAL_CABINET_ROUND_DEC30:
        code = seed["agency_code"]
        cur = by_code.get(code)
        if cur is None:
            rows.append(dict(seed))
            by_code[code] = rows[-1]
        elif str(cur.get("status") or "").lower() == "pending" and not str(cur.get("incoming_name") or "").strip():
            cur["incoming_name"] = seed["incoming_name"]
            cur["status"] = seed["status"]
            cur["announced_date"] = seed["announced_date"]
            cur["source_url"] = seed["source_url"]
            if not cur.get("outgoing_name"):
                cur["outgoing_name"] = seed["outgoing_name"]
    return rows


def _clean_breaking_body(raw_body: str, max_chars: int = 24000) -> str:
    """Strip email signatures ('\n--'), inline '<https://...>' link bloat, and WisPolitics breadcrumbs."""
    if not raw_body:
        return ""
    text = str(raw_body).replace("\r\n", "\n").replace("\r", "\n")
    m = re.search(r"\n--[ \t]*(?:\n|$)", text)
    if m:
        text = text[:m.start()]
    # Remove inline <https://...> / <http://...> link bloat that crowds out appointee names
    text = re.sub(r"<https?://[^\s>]+>", "", text, flags=re.IGNORECASE)
    cleaned_lines = []
    for ln in text.split("\n"):
        ln = re.sub(r"[ \t\f\v]+", " ", ln).strip()
        if ln and re.match(r"^(?:home\s*[»>/]\s*press\s+releases?|press\s+releases?)$", ln, re.IGNORECASE):
            continue
        cleaned_lines.append(ln)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(cleaned_lines)).strip()[:max_chars]


def _strip_email_signature(raw_body: str) -> str:
    """Backwards-compatible alias for _clean_breaking_body()."""
    return _clean_breaking_body(raw_body, max_chars=24000)


def _norm_title_key(title: str) -> str:
    t = re.sub(r"^\s*(?:fwd|re)\s*:\s*", "", str(title or "").strip(), flags=re.IGNORECASE)
    t = re.sub(r"^\s*press\s+release\s*:\s*", "", t, flags=re.IGNORECASE)
    t = re.sub(r"[^a-z0-9]+", " ", t.lower()).strip()
    return t


def _extract_breaking_headline(subject: str, body: str) -> str:
    """Pick a real news headline from BREAKING_BODY when the forwarded subject is short/generic (e.g. 'tue')."""
    subj = re.sub(r"^\s*(?:fwd|re)\s*:\s*", "", str(subject or "").strip(), flags=re.IGNORECASE)
    subj_generic = (
        len(subj) < 16
        or subj.lower() in {"manual_dispatch", "(no subject)", "mon", "tue", "wed", "thu", "fri", "sat", "sun", "fyi", "news", "update", "press release"}
    )
    if not subj_generic:
        return subj[:220]
    for raw_ln in str(body or "").split("\n"):
        ln = raw_ln.strip()
        if not ln or len(ln) < 15:
            continue
        if re.match(r"^(?:home\s*[»>/]|press\s+releases?$|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+\d{1,2},?\s+\d{4}$|\d{4}-\d{2}-\d{2}$)", ln, re.IGNORECASE):
            continue
        return ln[:220]
    return subj[:220] or "Wisconsin Official Announcement"


_EMPTY_DIGEST_RE = re.compile(
    r"\b(no\s+new\s+(?:items?|stories?|articles?|updates?|releases?|news|bulletins?)|"
    r"0\s+new\s+(?:items?|stories?|articles?|updates?)|"
    r"nothing\s+new(?:\s+to\s+report)?|"
    r"no\s+updates?(?:\s+this\s+cycle|\s+found|\s+since\b)?|"
    r"empty\s+digest)\b",
    re.IGNORECASE,
)
_DIGEST_DELIM_RE = re.compile(r"(?:^|\n)[ \t]*(?:-{3,}|={3,}|\*{3,})[ \t]*(?:\n|$)")
_DIGEST_URL_RE = re.compile(r'https?://[^\s"\x27<>\)\]]+', re.IGNORECASE)


def _is_valid_digest_item_url(url: str) -> bool:
    """Allow clean public http(s) news story URLs while blocking unsubscribe/signup noise."""
    u = str(url or "").strip().rstrip(".,;:")
    if not u.lower().startswith(("http://", "https://")):
        return False
    ul = u.lower()
    if any(bad in ul for bad in ("/subscriber/", "subscriber/new", "unsubscribe", "optout", "opt-out", "mailto:")):
        return False
    return True


def _is_empty_breaking_digest(subject: str, body: str, fallback_url: str = "") -> bool:
    """Detect empty / 'no new items' digest emails so they never create bogus rows or Daily Brief churn."""
    subj = str(subject or "").strip()
    b = str(body or "").strip()
    if _EMPTY_DIGEST_RE.search(subj) and len(b) < 220:
        return True
    if not b and not _is_valid_digest_item_url(fallback_url):
        return True
    if b and len(b) < 220 and _EMPTY_DIGEST_RE.search(b) and not _DIGEST_URL_RE.search(b):
        return True
    return False


def _parse_digest_block(block: str, fallback_date: str = "") -> dict[str, str] | None:
    """Parse a single story block (field-labeled or free-text) into {title, url, summary, body, date, source}."""
    txt = str(block or "").strip()
    if not txt or len(txt) < 12:
        return None
    if _EMPTY_DIGEST_RE.search(txt) and len(txt) < 160 and not _DIGEST_URL_RE.search(txt):
        return None

    fields: dict[str, list[str]] = {"title": [], "url": [], "source": [], "date": [], "summary": [], "body": []}
    cur_key = ""
    has_labels = False
    for raw_ln in txt.split("\n"):
        ln = raw_ln.strip()
        m = re.match(r"^(headline|title|url|link|source|date|published|summary|excerpt|body|text|details)\s*:\s*(.*)$", ln, re.IGNORECASE)
        if m:
            has_labels = True
            k = m.group(1).lower()
            v = m.group(2).strip()
            if k in ("headline", "title"):
                cur_key = "title"
            elif k in ("url", "link"):
                cur_key = "url"
            elif k in ("source",):
                cur_key = "source"
            elif k in ("date", "published"):
                cur_key = "date"
            elif k in ("summary", "excerpt"):
                cur_key = "summary"
            else:
                cur_key = "body"
            if v:
                fields[cur_key].append(v)
        elif cur_key and ln:
            fields[cur_key].append(ln)
        elif ln and not has_labels:
            fields["body"].append(ln)

    title = " ".join(fields["title"]).strip()
    # Strip leading numbering like "1. " or "2) "
    title = re.sub(r"^\d+[.)]\s+", "", title).strip()
    url_raw = " ".join(fields["url"]).strip()
    url_match = _DIGEST_URL_RE.search(url_raw or txt)
    item_url = url_match.group(0).rstrip(".,;:") if url_match else ""
    if item_url and not _is_valid_digest_item_url(item_url):
        item_url = ""

    summary = " ".join(fields["summary"]).strip()
    body_txt = "\n".join(fields["body"]).strip()
    src_name = " ".join(fields["source"]).strip()
    item_date = _extract_iso_date_str(" ".join(fields["date"])) or fallback_date

    if not title:
        # Derive title from first non-URL, non-boilerplate line
        for raw_ln in txt.split("\n"):
            ln = re.sub(r"^\d+[.)]\s+", "", raw_ln.strip()).strip()
            if not ln or ln.lower().startswith(("http://", "https://", "url:", "link:", "source:", "date:")):
                continue
            title = ln[:220]
            break
    if not title:
        return None
    if not body_txt:
        body_txt = summary or txt
    if not summary:
        summary = re.sub(r"\s+", " ", body_txt).strip()[:420]
    return {
        "title": title[:220],
        "url": item_url,
        "source_name": src_name,
        "date": item_date,
        "summary": summary[:420],
        "body": body_txt[:12000],
    }


def _split_digest_with_gemini(subject: str, body: str, fallback_date: str = "") -> list[dict[str, str]]:
    """Optional Gemini fallback to split ambiguous multi-story digest emails into structured items."""
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key or requests is None:
        return []
    prompt = (
        "Split this news digest email into separate news story JSON objects. "
        "Return ONLY a JSON array of objects with keys: title, url, source_name, date (YYYY-MM-DD or empty), summary, body. "
        "Skip headers, footers, greetings, and 'no new items' notices.\n\n"
        f"Subject: {subject[:200]}\n\nBody:\n{body[:16000]}"
    )
    try:
        resp = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}",
            json={"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"}},
            timeout=25,
        )
        if resp.status_code != 200:
            return []
        data = resp.json()
        raw_txt = data["candidates"][0]["content"]["parts"][0]["text"]
        arr = json.loads(raw_txt)
        if not isinstance(arr, list):
            return []
        out = []
        for it in arr:
            if isinstance(it, dict) and str(it.get("title") or "").strip():
                u = str(it.get("url") or "").strip()
                out.append({
                    "title": str(it.get("title") or "").strip()[:220],
                    "url": u if _is_valid_digest_item_url(u) else "",
                    "source_name": str(it.get("source_name") or "").strip(),
                    "date": _extract_iso_date_str(str(it.get("date") or "")) or fallback_date,
                    "summary": str(it.get("summary") or "").strip()[:420],
                    "body": str(it.get("body") or it.get("summary") or "").strip()[:12000],
                })
        return out
    except Exception:
        return []


def _split_breaking_digest_items(
    subject: str,
    body: str,
    fallback_url: str = "",
    fallback_date: str = "",
    snippet: str = "",
) -> list[dict[str, str]]:
    """Split a multi-story digest email into structured items, or fall back cleanly to single-item mode."""
    b = _clean_breaking_body(body, max_chars=24000)
    if _is_empty_breaking_digest(subject, b, fallback_url):
        return []

    raw_blocks: list[str] = []
    # Strategy 1: explicit horizontal delimiters (---, ===, ***)
    if _DIGEST_DELIM_RE.search(b):
        raw_blocks = [blk.strip() for blk in _DIGEST_DELIM_RE.split(b) if blk.strip()]
    # Strategy 2: multiple Headline:/Title: markers without ---
    elif len(re.findall(r"(?im)^(?:headline|title)\s*:", b)) >= 2:
        raw_blocks = [blk.strip() for blk in re.split(r"(?im)(?=^(?:headline|title)\s*:)", b) if blk.strip()]
    # Strategy 3: numbered headings (1. ... / 2. ...) with multiple URLs
    elif len(re.findall(r"(?m)^\d+[.)]\s+\S", b)) >= 2 and len(_DIGEST_URL_RE.findall(b)) >= 2:
        raw_blocks = [blk.strip() for blk in re.split(r"(?m)(?=^\d+[.)]\s+\S)", b) if blk.strip()]

    items: list[dict[str, str]] = []
    for blk in raw_blocks:
        parsed = _parse_digest_block(blk, fallback_date=fallback_date)
        if parsed:
            items.append(parsed)

    # Strategy 4: optional Gemini fallback if multiple URLs appear without clear delimiters
    if not items and len(set(u.lower() for u in _DIGEST_URL_RE.findall(b))) >= 2 and len(b) >= 180:
        gem_items = _split_digest_with_gemini(subject, b, fallback_date=fallback_date)
        if len(gem_items) >= 2:
            return gem_items

    if items:
        return items

    # Graceful single-item fallback (normal GovDelivery forward or single WisPolitics paste)
    valid_fb = fallback_url if _is_valid_digest_item_url(fallback_url) else ""
    if not valid_fb:
        m_u = _DIGEST_URL_RE.search(b)
        if m_u and _is_valid_digest_item_url(m_u.group(0)):
            valid_fb = m_u.group(0).rstrip(".,;:")
    title = _extract_breaking_headline(subject, b)
    summary = (re.sub(r"\s+", " ", b).strip()[:420] if b else (snippet[:420] or title))[:420]
    if not title or (len(b) < 20 and not valid_fb):
        return []
    return [{
        "title": title[:220],
        "url": valid_fb,
        "source_name": "",
        "date": fallback_date,
        "summary": summary,
        "body": b[:12000],
    }]


def run_breaking_only(
    config_path: Path,
    output_path: Path,
    subject: str = "",
    url: str = "",
    sender: str = "",
    date_str: str = "",
    snippet: str = "",
    body: str = "",
) -> dict[str, Any]:
    """Fast news-only refresh: GovDelivery RSS + validated bulletin -> Auggie Special Report.
    Preserves all non-news sections of data.json verbatim. Zero Playwright, zero PDF parsing.
    """
    t0 = time.monotonic()
    subj_clean = str(subject or "").strip()
    url_clean = str(url or "").strip()
    sender_clean = str(sender or "").strip()
    date_clean = str(date_str or "").strip()
    snip_clean = str(snippet or "").strip()
    body_clean = _clean_breaking_body(body, max_chars=24000)

    if subj_clean and _BREAKING_NOISE_RE.search(subj_clean):
        _log(f"[breaking-only] skipping subscription noise email: {subj_clean!r}")
        return {"skipped": True, "reason": "subscription_noise", "subject": subj_clean}
    if subj_clean and _is_empty_breaking_digest(subj_clean, body_clean, url_clean):
        _log(f"[breaking-only] skipping empty/no-new-items digest email: {subj_clean!r}")
        return {"skipped": True, "reason": "empty_digest", "subject": subj_clean}

    config = load_config(config_path)
    if not output_path.exists():
        raise FileNotFoundError(f"Existing data file required for --breaking-only: {output_path}")
    payload = json.loads(output_path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"Invalid JSON payload in {output_path}")

    existing_gov = list(payload.get("governor_updates") or [])
    seen_urls = {str(r.get("url") or "").strip().lower() for r in existing_gov if r.get("url")}
    seen_titles = {str(r.get("title") or "").strip().lower() for r in existing_gov if r.get("title")}

    rss_url = (config.get("sources") or {}).get("govdelivery_rss_url") or "https://content.govdelivery.com/accounts/WIGOV/feed.rss"
    rss_items: list[dict[str, Any]] = []
    rss_http: int | None = None
    rss_err = ""
    if requests is not None:
        try:
            resp = requests.get(
                rss_url,
                timeout=12,
                headers={"User-Agent": "Mozilla/5.0 (compatible; WI-Budget-Tracker/7.9.18)"},
            )
            rss_http = resp.status_code
            if resp.status_code == 200 and resp.content:
                rss_items = _parse_govdelivery_rss(resp.content)
                _log(f"[breaking-only] GovDelivery RSS parsed {len(rss_items)} bulletins")
            else:
                rss_err = f"HTTP {resp.status_code}"
        except Exception as exc:
            rss_err = f"{type(exc).__name__}: {str(exc)[:140]}"
            _log(f"[breaking-only] GovDelivery RSS error: {rss_err}")

    wp_items, wp_errs = _fetch_wispolitics_rss_items(config, fetch_body=True)
    if wp_items:
        _log(f"[breaking-only] WisPolitics RSS parsed {len(wp_items)} relevant release(s)")
    if wp_errs:
        _log(f"[breaking-only] WisPolitics RSS notes: {'; '.join(wp_errs[:3])}")
    candidates = list(rss_items) + list(wp_items)
    rss_title_keys = {_norm_title_key(c.get("title") or "") for c in candidates}
    rss_url_keys = {str(c.get("url") or "").strip().lower() for c in candidates}
    split_items = _split_breaking_digest_items(
        subj_clean,
        body_clean,
        fallback_url=url_clean,
        fallback_date=_extract_iso_date_str(date_clean) or _today_cst_iso(),
        snippet=snip_clean,
    )
    if len(split_items) > 1:
        _log(f"[breaking-only] split multi-story digest email into {len(split_items)} item(s)")
    from urllib.parse import urlparse as _urlparse
    for s_idx, si in enumerate(reversed(split_items)):
        s_title = str(si.get("title") or "").strip()
        s_url = str(si.get("url") or "").strip()
        s_body = str(si.get("body") or "").strip()
        s_sum = str(si.get("summary") or "").strip()
        s_date = str(si.get("date") or _extract_iso_date_str(date_clean) or _today_cst_iso())
        s_src_name = str(si.get("source_name") or "").strip()
        s_tkey = _norm_title_key(s_title)
        already_in_rss = (s_url and s_url.lower() in rss_url_keys) or (s_tkey and s_tkey in rss_title_keys)
        if already_in_rss:
            continue
        fetched_txt = _fetch_breaking_bulletin_text(s_url) if _is_valid_breaking_url(s_url) else ""
        full_txt = s_body if len(s_body) >= len(fetched_txt) else fetched_txt
        b_summary = (s_sum or (re.sub(r"\s+", " ", full_txt).strip()[:420] if full_txt else s_title))[:420]
        is_cab, cab_type = _detect_cabinet_change(s_title, full_txt or b_summary)
        agencies = _detect_focus_agencies(f"{s_title} {full_txt or b_summary}") or ["Executive"]
        focus = _detect_focus_agencies(f"{s_title} {full_txt or b_summary}")
        s_host = (_urlparse(s_url).hostname or "").lower().removeprefix("www.") if s_url else (s_src_name or "forwarded_email")
        candidates.insert(0, {
            "id": f"gov-brk-{re.sub(r'[^a-z0-9]+', '-', s_title.lower()).strip('-')[:40] or f'item-{s_idx}'}",
            "title": s_title[:220],
            "category": "Cabinet Departure" if cab_type == "departure" else ("Cabinet Appointment" if cab_type == "appointment" else _classify_governor_update(s_title)),
            "agencies": agencies,
            "focus_agencies": focus,
            "is_focus_agency": bool(focus),
            "date": s_date,
            "published_cst": _fmt_chicago_time(dt.datetime.now(dt.timezone.utc)),
            "status": "Cabinet Departure" if cab_type == "departure" else ("Cabinet Appointment" if cab_type == "appointment" else "Press Release"),
            "summary": b_summary,
            "full_text": full_txt[:12000] if full_txt else "",
            "url": s_url,
            "source_host": s_host,
            "source": "breaking_email",
            "data_origin": "live",
            "is_cabinet_change": is_cab,
            "cabinet_change_type": cab_type,
        })
        if s_tkey:
            rss_title_keys.add(s_tkey)
        if s_url:
            rss_url_keys.add(s_url.lower())

    def _gov_rank(row: dict[str, Any]) -> int:
        u = str(row.get("url") or "").lower()
        if "content.govdelivery.com" in u:
            return 3
        if row.get("source") == "govdelivery_rss":
            return 3
        if row.get("source") == "wispolitics_rss":
            return 2
        if u:
            return 1
        return 0

    existing_tkeys = {_norm_title_key(r.get("title") or "") for r in existing_gov if r.get("title")}
    new_items: list[dict[str, Any]] = []
    merged_by_title: dict[str, dict[str, Any]] = {}
    merged_urls: set[str] = set()
    for it in sorted(candidates + existing_gov, key=_gov_rank, reverse=True):
        u_key = str(it.get("url") or "").strip().lower()
        t_key = _norm_title_key(it.get("title") or "")
        if not t_key and not u_key:
            continue
        if t_key and t_key in merged_by_title:
            continue
        if u_key and u_key in merged_urls:
            continue
        # Re-evaluate cabinet-change flags cleanly across title + full_text/summary
        is_cab, cab_type = _detect_cabinet_change(
            str(it.get("title") or ""),
            str(it.get("full_text") or it.get("summary") or ""),
        )
        if is_cab:
            it["is_cabinet_change"] = True
            it["cabinet_change_type"] = cab_type
        if t_key:
            merged_by_title[t_key] = it
        if u_key:
            merged_urls.add(u_key)
        if it in candidates and (not u_key or u_key not in seen_urls) and (not t_key or t_key not in existing_tkeys):
            new_items.append(it)
    merged_gov = list(merged_by_title.values())

    merged_gov.sort(key=lambda r: (str(r.get("date") or ""), str(r.get("published_cst") or "")), reverse=True)
    payload["governor_updates"] = merged_gov[:120]

    cab_changes = [r for r in new_items if r.get("is_cabinet_change")]
    _log(f"[breaking-only] merged governor_updates: total={len(payload['governor_updates'])}, new={len(new_items)}, new_cabinet_changes={len(cab_changes)}")

    # Update ONLY Governor Transition & Cabinet status entry inside metadata.sources_status
    meta = payload.setdefault("metadata", {})
    meta["generated_at_utc"] = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()
    meta["breaking_refresh"] = {
        "checked_at_utc": meta["generated_at_utc"],
        "subject": subj_clean,
        "sender": sender_clean,
        "url": url_clean if _is_valid_breaking_url(url_clean) else "",
        "new_bulletins": len(new_items),
        "new_cabinet_changes": len(cab_changes),
        "elapsed_s": round(time.monotonic() - t0, 2),
    }
    statuses = list(meta.get("sources_status") or [])
    gov_status = {
        "source": "Governor Transition & Cabinet",
        "url": rss_url,
        "parser": "govdelivery_rss_breaking_only",
        "mode": "live" if rss_items else ("cached" if merged_gov else "error"),
        "ok": bool(rss_items),
        "http_status": rss_http,
        "raw_links_found": len(rss_items),
        "matched_count": len(payload["governor_updates"]),
        "count": len(payload["governor_updates"]),
        "error": rss_err,
        "checked_at_utc": meta["generated_at_utc"],
    }
    replaced = False
    for i, s in enumerate(statuses):
        if s.get("source") == "Governor Transition & Cabinet":
            statuses[i] = gov_status
            replaced = True
            break
    if not replaced:
        statuses.append(gov_status)
    meta["sources_status"] = statuses

    # Run Auggie Special Report analysis (overrides 1/day cap for breaking/cabinet news)
    data_dir = output_path.parent
    state_path = data_dir / "article_state.json"
    archive_path = data_dir / "article_archive.json"
    today_cst = _today_cst_iso()

    existing_archive: Any = {}
    if archive_path.exists():
        try:
            existing_archive = json.loads(archive_path.read_text(encoding="utf-8"))
        except Exception:
            existing_archive = {}
    if isinstance(existing_archive, dict):
        editions = list(existing_archive.get("editions") or [])
        specials = list(existing_archive.get("specials") or payload.get("special_reports") or [])
    elif isinstance(existing_archive, list):
        editions = list(existing_archive)
        specials = list(payload.get("special_reports") or [])
    else:
        editions = list(payload.get("article_archive") or [])
        specials = list(payload.get("special_reports") or [])

    prev_special_slugs = {str(s.get("slug") or "") for s in specials}
    sections_view = {
        "governor_updates": payload.get("governor_updates") or [],
        "budget_requests": payload.get("budget_requests") or [],
        "lab_reports": payload.get("lab_reports") or [],
        "bills": payload.get("bills") or [],
        "committees": payload.get("committees") or [],
        "admin_rules": payload.get("admin_rules") or [],
        "daybook": payload.get("daybook") or [],
        "lfb_motions": payload.get("lfb_motions") or [],
        "executive_actions": payload.get("executive_actions") or [],
        "solicitations": payload.get("solicitations") or [],
        "public_notices": payload.get("public_notices") or [],
        "public_meetings": payload.get("public_meetings") or [],
    }
    # v7.9.18: For new cabinet-change announcements, extract structured people, upsert cabinet_tracker,
    # and generate one deduped in-depth Special Report per newly named person (up to 8 per run).
    cab_updated_count = 0
    person_profiles_created = 0
    cur_specials = list(specials)
    # v7.9.18: Process ANY governor_updates row with is_cabinet_change=True that hasn't been extracted yet
    # (backfills already-saved announcements like Crowley round 3 & Romanski departure), and mark
    # cabinet_extracted=True ONLY after extraction + upsert succeeds so it never repeats.
    pending_cab = [
        r for r in (payload.get("governor_updates") or [])
        if isinstance(r, dict) and r.get("is_cabinet_change") and not r.get("cabinet_extracted")
    ]
    for cab_item in pending_cab:
        c_title = str(cab_item.get("title") or "")
        c_full = str(cab_item.get("full_text") or cab_item.get("summary") or "")
        c_date = str(cab_item.get("date") or today_cst)
        c_url = str(cab_item.get("url") or "")
        if len(c_full) < 400 and "wispolitics.com" in c_url.lower():
            fetched_wp = _fetch_wispolitics_article_text(c_url)
            if fetched_wp:
                c_full = fetched_wp
                cab_item["full_text"] = fetched_wp
        people = _extract_cabinet_people_with_gemini(c_title, c_full, c_date, c_url)
        if people:
            payload["cabinet_tracker"], u_cnt = _upsert_cabinet_tracker(
                payload.get("cabinet_tracker") or [], people, fallback_date=c_date, fallback_url=c_url
            )
            cab_updated_count += u_cnt
            cur_specials, p_cnt = _queue_cabinet_person_specials(
                people, c_title, c_full, c_date, c_url, cur_specials, max_profiles_per_run=8
            )
            person_profiles_created += p_cnt
            cab_item["cabinet_extracted"] = True
    payload["cabinet_tracker"] = _backfill_dec30_cabinet_round(payload.get("cabinet_tracker") or [])
    meta["cabinet_summary"] = compute_cabinet_summary(payload.get("cabinet_tracker"))
    if person_profiles_created == 0:
        updated_specials = maybe_add_daily_special(sections_view, cur_specials, today_cst, allow_auto_generate=True)
    else:
        updated_specials = cur_specials
    added_special = any(str(s.get("slug") or "") not in prev_special_slugs for s in updated_specials)

    if new_items or added_special or cab_changes or cab_updated_count > 0 or person_profiles_created > 0:
        digest, editions, digest_state = build_or_roll_auggie_edition(
            sections_view,
            state_path=state_path,
            archive_path=archive_path,
        )
        payload["digest"] = digest
        payload["article_archive"] = editions
        payload["digest_state"] = {
            "date_cst": digest_state.get("date_cst"),
            "first_published_cst": digest_state.get("first_published_cst"),
            "last_checked_cst": digest_state.get("last_checked_cst"),
            "seen_count": len(digest_state.get("seen_fingerprints") or []),
        }

    # Always persist updated specials in both archive & data.json
    payload["special_reports"] = updated_specials
    if isinstance(existing_archive, dict):
        archive_out = {"editions": editions, "specials": updated_specials}
    else:
        archive_out = {"editions": editions, "specials": updated_specials}
    archive_path.write_text(json.dumps(archive_out, indent=2, ensure_ascii=False), encoding="utf-8")

    meta["project"] = config.get("project", meta.get("project", "The King Street Desk"))
    meta["version"] = config.get("version", meta.get("version"))
    meta["gemini_status"] = dict(_LAST_GEMINI_STATUS)
    counts = dict(meta.get("counts") or {})
    counts["governor_updates"] = len(payload.get("governor_updates") or [])
    meta["counts"] = counts

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    elapsed = round(time.monotonic() - t0, 2)
    _log(f"[OK] breaking-only finished in {elapsed}s | new={len(new_items)} | cabinet_changes={len(cab_changes)} | added_special={added_special} | gemini={_LAST_GEMINI_STATUS}")
    return {
        "skipped": False,
        "new_bulletins": len(new_items),
        "new_cabinet_changes": len(cab_changes),
        "cabinet_updated": cab_updated_count,
        "person_profiles_created": person_profiles_created,
        "added_special": added_special,
        "governor_updates_total": len(payload.get("governor_updates") or []),
        "elapsed_s": elapsed,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Wisconsin DOA Budget & Legislative Tracker v5 scraper")
    p.add_argument("--config", type=Path, default=Path("config.json"))
    p.add_argument("--output", type=Path, default=Path("data/data.json"))
    p.add_argument("--cache-from", type=Path, default=None)
    p.add_argument("--seed-only", action="store_true")
    p.add_argument("--parse-pdfs", action="store_true")
    p.add_argument("--no-profiles", action="store_true", help="Skip fetching individual legislator profile pages")
    p.add_argument("--refresh-officials", action="store_true", help="Force re-scraping all 132 legislator profiles even if cache is <7d old")
    p.add_argument("--breaking-only", action="store_true", help="Fast news-only refresh (GovDelivery RSS + Auggie Special Report); preserves all non-news sections")
    p.add_argument("--breaking-subject", default="", help="Incoming breaking email subject (falls back to BREAKING_SUBJECT env var)")
    p.add_argument("--breaking-url", default="", help="Incoming breaking email URL (falls back to BREAKING_URL env var)")
    p.add_argument("--breaking-sender", default="", help="Incoming breaking email sender (falls back to BREAKING_SENDER env var)")
    p.add_argument("--breaking-date", default="", help="Incoming breaking email date (falls back to BREAKING_DATE env var)")
    p.add_argument("--breaking-snippet", default="", help="Incoming breaking email snippet (falls back to BREAKING_SNIPPET env var)")
    p.add_argument("--breaking-body", default="", help="Cleaned plain-text breaking email body (falls back to BREAKING_BODY env var)")
    return p.parse_args(argv)


def main() -> int:
    args = parse_args()
    if args.breaking_only:
        res = run_breaking_only(
            config_path=args.config,
            output_path=args.output,
            subject=args.breaking_subject or os.environ.get("BREAKING_SUBJECT", ""),
            url=args.breaking_url or os.environ.get("BREAKING_URL", ""),
            sender=args.breaking_sender or os.environ.get("BREAKING_SENDER", ""),
            date_str=args.breaking_date or os.environ.get("BREAKING_DATE", ""),
            snippet=args.breaking_snippet or os.environ.get("BREAKING_SNIPPET", ""),
            body=args.breaking_body or os.environ.get("BREAKING_BODY", ""),
        )
        print(f"[OK] breaking-only result: {res}")
        return 0
    allow_seed = os.environ.get("ALLOW_SEED_FALLBACK", "true").lower() in ("1", "true", "yes")
    payload = run_tracker(
        config_path=args.config,
        output_path=args.output,
        seed_only=args.seed_only,
        parse_pdfs=args.parse_pdfs,
        cache_from=args.cache_from,
        allow_seed_fallback=allow_seed,
        fetch_profiles=not args.no_profiles,
        refresh_officials=args.refresh_officials,
    )
    m = payload["metadata"]
    print(f"[OK] v{m['version']} generated {args.output} | mode={m['run_mode']} | counts={m['counts']} | digest={len(payload['digest']['highlights'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
