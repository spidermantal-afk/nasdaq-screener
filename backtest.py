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
        if r and r["plan"]:
            out.append((i, r["buy_score"], r["plan"]))
    return out


def simulate(df, sigs, threshold):
    trades, busy_until = [], -1
    o, h, l, c = (df[k].values for k in ("Open", "High", "Low", "Close"))
    s50 = sma(df["Close"], 50).values
    for i, score, p in sigs:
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
        trades.append(dict(entry_date=str(df.index[j].date()), exit_date=str(df.index[k].date()),
                           score=score, type=p["entry_type"], entry=round(float(entry_px), 2),
                           stop=round(float(stop), 2), exit=round(float(exit_px), 2),
                           r=round(float((exit_px - entry_px) / risk), 2),
                           pct=round(float((exit_px / entry_px - 1) * 100), 2),
                           days=int(k - j), reason=reason))
    return trades


def stats(trades):
    if not trades:
        return dict(trades=0, win_rate=0, avg_r=0, total_r=0, avg_pct=0, avg_days=0, max_dd_r=0,
                    profit_factor=0)
    t = sorted(trades, key=lambda x: x["exit_date"])
    r = np.array([x["r"] for x in t])
    eq = np.cumsum(r)
    dd = float((np.maximum.accumulate(np.r_[0, eq]) - np.r_[0, eq]).max())
    gains, losses = r[r > 0].sum(), -r[r < 0].sum()
    return dict(trades=len(t), win_rate=round(float((r > 0).mean() * 100), 1),
                avg_r=round(float(r.mean()), 2), total_r=round(float(r.sum()), 1),
                avg_pct=round(float(np.mean([x["pct"] for x in t])), 2),
                avg_days=round(float(np.mean([x["days"] for x in t])), 1), max_dd_r=round(dd, 1),
                profit_factor=round(float(gains / losses), 2) if losses else None)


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
            for tr in simulate(df, sigs, thr):
                tr["ticker"] = t
                by_thr[thr].append(tr)
        print(f"{n}/{len(syms)} {t}: {len(sigs)} candidate days", flush=True)

    cur = cfg["thresholds"]["buy"]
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
        period=period, tickers=len(syms), current_threshold=cur,
        summary=stats(cur_trades),
        by_threshold=[dict(threshold=t, **stats(by_thr[t])) for t in THRESHOLDS],
        by_score=[dict(bucket=k, **v) for k, v in buckets.items()],
        exit_reasons=reasons, per_ticker=per_ticker,
        trades=sorted(cur_trades, key=lambda x: x["entry_date"], reverse=True)[:300])
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    json.dump(payload, open(out_path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    return payload


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(BASE / "docs" / "backtest.json"))
    ap.add_argument("--universe", choices=["ndx100", "full", "custom"])
    ap.add_argument("--tickers", nargs="*")
    ap.add_argument("--period", default="3y")
    a = ap.parse_args()
    p = run(a.out, a.universe, a.tickers, a.period)
    print(json.dumps(p["summary"], ensure_ascii=False))
    for row in p["by_threshold"]:
        print(row)
