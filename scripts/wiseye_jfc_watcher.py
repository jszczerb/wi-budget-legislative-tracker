#!/usr/bin/env python3
"""WisconsinEye (wiseye.org) Joint Committee on Finance (JFC) Special Edition watcher.

Strictly scoped to the Joint Committee on Finance (explicitly excludes Joint Legislative
Audit Committee, news conferences, floor sessions, study committees, and court hearings).

Authenticates via environment variables WISEYE_EMAIL and WISEYE_PASSWORD (GitHub Actions
Secrets — never hardcoded). If either credential is missing, logs a clear setup notice
and exits cleanly with code 0 so scheduled workflows never spam failure emails.

When a new JFC hearing transcript/caption track is available, calls Gemini to write an
Auggie Kowalski "JFC Special Edition" (Velvet Scalpel style, zero car metaphors, zero
plumbing talk, zero em-dashes) and prepends it to data/article_archive.json["specials"]
and data/data.json["special_reports"] so the normal UI and localStorage "new since last
visit" badge pick it up automatically.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html as html_lib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urljoin
import xml.etree.ElementTree as ET

try:
    import requests
except ImportError:  # pragma: no cover
    requests = None

try:
    from bs4 import BeautifulSoup
except ImportError:  # pragma: no cover
    BeautifulSoup = None

UA = (
    "Mozilla/5.0 (compatible; TheKingStreetDesk/7.9.23; "
    "+https://github.com/jszczerb/wi-budget-legislative-tracker)"
)
WISEYE_BASE = "https://wiseye.org"
WISEYE_COMMITTEES_FEED = f"{WISEYE_BASE}/category/committees/feed/"
WISEYE_COMMITTEES_PAGE = f"{WISEYE_BASE}/category/committees/"
WISEYE_WP_API = f"{WISEYE_BASE}/wp-json/wp/v2/posts"
WISEYE_LOGIN_URL = f"{WISEYE_BASE}/wp-login.php"
LEGIS_JFC_HEARINGS_BASE = "https://docs.legis.wisconsin.gov/2025/related/hearings/joint/finance"

_JFC_POSITIVE_RE = re.compile(r"\bjoint\s+committee\s+on\s+finance\b", re.I)
_JFC_EXCLUDE_RE = re.compile(
    r"\b("
    r"joint\s+legislative\s+audit|"
    r"audit\s+committee|"
    r"study\s+committee|"
    r"news\s+conference|"
    r"press\s+conference|"
    r"circuit\s+court|"
    r"supreme\s+court|"
    r"floor\s+session|"
    r"assembly\s+committee|"
    r"senate\s+committee|"
    r"wisconsin\s+policy\s+forum|"
    r"rewind"
    r")\b",
    re.I,
)

_CAR_METAPHOR_WORDS = (
    "engine", "gear", "gears", "piston", "pistons", "throttle", "dashboard",
    "steering wheel", "bumper", "headlights", "windshield", "odometer",
    "horsepower", "carburetor", "transmission", "clutch", "tailgate", "flatbed",
    "freeway", "highway", "brakes", "gas pedal", "cruise control",
)
_PLUMBING_WORDS = (
    "scraper", "pipeline", "github actions", "workflow", "json", "html",
    "api endpoint", "transcript parser", "repository", "regex", "cron job",
    "webdriver", "playwright", "localstorage", "webhook",
)


def _log(msg: str) -> None:
    print(f"[wiseye-jfc] {msg}", flush=True)


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def is_jfc_hearing(title: str, url: str = "") -> bool:
    """Return True strictly for Joint Committee on Finance meetings (never Joint Audit)."""
    blob = f"{title or ''} {url or ''}".strip()
    if not blob:
        return False
    if _JFC_EXCLUDE_RE.search(blob):
        return False
    return bool(_JFC_POSITIVE_RE.search(blob))


def _slug_hash(text: str) -> str:
    return hashlib.sha1(str(text or "").encode("utf-8")).hexdigest()[:8]


def _extract_date_from_text_or_url(text: str, url: str = "") -> str:
    """Extract YYYY-MM-DD from URL path or readable date text."""
    m = re.search(r"/(20\d{2})/(\d{2})/(\d{2})/", str(url or ""))
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    m_iso = re.search(r"\b(20\d{2}-\d{2}-\d{2})\b", str(text or ""))
    if m_iso:
        return m_iso.group(1)
    for fmt in ("%B %d, %Y", "%b %d, %Y", "%a, %d %b %Y"):
        m_txt = re.search(r"([A-Za-z]+,?\s+\d{1,2},?\s+20\d{2}|\d{1,2}\s+[A-Za-z]+\s+20\d{2})", str(text or ""))
        if m_txt:
            raw = m_txt.group(1).replace("  ", " ").strip()
            try:
                return dt.datetime.strptime(raw, fmt).date().isoformat()
            except ValueError:
                continue
    return ""


def _sanitize_auggie_text(text: str) -> str:
    """Enforce zero em-dashes/en-dashes and strip stray markdown/HTML tags."""
    s = html_lib.unescape(str(text or ""))
    s = re.sub(r"<[^>]+>", " ", s)
    # Replace em-dash and en-dash cleanly (zero em-dashes rule)
    s = s.replace("\u2014", ", ")
    s = s.replace("\u2013", "-")
    s = re.sub(r"\s+--\s+", ", ", s)
    s = re.sub(r",\s*,+", ",", s)
    s = re.sub(r"\s+,", ",", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def check_style_violations(text: str) -> list[str]:
    """Return any style violations found (em-dashes, car metaphors, plumbing talk)."""
    low = str(text or "").lower()
    issues: list[str] = []
    if "\u2014" in str(text or ""):
        issues.append("contains em-dash")
    for w in _CAR_METAPHOR_WORDS:
        if re.search(rf"\b{re.escape(w)}\b", low):
            issues.append(f"car metaphor: {w}")
    for w in _PLUMBING_WORDS:
        if re.search(rf"\b{re.escape(w)}\b", low):
            issues.append(f"plumbing term: {w}")
    return issues


def parse_vtt_or_srt(raw: str) -> str:
    """Convert WebVTT or SRT caption tracks into clean plain-text transcript prose."""
    lines_out: list[str] = []
    for line in str(raw or "").splitlines():
        s = line.strip()
        if not s:
            continue
        if s.upper().startswith(("WEBVTT", "NOTE", "STYLE", "REGION")):
            continue
        if re.fullmatch(r"\d+", s):
            continue
        if re.match(r"^\d{1,2}:\d{2}(:\d{2})?[.,]\d{3}\s*-->", s):
            continue
        s = re.sub(r"<[^>]+>", "", s)
        s = re.sub(r"\s+", " ", s).strip()
        if s and (not lines_out or lines_out[-1] != s):
            lines_out.append(s)
    return " ".join(lines_out)


def load_state(state_path: Path) -> dict[str, Any]:
    if state_path.exists():
        try:
            parsed = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(parsed, dict) and isinstance(parsed.get("processed"), dict):
                return parsed
        except Exception as exc:
            _log(f"Warning: could not parse existing state ({exc}); starting fresh.")
    return {"version": 1, "last_checked_utc": "", "processed": {}}


def save_state(state_path: Path, state: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state["last_checked_utc"] = utc_now_iso()
    state_path.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def parse_committees_rss(xml_text: str) -> list[dict[str, str]]:
    """Extract JFC-only items from WisconsinEye committees RSS feed."""
    results: list[dict[str, str]] = []
    seen: set[str] = set()
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return results
    for item in root.findall(".//item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        pub = (item.findtext("pubDate") or "").strip()
        if not link or link in seen:
            continue
        if not is_jfc_hearing(title, link):
            continue
        seen.add(link)
        results.append({
            "title": title,
            "url": link,
            "date": _extract_date_from_text_or_url(pub, link),
            "source": "wiseye_rss",
        })
    return results


def parse_committees_html(html_text: str) -> list[dict[str, str]]:
    """Extract JFC-only hearing links from wiseye.org/category/committees/ HTML."""
    results: list[dict[str, str]] = []
    seen: set[str] = set()
    if BeautifulSoup is None:
        return results
    soup = BeautifulSoup(html_text, "html.parser")
    for a in soup.find_all("a", href=True):
        href = urljoin(WISEYE_BASE, str(a["href"]).strip())
        if not re.search(r"/20\d{2}/\d{2}/\d{2}/", href):
            continue
        title = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
        if not title or href in seen:
            continue
        if not is_jfc_hearing(title, href):
            continue
        seen.add(href)
        parent_txt = re.sub(r"\s+", " ", a.parent.get_text(" ", strip=True)) if a.parent else ""
        results.append({
            "title": title,
            "url": href,
            "date": _extract_date_from_text_or_url(parent_txt, href),
            "source": "wiseye_html",
        })
    return results


def discover_jfc_hearings(session: Any, timeout: int = 20) -> list[dict[str, str]]:
    """Discover recent Joint Committee on Finance hearings on wiseye.org."""
    found: dict[str, dict[str, str]] = {}

    # 1. RSS feed (lightweight, structured)
    try:
        r = session.get(WISEYE_COMMITTEES_FEED, timeout=timeout)
        if r.status_code == 200 and r.text:
            for row in parse_committees_rss(r.text):
                found[row["url"]] = row
    except Exception as exc:
        _log(f"RSS discovery note: {exc}")

    # 2. WordPress REST API fallback/enrichment
    try:
        r = session.get(
            WISEYE_WP_API,
            params={"search": "Joint Committee on Finance", "per_page": 15},
            timeout=timeout,
        )
        if r.status_code == 200:
            for post in r.json() or []:
                link = str(post.get("link") or "").strip()
                raw_title = (post.get("title") or {}).get("rendered") or ""
                title = html_lib.unescape(re.sub(r"<[^>]+>", " ", raw_title)).strip()
                if link and is_jfc_hearing(title, link) and link not in found:
                    found[link] = {
                        "title": title,
                        "url": link,
                        "date": str(post.get("date") or "")[:10] or _extract_date_from_text_or_url("", link),
                        "source": "wiseye_wp_api",
                    }
    except Exception as exc:
        _log(f"WP API discovery note: {exc}")

    # 3. Committees archive HTML
    try:
        r = session.get(WISEYE_COMMITTEES_PAGE, timeout=timeout)
        if r.status_code == 200 and r.text:
            for row in parse_committees_html(r.text):
                if row["url"] not in found:
                    found[row["url"]] = row
    except Exception as exc:
        _log(f"HTML discovery note: {exc}")

    items = list(found.values())
    items.sort(key=lambda x: x.get("date") or "", reverse=True)
    return items


def authenticate_wiseye(session: Any, email: str, password: str, timeout: int = 20) -> bool:
    """Authenticate to wiseye.org WordPress account using env-provided credentials."""
    try:
        # Prime cookies on login endpoint
        session.get(WISEYE_LOGIN_URL, timeout=timeout)
        payload = {
            "log": email,
            "pwd": password,
            "rememberme": "forever",
            "wp-submit": "Log In",
            "redirect_to": WISEYE_BASE + "/",
            "testcookie": "1",
        }
        resp = session.post(WISEYE_LOGIN_URL, data=payload, timeout=timeout, allow_redirects=True)
        # WordPress sets wordpress_logged_in_* cookie on successful login
        has_wp_cookie = any(k.startswith("wordpress_logged_in_") for k in session.cookies.keys())
        if has_wp_cookie:
            _log("Authenticated to wiseye.org successfully.")
            return True
        if resp.status_code == 200 and "Log Out" in (resp.text or ""):
            _log("Authenticated to wiseye.org successfully.")
            return True
        _log(f"Login attempt returned HTTP {resp.status_code} without active WordPress session cookie.")
        return False
    except Exception as exc:
        _log(f"Authentication error: {type(exc).__name__}: {exc}")
        return False


def extract_transcript_from_hearing(session: Any, hearing_url: str, timeout: int = 25) -> tuple[str, str]:
    """Fetch an authenticated hearing page and extract transcript/caption text if present.

    Returns (transcript_text, method_note).
    """
    try:
        resp = session.get(hearing_url, timeout=timeout)
    except Exception as exc:
        return "", f"fetch_error:{type(exc).__name__}"
    if resp.status_code != 200:
        return "", f"http_{resp.status_code}"
    body = resp.text or ""

    # 1. Look for direct .vtt / .srt caption tracks in HTML or inline player JSON
    track_urls = re.findall(r"""https?://[^\s"'<>]+?\.(?:vtt|srt)(?:\?[^\s"'<>]*)?""", body, re.I)
    for t_url in dict.fromkeys(track_urls):
        try:
            tr = session.get(t_url, timeout=timeout)
            if tr.status_code == 200 and len(tr.text or "") > 100:
                cleaned = parse_vtt_or_srt(tr.text)
                if len(cleaned.split()) >= 80:
                    return cleaned, "caption_track"
        except Exception:
            continue

    # 2. Check structured HTML transcript container if present
    if BeautifulSoup is not None:
        soup = BeautifulSoup(body, "html.parser")
        for sel in ("[class*='transcript']", "#transcript", "[data-transcript]"):
            el = soup.select_one(sel)
            if el:
                txt = re.sub(r"\s+", " ", el.get_text(" ", strip=True))
                if len(txt.split()) >= 80:
                    return txt, "html_transcript"

    return "", "awaiting_transcript"


