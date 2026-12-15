#!/usr/bin/env python3
"""
Графік відключень для Вінниці (черга 4.2) через JSON від vn-progr.
Джерело: https://github.com/vn-progr/gpv-voe-vinnytsia
Залежності: pip install requests tzdata
Підтримує кілька чатів через кому в TG_CHAT.
"""
import json
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

# --- Налаштування -----------------------------------------------------------
JSON_URL = "https://raw.githubusercontent.com/vn-progr/gpv-voe-vinnytsia/main/data/Vinnytsiaoblenerho.json"
QUEUE = "GPV4.2"
STATE_FILE = Path(__file__).with_name("state.json")

TG_TOKEN = os.environ.get("TG_TOKEN", "")
TG_CHAT = os.environ.get("TG_CHAT", "")  # можна кілька ID через кому: "111,222,333"

TZ = ZoneInfo("Europe/Kyiv")
ALERT_WINDOW = 10  # хв: вікно попередження

# --- Завантаження JSON ------------------------------------------------------
def fetch_json(retries: int = 3):
    for attempt in range(1, retries + 1):
        try:
            r = requests.get(JSON_URL, timeout=30)
            if r.status_code != 200:
                print(f"[!] HTTP {r.status_code}", file=sys.stderr)
                return None
            return r.json()
        except Exception as e:
            print(f"[!] Спроба {attempt}/{retries}: {e}", file=sys.stderr)
            if attempt < retries:
                time.sleep(5 * attempt)
    return None

# --- Парсинг графіка --------------------------------------------------------
def parse_schedule(data: dict, timestamp: int):
    day_data = data.get("fact", {}).get("data", {}).get(str(timestamp), {})
    queue_data = day_data.get(QUEUE, {})
    
    if not queue_data:
        return None
    
    intervals = []
    current_start = None
    
    for hour in range(1, 25):
        hour_str = str(hour)
        status = queue_data.get(hour_str, "yes")
        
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

def get_timestamps(data: dict):
    today_ts = data.get("fact", {}).get("today")
    if today_ts is None:
        return None, None
    today = int(today_ts)
    tomorrow = today + 86400
    return today, tomorrow

# --- Telegram (підтримка кількох чатів) ------------------------------------
def send(text: str):
    if not TG_TOKEN or not TG_CHAT:
        print("[TG не налаштовано] " + text)
        return
    
    # Розділяємо chat_id через кому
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

# --- Логіка -----------------------------------------------------------------
def total_hours(intervals):
    total = 0
    for interval in intervals:
        start_str, end_str = interval.split("-")
        start_h, start_m = map(int, start_str.split(":"))
        end_h, end_m = map(int, end_str.split(":"))
        total += ((end_h * 60 + end_m) - (start_h * 60 + start_m)) / 60
    return total

def fmt_intervals(intervals):
    return "\n".join(f"• {i}" for i in intervals)

def to_dt(timestamp: int, hour: int, minute: int = 0):
    dt = datetime.fromtimestamp(timestamp, tz=TZ)
    if hour == 24:
        dt = dt + timedelta(days=1)
        hour = 0
    return dt.replace(hour=hour, minute=minute, second=0, microsecond=0)

def check_alerts(date_str: str, intervals, state, timestamp: int):
    if not intervals:
        return
    
    now = datetime.now(TZ)
    notified = state.setdefault("notified", [])
    
    for interval in intervals:
        start_str, end_str = interval.split("-")
        start_h, start_m = map(int, start_str.split(":"))
        end_h, end_m = map(int, end_str.split(":"))
        
        start_dt = to_dt(timestamp, start_h, start_m)
        end_dt = to_dt(timestamp, end_h, end_m)
        
        if end_dt <= start_dt:
            end_dt += timedelta(days=1)
        
        for kind, moment, emoji, verb in [
            ("start", start_dt, "⚡", "вимкнуть"),
            ("end", end_dt, "💡", "увімкнуть"),
        ]:
            delta = (moment - now).total_seconds() / 60
            key = f"{date_str}|{interval}|{kind}"
            
            if 0.5 < delta <= ALERT_WINDOW and key not in notified:
                msg = f"{emoji} Через ~{round(delta)} хв {verb} світло ({interval}, {date_str})"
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

    data = fetch_json()
    if data is None:
        print("[!] Не вдалось завантажити JSON", file=sys.stderr)
        return

    today_ts, tomorrow_ts = get_timestamps(data)
    if today_ts is None:
        print("[!] Немає даних про сьогодні", file=sys.stderr)
        return

    now = datetime.now(TZ)
    today_str = now.strftime("%d.%m.%y")
    tomorrow_str = (now + timedelta(days=1)).strftime("%d.%m.%y")

    # Сьогодні
    today_intervals = parse_schedule(data, today_ts)
    if today_intervals is not None:
        key = f"сьогодні:{today_str}"
        old = state.get(key)

        if old is None:
            msg = (
                f"Черга 4.2, сьогодні ({today_str}):\n"
                f"{fmt_intervals(today_intervals)}\n"
                f"Усього: {total_hours(today_intervals):g} год без світла"
            )
            send(msg)
        elif old != today_intervals:
            added = [i for i in today_intervals if i not in old]
            removed = [i for i in old if i not in today_intervals]
            lines = [f"Графік 4.2 змінився, сьогодні ({today_str})"]
            if added:
                lines.append("Додано:\n" + fmt_intervals(added))
            if removed:
                lines.append("Прибрано:\n" + fmt_intervals(removed))
            lines.append("Тепер:\n" + fmt_intervals(today_intervals))
            lines.append(f"Усього: {total_hours(today_intervals):g} год")
            send("\n".join(lines))

        state[key] = today_intervals
        check_alerts(today_str, today_intervals, state, today_ts)

    # Завтра
    if tomorrow_ts is not None:
        tomorrow_intervals = parse_schedule(data, tomorrow_ts)
        if tomorrow_intervals is not None:
            key = f"завтра:{tomorrow_str}"
            old = state.get(key)

            if old is None:
                msg = (
                    f"Черга 4.2, завтра ({tomorrow_str}):\n"
                    f"{fmt_intervals(tomorrow_intervals)}\n"
                    f"Усього: {total_hours(tomorrow_intervals):g} год без світла"
                )
                send(msg)
            elif old != tomorrow_intervals:
                added = [i for i in tomorrow_intervals if i not in old]
                removed = [i for i in old if i not in tomorrow_intervals]
                lines = [f"Графік 4.2 змінився, завтра ({tomorrow_str})"]
                if added:
                    lines.append("Додано:\n" + fmt_intervals(added))
                if removed:
                    lines.append("Прибрано:\n" + fmt_intervals(removed))
                lines.append("Тепер:\n" + fmt_intervals(tomorrow_intervals))
                lines.append(f"Усього: {total_hours(tomorrow_intervals):g} год")
                send("\n".join(lines))

            state[key] = tomorrow_intervals
            check_alerts(tomorrow_str, tomorrow_intervals, state, tomorrow_ts)

    # Зберігаємо стан
    day_keys = [k for k in state if ":" in k]
    for k in day_keys[:-6]:
        del state[k]
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    print("[✓] state.json оновлено")

if __name__ == "__main__":
    main()
