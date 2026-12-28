"""Scans NASDAQ stocks and writes the results to results.json.

Usage:
    python scanner.py                 # by config.yaml
    python scanner.py --universe full # every NASDAQ stock (filtered by turnover)
    python scanner.py --tickers AAPL NVDA
"""
import argparse
import io
import json
import sys
import time
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path

import pandas as pd
import yaml

from engine import analyze

BASE = Path(__file__).parent

# NASDAQ-100 (reasonably current list; changes about once a year – edit here or use --universe full)
NDX100 = """AAPL MSFT NVDA AMZN GOOGL GOOG META AVGO TSLA COST NFLX TMUS ASML CSCO AMD PEP LIN
AZN INTU ADBE PLTR QCOM TXN ISRG AMGN BKNG HON AMAT CMCSA PDD ARM GILD PANW ADP MU LRCX
APP ADI KLAC SBUX MELI CRWD INTC VRTX MSTR CEG CDNS SNPS ABNB MAR CTAS ORLY DASH MDLZ PYPL
FTNT REGN WDAY CSX MRVL ADSK AEP ROP NXPI PCAR CHTR FAST MNST TTD PAYX CPRT AXON KDP ROST
EXC DDOG ZS FANG BKR CCEP VRSK XEL IDXX CTSH TEAM EA ODFL KHC GEHC LULU CSGP TTWO ANSS
DXCM ON CDW WBD BIIB MCHP GFS SHOP""".split()


def load_universe(cfg, override=None, tickers=None):
    if tickers:
        return tickers
    base = _base_universe(cfg, override)
    extra = [str(t).upper().strip() for t in (cfg["universe"].get("extra") or [])]
    return base + [t for t in extra if t and t not in base]


def _base_universe(cfg, override=None):
    src = override or cfg["universe"]["source"]
    if src == "custom":
        return cfg["universe"]["custom"]
    if src == "full":
        url = "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt"
        txt = urllib.request.urlopen(url, timeout=30).read().decode()
        df = pd.read_csv(io.StringIO(txt), sep="|")
        df = df[(df["Test Issue"] == "N") & (df["ETF"] == "N") & (df["Financial Status"] == "N")]
        syms = df["Symbol"].dropna().astype(str)
        return [s for s in syms if s.isalpha() and len(s) <= 5]
    return NDX100


def download(tickers, cfg):
    import yfinance as yf
    d = cfg["data"]
    out = {}
    for i in range(0, len(tickers), 100):  # batches of 100
        chunk = tickers[i:i + 100]
        raw = yf.download(chunk, period=d["period"], interval=d["interval"], group_by="ticker",
                          auto_adjust=True, threads=True, progress=False)
        for t in chunk:
            try:
                df = raw[t] if len(chunk) > 1 else raw
                if isinstance(df.columns, pd.MultiIndex):
                    df.columns = df.columns.get_level_values(-1)
                df = df.dropna(how="all")
                if len(df):
                    out[t] = df
            except KeyError:
                pass
        time.sleep(1)
    out = _backup(tickers, out, cfg)
    return out


def _backup(tickers, out, cfg):
    """If Yahoo returned less than half the stocks (or not the benchmark), fill the gap from a backup source."""
    bench = cfg["universe"].get("benchmark", "QQQ")
    missing = [t for t in tickers if t not in out]
    if not missing or (len(missing) < len(tickers) / 2 and bench in out) or len(missing) > 600:
        return out
    print(f"⚠️ Yahoo returned {len(out)}/{len(tickers)} – trying backup source for {len(missing)}", file=sys.stderr)
    try:
        import datasrc
        got, used = datasrc.fetch(missing)
        for t, df in got.items():
            df.attrs["source"] = used
            out[t] = df
        DATA_SOURCE["backup"] = used
        DATA_SOURCE["backup_count"] = len(got)
    except Exception as e:
        print("backup source failed:", e, file=sys.stderr)
    return out


DATA_SOURCE = {}


def session_of(ts_ny):
    """Which session an hourly bar belongs to (by its start time, New York time)."""
    m = ts_ny.hour * 60 + ts_ny.minute
    if 4 * 60 <= m < 9 * 60 + 30:
        return "pre"
    if 9 * 60 + 30 <= m < 16 * 60:
        return "regular"
    if 16 * 60 <= m < 20 * 60:
        return "post"
    return "overnight"


