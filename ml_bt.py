"""
Machine-learning experiment: can a model trained on the data pick better trades than our hand-made rules?

Candidates: every day a stock scores >= 55 and has a trade plan (weak-market days excluded, like live).
Label: the R of that trade, simulated with the system's own entry/stop/exit rules.
Features: the rule hits + continuous indicators (distance from SMAs, slopes, RSI, MACD, volume, ATR%,
3-month strength vs QQQ, distance from the 52-week high, QQQ trend).

Walk-forward (no peeking): for each test year Y the model is trained only on trades that had already
CLOSED before Y started, then it chooses trades in Y. Compared on the same years:
  rules      – score >= 75 (the current system)
  ml         – the model's top picks, as many trades as the rules took in the training period (fair count)
  rules+ml   – score >= 75 AND the model doesn't rate it in its bottom third
  + portfolio ranking: rules trades, but when the portfolio is full, the model's favourite goes first

python ml_bt.py --universe ndx100 --period 8y
"""
import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

import backtest as bt
from engine import atr, macd, rsi, sma
from scanner import download, load_universe

BASE = Path(__file__).parent


def features(df, bench):
    c, v = df["Close"], df["Volume"]
    s50, s200 = sma(c, 50), sma(c, 200)
    line, sig = macd(c)
    b = bench["Close"].reindex(c.index).ffill()
    bs200 = sma(bench["Close"], 200).reindex(c.index).ffill()
    f = pd.DataFrame(index=df.index)
    f["d50"] = c / s50 - 1
    f["d200"] = c / s200 - 1
    f["s50_200"] = s50 / s200 - 1
    f["slope50"] = s50 / s50.shift(20) - 1
    f["slope200"] = s200 / s200.shift(20) - 1
    f["rsi"] = rsi(c)
    f["macd_h"] = (line - sig) / c
    f["vol_ratio"] = v / v.rolling(50).mean()
    f["atr_pct"] = atr(df) / c
    f["ret20"] = c / c.shift(20) - 1
    f["rs63"] = (c / c.shift(63)) - (b / b.shift(63))
    f["from_high"] = c / df["High"].rolling(252, min_periods=60).max() - 1
    f["qqq_d200"] = b / bs200 - 1
    return f


def evaluate(trades):
    s = bt.stats(trades)
    return dict(**s, portfolio_1pct=bt.strategy_curve(trades, 1.0, 10))


