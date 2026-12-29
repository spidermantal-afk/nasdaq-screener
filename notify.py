"""Phone alerts (ntfy or Telegram) – runs after each scan.

Compares the new results with the previous run (taken from the live site), and sends only what changed:
  * a stock that just turned BUY (with entry, stop loss and targets)
  * a stock you hold (notify.holdings in config.yaml) that turned SELL or broke below SMA50

Environment variables (from GitHub Secrets): NTFY_TOPIC  (or TELEGRAM_TOKEN + TELEGRAM_CHAT_ID), PAGES_URL
Local test:  python notify.py --test
"""
import argparse
import json
import os
import re
import html
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path

import yaml

BASE = Path(__file__).parent
LBL = {"BUY": "קנייה", "WATCH": "מעקב", "SELL": "מכירה", "NONE": "—"}


def send_ntfy(text, topic, url=""):
    """ntfy.sh – app notification, no bot and no sign-up."""
    plain = re.sub(r"<a [^>]*>.*?</a>", "", text)
    plain = re.sub(r"<[^>]+>", "", plain).strip()
    title, _, body = plain.partition("\n")
    payload = {"topic": topic, "title": title, "message": body or title, "tags": ["chart_with_upwards_trend"]}
    if url:
        payload["click"] = url
    req = urllib.request.Request("https://ntfy.sh/", data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json"}, method="POST")
    urllib.request.urlopen(req, timeout=20).read()


def extra_chat_ids():
    """Extra recipients from config.yaml (notify.extra_chat_ids), in addition to the Secret."""
    try:
        cfg = yaml.safe_load(open(BASE / "config.yaml", encoding="utf-8")).get("notify", {})
        return [str(x).strip() for x in (cfg.get("extra_chat_ids") or []) if str(x).strip()]
    except Exception:
        return []


_NAMES = None


def label(text):
    """Adds under the first line: the company name + an ℹ️ link to the stock's page (when the line has a known ticker)."""
    global _NAMES
    if _NAMES is None:
        try:
            _NAMES = json.load(open(BASE / "docs" / "names.json", encoding="utf-8"))
        except Exception:
            _NAMES = {}
    if "ℹ️" in text:
        return text
    first, nl, rest = text.partition("\n")
    found = [t for t in re.findall(r"(?<![A-Za-z])([A-Z]{1,5}(?:\.[A-Z])?)(?![A-Za-z0-9])", re.sub(r"<[^>]+>", " ", first))
             if t in _NAMES]
    found = list(dict.fromkeys(found))
    if len(found) != 1:          # no ticker, or a list of several – leave as is
        return text
    t = found[0]
    info = f'<i>{html.escape(_NAMES[t])}</i>  <a href="https://finance.yahoo.com/quote/{t}">ℹ️</a>'
    return first + "\n" + info + (nl + rest if rest else "")


def group_id():
    """notify.group_chat_id in config.yaml – when set, general alerts go to the group only."""
    try:
        cfg = yaml.safe_load(open(BASE / "config.yaml", encoding="utf-8")).get("notify", {})
        g = str(cfg.get("group_chat_id") or "").strip()
        return g or None
    except Exception:
        return None


def broadcast_ids(chat):
    """Who gets a general alert: the group if there is one, otherwise you + extra_chat_ids."""
    g = group_id()
    if g:
        return [g]
    ids = [c.strip() for c in str(chat).split(",") if c.strip()]
    return ids + [x for x in extra_chat_ids() if x not in ids]


def send(text, token, chat, _expand=True):
    if token == "ntfy":
        return send_ntfy(text, chat, os.getenv("PAGES_URL", ""))
    text = label(text)
    ids = broadcast_ids(chat) if _expand else [c.strip() for c in str(chat).split(",") if c.strip()]
    if len(ids) > 1 or (ids and ids[0] != str(chat).strip()):                      # several recipients, comma-separated
        for c in ids:
            try:
                send(text, token, c, _expand=False)
            except Exception as e:
                print(f"send to {c} failed:", e, file=sys.stderr)
        return
    data = urllib.parse.urlencode({"chat_id": chat, "text": text, "parse_mode": "HTML",
                                   "disable_web_page_preview": "true"}).encode()
    for attempt in range(3):   # Telegram sometimes drops a connection – retry a couple of times
        try:
            urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data, timeout=20).read()
            return
        except urllib.error.HTTPError:
            raise          # a real refusal (bad chat id, bot blocked) – no point retrying
        except Exception:
            if attempt == 2:
                raise
            import time
            time.sleep(3 * (attempt + 1))


