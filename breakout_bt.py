"""
Breakout backtest – tests a breakout entry on 3 years of history before it is used for alerts.

Signal (day t, on the close):
  B52: close above the highest high of the previous 252 days (new 52-week high)
  B20: close above the highest high of the previous 20 days
  both need: volume >= 1.5x the 50-day average, close > SMA200, SMA50 > SMA200
Trade: entry at the next day's open; stop = entry - 2 ATR (at most 8%); target 2R;
       after +1R exit on a close below SMA50; at most 60 days. Cost 0.1% per trade.
Market filter variant: no new entries while QQQ is below its SMA200 (same as the main system).

python breakout_bt.py --universe ndx100|full
"""
import argparse
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

from scanner import download, load_universe

BASE = Path(__file__).parent
COST = 0.1
MAX_HOLD = 60


def atr(df, n=14):
    h, l, c = df["High"], df["Low"], df["Close"]
    tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False).mean()


def signals(df, kind):
    c, h, v = df["Close"], df["High"], df["Volume"]
    s50, s200 = c.rolling(50).mean(), c.rolling(200).mean()
    look = 252 if kind == "B52" else 20
    prev_high = h.shift(1).rolling(look).max()
    vol_ok = v >= 1.5 * v.shift(1).rolling(50).mean()
    sig = (c > prev_high) & vol_ok & (c > s200) & (s50 > s200)
    return sig.fillna(False), s50


def simulate(t, df, kind, weak):
    sig, s50 = signals(df, kind)
    a = atr(df)
    o, h, l, c = (df[k].values for k in ("Open", "High", "Low", "Close"))
    idx = df.index
    trades, i, n = [], 0, len(df)
    sv = sig.values
    while i < n - 1:
        if not sv[i] or i < 220:
            i += 1
            continue
        e = i + 1
        entry = o[e]
        if not np.isfinite(entry) or entry <= 0:
            i += 1
            continue
        risk = min(2 * a.values[i], entry * 0.08)
        stop, target = entry - risk, entry + 2 * risk
        armed, exit_px, reason, j = False, None, None, e
        for j in range(e, min(n, e + MAX_HOLD)):
            if l[j] <= stop:
                exit_px, reason = min(o[j], stop) if j > e else stop, "stop"
                break
            if h[j] >= target:
                exit_px, reason = max(o[j], target) if j > e else target, "target"
                break
            if h[j] >= entry + risk:
                armed = True
            if armed and c[j] < s50.values[j]:
                exit_px, reason = c[j], "sma50"
                break
        if exit_px is None:
            exit_px, reason = c[j], ("60d" if j - e + 1 >= MAX_HOLD else "open")
        r = (exit_px - entry) / risk - (entry * COST / 100) / risk
        trades.append(dict(t=t, date=str(idx[i].date()), r=round(float(r), 3), reason=reason,
                           weak=bool(weak.get(idx[i], False)), days=int(j - e + 1)))
        i = j + 1   # one trade at a time per stock
    return trades


def stats(tr):
    if not tr:
        return dict(trades=0)
    r = np.array([x["r"] for x in tr])
    eq = np.cumsum(r)
    dd = float(np.max(np.maximum.accumulate(eq) - eq)) if len(eq) else 0
    pos, neg = r[r > 0].sum(), -r[r < 0].sum()
    return dict(trades=len(r), win_rate=round(float((r > 0).mean() * 100), 1), avg_r=round(float(r.mean()), 3),
                total_r=round(float(r.sum()), 1), profit_factor=round(float(pos / neg), 2) if neg else None,
                max_dd_r=round(dd, 1))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--universe", default="ndx100")
    a = ap.parse_args()
    cfg = yaml.safe_load(open(BASE / "config.yaml", encoding="utf-8"))
    cfg["data"]["period"] = "3y"
    syms = load_universe(cfg, a.universe)
    bsym = cfg["universe"]["benchmark"]
    data = download(list(dict.fromkeys(syms + [bsym])), cfg)
    b = data[bsym]["Close"]
    weak = (b < b.rolling(200).mean()).to_dict()
    out = {"universe": a.universe, "tickers": len(syms)}
    for kind in ("B52", "B20"):
        tr = []
        for t in syms:
            if t in data and t != bsym:
                df = data[t].dropna(subset=["Close"])
                if len(df) > 260:
                    try:
                        tr += simulate(t, df, kind, weak)
                    except Exception as e:
                        print(t, e, file=sys.stderr)
        tr.sort(key=lambda x: x["date"])
        cut = str((pd.Timestamp.today() - pd.DateOffset(months=12)).date())
        filt = [x for x in tr if not x["weak"]]
        days = len(b.dropna()) - 220
        weeks = max(1, days / 5)
        out[kind] = dict(
            all=stats(tr), with_market_filter=stats(filt), only_weak_market=stats([x for x in tr if x["weak"]]),
            last_12m_filtered=stats([x for x in filt if x["date"] >= cut]),
            before_12m_filtered=stats([x for x in filt if x["date"] < cut]),
            signals_per_week=round(len(tr) / weeks, 1), signals_per_week_filtered=round(len(filt) / weeks, 1),
            exits={k: sum(1 for x in filt if x["reason"] == k) for k in ("stop", "target", "sma50", "60d", "open")},
            recent=[x for x in tr if x["date"] >= str((pd.Timestamp.today() - pd.DateOffset(days=30)).date())][-15:])
    print(json.dumps(out, ensure_ascii=False, indent=1))
    json.dump(out, open(BASE / "docs" / f"breakout_bt_{a.universe}.json", "w"), ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
