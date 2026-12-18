"""Fetch the latest official NBA injury report and write it to injuries.json."""
import io
import json
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import pdfplumber
import requests
from bs4 import BeautifulSoup

REPORT_PAGE = "https://official.nba.com/nba-injury-report-2026-27-season/"
HEADERS = {"User-Agent": "Mozilla/5.0"}
OUTPUT_FILE = "injuries.json"

PLAYER_PATTERN = re.compile(
    r"([A-Za-z\u00C0-\u024F.'\-]+(?:\s+(?:Jr\.|Sr\.|II|III|IV))?),\s*"
    r"([A-Za-z\u00C0-\u024F.'\-]+(?:\s+[A-Za-z\u00C0-\u024F.'\-]+)*)\s+"
    r"(Out|Questionable|Probable|Doubtful)\b"
)


ET = ZoneInfo("America/New_York")
STATIC_REPORT_URL = "https://ak-static.cms.nba.com/referee/injury/Injury-Report_{date}_{hh}_{mm}{ap}.pdf"
REPORT_NAME = re.compile(r"Injury-Report_(\d{4}-\d{2}-\d{2})_(\d{2})_(\d{2})(AM|PM)\.pdf$", re.I)
HEARTBEAT_MIN = 14   # rewrite the file at least this often, so "checked N min ago" stays truthful


def eastern_now():
    return datetime.now(ET)


def report_time(url):
    """Eastern time of a report, read from its file name (None if it doesn't match)."""
    m = REPORT_NAME.search(url)
    if not m:
        return None
    hour = int(m.group(2)) % 12 + (12 if m.group(4).upper() == "PM" else 0)
    day = datetime.strptime(m.group(1), "%Y-%m-%d")
    return day.replace(hour=hour, minute=int(m.group(3)), tzinfo=ET)


def slot_url(slot):
    """File-server address of the report for a 15-minute slot (Eastern time)."""
    hour12 = slot.hour % 12 or 12
    return STATIC_REPORT_URL.format(
        date=slot.strftime("%Y-%m-%d"),
        hh=f"{hour12:02d}",
        mm=f"{slot.minute:02d}",
        ap="AM" if slot.hour < 12 else "PM",
    )


def report_exists(url):
    """True if the URL serves a real PDF (guards against soft-404 pages)."""
    try:
        with requests.get(url, headers=HEADERS, timeout=20, stream=True) as r:
            return r.status_code == 200 and next(r.iter_content(chunk_size=5), b"").startswith(b"%PDF")
    except requests.RequestException:
        return False


def page_links():
    """Report links listed on the NBA page as (eastern time, url), sorted oldest to newest."""
    response = requests.get(REPORT_PAGE, headers=HEADERS, timeout=30)
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")

    found = []
    for a in soup.find_all("a", href=True):
        href = urljoin(REPORT_PAGE, a["href"])
        when = report_time(href)
        if when:
            found.append((when, href))
    return sorted(found)


def latest_report_url():
    """Newest report: the newest link on the NBA page, or a newer one found on the file server."""
    listed = []
    try:
        listed = page_links()
    except requests.RequestException as e:
        print(f"Could not read the report page ({e}); probing the file server instead")

    newest = listed[-1] if listed else None

    # The page can lag behind the file server, so also look for newer 15-minute slots directly
    now = eastern_now()
    slot = now.replace(minute=now.minute - now.minute % 15, second=0, microsecond=0)
    floor = slot - timedelta(hours=6)
    if newest and newest[0] > floor:
        floor = newest[0]

    while slot > floor:
        url = slot_url(slot)
        if report_exists(url):
            print(f"Found a newer report than the page lists: {url}")
            return url
        slot -= timedelta(minutes=15)

    if newest:
        return newest[1]
    raise RuntimeError("No injury report found")


def unchanged(payload):
    """True if the file already holds this exact report and was written less than HEARTBEAT_MIN ago."""
    try:
        with open(OUTPUT_FILE, encoding="utf-8") as f:
            old = json.load(f)
        written = datetime.strptime(old["generated_at_utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (OSError, ValueError, KeyError):
        return False
    same = all(old.get(k) == payload[k] for k in ("ok", "date_et", "report_url", "players"))
    return same and datetime.now(timezone.utc) - written < timedelta(minutes=HEARTBEAT_MIN)


def parse_line(line):
    """Turn one report line into ("First Last", "Status"), or None if it has no player."""
    match = PLAYER_PATTERN.search(line)
    if not match:
        return None

    last_name = match.group(1).strip()
    first_name = match.group(2).strip()
    status = match.group(3)

    # The PDF sometimes glues the suffix to the name (ButlerIII, ShannonJr): add the space,
    # and give Jr/Sr their period so every name is written the same way
    last_name = re.sub(r"(?<=[a-z])(Jr\.?|Sr\.?|III|II|IV)$", r" \1", last_name)
    last_name = re.sub(r"\b(Jr|Sr)$", r"\1.", last_name)

    return f"{first_name} {last_name}", status


def parse_report(pdf_bytes, stop_value):
    """Read the PDF and collect players, stopping at tomorrow's date."""
    injuries = {}

    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for page in pdf.pages:
            text = page.extract_text()
            if not text:
                continue

            stop_found = stop_value in text
            if stop_found:
                text = text.split(stop_value)[0]

            # Process each line separately to avoid capturing team names
            for line in text.splitlines():
                parsed = parse_line(line)
                if parsed:
                    name, status = parsed
                    injuries[name] = status

            if stop_found:
                break

    return injuries


def main():
    # The NBA report uses US Eastern dates, and the GitHub runner clock is UTC
    now_et = eastern_now()
    stop_value = (now_et + timedelta(days=1)).strftime("%m/%d/%Y")

    report_url = latest_report_url()
    response = requests.get(report_url, headers=HEADERS, timeout=60)
    response.raise_for_status()

    injuries = parse_report(response.content, stop_value)

    payload = {
        # ok=False means nothing was parsed, so consumers should not trust the list
        "ok": len(injuries) > 0,
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "date_et": now_et.strftime("%Y-%m-%d"),
        "report_url": report_url,
        "count": len(injuries),
        "players": injuries,
    }

    if unchanged(payload):
        print(f"Report: {report_url}")
        print("No change, keeping the current injuries.json")
        return

    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2, sort_keys=True)

    print(f"Report: {report_url}")
    print(f"Players parsed: {len(injuries)}")


if __name__ == "__main__":
    main()
