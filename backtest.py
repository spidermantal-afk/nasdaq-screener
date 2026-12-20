"""Backtest – runs the same rules (engine.analyze) on every past trading day, with no peeking into the future.

Simulation per signal:
  * Score computed at the close of day D → entry the next day (D+1).
  * NOW  → entry at D+1 open.   LIMIT → filled only if the price reaches the limit within 10 days.
  * Exit: stop loss / target 2R / close below SMA50 (after +1R) / 60 days at most.
  * If stop and target are hit on the same day – assume the stop (conservative).
  * No overlapping positions in the same stock.
Every threshold (55-85) is tested separately so the cutoff can be calibrated.

Usage:  python backtest.py --out docs/backtest.json
"""
import argparse
import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import yaml

from engine import analyze, sma
from scanner import download, load_universe

BASE = Path(__file__).parent
THRESHOLDS = [55, 60, 65, 70, 75, 80, 85]
LIMIT_DAYS, MAX_HOLD = 10, 60


def signals_for(ticker, df, bench, cfg):
    """List of candidate days (score ≥ 55) with their trade plan."""
    out = []
    df = df.dropna(subset=["Close"])
    for i in range(220, len(df) - 1):
        d = df.index[i]
        r = analyze(ticker, df.iloc[:i + 1], bench.loc[:d] if bench is not None else None, cfg)
        if r and r.get("market_weak") and (cfg.get("regime") or {}).get("block_buys_in_weak_market"):
            continue  # same as live: no new trades in a weak market
        if r and r["plan"]:
            hits = [h["rule"] + ("" if h["points"] > 0 else "*") for h in r["buy_rules"] if h["hit"]]
            out.append((i, r["buy_score"], r["plan"], hits))
    return out


def simulate(df, sigs, threshold, cost_pct=0.1):
    trades, busy_until = [], -1
    o, h, l, c = (df[k].values for k in ("Open", "High", "Low", "Close"))
    s50 = sma(df["Close"], 50).values
    for i, score, p, hits in sigs:
        if score < threshold or i <= busy_until:
            continue
        stop, entry_px = p["stop"], None
        # ----- entry -----
        if p["entry_type"] == "NOW":
            j = i + 1
            entry_px = o[j]
            if entry_px <= stop:      # gapped below the stop – skip
                continue
        else:
            for j in range(i + 1, min(i + 1 + LIMIT_DAYS, len(df))):
                if l[j] <= p["entry"]:
                    entry_px = min(o[j], p["entry"])
                    break
            if entry_px is None:
                continue
        risk = entry_px - stop
        if risk <= 0:
            continue
        target = entry_px + 2 * risk
        # ----- exit -----
        exit_px, reason, k, armed = None, None, j, False
        for k in range(j, min(j + MAX_HOLD, len(df))):
            if l[k] <= stop:
                exit_px, reason = min(o[k], stop) if k > j else stop, "סטופ"
                break
            if h[k] >= target:
                exit_px, reason = max(o[k], target) if k > j else target, "יעד 2R"
                break
            if h[k] >= entry_px + risk:
                armed = True          # after +1R the SMA50 trailing exit becomes active
            if armed and k > j and c[k] < s50[k]:
                exit_px, reason = c[k], "מתחת SMA50"
                break
        if exit_px is None:
            if k >= len(df) - 1:          # still open at the end of the data
                exit_px, reason = c[-1], "פתוחה"
            else:
                exit_px, reason = c[k], "60 ימים"
        busy_until = k
        r_gross = (exit_px - entry_px) / risk
        r_net = r_gross - cost_pct / (risk / entry_px * 100)   # commission + slippage in R units
        trades.append(dict(rules=hits, r_gross=round(float(r_gross), 2),entry_date=str(df.index[j].date()), exit_date=str(df.index[k].date()),
                           score=score, type=p["entry_type"], entry=round(float(entry_px), 2),
                           stop=round(float(stop), 2), exit=round(float(exit_px), 2),
                           r=round(float(r_net), 2),
                           pct=round(float((exit_px / entry_px - 1) * 100 - cost_pct), 2),
                           days=int(k - j), reason=reason))
    return trades


