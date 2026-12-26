"""Live tracking (forward test) – records every BUY signal from now on and follows what actually happened.

Each run (after the scan):
  1. A stock that turned BUY with no active position → new record (NOW = filled at the price at signal time,
     LIMIT = waiting to be filled, up to 10 trading days).
  2. Every active record is checked against daily bars after the entry date, with the same rules as the backtest:
     stop loss / 2R target / close below SMA50 after +1R / 60 trading days at most.
  3. The file is saved to docs/tracking.json (committed to the repo, so history is kept).
No money is involved – this is a paper simulation only.
"""
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

BASE = Path(__file__).parent
TRACK = BASE / "docs" / "tracking.json"
RESULTS = BASE / "docs" / "results.json"
LIMIT_DAYS, MAX_HOLD = 10, 60
ACTIVE = ("PENDING", "OPEN")
TZ = ZoneInfo("Asia/Jerusalem")


def now():
    return datetime.now(TZ).strftime("%Y-%m-%d %H:%M")


def load():
    if TRACK.exists():
        return json.load(open(TRACK, encoding="utf-8"))
    return {"started": now(), "positions": []}


def fetch(tickers):
    """Daily bars for 6 months, with today's partial bar from hourly data."""
    import yfinance as yf
    if not tickers:
        return {}
    raw = yf.download(tickers, period="6mo", interval="1d", group_by="ticker",
                      auto_adjust=True, threads=True, progress=False)
    out = {}
    for t in tickers:
        try:
            df = raw[t] if len(tickers) > 1 else raw
            if isinstance(df.columns, pd.MultiIndex):
                df.columns = df.columns.get_level_values(-1)
            df = df.dropna(subset=["Close"])
            df.index = pd.DatetimeIndex(df.index).tz_localize(None)
            out[t] = df
        except Exception:
            pass
    try:  # same live price as the scan (hourly bars incl. extended/overnight hours)
        import yaml
        from scanner import patch_live_prices
        patch_live_prices(out, yaml.safe_load(open(BASE / "config.yaml", encoding="utf-8")))
    except Exception as e:
        print("live price patch failed:", e, file=sys.stderr)
    return out


def evaluate(p, df):
    """Updates a single record against the bars. Returns an event (str) if the status changed, else None."""
    sma50 = df["Close"].rolling(50).mean()
    sig_day = pd.Timestamp(p["signal_date"])
    after = df[df.index > sig_day]
    p["last_price"] = round(float(df["Close"].iloc[-1]), 2)
    p["updated"] = now()

    # ---- limit fill ----
    if p["status"] == "PENDING":
        window = after.iloc[:LIMIT_DAYS]
        hit = window[window["Low"] <= p["entry"]]
        if len(hit):
            d = hit.index[0]
            p.update(status="OPEN", fill_date=str(d.date()),
                     fill=round(float(min(hit["Open"].iloc[0], p["entry"])), 2))
            event = "filled"
        elif len(after) >= LIMIT_DAYS:
            p.update(status="EXPIRED", exit_date=str(after.index[LIMIT_DAYS - 1].date()), r=0.0)
            return "expired"
        else:
            return None
    else:
        event = None

    # ---- position management ----
    fill, stop = p["fill"], p["stop"]
    risk = fill - stop
    if risk <= 0:
        p.update(status="INVALID")
        return "invalid"
    target = fill + 2 * risk
    bars = df[df.index >= pd.Timestamp(p["fill_date"])]
    armed = p.get("armed", False)
    fill_day = pd.Timestamp(p["fill_date"])
    for n, (d, b) in enumerate(bars.iterrows()):
        if d.normalize() == fill_day:
            # entry day: we can't tell the order of moves inside the bar, so be conservative –
            # a stop touched on the day of entry counts as a loss; target/SMA50 only from the next day
            if b["Low"] <= stop:
                p.update(status="LOSS", exit_date=str(d.date()), exit=round(float(stop), 2), reason="סטופ (ביום הכניסה)")
                break
            continue
        n -= 1 if bars.index[0].normalize() == fill_day else 0
        if b["Low"] <= stop:
            px = min(b["Open"], stop)
            p.update(status="LOSS", exit_date=str(d.date()), exit=round(float(px), 2), reason="סטופ")
            break
        if b["High"] >= target:
            px = max(b["Open"], target)
            p.update(status="WIN", exit_date=str(d.date()), exit=round(float(px), 2), reason="יעד 2R")
            break
        if b["High"] >= fill + risk:
            armed = True
        if armed and b["Close"] < sma50.loc[d]:
            p.update(status="EXIT", exit_date=str(d.date()), exit=round(float(b["Close"]), 2), reason="מתחת SMA50")
            break
        if n + 1 >= MAX_HOLD:
            p.update(status="EXIT", exit_date=str(d.date()), exit=round(float(b["Close"]), 2), reason="60 ימים")
            break
    p["armed"] = armed
    if p["status"] in ("WIN", "LOSS", "EXIT"):
        p["r"] = round((p["exit"] - fill) / risk, 2)
        p["pct"] = round((p["exit"] / fill - 1) * 100, 2)
        return p["status"].lower()
    p["open_r"] = round((p["last_price"] - fill) / risk, 2)
    p["open_pct"] = round((p["last_price"] / fill - 1) * 100, 2)
    warned = p.setdefault("warned", [])
    lp = p["last_price"]
    if "near_stop" not in warned and lp - stop <= 0.25 * risk:
        warned.append("near_stop")
        return event or "near_stop"
    if "plus1r" not in warned and armed:
        warned.append("plus1r")
        return event or "plus1r"
    if "near_target" not in warned and target - lp <= 0.25 * risk:
        warned.append("near_target")
        return event or "near_target"
    return event