def patch_live_prices(data, cfg):
    """Updates the last daily bar with the latest hourly price (including extended/overnight hours).
    If the latest price belongs to a new trading day – adds a new partial bar."""
    import yfinance as yf
    syms = list(data)
    for i in range(0, len(syms), 100):
        chunk = syms[i:i + 100]
        try:
            raw = yf.download(chunk, period="5d", interval="60m", prepost=True, group_by="ticker",
                              auto_adjust=True, threads=True, progress=False)
        except Exception as e:
            print("live prices failed:", e, file=sys.stderr)
            continue
        for t in chunk:
            try:
                h = raw[t] if len(chunk) > 1 else raw
                if isinstance(h.columns, pd.MultiIndex):
                    h.columns = h.columns.get_level_values(-1)
                h = h.dropna(subset=["Close"])
                if h.empty:
                    continue
                ts = h.index[-1]
                ts_ny = ts.tz_convert("America/New_York") if ts.tzinfo else ts
                # Trade-date convention: trades after 21:00 ET belong to the next day
                day = (ts_ny + pd.Timedelta(hours=3)).normalize().tz_localize(None)
                px = float(h["Close"].iloc[-1])
                d = data[t]
                d.index = pd.DatetimeIndex(d.index).tz_localize(None)
                last = d.index[-1].normalize()
                if day > last:
                    d.loc[day] = {"Open": px, "High": px, "Low": px, "Close": px, "Volume": float("nan")}
                    d.attrs["partial"] = True
                elif day == last:
                    d.loc[d.index[-1], "Close"] = px
                    d.loc[d.index[-1], "High"] = max(d["High"].iloc[-1], px)
                    d.loc[d.index[-1], "Low"] = min(d["Low"].iloc[-1], px)
                    d.attrs["partial"] = True
                d.attrs["live_ts"] = ts_ny.strftime("%Y-%m-%d %H:%M ET")
                d.attrs["session"] = session_of(ts_ny)
                data[t] = d
            except Exception:
                pass
        time.sleep(1)


def _news_item(n):
    """yfinance returns news in two formats (old/new) – normalize to title/source/link/date."""
    c = n.get("content") or n
    title = c.get("title")
    src = (c.get("provider") or {}).get("displayName") or n.get("publisher")
    link = (c.get("canonicalUrl") or {}).get("url") or (c.get("clickThroughUrl") or {}).get("url") or n.get("link")
    date = c.get("pubDate") or c.get("displayTime")
    if not date and n.get("providerPublishTime"):
        date = datetime.utcfromtimestamp(n["providerPublishTime"]).isoformat()
    return {"title": title, "source": src, "link": link, "date": (date or "")[:10]} if title else None


def enrich(results, cfg):
    """For BUY/WATCH stocks: next earnings date. A BUY with a report within `block_days` → becomes WATCH
    (risk of a price gap through the stop)."""
    import yfinance as yf
    block = int((cfg.get("earnings") or {}).get("block_days", 5))
    today = pd.Timestamp.now(tz="Asia/Jerusalem").normalize().tz_localize(None)
    for r in results:
        if r["signal"] not in ("BUY", "WATCH"):
            continue
        try:
            cal = yf.Ticker(r["ticker"]).calendar or {}
            ed = cal.get("Earnings Date") if isinstance(cal, dict) else None
            if ed:
                d = pd.Timestamp(ed[0] if isinstance(ed, (list, tuple)) else ed)
                if d >= today - pd.Timedelta(days=1):
                    r["earnings"] = str(d.date())
                    r["earnings_days"] = int((d - today).days)
        except Exception:
            pass
        if r["signal"] == "BUY" and r.get("earnings_days") is not None and 0 <= r["earnings_days"] <= block:
            r["signal"] = "WATCH"
            r["blocked"] = f"דוח רבעוני בעוד {r['earnings_days']} ימים ({r['earnings']}), הכניסה נדחית עד אחרי הדוח"
        time.sleep(0.3)


FULL_WATCH = BASE / "docs" / "full_watch.json"
NAMES = BASE / "docs" / "names.json"