def stats(trades):
    if not trades:
        return dict(trades=0, win_rate=0, avg_r=0, total_r=0, avg_pct=0, avg_days=0, max_dd_r=0,
                    profit_factor=0, avg_r_gross=0)
    t = sorted(trades, key=lambda x: x["exit_date"])
    r = np.array([x["r"] for x in t])
    eq = np.cumsum(r)
    dd = float((np.maximum.accumulate(np.r_[0, eq]) - np.r_[0, eq]).max())
    gains, losses = r[r > 0].sum(), -r[r < 0].sum()
    return dict(trades=len(t), win_rate=round(float((r > 0).mean() * 100), 1),
                avg_r=round(float(r.mean()), 2), total_r=round(float(r.sum()), 1),
                avg_pct=round(float(np.mean([x["pct"] for x in t])), 2),
                avg_days=round(float(np.mean([x["days"] for x in t])), 1), max_dd_r=round(dd, 1),
                profit_factor=round(float(gains / losses), 2) if losses else None,
                avg_r_gross=round(float(np.mean([x.get("r_gross", x["r"]) for x in t])), 2))


def rule_analysis(trades, cfg):
    """For each rule: average R when it hit vs. when it didn't."""
    names = {k: v["desc"] for k, v in cfg["buy_rules"].items()}
    names.update({k + "*": v["desc"] for k, v in cfg["buy_penalties"].items()})
    pts = {k: v["points"] for k, v in cfg["buy_rules"].items()}
    pts.update({k + "*": v["points"] for k, v in cfg["buy_penalties"].items()})
    rows = []
    for rule, desc in names.items():
        yes = [x["r"] for x in trades if rule in x["rules"]]
        no = [x["r"] for x in trades if rule not in x["rules"]]
        if len(yes) < 15 or len(no) < 15:
            verdict = "מעט נתונים"
        else:
            lift = np.mean(yes) - np.mean(no)
            good = lift > 0 if pts[rule] > 0 else lift < 0
            verdict = ("מנבא היטב" if abs(lift) >= 0.15 else "מנבא חלש") if good else (
                "פוגע" if abs(lift) >= 0.1 else "ללא ערך")
        rows.append(dict(rule=rule.rstrip("*"), desc=desc, points=pts[rule],
                         n_hit=len(yes), r_hit=round(float(np.mean(yes)), 2) if yes else None,
                         win_hit=round(float(np.mean(np.array(yes) > 0) * 100), 1) if yes else None,
                         n_miss=len(no), r_miss=round(float(np.mean(no)), 2) if no else None,
                         lift=round(float(np.mean(yes) - np.mean(no)), 2) if yes and no else None,
                         verdict=verdict))
    return sorted(rows, key=lambda r: -(r["lift"] or 0) * (1 if r["points"] > 0 else -1))


def benchmark(bench, start_idx=220):
    c = bench["Close"].dropna().iloc[start_idx:]
    dd = float((1 - c / c.cummax()).max() * 100)
    return dict(start=str(c.index[0].date()), end=str(c.index[-1].date()),
                return_pct=round(float((c.iloc[-1] / c.iloc[0] - 1) * 100), 1), max_dd_pct=round(dd, 1))


def strategy_curve(trades, risk_pct=1.0, max_pos=10):
    """Realistic portfolio simulation: at most max_pos open positions at once, risk_pct of the
    current capital per trade, chronological order. A signal that arrives when the portfolio is full is skipped."""
    eq, peak, dd, taken, open_ = 1.0, 1.0, 0.0, 0, []
    for t in sorted(trades, key=lambda x: (x["entry_date"], -x["score"])):
        for o in sorted([o for o in open_ if o[0] < t["entry_date"]]):   # close positions that already exited
            eq += o[1] * o[2]
            peak = max(peak, eq); dd = max(dd, 1 - eq / peak)
            open_.remove(o)
        if len(open_) >= max_pos:
            continue
        open_.append((t["exit_date"], eq * risk_pct / 100, t["r"]))
        taken += 1
    for o in sorted(open_):
        eq += o[1] * o[2]
        peak = max(peak, eq); dd = max(dd, 1 - eq / peak)
    return dict(return_pct=round((eq - 1) * 100, 1), max_dd_pct=round(dd * 100, 1),
                taken=taken, skipped=len(trades) - taken, max_pos=max_pos)


