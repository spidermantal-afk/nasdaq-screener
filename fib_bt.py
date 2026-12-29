"""
Fibonacci entry experiment: same signals as the live system, only the entry (and stop) changes.

On each signal day i (score >= threshold, market filter as live):
  swing high H = highest high of the last 20 days (at day hp)
  swing low  L = lowest low of the 60 days before hp
  level F(f)   = H - f * (H - L)          f = 0.382 / 0.5 / 0.618
  entry: limit at F (10 days to fill, as live); if the close is already at or below F → next open
Two stop rules:
  "same"  – the same dollar risk as the live plan (isolates where we enter)
  "fib"   – the next Fibonacci level below: 0.382→0.618, 0.5→0.786, 0.618→0.786, minus 0.5%
Exits as live: stop, 2R target, after +1R exit on a close below SMA50, 60 days.
Levels fixed in advance (the textbook ones), not tuned.

python fib_bt.py --universe ndx100 --period 8y
"""
import argparse
import json
from pathlib import Path

import numpy as np
import yaml

import backtest as bt
from scanner import download, load_universe

BASE = Path(__file__).parent
NEXT = {0.382: 0.618, 0.5: 0.786, 0.618: 0.786}


def fib_sigs(df, sigs, thr, f, stop_rule):
    h, l, c = (df[k].values.astype(float) for k in ("High", "Low", "Close"))
    out = []
    for i, score, p, hits in sigs:
        if score < thr or not p:
            continue
        hp = i - 19 + int(np.nanargmax(h[i - 19:i + 1]))
        H = h[hp]
        L = np.nanmin(l[max(0, hp - 60):hp + 1])
        if not np.isfinite(L) or H <= L:
            continue
        F = H - f * (H - L)
        if stop_rule == "same":
            stop = F - (p["entry"] - p["stop"])
        else:
            stop = (H - NEXT[f] * (H - L)) * 0.995
        stop = min(stop, F * 0.99)
        if c[i] <= F:
            q = dict(entry_type="NOW", entry=float(c[i]), stop=float(min(stop, c[i] * 0.99)))
        else:
            q = dict(entry_type="LIMIT", entry=float(F), stop=float(stop))
        out.append((i, score, q, hits))
    return out


def block(tr):
    tr = [x for x in tr if abs(x["r"]) <= 20]
    years = sorted({x["entry_date"][:4] for x in tr})
    res = dict(stats=bt.stats(tr), portfolio_1pct=bt.strategy_curve(tr, 1.0, 10),
               avg_risk_pct=round(float(np.mean([(x["entry"] - x["stop"]) / x["entry"] * 100 for x in tr])), 2) if tr else None)
    if years:
        half = years[len(years) // 2]
        res["first_half"] = bt.stats([x for x in tr if x["entry_date"][:4] < half])
        res["second_half"] = bt.stats([x for x in tr if x["entry_date"][:4] >= half])
    return res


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
    variants = {"current_sma50": None}
    for f in (0.382, 0.5, 0.618):
        for rule in ("same", "fib"):
            variants[f"fib{f}_{rule}"] = (f, rule)
    trades = {k: [] for k in variants}
    signals = 0
    for k, t in enumerate(syms, 1):
        if t not in data or t == bsym:
            continue
        df = data[t].dropna(subset=["Close"])
        if len(df) < 260:
            continue
        try:
            sigs = bt.signals_for(t, df, bench, cfg)
            signals += sum(1 for s in sigs if s[1] >= thr)
            for name, v in variants.items():
                ss = sigs if v is None else fib_sigs(df, sigs, thr, *v)
                for tr in bt.simulate(df, ss, thr if v is None else 0, cost):
                    tr["ticker"] = t
                    trades[name].append(tr)
        except Exception as e:
            print(t, e, flush=True)
    out = {"universe": a.universe, "period": a.period, "signal_days": signals,
           "variants": {k: block(v) for k, v in trades.items()}}
    print("RESULT " + json.dumps(out, ensure_ascii=False))
    json.dump(out, open(BASE / "docs" / f"fib_bt_{a.universe}_{a.period}.json", "w"), ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
