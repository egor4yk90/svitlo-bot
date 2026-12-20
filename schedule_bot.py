#!/usr/bin/env python3
"""
Графік відключень для Вінниці (черга 4.2).
Джерела (пріоритет для кожного дня окремо):
  1. chaichuk/UA-power-outages-monitor (агрегатор)
  2. wattlo.poltorak.family
  3. vn-progr JSON (резерв)
Залежності: pip install requests tzdata
"""
import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

# --- Налаштування -----------------------------------------------------------
CHAICHUK_URL = "https://raw.githubusercontent.com/chaichuk/UA-power-outages-monitor/main/artifacts/last-message.json"
WATTLO_URL = "https://wattlo.poltorak.family/v1/regions/vinnytska-oblast.json"
VNPROGR_URL = "https://raw.githubusercontent.com/vn-progr/gpv-voe-vinnytsia/main/data/Vinnytsiaoblenerho.json"

QUEUE = "4.2"
VNPROGR_QUEUE = "GPV4.2"
STATE_FILE = Path(__file__).with_name("state.json")

TG_TOKEN = os.environ.get("TG_TOKEN", "")
TG_CHAT = os.environ.get("TG_CHAT", "")

TZ = ZoneInfo("Europe/Kyiv")
ALERT_WINDOW = 10

# --- Утиліти ----------------------------------------------------------------
def day_start_ts(date_str: str) -> int:
    d, m, y = date_str.split(".")
    dt = datetime(int("20" + y), int(m), int(d), tzinfo=TZ)
    return int(dt.timestamp())

def merge_intervals(intervals):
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

