#!/usr/bin/env python3
"""
Графік відключень для Вінниці (черга 4.2).
Джерела (пріоритет для кожного дня окремо):
  1. kolybude.com HTML (дзеркало сайту, без затримки API)
  2. kolybude.com API (резерв)
  3. chaichuk / wattlo / vn-progr (фактичні, останній резерв)
Логіка: kolybude пріоритетний ТІЛЬКИ якщо непорожній АБО явно опублікований.
        Якщо kolybude порожній, а резерв має дані → беремо резерв.
        Якщо ВСІ порожні → офіційно без відключень.
Доповнення: у повідомленнях вказує час до наступного відключення
            і скільки годин без світла залишилось.
            Якщо залишок < 30 хв → "На сьогодні відключень більше не заплановано".
Залежності: pip install requests tzdata beautifulsoup4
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
KOLYBUDE_TOKEN_URL = "https://kolybude.com/api/partners/oauth2/token"
KOLYBUDE_SCHEDULE_URL = "https://kolybude.com/api/partners/v1/schedules/vinnytsia"
KOLYBUDE_HTML_URL = "https://kolybude.com/vinnytsia/cherha-4-2"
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
REMAINING_THRESHOLD = 0.25  # год; нижче — "більше не заплановано"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

MONTHS = {
    "січня": 1, "лютого": 2, "березня": 3, "квітня": 4, "травня": 5, "червня": 6,
    "липня": 7, "серпня": 8, "вересня": 9, "жовтня": 10, "листопада": 11, "грудня": 12,
}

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

def to_dt(timestamp, hour, minute=0):
    dt = datetime.fromtimestamp(timestamp, tz=TZ)
    if hour == 24:
        dt = dt + timedelta(days=1); hour = 0
    return dt.replace(hour=hour, minute=minute, second=0, microsecond=0)

# --- 🔑 Час до наступного відключення + залишок годин -----------------------
def next_outage_info(intervals, date_str):
    """
    Повертає (delta_min, remaining_hours) для майбутніх інтервалів.
    delta_min — хвилин до найближчого початку (або <=0 якщо зараз вимкнено).
    remaining_hours — сума майбутніх інтервалів від зараз до кінця дня.
    Повертає (None, 0.0) якщо майбутніх відключень немає.
    """
    now = datetime.now(TZ)
    ts = day_start_ts(date_str)
    fut = future_only(intervals, date_str)
    if not fut:
        return None, 0.0

    next_start = None
    remaining = 0.0
    for iv in fut:
        a, b = iv.split("-")
        ah, am = map(int, a.split(":")); bh, bm = map(int, b.split(":"))
        s_dt = to_dt(ts, ah, am)
        e_dt = to_dt(ts, bh, bm)
        if e_dt <= s_dt:
            e_dt += timedelta(days=1)
        if next_start is None or s_dt < next_start:
            next_start = s_dt
        start_eff = max(s_dt, now)
        if e_dt > start_eff:
            remaining += (e_dt - start_eff).total_seconds() / 3600

    delta_min = (next_start - now).total_seconds() / 60
    return delta_min, remaining

def fmt_delta(minutes):
    if minutes <= 0:
        return "зараз"
    minutes = int(round(minutes))
    if minutes < 60:
        return f"через ~{minutes} хв"
    h, m = divmod(minutes, 60)
    if m == 0:
        return f"через {h} год"
    return f"через {h} год {m} хв"

def fmt_remaining(remaining):
    """
    Форматує залишок годин.
    Якщо < REMAINING_THRESHOLD (0.5 год) → "більше не заплановано".
    Інакше → "X год" (або "X год Y хв").
    """
    if remaining <= 0:
        return "На сьогодні відключень більше не заплановано"
    if remaining < REMAINING_THRESHOLD:
        return "На сьогодні відключень більше не заплановано"
    # Покращений вивід: 2.5 → "2 год 30 хв"
    total_min = int(round(remaining * 60))
    h, m = divmod(total_min, 60)
    if m == 0:
        return f"Залишилось без світла: {h} год"
    return f"Залишилось без світла: {h} год {m} хв"

def outage_tail(intervals, date_str):
    """Рядки '⏭ ...' і '🔋 ...' для додавання в повідомлення."""
    delta_min, remaining = next_outage_info(intervals, date_str)
    if delta_min is None:
        return ["⏭ Наступних відключень немає"]
    lines = [f"⏭ Наступне відключення {fmt_delta(delta_min)}"]
    lines.append(f"🔋 {fmt_remaining(remaining)}")
    return lines

# --- Джерело 1a: kolybude HTML (дзеркало сайту) -----------------------------
def _extract_date(text: str):
    m = re.search(r"(\d{1,2})\s+([а-яіїєґ]+)\s+(\d{4})", text)
    if not m:
        return None
    day, mon, year = m.group(1), m.group(2).lower(), m.group(3)
    mm = MONTHS.get(mon)
    if not mm:
        return None
    return f"{int(day):02d}.{mm:02d}.{year[2:]}"

def _extract_intervals(text: str):
    pairs = re.findall(r"(\d{2}):(\d{2})\s*[–—-]\s*(\d{2}):(\d{2})", text)
    return [f"{a}:{b}-{c}:{d}" for a, b, c, d in pairs]

def fetch_kolybude_html():
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        print("[!] beautifulsoup4 не встановлено", file=sys.stderr)
        return None
    try:
        r = requests.get(KOLYBUDE_HTML_URL, headers={"User-Agent": UA}, timeout=30)
        if r.status_code != 200:
            print(f"[!] kolybude HTML → {r.status_code}", file=sys.stderr)
            return None
        soup = BeautifulSoup(r.text, "html.parser")
        txt = soup.get_text(" ", strip=True)
    except Exception as e:
        print(f"[!] kolybude HTML error: {e}", file=sys.stderr)
        return None

    i_today = txt.find("Графік на сьогодні")
    i_tomorrow = txt.find("Графік на завтра")
    if i_today == -1 and i_tomorrow == -1:
        print("[!] kolybude HTML: заголовків графіка не знайдено", file=sys.stderr)
        return None

    result = {}
    if i_today != -1:
        end = i_tomorrow if i_tomorrow != -1 else len(txt)
        block = txt[i_today:end]
        date_str = _extract_date(block)
        if date_str:
            result[date_str] = merge_intervals(_extract_intervals(block))
            result[date_str + "_published"] = True
            print(f"[diag] HTML сьогодні {date_str}: {result[date_str]}", file=sys.stderr)

    if i_tomorrow != -1:
        tail = txt[i_tomorrow:]
        end = len(tail)
        for marker in ["Дошка оголошень", "Світло по днях", "Статистика",
                       "Отримувати сповіщення", "Вінниця та Вінницька область"]:
            pos = tail.find(marker)
            if pos != -1:
                end = min(end, pos)
        block = tail[:end]
        date_str = _extract_date(block)
        if date_str:
            result[date_str] = merge_intervals(_extract_intervals(block))
            result[date_str + "_published"] = True
            print(f"[diag] HTML завтра {date_str}: {result[date_str]}", file=sys.stderr)

    return result if result else None

# --- Джерело 1b: kolybude API (резерв) --------------------------------------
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
                print(f"[!] kolybude token 429, чекаю {wait}s ({attempt}/{MAX_RETRIES})", file=sys.stderr)
                time.sleep(wait)
                continue
            if r.status_code != 200:
                print(f"[!] kolybude token → {r.status_code}: {r.text[:200]}", file=sys.stderr)
                return None
            return r.json().get("access_token")
        except Exception as e:
            print(f"[!] kolybude token error ({attempt}): {e}", file=sys.stderr)
            if attempt < MAX_RETRIES:
                time.sleep(10)
                continue
            return None
    return None

def fetch_kolybude_api():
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
                print(f"[!] kolybude schedules 429, чекаю {wait}s ({attempt}/{MAX_RETRIES})", file=sys.stderr)
                time.sleep(wait)
                continue
            if r.status_code != 200:
                print(f"[!] kolybude schedules → {r.status_code}: {r.text[:200]}", file=sys.stderr)
                return None
            data = r.json()
            break
        except Exception as e:
            print(f"[!] kolybude schedules error ({attempt}): {e}", file=sys.stderr)
            if attempt < MAX_RETRIES:
                time.sleep(10)
                continue
            return None
    if data is None:
        return None

    print(f"[diag] kolybude API published: {data.get('published')}", file=sys.stderr)
    schedules = data.get("schedules", {}).get(KOLYBUDE_QUEUE, {})
    if not schedules:
        return None
    result = {}
    today_iso = data.get("todayDate")
    tomorrow_iso = data.get("tomorrowDate")
    published = data.get("published", {})
    if today_iso:
        y, m, d = today_iso.split("-")
        ds = f"{d}.{m}.{y[2:]}"
        result[ds] = merge_intervals([f"{a}-{b}" for a, b in schedules.get("today", [])])
        result[ds + "_published"] = bool(published.get("today", False))
    if tomorrow_iso:
        y, m, d = tomorrow_iso.split("-")
        ds = f"{d}.{m}.{y[2:]}"
        result[ds] = merge_intervals([f"{a}-{b}" for a, b in schedules.get("tomorrow", [])])
        result[ds + "_published"] = bool(published.get("tomorrow", False))
    return result

def fetch_kolybude():
    html = fetch_kolybude_html()
    if html:
        print("[✓] kolybude: використано HTML (дзеркало сайту)", file=sys.stderr)
        return html
    print("[!] kolybude HTML не дав даних, пробую API...", file=sys.stderr)
    api = fetch_kolybude_api()
    if api:
        print("[✓] kolybude: використано API", file=sys.stderr)
    return api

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
        intervals, cur = [], None
        for time_str in sorted(slots.keys()):
            h, mi = map(int, time_str.split(":"))
            slot_idx = h * 2 + (mi // 30)
            if slots[time_str] == 2:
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
                sh, sm = i // 2, (i % 2) * 30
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
        t += ((bh * 60 + bm) - (ah * 60 + am)) / 60
    return t

def fmt_intervals(intervals):
    return "\n".join(f"• {i}" for i in intervals) if intervals else "без відключень"

def check_alerts(date_str, intervals, state, timestamp):
    if not intervals:
        return
    now = datetime.now(TZ)
    notified = state.setdefault("notified", [])
    _, remaining = next_outage_info(intervals, date_str)
    for iv in intervals:
        a, b = iv.split("-")
        sh, sm = map(int, a.split(":")); eh, em = map(int, b.split(":"))
        s_dt = to_dt(timestamp, sh, sm); e_dt = to_dt(timestamp, eh, em)
        if e_dt <= s_dt:
            e_dt += timedelta(days=1)
        for kind, moment, emoji, verb in (("start", s_dt, "⚡", "вимкнуть"), ("end", e_dt, "💡", "увімкнуть")):
            delta = (moment - now).total_seconds() / 60
            key = f"{date_str}|{iv}|{kind}"
            if 0.5 < delta <= ALERT_WINDOW and key not in notified:
                msg = f"{emoji} Через ~{round(delta)} хв {verb} світло ({iv}, {date_str})"
                msg += f"\n🔋 {fmt_remaining(remaining)}"
                send(msg)
                notified.append(key)
    today = now.strftime("%d.%m.%y"); yest = (now - timedelta(days=1)).strftime("%d.%m.%y")
    state["notified"] = [k for k in notified if k.split("|")[0] in (today, yest)]

# --- 🔑 Хрест-перевірка джерел ----------------------------------------------
def get_day_data(date_str, sources_cache):
    kb = sources_cache.get("kolybude")
    kb_has = kb is not None and date_str in kb
    kb_intervals = kb.get(date_str) if kb_has else None
    kb_published = bool(kb.get(date_str + "_published", False)) if kb_has else False

    if kb_intervals:
        print(f"[✓] {date_str}: kolybude (непорожній) → {kb_intervals}", file=sys.stderr)
        return kb_intervals, "kolybude"

    for name in ["chaichuk", "wattlo", "vnprogr"]:
        d = sources_cache.get(name)
        if d and date_str in d and d[date_str]:
            reason = "застарів/не опублікував" if kb_has else "недоступний"
            print(f"[!] {date_str}: kolybude=[]/None але {name} має дані → беремо {name} (kolybude {reason}!)", file=sys.stderr)
            return d[date_str], name

    if kb_published:
        print(f"[✓] {date_str}: kolybude=[] (опубліковано), резервні порожні → без відключень", file=sys.stderr)
        return [], "kolybude"

    print(f"[!] {date_str}: жодне джерело не має даних", file=sys.stderr)
    return None, None

def collect():
    now = datetime.now(TZ)
    today_str = now.strftime("%d.%m.%y")
    tomorrow_str = (now + timedelta(days=1)).strftime("%d.%m.%y")

    sources_cache = {}

    print("[*] Завантажую kolybude (HTML → API)...", file=sys.stderr)
    sources_cache["kolybude"] = fetch_kolybude()

    print("[*] Завантажую chaichuk (фактичний)...", file=sys.stderr)
    sources_cache["chaichuk"] = fetch_chaichuk()

    print("[*] Завантажую wattlo (фактичний)...", file=sys.stderr)
    sources_cache["wattlo"] = fetch_wattlo()

    print("[*] Завантажую vn-progr (фактичний)...", file=sys.stderr)
    vp = fetch_vnprogr()
    if vp:
        ts = day_start_ts(today_str)
        sources_cache["vnprogr"] = {today_str: parse_vnprogr(vp, ts),
                                     tomorrow_str: parse_vnprogr(vp, ts + 86400)}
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
        print(f"[!] {label} ({date_str}): даних немає — не чіпаю state", file=sys.stderr)
        return

    old_f = future_only(old, date_str) if old else None
    new_f = future_only(new_intervals, date_str)

    if not old:
        if new_intervals:
            msg = (f"Черга 4.2, {label} ({date_str}):\n"
                   f"{fmt_intervals(new_intervals)}\n"
                   f"Усього: {total_hours(new_intervals):g} год без світла")
            msg += "\n" + "\n".join(outage_tail(new_intervals, date_str))
            send(msg)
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
        lines += outage_tail(new_intervals, date_str)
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
        print("[!] Жодне джерело не дало даних — state.json НЕ оновлюю", file=sys.stderr)
        return

    cf, ct = f"завтра:{today_str}", f"сьогодні:{today_str}"
    if cf in state and ct not in state and state[cf]:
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
