
Olx cars watcher
 · PY
"""
OLX Lebanon car watcher.
 
Run once an hour (cron / Task Scheduler). Each run:
  1. Opens the newest car listings pages in a real (headless) browser.
  2. Extracts every ad (id, title, link, text snippet).
  3. Compares against ads already seen (SQLite).
  4. Sends only the NEW ads to your Telegram chat.
 
Setup:
  pip install playwright requests
  playwright install chromium
  export TELEGRAM_BOT_TOKEN="123456:ABC..."   # from @BotFather
  export TELEGRAM_CHAT_ID="123456789"         # from @userinfobot
  python olx_cars_watcher.py
 
The first run only records existing ads (no spam). Use --notify-first to send them too.
"""
import os
import re
import sqlite3
import sys
import time
from pathlib import Path
 
import requests
from playwright.sync_api import sync_playwright
 
BASE = "https://www.olx.com.lb"
# Newest first. If OLX changes the sort parameter, adjust here.
LIST_URL = BASE + "/vehicles/cars-for-sale/?sorting=desc-creation&page={page}"
MAX_PAGES = 20           # upper limit; paging stops early once a page has nothing new
INCLUDE_DEALERS = "--include-dealers" in sys.argv  # default: private sellers only
MIN_YEAR = 2016          # skip cars older than this; ads with no year shown are still sent
DB_PATH = Path(__file__).with_name("seen_ads.db")
AD_LINK = re.compile(r"/ad/[^?#]*-ID(\d+)")
 
TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
 
 
def db():
    con = sqlite3.connect(DB_PATH)
    con.execute(
        "CREATE TABLE IF NOT EXISTS ads (id TEXT PRIMARY KEY, title TEXT, url TEXT, first_seen INTEGER)"
    )
    return con
 
 
TIME_LINE = re.compile(r"(ago|minute|hour|day|week|month|منذ|دقيق|ساع|يوم|أسبوع|شهر)", re.I)
BUTTONS = {"call", "chat", "whatsapp", "اتصل", "دردشة", "واتساب", "تواصل"}
NOISE = ("verified user", "verified badge", "حساب مستخدم", "featured", "elite", "negotiable", "قابل للتفاوض")
DEALER_WORDS = ("motors", "showroom", "dealership", "official agent", "معرض", "وكالة")
 
 
def is_dealer(lines):
    """Dealer ads carry a 'Verified Business' badge or a seller name printed
    after the location/time line. Private ads end at the location/time line."""
    blob = " ".join(lines).lower()
    if "verified business" in blob or "حساب عمل موثوق" in blob:
        return True
    if any(w in blob for w in DEALER_WORDS):
        return True
    # index of the location/time line (e.g. "Beirut, Lebanon 2 hours ago")
    idx = None
    for i, l in enumerate(lines):
        if "," in l and TIME_LINE.search(l):
            idx = i
    if idx is None:
        return False
    after = [
        l for l in lines[idx + 1:]
        if l.lower() not in BUTTONS and not l.lower().startswith(NOISE)
    ]
    return len(after) > 0  # a seller name follows -> dealer
 
 
YEAR_LINE = re.compile(r"^(19[5-9]\d|20[0-4]\d)$")
 
 
def car_year(lines):
    """The card shows the model year on its own line, e.g. '2017'."""
    for l in lines:
        if YEAR_LINE.match(l):
            return int(l)
    return None
 
 
