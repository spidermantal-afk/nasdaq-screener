"""
"Hot alert" experiment – a strict filter for Telegram only. Thresholds fixed in advance, not tuned.

A trade signal is "hot" on day i (only data up to i) when ALL pass:
  market   QQQ above SMA200 (as in the live system)
  score    buy score >= 90
  now      entry now, or price within 3% of the limit entry
  rsi      RSI below 70
  risk     stop at most 7% below entry
  liquid   average daily dollar volume >= $20M
  rs       stronger than QQQ over ~3 months (the relative-strength rule hit)
  calm     ATR at most 5% of price (not a "crazy" stock)
Then at most 3 per day (highest score first, calmer stock first on ties).
Not testable on history and therefore not in the test: earnings within 10 days, fresh SEC filings.

Also reported: the same without the daily cap, and the effect of dropping each gate on its own.

python hot_bt.py --universe ndx100|full --period 8y
"""
import argparse
import json
from collections import defaultdict
from pathlib import Path

import pandas as pd
import yaml

import backtest as bt
from engine import analyze
from scanner import download, load_universe

BASE = Path(__file__).parent
CAP = 3
GATES = {
    "score": lambda r, m: r["buy_score"] >= 90,
    "now": lambda r, m: r["plan"]["entry_type"] == "NOW" or r["price"] <= r["plan"]["entry"] * 1.03,
    "rsi": lambda r, m: r["rsi"] < 70,
    "risk": lambda r, m: r["plan"]["risk_pct"] <= 7,
    "liquid": lambda r, m: r["dollar_vol_m"] >= 20,
    "rs": lambda r, m: "relative_strength" in m,
    "calm": lambda r, m: r["atr"] / r["price"] * 100 <= 5,
}


def collect(t, df, bench, cfg):
    """Every candidate day (score >= 55, plan present, market not weak) with the full analysis."""
    out = []
    for i in range(220, len(df) - 1):
        d = df.index[i]
        r = analyze(t, df.iloc[:i + 1], bench.loc[:d], cfg)
        if not r or not r["plan"] or r.get("market_weak"):
            continue
        hits = [h["rule"] + ("" if h["points"] > 0 else "*") for h in r["buy_rules"] if h["hit"]]
        out.append((i, r, hits))
    return out


def run_variant(per_stock, passes, thr, cost, cap, key="signal_date"):
    trades = []
    for t, (df, cands) in per_stock.items():
        sigs = [(i, r["buy_score"], r["plan"], hits) for i, r, hits in cands if passes(r, hits)]
        meta = {i: r for i, r, _ in cands}
        idx = [s[0] for s in sigs]
        for tr in bt.simulate(df, sigs, thr if passes is None else 0, cost):
            if abs(tr["r"]) > 20:
                continue
            ej = df.index.get_loc(pd.Timestamp(tr["entry_date"]))
            si = max([i for i in idx if i < ej], default=ej - 1)        # the signal that opened it
            r = meta.get(si)
            tr.update(ticker=t, signal_date=str(df.index[si].date()),
                      atrp=(r["atr"] / r["price"] * 100) if r else 9)
            trades.append(tr)
    if cap:
        by_day = defaultdict(list)
        for x in trades:
            by_day[x[key]].append(x)
        trades = [x for day in by_day.values() for x in sorted(day, key=lambda x: (-x["score"], x["atrp"]))[:cap]]
    return trades


def summary(tr, weeks):
    years = sorted({x["entry_date"][:4] for x in tr})
    res = dict(stats=bt.stats(tr), per_week=round(len(tr) / weeks, 2), portfolio_1pct=bt.strategy_curve(tr, 1.0, 10))
    if years:
        half = years[len(years) // 2]
        res["first_half"] = dict(years=f"{years[0]}-{int(half) - 1}", **bt.stats([x for x in tr if x["entry_date"][:4] < half]))
        res["second_half"] = dict(years=f"{half}-{years[-1]}", **bt.stats([x for x in tr if x["entry_date"][:4] >= half]))
        res["by_year"] = {y: bt.stats([x for x in tr if x["entry_date"][:4] == y]) for y in years}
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
    per_stock = {}
    for k, t in enumerate(syms, 1):
        if t in data and t != bsym:
            df = data[t].dropna(subset=["Close"])
            if len(df) > 240:
                try:
                    per_stock[t] = (df, collect(t, df, bench, cfg))
                except Exception as e:
                    print(t, e, flush=True)
        if k % 200 == 0:
            print(f"{k}/{len(syms)}", flush=True)
    weeks = max(1, (len(bench) - 220) / 5)
    hot = lambda r, m: all(g(r, m) for g in GATES.values())
    out = {"universe": a.universe, "period": a.period, "tickers": len(per_stock), "cap_per_day": CAP,
           "current": summary(run_variant(per_stock, lambda r, m: r["buy_score"] >= thr, thr, cost, 0), weeks),
           "hot": summary(run_variant(per_stock, hot, thr, cost, CAP), weeks),
           "hot_no_cap": summary(run_variant(per_stock, hot, thr, cost, 0), weeks),
           "drop_one_gate": {}}
    # alert at the moment the limit fills (price reaches the entry), cap 3 per fill day
    lim = lambda r, m: r["plan"]["entry_type"] == "LIMIT"
    out["fill_alert"] = summary(run_variant(per_stock, lambda r, m: lim(r, m) and r["buy_score"] >= thr, thr, cost, CAP, "entry_date"), weeks)
    out["fill_alert_90"] = summary(run_variant(per_stock, lambda r, m: lim(r, m) and r["buy_score"] >= 90, thr, cost, CAP, "entry_date"), weeks)
    strict = {k: g for k, g in GATES.items() if k != "now"}
    out["fill_alert_strict"] = summary(run_variant(
        per_stock, lambda r, m: lim(r, m) and all(g(r, m) for g in strict.values()), thr, cost, CAP, "entry_date"), weeks)
    out["limit_all_no_cap"] = summary(run_variant(per_stock, lambda r, m: lim(r, m) and r["buy_score"] >= thr, thr, cost, 0), weeks)
    for name in GATES:
        others = {k: g for k, g in GATES.items() if k != name}
        tr = run_variant(per_stock, lambda r, m, o=others: all(g(r, m) for g in o.values()), thr, cost, CAP)
        s = bt.stats(tr)
        out["drop_one_gate"][name] = dict(trades=s["trades"], per_week=round(len(tr) / weeks, 2),
                                          win_rate=s["win_rate"], avg_r=s["avg_r"])
    print("RESULT " + json.dumps(out, ensure_ascii=False))
    json.dump(out, open(BASE / "docs" / f"hot_bt_{a.universe}_{a.period}.json", "w"), ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