def load_names():
    """Company names from the official NASDAQ Trader lists: NASDAQ stocks + other exchanges (NYSE etc.)."""
    import re as _re
    out = {}
    for fname, col in (("otherlisted.txt", "ACT Symbol"), ("nasdaqlisted.txt", "Symbol")):
        try:
            txt = urllib.request.urlopen(f"https://www.nasdaqtrader.com/dynamic/SymDir/{fname}", timeout=30).read().decode()
            # dtype=str + keep_default_na=False: in pandas 3 astype(str) keeps NaN as float, and the symbol "NA" is a real symbol
            df = pd.read_csv(io.StringIO(txt), sep="|", dtype=str, keep_default_na=False)
            for sym, name in zip(df[col], df["Security Name"]):
                if not isinstance(sym, str) or not isinstance(name, str) or not sym or sym.startswith("File Creation"):
                    continue
                name = name.split(" - ")[0]
                name = _re.sub(r"\s+(Common Stock|Ordinary Shares|Class [A-Z].*)$", "", name).strip()
                out[sym.upper()] = name
        except Exception as e:
            print(f"names download failed ({fname}):", e, file=sys.stderr)
    return out


def write_sector_flow(data, results, folder, days=60, max_lookups=100):
    """Sector stream for the "market flow" tab: per sector, how many stocks were in a strong trend
    (close > SMA50 > SMA200) on each of the last 60 trading days. Sectors are cached in docs/sectors.json."""
    folder = Path(folder)
    cpath = folder / "sectors.json"
    try:
        cache = json.load(open(cpath, encoding="utf-8"))
    except Exception:
        cache = {}
    try:   # reuse what the live tracker already looked up
        cache.update({k: v for k, v in json.load(open(folder / "tracking.json", encoding="utf-8")).get("sectors", {}).items()
                      if k not in cache})
    except Exception:
        pass
    looked = 0
    for r in results:
        t = r["ticker"]
        if t in cache or looked >= max_lookups:
            continue
        try:
            import yfinance as yf
            cache[t] = yf.Ticker(t).info.get("sector") or "Unknown"
        except Exception:
            cache[t] = "Unknown"
        looked += 1
    json.dump(cache, open(cpath, "w", encoding="utf-8"), ensure_ascii=False, indent=0)
    counts, top, dates = {}, {}, None
    for r in results:
        df = data.get(r["ticker"])
        sec = cache.get(r["ticker"])
        if df is None or not sec or sec == "Unknown":
            continue
        c = df["Close"].dropna()
        if len(c) < 200 + days:
            continue
        s50, s200 = c.rolling(50).mean(), c.rolling(200).mean()
        strong = ((c > s50) & (s50 > s200)).iloc[-days:].astype(int).tolist()
        if dates is None:
            dates = [str(d.date()) for d in c.index[-days:]]
        if len(strong) != days:
            continue
        acc = counts.setdefault(sec, [0] * days)
        counts[sec] = [a + b for a, b in zip(acc, strong)]
        top.setdefault(sec, []).append((r.get("buy_score") or 0, r["ticker"]))
    out = {"dates": dates or [], "missing": sum(1 for r in results if r["ticker"] not in cache),
           "sectors": [{"n": k, "c": v, "stocks": len(top[k]), "top": [t for _, t in sorted(top[k], reverse=True)[:3]]}
                       for k, v in sorted(counts.items(), key=lambda kv: -sum(kv[1]))]}
    json.dump(out, open(folder / "sectors_flow.json", "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))
    print(f"sector flow: {len(out['sectors'])} sectors, {looked} new lookups, {out['missing']} without sector yet")


def write_flow(data, results, bench_sym, path, days=20):
    """Small file for the "market flow" tab: each stock's % path over the last 20 trading days."""
    out = []
    for r in results + [{"ticker": bench_sym}]:
        df = data.get(r["ticker"])
        if df is None or "Close" not in df:
            continue
        c = df["Close"].dropna()
        if len(c) < days + 1:
            continue
        c = c.iloc[-(days + 1):]
        base = float(c.iloc[0])
        if base <= 0:
            continue
        out.append(dict(t=r["ticker"], n=r.get("name"), s=r.get("buy_score"), sig=r.get("signal"),
                        b=bool(r.get("blocked")), p=[round((float(v) / base - 1) * 100, 2) for v in c],
                        d1=round((float(c.iloc[-1]) / float(c.iloc[-2]) - 1) * 100, 2), px=round(float(c.iloc[-1]), 2)))
    json.dump({"days": days, "rows": out}, open(path, "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))
    print(f"flow: {len(out)} stocks → {path}")


def write_charts(data, tickers, folder, days=180):
    """Small per-stock price files for the dashboard chart: close, SMA50, SMA200 for the last ~9 months."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    n = 0
    for t in tickers:
        df = data.get(t)
        if df is None or "Close" not in df:
            continue
        try:
            c = df["Close"].dropna()
            s50, s200 = c.rolling(50).mean(), c.rolling(200).mean()
            c, s50, s200 = c.iloc[-days:], s50.iloc[-days:], s200.iloc[-days:]
            r2 = lambda s: [None if pd.isna(v) else round(float(v), 2) for v in s]
            json.dump({"d": [str(d.date()) for d in c.index], "c": r2(c), "s50": r2(s50), "s200": r2(s200)},
                      open(folder / f"{t}.json", "w", encoding="utf-8"), separators=(",", ":"))
            n += 1
        except Exception as e:
            print(f"chart {t}: {e}", file=sys.stderr)
    print(f"charts: {n} files → {folder}")


def run(universe=None, tickers=None, out_path=BASE / "results.json"):
    out_path = Path(out_path)
    cfg = yaml.safe_load(open(BASE / "config.yaml", encoding="utf-8"))
    full = universe == "full"
    syms = load_universe(cfg, universe, tickers)
    promoted = set()
    if full:
        # daily full scan: higher liquidity bar (lower slippage), no hourly live prices/earnings (saves time)
        cfg["universe"]["min_dollar_volume_m"] = cfg["universe"].get("full_min_dollar_volume_m", 20)
        cfg["data"]["live_prices"] = False
    elif not tickers and FULL_WATCH.exists():
        # hourly scan: NASDAQ-100 + candidates the daily full scan found
        try:
            fw = json.load(open(FULL_WATCH, encoding="utf-8"))
            promoted = {t for t in fw.get("tickers", []) if t not in syms}
            syms = syms + sorted(promoted)
        except Exception as e:
            print("full_watch read failed:", e, file=sys.stderr)
    bench_sym = cfg["universe"]["benchmark"]
    data = download(list(dict.fromkeys(syms + [bench_sym])), cfg)
    if cfg["data"].get("live_prices", True):
        patch_live_prices(data, cfg)
    bench = data.get(bench_sym)

    results = []
    for t in syms:
        if t in data:
            try:
                r = analyze(t, data[t], bench, cfg)
                if r:
                    if data[t].attrs.get("session"):
                        r["session"] = data[t].attrs["session"]
                    try:  # 3-month return minus the benchmark's – used to rank stocks with equal scores
                        lb = int(cfg["buy_rules"]["relative_strength"].get("lookback", 63))
                        c, bc = data[t]["Close"].dropna(), bench["Close"].dropna()
                        r["rs_pct"] = round(float((c.iloc[-1] / c.iloc[-lb - 1] - bc.iloc[-1] / bc.iloc[-lb - 1]) * 100), 1)
                    except Exception:
                        pass
                    results.append(r)
            except Exception as e:  # one bad ticker doesn't stop the scan
                print(f"{t}: {e}", file=sys.stderr)

    names = load_names()
    # new listings you added (extra) – not enough history for a score yet (needs 220 trading days)
    young = []
    if not full:
        done = {r["ticker"] for r in results}
        for t in [str(x).upper() for x in (cfg["universe"].get("extra") or [])]:
            df = data.get(t)
            if t in done or df is None:
                continue
            c = df["Close"].dropna()
            if 0 < len(c) < 220:
                young.append(dict(ticker=t, name=names.get(t), price=round(float(c.iloc[-1]), 2),
                                  first_date=str(c.index[0].date()), first_close=round(float(c.iloc[0]), 2),
                                  bars=len(c), to_sma50=max(0, 50 - len(c)), to_score=220 - len(c),
                                  pct_since_first=round((float(c.iloc[-1]) / float(c.iloc[0]) - 1) * 100, 1),
                                  live_ts=df.attrs.get("live_ts"), session=df.attrs.get("session")))
    for r in results:
        if r["ticker"] in promoted:
            r["from_full"] = True
        if names.get(r["ticker"]):
            r["name"] = names[r["ticker"]]
    if not full and names:
        NAMES.parent.mkdir(parents=True, exist_ok=True)
        json.dump({r["ticker"]: r["name"] for r in results if r.get("name")} | {"QQQ": names.get("QQQ", "Invesco QQQ Trust")},
                  open(NAMES, "w", encoding="utf-8"), ensure_ascii=False)
    try:
        if not full:
            enrich(results, cfg)
    except Exception as e:
        print("enrich failed:", e, file=sys.stderr)

    order = {"BUY": 0, "WATCH": 1, "SELL": 2, "NONE": 3}
    results.sort(key=lambda r: (order[r["signal"]], -r["buy_score"], -r["sell_score"]))
    market = None
    try:
        bc = bench["Close"].dropna()
        px, m200, m50 = float(bc.iloc[-1]), float(bc.rolling(200).mean().iloc[-1]), float(bc.rolling(50).mean().iloc[-1])
        market = dict(symbol=bench_sym, price=round(px, 2), sma200=round(m200, 2), sma50=round(m50, 2),
                      pct_vs_sma200=round((px / m200 - 1) * 100, 2), weak=px < m200, golden=m50 > m200,
                      live_ts=bench.attrs.get("live_ts"), session=bench.attrs.get("session"))
    except Exception as e:
        print("market status failed:", e, file=sys.stderr)
    payload = {"generated": datetime.now(ZoneInfo("Asia/Jerusalem")).strftime("%Y-%m-%d %H:%M"),
               "generated_utc": datetime.now(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%SZ"),
               "scanned": len(syms), "analyzed": len(results), "market": market, "young": young, "data_source": DATA_SOURCE or None,
               "thresholds": cfg["thresholds"], "results": results}
    json.dump(payload, open(out_path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    if not full:
        try:
            write_charts(data, [r["ticker"] for r in results] + [y["ticker"] for y in young] + [bench_sym],
                         out_path.parent / "charts")
        except Exception as e:
            print("charts failed:", e, file=sys.stderr)
        try:
            write_flow(data, results, bench_sym, out_path.parent / "flow.json")
        except Exception as e:
            print("flow failed:", e, file=sys.stderr)
        try:
            write_sector_flow(data, results, out_path.parent)
        except Exception as e:
            print("sector flow failed:", e, file=sys.stderr)
    if full:
        min_score = cfg["thresholds"]["watch"] - 10   # also near the threshold – could cross it during the day
        base = set(load_universe(cfg, "ndx100"))
        cands = [r["ticker"] for r in results if r["buy_score"] >= min_score and r["ticker"] not in base]
        cands = sorted(cands, key=lambda t: -next(r["buy_score"] for r in results if r["ticker"] == t))[:150]
        json.dump({"generated": payload["generated"], "scanned": len(syms), "analyzed": len(results),
                   "tickers": cands}, open(FULL_WATCH, "w", encoding="utf-8"), ensure_ascii=False)
        print(f"full scan: {len(results)} analyzed · {len(cands)} candidates → {FULL_WATCH.name}")
    return payload


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--universe", choices=["ndx100", "full", "custom"])
    ap.add_argument("--tickers", nargs="*")
    ap.add_argument("--out", default=str(BASE / "results.json"))
    a = ap.parse_args()
    p = run(a.universe, a.tickers, a.out)
    for r in p["results"]:
        if r["signal"] in ("BUY", "SELL"):
            pl = r["plan"] or {}
            print(f'{r["signal"]:5} {r["ticker"]:6} buy={r["buy_score"]:3} sell={r["sell_score"]:3} '
                  f'price={r["price"]} entry={pl.get("entry", "-")} stop={pl.get("stop", "-")}')
    print(f'\n{p["analyzed"]} stocks analyzed → {a.out}')
