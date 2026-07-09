from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
import csv
import json
import os
import re
import smtplib
from typing import Callable

from playwright.sync_api import sync_playwright
import time

PRICE_LIMIT = 2000
ALERT_TO = "jxu799@gatech.edu"
CONFIG_PATH = Path("config/property_sources.json")
DATA_DIR = Path("data")
OUTPUT_PATH = DATA_DIR / "apartment_listings.csv"
SEEN_PATH = DATA_DIR / "apartment_seen.json"


@dataclass(frozen=True)
class PropertySource:
    name: str
    urls: list[str]
    parser_name: str
    fetch_mode: str = "body_text"


def normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def safe_int(value: str | None):
    if not value:
        return None
    return int(value.replace(",", ""))


def extract_available_date(text: str) -> str:
    normalized = normalize_text(text)
    patterns = [
        r"Move-in:\s*([0-9]{1,2}/[0-9]{1,2}(?:\s*-\s*[0-9]{1,2}/[0-9]{1,2})?)",
        r"Available\s+(Now|Immediately|[0-9]{1,2}/[0-9]{1,2}(?:\s*-\s*[0-9]{1,2}/[0-9]{1,2})?)",
        r"Availability:\s*([0-9]{1,2}/[0-9]{1,2}(?:\s*-\s*[0-9]{1,2}/[0-9]{1,2})?|Now|Immediately)",
    ]

    for pattern in patterns:
        match = re.search(pattern, normalized, re.IGNORECASE)
        if match:
            return normalize_text(match.group(1))

    return ""


def goto_with_retry(page, url: str, attempts: int = 3, wait_sec: float = 2.0, wait_until: str = "domcontentloaded", timeout: int = 60000):
    last_exc = None
    for attempt in range(1, attempts + 1):
        try:
            page.goto(url, wait_until=wait_until, timeout=timeout)
            return
        except Exception as e:
            print(f"goto attempt {attempt}/{attempts} failed for {url}: {e}")
            last_exc = e
            if attempt < attempts:
                time.sleep(wait_sec)

    # all attempts failed
    raise last_exc


def dedupe_listings(listings: list[dict]) -> list[dict]:
    unique = []
    seen = set()
    for listing in listings:
        key = (listing["property"], listing.get("unit", ""), listing.get("price", ""), listing.get("url", ""))
        if key not in seen:
            seen.add(key)
            unique.append(listing)
    return unique


def listing_key(listing: dict) -> str:
    return "|".join(
        [
            listing["property"],
            listing.get("unit", ""),
            str(listing.get("price", "")),
            listing.get("url", ""),
        ]
    )


def load_seen_keys() -> set[str]:
    if not SEEN_PATH.exists():
        return set()

    try:
        with SEEN_PATH.open("r", encoding="utf-8") as file:
            data = json.load(file)
        return set(data.get("seen_keys", []))
    except Exception:
        return set()


def save_seen_keys(seen_keys: set[str]):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with SEEN_PATH.open("w", encoding="utf-8") as file:
        json.dump(
            {
                "updated_at": datetime.now().isoformat(),
                "seen_keys": sorted(seen_keys),
            },
            file,
            indent=2,
        )


def load_property_sources() -> list[PropertySource]:
    if CONFIG_PATH.exists():
        with CONFIG_PATH.open("r", encoding="utf-8") as file:
            raw_sources = json.load(file)
        return [
            PropertySource(
                name=source["name"],
                urls=source["urls"],
                parser_name=source["parser"],
                fetch_mode=source.get("mode", "body_text"),
            )
            for source in raw_sources
        ]

    return [
        PropertySource(
            name="Nine15 Midtown",
            urls=[
                "https://floorplans.nine15midtown.com/models?building_id=1",
                "https://floorplans.nine15midtown.com/models?building_id=2",
            ],
            parser_name="parse_nine15",
        ),
        PropertySource(
            name="MAA Midtown",
            urls=["https://www.maac.com/georgia/atlanta/maa-midtown/"],
            parser_name="parse_maa_midtown",
        ),
        PropertySource(
            name="The Hue Midtown",
            urls=["https://www.thehuemidtown.com/floor-plans/"],
            parser_name="parse_hue",
        ),
        PropertySource(
            name="Hanover Midtown",
            urls=["https://livehanovermidtown.com/floorplans/"],
            parser_name="parse_hanover",
            fetch_mode="hanover_cards",
        ),
    ]


def write_listings_snapshot(listings: list[dict]):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "property",
        "unit",
        "layout",
        "price",
        "sqft",
        "term",
        "available_date",
        "url",
        "raw_text",
    ]

    with OUTPUT_PATH.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=fieldnames)

        writer.writeheader()
        writer.writerows(listings)


