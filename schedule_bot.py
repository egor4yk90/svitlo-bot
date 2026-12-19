#!/usr/bin/env python3
"""
Графік відключень для Вінниці (черга 4.2).
Два джерела:
  1. Офіційний сайт disconnection.voe.com.ua (Playwright) — точний, основне
  2. JSON vn-progr (GitHub raw) — резерв, може відставати
Залежності: pip install requests tzdata playwright beautifulsoup4
Після встановлення: playwright install --with-deps chromium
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
WATTLO_URL = "https://wattlo.poltorak.family/v1/regions/vinnytska-oblast.json"
VNPROGR_URL = "https://raw.githubusercontent.com/vn-progr/gpv-voe-vinnytsia/main/data/Vinnytsiaoblenerho.json"
OFFICIAL_URL = "https://disconnection.voe.com.ua/"
QUEUE = "4.2"          # формат wattlo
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

def rgb_to_outage(rgb_str: str) -> bool:
    """
    Визначає чи колір = відключення (жовтий/помаранчевий/червоний).
    rgb(r, g, b): відключення якщо r>150 і (r-b)>50.
    Білий/сірий: r≈g≈b → r-b≈0 → не відключення.
    """
    m = re.search(r"rgba?\((\d+),\s*(\d+),\s*(\d+)", rgb_str)
    if not m:
        return False
    r, g, b = map(int, m.groups())
    return r > 150 and (r - b) > 50

# --- Джерело 1: офіційний сайт через Playwright -----------------------------
def fetch_official_schedule():
    """
    Повертає dict: {"19.12": ["22:00-24:00"], ...} або None.
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("[!] Playwright не встановлено", file=sys.stderr)
        return None

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
            page = browser.new_page()
            page.goto(OFFICIAL_URL, wait_until="domcontentloaded", timeout=45000)
            # SPA рендерить асинхронно — чекаємо
            page.wait_for_timeout(6000)

            # Діагностика: що взагалі на сторінці
            has_table = page.locator("table").count()
            th_count = page.locator("th").count()
            print(f"[diag] table={has_table}, th={th_count}, title='{page.title()}'", file=sys.stderr)

            # Збираємо заголовки-дати (шукємо текст типу "19.12" у th/селекторах)
            header_texts = page.eval_on_selector_all(
                "th, [class*='header'] [class*='day'], [class*='date']",
                "els => els.map(e => e.innerText.trim()).filter(t => t)"
            )
            dates = []
            for t in header_texts:
                mm = re.search(r"(\d{1,2})\.(\d{1,2})", t)
                if mm:
                    dates.append(f"{int(mm.group(1)):02d}.{int(mm.group(2)):02d}")
            dates = list(dict.fromkeys(dates))  # унікальні, з порядком
            print(f"[diag] dates={dates}", file=sys.stderr)

            # Збираємо всі комірки-клітинки з їхнім реальним фоном
            cells = page.evaluate("""
                () => {
                    const out = [];
                    const tds = document.querySelectorAll('td');
                    for (const td of tds) {
                        const bg = getComputedStyle(td).backgroundColor;
                        out.push({text: td.innerText.trim(), bg});
                    }
                    return out;
                }
            """)
            # Унікальні кольори для діагностики
            uniq = sorted({c["bg"] for c in cells})
            print(f"[diag] cells={len(cells)}, colors={uniq}", file=sys.stderr)

            browser.close()
    except Exception as e:
        print(f"[!] Playwright помилка: {e}", file=sys.stderr)
        return None

    if not cells or not dates:
        return None

    # Кожні len(dates) комірок = один часовий рядок (24 рядки по N колонок)
    n = len(dates)
    if len(cells) % n != 0:
        print(f"[diag] комірок {len(cells)} не ділиться на {n} дат", file=sys.stderr)
        return None

    rows = len(cells) // n
    result = {d: [] for d in dates}
    for row in range(rows):
        sh = row  # рядок 0 = слот 00-01 ... рядок 23 = 23-24
        if sh >= 24:
            break
        interval = f"{sh:02d}:00-{sh+1:02d}:00"
        for col in range(n):
            cell = cells[row * n + col]
            if rgb_to_outage(cell["bg"]):
                result[dates[col]].append(interval)

    for d in result:
        result[d] = merge_intervals(result[d])
    return result

# --- Джерело 2: wattlo (агрегатор, формат 48 символів) ----------------------
def fetch_wattlo():
    """Повертає dict {"19.12": [...], "20.12": [...]} або None."""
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
        short = date_iso[8:10] + "." + date_iso[5:7]  # "2026-12-19" -> "19.12"
        intervals = []
        for i, ch in enumerate(bits):
            if ch == "1":  # світла немає
                sh = i // 2
                sm = (i % 2) * 30
                intervals.append(f"{sh:02d}:{sm:02d}-{sh:02d}:{(sm+30)%60:02d}" if sm else f"{sh:02d}:00-{sh+1:02d}:00")
        out[short] = merge_intervals(intervals)
    return out

# --- Джерело 3: vn-progr JSON (резерв) --------------------------------------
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

# --- Злиття джерел: офіційний > wattlo > vn-progr ---------------------------
def collect():
    """Повертає (today_intervals, tomorrow_intervals, source_name)."""
    now = datetime.now(TZ)
    today_short = now.strftime("%d.%m")
    tomorrow_short = (now + timedelta(days=1)).strftime("%d.%m")

    # 1) Офіційний сайт
    off = fetch_official_schedule()
    if off and (off.get(today_short) is not None):
        print(f"[✓] Джерело: офіційний сайт", file=sys.stderr)
        return off.get(today_short), off.get(tomorrow_short), "official"

    # 2) wattlo
    w = fetch_wattlo()
    if w and (w.get(today_short) is not None):
        print(f"[✓] Джерело: wattlo", file=sys.stderr)
        return w.get(today_short), w.get(tomorrow_short), "wattlo"

    # 3) vn-progr
    vp = fetch_vnprogr()
    if vp:
        ts = int((datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0) - datetime(1970,1,1,tzinfo=TZ)).total_seconds())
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
    # Захист від спаму: раптовий перехід непорожній→порожній = збій джерела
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

    # Фікс опівночі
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
