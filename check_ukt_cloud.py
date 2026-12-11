#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import re
import time
import urllib.parse
import urllib.request
from datetime import date, datetime
from pathlib import Path
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

PORTAL_URL = "https://termin.meinukt.de/portal-app/#/ha1/dynamic-home"
CURRENT_APPOINTMENT = date(2027, 2, 16)
BASE_DIR = Path(__file__).resolve().parent
STATE_FILE = BASE_DIR / "last_notified.json"
LOG_FILE = BASE_DIR / "termin_check.log"

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
HEADLESS = os.environ.get("HEADLESS", "true").lower() != "false"
BROWSER_CHANNEL = os.environ.get("BROWSER_CHANNEL", "").strip() or None

MONTH_MAP = {
    "jan": 1, "januar": 1,
    "feb": 2, "februar": 2,
    "mär": 3, "mrz": 3, "märz": 3,
    "apr": 4, "april": 4,
    "mai": 5,
    "jun": 6, "juni": 6,
    "jul": 7, "juli": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "okt": 10, "oktober": 10,
    "nov": 11, "november": 11,
    "dez": 12, "dezember": 12,
}


def log(message: str) -> None:
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{timestamp}] {message}"
    print(line)
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def send_telegram(message: str) -> None:
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log("WARNUNG: TELEGRAM_BOT_TOKEN oder TELEGRAM_CHAT_ID nicht gesetzt.")
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = urllib.parse.urlencode(
        {
            "chat_id": TELEGRAM_CHAT_ID,
            "text": message,
            "disable_web_page_preview": "true",
        }
    ).encode("utf-8")

    req = urllib.request.Request(url, data=payload, method="POST")
    with urllib.request.urlopen(req, timeout=15) as resp:
        if resp.status != 200:
            log(f"Telegram-Fehlerstatus: {resp.status}")


def load_last_notified() -> str | None:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8")).get("earliest_date")
        except (json.JSONDecodeError, OSError):
            return None
    return None


def save_last_notified(date_iso: str) -> None:
    STATE_FILE.write_text(
        json.dumps({"earliest_date": date_iso}, indent=2) + "\n",
        encoding="utf-8",
    )


def infer_upcoming_date(day: int, month: int, today: date) -> date | None:
    for year in (today.year, today.year + 1):
        try:
            candidate = date(year, month, day)
            if candidate >= today:
                return candidate
        except ValueError:
            continue
    return None


def extract_dates(text: str, cutoff: date) -> tuple[list[date], date | None]:
    today = date.today()
    all_valid: list[date] = []
    earlier: list[date] = []

    month_pattern = re.compile(
        r"\b(\d{1,2})\.\s*(Januar|Jan|Februar|Feb|März|Mär|Mrz|April|Apr|Mai|Juni|Jun|Juli|Jul|August|Aug|September|Sept|Sep|Oktober|Okt|November|Nov|Dezember|Dez)\.?(?=\s|$|[^a-zA-ZäöüÄÖÜ])",
        re.IGNORECASE,
    )
    for day_str, month_str in month_pattern.findall(text):
        month = MONTH_MAP.get(month_str.lower())
        if month:
            parsed = infer_upcoming_date(int(day_str), month, today)
            if parsed:
                all_valid.append(parsed)
                if parsed < cutoff:
                    earlier.append(parsed)

    for raw in re.findall(r"\b(\d{1,2}\.\d{1,2}\.\d{4})\b", text):
        try:
            parsed = datetime.strptime(raw, "%d.%m.%Y").date()
            if parsed >= today:
                all_valid.append(parsed)
                if parsed < cutoff:
                    earlier.append(parsed)
        except ValueError:
            continue

    unique_sorted = sorted(set(all_valid))
    earliest_match = min(earlier) if earlier else None
    return unique_sorted, earliest_match


def check_portal() -> None:
    with sync_playwright() as p:
        launch_kwargs: dict[str, object] = {"headless": HEADLESS}
        if BROWSER_CHANNEL:
            launch_kwargs["channel"] = BROWSER_CHANNEL

        browser = p.chromium.launch(**launch_kwargs)
        context = browser.new_context(locale="de-DE")
        context.set_default_timeout(30000)
        page = context.new_page()

        try:
            page.goto(PORTAL_URL, wait_until="domcontentloaded", timeout=30000)

            page.get_by_role("radio", name="Allgemeine Ambulanz -").check()
            page.get_by_role("radio", name="Ich bestätige, dass ich den").check()

            page.wait_for_timeout(2000)
            still_loading = True
            for _ in range(60):
                current_text = page.locator("body").inner_text()
                if "Suche nach freien Terminen" not in current_text:
                    still_loading = False
                    break
                time.sleep(1)

            if still_loading:
                log("WARNUNG: Suche nach freien Terminen war nach 60 Sekunden noch aktiv.")

            page.wait_for_timeout(1000)
            visible_text = page.locator("body").inner_text()
            all_dates, earliest = extract_dates(visible_text, CURRENT_APPOINTMENT)
            formatted_all = [d.strftime("%d.%m.%Y") for d in all_dates]
            log(f"Erkannte Daten auf der Seite: {formatted_all}")

            if earliest:
                earliest_str = earliest.strftime("%d.%m.%Y")
                earliest_iso = earliest.isoformat()
                log(f"TREFFER: Früherer Termin gefunden am {earliest_str}")

                if load_last_notified() != earliest_iso:
                    send_telegram(
                        f"Hautklinik Tübingen: Früherer Termin am {earliest_str} frei "
                        f"(vor dem 16.02.2027)!\n{PORTAL_URL}"
                    )
                    save_last_notified(earliest_iso)
            else:
                log("Kein Termin vor dem 16.02.2027 gefunden.")

        except PlaywrightTimeoutError:
            log("Timeout beim Laden des Portals.")
        except Exception as exc:
            log(f"Fehler bei der Prüfung: {exc}")
        finally:
            browser.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="UKT Hautklinik Termin-Checker")
    parser.add_argument(
        "--test-telegram",
        action="store_true",
        help="Sendet eine Testnachricht über Telegram und beendet das Skript.",
    )
    args = parser.parse_args()

    if args.test_telegram:
        send_telegram("Test: Telegram-Benachrichtigung für UKT Termin-Check funktioniert.")
        log("Telegram-Testnachricht gesendet.")
        return

    check_portal()


if __name__ == "__main__":
    main()