def summary(pos):
    closed = [p for p in pos if p["status"] in ("WIN", "LOSS", "EXIT")]
    r = [p["r"] for p in closed]
    gains, losses = sum(x for x in r if x > 0), -sum(x for x in r if x < 0)
    return dict(signals=len(pos),
                pending=sum(p["status"] == "PENDING" for p in pos),
                open=sum(p["status"] == "OPEN" for p in pos),
                closed=len(closed), expired=sum(p["status"] == "EXPIRED" for p in pos),
                win_rate=round(sum(x > 0 for x in r) / len(r) * 100, 1) if r else None,
                avg_r=round(sum(r) / len(r), 2) if r else None, total_r=round(sum(r), 2),
                profit_factor=round(gains / losses, 2) if losses else None,
                open_r=round(sum(p.get("open_r", 0) for p in pos if p["status"] == "OPEN"), 2))


def sector_of(ticker, cache):
    if ticker not in cache:
        try:
            import yfinance as yf
            cache[ticker] = yf.Ticker(ticker).info.get("sector") or "Unknown"
        except Exception:
            cache[ticker] = "Unknown"
    return cache[ticker]


def cross_alerts(data, res):
    """🌟 Golden cross (SMA50 crosses above SMA200) in every scanned stock, and golden/death cross in QQQ.
    Based on a state change between runs; a stock that 'flaps' around the cross is alerted at most once per 10 days."""
    st = data.setdefault("cross", {"state": {}, "alerted": {}})
    first = not st["state"]
    today = datetime.now(TZ).strftime("%Y-%m-%d")
    cutoff = (datetime.now(TZ) - pd.Timedelta(days=10)).strftime("%Y-%m-%d")
    msgs = []

    def check(tk, s50, s200):
        if s50 is None or s200 is None or s50 != s50 or s200 != s200:
            return None
        new = "up" if s50 > s200 else "down"
        old = st["state"].get(tk)
        st["state"][tk] = new
        if first or old is None or old == new or st["alerted"].get(tk, "") >= cutoff:
            return None
        st["alerted"][tk] = today
        return new

    # QQQ – the whole market
    try:
        import yfinance as yf
        q = yf.download("QQQ", period="2y", interval="1d", auto_adjust=True, progress=False)
        if isinstance(q.columns, pd.MultiIndex):
            q.columns = q.columns.get_level_values(0)
        c = q["Close"].dropna()
        s50, s200 = float(c.rolling(50).mean().iloc[-1]), float(c.rolling(200).mean().iloc[-1])
        ev = check("QQQ", s50, s200)
        if ev == "up":
            msgs.append(f"🌟🌟 <b>צלב זהב ב־QQQ, כל השוק</b>\nSMA50 ({s50:.2f}) חצה מעל SMA200 ({s200:.2f}). "
                        f"זה סימן לשינוי מגמה בשוק כולו.\nמסנן השוק הדובי יוסר כשהמחיר עצמו יעלה מעל SMA200, ואז הקניות יחזרו.")
        elif ev == "down":
            msgs.append(f"💀 <b>צלב מוות ב־QQQ, כל השוק</b>\nSMA50 ({s50:.2f}) ירד מתחת ל־SMA200 ({s200:.2f}). "
                        f"השוק עובר למגמה יורדת, וזה זמן לזהירות.")
    except Exception as e:
        print("QQQ cross check failed:", e, file=sys.stderr)

    # every stock in the scan
    lab = {"BUY": "קנייה", "WATCH": "מעקב", "SELL": "מכירה", "NONE": "ללא איתות"}
    for r in res.get("results", []):
        if check(r["ticker"], r.get("sma50"), r.get("sma200")) == "up":
            line = (f"🌟 <b>צלב זהב: {r['ticker']}</b>\nSMA50 ({r['sma50']}) חצה מעל SMA200 ({r['sma200']}) · מחיר {r['price']}"
                    f"\n📊 ציון {r['buy_score']} · {lab.get(r['signal'], r['signal'])}")
            if r.get("blocked"):
                line += f"\n⏸️ {r['blocked']}"
            if r.get("plan") and r["signal"] == "BUY":
                line += f"\nכניסה {r['plan']['entry']} · סטופ {r['plan']['stop']}"
            else:
                line += "\n<i>ℹ️ מידע לרשימת מעקב, לא איתות קנייה</i>"
            msgs.append(line)
    if first:
        print(f"cross: first run – saved the state of {len(st['state'])} stocks, no alerts")
    return msgs


