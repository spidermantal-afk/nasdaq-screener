"""
Weights experiment: current rule weights vs a variant, same everything else (market filter on, threshold from config).

Variant "B": entry_zone 0 and fresh_golden_cross 0 (no edge in the rules analysis);
their 10 points move to price_above_both (+5) and relative_strength (+5). Max score stays 100.

python weights_bt.py --universe ndx100|full --period 8y --variant A|B
"""
import argparse
import json
from pathlib import Path

import yaml

import backtest as bt
from scanner import download, load_universe

BASE = Path(__file__).parent
VARIANTS = {
    "A": {},
    "B": {"entry_zone": 0, "fresh_golden_cross": 0, "price_above_both": 20, "relative_strength": 20},
}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--universe", default="ndx100")
    ap.add_argument("--period", default="8y")
    ap.add_argument("--variant", default="A")
    a = ap.parse_args()
    cfg = yaml.safe_load(open(BASE / "config.yaml", encoding="utf-8"))
    cfg["data"]["period"] = a.period
    for k, v in VARIANTS[a.variant].items():
        cfg["buy_rules"][k]["points"] = v
    total = sum(r["points"] for r in cfg["buy_rules"].values())
    thr = cfg["thresholds"]["buy"]
    cost = cfg.get("backtest", {}).get("cost_pct", 0.1)
    syms = load_universe(cfg, a.universe)
    bsym = cfg["universe"]["benchmark"]
    data = download(list(dict.fromkeys(syms + [bsym])), cfg)
    bench = data[bsym]
    trades = []
    for k, t in enumerate(syms, 1):
        if t not in data or t == bsym:
            continue
        df = data[t].dropna(subset=["Close"])
        try:
            sigs = bt.signals_for(t, df, bench, cfg)
        except Exception as e:
            print(t, e, flush=True)
            continue
        for tr in bt.simulate(df, sigs, thr, cost):
            if abs(tr["r"]) > 20:
                continue
            tr["ticker"] = t
            trades.append(tr)
        if k % 200 == 0:
            print(f"{k}/{len(syms)}", flush=True)
    years = sorted({x["entry_date"][:4] for x in trades})
    half = years[len(years) // 2]
    out = {"universe": a.universe, "period": a.period, "variant": a.variant, "max_score": total,
           "weights": {k: r["points"] for k, r in cfg["buy_rules"].items()},
           "stats": bt.stats(trades), "portfolio_1pct": bt.strategy_curve(trades, 1.0, 10),
           "first_half": dict(years=f"{years[0]}-{int(half) - 1}", **bt.stats([x for x in trades if x["entry_date"][:4] < half])),
           "second_half": dict(years=f"{half}-{years[-1]}", **bt.stats([x for x in trades if x["entry_date"][:4] >= half])),
           "by_year": {y: bt.stats([x for x in trades if x["entry_date"][:4] == y]) for y in years}}
    print("RESULT " + json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