def split_periods(trades, months=12):
    """Out-of-sample: the last year vs. everything before it."""
    if not trades:
        return None
    last = max(x["entry_date"] for x in trades)
    cut = str((pd.Timestamp(last) - pd.DateOffset(months=months)).date())
    return dict(cutoff=cut, before=stats([x for x in trades if x["entry_date"] < cut]),
                last_year=stats([x for x in trades if x["entry_date"] >= cut]))


def run(out_path, universe=None, tickers=None, period="3y"):
    cfg = yaml.safe_load(open(BASE / "config.yaml", encoding="utf-8"))
    cfg["data"]["period"] = period
    syms = load_universe(cfg, universe, tickers)
    bsym = cfg["universe"]["benchmark"]
    data = download(list(dict.fromkeys(syms + [bsym])), cfg)
    bench = data.get(bsym)

    by_thr = {t: [] for t in THRESHOLDS}
    for n, t in enumerate(syms, 1):
        if t not in data:
            continue
        df = data[t].dropna(subset=["Close"])
        try:
            sigs = signals_for(t, df, bench, cfg)
        except Exception as e:
            print(t, e)
            continue
        for thr in THRESHOLDS:
            for tr in simulate(df, sigs, thr, cfg.get("backtest", {}).get("cost_pct", 0.1)):
                tr["ticker"] = t
                by_thr[thr].append(tr)
        print(f"{n}/{len(syms)} {t}: {len(sigs)} candidate days", flush=True)

    cur = cfg["thresholds"]["buy"]
    bt_cfg = cfg.get("backtest", {})
    cur_trades = by_thr.get(cur, [])
    buckets = {}
    for lo, hi in [(55, 64), (65, 69), (70, 74), (75, 79), (80, 100)]:
        buckets[f"{lo}-{hi}"] = stats([x for x in by_thr[55] if lo <= x["score"] <= hi])
    reasons = pd.Series([x["reason"] for x in cur_trades]).value_counts().to_dict() if cur_trades else {}
    per_ticker = (pd.DataFrame(cur_trades).groupby("ticker")["r"].agg(["count", "sum"])
                  .sort_values("sum", ascending=False).round(2).reset_index()
                  .rename(columns={"count": "trades", "sum": "total_r"}).to_dict("records")
                  if cur_trades else [])
    payload = dict(
        generated=datetime.now(ZoneInfo("Asia/Jerusalem")).strftime("%Y-%m-%d %H:%M"),
        period=period, tickers=len(syms), universe=universe or cfg["universe"]["source"], current_threshold=cur,
        summary=stats(cur_trades),
        by_threshold=[dict(threshold=t, **stats(by_thr[t])) for t in THRESHOLDS],
        by_score=[dict(bucket=k, **v) for k, v in buckets.items()],
        exit_reasons=reasons, per_ticker=per_ticker,
        rules=rule_analysis(by_thr[55], cfg),
        cost_pct=cfg.get("backtest", {}).get("cost_pct", 0.1),
        benchmark=dict(qqq=benchmark(bench) if bench is not None else None,
                       strategy_1pct=strategy_curve(cur_trades, 1.0, bt_cfg.get("max_positions", 10)),
                       strategy_2pct=strategy_curve(cur_trades, 2.0, bt_cfg.get("max_positions", 10))),
        periods=split_periods(cur_trades),
        trades=sorted([{k: v for k, v in x.items() if k != "rules"} for x in cur_trades], key=lambda x: x["entry_date"], reverse=True)[:300])
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    json.dump(payload, open(out_path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    return payload


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=None)
    ap.add_argument("--universe", choices=["ndx100", "full", "custom"])
    ap.add_argument("--tickers", nargs="*")
    ap.add_argument("--period", default="3y")
    a = ap.parse_args()
    out = a.out or str(BASE / "docs" / ("backtest_full.json" if a.universe == "full" else "backtest.json"))
    p = run(out, a.universe, a.tickers, a.period)
    print(json.dumps(p["summary"], ensure_ascii=False))
    for row in p["by_threshold"]:
        print(row)