def send_email_alert(new_listings: list[dict]):
    smtp_host = os.getenv("ALERT_SMTP_HOST")
    smtp_port = int(os.getenv("ALERT_SMTP_PORT", "587"))
    smtp_user = os.getenv("ALERT_SMTP_USER")
    smtp_password = os.getenv("ALERT_SMTP_PASSWORD")
    from_email = os.getenv("ALERT_FROM_EMAIL", smtp_user or ALERT_TO)

    if not smtp_host or not smtp_user or not smtp_password:
        print(
            "Email alert skipped: set ALERT_SMTP_HOST, ALERT_SMTP_USER, and ALERT_SMTP_PASSWORD."
        )
        return

    subject = f"Apt agent - {len(new_listings)} new listing(s)"
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = from_email
    message["To"] = ALERT_TO

    lines = []
    if new_listings:
        lines.extend([
            f"Found {len(new_listings)} new listing(s) matching your criteria.",
            "",
        ])
        for listing in new_listings:
            available_date = listing.get("available_date", "")
            lines.extend(
                [
                    f'Property: {listing["property"]}',
                    f'Unit: {listing.get("unit", "")}',
                    f'Layout: {listing.get("layout", "")}',
                    f'Price: ${listing["price"]:,}' if listing.get("price") is not None else "Price: ",
                    f'Sqft: {listing.get("sqft", "")}',
                    f'Term: {listing.get("term", "")}',
                    f'URL: {listing.get("url", "")}',
                    "",
                ]
            )
            if available_date:
                lines.insert(-1, f"Available: {available_date}")
    else:
        lines.extend([
            "Search done, no new units meeting your criteria.",
            "",
        ])

    message.set_content("\n".join(lines))

    with smtplib.SMTP(smtp_host, smtp_port) as server:
        server.starttls()
        server.login(smtp_user, smtp_password)
        server.send_message(message)

    print(f"Sent email alert to {ALERT_TO}")


def parse_nine15(page_text: str, property_name: str) -> list[dict]:
    listings = []
    normalized = normalize_text(page_text)
    pattern = re.compile(
        r"Unit\s+([A-Z0-9()\-]+)\s*-\s*(.*?)Base Rent\s*\$([\d,]+)\s*Sq\.\s*Ft\.\s*([\d,]+).*?Term\s+([\d\s]+Months)",
        re.IGNORECASE,
    )

    for match in pattern.finditer(normalized):
        price = int(match.group(3).replace(",", ""))
        if price > PRICE_LIMIT:
            continue

        details = match.group(2).strip()
        layout_match = re.search(
            r"(Studio|\d+\s+Bed[s]?)\s*\|\s*(\d+\s+Bath[s]?)",
            details,
            re.IGNORECASE,
        )

        listings.append(
            {
                "property": property_name,
                "unit": match.group(1).strip(),
                "layout": layout_match.group(0) if layout_match else "",
                "price": price,
                "sqft": safe_int(match.group(4)),
                "term": match.group(5).strip(),
                "available_date": extract_available_date(match.group(0)),
                "url": f"https://floorplans.nine15midtown.com/units/{match.group(1).strip()}",
                "raw_text": f"Unit {match.group(1).strip()} - {details} Base Rent ${match.group(3)} Sq. Ft. {match.group(4)} Term {match.group(5).strip()}",
            }
        )

    return listings


def parse_maa_midtown(page_text: str, property_name: str) -> list[dict]:
    listings = []
    normalized = normalize_text(page_text)
    pattern = re.compile(
        r"Unit\s+#?(\d+)\s+(Studio|\d+\s+Bed[s]?),\s*(\d+\s+Bath[s]?)\s+([\d,]+)\s+Sq\.\s*Ft\.?\s+.*?(?:Move-in:\s*([0-9]{1,2}/[0-9]{1,2}(?:\s*-\s*[0-9]{1,2}/[0-9]{1,2})?))?\s+Rent starting at\s*\$([\d,]+)",
        re.IGNORECASE,
    )

    for match in pattern.finditer(normalized):
        price = int(match.group(6).replace(",", ""))
        if price > PRICE_LIMIT:
            continue

        unit = match.group(1).strip()
        layout = f"{match.group(2).strip()} | {match.group(3).strip()}"
        sqft = safe_int(match.group(4))
        available_date = normalize_text(match.group(5)) if match.group(5) else extract_available_date(match.group(0))

        listings.append(
            {
                "property": property_name,
                "unit": unit,
                "layout": layout,
                "price": price,
                "sqft": sqft,
                "term": "",
                "available_date": available_date,
                "url": f"https://www.maac.com/georgia/atlanta/maa-midtown/?apartmentName={unit}",
                "raw_text": match.group(0),
            }
        )

    return listings


def parse_hanover(page_text: str, property_name: str) -> list[dict]:
    listings = []
    normalized = normalize_text(page_text)
    pattern = re.compile(
        r"#?\s*([A-Z0-9]+)\s+(Studio|\d+\s*Bed[s]?)\s*(\d+)\s*bath\s*([\d,]+(?:\s*-\s*[\d,]+)?)\s+sq\.\s*ft\.?\s*Starting at\s*\$([\d,]+)",
        re.IGNORECASE,
    )

    for match in pattern.finditer(normalized):
        price = int(match.group(5).replace(",", ""))
        if price > PRICE_LIMIT:
            continue

        listings.append(
            {
                "property": property_name,
                "unit": match.group(1).strip(),
                "layout": f"{match.group(2).strip()} | {match.group(3).strip()} Bath",
                "price": price,
                "sqft": safe_int(match.group(4).split("-")[0].strip()),
                "term": "",
                "available_date": extract_available_date(match.group(0)),
                "url": f"https://livehanovermidtown.com/floorplans/{match.group(1).strip().lower()}/",
                "raw_text": match.group(0),
            }
        )

    return listings


