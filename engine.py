"""Indicators, scoring and stop-loss calculation for a single stock."""
import numpy as np
import pandas as pd


# ---------------------------- indicators ----------------------------
def sma(s, n):
    return s.rolling(n).mean()


def ema(s, n):
    return s.ewm(span=n, adjust=False).mean()


def rsi(close, n=14):
    d = close.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    rs = up / dn.replace(0, np.nan)
    return (100 - 100 / (1 + rs)).fillna(100)


def macd(close, fast=12, slow=26, sig=9):
    line = ema(close, fast) - ema(close, slow)
    return line, ema(line, sig)


def atr(df, n=14):
    pc = df["Close"].shift()
    tr = pd.concat([df["High"] - df["Low"],
                    (df["High"] - pc).abs(),
                    (df["Low"] - pc).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False).mean()


def _crossed(fast, slow, days, up=True):
    """Did `fast` cross `slow` (up or down) within the last `days` bars?"""
    diff = (fast - slow).dropna()
    if len(diff) < days + 1:
        return False
    w = diff.iloc[-(days + 1):]
    sign = np.sign(w.values)
    for i in range(1, len(sign)):
        if up and sign[i - 1] <= 0 < sign[i]:
            return True
        if not up and sign[i - 1] >= 0 > sign[i]:
            return True
    return False


# ---------------------------- analysis ------------------------------
def analyze(ticker, df, bench, cfg):
    """Returns a result dict, or None if there isn't enough data / liquidity."""
    df = df.dropna(subset=["Close"])
    if len(df) < 220:
        return None

    u = cfg["universe"]
    c, v = df["Close"], df["Volume"]
    price = float(c.iloc[-1])
    dollar_vol = float((c * v).dropna().tail(50).mean()) / 1e6
    if price < u["min_price"] or dollar_vol < u["min_dollar_volume_m"]:
        return None

    s50, s200 = sma(c, 50), sma(c, 200)
    r = rsi(c)
    m_line, m_sig = macd(c)
    a = atr(df, cfg["stop_loss"]["atr_period"])

    x = dict(price=price, sma50=float(s50.iloc[-1]), sma200=float(s200.iloc[-1]),
             rsi=float(r.iloc[-1]), atr=float(a.iloc[-1]),
             macd=float(m_line.iloc[-1]), macd_sig=float(m_sig.iloc[-1]))
    pct_above_50 = (price / x["sma50"] - 1) * 100
    vc = v.iloc[:-1] if df.attrs.get("partial") else v   # today's volume is partial → completed days only
    vc = vc.dropna()
    vol_ratio = float(vc.tail(5).mean() / vc.tail(50).mean())
    chg5 = float(c.iloc[-1] / c.iloc[-6] - 1)

    bench_ok, rs_ok = True, False
    if bench is not None and len(bench) > 200:
        bc = bench["Close"].dropna()
        bench_ok = bool(bc.iloc[-1] > sma(bc, 200).iloc[-1])
        lb = cfg["buy_rules"]["relative_strength"]["lookback"]
        rs_ok = (c.iloc[-1] / c.iloc[-lb - 1]) > (bc.iloc[-1] / bc.iloc[-lb - 1])

    # ---------------- buy rules ----------------
    br, bp = cfg["buy_rules"], cfg["buy_penalties"]
    recent_break = any(c.iloc[-i] > s50.iloc[-i] and c.iloc[-i - 1] <= s50.iloc[-i - 1]
                       for i in range(1, br["entry_zone"]["breakout_days"] + 1))
    buy_checks = {
        "golden_alignment": x["sma50"] > x["sma200"],
        "fresh_golden_cross": _crossed(s50, s200, br["fresh_golden_cross"]["lookback"], up=True),
        "price_above_both": price > x["sma50"] > x["sma200"],
        "sma200_rising": s200.iloc[-1] > s200.iloc[-1 - br["sma200_rising"]["lookback"]],
        "sma50_rising": s50.iloc[-1] > s50.iloc[-1 - br["sma50_rising"]["lookback"]],
        "entry_zone": (0 <= pct_above_50 <= br["entry_zone"]["max_above_pct"]) or recent_break,
        "rsi_healthy": br["rsi_healthy"]["low"] <= x["rsi"] <= br["rsi_healthy"]["high"],
        "macd_bullish": x["macd"] > x["macd_sig"],
        "volume_confirm": vol_ratio >= br["volume_confirm"]["ratio"] and chg5 > 0,
        "relative_strength": bool(rs_ok),
    }
    pen_checks = {
        "overextended": pct_above_50 > bp["overextended"]["pct"],
        "rsi_overbought": x["rsi"] > bp["rsi_overbought"]["level"],
        "weak_market": not bench_ok,
    }
    buy_hits = [{"rule": k, "desc": br[k]["desc"], "points": br[k]["points"], "hit": bool(h)}
                for k, h in buy_checks.items()]
    buy_hits += [{"rule": k, "desc": bp[k]["desc"], "points": bp[k]["points"], "hit": bool(h)}
                 for k, h in pen_checks.items()]
    buy_score = max(0, sum(h["points"] for h in buy_hits if h["hit"]))

    # ---------------- sell rules ----------------
    sr = cfg["sell_rules"]
    sell_checks = {
        "death_alignment": x["sma50"] < x["sma200"],
        "fresh_death_cross": _crossed(s50, s200, sr["fresh_death_cross"]["lookback"], up=False),
        "below_sma50": price < x["sma50"],
        "below_sma200": price < x["sma200"],
        "sma200_falling": s200.iloc[-1] < s200.iloc[-1 - sr["sma200_falling"]["lookback"]],
        "macd_bearish": x["macd"] < x["macd_sig"],
        "distribution": vol_ratio >= sr["distribution"]["ratio"] and chg5 < 0,
        "rsi_overbought": x["rsi"] > sr["rsi_overbought"]["level"],
    }
    sell_hits = [{"rule": k, "desc": sr[k]["desc"], "points": sr[k]["points"], "hit": bool(h)}
                 for k, h in sell_checks.items()]
    sell_score = sum(h["points"] for h in sell_hits if h["hit"])

    # ---------------- signal ----------------
    t = cfg["thresholds"]
    if buy_score >= t["buy"]:
        signal = "BUY"
    elif sell_score >= t["sell"]:
        signal = "SELL"
    elif buy_score >= t["watch"]:
        signal = "WATCH"
    else:
        signal = "NONE"

    blocked = None
    if signal == "BUY" and not bench_ok and (cfg.get("regime") or {}).get("block_buys_in_weak_market"):
        signal = "WATCH"
        blocked = "השוק חלש (QQQ מתחת ל-SMA200), לא נכנסים לעסקאות חדשות עד שהמגמה תתהפך"

    plan = trade_plan(df, x, pct_above_50, cfg) if signal in ("BUY", "WATCH") else None

    return dict(ticker=ticker, signal=signal, buy_score=int(buy_score), sell_score=int(sell_score),
                price=round(price, 2), sma50=round(x["sma50"], 2), sma200=round(x["sma200"], 2),
                pct_above_sma50=round(pct_above_50, 1), rsi=round(x["rsi"], 1),
                atr=round(x["atr"], 2), vol_ratio=round(vol_ratio, 2),
                dollar_vol_m=round(dollar_vol, 1), plan=plan,
                buy_rules=buy_hits, sell_rules=sell_hits,
                date=str(df.index[-1].date()), live_ts=df.attrs.get("live_ts"),
                market_weak=not bench_ok, **({"blocked": blocked} if blocked else {}))


def trade_plan(df, x, pct_above_50, cfg):
    """Entry, stop loss and targets."""
    sl = cfg["stop_loss"]
    a = x["atr"]
    overext = pct_above_50 > cfg["buy_rules"]["entry_zone"]["max_above_pct"]

    if overext:
        entry = x["sma50"] * (1 + sl["pullback_entry_pct"] / 100)
        entry_type = "LIMIT"     # wait for a pullback
    else:
        entry = x["price"]
        entry_type = "NOW"

    swing_low = float(df["Low"].tail(sl["structure_lookback"]).min())
    structure = min(swing_low, x["sma50"]) - sl["structure_buffer_atr"] * a
    if overext:  # the swing low is far above the limit entry → use SMA50 as anchor
        structure = x["sma50"] - sl["structure_buffer_atr"] * a

    stop = max(structure, entry - sl["max_atr_mult"] * a)        # no wider than N×ATR
    stop = max(stop, entry * (1 - sl["max_loss_pct"] / 100))     # no wider than 8%
    stop = min(stop, entry - sl["min_atr_mult"] * a)             # no tighter than 1×ATR
    stop = min(stop, entry * 0.99)    # never closer than 1% – broken data with ATR 0 once gave stop == entry

    risk = entry - stop
    return dict(entry_type=entry_type, entry=round(entry, 2), stop=round(stop, 2),
                risk_pct=round(risk / entry * 100, 1),
                targets=[round(entry + k * risk, 2) for k in sl["targets_r"]],
                trailing="אחרי רווח של 1R: יציאה בסגירה מתחת ל-SMA50. יעד ראשי 2R")
