"""
Cup-and-handle experiment (William O'Neil's definition, parameters fixed in advance, not tuned).

Pattern valid on day i (only data up to i):
  left lip   A = highest high in [i-150, i-40]
  bottom     B = lowest low between A and the right lip; depth 12%-35% below A
  right lip  R = highest high after B, at least 5 days before i; within 10% of A (>= 0.90*A, <= 1.05*A)
  cup length A→R: 35-130 trading days (7-26 weeks)
  handle     R→i: 5-25 days; low >= 88% of R (decline <= 12%) and in the upper half of the cup;
             average handle volume below the 50-day average
  prior uptrend: A >= 1.25 x lowest close of the 130 days before A
Pivot = R.

Compared (8 years, market filter on in all, same costs and exits as backtest.py):
  A "current"  – the live system as is (threshold from config)
  B "bonus"    – the live system, +10 points when a cup-and-handle is present (valid in the last 20 days)
  C "breakout" – a separate entry: close above the pivot on volume >= 1.4x the 50-day average,
                 close > SMA200; entry next open; stop = handle low (at most 8% below entry); target 2R;
                 after +1R exit on a close below SMA50; at most 60 days.
Also: A trades split by whether a pattern was present (the edge a bonus could add).

python cup_bt.py --universe ndx100|full --period 8y
"""
import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

import backtest as bt
from scanner import download, load_universe

BASE = Path(__file__).parent
BONUS, RECENT = 10, 20


def patterns(df):
    """Per day: (valid, pivot, handle_low) – computed with data up to that day only."""
    h, l, c, v = (df[k].values.astype(float) for k in ("High", "Low", "Close", "Volume"))
    v50 = pd.Series(v).rolling(50).mean().values
    n = len(df)
    valid = np.zeros(n, bool)
    pivot = np.full(n, np.nan)
    hlow = np.full(n, np.nan)
    for i in range(280, n):
        a0, a1 = i - 150, i - 40
        a = a0 + int(np.nanargmax(h[a0:a1 + 1]))
        A = h[a]
        pre = c[max(0, a - 130):a]
        if not len(pre) or A < 1.25 * np.nanmin(pre):
            continue
        seg = h[a + 1:i - 4]                       # right lip must be >= 5 days before i
        if len(seg) < 10:
            continue
        # bottom = lowest low between A and the right lip; right lip = highest high after the bottom
        b = a + 1 + int(np.nanargmin(l[a + 1:i - 4]))
        B = l[b]
        depth = 1 - B / A
        if not (0.12 <= depth <= 0.35) or b >= i - 5:
            continue
        r = b + 1 + int(np.nanargmax(h[b + 1:i - 4])) if b + 1 < i - 4 else None
        if r is None:
            continue
        R = h[r]
        if not (0.90 * A <= R <= 1.05 * A) or not (35 <= r - a <= 130):
            continue
        hl = i - r
        if not (5 <= hl <= 25):
            continue
        HL = np.nanmin(l[r + 1:i + 1])
        if HL < 0.88 * R or HL < B + 0.5 * (R - B):
            continue
        if np.nanmax(h[r + 1:i + 1]) > R:           # already broke out inside the window – not a handle
            continue
        if not np.isfinite(v50[i]) or np.nanmean(v[r + 1:i + 1]) >= v50[i]:
            continue
        valid[i], pivot[i], hlow[i] = True, R, HL
    return valid, pivot, hlow