def scrape_hanover(property_name: str, main_url: str, parser: Callable[[str, str], list[dict]]) -> list[dict]:
    listings = []

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            goto_with_retry(page, main_url, wait_until="networkidle", attempts=3, wait_sec=2, timeout=60000)
            page.wait_for_timeout(3000)

            cards = page.locator(".jd-fp-floorplan-card")
            card_count = cards.count()
            for index in range(card_count):
                card = cards.nth(index)
                card_text = card.inner_text(timeout=10000)
                if "Starting at" not in card_text:
                    continue

                href = card.get_attribute("href") or main_url
                parsed = parser(card_text, property_name)
                for listing in parsed:
                    listing["url"] = f"https://livehanovermidtown.com{href}"
                if parsed:
                    listings.extend(parsed)
        except Exception as error:
            print(f"{property_name}: failed to scrape {main_url}: {error}")
        finally:
            browser.close()

    unique = dedupe_listings(listings)
    print(f"{property_name}: found {len(unique)} matching listing(s) on {main_url}")
    return unique


def parse_hue(page_text: str, property_name: str) -> list[dict]:
    listings = []
    normalized = normalize_text(page_text)
    pattern = re.compile(
        r"Apt\s+(\d+)\s+(.*?)\s*From\s*\$([\d,]+)\s*Sq\.\s*Ft\.?\s*([\d,]+)(?:\s*Available\w*)?",
        re.IGNORECASE,
    )

    for match in pattern.finditer(normalized):
        price = int(match.group(3).replace(",", ""))
        if price > PRICE_LIMIT:
            continue

        raw_layout = match.group(2).strip()
        layout_match = re.search(
            r"(Studio|\d+\s*Bed[s]?)(?:\s*[-A-Za-z0-9]+)?(?:\s*(\d+)\s*Bath[s]?)?",
            raw_layout,
            re.IGNORECASE,
        )

        layout = raw_layout
        if layout_match:
            bed_text = layout_match.group(1).strip()
            bath_text = f"{layout_match.group(2).strip()} Bath" if layout_match.group(2) else ""
            layout = " | ".join(part for part in [bed_text, bath_text] if part)

        listings.append(
            {
                "property": property_name,
                "unit": match.group(1),
                "layout": layout,
                "price": price,
                "sqft": safe_int(match.group(4)),
                "term": "",
                "available_date": extract_available_date(match.group(0)),
                "url": "https://www.thehuemidtown.com/floor-plans/",
                "raw_text": match.group(0),
            }
        )

    return listings


PARSER_REGISTRY: dict[str, Callable[[str, str], list[dict]]] = {
    "parse_nine15": parse_nine15,
    "parse_maa_midtown": parse_maa_midtown,
    "parse_hanover": parse_hanover,
    "parse_hue": parse_hue,
}


def scrape_property(property_name: str, urls: list[str], parser: Callable[[str, str], list[dict]]) -> list[dict]:
    results = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)

        for url in urls:
            page = browser.new_page()
            try:
                goto_with_retry(page, url, wait_until="domcontentloaded", attempts=3, wait_sec=2, timeout=60000)
                page.wait_for_timeout(3000)
                body_text = page.locator("body").inner_text(timeout=60000)
                parsed = parser(body_text, property_name)
                print(f"{property_name}: found {len(parsed)} matching listing(s) on {url}")
                results.extend(parsed)
            except Exception as error:
                print(f"{property_name}: failed to scrape {url}: {error}")
            finally:
                page.close()

        browser.close()

    return dedupe_listings(results)


def scrape_all_properties() -> list[dict]:
    all_listings = []
    for source in load_property_sources():
        parser = PARSER_REGISTRY[source.parser_name]
        if source.fetch_mode == "hanover_cards":
            all_listings.extend(scrape_hanover(source.name, source.urls[0], parser))
        else:
            all_listings.extend(scrape_property(source.name, source.urls, parser))

    return dedupe_listings(all_listings)


def run_daily_alert():
    if os.getenv("LOG_TIMESTAMPS", "1") == "1":
        print(f"Run started: {datetime.now().isoformat()}")
    seen_keys = load_seen_keys()
    current_listings = scrape_all_properties()

    new_listings = []
    for listing in current_listings:
        key = listing_key(listing)
        if key not in seen_keys:
            new_listings.append(listing)
            seen_keys.add(key)

    current_listings = sorted(
        current_listings,
        key=lambda item: (
            item["property"],
            item.get("price", 0),
            item.get("unit", ""),
        ),
    )

    write_listings_snapshot(current_listings)
    save_seen_keys(seen_keys)
    send_email_alert(new_listings)
    if os.getenv("LOG_TIMESTAMPS", "1") == "1":
        print(f"Run finished: {datetime.now().isoformat()}")


if __name__ == "__main__":
    run_daily_alert()