def discover_chat_id(token):
    """Finds the chat id automatically from the last message sent to the bot."""
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/getUpdates", timeout=20) as r:
            ups = json.load(r).get("result", [])
        for u in reversed(ups):
            msg = u.get("message") or u.get("edited_message") or u.get("my_chat_member") or {}
            chat = msg.get("chat", {}).get("id")
            if chat:
                print("chat id found:", chat)
                return str(chat)
    except Exception as e:
        print("getUpdates failed:", e, file=sys.stderr)
    print("chat id not found – send any message to your bot in Telegram and run again", file=sys.stderr)
    return None


def list_chats(token):
    """Prints everyone who messaged the bot in the last 24 hours – to add them to TELEGRAM_CHAT_ID."""
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/getUpdates", timeout=20) as r:
            ups = json.load(r).get("result", [])
        seen = {}
        for u in ups:
            msg = u.get("message") or u.get("edited_message") or u.get("my_chat_member") or {}
            ch = msg.get("chat", {})
            if ch.get("id"):
                seen[ch["id"]] = ch.get("title") or " ".join(filter(None, [ch.get("first_name"), ch.get("last_name")]))
        print("=== chats that messaged the bot in the last 24 hours ===")
        for cid, name in seen.items():
            print(f"  {cid}  ←  {name}")
        if not seen:
            print("  (none – ask whoever should get alerts to send the bot a message, then run again)")
    except Exception as e:
        print("getUpdates failed:", e, file=sys.stderr)


def previous(pages_url):
    if not pages_url:
        return None
    try:
        with urllib.request.urlopen(pages_url.rstrip("/") + "/results.json", timeout=20) as r:
            return json.load(r)
    except Exception as e:
        print("no previous results:", e, file=sys.stderr)
        return None


def market_line(m):
    """Market status line: QQQ vs SMA200 – how far from lifting the weak-market filter."""
    if not m:
        return ""
    if m["weak"]:
        need = (m["sma200"] / m["price"] - 1) * 100
        return (f"🐻 <b>שוק חלש</b>: {m['symbol']} {m['price']} · SMA200 {m['sma200']} · "
                f"חסרים <b>{need:.1f}%</b> להסרת המסנן")
    return (f"🐂 <b>שוק תקין</b>: {m['symbol']} {m['price']} · SMA200 {m['sma200']} · "
            f"{m['pct_vs_sma200']:+.1f}% מעל הממוצע" + (" · צלב זהב ✓" if m.get("golden") else ""))


def skipped_note(ticker):
    """Note from the tracker when a stock was not entered because of portfolio limits."""
    try:
        t = json.load(open(BASE / "docs" / "tracking.json", encoding="utf-8"))
        for s in t.get("skipped_now", []):
            if s["ticker"] == ticker:
                return f"⛔ <b>לא נכנס למעקב:</b> {s['reason']}\n"
    except Exception:
        pass
    return ""


SESSION = {"pre": "🌅 פרה־מרקט", "regular": "☀️ מסחר רגיל", "post": "🌙 אפטר־מרקט", "overnight": "🌃 מסחר לילי"}


def session_note(r):
    s = r.get("session")
    if not s:
        return ""
    line = f" · {SESSION.get(s, s)}"
    if s != "regular":
        line += "\n<i>המחיר מחוץ למסחר הרגיל (נפח נמוך). כדאי לחכות לפתיחת המסחר הרגיל לאישור</i>"
    return line


DISCLAIMER = "<i>מידע בלבד, לא ייעוץ השקעות</i>"


def vol_line(r):
    """Daily volatility flag from ATR as % of price."""
    if not r.get("atr") or not r.get("price"):
        return ""
    a = r["atr"] / r["price"] * 100
    tag = "🟢 רגועה" if a < 2.5 else ("🟡 רגילה" if a <= 5 else "🔴 משוגעת")
    return f"תנודתיות: {tag} (ATR {a:.1f}% ביום)\n"