def breakout_trades(t, df, valid, pivot, hlow, weak, cost):
    o, h, l, c, v = (df[k].values.astype(float) for k in ("Open", "High", "Low", "Close", "Volume"))
    s50 = pd.Series(c).rolling(50).mean().values
    s200 = pd.Series(c).rolling(200).mean().values
    v50 = pd.Series(v).shift(1).rolling(50).mean().values
    idx, n, out, i = df.index, len(df), [], 281
    while i < n - 1:
        if not (valid[i - 1] and c[i] > pivot[i - 1] and v[i] >= 1.4 * v50[i] and c[i] > s200[i]) \
                or weak.get(idx[i], False):
            i += 1
            continue
        e = i + 1
        entry = o[e]
        stop = max(hlow[i - 1], entry * 0.92)
        risk = entry - stop
        if not np.isfinite(entry) or risk <= 0:
            i += 1
            continue
        target, armed, exit_px, reason, k = entry + 2 * risk, False, None, None, e
        for k in range(e, min(n, e + bt.MAX_HOLD)):
            if l[k] <= stop:
                exit_px, reason = (min(o[k], stop) if k > e else stop), "stop"
                break
            if h[k] >= target:
                exit_px, reason = (max(o[k], target) if k > e else target), "target"
                break
            if h[k] >= entry + risk:
                armed = True
            if armed and k > e and c[k] < s50[k]:
                exit_px, reason = c[k], "sma50"
                break
        if exit_px is None:
            exit_px, reason = c[k], ("open" if k >= n - 1 else "60d")
        r = (exit_px - entry) / risk - cost / (risk / entry * 100)
        out.append(dict(ticker=t, entry_date=str(idx[e].date()), exit_date=str(idx[k].date()), score=100,
                        r=round(float(r), 2), pct=round(float((exit_px / entry - 1) * 100 - cost), 2),
                        days=int(k - e), reason=reason))
        i = k + 1
    return out


def halves(tr):
    if not tr:
        return {}
    years = sorted({x["entry_date"][:4] for x in tr})
    half = years[len(years) // 2]
    return dict(first_half=dict(years=f"{years[0]}-{int(half) - 1}", **bt.stats([x for x in tr if x["entry_date"][:4] < half])),
                second_half=dict(years=f"{half}-{years[-1]}", **bt.stats([x for x in tr if x["entry_date"][:4] >= half])))


def block(tr):
    tr = [x for x in tr if abs(x["r"]) <= 20]
    return dict(stats=bt.stats(tr), portfolio_1pct=bt.strategy_curve(tr, 1.0, 10), **halves(tr))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--universe", default="ndx100")
    ap.add_argument("--period", default="8y")
    a = ap.parse_args()
    cfg = yaml.safe_load(open(BASE / "config.yaml", encoding="utf-8"))
    cfg["data"]["period"] = a.period
    thr = cfg["thresholds"]["buy"]
    cost = cfg.get("backtest", {}).get("cost_pct", 0.1)
    syms = load_universe(cfg, a.universe)
    bsym = cfg["universe"]["benchmark"]
    data = download(list(dict.fromkeys(syms + [bsym])), cfg)
    bench = data[bsym]
    b = bench["Close"]
    weak = (b < b.rolling(200).mean()).to_dict()
    A, B, C, n_pat = [], [], [], 0
    for k, t in enumerate(syms, 1):
        if t not in data or t == bsym:
            continue
        df = data[t].dropna(subset=["Close"])
        if len(df) < 300:
            continue
        try:
            valid, pivot, hlow = patterns(df)
            n_pat += int(valid.sum())
            recent = pd.Series(valid).rolling(RECENT, min_periods=1).max().astype(bool).values
            sigs = bt.signals_for(t, df, bench, cfg)
            pos = {str(d.date()): j for j, d in enumerate(df.index)}
            for tr in bt.simulate(df, sigs, thr, cost):
                tr["ticker"] = t
                tr["cup"] = bool(recent[max(0, pos[tr["entry_date"]] - 1)])   # pattern in the 20 days before entry
                A.append(tr)
            sigs_b = [(i, s + (BONUS if recent[i] else 0), p, hits) for i, s, p, hits in sigs]
            for tr in bt.simulate(df, sigs_b, thr, cost):
                tr["ticker"] = t
                B.append(tr)
            C += breakout_trades(t, df, valid, pivot, hlow, weak, cost)
        except Exception as e:
            print(t, e, flush=True)
        if k % 200 == 0:
            print(f"{k}/{len(syms)}", flush=True)
    out = {"universe": a.universe, "period": a.period, "tickers": len(syms), "pattern_days": n_pat,
           "A_current": block(A), "B_bonus": block(B), "C_cup_breakout": block(C),
           "A_with_cup": bt.stats([x for x in A if x.get("cup")]),
           "A_without_cup": bt.stats([x for x in A if not x.get("cup")])}
    print("RESULT " + json.dumps(out, ensure_ascii=False))
    json.dump(out, open(BASE / "docs" / f"cup_bt_{a.universe}_{a.period}.json", "w"), ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
