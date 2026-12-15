#!/usr/bin/env python3
"""
Стежить за графіком відключень на alerts.energy і шле зміни в Telegram.
Запуск раз на N хвилин (cron / Планувальник Windows / GitHub Actions):
python schedule_bot.py
Потрібні змінні середовища:
TG_TOKEN  - токен бота від @BotFather
TG_CHAT   - ваш chat id (дізнатись у @userinfobot)
Залежності:
pip install requests beautifulsoup4
"""
import json
import os
import re
import sys
from pathlib import Path

import requests
from bs4 import BeautifulSoup

# --- Налаштування -----------------------------------------------------------
BASE = "https://alerts.energy/vinnytska-oblast/vinnytsiaoblenergo/4.2"
PAGES = {"сьогодні": BASE, "завтра": BASE + "/zavtra"}
STATE_FILE = Path(__file__).with_name("state.json")
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:130.0) "
        "Gecko/20100101 Firefox/130.0"
    ),
    "Accept-Language": "uk,en;q=0.8",
}
TG_TOKEN = os.environ.get("TG_TOKEN", "")
TG_CHAT = os.environ.get("TG_CHAT", "")


# --- Парсинг ----------------------------------------------------------------
def parse_page(html: str):
    """Повертає (дата, [інтервали]) або None, якщо графіка на сторінці немає."""
    soup = BeautifulSoup(html, "html.parser")
    summary = soup.select_one("bh-shutdown-summary section.shutdown-summary")
    if summary is None:
        return None  # сторінка не завантажилась або графік ще не опублікований

    # Дата: "Сьогодні, 15.12.26" / "Завтра, 16.12.26"
    date_el = summary.select_one("header p")
    m = re.search(r"\d{2}\.\d{2}\.\d{2}", date_el.get_text() if date_el else "")
    date = m.group(0) if m else "?"

    intervals = []
    for li in summary.select("ul.summary-intervals > li"):
        times = [t.get_text(strip=True) for t in li.select("strong time")]
        if len(times) == 2:
            intervals.append(f"{times[0]}-{times[1]}")

    return date, intervals


def fetch(url: str):
    r = requests.get(url, headers=HEADERS, timeout=30)
    if r.status_code != 200:
        print(f"[!] {url}: HTTP {r.status_code}", file=sys.stderr)
        return None
    return parse_page(r.text)


# --- Telegram ---------------------------------------------------------------
def send(text: str):
    if not TG_TOKEN or not TG_CHAT:
        print("[TG не налаштовано] " + text)
        return
    requests.post(
        f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
        data={"chat_id": TG_CHAT, "text": text},
        timeout=30,
    ).raise_for_status()


# --- Логіка -----------------------------------------------------------------
def total_hours(intervals):
    def mins(t):
        h, m = t.split(":")
        return int(h) * 60 + int(m)
    return sum(mins(b) - mins(a) for a, b in (i.split("-") for i in intervals)) / 60


def fmt_intervals(intervals):
    """Кожен інтервал — з нового рядка (з маркером •)."""
    return "\n".join(f"• {i}" for i in intervals)


def main():
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}

    for label, url in PAGES.items():
        result = fetch(url)
        if result is None:
            continue  # не перезаписуємо стан, якщо дані не отримали

        date, new = result
        key = f"{label}:{date}"
        old = state.get(key)

        if old is None:
            if new:  # перший раз бачимо цей день
                send(
                    f"Черга 4.2, {label} ({date}):\n"
                    f"{fmt_intervals(new)}\n"
                    f"Усього: {total_hours(new):g} год без світла"
                )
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

    # лишаємо в стані лише останні 6 записів
    state = dict(list(state.items())[-6:])
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
