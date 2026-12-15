#!/usr/bin/env python3
"""
Стежить за графіком відключень на alerts.energy і шле зміни в Telegram.
Додатково: попередження за ~5 хв до вимкнення/увімкнення світла.
Залежності: pip install requests beautifulsoup4 tzdata
"""
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

# --- Налаштування -----------------------------------------------------------
BASE = "https://alerts.energy/vinnytska-oblast/vinnytsiaoblenergo/4.2"
PAGES = {"сьогодні": BASE, "завтра": BASE + "/zavtra"}
STATE_FILE = Path(__file__).with_name("state.json")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
    "Accept-Language": "uk-UA,uk;q=0.9,en-US;q=0.8,en;q=0.7",
    "Accept-Encoding": "gzip, deflate, br",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Cache-Control": "max-age=0",
}

SESSION = requests.Session()
SESSION.headers.update(HEADERS)

TG_TOKEN = os.environ.get("TG_TOKEN", "")
TG_CHAT = os.environ.get("TG_CHAT", "")

TZ = ZoneInfo("Europe/Kyiv")
ALERT_WINDOW = 10

# --- Парсинг ----------------------------------------------------------------
def parse_page(html: str):
    soup = BeautifulSoup(html, "html.parser")
    summary = soup.select_one("bh-shutdown-summary section.shutdown-summary")
    if summary is None:
        return None

    date_el = summary.select_one("header p")
    m = re.search(r"\d{2}\.\d{2}\.\d{2}", date_el.get_text() if date_el else "")
    date = m.group(0) if m else "?"

    intervals = []
    for li in summary.select("ul.summary-intervals > li"):
        times = [t.get_text(strip=True) for t in li.select("strong time")]
        if len(times) == 2:
            intervals.append(f"{times[0]}-{times[1]}")

    return date, intervals

def fetch(url: str, retries: int = 3):
    for attempt in range(1, retries + 1):
        try:
            r = SESSION.get(url, timeout=30)
            if r.status_code != 200:
                print(f"[!] {url}: HTTP {r.status_code}", file=sys.stderr)
                return None
            return parse_page(r.text)
        except requests.exceptions.ConnectionError as e:
            print(f"[!] Спроба {attempt}/{retries}: {e}", file=sys.stderr)
            if attempt < retries:
                time.sleep(10 * attempt)
            else:
                return None
        except requests.exceptions.Timeout:
            print(f"[!] Спроба {attempt}/{retries}: timeout", file=sys.stderr)
            if attempt < retries:
                time.sleep(10 * attempt)
            else:
                return None
    return None

# --- Telegram ---------------------------------------------------------------
def send(text: str):
    if not TG_TOKEN or not TG_CHAT:
        print("[TG не налаштовано] " + text)
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            data={"chat_id": TG_CHAT, "text": text},
            timeout=30,
        ).raise_for_status()
        print(f"[✓] Надіслано: {text[:60]}...")
    except Exception as e:
        print(f"[✗] Помилка відправки: {e}", file=sys.stderr)

# --- Логіка -----------------------------------------------------------------
def total_hours(intervals):
    def mins(t):
        h, m = t.split(":")
        return int(h) * 60 + int(m)
    return sum(mins(b) - mins(a) for a, b in (i.split("-") for i in intervals)) / 60

def fmt_intervals(intervals):
    return "\n".join(f"• {i}" for i in intervals)

def to_dt(date_str: str, hhmm: str):
    d, m, y = date_str.split(".")
    day = datetime(int("20" + y), int(m), int(d), tzinfo=TZ)
    h, mi = hhmm.split(":")
    h = int(h)
    if h == 24:
        return day + timedelta(days=1)
    return day.replace(hour=h, minute=int(mi))

def check_alerts(date: str, intervals, state):
    if date == "?" or not intervals:
        return
    now = datetime.now(TZ)
    notified = state.setdefault("notified", [])

    for itv in intervals:
        try:
            start_s, end_s = itv.split("-")
            start = to_dt(date, start_s)
            end = to_dt(date, end_s)
            if end <= start:
                end += timedelta(days=1)
        except ValueError:
            continue

        for kind, moment, emoji, verb in (
            ("start", start, "⚡", "вимкнуть"),
            ("end",   end,   "💡", "увімкнуть"),
        ):
            delta = (moment - now).total_seconds() / 60
            key = f"{date}|{itv}|{kind}"
            if 0.5 < delta <= ALERT_WINDOW and key not in notified:
                msg = f"{emoji} Через ~{round(delta)} хв {verb} світло ({itv}, {date})"
                send(msg)
                notified.append(key)

    today = now.strftime("%d.%m.%y")
    yesterday = (now - timedelta(days=1)).strftime("%d.%m.%y")
    state["notified"] = [k for k in notified if k.split("|")[0] in (today, yesterday)]

def main():
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}

    for label, url in PAGES.items():
        result = fetch(url)
        if result is None:
            continue

        date, new = result
        key = f"{label}:{date}"
        old = state.get(key)

        if old is None:
            if new:
                msg = (
                    f"Черга 4.2, {label} ({date}):\n"
                    f"{fmt_intervals(new)}\n"
                    f"Усього: {total_hours(new):g} год без світла"
                )
                send(msg)
        elif old != new:
            added = [i for i in new if i not in old]
            removed = [i for i in old if i not in new]
            lines = [f"Графік 4.2 змінився, {label} ({date})"]
            if added:
                lines.append("Додано:\n" + fmt_intervals(added))
            if removed:
                lines.append("Прибрано:\n" + fmt_intervals(removed))
            lines.append("Тепер:\n" + (fmt_intervals(new) if new else "без відключень"))
            lines.append(f"Усього: {total_hours(new):g} год")
            send("\n".join(lines))

        state[key] = new
        check_alerts(date, new, state)

    day_keys = [k for k in state if ":" in k]
    for k in day_keys[:-6]:
        del state[k]
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    print("[✓] state.json оновлено")

if __name__ == "__main__":
    main()
