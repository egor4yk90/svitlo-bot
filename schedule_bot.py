#!/usr/bin/env python3
"""
Графік відключень для Вінниці (черга 4.2).
Джерела (пріоритет):
  1. Офіційний API disconnection.voe.com.ua/search.php (POST → JSON)
  2. wattlo.poltorak.family (агрегатор)
  3. vn-progr JSON (резерв)
Залежності: pip install requests tzdata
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
API_URL = "https://disconnection.voe.com.ua/search.php"
WATTLO_URL = "https://wattlo.poltorak.family/v1/regions/vinnytska-oblast.json"
VNPROGR_URL = "https://raw.githubusercontent.com/vn-progr/gpv-voe-vinnytsia/main/data/Vinnytsiaoblenerho.json"

QUEUE = "4.2"          # формат API/wattlo
VNPROGR_QUEUE = "GPV4.2"  # формат vn-progr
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

# --- Джерело 1: офіційний API -----------------------------------------------
API_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
    "Referer": "https://disconnection.voe.com.ua/",
    "X-Requested-With": "XMLHttpRequest",
    "Accept": "application/json, text/javascript, */*; q=0.01",
}

def fetch_official_api():
    """
    POST на search.php. Спробує кілька варіантів параметрів.
    Виводить у stderr повну структуру rows[] для діагностики.
    Повертає dict {"ДД.ММ.РР": ["HH:MM-HH:MM", ...]} або None.
    """
    variants = [
        {"listnum": QUEUE},
        {"queue": QUEUE},
        {"type": "queue", "queue": QUEUE},
        {"type": "address", "address": QUEUE},
        {"search": QUEUE},
        {"q": QUEUE},
        {"value": QUEUE},
    ]

    for params in variants:
        for send_as in ("data", "json"):
            try:
                kwargs = {"headers": API_HEADERS, "timeout": 30}
                kwargs[send_as] = params
                r = requests.post(API_URL, **kwargs)
                if r.status_code != 200:
                    continue
                try:
                    data = r.json()
                except ValueError:
                    print(f"[!] {params}/{send_as}: HTML (Cloudflare?)", file=sys.stderr)
                    continue
                if data.get("ok") and data.get("tables"):
                    table = data["tables"][0]
                    if table.get("listnum") != QUEUE:
                        continue
                    print(f"[✓] API спрацював: params={params} as={send_as}", file=sys.stderr)
                    # Діагностика структури
                    print(f"[diag] keys={list(table.keys())}", file=sys.stderr)
                    print(f"[diag] header={table.get('header')}", file=sys.stderr)
                    rows = table.get("rows", [])
                    print(f"[diag] rows count={len(rows)}", file=sys.stderr)
                    for i, row in enumerate(rows[:2]):
                        preview = json.dumps(row, ensure_ascii=False)[:900]
                        print(f"[diag] rows[{i}] type={type(row).__name__}: {preview}", file=sys.stderr)
                    return parse_official_api(data)
            except Exception as e:
                print(f"[!] {params}/{send_as}: {e}", file=sys.stderr)
                continue
    return None

def extract_cells(row):
    """Витягує масив з 24 значень з рядка (невідомої структури)."""
    if isinstance(row, list):
        # Можливо перший елемент — назва ("Сьогодні"), далі 24 значення
        if len(row) >= 25:
            return row[1:25]
        if len(row) >= 24:
            return row[:24]
        return row
    if isinstance(row, dict):
        for key in ("cells", "values", "data", "hours", "slots", "list", "row", "items"):
            v = row.get(key)
            if isinstance(v, list) and len(v) >= 24:
                return v[:24]
        # Якщо dict з ключами "0".."23"
        vals = [row.get(str(i)) or row.get(i) for i in range(24)]
        if any(v is not None for v in vals):
            return vals
    return None

def cell_is_off(val):
    """Чи означає значення 'світла немає' (заплановано або активно)."""
    if val is None:
        return False
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val >= 1
    if isinstance(val, str):
        v = val.lower().strip()
        if v in ("0", "", "yes", "on", "light", "світло", "є", "none", "null"):
            return False
        if v in ("1", "2", "no", "off", "planned", "active", "yellow", "blue",
                 "жовтий", "синій", "first", "second", "maybe"):
            return True
    if isinstance(val, dict):
        # Можливо {"status": "planned"} або {"color": "#f0ad4e"}
        st = str(val.get("status", "")).lower()
        col = str(val.get("color", "")).lower()
        if st in ("planned", "active", "off", "no", "1", "2"):
            return True
        if col and rgb_to_outage(col):
            return True
    return False

def rgb_to_outage(s: str) -> bool:
    m = re.search(r"#?([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})", s.lower())
    if not m:
        return False
    r, g, b = (int(x, 16) for x in m.groups())
    return r > 150 and (r - b) > 50

def parse_official_api(data):
    """Повертає dict {'ДД.ММ.РР': ['HH:MM-HH:MM', ...]} або None."""
    if not data or not data.get("tables"):
        return None
    table = data["tables"][0]
    rows = table.get("rows", [])
    if not rows:
        return None

    now = datetime.now(TZ)
    today_str = now.strftime("%d.%m.%y")
    tomorrow_str = (now + timedelta(days=1)).strftime("%d.%m.%y")

    result = {}
    for idx, row in enumerate(rows[:2]):
        date_str = today_str if idx == 0 else tomorrow_str
        cells = extract_cells(row)
        if not cells or len(cells) < 24:
            print(f"[!] rows[{idx}] не містить 24 значень", file=sys.stderr)
            continue
        intervals, cur = [], None
        for hour in range(24):
            off = cell_is_off(cells[hour])
            if off:
                if cur is None:
                    cur = hour
            else:
                if cur is not None:
                    intervals.append(f"{cur:02d}:00-{hour:02d}:00")
                    cur = None
        if cur is not None:
            intervals.append(f"{cur:02d}:00-24:00")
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
        short = date_iso[8:10] + "." + date_iso[5:7]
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
                intervals.append(f"{cur:02d}:00-{hour-1:02d}:00"); cur = None
        elif st == "no":
            if cur is None: cur = hour - 1
        elif st == "first":
            if cur is None: cur = hour - 1
            intervals.append(f"{cur:02d}:00-{hour-1:02d}:30"); cur = None
        elif st == "second":
            if cur is not None:
                intervals.append(f"{cur:02d}:00-{hour-1:02d}:00"); cur = None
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
        ah, am = map(int, a.split(":")); bh, bm = map(int, b.split(":"))
        t += ((bh*60+bm)-(ah*60+am))/60
    return t

def fmt_intervals(intervals):
    return "\n".join(f"• {i}" for i in intervals) if intervals else "без відключень"

def to_dt(timestamp, hour, minute=0):
    dt = datetime.fromtimestamp(timestamp, tz=TZ)
    if hour == 24:
        dt = dt + timedelta(days=1); hour = 0
    return dt.replace(hour=hour, minute=minute, second=0, microsecond=0)

def check_alerts(date_str, intervals, state, timestamp):
    if not intervals:
        return
    now = datetime.now(TZ)
    notified = state.setdefault("notified", [])
    for iv in intervals:
        a, b = iv.split("-")
        sh, sm = map(int, a.split(":")); eh, em = map(int, b.split(":"))
        s_dt = to_dt(timestamp, sh, sm); e_dt = to_dt(timestamp, eh, em)
        if e_dt <= s_dt: e_dt += timedelta(days=1)
        for kind, moment, emoji, verb in (("start", s_dt, "⚡", "вимкнуть"), ("end", e_dt, "💡", "увімкнуть")):
            delta = (moment - now).total_seconds()/60
            key = f"{date_str}|{iv}|{kind}"
            if 0.5 < delta <= ALERT_WINDOW and key not in notified:
                send(f"{emoji} Через ~{round(delta)} хв {verb} світло ({iv}, {date_str})")
                notified.append(key)
    today = now.strftime("%d.%m.%y"); yest = (now-timedelta(days=1)).strftime("%d.%m.%y")
    state["notified"] = [k for k in notified if k.split("|")[0] in (today, yest)]

# --- Злиття джерел ----------------------------------------------------------
def collect():
    now = datetime.now(TZ)
    today_str = now.strftime("%d.%m.%y")
    tomorrow_str = (now + timedelta(days=1)).strftime("%d.%m.%y")

    # 1) Офіційний API
    off = fetch_official_api()
    if off and (today_str in off or tomorrow_str in off):
        ti = off.get(today_str)
        to = off.get(tomorrow_str)
        if ti is not None or to is not None:
            print(f"[✓] Джерело: офіційний API", file=sys.stderr)
            return ti, to, "official"

    # 2) wattlo
    w = fetch_wattlo()
    if w and (today_str in w or tomorrow_str in w):
        print(f"[✓] Джерело: wattlo", file=sys.stderr)
        return w.get(today_str), w.get(tomorrow_str), "wattlo"

    # 3) vn-progr
    vp = fetch_vnprogr()
    if vp:
        ts = day_start_ts(today_str)
        ti = parse_vnprogr(vp, ts)
        to = parse_vnprogr(vp, ts + 86400)
        print(f"[✓] Джерело: vn-progr (резерв)", file=sys.stderr)
        return ti, to, "vnprogr"

    return None, None, None

# --- Основна логіка ---------------------------------------------------------
def process_day(label, date_str, new_intervals, state):
    key = f"{label}:{date_str}"
    old = state.get(key)
    if new_intervals is None:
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
        if added: lines.append("Додано:\n" + fmt_intervals(added))
        if removed: lines.append("Прибрано:\n" + fmt_intervals(removed))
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
    if src is None:
        print("[!] Жодне джерело не дало даних", file=sys.stderr)
        return

    cf, ct = f"завтра:{today_str}", f"сьогодні:{today_str}"
    if cf in state and ct not in state:
        state[ct] = state.pop(cf)
        print(f"[✓] Перенесено '{cf}' → '{ct}'")

    if ti is not None: process_day("сьогодні", today_str, ti, state)
    if to is not None: process_day("завтра", tomorrow_str, to, state)

    day_keys = [k for k in state if ":" in k]
    for k in day_keys[:-6]: del state[k]
    state["last_check"] = now.strftime("%Y-%m-%d %H:%M:%S")
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[✓] state.json оновлено ({state['last_check']}, джерело={src})")

if __name__ == "__main__":
    main()
