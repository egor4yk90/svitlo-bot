#!/usr/bin/env python3
"""
Графік відключень для Вінниці.
Один бот, два чати, два API ключі kolybude:
  - 4.2 (дім)    -> TG_CHAT      + KOLYBUDE_CLIENT_ID / SECRET
  - 3.2 (робота) -> TG_CHAT_WORK + KOLYBUDE_CLIENT_ID_WORK / SECRET_WORK
Джерела (пріоритет для кожного дня окремо):
  1. kolybude.com HTML (дзеркало сайту)
  2. kolybude.com API (резерв)
  3. chaichuk / wattlo / vn-progr (фактичні)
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
KOLYBUDE_HTML_URL = "https://kolybude.com/vinnytsia/cherha-{queue}"

CHAICHUK_URL = "https://raw.githubusercontent.com/chaichuk/UA-power-outages-monitor/main/artifacts/last-message.json"
WATTLO_URL = "https://wattlo.poltorak.family/v1/regions/vinnytska-oblast.json"
VNPROGR_URL = "https://raw.githubusercontent.com/vn-progr/gpv-voe-vinnytsia/main/data/Vinnytsiaoblenerho.json"

STATE_FILE = Path(__file__).with_name("state.json")

TG_TOKEN = os.environ.get("TG_TOKEN", "")
TG_CHAT_HOME = os.environ.get("TG_CHAT", "")
TG_CHAT_WORK = os.environ.get("TG_CHAT_WORK", "")

KOLYBUDE_CLIENT_ID_HOME = os.environ.get("KOLYBUDE_CLIENT_ID", "")
KOLYBUDE_CLIENT_SECRET_HOME = os.environ.get("KOLYBUDE_CLIENT_SECRET", "")
KOLYBUDE_CLIENT_ID_WORK = os.environ.get("KOLYBUDE_CLIENT_ID_WORK", "")
KOLYBUDE_CLIENT_SECRET_WORK = os.environ.get("KOLYBUDE_CLIENT_SECRET_WORK", "")

TZ = ZoneInfo("Europe/Kyiv")
ALERT_WINDOW = 10
MAX_RETRIES = 3
REMAINING_THRESHOLD = 0.25   # год; нижче -> "більше не заплановано"
DEBOUNCE_MINUTES = 30        # не спамити "змінився" частіше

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

def next_outage_info(intervals, date_str):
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
        s_dt = to_dt(ts, ah, am); e_dt = to_dt(ts, bh, bm)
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
    return f"через {h} год" if m == 0 else f"через {h} год {m} хв"

def fmt_remaining(remaining):
    if remaining < REMAINING_THRESHOLD:
        return "На сьогодні відключень більше не заплановано"
    total_min = int(round(remaining * 60))
    h, m = divmod(total_min, 60)
    return f"Залишилось без світла: {h} год" if m == 0 else f"Залишилось без світла: {h} год {m} хв"

def outage_tail(intervals, date_str):
    delta_min, remaining = next_outage_info(intervals, date_str)
    if delta_min is None:
        return ["⏭ Наступних відключень немає"]
    return [f"⏭ Наступне відключення {fmt_delta(delta_min)}", f"🔋 {fmt_remaining(remaining)}"]

# --- Джерело 1a: kolybude HTML ----------------------------------------------
def _extract_date(text):
    m = re.search(r"(\d{1,2})\s+([а-яіїєґ]+)\s+(\d{4})", text)
    if not m:
        return None
    day, mon, year = m.group(1), m.group(2).lower(), m.group(3)
    mm = MONTHS.get(mon)
    return f"{int(day):02d}.{mm:02d}.{year[2:]}" if mm else None

def _extract_intervals(text):
    pairs = re.findall(r"(\d{2}):(\d{2})\s*[–—-]\s*(\d{2}):(\d{2})", text)
    return [f"{a}:{b}-{c}:{d}" for a, b, c, d in pairs]

def fetch_kolybude_html(queue):
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        return None
    try:
        r = requests.get(KOLYBUDE_HTML_URL.format(queue=queue),
                         headers={"User-Agent": UA}, timeout=30)
        if r.status_code != 200:
            return None
        txt = BeautifulSoup(r.text, "html.parser").get_text(" ", strip=True)
    except Exception:
        return None
    i_today = txt.find("Графік на сьогодні")
    i_tomorrow = txt.find("Графік на завтра")
    if i_today == -1 and i_tomorrow == -1:
        return None
    result = {}
    if i_today != -1:
        block = txt[i_today:(i_tomorrow if i_tomorrow != -1 else len(txt))]
        ds = _extract_date(block)
        if ds:
            result[ds] = merge_intervals(_extract_intervals(block))
            result[ds + "_published"] = True
    if i_tomorrow != -1:
        tail = txt[i_tomorrow:]
        end = len(tail)
        for marker in ["Дошка оголошень", "Світло по днях", "Статистика",
                       "Отримувати сповіщення", "Вінниця та Вінницька область"]:
            pos = tail.find(marker)
            if pos != -1:
                end = min(end, pos)
        block = tail[:end]
        ds = _extract_date(block)
        if ds:
            result[ds] = merge_intervals(_extract_intervals(block))
            result[ds + "_published"] = True
    return result or None

# --- Джерело 1b: kolybude API -----------------------------------------------
def get_kolybude_token(client_id, client_secret):
    if not client_id or not client_secret:
        return None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            r = requests.post(KOLYBUDE_TOKEN_URL,
                              auth=(client_id, client_secret),
                              data={"grant_type": "client_credentials"}, timeout=30)
            if r.status_code == 429:
                time.sleep(20 * attempt); continue
            if r.status_code != 200:
                return None
            return r.json().get("access_token")
        except Exception:
            if attempt < MAX_RETRIES:
                time.sleep(10); continue
            return None
    return None

def fetch_kolybude_api(queue, client_id, client_secret):
    token = get_kolybude_token(client_id, client_secret)
    if not token:
        return None
    data = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            r = requests.get(f"{KOLYBUDE_SCHEDULE_URL}?queue={queue}",
                             headers={"Authorization": f"Bearer {token}"}, timeout=30)
            if r.status_code == 429:
                time.sleep(20 * attempt); continue
            if r.status_code != 200:
                return None
            data = r.json(); break
        except Exception:
            if attempt < MAX_RETRIES:
                time.sleep(10); continue
            return None
    if data is None:
        return None
    schedules = data.get("schedules", {}).get(queue, {})
    if not schedules:
        return None
    result = {}
    published = data.get("published", {})
    for iso, key in ((data.get("todayDate"), "today"), (data.get("tomorrowDate"), "tomorrow")):
        if iso:
            y, m, d = iso.split("-")
            ds = f"{d}.{m}.{y[2:]}"
            result[ds] = merge_intervals([f"{a}-{b}" for a, b in schedules.get(key, [])])
            result[ds + "_published"] = bool(published.get(key, False))
    return result

def fetch_kolybude(queue, client_id, client_secret):
    html = fetch_kolybude_html(queue)
    if html:
        print(f"[✓] {queue}: kolybude HTML", file=sys.stderr)
        return html
    api = fetch_kolybude_api(queue, client_id, client_secret)
    if api:
        print(f"[✓] {queue}: kolybude API", file=sys.stderr)
    return api

# --- Джерело 2: chaichuk ----------------------------------------------------
def fetch_chaichuk(queue):
    try:
        r = requests.get(CHAICHUK_URL, timeout=30)
        if r.status_code != 200:
            return None
        data = r.json()
    except Exception:
        return None
    vin = next((x for x in data.get("regions", [])
                if "vinnyts" in x.get("cpu", "").lower()), None)
    if not vin:
        return None
    qd = vin.get("schedule", {}).get(queue, {})
    if not qd:
        return None
    result = {}
    for iso, slots in qd.items():
        y, m, d = iso.split("-")
        ds = f"{d}.{m}.{y[2:]}"
        intervals, cur = [], None
        for ts in sorted(slots.keys()):
            h, mi = map(int, ts.split(":"))
            idx = h * 2 + (mi // 30)
            if slots[ts] == 2:
                if cur is None: cur = idx
            else:
                if cur is not None:
                    intervals.append(f"{cur//2:02d}:{(cur%2)*30:02d}-{idx//2:02d}:{(idx%2)*30:02d}")
                    cur = None
        if cur is not None:
            intervals.append(f"{cur//2:02d}:{(cur%2)*30:02d}-24:00")
        result[ds] = merge_intervals(intervals)
    return result

# --- Джерело 3: wattlo ------------------------------------------------------
def fetch_wattlo(queue):
    try:
        r = requests.get(WATTLO_URL, timeout=30)
        if r.status_code != 200:
            return None
        data = r.json()
    except Exception:
        return None
    out = {}
    for iso, queues in data.get("days", {}).items():
        bits = queues.get(queue)
        if not bits:
            continue
        fd = iso[8:10] + "." + iso[5:7] + "." + iso[2:4]
        intervals = []
        for i, ch in enumerate(bits):
            if ch == "1":
                sh, sm = i // 2, (i % 2) * 30
                intervals.append(f"{sh:02d}:{sm:02d}-{sh+1:02d}:00")
        out[fd] = merge_intervals(intervals)
    return out

# --- Джерело 4: vn-progr ----------------------------------------------------
def fetch_vnprogr(queue, timestamp):
    try:
        r = requests.get(VNPROGR_URL, timeout=30)
        if r.status_code != 200:
            return None
        data = r.json()
    except Exception:
        return None
    day = data.get("fact", {}).get("data", {}).get(str(timestamp), {})
    q = day.get(f"GPV{queue}", {})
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

# --- Telegram (HTML parse_mode) ---------------------------------------------
def send(text, chat):
    if not TG_TOKEN or not chat:
        print("[TG] " + text)
        return
    for cid in [c.strip() for c in chat.split(",") if c.strip()]:
        try:
            requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                          data={"chat_id": cid, "text": text, "parse_mode": "HTML"},
                          timeout=30).raise_for_status()
            print(f"[✓] Надіслано до {cid}")
        except Exception as e:
            print(f"[✗] {cid}: {e}", file=sys.stderr)

def total_hours(intervals):
    t = 0
    for iv in intervals:
        a, b = iv.split("-")
        ah, am = map(int, a.split(":")); bh, bm = map(int, b.split(":"))
        t += ((bh * 60 + bm) - (ah * 60 + am)) / 60
    return t

def fmt_intervals(intervals):
    return "\n".join(f"• {i}" for i in intervals) if intervals else "без відключень"

def check_alerts(queue, date_str, intervals, state, timestamp, chat):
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
            key = f"{queue}|{date_str}|{iv}|{kind}"
            if 0.5 < delta <= ALERT_WINDOW and key not in notified:
                msg = f"<b>Черга {queue}</b>\n{emoji} Через ~{round(delta)} хв {verb} світло ({iv}, {date_str})"
                msg += f"\n🔋 {fmt_remaining(remaining)}"
                send(msg, chat)
                notified.append(key)
    today = now.strftime("%d.%m.%y"); yest = (now - timedelta(days=1)).strftime("%d.%m.%y")
    state["notified"] = [k for k in notified if k.split("|")[1] in (today, yest)]

# --- Хрест-перевірка джерел -------------------------------------------------
def get_day_data(date_str, sources_cache):
    kb = sources_cache.get("kolybude")
    kb_has = kb is not None and date_str in kb
    kb_intervals = kb.get(date_str) if kb_has else None
    kb_published = bool(kb.get(date_str + "_published", False)) if kb_has else False

    if kb_intervals:
        return kb_intervals, "kolybude"
    for name in ["chaichuk", "wattlo", "vnprogr"]:
        d = sources_cache.get(name)
        if d and date_str in d and d[date_str]:
            print(f"[!] {date_str}: kolybude=[]/None але {name} має дані -> беремо {name}", file=sys.stderr)
            return d[date_str], name
    if kb_published:
        return [], "kolybude"
    return None, None

# --- Логіка для однієї черги ------------------------------------------------
def run_for_queue(queue, chat, client_id, client_secret, state):
    print(f"\n{'='*50}\n[*] Черга {queue} -> {chat}\n{'='*50}", file=sys.stderr)
    now = datetime.now(TZ)
    today_str = now.strftime("%d.%m.%y")
    tomorrow_str = (now + timedelta(days=1)).strftime("%d.%m.%y")

    cache = {
        "kolybude": fetch_kolybude(queue, client_id, client_secret),
        "chaichuk": fetch_chaichuk(queue),
        "wattlo": fetch_wattlo(queue),
    }
    ts = day_start_ts(today_str)
    cache["vnprogr"] = {today_str: fetch_vnprogr(queue, ts),
                        tomorrow_str: fetch_vnprogr(queue, ts + 86400)}

    today_iv, today_src = get_day_data(today_str, cache)
    tomorrow_iv, tomorrow_src = get_day_data(tomorrow_str, cache)
    print(f"[✓] {queue}: сьогодні={today_src}, завтра={tomorrow_src}", file=sys.stderr)

    # carry-over опівночі (з чергою!)
    cf, ct = f"завтра:{today_str}:{queue}", f"сьогодні:{today_str}:{queue}"
    if cf in state and ct not in state and state[cf]:
        state[ct] = state.pop(cf)

    # СЬОГОДНІ
    kt = f"сьогодні:{today_str}:{queue}"
    old = state.get(kt)
    print(f"[diag] {queue} сьогодні: old={old} new={today_iv}", file=sys.stderr)
    if today_iv is not None:
        old_f = future_only(old, today_str) if old else None
        new_f = future_only(today_iv, today_str)
        lck = f"last_change:{today_str}:{queue}"
        debounce = False
        if state.get(lck):
            try:
                if (now - datetime.fromisoformat(state[lck])).total_seconds() < DEBOUNCE_MINUTES * 60:
                    debounce = True
            except Exception:
                pass
        if not old:
            if today_iv:
                m = (f"<b>Черга {queue}</b>\n"
                     f"Сьогодні ({today_str}):\n{fmt_intervals(today_iv)}\n"
                     f"Усього: {total_hours(today_iv):g} год без світла")
                m += "\n" + "\n".join(outage_tail(today_iv, today_str))
                send(m, chat)
                state[lck] = now.isoformat()
        elif set(old_f or []) != set(new_f):
            if debounce:
                print(f"[!] {queue}: дебаунс сьогодні", file=sys.stderr)
            else:
                added = [i for i in new_f if i not in (old_f or [])]
                removed = [i for i in (old_f or []) if i not in new_f]
                lines = [f"<b>Черга {queue}</b>\nЗмінився графік, сьогодні ({today_str})"]
                if added: lines.append("Додано:\n" + fmt_intervals(added))
                if removed: lines.append("Прибрано:\n" + fmt_intervals(removed))
                lines.append("Тепер:\n" + fmt_intervals(today_iv))
                lines.append(f"Усього: {total_hours(today_iv):g} год")
                lines += outage_tail(today_iv, today_str)
                send("\n".join(lines), chat)
                state[lck] = now.isoformat()
        state[kt] = today_iv
        check_alerts(queue, today_str, today_iv, state, ts, chat)

    # ЗАВТРА
    kt = f"завтра:{tomorrow_str}:{queue}"
    old = state.get(kt)
    print(f"[diag] {queue} завтра: old={old} new={tomorrow_iv}", file=sys.stderr)
    if tomorrow_iv is not None:
        old_f = future_only(old, tomorrow_str) if old else None
        new_f = future_only(tomorrow_iv, tomorrow_str)
        lck = f"last_change:{tomorrow_str}:{queue}"
        debounce = False
        if state.get(lck):
            try:
                if (now - datetime.fromisoformat(state[lck])).total_seconds() < DEBOUNCE_MINUTES * 60:
                    debounce = True
            except Exception:
                pass
        if not old:
            if tomorrow_iv:
                m = (f"<b>Черга {queue}</b>\n"
                     f"Завтра ({tomorrow_str}):\n{fmt_intervals(tomorrow_iv)}\n"
                     f"Усього: {total_hours(tomorrow_iv):g} год без світла")
                m += "\n" + "\n".join(outage_tail(tomorrow_iv, tomorrow_str))
                send(m, chat)
                state[lck] = now.isoformat()
        elif set(old_f or []) != set(new_f):
            if debounce:
                print(f"[!] {queue}: дебаунс завтра", file=sys.stderr)
            else:
                added = [i for i in new_f if i not in (old_f or [])]
                removed = [i for i in (old_f or []) if i not in new_f]
                lines = [f"<b>Черга {queue}</b>\nЗмінився графік, завтра ({tomorrow_str})"]
                if added: lines.append("Додано:\n" + fmt_intervals(added))
                if removed: lines.append("Прибрано:\n" + fmt_intervals(removed))
                lines.append("Тепер:\n" + fmt_intervals(tomorrow_iv))
                lines.append(f"Усього: {total_hours(tomorrow_iv):g} год")
                lines += outage_tail(tomorrow_iv, tomorrow_str)
                send("\n".join(lines), chat)
                state[lck] = now.isoformat()
        state[kt] = tomorrow_iv
        check_alerts(queue, tomorrow_str, tomorrow_iv, state, day_start_ts(tomorrow_str), chat)

    return state

def main():
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}

    if TG_CHAT_HOME:
        state = run_for_queue("4.2", TG_CHAT_HOME,
                              KOLYBUDE_CLIENT_ID_HOME, KOLYBUDE_CLIENT_SECRET_HOME, state)
    if TG_CHAT_WORK:
        state = run_for_queue("3.2", TG_CHAT_WORK,
                              KOLYBUDE_CLIENT_ID_WORK, KOLYBUDE_CLIENT_SECRET_WORK, state)

    now = datetime.now(TZ)
    day_keys = [k for k in state if ":" in k and not k.startswith("last_change")]
    for k in day_keys[:-20]:
        del state[k]
    state["last_check"] = now.strftime("%Y-%m-%d %H:%M:%S")
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[✓] state.json збережено ({state['last_check']}, "
          f"{STATE_FILE.stat().st_size} байт, ключів={len(state)})", file=sys.stderr)

if __name__ == "__main__":
    main()
