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


def latest_report_url():
    """Return the link to the most recent AM/PM report PDF on the NBA page."""
    response = requests.get(REPORT_PAGE, headers=HEADERS, timeout=30)
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")

    links = []
    for a in soup.find_all("a", href=True):
        href = urljoin(REPORT_PAGE, a["href"])
        if href.endswith(("AM.pdf", "PM.pdf")):
            links.append(href)

    if not links:
        raise RuntimeError("No injury report PDF links found on the page")
    return links[-1]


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
    now_et = datetime.now(ZoneInfo("America/New_York"))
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

    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2, sort_keys=True)

    print(f"Report: {report_url}")
    print(f"Players parsed: {len(injuries)}")


if __name__ == "__main__":
    main()