def main():
    from sklearn.ensemble import HistGradientBoostingRegressor
    ap = argparse.ArgumentParser()
    ap.add_argument("--universe", default="ndx100")
    ap.add_argument("--period", default="8y")
    a = ap.parse_args()
    cfg = yaml.safe_load(open(BASE / "config.yaml", encoding="utf-8"))
    cfg["data"]["period"] = a.period
    thr = cfg["thresholds"]["buy"]
    cost = cfg.get("backtest", {}).get("cost_pct", 0.1)
    rule_names = list(cfg["buy_rules"].keys()) + list((cfg.get("buy_penalties") or {}).keys())
    syms = load_universe(cfg, a.universe)
    bsym = cfg["universe"]["benchmark"]
    data = download(list(dict.fromkeys(syms + [bsym])), cfg)
    bench = data[bsym]

    rows, per_ticker = [], {}
    for k, t in enumerate(syms, 1):
        if t not in data or t == bsym:
            continue
        df = data[t].dropna(subset=["Close"])
        try:
            sigs = bt.signals_for(t, df, bench, cfg)
        except Exception as e:
            print(t, e, flush=True)
            continue
        if not sigs:
            continue
        F = features(df, bench)
        per_ticker[t] = (df, sigs)
        for s in sigs:
            i, score, plan, hits = s
            out = bt.simulate(df, [s], 0, cost)          # this candidate alone → its R (the label)
            if not out:
                continue
            tr = out[0]
            if abs(tr["r"]) > 20 or tr["reason"] == "פתוחה":
                continue
            row = dict(t=t, i=i, date=str(df.index[i].date()), exit=tr["exit_date"], r=tr["r"], score=score)
            row.update({f"f_{c}": float(F[c].iloc[i]) for c in F.columns})
            hs = {h.rstrip("*") for h in hits}
            row.update({f"h_{n}": int(n in hs) for n in rule_names})
            rows.append(row)
        if k % 20 == 0:
            print(f"{k}/{len(syms)} · {len(rows)} candidates", flush=True)

    D = pd.DataFrame(rows).replace([np.inf, -np.inf], np.nan)
    feat = [c for c in D.columns if c.startswith(("f_", "h_"))] + ["score"]
    years = sorted({d[:4] for d in D["date"]})
    test_years = [y for y in years if (D["exit"] < f"{y}-01-01").sum() >= 1500]
    print("candidates", len(D), "test years", test_years, flush=True)

    sel = {"rules": [], "ml": [], "rules+ml": [], "rank_ml": []}
    for y in test_years:
        train = D[D["exit"] < f"{y}-01-01"]
        test = D[D["date"].str[:4] == y]
        m = HistGradientBoostingRegressor(max_iter=200, learning_rate=0.05, max_leaf_nodes=15,
                                          min_samples_leaf=50, l2_regularization=1.0, random_state=0)
        m.fit(train[feat], train["r"].clip(-1.5, 3))
        tr_pred = m.predict(train[feat])
        frac = (train["score"] >= thr).mean()                    # how picky the rules were
        cut_ml = np.quantile(tr_pred, 1 - frac)                  # be equally picky
        cut_low = np.quantile(tr_pred[train["score"] >= thr], 1 / 3)
        pred = dict(zip(zip(test["t"], test["i"]), m.predict(test[feat])))
        for t, (df, sigs) in per_ticker.items():
            ys = [s for s in sigs if str(df.index[s[0]].year) == y]
            p = lambda s: pred.get((t, s[0]))
            choose = {
                "rules": [s for s in ys if s[1] >= thr],
                "ml": [(s[0], round(float(p(s)) * 100, 1), s[2], s[3]) for s in ys if p(s) is not None and p(s) >= cut_ml],
                "rules+ml": [s for s in ys if s[1] >= thr and p(s) is not None and p(s) >= cut_low],
                "rank_ml": [(s[0], round(float(p(s)) * 100, 1), s[2], s[3]) for s in ys if s[1] >= thr and p(s) is not None],
            }
            for name, lst in choose.items():
                for tr in bt.simulate(df, lst, -1e9, cost):
                    if abs(tr["r"]) > 20:
                        continue
                    tr["ticker"], tr["year"] = t, y
                    sel[name].append(tr)
        print(y, {k: len([x for x in v if x["year"] == y]) for k, v in sel.items()}, flush=True)

    imp = None
    try:
        from sklearn.inspection import permutation_importance
        last = D[D["exit"] < f"{test_years[-1]}-01-01"]
        m = HistGradientBoostingRegressor(max_iter=200, learning_rate=0.05, max_leaf_nodes=15, min_samples_leaf=50,
                                          l2_regularization=1.0, random_state=0).fit(last[feat], last["r"].clip(-1.5, 3))
        smp = last.sample(min(len(last), 5000), random_state=0)
        pi = permutation_importance(m, smp[feat], smp["r"].clip(-1.5, 3), n_repeats=3, random_state=0)
        imp = sorted(zip(feat, pi.importances_mean.round(4).tolist()), key=lambda x: -x[1])[:12]
    except Exception as e:
        print("importance failed", e)

    out = {"universe": a.universe, "period": a.period, "candidates": len(D), "test_years": test_years,
           "overall": {k: evaluate(v) for k, v in sel.items()},
           "by_year": {k: {y: bt.stats([x for x in v if x["year"] == y]) for y in test_years} for k, v in sel.items()},
           "top_features": imp}
    print("RESULT " + json.dumps(out, ensure_ascii=False))
    json.dump(out, open(BASE / "docs" / f"ml_bt_{a.universe}_{a.period}.json", "w"), ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
