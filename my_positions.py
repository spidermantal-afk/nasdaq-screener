"""Alerts on the trades you actually made (not the live-tracking simulation).

The positions are kept in the MY_POSITIONS Secret on GitHub – private, not shown in the public repo or the dashboard.
Format: one line per trade:  TICKER  ENTRY_PRICE  STOP  [SHARES]
    NVDA 180.5 168
    MSFT 430 405 20

Alerts (each one once per trade):
  ⚠️ near the stop   🛑 stop hit (on a close)   📈 +1R (consider moving the stop to entry)
  🎯 2R target hit   ↩️ close below SMA50 after +1R   🔴 sell signal in the scan   📅 report within 5 days
A manual run (Run workflow) also sends a summary of every position with its current profit/loss.
"""
import hashlib
import json
import os
import sys
from pathlib import Path

BASE = Path(__file__).parent
STATE = BASE / "docs" / "my_state.json"   # holds only hashed keys and flags, no stock names


def parse(text):
    out = []
    for line in (text or "").replace(",", " ").splitlines():
        p = line.split()
        if len(p) < 3 or line.strip().startswith("#"):
            continue
        try:
            out.append(dict(ticker=p[0].upper(), entry=float(p[1]), stop=float(p[2]),
                            shares=float(p[3]) if len(p) > 3 else None))
        except ValueError:
            print("a line in MY_POSITIONS is not in the format TICKER ENTRY STOP [SHARES]", file=sys.stderr)
    return out


def key(p):
    return hashlib.sha256(f'{p["ticker"]}|{p["entry"]}|{p["stop"]}'.encode()).hexdigest()[:12]


def earnings_days(ticker):
    try:
        import pandas as pd
        import yfinance as yf
        cal = yf.Ticker(ticker).calendar or {}
        ed = cal.get("Earnings Date") if isinstance(cal, dict) else None
        if ed:
            d = pd.Timestamp(ed[0] if isinstance(ed, (list, tuple)) else ed)
            days = (d - pd.Timestamp.now().normalize()).days
            return days, str(d.date())
    except Exception:
        pass
    return None, None


def main():
    pos = parse(os.getenv("MY_POSITIONS"))
    if not pos:
        print("MY_POSITIONS is empty – nothing to track")
        return
    from tracker import fetch
    bars = fetch(sorted({p["ticker"] for p in pos}))
    res = {}
    rp = BASE / "docs" / "results.json"
    if rp.exists():
        res = {r["ticker"]: r for r in json.load(open(rp, encoding="utf-8"))["results"]}
    state = json.load(open(STATE, encoding="utf-8")) if STATE.exists() else {}

    msgs, summary = [], []
    for p in pos:
        t, df = p["ticker"], bars.get(p["ticker"])
        if df is None or df.empty:
            summary.append(f"• {t}: אין נתונים (בדוק את הסימול)")
            continue
        k = key(p)
        st = state.setdefault(k, {"sent": []})
        sent = st["sent"]
        px = float(df["Close"].iloc[-1])
        sma50 = float(df["Close"].rolling(50).mean().iloc[-1])
        risk = p["entry"] - p["stop"]
        if risk <= 0:
            summary.append(f"• {t}: הסטופ ({p['stop']}) לא מתחת למחיר הכניסה ({p['entry']}), בדוק את השורה")
            continue
        r_now = (px - p["entry"]) / risk
        pct = (px / p["entry"] - 1) * 100
        st["max_r"] = max(st.get("max_r", r_now), r_now)
        pl = f" · {(px - p['entry']) * p['shares']:+,.0f}$" if p.get("shares") else ""
        line = f"כניסה {p['entry']} · עכשיו {px:.2f} · סטופ {p['stop']} · {r_now:+.2f}R ({pct:+.1f}%){pl}"
        summary.append(f"• <b>{t}</b>: {line}")

        def once(tag, text):
            if tag not in sent:
                sent.append(tag)
                msgs.append(f"{text}\n{line}")

        if px <= p["stop"]:
            once("stop", f"🛑 <b>{t}</b> (העסקה שלך) · המחיר ירד לסטופ. אם אין פקודת סטופ אצל הברוקר, זה הזמן לצאת")
        elif px - p["stop"] <= 0.25 * risk:
            once("near_stop", f"⚠️ <b>{t}</b> (העסקה שלך) · מתקרבת לסטופ")
        if r_now >= 2:
            once("target", f"🎯 <b>{t}</b> (העסקה שלך) · הגיעה ליעד 2R. שקול מימוש, מלא או חלקי")
        elif r_now >= 1:
            once("plus1r", f"📈 <b>{t}</b> (העסקה שלך) · רווח של 1R. שקול להזיז את הסטופ לנקודת הכניסה ({p['entry']})")
        if st["max_r"] >= 1 and px < sma50:
            once("sma50", f"↩️ <b>{t}</b> (העסקה שלך) · נסגרה מתחת ל־SMA50 ({sma50:.2f}) אחרי רווח. לפי השיטה, זה איתות יציאה")
        r = res.get(t)
        if r and r["signal"] == "SELL":
            once("sell", f"🔴 <b>{t}</b> (העסקה שלך) · איתות מכירה בסריקה (ציון מכירה {r['sell_score']})")
        days, ed = earnings_days(t)
        if days is not None and 0 <= days <= 5:
            once(f"earn{ed}", f"📅 <b>{t}</b> (העסקה שלך) · דוח רבעוני בעוד {days} ימים ({ed}). סיכון לפער מחיר מעבר לסטופ")

    live = {key(p) for p in pos}
    state = {k: v for k, v in state.items() if k in live}   # positions removed from the list → cleared
    STATE.parent.mkdir(parents=True, exist_ok=True)
    json.dump(state, open(STATE, "w", encoding="utf-8"))

    if os.getenv("GITHUB_EVENT_NAME") == "workflow_dispatch":
        msgs.insert(0, "💼 <b>העסקאות שלך</b>\n" + "\n".join(summary))
    # no details in the log: in a public repo the Actions logs are public
    print(f"tracked {len(pos)} personal positions · alerts: {len(msgs)}")
    if msgs:
        import notify
        token, chat = os.getenv("TELEGRAM_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
        if token and not chat:
            chat = notify.discover_chat_id(token)
        if token and chat:
            # personal alerts – to the Secret's recipient only, not to extra_chat_ids
            for m in msgs:
                notify.send(m, token, chat, _expand=False)


if __name__ == "__main__":
    main()
