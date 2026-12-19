#!/usr/bin/env python3
"""
Графік відключень для Вінниці (черга 4.2).
Два джерела:
  1. JSON vn-progr (швидке, основне)
  2. disconnection.voe.com.ua через Playwright (резервне, офіційне)
Залежності: pip install requests tzdata playwright beautifulsoup4
Після встановлення: playwright install chromium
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

# --- Налаштування -----------------------------------------------------------
JSON_URL = "https://raw.githubusercontent.com/vn-progr/gpv-voe-vinnytsia/main/data/Vinnytsiaoblenerho.json"
OFFICIAL_URL = "https://disconnection.voe.com.ua/"
QUEUE = "GPV4.2"
STATE_FILE = Path(__file__).with_name("state.json")

TG_TOKEN = os.environ.get("TG_TOKEN", "")
TG_CHAT = os.environ.get("TG_CHAT", "")  # кілька ID через кому: "111,222,333"

TZ = ZoneInfo("Europe/Kyiv")
ALERT_WINDOW = 10  # хв до події

# --- Утиліти ----------------------------------------------------------------
def day_start_ts(date_str: str) -> int:
    """
    date_str у форматі "ДД.ММ.РР" → unix timestamp 00:00 цього дня в Києві.
    """
    d, m, y = date_str.split(".")
    dt = datetime(int("20" + y), int(m), int(d), tzinfo=TZ)
    return int(dt.timestamp())

def normalize_date(s: str) -> str:
    """
    "Сб 19.12" / "19.12.26" / "19.12" → "19.12"
    """
    m = re.search(r"(\d{1,2})\.(\d{1,2})", s)
    if not m:
        return ""
    return f"{int(m.group(1)):02d}.{int(m.group(2)):02d}"

def merge_intervals(intervals):
    """
    ['10:00-11:00', '11:00-12:00'] → ['10:00-12:00']
    """
    if not intervals:
        return []
    parsed = []
    for iv in intervals:
        a, b = iv.split("-")
        ah, am = map(int, a.split(":"))
        bh, bm = map(int, b.split(":"))
        parsed.append((ah * 60 + am, bh * 60 + bm))
    parsed.sort()
    merged = [parsed[0]]
    for s, e in parsed[1:]:
        ls, le = merged[-1]
        if s <= le:
            merged[-1] = (ls, max(le, e))
        else:
            merged.append((s, e))
    return [f"{s//60:02d}:{s%60:02d}-{e//60:02d}:{e%60:02d}" for s, e in merged]

# --- Джерело 1: JSON vn-progr -----------------------------------------------
def fetch_json(retries: int = 3):
    for attempt in range(1, retries + 1):
        try:
            r = requests.get(JSON_URL, timeout=30)
            if r.status_code != 200:
                print(f"[!] JSON HTTP {r.status_code}", file=sys.stderr)
                return None
            return r.json()
        except Exception as e:
            print(f"[!] JSON спроба {attempt}/{retries}: {e}", file=sys.stderr)
            if attempt < retries:
                time.sleep(5 * attempt)
    return None

def parse_json_schedule(data: dict, timestamp: int):
    day_data = data.get("fact", {}).get("data", {}).get(str(timestamp), {})
    queue_data = day_data.get(QUEUE, {})
    if not queue_data:
        return None

    intervals = []
    current_start = None
    for hour in range(1, 25):
        status = queue_data.get(str(hour), "yes")
        if status == "yes":
            if current_start is not None:
                intervals.append(f"{current_start:02d}:00-{hour-1:02d}:00")
                current_start = None
        elif status == "no":
            if current_start is None:
                current_start = hour - 1
        elif status == "first":
            if current_start is None:
                current_start = hour - 1
            intervals.append(f"{current_start:02d}:00-{hour-1:02d}:30")
            current_start = None
        elif status == "second":
            if current_start is not None:
                intervals.append(f"{current_start:02d}:00-{hour-1:02d}:00")
                current_start = None
            intervals.append(f"{hour-1:02d}:30-{hour:02d}:00")
    if current_start is not None:
        intervals.append(f"{current_start:02d}:00-24:00")
    return intervals

def get_json_timestamps(data: dict):
    today_ts = data.get("fact", {}).get("today")
    if today_ts is None:
        return None, None
    today = int(today_ts)
    return today, today + 86400

# --- Джерело 2: офіційний сайт через Playwright -----------------------------
def fetch_official_schedule():
    """
    Повертає dict: {"19.12": ["22:00-24:00", ...], "20.12": [...]}
    або None якщо не вдалось.
    """
    try:
        from playwright.sync_api import sync_playwright
        from bs4 import BeautifulSoup
    except ImportError:
        print("[!] Playwright не встановлено", file=sys.stderr)
        return None

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto(OFFICIAL_URL, wait_until="domcontentloaded", timeout=45000)
            # Чекаємо появи таблиці (SPA рендерить асинхронно)
            page.wait_for_selector("table", timeout=20000)
            # Додаткова пауза для домальовування стилів
            page.wait_for_timeout(2000)
            html = page.content()
            browser.close()
    except Exception as e:
        print(f"[!] Playwright не завантажив сторінку: {e}", file=sys.stderr)
        return None

    soup = BeautifulSoup(html, "html.parser")
    table = soup.find("table")
    if not table:
        print("[!] Таблиці не знайдено", file=sys.stderr)
        return None

    # 1) Заголовки колонок → дати
    headers = table.find_all("th")
    if len(headers) < 2:
        print("[!] Мало колонок у таблиці", file=sys.stderr)
        return None
    dates = [normalize_date(h.get_text(strip=True)) for h in headers[1:]]
    dates = [d for d in dates if d]
    if not dates:
        return None

    # 2) Рядки з часовими слотами
    body = table.find("tbody") or table
    rows = body.find_all("tr")
    result = {d: [] for d in dates}

    for row in rows:
        cells = row.find_all("td")
        if len(cells) < 2:
            continue
        slot_text = cells[0].get_text(strip=True)
        m = re.match(r"(\d{1,2})\s*[-–]\s*(\d{1,2})", slot_text)
        if not m:
            continue
        sh, eh = int(m.group(1)), int(m.group(2))
        interval = f"{sh:02d}:00-{eh:02d}:00"

        for i, cell in enumerate(cells[1:]):
            if i >= len(dates):
                break
            if cell_is_outage(cell):
                result[dates[i]].append(interval)

    for d in result:
        result[d] = merge_intervals(result[d])
    return result

def cell_is_outage(cell) -> bool:
    """
    Перевіряє чи клітинка позначена як відключення.
    Орієнтири з сайту: жовтий/помаранчевий = заплановано,
    червоний = застосовано. Білий/сірий = світло є.
    """
    style = (cell.get("style") or "").lower()
    classes = " ".join(cell.get("class", [])).lower()
    dataset = " ".join(f"{k}-{v}" for k, v in cell.attrs.items() if k.startswith("data-")).lower()
    blob = style + " " + classes + " " + dataset

    # Явні маркери стану
    if any(k in blob for k in ("planned", "applied", "outage", "off", "yellow", "orange", "red")):
        return True
    if any(k in blob for k in ("on", "available", "white", "light")):
        return False

    # Кольори
    color = ""
    m = re.search(r"background(?:-color)?\s*:\s*([^;]+)", style)
    if m:
        color = m.group(1).strip().lower()

    # Жовтий/помаранчевий/червоний
    if re.search(r"#f[0-9a-f]{2}[0-4][0-9a-f]{2}", color):  # жовті тони
        return True
    if re.search(r"rgb\(\s*(2[0-5]\d|1[6-9]\d)\s*,\s*(1[0-9]\d|2[0-5]\d)\s*,\s*([0-9]|[0-9]\d|1[0-2]\d)\s*\)", color):
        return True
    if "orange" in color or "red" in color or "yellow" in color:
        return True
    return False

# --- Telegram ---------------------------------------------------------------
def send(text: str):
    if not TG_TOKEN or not TG_CHAT:
        print("[TG не налаштовано] " + text)
        return
    chat_ids = [c.strip() for c in TG_CHAT.split(",") if c.strip()]
    for chat_id in chat_ids:
        try:
            requests.post(
                f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                data={"chat_id": chat_id, "text": text},
                timeout=30,
            ).raise_for_status()
            print(f"[✓] Надіслано до {chat_id}")
        except Exception as e:
            print(f"[✗] Помилка для {chat_id}: {e}", file=sys.stderr)

# --- Форматування -----------------------------------------------------------
def total_hours(intervals):
    total = 0
    for iv in intervals:
        a, b = iv.split("-")
        ah, am = map(int, a.split(":"))
        bh, bm = map(int, b.split(":"))
        total += ((bh * 60 + bm) - (ah * 60 + am)) / 60
    return total

def fmt_intervals(intervals):
    if not intervals:
        return "без відключень"
    return "\n".join(f"• {i}" for i in intervals)

def to_dt(timestamp: int, hour: int, minute: int = 0):
    dt = datetime.fromtimestamp(timestamp, tz=TZ)
    if hour == 24:
        dt = dt + timedelta(days=1)
        hour = 0
    return dt.replace(hour=hour, minute=minute, second=0, microsecond=0)

# --- Попередження -----------------------------------------------------------
def check_alerts(date_str: str, intervals, state, timestamp: int):
    if not intervals:
        return
    now = datetime.now(TZ)
    notified = state.setdefault("notified", [])
    for iv in intervals:
        a, b = iv.split("-")
        sh, sm = map(int, a.split(":"))
        eh, em = map(int, b.split(":"))
        start_dt = to_dt(timestamp, sh, sm)
        end_dt = to_dt(timestamp, eh, em)
        if end_dt <= start_dt:
            end_dt += timedelta(days=1)
        for kind, moment, emoji, verb in (
            ("start", start_dt, "⚡", "вимкнуть"),
            ("end",   end_dt,   "💡", "увімкнуть"),
        ):
            delta = (moment - now).total_seconds() / 60
            key = f"{date_str}|{iv}|{kind}"
            if 0.5 < delta <= ALERT_WINDOW and key not in notified:
                send(f"{emoji} Через ~{round(delta)} хв {verb} світло ({iv}, {date_str})")
                notified.append(key)
    today = now.strftime("%d.%m.%y")
    yesterday = (now - timedelta(days=1)).strftime("%d.%m.%y")
    state["notified"] = [k for k in notified if k.split("|")[0] in (today, yesterday)]

# --- Основна логіка ---------------------------------------------------------
def process_day(label: str, date_str: str, new_intervals, state):
    """
    Обробляє один день. Повертає True якщо state оновлено.
    Захист від спаму: якщо new порожній, а old непорожній — ігноруємо.
    """
    key = f"{label}:{date_str}"
    old = state.get(key)

    # Захист від нестабільного джерела:
    # раптовий перехід "непорожній → порожній" = збій, не повідомляємо
    if new_intervals is None:
        print(f"[!] {label} {date_str}: немає даних", file=sys.stderr)
        return False
    if not new_intervals and old:
        print(f"[!] {label} {date_str}: графік став порожнім — ігноруємо (можливо збій джерела)", file=sys.stderr)
        return False

    if old is None:
        msg = (
            f"Черга 4.2, {label} ({date_str}):\n"
            f"{fmt_intervals(new_intervals)}\n"
            f"Усього: {total_hours(new_intervals):g} год без світла"
        )
        send(msg)
    elif old != new_intervals:
        added = [i for i in new_intervals if i not in old]
        removed = [i for i in old if i not in new_intervals]
        lines = [f"Графік 4.2 змінився, {label} ({date_str})"]
        if added:
            lines.append("Додано:\n" + fmt_intervals(added))
        if removed:
            lines.append("Прибрано:\n" + fmt_intervals(removed))
        lines.append("Тепер:\n" + fmt_intervals(new_intervals))
        lines.append(f"Усього: {total_hours(new_intervals):g} год")
        send("\n".join(lines))

    state[key] = new_intervals
    ts = day_start_ts(date_str)
    check_alerts(date_str, new_intervals, state, ts)
    return True

def main():
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}

    now = datetime.now(TZ)
    today_str = now.strftime("%d.%m.%y")
    tomorrow_str = (now + timedelta(days=1)).strftime("%d.%m.%y")
    today_short = today_str[:5]   # "19.12"
    tomorrow_short = tomorrow_str[:5]

    # --- Крок 1: JSON vn-progr ---
    json_today = None
    json_tomorrow = None
    data = fetch_json()
    if data:
        today_ts, tomorrow_ts = get_json_timestamps(data)
        if today_ts is not None:
            json_today = parse_json_schedule(data, today_ts)
            json_tomorrow = parse_json_schedule(data, tomorrow_ts) if tomorrow_ts else None

    # --- Крок 2: офіційний сайт (якщо JSON не дав даних) ---
    site = None
    need_site = (not json_today) or (not json_tomorrow)
    if need_site:
        print("[*] JSON неповний, звертаюсь до офіційного сайту...", file=sys.stderr)
        site = fetch_official_schedule()

    # --- Крок 3: злиття джерел (JSON приоритетний, сайт — резерв) ---
    today_intervals = json_today if json_today else (site.get(today_short) if site else None)
    tomorrow_intervals = json_tomorrow if json_tomorrow else (site.get(tomorrow_short) if site else None)

    # Якщо обидва джерела мовчать — виходимо без змін
    if today_intervals is None and tomorrow_intervals is None:
        print("[!] Жодне джерело не дало даних", file=sys.stderr)
        return

    # --- Фікс опівночі: carry "завтра" → "сьогодні" ---
    carry_from = f"завтра:{today_str}"
    carry_to = f"сьогодні:{today_str}"
    if carry_from in state and carry_to not in state:
        state[carry_to] = state.pop(carry_from)
        print(f"[✓] Перенесено '{carry_from}' → '{carry_to}'")

    # --- Обробка ---
    if today_intervals is not None:
        process_day("сьогодні", today_str, today_intervals, state)
    if tomorrow_intervals is not None:
        process_day("завтра", tomorrow_str, tomorrow_intervals, state)

    # --- Збереження ---
    day_keys = [k for k in state if ":" in k]
    for k in day_keys[:-6]:
        del state[k]
    state["last_check"] = now.strftime("%Y-%m-%d %H:%M:%S")
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[✓] state.json оновлено (перевірка о {state['last_check']})")

if __name__ == "__main__":
    main()
