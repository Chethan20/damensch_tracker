#!/usr/bin/env python3
"""Damensch price tracker: Shopify products.json -> SQLite -> Telegram alerts.

Env vars (optional; without them alerts are printed to the console):
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
"""
import json
import os
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal

BASE = "https://damensch.com"
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "prices.db")
PAGE_SIZE = 250
DELAY = 1.5                 # seconds between page requests
MIN_COMPLETE_RATIO = 0.90   # skip REMOVED checks if scrape is smaller than this vs last run
SALE_THRESHOLD = 0.20       # share of variants with price change => "sale" summary
MIN_PCT_ALERT = 0.0         # set e.g. 5.0 to ignore tiny price moves in alerts
UA = "Mozilla/5.0 (personal price tracker)"


# ---------- fetching ----------
def http_get(url, retries=3):
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
            print(f"fetch failed ({e}), attempt {attempt + 1}/{retries}")
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"Could not fetch {url}")


def to_paise(value):
    if value in (None, ""):
        return None
    return int(Decimal(str(value)) * 100)


def fetch_all():
    items, page = {}, 1
    while True:
        url = f"{BASE}/products.json?limit={PAGE_SIZE}&page={page}"
        data = http_get(url)
        products = data.get("products", [])
        if not products:
            break
        for p in products:
            for v in p.get("variants", []):
                vid = str(v["id"])
                items[vid] = {
                    "variant_id": vid,
                    "product_id": str(p["id"]),
                    "title": f'{p["title"]} ({v.get("title") or "Default"})',
                    "price": to_paise(v.get("price")),
                    "compare_at": to_paise(v.get("compare_at_price")),
                    "in_stock": 1 if v.get("available") else 0,
                    "url": f'{BASE}/products/{p["handle"]}?variant={vid}',
                }
        print(f"page {page}: {len(products)} products")
        page += 1
        time.sleep(DELAY)
    return items


