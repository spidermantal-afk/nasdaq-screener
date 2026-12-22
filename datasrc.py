"""
Backup price source, used only when Yahoo fails.
Tries the NASDAQ.com quote API first, then Stooq. Daily bars only (no pre/after-market).
"""
import io
import json
import sys
import time
import urllib.request
from datetime import date, timedelta

import pandas as pd

UA = {"User-Agent": "Mozilla/5.0 (compatible; nasdaq-screener)", "Accept": "application/json, text/csv, */*"}


def _get(url, timeout=20):
    req = urllib.request.Request(url, headers=UA)
    return urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "replace")


def stooq(t, days=760):
    txt = _get(f"https://stooq.com/q/d/l/?s={t.lower().replace('.', '-')}.us&i=d")
    if not txt.startswith("Date"):
        raise ValueError("stooq: " + txt[:60].strip())
    df = pd.read_csv(io.StringIO(txt), parse_dates=["Date"], index_col="Date")
    df = df[["Open", "High", "Low", "Close", "Volume"]].dropna(subset=["Close"])
    return df[df.index >= pd.Timestamp(date.today() - timedelta(days=days))]


def nasdaq(t, days=760):
    def num(s):
        try:
            return float(str(s).replace("$", "").replace(",", ""))
        except ValueError:
            return float("nan")
    for ac in ("stocks", "etf"):
        frm = (date.today() - timedelta(days=days)).isoformat()
        j = json.loads(_get(f"https://api.nasdaq.com/api/quote/{t}/historical?assetclass={ac}"
                            f"&fromdate={frm}&todate={date.today().isoformat()}&limit=9999"))
        rows = (((j.get("data") or {}).get("tradesTable") or {}).get("rows")) or []
        if rows:
            df = pd.DataFrame({"Open": [num(r["open"]) for r in rows], "High": [num(r["high"]) for r in rows],
                               "Low": [num(r["low"]) for r in rows], "Close": [num(r["close"]) for r in rows],
                               "Volume": [num(r["volume"]) for r in rows]},
                              index=pd.to_datetime([r["date"] for r in rows], format="%m/%d/%Y"))
            return df.sort_index().dropna(subset=["Close"])
    raise ValueError("nasdaq: no rows")


def fetch(tickers, log=print):
    """Daily bars for tickers from the first source that works. Returns {ticker: DataFrame}."""
    out, used = {}, None
    for name, fn in (("nasdaq", nasdaq), ("stooq", stooq)):
        if used and used != name:
            break
        fails = 0
        for t in [t for t in tickers if t not in out]:
            try:
                df = fn(t)
                if len(df):
                    out[t], used = df, name
            except Exception as e:
                fails += 1
                if fails <= 3:
                    print(f"backup {name} {t}: {e}", file=sys.stderr)
                if not used and fails >= 5:   # this source doesn't work at all – try the next one
                    break
            time.sleep(0.15)
    log(f"backup source: {used or 'none'} · {len(out)}/{len(tickers)} tickers")
    return out, used


if __name__ == "__main__":
    t = sys.argv[1:] or ["AAPL", "QQQ", "NVDA"]
    for name, fn in (("stooq", stooq), ("nasdaq", nasdaq)):
        try:
            df = fn(t[0])
            print(name, "OK", len(df), "bars, last", df.index[-1].date(), df["Close"].iloc[-1])
        except Exception as e:
            print(name, "FAILED", e)