def main():
    import yaml
    pcfg = (yaml.safe_load(open(BASE / "config.yaml", encoding="utf-8")).get("portfolio") or {})
    max_open, max_sector = int(pcfg.get("max_open", 10)), int(pcfg.get("max_per_sector", 3))
    data = load()
    sectors = data.setdefault("sectors", {})
    pos = data["positions"]
    res = json.load(open(RESULTS, encoding="utf-8"))
    active = {p["ticker"] for p in pos if p["status"] in ACTIVE}
    last_day = {}  # no re-entry into the same stock on a day that already had a signal/exit (same as the backtest)
    for p in pos:
        d = max(p["signal_date"], p.get("exit_date") or "")
        last_day[p["ticker"]] = max(last_day.get(p["ticker"], ""), d)

    # 1. new signals – highest score first, within the portfolio limits
    new, skipped = [], []
    cands = sorted([r for r in res["results"] if r["signal"] == "BUY" and r["ticker"] not in active
                    and r.get("plan") and last_day.get(r["ticker"], "") < r["date"]],
                   key=lambda r: -r["buy_score"])
    act = [p for p in pos if p["status"] in ACTIVE]
    for r in cands:
        sec = sector_of(r["ticker"], sectors)
        n_sec = sum(1 for p in act if sectors.get(p["ticker"]) == sec) if sec != "Unknown" else 0
        if len(act) >= max_open:
            skipped.append(dict(ticker=r["ticker"], reason=f"התיק מלא ({len(act)}/{max_open} עסקאות פתוחות או ממתינות)"))
            continue
        if sec != "Unknown" and n_sec >= max_sector:
            skipped.append(dict(ticker=r["ticker"], reason=f"כבר יש {n_sec} עסקאות בסקטור {sec} (מקסימום {max_sector})"))
            continue
        pl = r["plan"]
        rec = dict(id=f'{r["ticker"]}-{r["date"]}-{len(pos)}', ticker=r["ticker"], signal_time=now(),
                   signal_date=r["date"], score=r["buy_score"], entry_type=pl["entry_type"],
                   entry=pl["entry"], stop=pl["stop"], targets=pl["targets"], status="PENDING")
        if pl["entry_type"] == "NOW":
            rec.update(status="OPEN", fill=pl["entry"], fill_date=r["date"])
        rec["sector"] = sec
        if r.get("risk"):   # AI analyst verdict – recorded so its red flags can be measured later
            rec["risk_flag"], rec["risk_note"] = r["risk"]["flag"], r["risk"]["note"]
        pos.append(rec)
        act.append(rec)
        new.append(rec["ticker"])

    # 2. update active positions
    events = []
    tick = sorted({p["ticker"] for p in pos if p["status"] in ACTIVE})
    bars = fetch(tick)
    for p in pos:
        if p["status"] in ACTIVE and p["ticker"] in bars:
            ev = evaluate(p, bars[p["ticker"]])
            if ev in ("win", "loss", "exit", "filled", "expired", "near_stop", "plus1r", "near_target"):
                events.append((ev, p))

    for p in pos:  # fill in a sector for older records too (one call per stock, then cached)
        if p["status"] in ACTIVE and p["ticker"] not in sectors:
            sector_of(p["ticker"], sectors)
    cmsgs = cross_alerts(data, res)
    wk = None
    try:
        wk = weekly(data, res, force=os.getenv("FORCE_WEEKLY") == "1")
    except Exception as e:
        print("weekly summary failed:", e, file=sys.stderr)
    data.update(updated=now(), summary=summary(pos), positions=pos, skipped_now=skipped)
    TRACK.parent.mkdir(parents=True, exist_ok=True)
    json.dump(data, open(TRACK, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"skipped: {[(s['ticker'], s['reason']) for s in skipped]}")
    print(f"new: {new} · events: {[(e, p['ticker']) for e, p in events]} · {data['summary']}")
    # config.yaml → notify: tracking_alerts: false  →  paper-trade updates are tracked and shown in the
    # dashboard / weekly summary, but not sent to Telegram
    ncfg = (yaml.safe_load(open(BASE / "config.yaml", encoding="utf-8")).get("notify") or {})
    if ncfg.get("tracking_alerts", True):
        alert(events)
    elif events:
        print(f"tracking alerts muted ({len(events)} events)")
    send_plain(cmsgs)
    if wk:
        send_plain([wk])


def weekly(data, res, force=False):
    """Weekly summary message – once a week, on Saturday (or Sunday if Saturday was missed)."""
    from datetime import timedelta
    t = datetime.now(TZ)
    key = "%d-W%02d" % t.isocalendar()[:2]
    if not force and (t.weekday() not in (5, 6) or data.get("weekly_sent") == key):
        return None
    since = (t - timedelta(days=7)).strftime("%Y-%m-%d")
    pos = data["positions"]
    try:
        import notify
        mline = notify.market_line(res.get("market"))
    except Exception:
        mline = ""
    new = [p for p in pos if p["signal_date"] >= since]
    closed = [p for p in pos if p["status"] in ("WIN", "LOSS", "EXIT") and (p.get("exit_date") or "") >= since]
    expired = [p for p in pos if p["status"] == "EXPIRED" and (p.get("exit_date") or "") >= since]
    op = sorted([p for p in pos if p["status"] == "OPEN" and p.get("open_r") is not None], key=lambda p: -p["open_r"])
    s = summary(pos)
    L = [f"📅 <b>סיכום שבועי · סורק NASDAQ</b>\n{since} עד {t.strftime('%Y-%m-%d')}"]
    if mline:
        L.append(mline)
    L.append(f"🆕 איתותי קנייה חדשים השבוע: <b>{len(new)}</b>" + (f" ({', '.join(p['ticker'] for p in new[:12])})" if new else ""))
    if closed:
        L.append("✅ נסגרו השבוע:\n" + "\n".join(
            f"• {p['ticker']} {p['r']:+}R ({p['pct']:+}%) · {p.get('reason', '')}" for p in closed[:12]))
    else:
        L.append("✅ לא נסגרו עסקאות השבוע")
    if expired:
        L.append(f"⌛ לימיט שבוטל (לא הגיע למחיר): {', '.join(p['ticker'] for p in expired)}")
    if op:
        L.append(f"📂 פתוחות עכשיו: <b>{len(op)}</b> · R פתוח {s['open_r']:+}\n"
                 f"   הכי טובה: {op[0]['ticker']} {op[0]['open_r']:+}R · הכי חלשה: {op[-1]['ticker']} {op[-1]['open_r']:+}R")
    if s["closed"]:
        L.append(f"📊 <b>מצטבר מאז {str(data.get('started', ''))[:10]}</b>: {s['closed']} סגורות · הצלחה {s['win_rate']}% · "
                 f"R ממוצע {s['avg_r']:+} · סה\"כ {s['total_r']:+}R" + (f" · PF {s['profit_factor']}" if s["profit_factor"] else ""))
        if s["closed"] < 30:
            L.append(f"<i>עדיין מוקדם לשפוט: יש {s['closed']} עסקאות סגורות, וצריך בערך 30</i>")
    else:
        L.append("📊 עדיין אין עסקאות סגורות במעקב החי")
    watch = sorted([r for r in res.get("results", []) if r["signal"] == "WATCH"], key=lambda r: -r["buy_score"])[:3]
    if watch:
        L.append("🟡 הכי קרובות לקנייה: " + ", ".join(f"{r['ticker']} ({r['buy_score']})" for r in watch))
    try:
        import market_calendar as mc
        nxt = mc.special_days(t.date() + timedelta(days=(7 - t.weekday()) % 7 or 7), 7)  # next Mon–Fri
        if nxt:
            L.append("🗓️ <b>בשבוע הבא:</b>\n" + "\n".join(mc.line(x, t.date()) for x in nxt))
    except Exception as e:
        print("calendar failed:", e, file=sys.stderr)
    url = os.getenv("PAGES_URL", "")
    if url:
        L.append(f'🔗 <a href="{url}">לדשבורד</a>')
    data["weekly_sent"] = key
    return "\n\n".join(L)


def send_plain(msgs):
    if not msgs:
        return
    try:
        import notify
        token, chat = os.getenv("TELEGRAM_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
        if token and not chat:
            chat = notify.discover_chat_id(token)
        if not token or not chat:
            return
        if len(msgs) > 6:  # many at once → one summary message
            names = [m.split("צלב זהב: ")[1].split("</b>")[0] for m in msgs if "צלב זהב: " in m]
            others = [m for m in msgs if "צלב זהב: " not in m]
            msgs = others + [f"🌟 <b>צלב זהב ב־{len(names)} מניות</b>\n" + ", ".join(names) + "\nפרטים בדשבורד"]
        for m in msgs:
            notify.send(m, token, chat)
    except Exception as e:
        print("cross alert failed:", e, file=sys.stderr)


def alert(events):
    """Telegram message when a tracked trade closes or a limit gets filled."""
    if not events:
        return
    try:
        import notify
        token, chat = os.getenv("TELEGRAM_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
        if token and not chat:
            chat = notify.discover_chat_id(token)
        if not token or not chat:
            return
        icon = {"win": "🎯", "loss": "🛑", "exit": "↩️", "filled": "📥", "expired": "⌛",
                "near_stop": "⚠️", "plus1r": "📈", "near_target": "🔔"}
        text = {"win": "הגיעה ליעד", "loss": "נעצרה בסטופ", "exit": "יצאה", "filled": "פקודת הלימיט בוצעה",
                "expired": "הלימיט לא בוצע תוך 10 ימים, האיתות בוטל",
                "near_stop": "מתקרבת לסטופ",
                "plus1r": "הגיעה לרווח של 1R: מכאן יציאה בסגירה מתחת ל-SMA50, ושקול להזיז את הסטופ לנקודת הכניסה",
                "near_target": "מתקרבת ליעד 2R"}
        for ev, p in events[:10]:
            line = f'{icon[ev]} <b>{p["ticker"]}</b> (מעקב חי) · {text[ev]}'
            if ev in ("win", "loss", "exit"):
                line += f'\nכניסה {p["fill"]} → יציאה {p["exit"]} · {p["r"]:+}R ({p["pct"]:+}%)'
                if p.get("reason"):
                    line += f' · {p["reason"]}'
            elif ev in ("near_stop", "plus1r", "near_target"):
                line += f'\nכניסה {p["fill"]} · מחיר עכשיו {p["last_price"]} · סטופ {p["stop"]} · יעד {p["targets"][0]} · {p["open_r"]:+}R'
            elif ev == "filled":
                line += f'\nכניסה {p["fill"]} · סטופ {p["stop"]} · יעד {p["targets"][0]}'
            notify.send(line, token, chat)
    except Exception as e:
        print("alert failed:", e, file=sys.stderr)


if __name__ == "__main__":
    main()