def buy_msg(r, url):
    p = r["plan"]
    entry = (f"כניסה במחיר שוק: <b>{p['entry']}</b>" if p["entry_type"] == "NOW"
             else f"לימיט (המתן לתיקון): <b>{p['entry']}</b>")
    hits = [h["desc"] for h in r["buy_rules"] if h["hit"] and h["points"] > 0][:4]
    extra = ""
    if r.get("earnings"):
        d = r.get("earnings_days", 99)
        warn = "⚠️ " if d <= 7 else "📅 "
        extra += f"{warn}דוח רבעוני: {r['earnings']} (בעוד {d} ימים)" + (" — סיכון לפער מחיר מעבר לסטופ" if d <= 7 else "") + "\n"
    return (f"🟢 <b>{r['ticker']}</b> · איתות קנייה · ציון {r['buy_score']}\n"
            f"מחיר: {r['price']}{session_note(r)}\n{entry}\n"
            f"סטופ לוס: <b>{p['stop']}</b> (−{p['risk_pct']}%)\n"
            f"יעדים: {' / '.join(map(str, p['targets']))}\n"
            + vol_line(r) + "".join(f"• {h}\n" for h in hits)
            + extra + skipped_note(r["ticker"])
            + (f'<a href="{url}">לדשבורד</a>\n' if url else "") + DISCLAIMER)


STATE = BASE / "docs" / "notify_state.json"
TZ_IL = ZoneInfo("Asia/Jerusalem")


def fill_alerts(cur, st, url, max_per_day=3, days=14, near_pct=1.0):
    """🎯 The only trade alert: a BUY with a limit entry (pullback to SMA50) whose price has now reached
    the limit. Backtest (NASDAQ-100, 8y): same quality as the whole system (~47% win, +0.32R) with ~4 alerts
    a week, vs. ~8 alerts a week when alerting at signal time. At most max_per_day per day, best score first.
    A limit stays armed for `days` calendar days after the last BUY-limit signal (backtest: 10 trading days)."""
    now = datetime.now(TZ_IL)
    today = now.strftime("%Y-%m-%d")
    pend = st.setdefault("limits", {})
    sent = st.setdefault("fill_sent", {})
    if sent.get("day") != today:
        sent.clear()
        sent.update(day=today, tickers=[])
    weak = (cur.get("market") or {}).get("weak")
    res = {r["ticker"]: r for r in cur["results"]}
    for t, r in res.items():                       # arm / refresh limits from current BUY-limit signals
        p = r.get("plan") or {}
        if r["signal"] == "BUY" and p.get("entry_type") == "LIMIT" and not weak:
            pend[t] = dict(entry=p["entry"], stop=p["stop"], targets=p["targets"], risk_pct=p["risk_pct"],
                           score=r["buy_score"], since=today)
    for t in [t for t, x in pend.items() if (now.date() - datetime.strptime(x["since"], "%Y-%m-%d").date()).days > days]:
        del pend[t]
    if weak:
        return []
    hits = []
    for t, x in pend.items():
        r = res.get(t)
        if not r or t in sent["tickers"] or r.get("session") not in (None, "regular"):
            continue
        if r.get("earnings_days") is not None and 0 <= r["earnings_days"] <= 5:
            continue
        if x["stop"] < r["price"] <= x["entry"] * (1 + near_pct / 100):
            hits.append((r, x))
    room = max(0, max_per_day - len(sent["tickers"]))
    hits = sorted(hits, key=lambda h: (-h[1]["score"], h[0]["atr"] / h[0]["price"]))[:room]
    out = []
    for r, x in hits:
        sent["tickers"].append(r["ticker"])
        pend.pop(r["ticker"], None)
        tgt = x["targets"][0]
        out.append((r["ticker"],
            f"🎯 <b>{r['ticker']}</b>{_nm(r)} · הגיעה לנקודת הכניסה\n"
            f"מחיר עכשיו: <b>{r['price']}</b> · כניסה (לימיט): <b>{x['entry']}</b>\n"
            f"סטופ לוס: <b>{x['stop']}</b> (−{x['risk_pct']}%)\n"
            f"יעד 2R: <b>{tgt}</b> (+{(tgt / x['entry'] - 1) * 100:.1f}%)\n"
            + vol_line(r) + f"ציון: {x['score']} · השוק: QQQ מעל SMA200 ✓\n"
            + (f'<a href="{url}">לגרף בדשבורד</a>\n' if url else "") + DISCLAIMER,
            dict(r, plan=dict(r.get("plan") or {}, entry=x["entry"], stop=x["stop"]))))
    return out