# ---------- storage ----------
def init_db(conn):
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS latest (
            variant_id TEXT PRIMARY KEY, product_id TEXT, title TEXT,
            price INTEGER, compare_at INTEGER, in_stock INTEGER,
            url TEXT, last_seen TEXT
        );
        CREATE TABLE IF NOT EXISTS snapshots (
            ts TEXT, variant_id TEXT, price INTEGER, compare_at INTEGER, in_stock INTEGER
        );
        CREATE TABLE IF NOT EXISTS changes (
            ts TEXT, variant_id TEXT, title TEXT, type TEXT,
            old_value INTEGER, new_value INTEGER, url TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_snap_v ON snapshots(variant_id, ts);
        """
    )


def load_latest(conn):
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT * FROM latest").fetchall()
    return {r["variant_id"]: dict(r) for r in rows}


# ---------- diff ----------
def diff(old, new, allow_removed):
    events = []
    for vid, n in new.items():
        o = old.get(vid)
        if o is None:
            events.append((vid, n["title"], "NEW", None, n["price"], n["url"]))
            continue
        if n["price"] != o["price"]:
            events.append((vid, n["title"], "PRICE", o["price"], n["price"], n["url"]))
        if n["compare_at"] != o["compare_at"]:
            events.append((vid, n["title"], "MRP", o["compare_at"], n["compare_at"], n["url"]))
        if n["in_stock"] != o["in_stock"]:
            events.append((vid, n["title"], "STOCK", o["in_stock"], n["in_stock"], n["url"]))
    if allow_removed:
        for vid in old.keys() - new.keys():
            o = old[vid]
            events.append((vid, o["title"], "REMOVED", o["price"], None, o["url"]))
    return events


# ---------- alerts ----------
def rupees(p):
    return "n/a" if p is None else f"₹{p / 100:,.0f}"


def pct(old, new):
    if not old or new is None:
        return 0.0
    return (new - old) / old * 100


def build_message(events, total_variants):
    price = [e for e in events if e[2] == "PRICE"]
    price = [e for e in price if abs(pct(e[3], e[4])) >= MIN_PCT_ALERT]
    new = [e for e in events if e[2] == "NEW"]
    removed = [e for e in events if e[2] == "REMOVED"]
    stock = [e for e in events if e[2] == "STOCK"]
    lines = []

    if total_variants and len(price) / total_variants >= SALE_THRESHOLD:
        drops = sum(1 for e in price if e[4] < e[3])
        lines.append(f"🔥 Sale-like event: {len(price)} of {total_variants} variants changed price ({drops} drops).")
        lines.append("Biggest drops:")
        shown = sorted(price, key=lambda e: pct(e[3], e[4]))[:15]
    else:
        shown = sorted(price, key=lambda e: pct(e[3], e[4]))
        if shown:
            lines.append(f"💰 Price changes ({len(shown)}):")

    for _, title, _, o, n, url in shown[:40]:
        lines.append(f"{title}\n  {rupees(o)} → {rupees(n)} ({pct(o, n):+.0f}%)\n  {url}")
    if len(shown) > 40:
        lines.append(f"...and {len(shown) - 40} more")

    if new:
        lines.append(f"\n🆕 New variants: {len(new)}")
        for _, title, _, _, n, url in new[:10]:
            lines.append(f"{title} {rupees(n)}\n  {url}")
    if removed:
        lines.append(f"\n🗑 Removed variants: {len(removed)}")
        for _, title, *_ in removed[:10]:
            lines.append(title)
    if stock:
        back = sum(1 for e in stock if e[4] == 1)
        lines.append(f"\n📦 Stock changes: {back} back in stock, {len(stock) - back} sold out")
    return "\n".join(lines).strip()


def send_telegram(text):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("---- ALERT (Telegram not configured) ----")
        print(text)
        return
    chunks, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > 3800:
            chunks.append(cur)
            cur = ""
        cur += line + "\n"
    if cur.strip():
        chunks.append(cur)
    for c in chunks:
        data = urllib.parse.urlencode(
            {"chat_id": chat, "text": c, "disable_web_page_preview": "true"}
        ).encode()
        urllib.request.urlopen(
            f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=30
        )
        time.sleep(1)


# ---------- main ----------
def main():
    ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
    new = fetch_all()
    if not new:
        raise SystemExit("Scrape returned nothing; aborting without touching the DB.")

    conn = sqlite3.connect(DB_PATH)
    init_db(conn)
    old = load_latest(conn)
    first_run = not old

    complete = first_run or len(new) >= MIN_COMPLETE_RATIO * len(old)
    if not complete:
        print(f"Scrape looks partial ({len(new)} vs {len(old)}); skipping REMOVED detection.")

    events = [] if first_run else diff(old, new, allow_removed=complete)

    with conn:
        conn.executemany(
            "INSERT INTO changes VALUES (?,?,?,?,?,?,?)",
            [(ts, vid, title, typ, o, n, url) for vid, title, typ, o, n, url in events],
        )
        conn.executemany(
            "INSERT INTO snapshots VALUES (?,?,?,?,?)",
            [(ts, v["variant_id"], v["price"], v["compare_at"], v["in_stock"]) for v in new.values()],
        )
        conn.executemany(
            """INSERT INTO latest VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(variant_id) DO UPDATE SET
                 product_id=excluded.product_id, title=excluded.title,
                 price=excluded.price, compare_at=excluded.compare_at,
                 in_stock=excluded.in_stock, url=excluded.url, last_seen=excluded.last_seen""",
            [
                (v["variant_id"], v["product_id"], v["title"], v["price"],
                 v["compare_at"], v["in_stock"], v["url"], ts)
                for v in new.values()
            ],
        )
        if complete:  # drop removed variants from `latest` so they can be re-detected as NEW later
            gone = list(old.keys() - new.keys())
            conn.executemany("DELETE FROM latest WHERE variant_id=?", [(g,) for g in gone])
    conn.close()

    if first_run:
        print(f"First run: seeded {len(new)} variants, no alerts sent.")
        return
    if not events:
        print("No changes.")
        return
    msg = build_message(events, len(new))
    if msg:
        send_telegram(msg)
    print(f"{len(events)} change events recorded.")


if __name__ == "__main__":
    main()