def generate_jfc_special_edition(
    hearing: dict[str, str],
    transcript_text: str,
    model: str | None = None,
) -> dict[str, Any] | None:
    """Generate an Auggie Kowalski JFC Special Edition via Gemini API."""
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key or requests is None:
        _log("GEMINI_API_KEY missing or requests unavailable; skipping article generation.")
        return None
    gemini_model = (model or os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")).strip() or "gemini-3.5-flash-lite"
    endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{gemini_model}:generateContent?key={api_key}"

    prompt = (
        "You are Auggie Kowalski, a sharp, plainspoken Wisconsin Capitol reporter writing a "
        "JFC Special Edition in the Velvet Scalpel style (750 to 1,150 words) strictly about "
        "this Joint Committee on Finance hearing.\n\n"
        "FOCUS:\n"
        "- Key motions, roll-call or voice votes, exact dollar amounts, agency impacts, and partisan fault lines.\n"
        "- Give both majority Republicans' strongest argument and minority Democrats' strongest counter-argument.\n"
        "- Cite only facts present in the supplied transcript. Never invent quotes, votes, or dollar amounts.\n\n"
        "STRICT STYLE RULES:\n"
        "- ZERO em-dashes (never use the character \u2014 or double hyphens). Use commas, colons, or periods.\n"
        "- ZERO car or mechanical metaphors (no engine, gears, pistons, dashboard, steering, throttle, highway, brakes).\n"
        "- ZERO technical or plumbing references (no scraper, pipeline, workflow, API, JSON, HTML, script, transcript parser).\n\n"
        "Return strict JSON with keys:\n"
        "- headline (punchy, concrete, zero em-dashes)\n"
        "- subhead (1 crisp sentence stating the real stakes or dollar figure)\n"
        "- paragraphs (array of 6 to 8 substantive paragraphs, 750-1,150 words total)\n"
        "- bottom_line (1 concrete takeaway with the next fiscal or political point to watch)\n\n"
        f"Hearing Title: {hearing.get('title')}\n"
        f"Hearing Date: {hearing.get('date')}\n"
        f"Official WisconsinEye URL: {hearing.get('url')}\n\n"
        f"Transcript:\n{transcript_text[:28000]}"
    )

    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.55,
            "maxOutputTokens": 4096,
            "responseMimeType": "application/json",
        },
    }
    try:
        resp = requests.post(endpoint, json=payload, timeout=60)
        if resp.status_code != 200:
            _log(f"Gemini HTTP {resp.status_code}: {(resp.text or '')[:200]}")
            return None
        parts = (((resp.json().get("candidates") or [{}])[0].get("content") or {}).get("parts")) or []
        raw = str(parts[0].get("text") or "").strip() if parts else ""
        parsed = json.loads(raw)
        hl = _sanitize_auggie_text(parsed.get("headline") or "")
        sh = _sanitize_auggie_text(parsed.get("subhead") or "")
        paras = [_sanitize_auggie_text(p) for p in (parsed.get("paragraphs") or []) if str(p).strip()]
        bl = _sanitize_auggie_text(parsed.get("bottom_line") or "")
        wc = sum(len(p.split()) for p in paras)
        if not (hl and paras and bl and wc >= 350):
            _log(f"Gemini output rejected as short/incomplete ({wc} words).")
            return None
        slug = f"jfc-special-{hearing.get('date') or 'recent'}-{_slug_hash(hearing.get('url') or hl)}"
        return {
            "slug": slug,
            "date": hearing.get("date") or dt.datetime.now(dt.timezone.utc).date().isoformat(),
            "category": "JFC Special Edition",
            "subject": f"JFC Hearing — {hearing.get('date') or hearing.get('title')}",
            "headline": hl,
            "subhead": sh,
            "paragraphs": paras[:9],
            "bottom_line": bl,
            "source_urls": [u for u in [hearing.get("url")] if u],
            "generated_by": "gemini_api",
        }
    except Exception as exc:
        _log(f"Gemini generation failed: {type(exc).__name__}: {exc}")
        return None