def load_state():
    try:
        return json.load(open(STATE, encoding="utf-8"))
    except Exception:
        return {}


def save_state(st):
    json.dump(st, open(STATE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


def _nm(r):
    return f" ({r['name']})" if r.get("name") else ""


def blocked_alerts(cur, st, url, min_score=85):
    """🚧 stocks that score as BUY but are held back (weak market / earnings). Once per stock per 5 days."""
    # only the strongest – with a weak market there can be 100+ stocks above the buy threshold
    thr = max((cur.get("thresholds") or {}).get("buy", 75), int(min_score))
    today = datetime.now(TZ_IL).date()
    seen = st.setdefault("blocked_seen", {})
    now_blocked = [r for r in cur["results"] if r.get("blocked") and r["buy_score"] >= thr and r["signal"] != "BUY"]
    first = st.get("blocked_init") is None
    new = [r for r in now_blocked
           if r["ticker"] not in seen or (today - datetime.fromisoformat(seen[r["ticker"]]).date()).days >= 5]
    for r in now_blocked:
        if r in new:
            seen[r["ticker"]] = today.isoformat()
    for t in [t for t, d in seen.items() if (today - datetime.fromisoformat(d).date()).days > 30]:
        seen.pop(t)
    if first:
        st["blocked_init"] = today.isoformat()
        if not now_blocked:
            return []
        top = sorted(now_blocked, key=lambda r: -r["buy_score"])
        return [f"🚧 <b>קניות חסומות כרגע: {len(top)}</b>\nמניות עם ציון קנייה שמחכות שהמסנן יוסר:\n"
                + "\n".join(f"• {r['ticker']}{_nm(r)} · ציון {r['buy_score']}" for r in top[:15])
                + "\n<i>מידע לרשימת מעקב, לא איתות קנייה. מעכשיו תקבל התראה רק על מניה חדשה ברשימה</i>"]
    out = []
    for r in sorted(new, key=lambda r: -r["buy_score"]):
        p = r.get("plan") or {}
        out.append(f"🚧 <b>{r['ticker']}</b> · קנייה חסומה · ציון {r['buy_score']}\n"
                   f"מחיר {r['price']}" + (f" · כניסה {p['entry']} · סטופ {p['stop']}" if p.get("entry") else "")
                   + f"\nסיבה: {r['blocked']}\n<i>מידע לרשימת מעקב, לא איתות קנייה</i>")
    if len(out) > 5:
        out = [f"🚧 <b>{len(out)} מניות חדשות ברשימת הקניות החסומות</b>\n"
               + ", ".join(r["ticker"] for r in sorted(new, key=lambda r: -r["buy_score"]))
               + "\n<i>מידע לרשימת מעקב, לא איתות קנייה</i>" + (f'\n<a href="{url}">לדשבורד</a>' if url else "")]
    return out


def daily_digest(cur, st, url, force=False):
    """📋 one message a day, weekdays, first scan from 16:00 Israel time (before the US open)."""
    now = datetime.now(TZ_IL)
    key = now.date().isoformat()
    if not force and (now.weekday() > 4 or now.hour < 16 or st.get("digest_sent") == key):
        return None
    res = cur["results"]
    thr = cur.get("thresholds") or {}
    try:
        import market_calendar as mc
        special = mc.special_days(now.date(), 5)
    except Exception as e:
        print("calendar failed:", e, file=sys.stderr)
        special = []
    closed_today = [x for x in special if x[0] == now.date() and x[1] == "closed"]
    if closed_today:
        st["digest_sent"] = key
        nxt = [x for x in special if x[0] > now.date() and x[1] == "closed"]
        return mc.line(closed_today[0], now.date()) + ". אין היום עדכון יומי." + (
            "\n" + "\n".join(mc.line(x, now.date()) for x in nxt) if nxt else "")
    L = [f"📋 <b>עדכון יומי · סורק NASDAQ</b> · {now.strftime('%d/%m')}"]
    if special:
        L.append("\n".join(mc.line(x, now.date()) for x in special))
    if cur.get("market"):
        L.append(market_line(cur["market"]))
    top = sorted(res, key=lambda r: -r["buy_score"])[:5]
    lbl = {"BUY": "🟢", "WATCH": "🟡", "SELL": "🔴"}
    L.append("🏆 <b>הציונים הכי גבוהים:</b>\n" + "\n".join(
        f"{lbl.get(r['signal'], '⚪')} {r['ticker']}{_nm(r)} · {r['buy_score']}" + (" 🚧" if r.get("blocked") else "")
        for r in top))
    full_now = sorted({r["ticker"] for r in res if r.get("from_full")})
    full_old = set(st.get("digest_full") or [])
    fresh = [r for r in res if r.get("from_full") and r["ticker"] not in full_old and st.get("digest_full") is not None]
    if fresh:
        fresh.sort(key=lambda r: -r["buy_score"])
        L.append("🔎 <b>מועמדות חדשות מסריקת כל הנאסד\"ק:</b> "
                 + ", ".join(f"{r['ticker']} ({r['buy_score']})" for r in fresh[:8]))
    st["digest_full"] = full_now
    earn = sorted([r for r in res if r.get("earnings_days") is not None and 0 <= r["earnings_days"] <= 7
                   and r["buy_score"] >= thr.get("watch", 65)], key=lambda r: r["earnings_days"])
    if earn:
        L.append("📅 <b>דוחות השבוע (מניות עם ציון גבוה):</b> "
                 + ", ".join(f"{r['ticker']} בעוד {r['earnings_days']} ימים" for r in earn[:8]))
    nb = sum(1 for r in res if r.get("blocked") and r["buy_score"] >= thr.get("buy", 75))
    nbuy = sum(1 for r in res if r["signal"] == "BUY")
    L.append(f"🟢 בקנייה: {nbuy} · 🚧 חסומות: {nb} · 🟡 במעקב: {sum(1 for r in res if r['signal'] == 'WATCH')}")
    if url:
        L.append(f'<a href="{url}">לדשבורד</a>')
    st["digest_sent"] = key
    return "\n\n".join(L)


def _sector(t, cache):
    if t not in cache:
        try:
            import yfinance as yf
            cache[t] = yf.Ticker(t).info.get("sector") or "Unknown"
        except Exception:
            cache[t] = "Unknown"
    return cache[t]


def top_picks(cur, n=10, per_sector=3, now_only=False):
    """Best BUYs when the market filter lifts: by score, then 3-month strength vs QQQ; max 3 per sector."""
    try:
        cache = json.load(open(BASE / "docs" / "tracking.json", encoding="utf-8")).get("sectors", {})
    except Exception:
        cache = {}
    buys = sorted([r for r in cur["results"] if r["signal"] == "BUY" and r.get("plan")
                   and (not now_only or r["plan"].get("entry_type") == "NOW")],
                  key=lambda r: (-r["buy_score"], -(r.get("rs_pct") or -999)))
    picks, per, skipped = [], {}, 0
    for r in buys:
        if len(picks) >= n:
            break
        sec = _sector(r["ticker"], cache)
        if sec != "Unknown" and per.get(sec, 0) >= per_sector:
            skipped += 1
            continue
        per[sec] = per.get(sec, 0) + 1
        picks.append((r, sec))
    return picks, len(buys), skipped


def flip_now_message(cur, url, n=5):
    """Market filter lifted: one message with the top-n BUYs whose entry is now (limit stocks come later as 🎯)."""
    picks, total, _ = top_picks(cur, n=n, now_only=True)
    L = ["🐂 <b>מסנן השוק הוסר</b>\nQQQ עלה מעל ממוצע 200 הימים. איתותי הקנייה חוזרים לפעול.\n" + market_line(cur.get("market"))]
    rows = []
    for i, (r, sec) in enumerate(picks, 1):
        p = r["plan"]
        t = p["targets"][0]
        rows.append(f"{i}. <b>{r['ticker']}</b>{_nm(r)} · ציון {r['buy_score']}\n"
                    f"   כניסה עכשיו {p['entry']} · סטופ {p['stop']} (−{p['risk_pct']}%) · יעד {t} (+{(t / p['entry'] - 1) * 100:.1f}%)\n"
                    f"   " + vol_line(r).strip())
    L.append(f"<b>{len(rows)} המובילות שכבר בנקודת הכניסה:</b>\n" + "\n".join(rows) if rows
             else "אין כרגע מניה בקנייה שכבר בנקודת הכניסה.")
    L.append("שאר המניות מחכות לתיקון: כשאחת מהן תגיע לכניסה, תגיע התראת 🎯.\n"
             "סטופ אצל הברוקר מיד עם הכניסה." + (f'\n<a href="{url}">לדשבורד</a>' if url else ""))
    L.append(DISCLAIMER)
    return "\n\n".join(L), [r for r, _ in picks]


def flip_sizes(cur):
    """Private follow-up to the group's top-10 message: share counts for your account."""
    picks, _, _ = top_picks(cur)
    rows = []
    for r, _sec in picks:
        sz = sizing_line(r)
        if sz and "כמות" in sz:
            rows.append(f"• {r['ticker']}: " + sz.split("<b>כמות: ")[1].split("</b>")[0])
    return ("💰 <b>כמויות לפי התיק שלך (רק אליך)</b>\n" + "\n".join(rows)
            + "\n<i>כל כמות מחושבת לעסקה בנפרד. כל הרשימה יחד יכולה לעבור את גודל התיק</i>") if rows else ""


def flip_message(cur, url, personal=False):
    picks, total, skipped = top_picks(cur)
    m = cur.get("market") or {}
    L = [f"🐂 <b>מסנן השוק הוסר: {len(picks)} המועמדות המובילות</b>",
         f"<b>מה קרה:</b> QQQ עלה מעל ממוצע 200 הימים ({m.get('price')} מול {m.get('sma200')}). "
         f"מהיום המערכת שוב נותנת איתותי קנייה, ו־<b>{total}</b> מניות עברו לקנייה בבת אחת.",
         "<b>מה הרשימה הזו:</b> אי אפשר להיכנס לכולן. התיק מוגבל ל־10 עסקאות ול־3 מאותו סקטור, "
         f"אז אלה {len(picks)} המניות עם הציון הכי גבוה. בציון שווה קודמת המניה שעלתה יותר מ־QQQ ב־3 החודשים האחרונים."]
    rows, total_val = [], 0.0
    for i, (r, sec) in enumerate(picks, 1):
        p = r["plan"]
        row = (f"{i}. <b>{r['ticker']}</b>{_nm(r)} · ציון {r['buy_score']}"
               + (f" · {r['rs_pct']:+}% מול QQQ" if r.get("rs_pct") is not None else "")
               + f"\n   {'כניסה עכשיו' if p.get('entry_type') == 'NOW' else 'לימיט'} {p['entry']} · סטופ {p['stop']} · יעד {p['targets'][0]}"
               + (f" · {sec}" if sec != "Unknown" else ""))
        if personal:
            sz = sizing_line(r)
            if sz and "כמות" in sz:
                row += "\n   💰 " + sz.split("<b>כמות: ")[1].split("</b>")[0]
                total_val += int(sz.split("<b>כמות: ")[1].split(" ")[0].replace(",", "")) * p["entry"]
        rows.append(row)
    L.append("\n".join(rows) if rows else "אין כרגע מניות עם תוכנית כניסה.")
    try:
        acct = float(str(os.getenv("ACCOUNT_SIZE", "")).replace(",", "").replace("$", "") or 0)
    except ValueError:
        acct = 0
    if personal and acct and total_val > acct:
        L.append(f"💰 <b>שים לב:</b> הכמויות מחושבות לכל עסקה בנפרד. כל הרשימה יחד = ${total_val:,.0f}, "
                 f"פי {total_val / acct:.1f} מהתיק. בחר רק חלק מהמניות, לפי הסדר")
    L.append("<b>איך להשתמש:</b>\n"
             "• לא חייבים להיכנס לכולן ביום אחד. השוק רק התהפך, וזה יכול להתהפך בחזרה\n"
             "• לפני כל כניסה: להסתכל על הגרף בדשבורד ולוודא שאין דוח רבעוני השבוע\n"
             "• \"לימיט\" = לחכות שהמחיר ירד למחיר הכניסה. לא לרדוף אחרי המניה\n"
             "• סטופ אצל הברוקר מיד עם הכניסה")
    rest = total - len(picks)
    if rest > 0:
        L.append(f"עוד {rest} מניות בקנייה" + (f" (על {skipped} מהן דילגנו בגלל מגבלת הסקטור)" if skipped else "")
                 + " מופיעות בדשבורד" + (f': <a href="{url}">לדשבורד</a>' if url else ""))
    L.append(DISCLAIMER)
    return "\n\n".join(L)


def sizing_line(r):
    """Shares to buy for the user's own account (Secret ACCOUNT_SIZE). Sent only to the Secret chat, never logged."""
    try:
        acct = float(str(os.getenv("ACCOUNT_SIZE", "")).replace(",", "").replace("$", "") or 0)
    except ValueError:
        return ""
    p = r.get("plan") or {}
    if acct <= 0 or not p.get("entry") or not p.get("stop") or p["entry"] <= p["stop"]:
        return ""
    risk_pct = float(os.getenv("RISK_PCT") or 1)
    max_pos = float(os.getenv("MAX_POSITION_PCT") or 25)
    per_share = p["entry"] - p["stop"]
    shares = int(acct * risk_pct / 100 // per_share)
    capped = False
    if shares * p["entry"] > acct * max_pos / 100:
        shares, capped = int(acct * max_pos / 100 // p["entry"]), True
    if shares < 1:
        return "\n💰 הסכום בתיק קטן מדי למניה אחת בסיכון הזה"
    val, risk = shares * p["entry"], shares * per_share
    return (f"\n💰 <b>כמות: {shares:,} מניות</b> (≈${val:,.0f}, {val / acct * 100:.0f}% מהתיק)"
            f"\nהפסד עד הסטופ: ${risk:,.0f} ({risk / acct * 100:.1f}% מהתיק)"
            + (f"\n<i>הוגבל ל־{max_pos:.0f}% מהתיק בפוזיציה אחת</i>" if capped else ""))


def main(test=False):
    cfg = yaml.safe_load(open(BASE / "config.yaml", encoding="utf-8")).get("notify", {})
    token, chat = os.getenv("TELEGRAM_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if os.getenv("NTFY_TOPIC"):                      # ntfy takes precedence – simpler
        token, chat = "ntfy", os.getenv("NTFY_TOPIC")
    url = os.getenv("PAGES_URL", "")
    if token and token != "ntfy" and not chat:
        chat = discover_chat_id(token)
    if not token or not chat:
        print("NTFY_TOPIC / TELEGRAM_* not set – skipping alerts")
        return
    if test:
        send("✅ ההתראות של סורק NASDAQ מחוברות.", token, chat)
        print("test message sent")
        return

    path = BASE / "docs" / "results.json"
    if not path.exists():
        path = BASE / "results.json"
    cur = json.load(open(path, encoding="utf-8"))
    if os.getenv("GITHUB_EVENT_NAME") == "workflow_dispatch":
        list_chats(token)
        cnt = {k: sum(1 for r in cur["results"] if r["signal"] == k) for k in ("BUY", "WATCH", "SELL")}
        buys = ", ".join(r["ticker"] for r in cur["results"] if r["signal"] == "BUY") or "אין"
        send(f"✅ <b>סורק NASDAQ: סריקה ידנית הושלמה</b>\n"
             f"קנייה: {cnt['BUY']} · מעקב: {cnt['WATCH']} · מכירה: {cnt['SELL']}\n"
             f"מניות בקנייה: {buys}\n" + (market_line(cur.get("market")) + "\n" if cur.get("market") else "")
             + (f'<a href="{url}">לדשבורד</a>' if url else ""), token, chat, _expand=False)   # only to you
    prev = previous(url)
    flipped_up = False
    m_new, m_old = cur.get("market"), (prev or {}).get("market")
    if m_new and m_old and m_new["weak"] != m_old["weak"]:
        if m_new["weak"]:
            send("🐻 <b>מסנן השוק הופעל</b>\nQQQ ירד מתחת לממוצע 200 הימים. לא נכנסים לעסקאות חדשות עד שהמגמה תתהפך.\n"
                 + market_line(m_new), token, chat)
        elif not cfg.get("flip_top10", True):
            flipped_up = True
            msg, picks = flip_now_message(cur, url, int(cfg.get("flip_now_n", 5)))
            send(msg, token, chat)
            for r in picks:                                                    # share counts, only to you
                line = sizing_line(r)
                if line and "כמות" in line:
                    for c in [x.strip() for x in str(chat).split(",") if x.strip()]:
                        send(f"💰 <b>{r['ticker']}</b>: {line.strip()}", token, c, _expand=False)
        else:
            flipped_up = True
            try:
                personal_ids = [x.strip() for x in str(chat).split(",") if x.strip()]
                if group_id():
                    send(flip_message(cur, url), token, chat)                  # → the group
                    sz = flip_sizes(cur)
                    if sz:
                        for c in personal_ids:                                  # your share counts, only to you
                            send(sz, token, c, _expand=False)
                else:
                    for c in personal_ids:
                        send(flip_message(cur, url, personal=True), token, c, _expand=False)
                    for c in extra_chat_ids():
                        if c not in personal_ids:
                            send(flip_message(cur, url), token, c, _expand=False)
            except Exception as e:
                print("flip message failed:", e, file=sys.stderr)
                send("🐂 <b>מסנן השוק הוסר!</b>\nQQQ עלה מעל ממוצע 200 הימים. איתותי קנייה חוזרים לפעול.\n"
                     + market_line(m_new), token, chat)
    ds_new, ds_old = (cur.get("data_source") or {}).get("backup"), ((prev or {}).get("data_source") or {}).get("backup")
    if prev is not None and bool(ds_new) != bool(ds_old):
        send(f"⚠️ <b>Yahoo לא זמין</b>: הנתונים הגיעו ממקור גיבוי ({ds_new}). המחירים הם מחירי סגירה יומיים, בלי פרה ואפטר."
             if ds_new else "✅ <b>Yahoo חזר לפעול</b>: הנתונים שוב מגיעים מהמקור הרגיל.", token, chat, _expand=False)
    st = load_state()
    try:
        extra_msgs = blocked_alerts(cur, st, url, cfg.get("blocked_min_score", 85)) if cfg.get("blocked_alerts", True) else []
        dg = daily_digest(cur, st, url, force=os.getenv("FORCE_DIGEST") == "1") if cfg.get("daily_digest", True) else None
        if dg:
            extra_msgs.append(dg)
        for m in extra_msgs:
            send(m, token, chat)
        if cfg.get("fill_alerts", False):
            personal_ids = [x.strip() for x in str(chat).split(",") if x.strip()]
            for tk, m, rr in fill_alerts(cur, st, url, int(cfg.get("fill_max_per_day", 3))):
                send(m, token, chat)
                line = sizing_line(rr)
                if line and "כמות" in line:
                    for c in personal_ids:                         # share count, only to you
                        send(f"💰 <b>{tk}</b>: {line.strip()}", token, c, _expand=False)
        save_state(st)
    except Exception as e:
        print("blocked/digest failed:", e, file=sys.stderr)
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

    buys = [m for m in msgs if m.startswith("🟢")]
    if flipped_up:
        buys = []   # already covered by the top-10 message
    others = [m for m in msgs if not m.startswith("🟢")]
    if len(buys) > 5:  # many changes at once (weight change / market move) → one summary message
        names = [m.split("<b>")[1].split("</b>")[0] for m in buys]
        buys = [f"🟢 <b>{len(names)} מניות עברו לקנייה</b>\n{', '.join(names)}\n"
                f"הרבה מעברים בבת אחת, כנראה בגלל שינוי בהגדרות או תזוזה חדה בשוק.\n"
                + (f'<a href="{url}">לפרטים בדשבורד</a>\n' if url else "") + DISCLAIMER]
    personal = [x.strip() for x in str(chat).split(",") if x.strip()]
    for m in others:
        send(m, token, chat)
    sized = {r["ticker"]: r for r in cur["results"]}
    for m in buys:
        tk = m.split("<b>")[1].split("</b>")[0] if "<b>" in m else ""
        line = sizing_line(sized[tk]) if tk in sized else ""
        if not line:
            send(m, token, chat)
            continue
        if group_id():
            send(m, token, chat)                                                 # → the group
            for c in personal:                                                   # share count, only to you
                send(f"💰 <b>{tk}</b>: {line.strip()}", token, c, _expand=False)
            continue
        # with position size → only to you; the same alert without it → to everyone else
        for c in personal:
            send(m.replace("\n<a href", line + "\n<a href", 1) if "\n<a href" in m else m + line, token, c, _expand=False)
        for c in extra_chat_ids():
            if c not in personal:
                send(m, token, c, _expand=False)
    print(f"sent {len(others) + len(buys)} alerts")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", action="store_true")
    main(ap.parse_args().test)
