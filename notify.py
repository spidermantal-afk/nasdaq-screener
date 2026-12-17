"""Telegram phone alerts – runs after each scan.

Compares the new results with the previous run (taken from the live site), and sends only what changed:
  * a stock that just turned BUY (with entry, stop loss and targets)
  * a stock you hold (notify.holdings in config.yaml) that turned SELL or broke below SMA50

Environment variables (from GitHub Secrets): TELEGRAM_TOKEN, TELEGRAM_CHAT_ID, PAGES_URL
Local test:  python notify.py --test
"""
import argparse
import json
import os
import sys
import urllib.parse
import urllib.request
from pathlib import Path

import yaml

BASE = Path(__file__).parent
LBL = {"BUY": "קנייה", "WATCH": "מעקב", "SELL": "מכירה", "NONE": "—"}


def send(text, token, chat):
    data = urllib.parse.urlencode({"chat_id": chat, "text": text, "parse_mode": "HTML",
                                   "disable_web_page_preview": "true"}).encode()
    urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data, timeout=20).read()


def previous(pages_url):
    if not pages_url:
        return None
    try:
        with urllib.request.urlopen(pages_url.rstrip("/") + "/results.json", timeout=20) as r:
            return json.load(r)
    except Exception as e:
        print("no previous results:", e, file=sys.stderr)
        return None


def buy_msg(r, url):
    p = r["plan"]
    entry = (f"כניסה במחיר שוק: <b>{p['entry']}</b>" if p["entry_type"] == "NOW"
             else f"לימיט (המתן לתיקון): <b>{p['entry']}</b>")
    hits = [h["desc"] for h in r["buy_rules"] if h["hit"] and h["points"] > 0][:4]
    return (f"🟢 <b>{r['ticker']}</b> · איתות קנייה · ציון {r['buy_score']}\n"
            f"מחיר: {r['price']}\n{entry}\n"
            f"סטופ לוס: <b>{p['stop']}</b> (−{p['risk_pct']}%)\n"
            f"יעדים: {' / '.join(map(str, p['targets']))}\n"
            + "".join(f"• {h}\n" for h in hits)
            + (f'<a href="{url}">לדשבורד</a>' if url else ""))


def main(test=False):
    cfg = yaml.safe_load(open(BASE / "config.yaml", encoding="utf-8")).get("notify", {})
    token, chat = os.getenv("TELEGRAM_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    url = os.getenv("PAGES_URL", "")
    if not token or not chat:
        print("TELEGRAM_TOKEN / TELEGRAM_CHAT_ID not set – skipping alerts")
        return
    if test:
        send("✅ ההתראות של סורק NASDAQ מחוברות.", token, chat)
        print("test message sent")
        return

    path = BASE / "docs" / "results.json"
    if not path.exists():
        path = BASE / "results.json"
    cur = json.load(open(path, encoding="utf-8"))
    prev = previous(url)
    if prev is None:
        print("first run – not sending alerts, to avoid a flood")
        return
    old = {r["ticker"]: r for r in prev.get("results", [])}
    msgs = []

    for r in cur["results"]:
        was = old.get(r["ticker"], {}).get("signal")
        if r["signal"] == "BUY" and was != "BUY" and cfg.get("new_buy", True) and r.get("plan"):
            msgs.append(buy_msg(r, url))
        elif r["signal"] == "WATCH" and was not in ("WATCH", "BUY") and cfg.get("new_watch"):
            msgs.append(f"🟡 <b>{r['ticker']}</b> נכנסה לרשימת מעקב · ציון {r['buy_score']} · מחיר {r['price']}")

    held = {t.upper() for t in cfg.get("holdings") or []}
    for r in cur["results"]:
        if r["ticker"] not in held:
            continue
        o = old.get(r["ticker"], {})
        if r["signal"] == "SELL" and o.get("signal") != "SELL":
            msgs.append(f"🔴 <b>{r['ticker']}</b> (מוחזקת) · איתות מכירה · ציון מכירה {r['sell_score']}\n"
                        f"מחיר {r['price']} · SMA50 {r['sma50']} · SMA200 {r['sma200']}")
        elif r["price"] < r["sma50"] and o.get("price", 0) >= o.get("sma50", 0):
            msgs.append(f"⚠️ <b>{r['ticker']}</b> (מוחזקת) נשברה מתחת ל-SMA50 ({r['sma50']}) · מחיר {r['price']}")

    for m in msgs[:15]:  # cap, in case of a sudden market move
        send(m, token, chat)
    if len(msgs) > 15:
        send(f"…ועוד {len(msgs) - 15} איתותים. הכל בדשבורד: {url}", token, chat)
    print(f"sent {min(len(msgs), 16)} alerts")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", action="store_true")
    main(ap.parse_args().test)
