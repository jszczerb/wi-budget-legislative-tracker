#!/usr/bin/env python3
"""Annual Holiday Routine for The King Street Desk (v7.9.25).

Evaluates the current America/Chicago date dynamically across years for 7 US/Wisconsin
holidays:
  1. New Year's Day (Jan 1)
  2. Easter Sunday (exact Gregorian Computus / Butcher's algorithm)
  3. Memorial Day (last Monday of May — respectful, reflective, civic tone)
  4. Independence Day (July 4)
  5. Labor Day (first Monday of September)
  6. Thanksgiving Day (fourth Thursday of November)
  7. Christmas Day (Dec 25)

Publishes up to 4 idempotent holiday dispatches per holiday day at local
America/Chicago slots:
  - morning:   07:00
  - midday:    10:30
  - afternoon: 13:30
  - evening:   17:30

Tracks state in data/holiday_state.json (keyed by "YYYY-MM-DD:<slot>"),
enforces Auggie Kowalski style guardrails (zero em-dashes, zero car metaphors,
zero plumbing talk), injects same-day + prior-year anti-repetition history into
Gemini prompts, and ships pre-seeded high-craft Christmas 2026 dispatches so
December 25, 2026 shines even if Gemini rate-limits.

Publishes strictly into data/article_archive.json["specials"] and
data/data.json["special_reports"] with is_cabinet_change=False. Never touches
governor_updates.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

try:
    import requests
except ImportError:  # pragma: no cover
    requests = None

CHICAGO_TZ = ZoneInfo("America/Chicago")

HOLIDAY_SLOTS: tuple[tuple[str, int, int, str], ...] = (
    ("morning", 7, 0, "Morning Feature"),
    ("midday", 10, 30, "Midday Bulletin"),
    ("afternoon", 13, 30, "Afternoon Dispatch"),
    ("evening", 17, 30, "Evening Wrap-Up"),
)

# Forbidden imagery / terms (Auggie Kowalski strict rules)
_FORBIDDEN_CAR_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"\bcheck[- ]engine\b", "status check"),
    (r"\bbumper[- ]to[- ]bumper\b", "wall-to-wall"),
    (r"\bsteering wheel\b", "helm"),
    (r"\bspark plugs?\b", "sparks"),
    (r"\bcarburetors?\b", "controls"),
    (r"\bgearshifts?\b", "switches"),
    (r"\btailpipes?\b", "chimneys"),
    (r"\bexhaust pipes?\b", "flues"),
    (r"\bflat tires?\b", "slow starts"),
    (r"\bgas pedals?\b", "pace"),
    (r"\bheadlights?\b", "lanterns"),
    (r"\bwindshields?\b", "windowpanes"),
    (r"\bodometers?\b", "ledgers"),
    (r"\bmileage\b", "distance"),
    (r"\bhorsepower\b", "energy"),
    (r"\btransmissions?\b", "handoffs"),
    (r"\bradiators?\b", "heaters"),
    (r"\bpistons?\b", "parts"),
    (r"\bclutches?\b", "pauses"),
    (r"\bengines?\b", "machinery"),
    (r"\bbrakes?\b", "stops"),
)

_FORBIDDEN_PLUMBING_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"\bwater heaters?\b", "hearth"),
    (r"\bsump pumps?\b", "equipment"),
    (r"\bplumbing\b", "infrastructure"),
    (r"\bplumber\b", "craftsman"),
    (r"\bseptic\b", "back-office"),
    (r"\bsewers?\b", "tunnels"),
    (r"\bfaucets?\b", "taps"),
    (r"\btoilets?\b", "fixtures"),
    (r"\bclogged\b", "backed up"),
    (r"\bclogs?\b", "bottlenecks"),
    (r"\bleaking\b", "seeping"),
    (r"\bleaky\b", "porous"),
    (r"\bleaks?\b", "slips"),
    (r"\bdrains?\b", "draws"),
    (r"\bpipes?\b", "lines"),
    (r"\bvalves?\b", "gates"),
    (r"\bboilers?\b", "furnace"),
)

_FORBIDDEN_CHECK_WORDS = (
    "em-dash",
    "carburetor",
    "spark plug",
    "gearshift",
    "tailpipe",
    "exhaust pipe",
    "steering wheel",
    "windshield",
    "odometer",
    "horsepower",
    "plumbing",
    "plumber",
    "septic",
    "sewer",
    "faucet",
    "toilet",
    "sump pump",
    "water heater",
)


def easter_sunday(year: int) -> dt.date:
    """Compute Western Easter Sunday using the exact Gregorian Computus (Butcher's algorithm)."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return dt.date(year, month, day)


def _nth_weekday_of_month(year: int, month: int, weekday: int, n: int) -> dt.date:
    """Return the nth occurrence (1-indexed) of weekday (0=Mon..6=Sun) in month."""
    first = dt.date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + dt.timedelta(days=offset + 7 * (n - 1))


def _last_weekday_of_month(year: int, month: int, weekday: int) -> dt.date:
    """Return the last occurrence of weekday (0=Mon..6=Sun) in month."""
    if month == 12:
        last_day = dt.date(year, 12, 31)
    else:
        last_day = dt.date(year, month + 1, 1) - dt.timedelta(days=1)
    offset = (last_day.weekday() - weekday) % 7
    return last_day - dt.timedelta(days=offset)


def get_holidays_for_year(year: int) -> dict[dt.date, dict[str, str]]:
    """Return mapping of date -> holiday metadata for all 7 supported holidays."""
    return {
        dt.date(year, 1, 1): {
            "key": "new_years_day",
            "name": "New Year's Day",
            "tone": "witty_civic",
        },
        easter_sunday(year): {
            "key": "easter_sunday",
            "name": "Easter Sunday",
            "tone": "warm_light",
        },
        _last_weekday_of_month(year, 5, 0): {
            "key": "memorial_day",
            "name": "Memorial Day",
            "tone": "respectful_reflective",
        },
        dt.date(year, 7, 4): {
            "key": "independence_day",
            "name": "Independence Day",
            "tone": "witty_civic",
        },
        _nth_weekday_of_month(year, 9, 0, 1): {
            "key": "labor_day",
            "name": "Labor Day",
            "tone": "warm_civic",
        },
        _nth_weekday_of_month(year, 11, 3, 4): {
            "key": "thanksgiving_day",
            "name": "Thanksgiving Day",
            "tone": "warm_witty",
        },
        dt.date(year, 12, 25): {
            "key": "christmas_day",
            "name": "Christmas Day",
            "tone": "dickens_holiday",
        },
    }


def get_holiday_for_date(target_date: dt.date) -> dict[str, str] | None:
    return get_holidays_for_year(target_date.year).get(target_date)


def now_chicago() -> dt.datetime:
    return dt.datetime.now(CHICAGO_TZ)


def get_due_slots(local_dt: dt.datetime, state: dict[str, Any], force_slot: str | None = None) -> list[tuple[str, str]]:
    """Return list of (slot_key, slot_label) due right now and not yet published."""
    date_str = local_dt.date().isoformat()
    published = state.get("published_slots") or {}
    due: list[tuple[str, str]] = []
    if force_slot:
        for skey, _h, _m, slabel in HOLIDAY_SLOTS:
            if skey == force_slot:
                if f"{date_str}:{skey}" not in published:
                    due.append((skey, slabel))
                return due
        return due

    cur_minutes = local_dt.hour * 60 + local_dt.minute
    for skey, h, m, slabel in HOLIDAY_SLOTS:
        slot_minutes = h * 60 + m
        # Allow a 5-minute early margin for slight cron jitter
        if cur_minutes >= (slot_minutes - 5) and f"{date_str}:{skey}" not in published:
            due.append((skey, slabel))
    return due


def sanitize_auggie_text(text: str) -> str:
    """Enforce zero em-dashes, zero car metaphors, and zero plumbing terms."""
    if not text:
        return ""
    out = str(text)
    # Remove em-dashes and spaced en-dashes cleanly
    out = re.sub(r"\s*\u2014\s*", ", ", out)
    out = re.sub(r"\s*\u2013\s*", ", ", out)
    out = out.replace("--", ", ")
    # Clean doubled punctuation caused by replacements
    out = re.sub(r",\s*,", ",", out)
    out = re.sub(r",\s*\.", ".", out)
    out = re.sub(r"\(\s*,\s*", "(", out)
    out = re.sub(r"\s{2,}", " ", out)

    for pattern, repl in _FORBIDDEN_CAR_PATTERNS:
        out = re.sub(pattern, repl, out, flags=re.IGNORECASE)
    for pattern, repl in _FORBIDDEN_PLUMBING_PATTERNS:
        out = re.sub(pattern, repl, out, flags=re.IGNORECASE)
    return out.strip()


def sanitize_special_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """Apply sanitize_auggie_text recursively to all user-visible fields."""
    cleaned = dict(entry)
    for key in ("subject", "headline", "subhead", "bottom_line"):
        if key in cleaned and isinstance(cleaned[key], str):
            cleaned[key] = sanitize_auggie_text(cleaned[key])
    if isinstance(cleaned.get("paragraphs"), list):
        cleaned["paragraphs"] = [sanitize_auggie_text(p) for p in cleaned["paragraphs"] if str(p).strip()]
    if isinstance(cleaned.get("sections"), list):
        new_sections = []
        for sec in cleaned["sections"]:
            if not isinstance(sec, dict):
                continue
            new_sections.append({
                "heading": sanitize_auggie_text(str(sec.get("heading") or "")),
                "paragraphs": [sanitize_auggie_text(str(p)) for p in (sec.get("paragraphs") or []) if str(p).strip()],
            })
        cleaned["sections"] = new_sections
    return cleaned


def load_json_safe(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# Pre-seeded Christmas 2026 launch copy (guaranteed zero em-dashes, zero car
# metaphors, zero plumbing talk, zero cross-slot repetition)
# ---------------------------------------------------------------------------
PRESEEDED_CHRISTMAS_2026: dict[str, dict[str, Any]] = {
    "morning": {
        "slug": "christmas-2026-morning-dickens-capitol-square",
        "category": "Holiday Edition",
        "subject": "Christmas Morning on the Square: A Wisconsin Carol",
        "headline": "A Capitol Square Carol: Ghosts of Budgets Past, Quiet Present, and January Yet to Come",
        "subhead": "On a hushed December morning in Madison, even the marble dome pauses to wish Wisconsin a Merry Christmas.",
        "sections": [
            {
                "heading": "Stave I: The Quietest Ledger in Madison",
                "paragraphs": [
                    "First, to be plain with you: the Capitol Square is dead quiet this morning, and for once, nobody is issuing a rebuttal. Frost clings to the granite steps like stubborn footnotes on an omnibus memo. Down King Street, the coffee shops have pulled their chairs onto the tables, the lobbyists have surrendered their lanyards to the coat hook, and the Wisconsin State Capitol dome rises cleanly against a pale winter sky.",
                    "If Charles Dickens had ever stepped off a morning stagecoach onto East Mifflin Street in late December, he would have smiled at the scene. Madison is a city of ledgers, hearings, and polite handshakes, yet on Christmas morning even the sharpest pens in Dane County rest inside their drawers. No motion papers rustle in the hallways. No press office is demanding an immediate quote before noon."
                ],
            },
            {
                "heading": "Stave II: Three Visitors in the Rotunda",
                "paragraphs": [
                    "Imagine, if you will, taking a slow turn beneath the grand mural before the rest of the town wakes. The Spirit of Sessions Past drifts softly past the brass doors, carrying old hearing schedules, late-night floor rolls, and tall stacks of green amendment sheets that once felt urgent enough to shake the chandeliers. Seen in the calm light of December 25, most of those fierce exchanges look smaller, humbler, and distinctly human.",
                    "The Spirit of the Present asks far less. It points simply toward the lit parlor windows across Wisconsin: kitchen tables in Hartford, farmhouses outside Rubicon, snow-dusted porches along Lake Superior, and warm living rooms from Eau Claire to Green Bay. Here are neighbors trading butter cookies, calling distant cousins, and agreeing, at least until Tuesday, that the world can manage itself for twenty-four hours.",
                    "Then lingers the Spirit of January Yet to Come, quiet and patient on the north terrace. It says nothing about who will hold the gavel or which bill earns the first public hearing. It reminds us only that a fresh calendar arrives in ten days, and that good stewardship begins with clear eyes, steady nerves, and a measure of goodwill toward the people sitting across the aisle."
                ],
            },
            {
                "heading": "Stave III: To Every Reader Across the Badger State",
                "paragraphs": [
                    "It is easy, covering state government day after day, to mistake volume for importance and heat for light. Holidays do us the rare civic favor of turning the volume all the way down. They remind reporters, lawmakers, agency clerks, and citizens alike that the whole enterprise exists for ordinary lives lived far from the hearing room.",
                    "So close the binder for today, pour something warm, and forgive yourself for leaving the email tab untouched until tomorrow. From our desk on King Street to every corner of Wisconsin, we wish you a bright, restful, and genuinely Merry Christmas."
                ],
            },
        ],
        "bottom_line": "Even the loudest square in Wisconsin keeps one silent morning a year. Merry Christmas from The King Street Desk.",
        "source_urls": [],
        "generated_by": "holiday_preseed_christmas_2026",
    },
    "midday": {
        "slug": "christmas-2026-midday-wisdot-sleigh-advisory",
        "category": "Holiday Edition",
        "subject": "WisDOT Holiday Airspace and Sleigh-Lane Advisory",
        "headline": "WisDOT Issues Temporary Sleigh-Lane Advisory, Grants Chimney Right-of-Way Through Midnight",
        "subhead": "Orange barrels along the Square enter mandatory holiday hibernation while salt sheds report unusually cheerful morale.",
        "sections": [
            {
                "heading": "Airspace and Roof-Clearance Bulletin",
                "paragraphs": [
                    "In a remarkably brisk midday holiday bulletin, our fictional desk at the Wisconsin Department of Transportation confirmed that all rooftop landing zones statewide have been cleared for seasonal sleigh traffic until midnight. Officials waived routine height-variance paperwork after reviewers concluded that arguing with eight flying reindeer over municipal setback rules would delay morning deliveries well past Green Bay.",
                    "Along Highway 151 and Interstate 94, electronic message boards briefly flashed festive reminders to keep goggles clear of blowing snow and candy canes and avoid passing snowplows carrying suspiciously large sacks of parcels. State salt-shed supervisors reported morale at a twelve-month high, largely because nobody dialed the hotline before 10:00 AM to ask why their driveway had not yet been dusted."
                ],
            },
            {
                "heading": "Orange Barrel Hibernation Notice",
                "paragraphs": [
                    "Perhaps the most welcome announcement came from the capital corridor itself: every orange cone and construction barricade within four blocks of Capitol Square has been formally granted a forty-eight-hour holiday pass. Spokespeople declined to promise they would stay tucked away past January, noting with polite bureaucratic realism that spring arrives eventually and concrete remembers grudges."
                ],
            },
        ],
        "bottom_line": "Clear skies, calm plows, and forty-eight hours of barrel peace. Safe travels across Wisconsin.",
        "source_urls": [],
        "generated_by": "holiday_preseed_christmas_2026",
    },
    "afternoon": {
        "slug": "christmas-2026-afternoon-lab-north-pole-audit",
        "category": "Holiday Edition",
        "subject": "Mock LAB Audit Report 26-HO: North Pole Workshop",
        "headline": "Mock Audit Report 26-HO: North Pole Workshop Faces Questions Over Elf Overtime and Cookie Receipts",
        "subhead": "Deadpan afternoon review praises on-time delivery rate while flagging an unresolved backlog in the Naughty-or-Nice appeals queue.",
        "sections": [
            {
                "heading": "Executive Overview",
                "paragraphs": [
                    "Acting in the finest tradition of dry, footnote-rich Wisconsin oversight, The King Street Desk presents Mock Performance Evaluation 26-HO, a purely playful afternoon audit of North Pole Workshop Operations for the 2026 peak season. Auditors commended the organization for achieving a reported 100 percent overnight fulfillment mark across snowy terrain, though they noted the agency declined to share its proprietary chimney-mapping spreadsheet."
                ],
            },
            {
                "heading": "Selected Findings",
                "paragraphs": [
                    "Finding 1: Overtime Accruals. Between December 10 and December 24, toy-bench shifts exceeded standard statutory hours across seven out of eight departments. Management attributed the spike to late wish-list amendments submitted after bedtime.",
                    "Finding 2: Cookie and Milk Procurement. Field samplers encountered inconsistent quality standards statewide, ranging from artisanal gingerbread in Madison to suspiciously crumbly store-brand wafers left near Milwaukee.",
                    "Finding 3: Appeals Backlog. Approximately 14,200 petitions seeking reclassification from the Naughty Ledger to the Nice Ledger remain pending review. Most filings cite extenuating sibling circumstances."
                ],
            },
            {
                "heading": "Agency Response",
                "paragraphs": [
                    "In a concise two-sentence letter, Santa's Chief of Staff thanked auditors for the feedback, confirmed that cocoa reserves remain fully funded for Fiscal Year 2027, and gently reminded reviewers that auditors themselves are still subject to annual list placement."
                ],
            },
        ],
        "bottom_line": "Flawless overnight delivery, questionable cookie variance, and zero appetite to audit the Chief of Staff.",
        "source_urls": [],
        "generated_by": "holiday_preseed_christmas_2026",
    },
    "evening": {
        "slug": "christmas-2026-evening-night-after-finance",
        "category": "Holiday Edition",
        "subject": "Evening Closing Dispatch: The Night After Finance",
        "headline": "The Night After Finance: Omnibus Casserole Carryovers, Pie Motions, and Adjournment to the Couch",
        "subhead": "Evening floor session yields bipartisan agreement on leftover turkey sandwiches and unanimous consent for a second cup of decaf.",
        "sections": [
            {
                "heading": "Leftover Budget Balances",
                "paragraphs": [
                    "As dusk settles over Wisconsin, holiday households across the state have convened their traditional evening conference committee over the kitchen counter. At stake: a surprisingly healthy carryover balance of mashed potatoes, two contested corners of pecan pie, and an unspent reserve of cranberry sauce that nobody remembers authorizing in November.",
                    "Floor leaders reported brisk negotiations around the aluminum foil drawer. A late substitute amendment proposed sending the last dinner roll to the morning toaster account, while rank-and-file diners pressed firmly for immediate distribution alongside sliced turkey. After brief caucus deliberations near the refrigerator, the matter passed on a crisp voice vote."
                ],
            },
            {
                "heading": "Adjournment Sine Die",
                "paragraphs": [
                    "By 8:00 PM, the gavel is expected to fall quietly in favor of flannel blankets, dimmed tree lights, and the uncontested right to stop keeping score for one evening. Wrapping paper sits recycled by the back porch, the kettle cools on the stove, and Madison waits patiently for sunrise.",
                    "Thank you for reading The King Street Desk throughout the year. Have a peaceful, warm Christmas night, Wisconsin."
                ],
            },
        ],
        "bottom_line": "Motion carried: leftover pie to the kitchen table, everybody else to the couch.",
        "source_urls": [],
        "generated_by": "holiday_preseed_christmas_2026",
    },
}


def _generic_fallback_entry(holiday: dict[str, str], slot_key: str, slot_label: str, local_date: dt.date) -> dict[str, Any]:
    """Tasteful non-repetitive fallback copy for any future holiday when Gemini is unavailable."""
    h_name = holiday["name"]
    h_key = holiday["key"]
    year = local_date.year
    is_memorial = h_key == "memorial_day"

    if is_memorial:
        headline_map = {
            "morning": f"A Quiet Morning Across Wisconsin on {h_name} {year}",
            "midday": f"{h_name} Reflection: Honoring Service Across Every County",
            "afternoon": f"Afternoon Notes from a Hushed Capitol Square on {h_name}",
            "evening": f"Evening Tribute: Closing {h_name} {year} in Gratitude",
        }
        body_map = {
            "morning": "On Memorial Day morning, the Wisconsin Capitol Square stands quiet beneath the spring sky. Today is set aside to remember the Wisconsinites and Americans who gave their lives in service to the nation. Pause for a moment of gratitude with family and neighbors across your community.",
            "midday": "From small-town cemeteries in northern Wisconsin to memorials overlooking Lake Michigan, communities gather today to honor those who never returned home. No legislative business is more enduring than keeping faith with their memory.",
            "afternoon": "At 3:00 PM local time, the National Moment of Remembrance invites every corner of the state to stop and reflect. Today belongs not to debate or partisanship, but to quiet civic gratitude.",
            "evening": "As dusk settles across the Badger State on Memorial Day evening, we honor the families who carry forward the memory of loved ones lost in service. Wishing Wisconsin a peaceful evening of remembrance.",
        }
    else:
        headline_map = {
            "morning": f"Happy {h_name} {year} from The King Street Desk",
            "midday": f"{h_name} Midday Bulletin: Capitol Square Takes a Rare Pause",
            "afternoon": f"{h_name} Afternoon Note: Quiet Hallways, Full Tables",
            "evening": f"Closing Out {h_name} {year}: A Quiet Evening Across Wisconsin",
        }
        body_map = {
            "morning": f"Good morning, Wisconsin, and a warm {h_name} from our desk on King Street. The hearing rooms are closed, the calendars are clear, and the state Capitol takes a well-earned breath. Step away from the headlines and enjoy the day.",
            "midday": f"Midday check from Madison on {h_name}: zero motions filed, zero roll calls scheduled, and an encouraging surplus of leisure time reported across all seventy-two counties.",
            "afternoon": f"Afternoon dispatch on {h_name}: the press room coffeepot has been formally retired until tomorrow morning, and even the most persistent policy watchers have agreed to postpone debate until the next business day.",
            "evening": f"As {h_name} {year} winds down across Wisconsin, thank you for reading The King Street Desk. Tomorrow brings fresh filings and new hearings, but tonight belongs to home and rest.",
        }

    return {
        "slug": f"{h_key}-{year}-{slot_key}",
        "category": "Holiday Edition",
        "subject": f"{h_name} {year}: {slot_label}",
        "headline": headline_map.get(slot_key, f"{h_name} {year} Update"),
        "subhead": f"A special {h_name} {slot_label.lower()} from Auggie Kowalski on King Street.",
        "sections": [
            {
                "heading": slot_label,
                "paragraphs": [body_map.get(slot_key, "")],
            }
        ],
        "bottom_line": f"Warm wishes for a meaningful {h_name} from The King Street Desk.",
        "source_urls": [],
        "generated_by": "holiday_fallback",
    }


def _generate_with_gemini(
    holiday: dict[str, str],
    slot_key: str,
    slot_label: str,
    local_date: dt.date,
    same_day_used: list[dict[str, Any]],
    prior_year_items: list[dict[str, Any]],
    api_key: str,
    model: str,
) -> dict[str, Any] | None:
    if not api_key or requests is None:
        return None

    h_name = holiday["name"]
    h_key = holiday["key"]
    year = local_date.year
    tone = holiday["tone"]

    if tone == "respectful_reflective":
        tone_instruction = (
            "TONE: Respectful, warm, reflective, and civic. Honor Wisconsin and American service members "
            "who gave their lives. Do NOT include snark, satire, or punchlines on Memorial Day."
        )
    elif h_key == "christmas_day" and slot_key == "morning":
        tone_instruction = (
            "TONE: Victorian Dickensian warmth (inspired by A Christmas Carol) blended with Auggie Kowalski's "
            "Velvet Scalpel Capitol Square voice. Write 550-700 words wishing Wisconsin a Merry Christmas."
        )
    else:
        tone_instruction = (
            "TONE: Auggie Kowalski Velvet Scalpel voice. Crisp, witty, tongue-in-cheek Wisconsin Capitol humor "
            "appropriate for a quiet holiday when the legislature is closed. Keep it fresh, warm, and clever."
        )

    word_target = "550-700 words (2-3 sections)" if slot_key == "morning" else "220-320 words (1-2 sections)"
    same_day_txt = "\n".join(
        f"- [{x.get('slot')}] {x.get('headline')} (themes: {x.get('themes', '')})"
        for x in same_day_used
    ) or "(none yet today)"
    prior_txt = "\n".join(
        f"- ({x.get('date')}) {x.get('headline')}"
        for x in prior_year_items[-12:]
    ) or "(none recorded yet)"

    prompt = f"""You are Auggie Kowalski writing for The King Street Desk (a Wisconsin Capitol & budget newsletter).
Today is {h_name}, {local_date.isoformat()} ({slot_label}, America/Chicago).

{tone_instruction}

LENGTH: {word_target}.

STRICT STYLE RULES:
- ZERO em-dashes or en-dashes (use commas, periods, colons, or parentheses instead).
- ZERO car metaphors (no engines, gears, clutches, transmissions, spark plugs, steering wheels, odometers, brakes).
- ZERO plumbing metaphors (no pipes, drains, faucets, sewers, valves, leaks, clogs, boilers).
- ZERO recycled jokes or repeated phrasing!

ALREADY PUBLISHED TODAY (DO NOT reuse these angles, jokes, or agencies):
{same_day_txt}

PRIOR YEARS FOR {h_name.upper()} (DO NOT repeat these headlines or jokes):
{prior_txt}

Return ONLY valid JSON with this exact schema:
{{
  "subject": "Short 5-9 word deck label",
  "headline": "Sharp editorial headline",
  "subhead": "One crisp subhead sentence",
  "themes": "Comma-separated keywords/agencies used so future slots avoid repeating them",
  "sections": [
    {{"heading": "Section heading", "paragraphs": ["Paragraph 1...", "Paragraph 2..."]}}
  ],
  "bottom_line": "One memorable closing sentence"
}}"""

    endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    try:
        resp = requests.post(
            endpoint,
            json={
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"temperature": 0.85, "responseMimeType": "application/json"},
            },
            timeout=35,
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
        text = (
            data.get("candidates", [{}])[0]
            .get("content", {})
            .get("parts", [{}])[0]
            .get("text", "")
        )
        if not text:
            return None
        parsed = json.loads(text)
        if not parsed.get("headline") or not parsed.get("sections"):
            return None
        return {
            "slug": f"{h_key}-{year}-{slot_key}",
            "category": "Holiday Edition",
            "subject": str(parsed.get("subject") or f"{h_name} {year}"),
            "headline": str(parsed["headline"]),
            "subhead": str(parsed.get("subhead") or ""),
            "themes": str(parsed.get("themes") or ""),
            "sections": parsed["sections"],
            "bottom_line": str(parsed.get("bottom_line") or ""),
            "source_urls": [],
            "generated_by": f"gemini:{model}",
        }
    except Exception:
        return None


def build_holiday_special(
    holiday: dict[str, str],
    slot_key: str,
    slot_label: str,
    local_dt: dt.datetime,
    state: dict[str, Any],
    api_key: str,
    model: str,
) -> dict[str, Any]:
    local_date = local_dt.date()
    date_str = local_date.isoformat()
    h_key = holiday["key"]

    # Guaranteed high-craft launch copy for Christmas 2026
    if date_str == "2026-12-25" and slot_key in PRESEEDED_CHRISTMAS_2026:
        raw = dict(PRESEEDED_CHRISTMAS_2026[slot_key])
    else:
        same_day_used = [
            v for k, v in (state.get("published_slots") or {}).items()
            if k.startswith(f"{date_str}:")
        ]
        prior_year_items = list((state.get("history_by_holiday") or {}).get(h_key) or [])
        raw = _generate_with_gemini(
            holiday, slot_key, slot_label, local_date, same_day_used, prior_year_items, api_key, model
        )
        if raw is None:
            raw = _generic_fallback_entry(holiday, slot_key, slot_label, local_date)

    # Flatten sections -> paragraphs
    flat_paragraphs: list[str] = []
    for sec in raw.get("sections") or []:
        for p in sec.get("paragraphs") or []:
            if str(p).strip():
                flat_paragraphs.append(str(p).strip())

    entry = {
        "slug": raw.get("slug") or f"{h_key}-{local_date.year}-{slot_key}",
        "date": date_str,
        "category": "Holiday Edition",
        "subject": raw.get("subject") or f"{holiday['name']} {local_date.year}: {slot_label}",
        "headline": raw.get("headline") or f"{holiday['name']} {local_date.year}",
        "subhead": raw.get("subhead") or "",
        "sections": raw.get("sections") or [],
        "paragraphs": flat_paragraphs,
        "bottom_line": raw.get("bottom_line") or "",
        "source_urls": [],
        "generated_by": raw.get("generated_by") or "holiday_routine",
        "is_cabinet_change": False,
        "is_holiday_edition": True,
        "holiday_key": h_key,
        "holiday_name": holiday["name"],
        "holiday_slot": slot_key,
        "published_cst": local_dt.strftime("%Y-%m-%d %I:%M %p %Z"),
    }
    return sanitize_special_entry(entry)


def _upsert_special(specials: list[dict[str, Any]], new_entry: dict[str, Any]) -> list[dict[str, Any]]:
    slug = str(new_entry.get("slug") or "")
    out = [s for s in specials if str(s.get("slug") or "") != slug]
    out.insert(0, new_entry)
    return out


def run_holiday_routine(
    data_path: Path,
    archive_path: Path,
    state_path: Path,
    now_dt: dt.datetime | None = None,
    force_slot: str | None = None,
    check_only: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    local_dt = (now_dt or now_chicago()).astimezone(CHICAGO_TZ)
    local_date = local_dt.date()
    holiday = get_holiday_for_date(local_date)
    if not holiday:
        return {
            "is_holiday": False,
            "date": local_date.isoformat(),
            "published": [],
            "message": f"{local_date.isoformat()} is not one of the 7 scheduled holidays; fast exit.",
        }

    state = load_json_safe(state_path, {"published_slots": {}, "history_by_holiday": {}})
    if not isinstance(state, dict):
        state = {"published_slots": {}, "history_by_holiday": {}}
    state.setdefault("published_slots", {})
    state.setdefault("history_by_holiday", {})

    due = get_due_slots(local_dt, state, force_slot=force_slot)
    if check_only:
        return {
            "is_holiday": True,
            "holiday": holiday["name"],
            "date": local_date.isoformat(),
            "due_slots": [s[0] for s in due],
            "published": [],
        }

    if not due:
        return {
            "is_holiday": True,
            "holiday": holiday["name"],
            "date": local_date.isoformat(),
            "due_slots": [],
            "published": [],
            "message": f"All due slots for {holiday['name']} ({local_date.isoformat()}) are already published.",
        }

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    model = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"

    archive_obj = load_json_safe(archive_path, {"editions": [], "specials": []})
    if isinstance(archive_obj, dict):
        editions = list(archive_obj.get("editions") or [])
        specials = list(archive_obj.get("specials") or [])
    else:
        editions = list(archive_obj) if isinstance(archive_obj, list) else []
        specials = []

    data_obj = load_json_safe(data_path, {})
    data_specials = list(data_obj.get("special_reports") or []) if isinstance(data_obj, dict) else []

    published_records: list[dict[str, Any]] = []
    for slot_key, slot_label in due:
        entry = build_holiday_special(holiday, slot_key, slot_label, local_dt, state, api_key, model)
        specials = _upsert_special(specials, entry)
        data_specials = _upsert_special(data_specials, entry)

        slot_id = f"{local_date.isoformat()}:{slot_key}"
        state["published_slots"][slot_id] = {
            "slug": entry["slug"],
            "date": local_date.isoformat(),
            "slot": slot_key,
            "holiday_key": holiday["key"],
            "holiday_name": holiday["name"],
            "headline": entry["headline"],
            "themes": entry.get("subject", ""),
            "generated_by": entry["generated_by"],
            "published_cst": entry["published_cst"],
        }
        hist = list(state["history_by_holiday"].get(holiday["key"]) or [])
        hist.append({
            "date": local_date.isoformat(),
            "slot": slot_key,
            "headline": entry["headline"],
        })
        state["history_by_holiday"][holiday["key"]] = hist[-40:]
        published_records.append({
            "slot": slot_key,
            "slug": entry["slug"],
            "headline": entry["headline"],
            "generated_by": entry["generated_by"],
        })

    if not dry_run:
        save_json(archive_path, {"editions": editions, "specials": specials})
        if isinstance(data_obj, dict):
            data_obj["special_reports"] = data_specials
            save_json(data_path, data_obj)
        save_json(state_path, state)

    return {
        "is_holiday": True,
        "holiday": holiday["name"],
        "date": local_date.isoformat(),
        "due_slots": [s[0] for s in due],
        "published": published_records,
        "dry_run": dry_run,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="The King Street Desk Annual Holiday Routine (v7.9.25)")
    p.add_argument("--data", type=Path, default=Path("data/data.json"))
    p.add_argument("--archive", type=Path, default=Path("data/article_archive.json"))
    p.add_argument("--state", type=Path, default=Path("data/holiday_state.json"))
    p.add_argument("--date", type=str, default="", help="Optional ISO datetime override (America/Chicago) for testing")
    p.add_argument("--slot", type=str, default="", choices=["", "morning", "midday", "afternoon", "evening"])
    p.add_argument("--check-only", action="store_true", help="Exit 0 after printing JSON status without writing files")
    p.add_argument("--dry-run", action="store_true", help="Generate content without writing JSON files")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    now_dt = None
    if args.date:
        parsed = dt.datetime.fromisoformat(args.date)
        now_dt = parsed if parsed.tzinfo else parsed.replace(tzinfo=CHICAGO_TZ)
    res = run_holiday_routine(
        data_path=args.data,
        archive_path=args.archive,
        state_path=args.state,
        now_dt=now_dt,
        force_slot=args.slot or None,
        check_only=args.check_only,
        dry_run=args.dry_run,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
