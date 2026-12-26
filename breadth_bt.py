"""
Market-filter backtest: compares the current QQQ filter with a market-breadth filter.

Breadth = % of the stocks in the universe whose close is above their own SMA200.
Same strategy, same trades (threshold from config); only the rule for "may we open new trades today" changes:
  none       – no market filter
  qqq        – QQQ above its SMA200 (current system)
  breadth40/50/60 – at least 40/50/60% of stocks above their SMA200
  qqq_or_b50 – either of the two

python breadth_bt.py --universe ndx100|full
"""
import argparse
import json
from pathlib import Path

import pandas as pd
import yaml

import backtest as bt
from scanner import download, load_universe

BASE = Path(__file__).parent


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--universe", default="ndx100")
    ap.add_argument("--period", default="3y")
    a = ap.parse_args()
    cfg = yaml.safe_load(open(BASE / "config.yaml", encoding="utf-8"))
    cfg["data"]["period"] = a.period
    cfg.setdefault("regime", {})["block_buys_in_weak_market"] = False   # collect every signal, filter afterwards
    thr = cfg["thresholds"]["buy"]
    cost = cfg.get("backtest", {}).get("cost_pct", 0.1)
    syms = load_universe(cfg, a.universe)
    bsym = cfg["universe"]["benchmark"]
    data = download(list(dict.fromkeys(syms + [bsym])), cfg)
    bench = data[bsym]

    # ---- breadth: % of stocks above their own SMA200, per day ----
    above, valid = None, None
    for t in syms:
        if t not in data or t == bsym:
            continue
        c = data[t]["Close"].dropna()
        if len(c) < 220:
            continue
        s = c.rolling(200).mean()
        ab, va = (c > s).astype(float).where(s.notna()), s.notna().astype(float)
        above = ab.fillna(0) if above is None else above.add(ab.fillna(0), fill_value=0)
        valid = va if valid is None else valid.add(va, fill_value=0)
    breadth = (above / valid * 100).where(valid >= 20)
    bc = bench["Close"]
    qqq_ok = bc > bc.rolling(200).mean()

    def ok(name, d):
        b = breadth.get(d, float("nan"))
        q = bool(qqq_ok.get(d, False))
        return {"none": True, "qqq": q, "breadth40": b >= 40, "breadth50": b >= 50, "breadth60": b >= 60,
                "qqq_or_b50": q or b >= 50}[name]

    names = ["none", "qqq", "breadth40", "breadth50", "breadth60", "qqq_or_b50"]
    trades = {n: [] for n in names}
    bad = []
    for k, t in enumerate(syms, 1):
        if t not in data or t == bsym:
            continue
        df = data[t].dropna(subset=["Close"])
        try:
            sigs = bt.signals_for(t, df, bench, cfg)
        except Exception as e:
            print(t, e, flush=True)
            continue
        for n in names:
            s = [x for x in sigs if ok(n, df.index[x[0]])]
            for tr in bt.simulate(df, s, thr, cost):
                tr["ticker"] = t
                if abs(tr["r"]) > 20:     # broken price data (bad split adjustment, tiny risk) – not a real trade
                    if n == "none":
                        bad.append(f'{t} {tr["entry_date"]} r={tr["r"]} entry={tr["entry"]} stop={tr["stop"]} exit={tr["exit"]}')
                    continue
                trades[n].append(tr)
        if k % 100 == 0:
            print(f"{k}/{len(syms)}", flush=True)

    days = breadth.dropna().index
    days = days[days >= bc.index[220]]
    q = bc.dropna()
    q_year = {str(y): round(float((g.iloc[-1] / g.iloc[0] - 1) * 100), 1) for y, g in q.groupby(q.index.year)}
    out = {"universe": a.universe, "period": a.period, "tickers": len(syms), "threshold": thr, "qqq_by_year": q_year,
           "breadth_now": round(float(breadth.dropna().iloc[-1]), 1),
           "qqq_ok_now": bool(qqq_ok.iloc[-1]), "filters": {}}
    for n in names:
        tr = trades[n]
        out["filters"][n] = dict(
            open_days_pct=round(100 * sum(ok(n, d) for d in days) / len(days), 1),
            stats=bt.stats(tr), portfolio_1pct=bt.strategy_curve(tr, 1.0, 10), periods=bt.split_periods(tr),
            by_year={y: dict(**bt.stats([x for x in tr if x["entry_date"][:4] == y]),
                             portfolio=bt.strategy_curve([x for x in tr if x["entry_date"][:4] == y], 1.0, 10))
                     for y in sorted({x["entry_date"][:4] for x in tr})})
    # how breadth looked recently (weekly)
    out["dropped_bad_trades"] = bad[:50]
    out["dropped_count"] = len(bad)
    out["breadth_recent"] = {str(d.date()): round(float(v), 1) for d, v in breadth.dropna().iloc[-60::5].items()}
    print("RESULT " + json.dumps(out, ensure_ascii=False))
    json.dump(out, open(BASE / "docs" / f"breadth_bt_{a.universe}_{a.period}.json", "w"), ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