# --- Джерело 1: chaichuk агрегатор ------------------------------------------
def fetch_chaichuk():
    """Повертає dict {'ДД.ММ.РР': ['HH:MM-HH:MM', ...]} або None."""
    try:
        r = requests.get(CHAICHUK_URL, timeout=30)
        if r.status_code != 200:
            return None
        data = r.json()
    except Exception as e:
        print(f"[!] chaichuk: {e}", file=sys.stderr)
        return None

    vinnytsia = None
    for region in data.get("regions", []):
        if "vinnyts" in region.get("cpu", "").lower() or "вінниц" in region.get("name_ua", "").lower():
            vinnytsia = region
            break

    if not vinnytsia:
        print("[!] Вінницька область не знайдена в chaichuk", file=sys.stderr)
        return None

    schedule = vinnytsia.get("schedule", {})
    queue_data = schedule.get(QUEUE, {})
    if not queue_data:
        return None

    result = {}
    for date_iso, slots in queue_data.items():
        y, m, d = date_iso.split("-")
        date_str = f"{d}.{m}.{y[2:]}"

        intervals = []
        cur = None
        for time_str in sorted(slots.keys()):
            h, mi = map(int, time_str.split(":"))
            slot_idx = h * 2 + (mi // 30)
            val = slots[time_str]

            if val == 2:
                if cur is None:
                    cur = slot_idx
            else:
                if cur is not None:
                    start_h = cur // 2
                    start_m = (cur % 2) * 30
                    end_h = slot_idx // 2
                    end_m = (slot_idx % 2) * 30
                    intervals.append(f"{start_h:02d}:{start_m:02d}-{end_h:02d}:{end_m:02d}")
                    cur = None

        if cur is not None:
            start_h = cur // 2
            start_m = (cur % 2) * 30
            intervals.append(f"{start_h:02d}:{start_m:02d}-24:00")

        result[date_str] = merge_intervals(intervals)

    return result

# --- Джерело 2: wattlo ------------------------------------------------------
def fetch_wattlo():
    try:
        r = requests.get(WATTLO_URL, timeout=30)
        if r.status_code != 200:
            return None
        data = r.json()
    except Exception as e:
        print(f"[!] wattlo: {e}", file=sys.stderr)
        return None
    out = {}
    for date_iso, queues in data.get("days", {}).items():
        bits = queues.get(QUEUE)
        if not bits:
            continue
        full_date = date_iso[8:10] + "." + date_iso[5:7] + "." + date_iso[2:4]
        intervals = []
        for i, ch in enumerate(bits):
            if ch == "1":
                sh = i // 2
                sm = (i % 2) * 30
                if sm == 0:
                    intervals.append(f"{sh:02d}:00-{sh+1:02d}:00")
                else:
                    intervals.append(f"{sh:02d}:30-{sh+1:02d}:00")
        out[full_date] = merge_intervals(intervals)
    return out

# --- Джерело 3: vn-progr ----------------------------------------------------
def fetch_vnprogr():
    try:
        r = requests.get(VNPROGR_URL, timeout=30)
        if r.status_code != 200:
            return None
        return r.json()
    except Exception:
        return None

def parse_vnprogr(data: dict, timestamp: int):
    day = data.get("fact", {}).get("data", {}).get(str(timestamp), {})
    q = day.get(VNPROGR_QUEUE, {})
    if not q:
        return None
    intervals, cur = [], None
    for hour in range(1, 25):
        st = q.get(str(hour), "yes")
        if st == "yes":
            if cur is not None:
                intervals.append(f"{cur:02d}:00-{hour-1:02d}:00")
                cur = None
        elif st == "no":
            if cur is None:
                cur = hour - 1
        elif st == "first":
            if cur is None:
                cur = hour - 1
            intervals.append(f"{cur:02d}:00-{hour-1:02d}:30")
            cur = None
        elif st == "second":
            if cur is not None:
                intervals.append(f"{cur:02d}:00-{hour-1:02d}:00")
                cur = None
            intervals.append(f"{hour-1:02d}:30-{hour:02d}:00")
    if cur is not None:
        intervals.append(f"{cur:02d}:00-24:00")
    return intervals

# --- Telegram ---------------------------------------------------------------
def send(text: str):
    if not TG_TOKEN or not TG_CHAT:
        print("[TG не налаштовано] " + text)
        return
    for chat_id in [c.strip() for c in TG_CHAT.split(",") if c.strip()]:
        try:
            requests.post(
                f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                data={"chat_id": chat_id, "text": text}, timeout=30,
            ).raise_for_status()
            print(f"[✓] Надіслано до {chat_id}")
        except Exception as e:
            print(f"[✗] Помилка для {chat_id}: {e}", file=sys.stderr)

# --- Форматування -----------------------------------------------------------
def total_hours(intervals):
    t = 0
    for iv in intervals:
        a, b = iv.split("-")
        ah, am = map(int, a.split(":"))
        bh, bm = map(int, b.split(":"))
        t += ((bh * 60 + bm) - (ah * 60 + am)) / 60
    return t

def fmt_intervals(intervals):
    return "\n".join(f"• {i}" for i in intervals) if intervals else "без відключень"

def to_dt(timestamp, hour, minute=0):
    dt = datetime.fromtimestamp(timestamp, tz=TZ)
    if hour == 24:
        dt = dt + timedelta(days=1)
        hour = 0
    return dt.replace(hour=hour, minute=minute, second=0, microsecond=0)

def check_alerts(date_str, intervals, state, timestamp):
    if not intervals:
        return
    now = datetime.now(TZ)
    notified = state.setdefault("notified", [])
    for iv in intervals:
        a, b = iv.split("-")
        sh, sm = map(int, a.split(":"))
        eh, em = map(int, b.split(":"))
        s_dt = to_dt(timestamp, sh, sm)
        e_dt = to_dt(timestamp, eh, em)
        if e_dt <= s_dt:
            e_dt += timedelta(days=1)
        for kind, moment, emoji, verb in (("start", s_dt, "⚡", "вимкнуть"), ("end", e_dt, "💡", "увімкнуть")):
            delta = (moment - now).total_seconds() / 60
            key = f"{date_str}|{iv}|{kind}"
            if 0.5 < delta <= ALERT_WINDOW and key not in notified:
                send(f"{emoji} Через ~{round(delta)} хв {verb} світло ({iv}, {date_str})")
                notified.append(key)
    today = now.strftime("%d.%m.%y")
    yest = (now - timedelta(days=1)).strftime("%d.%m.%y")
    state["notified"] = [k for k in notified if k.split("|")[0] in (today, yest)]

# --- НОВА ЛОГІКА: для кожного дня окремо шукає джерело ---------------------
def get_day_data(date_str, sources_cache):
    """
    Для конкретного дня шукає дані по черзі в джерелах.
    sources_cache — dict {'chaichuk': {...}, 'wattlo': {...}, 'vnprogr': {...}}
    Повертає (intervals, source_name) або (None, None).
    """
    for source_name, data in sources_cache.items():
        if data is None:
            continue
        if date_str in data:
            intervals = data[date_str]
            # Якщо список порожній — вважаємо "немає даних", пробуємо далі
            if intervals is not None:
                print(f"[✓] {date_str}: взято з {source_name} → {intervals}", file=sys.stderr)
                return intervals, source_name
            # Якщо intervals == None (як у vnprogr коли немає даних на день) — продовжуємо
    return None, None

def collect():
    now = datetime.now(TZ)
    today_str = now.strftime("%d.%m.%y")
    tomorrow_str = (now + timedelta(days=1)).strftime("%d.%m.%y")

    # Завантажуємо всі джерела ОДИН раз (кеш)
    sources_cache = {}

    print("[*] Завантажую chaichuk...", file=sys.stderr)
    sources_cache["chaichuk"] = fetch_chaichuk()
    if sources_cache["chaichuk"]:
        print(f"[diag] chaichuk дати: {list(sources_cache['chaichuk'].keys())}", file=sys.stderr)

    print("[*] Завантажую wattlo...", file=sys.stderr)
    sources_cache["wattlo"] = fetch_wattlo()
    if sources_cache["wattlo"]:
        print(f"[diag] wattlo дати: {list(sources_cache['wattlo'].keys())}", file=sys.stderr)

    print("[*] Завантажую vn-progr...", file=sys.stderr)
    vp = fetch_vnprogr()
    if vp:
        ts = day_start_ts(today_str)
        ti = parse_vnprogr(vp, ts)
        to = parse_vnprogr(vp, ts + 86400)
        sources_cache["vnprogr"] = {today_str: ti, tomorrow_str: to}
        print(f"[diag] vnprogr: сьогодні={ti}, завтра={to}", file=sys.stderr)
    else:
        sources_cache["vnprogr"] = None

    # Для кожного дня окремо шукаємо джерело
    today_intervals, today_src = get_day_data(today_str, sources_cache)
    tomorrow_intervals, tomorrow_src = get_day_data(tomorrow_str, sources_cache)

    # Визначаємо головне джерело (перше яке дало хоч щось)
    src = today_src or tomorrow_src or "none"
    print(f"[✓] Джерело: {src}", file=sys.stderr)

    return today_intervals, tomorrow_intervals, src

# --- Основна логіка ---------------------------------------------------------
def process_day(label, date_str, new_intervals, state):
    key = f"{label}:{date_str}"
    old = state.get(key)
    if new_intervals is None:
        print(f"[!] {label} ({date_str}): даних немає в жодному джерелі", file=sys.stderr)
        return
    if not new_intervals and old:
        print(f"[!] {label}: графік став порожнім — ігноруємо", file=sys.stderr)
        return
    if old is None:
        send(f"Черга 4.2, {label} ({date_str}):\n{fmt_intervals(new_intervals)}\nУсього: {total_hours(new_intervals):g} год без світла")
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
    check_alerts(date_str, new_intervals, state, day_start_ts(date_str))

def main():
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}

    now = datetime.now(TZ)
    today_str = now.strftime("%d.%m.%y")
    tomorrow_str = (now + timedelta(days=1)).strftime("%d.%m.%y")

    ti, to, src = collect()
    if src == "none":
        print("[!] Жодне джерело не дало даних", file=sys.stderr)
        return

    # Фікс опівночі
    cf, ct = f"завтра:{today_str}", f"сьогодні:{today_str}"
    if cf in state and ct not in state:
        state[ct] = state.pop(cf)
        print(f"[✓] Перенесено '{cf}' → '{ct}'")

    if ti is not None:
        process_day("сьогодні", today_str, ti, state)
    if to is not None:
        process_day("завтра", tomorrow_str, to, state)

    day_keys = [k for k in state if ":" in k]
    for k in day_keys[:-6]:
        del state[k]
    state["last_check"] = now.strftime("%Y-%m-%d %H:%M:%S")
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[✓] state.json оновлено ({state['last_check']}, джерело={src})")

if __name__ == "__main__":
    main()