def scrape(seen_ids=frozenset()):
    """Return {ad_id: {"title", "url", "text"}} for the newest pages."""
    ads = {}
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(
            locale="en-US",
            viewport={"width": 1366, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
            ),
        )
        page = ctx.new_page()
        for n in range(1, (MAX_PAGES if seen_ids else 5) + 1):
            try:
                page.goto(LIST_URL.format(page=n), wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(2500)  # let listings render
            except Exception as e:
                print(f"page {n}: load failed ({e})", file=sys.stderr)
                break
            found = 0
            fresh = 0  # ads on this page we haven't seen before
            for a in page.query_selector_all("a[href*='/ad/']"):
                href = a.get_attribute("href") or ""
                m = AD_LINK.search(href)
                if not m or m.group(1) in ads:
                    continue
                # Climb to the card container to grab price / km / location text.
                text = a.evaluate(
                    """el => {
                        const c = el.closest('li, article') || el.parentElement;
                        return (c ? c.innerText : el.innerText) || '';
                    }"""
                )
                lines = [l.strip() for l in text.splitlines() if l.strip()]
                title = next((l for l in lines if len(l) > 6 and not l.startswith(("USD", "Featured", "Elite"))), "Car ad")
                url = href if href.startswith("http") else BASE + href
                if "--debug" in sys.argv and len(ads) < 10:
                    print("LINES:", lines, "-> dealer =", is_dealer(lines))
                ads[m.group(1)] = {
                    "title": title,
                    "url": url,
                    "text": " | ".join(lines[:6]),
                    "dealer": is_dealer(lines),
                    "year": car_year(lines),
                    "featured": any(l.lower() in ("featured", "elite", "مميز", "نخبة") for l in lines[:3]),
                }
                found += 1
                if m.group(1) not in seen_ids:
                    fresh += 1
            print(f"page {n}: {found} ads, {fresh} new")
            if found == 0:
                break  # blocked or end of results
            if seen_ids and fresh == 0:
                break  # caught up with what we already have
            time.sleep(2)
        browser.close()
    return ads
 
 
def telegram(text):
    r = requests.post(
        f"https://api.telegram.org/bot{TOKEN}/sendMessage",
        data={"chat_id": CHAT_ID, "text": text, "disable_web_page_preview": "false"},
        timeout=30,
    )
    r.raise_for_status()
 
 
def main():
    notify_first = "--notify-first" in sys.argv
    if not (TOKEN and CHAT_ID):
        sys.exit("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID first.")
 
    con = db()
    first_run = con.execute("SELECT COUNT(*) FROM ads").fetchone()[0] == 0
    ads = scrape({r[0] for r in con.execute("SELECT id FROM ads")})
    if not ads:
        telegram("⚠️ OLX watcher: found 0 ads (possibly blocked). Check the script.")
        return
 
    seen = {r[0] for r in con.execute("SELECT id FROM ads")}
    new = {i: a for i, a in ads.items() if i not in seen}
    now = int(time.time())
    con.executemany(
        "INSERT OR IGNORE INTO ads VALUES (?,?,?,?)",
        [(i, a["title"], a["url"], now) for i, a in new.items()],
    )
    con.commit()
    print(f"{len(new)} new ads")
 
    if first_run and not notify_first:
        telegram(f"✅ OLX watcher started. Indexed {len(new)} current ads; you'll get new ones from now on.")
        return
 
    to_send = [
        a for a in new.values()
        if (INCLUDE_DEALERS or not a["dealer"])
        and not a["featured"]
        and (a.get("year") is None or a["year"] >= MIN_YEAR)
    ]
    print(f"{len(to_send)} to send after private-seller, featured and {MIN_YEAR}+ filters")
    for a in to_send[:40]:  # cap per run to avoid flooding
        telegram(f"🚗 {a['title']}\n{a['text']}\n{a['url']}")
        time.sleep(0.5)
    if len(to_send) > 40:
        telegram(f"…and {len(to_send) - 40} more new ads.")
 
 
def debug_ad(url):
    """Print the visible text of one ad page so we can find seller details."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_context(locale="en-US").new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(3000)
        text = page.evaluate("document.body.innerText")
        browser.close()
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    print("=== AD PAGE TEXT ===")
    for l in lines[:100]:
        print(l)
 
 
if __name__ == "__main__":
    if "--debug-ad" in sys.argv:
        debug_ad(sys.argv[sys.argv.index("--debug-ad") + 1])
    else:
        main()
 
