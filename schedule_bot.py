#!/usr/bin/env python3
"""
Графік відключень для Вінниці (черга 4.2).
Джерела (пріоритет для кожного дня окремо):
  1. kolybude.com API (запланований) — порожній НЕ є істиною
  2. chaichuk / wattlo / vn-progr (фактичні) — резерв
Логіка: kolybude пріоритетний ТІЛЬКИ якщо непорожній.
        Якщо kolybude=[] а резерв має дані → беремо резерв (kolybude застарів).
        Якщо ВСІ порожні → офіційно без відключень.
Retry при 429 (rate limit).
Залежності: pip install requests tzdata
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
KOLYBUDE_TOKEN_URL = "https://kolybude.com/api/partners/oauth2/token"
KOLYBUDE_SCHEDULE_URL = "https://kolybude.com/api/partners/v1/schedules/vinnytsia"
KOLYBUDE_QUEUE = "4.2"

CHAICHUK_URL = "https://raw.githubusercontent.com/chaichuk/UA-power-outages-monitor/main/artifacts/last-message.json"
WATTLO_URL = "https://wattlo.poltorak.family/v1/regions/vinnytska-oblast.json"
VNPROGR_URL = "https://raw.githubusercontent.com/vn-progr/gpv-voe-vinnytsia/main/data/Vinnytsiaoblenerho.json"

QUEUE = "4.2"
VNPROGR_QUEUE = "GPV4.2"
STATE_FILE = Path(__file__).with_name("state.json")

TG_TOKEN = os.environ.get("TG_TOKEN", "")
TG_CHAT = os.environ.get("TG_CHAT", "")
KOLYBUDE_CLIENT_ID = os.environ.get("KOLYBUDE_CLIENT_ID", "")
KOLYBUDE_CLIENT_SECRET = os.environ.get("KOLYBUDE_CLIENT_SECRET", "")

TZ = ZoneInfo("Europe/Kyiv")
ALERT_WINDOW = 10
MAX_RETRIES = 3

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

def future_only(intervals, date_str):
    if not intervals:
        return []
    now = datetime.now(TZ)
    ts = day_start_ts(date_str)
    out = []
    for iv in intervals:
        end_h, end_m = map(int, iv.split("-")[1].split(":"))
        end_dt = datetime.fromtimestamp(ts, tz=TZ)
        if end_h == 24:
            end_dt = end_dt + timedelta(days=1)
        else:
            end_dt = end_dt.replace(hour=end_h, minute=end_m, second=0, microsecond=0)
        if end_dt > now:
            out.append(iv)
    return out

# --- Джерело 1: kolybude API (з retry при 429) ------------------------------
def get_kolybude_token():
    if not KOLYBUDE_CLIENT_ID or not KOLYBUDE_CLIENT_SECRET:
        print("[!] KOLYBUDE_CLIENT_ID/SECRET не задано", file=sys.stderr)
        return None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            r = requests.post(
                KOLYBUDE_TOKEN_URL,
                auth=(KOLYBUDE_CLIENT_ID, KOLYBUDE_CLIENT_SECRET),
                data={"grant_type": "client_credentials"},
                timeout=30,
            )
            if r.status_code == 429:
                wait = 20 * attempt
                print(f"[!] kolybude token 429 (rate limit), чекаю {wait}s (спроба {attempt}/{MAX_RETRIES})", file=sys.stderr)
                time.sleep(wait)
                continue
            if r.status_code != 200:
                print(f"[!] kolybude token → {r.status_code}: {r.text[:200]}", file=sys.stderr)
                return None
            return r.json().get("access_token")
        except Exception as e:
            print(f"[!] kolybude token error (спроба {attempt}): {e}", file=sys.stderr)
            if attempt < MAX_RETRIES:
                time.sleep(10)
                continue
            return None
    return None

def fetch_kolybude():
    token = get_kolybude_token()
    if not token:
        return None

    data = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            r = requests.get(
                f"{KOLYBUDE_SCHEDULE_URL}?queue={KOLYBUDE_QUEUE}",
                headers={"Authorization": f"Bearer {token}"},
                timeout=30,
            )
            if r.status_code == 429:
                wait = 20 * attempt
                print(f"[!] kolybude schedules 429, чекаю {wait}s (спроба {attempt}/{MAX_RETRIES})", file=sys.stderr)
                time.sleep(wait)
                continue
            if r.status_code != 200:
                print(f"[!] kolybude schedules → {r.status_code}: {r.text[:200]}", file=sys.stderr)
                return None
            data = r.json()
            break
        except Exception as e:
            print(f"[!] kolybude schedules error (спроба {attempt}): {e}", file=sys.stderr)
            if attempt < MAX_RETRIES:
                time.sleep(10)
                continue
            return None

    if data is None:
        return None

    print(f"[diag] kolybude published: {data.get('published')}", file=sys.stderr)
    print(f"[diag] kolybude RAW: {json.dumps(data.get('schedules', {}), ensure_ascii=False)[:600]}", file=sys.stderr)

    schedules = data.get("schedules", {}).get(KOLYBUDE_QUEUE, {})
    if not schedules:
        return None

    result = {}
    today_iso = data.get("todayDate")
    tomorrow_iso = data.get("tomorrowDate")
    published = data.get("published", {})

    if today_iso:
        y, m, d = today_iso.split("-")
        date_str = f"{d}.{m}.{y[2:]}"
        pairs = schedules.get("today", [])
        result[date_str] = merge_intervals([f"{a}-{b}" for a, b in pairs])
        result[date_str + "_published"] = bool(published.get("today", False))

    if tomorrow_iso:
        y, m, d = tomorrow_iso.split("-")
        date_str = f"{d}.{m}.{y[2:]}"
        pairs = schedules.get("tomorrow", [])
        result[date_str] = merge_intervals([f"{a}-{b}" for a, b in pairs])
        result[date_str + "_published"] = bool(published.get("tomorrow", False))

    return result

# --- Джерело 2: chaichuk ----------------------------------------------------
def fetch_chaichuk():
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
        if "vinnyts" in region.get("cpu", "").lower():
            vinnytsia = region
            break
    if not vinnytsia:
        return None
    queue_data = vinnytsia.get("schedule", {}).get(QUEUE, {})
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
                    intervals.append(f"{cur//2:02d}:{(cur%2)*30:02d}-{slot_idx//2:02d}:{(slot_idx%2)*30:02d}")
                    cur = None
        if cur is not None:
            intervals.append(f"{cur//2:02d}:{(cur%2)*30:02d}-24:00")
        result[date_str] = merge_intervals(intervals)
    return result

# --- Джерело 3: wattlo ------------------------------------------------------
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
                intervals.append(f"{sh:02d}:{sm:02d}-{sh+1:02d}:00")
        out[full_date] = merge_intervals(intervals)
    return out

# --- Джерело 4: vn-progr ----------------------------------------------------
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

# --- 🔑 Хрест-перевірка джерел ----------------------------------------------
def get_day_data(date_str, sources_cache):
    kb = sources_cache.get("kolybude")
    kb_has = kb is not None and date_str in kb
    kb_intervals = kb.get(date_str) if kb_has else None
    kb_published = bool(kb.get(date_str + "_published", False)) if kb_has else False

    # 1. kolybude непорожній → довіряємо
    if kb_intervals:
        print(f"[✓] {date_str}: kolybude (непорожній) → {kb_intervals}", file=sys.stderr)
        return kb_intervals, "kolybude"

    # 2. kolybude порожній/недоступний → резервне з даними
    for name in ["chaichuk", "wattlo", "vnprogr"]:
        d = sources_cache.get(name)
        if d and date_str in d and d[date_str]:
            reason = "застарів" if kb_has else "недоступний (429/помилка)"
            print(f"[!] {date_str}: kolybude=[]/None але {name} має дані → беремо {name} (kolybude {reason}!)", file=sys.stderr)
            return d[date_str], name

    # 3. kolybude опублікований і порожній, резервні порожні → без відключень
    if kb_published:
        print(f"[✓] {date_str}: kolybude=[] (опубліковано), резервні порожні → без відключень", file=sys.stderr)
        return [], "kolybude"

    # 4. нічого немає
    print(f"[!] {date_str}: жодне джерело не має даних", file=sys.stderr)
    return None, None

def collect():
    now = datetime.now(TZ)
    today_str = now.strftime("%d.%m.%y")
    tomorrow_str = (now + timedelta(days=1)).strftime("%d.%m.%y")

    sources_cache = {}

    print("[*] Завантажую kolybude (запланований)...", file=sys.stderr)
    sources_cache["kolybude"] = fetch_kolybude()

    print("[*] Завантажую chaichuk (фактичний)...", file=sys.stderr)
    sources_cache["chaichuk"] = fetch_chaichuk()

    print("[*] Завантажую wattlo (фактичний)...", file=sys.stderr)
    sources_cache["wattlo"] = fetch_wattlo()

    print("[*] Завантажую vn-progr (фактичний)...", file=sys.stderr)
    vp = fetch_vnprogr()
    if vp:
        ts = day_start_ts(today_str)
        ti = parse_vnprogr(vp, ts)
        to = parse_vnprogr(vp, ts + 86400)
        sources_cache["vnprogr"] = {today_str: ti, tomorrow_str: to}
    else:
        sources_cache["vnprogr"] = None

    today_intervals, today_src = get_day_data(today_str, sources_cache)
    tomorrow_intervals, tomorrow_src = get_day_data(tomorrow_str, sources_cache)

    src = today_src or tomorrow_src or "none"
    print(f"[✓] Підсумок: сьогодні={today_src}, завтра={tomorrow_src}", file=sys.stderr)

    return today_intervals, tomorrow_intervals, src

# --- Основна логіка ---------------------------------------------------------
def process_day(label, date_str, new_intervals, state, source):
    key = f"{label}:{date_str}"
    old = state.get(key)
    if new_intervals is None:
        print(f"[!] {label} ({date_str}): даних немає в жодному джерелі", file=sys.stderr)
        return

    old_f = future_only(old, date_str) if old else None
    new_f = future_only(new_intervals, date_str)

    if old is None:
        if new_intervals:
            send(f"Черга 4.2, {label} ({date_str}):\n{fmt_intervals(new_intervals)}\nУсього: {total_hours(new_intervals):g} год без світла")
    elif set(old_f or []) != set(new_f):
        added = [i for i in new_f if i not in (old_f or [])]
        removed = [i for i in (old_f or []) if i not in new_f]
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
        print("[!] Жодне джерело не дало даних — state.json НЕ оновлюю (чекаю наступного cron)", file=sys.stderr)
        return

    cf, ct = f"завтра:{today_str}", f"сьогодні:{today_str}"
    if cf in state and ct not in state:
        state[ct] = state.pop(cf)
        print(f"[✓] Перенесено '{cf}' → '{ct}'")

    if ti is not None:
        process_day("сьогодні", today_str, ti, state, src)
    if to is not None:
        process_day("завтра", tomorrow_str, to, state, src)

    day_keys = [k for k in state if ":" in k]
    for k in day_keys[:-6]:
        del state[k]
    state["last_check"] = now.strftime("%Y-%m-%d %H:%M:%S")
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[✓] state.json оновлено ({state['last_check']}, джерело={src})")

if __name__ == "__main__":
    main()