def prepend_special_report(data_path: Path, archive_path: Path, config_path: Path, report: dict[str, Any]) -> None:
    """Store a JFC Special Edition in both article_archive.json and data.json."""
    slug = str(report.get("slug") or "")
    # 1. article_archive.json
    if archive_path.exists():
        archive = json.loads(archive_path.read_text(encoding="utf-8"))
        if isinstance(archive, dict):
            specials = list(archive.get("specials") or [])
            editions = list(archive.get("editions") or [])
        else:
            specials, editions = [], list(archive or [])
    else:
        specials, editions = [], []
    if not any(str(s.get("slug") or "") == slug for s in specials):
        specials.insert(0, report)
    archive_path.write_text(
        json.dumps({"editions": editions, "specials": specials[:80]}, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    # 2. data.json
    if data_path.exists():
        data = json.loads(data_path.read_text(encoding="utf-8"))
        cur_specials = list(data.get("special_reports") or [])
        if not any(str(s.get("slug") or "") == slug for s in cur_specials):
            cur_specials.insert(0, report)
        data["special_reports"] = cur_specials[:80]
        if config_path.exists():
            cfg = json.loads(config_path.read_text(encoding="utf-8"))
            data.setdefault("metadata", {})["version"] = cfg.get("version", data.get("metadata", {}).get("version"))
        data_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="WisconsinEye JFC Special Edition watcher")
    parser.add_argument("--config", type=Path, default=Path("config.json"))
    parser.add_argument("--data", type=Path, default=Path("data/data.json"))
    parser.add_argument("--archive", type=Path, default=Path("data/article_archive.json"))
    parser.add_argument("--state", type=Path, default=Path("data/wiseye_jfc_state.json"))
    parser.add_argument("--max-hearings", type=int, default=2)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    email = os.environ.get("WISEYE_EMAIL", "").strip()
    password = os.environ.get("WISEYE_PASSWORD", "").strip()
    if not email or not password:
        _log(
            "WISEYE_EMAIL and/or WISEYE_PASSWORD secret is not configured. "
            "Create a free account at https://wiseye.org/ using jszczerb+ksd@gmail.com, "
            "then add WISEYE_EMAIL and WISEYE_PASSWORD in GitHub Repo Settings -> Secrets and variables -> Actions. "
            "Exiting cleanly with code 0."
        )
        return 0

    if requests is None:
        _log("requests package is required; exiting cleanly with code 0.")
        return 0

    session = requests.Session()
    session.headers.update({"User-Agent": UA})

    if not authenticate_wiseye(session, email, password):
        _log("Skipping run until wiseye.org authentication succeeds.")
        return 0

    state = load_state(args.state)
    processed: dict[str, Any] = state["processed"]
    hearings = discover_jfc_hearings(session)
    _log(f"Discovered {len(hearings)} Joint Committee on Finance hearing(s) on wiseye.org.")

    created = 0
    for h in hearings:
        if created >= args.max_hearings:
            break
        key = h["url"]
        prev = processed.get(key) or {}
        if prev.get("status") == "published":
            continue
        _log(f"Checking JFC hearing: {h.get('date') or 'undated'} | {h.get('title')} | {key}")
        transcript, note = extract_transcript_from_hearing(session, key)
        if not transcript:
            _log(f"  No downloadable text transcript yet ({note}); will re-check on a future run.")
            processed[key] = {
                "title": h.get("title"),
                "date": h.get("date"),
                "status": note,
                "checked_at_utc": utc_now_iso(),
            }
            continue
        if args.dry_run:
            _log(f"  [dry-run] Found transcript ({len(transcript.split())} words via {note}).")
            continue
        report = generate_jfc_special_edition(h, transcript)
        if not report:
            processed[key] = {
                "title": h.get("title"),
                "date": h.get("date"),
                "status": "generation_failed",
                "checked_at_utc": utc_now_iso(),
            }
            continue
        prepend_special_report(args.data, args.archive, args.config, report)
        processed[key] = {
            "title": h.get("title"),
            "date": h.get("date"),
            "status": "published",
            "special_slug": report["slug"],
            "transcript_method": note,
            "processed_at_utc": utc_now_iso(),
        }
        created += 1
        _log(f"  Published JFC Special Edition: {report['headline']} ({report['slug']})")

    if not args.dry_run:
        save_state(args.state, state)
    _log(f"Done. JFC Special Editions published this run: {created}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
