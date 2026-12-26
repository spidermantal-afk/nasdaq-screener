"""
🛡️ Risk analyst agent – reads the news and SEC filings of each new BUY and looks for red flags
that the moving-average rules can't see (pending acquisition, share offering, lawsuit, FDA decision,
guidance cut, going-concern doubt…).

It never changes a score or blocks a signal: it only adds a note to the alert, and the live tracker
records its verdict so we can later measure whether its red flags were right.

Runs after scanner.py, before tracker.py / notify.py. Needs the ANTHROPIC_API_KEY Secret –
without it the script does nothing (the rest of the system is unaffected).
Each stock is checked at most once a day (cache in docs/agent_cache.json).

python risk_agent.py            # normal run
python risk_agent.py --test NVDA  # check one stock and print the answer (no files changed)
"""
import argparse
import json
import os
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

BASE = Path(__file__).parent
RESULTS = BASE / "docs" / "results.json"
CACHE = BASE / "docs" / "agent_cache.json"
TZ = ZoneInfo("Asia/Jerusalem")

IMPORTANT_FORMS = {"8-K", "S-1", "S-3", "S-3ASR", "424B1", "424B2", "424B3", "424B4", "424B5", "F-3",
                   "SC 13D", "SCHEDULE 13D", "SC TO-T", "SC 14D9", "DEFM14A", "PREM14A", "425", "NT 10-K",
                   "NT 10-Q", "10-Q", "10-K", "S-4", "15-12G", "25-NSE"}

SYSTEM = """You are a careful equity risk analyst. A rules-based trend system just flagged a US stock as a BUY.
Your only job: look at the news headlines and SEC filings below and decide whether there is a RED FLAG that a
trend-following trader must know before entering. Red flags: pending acquisition / merger (price pinned to deal
price), share offering or dilution (S-3, 424B, ATM), going-concern doubt, delisting / reverse split, major lawsuit
or investigation, FDA / clinical binary event in the coming days, guidance cut, CEO/CFO sudden exit, accounting
restatement, short-seller report, bankruptcy risk.
Rules:
- Use ONLY the items provided. Never invent facts. If the items don't show a red flag, say so.
- Ordinary news (analyst upgrades, product launches, conference talks, routine 10-Q) is NOT a red flag.
- Answer in Hebrew, short and plain, for a retail trader.
Reply with JSON only: {"flag": "red" | "none", "note": "<one or two short Hebrew sentences>"}"""


def cfg_agent():
    cfg = yaml.safe_load(open(BASE / "config.yaml", encoding="utf-8"))
    a = cfg.get("agent") or {}
    return cfg, dict(enabled=a.get("enabled", True), model=a.get("model", "claude-sonnet-5-5"),
                     max_calls_per_run=int(a.get("max_calls_per_run", 12)),
                     monthly_cap=int(a.get("monthly_cap", 300)))


# ---------------- inputs: news + SEC filings ----------------
def news(t, days=14, n=15):
    out = []
    try:
        import yfinance as yf
        items = yf.Ticker(t).news or []
    except Exception as e:
        print(f"news {t}: {e}", file=sys.stderr)
        return out
    since = datetime.now(timezone.utc) - timedelta(days=days)
    for it in items:
        c = it.get("content") or it
        title = c.get("title") or ""
        pub = c.get("pubDate") or c.get("displayTime")
        ts = None
        if pub:
            try:
                ts = datetime.fromisoformat(pub.replace("Z", "+00:00"))
            except ValueError:
                pass
        elif it.get("providerPublishTime"):
            ts = datetime.fromtimestamp(it["providerPublishTime"], timezone.utc)
        if ts and ts < since:
            continue
        summ = (c.get("summary") or c.get("description") or "")[:300]
        src = ((c.get("provider") or {}).get("displayName") if isinstance(c.get("provider"), dict) else it.get("publisher")) or ""
        if title:
            out.append(f"[{ts.date() if ts else '?'}] {title} ({src}) {summ}".strip())
        if len(out) >= n:
            break
    return out


_CIK = None


def filings(t, cfg, days=30):
    global _CIK
    try:
        import sec_watch as sw
        agent = sw.ua(cfg)
        if _CIK is None:
            m = json.loads(sw.get("https://www.sec.gov/files/company_tickers.json", agent))
            _CIK = {v["ticker"].upper(): int(v["cik_str"]) for v in m.values()}
        cik = _CIK.get(t.upper())
        if not cik:
            return []
        j = json.loads(sw.get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json", agent))
    except SystemExit as e:
        print(f"filings {t}: {e}", file=sys.stderr)
        return []
    except Exception as e:
        print(f"filings {t}: {e}", file=sys.stderr)
        return []
    r = j.get("filings", {}).get("recent", {})
    since = (datetime.now(TZ) - timedelta(days=days)).date().isoformat()
    out = []
    for form, date, desc, items in zip(r.get("form", []), r.get("filingDate", []),
                                       r.get("primaryDocDescription", []), r.get("items") or [""] * len(r.get("form", []))):
        if date < since:
            break
        if form in IMPORTANT_FORMS:
            out.append(f"[{date}] {form}" + (f" items {items}" if items else "") + (f" – {desc}" if desc else ""))
    return out[:15]


# ---------------- the model ----------------
def ask(t, r, nws, fil, model, key):
    p = r.get("plan") or {}
    user = (f"Stock: {t} ({r.get('name') or ''}). Price {r['price']}, system score {r['buy_score']}/100, "
            f"planned entry {p.get('entry')}, stop {p.get('stop')}."
            + (f" Next earnings: {r['earnings']}." if r.get("earnings") else "")
            + "\n\nNews headlines (last 14 days):\n" + ("\n".join(nws) or "(none found)")
            + "\n\nSEC filings (last 30 days):\n" + ("\n".join(fil) or "(none found)"))
    body = json.dumps({"model": model, "max_tokens": 300, "system": SYSTEM,
                       "messages": [{"role": "user", "content": user}]}).encode()
    req = urllib.request.Request("https://api.anthropic.com/v1/messages", body, headers={
        "x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    res = json.loads(urllib.request.urlopen(req, timeout=60).read())
    txt = "".join(b.get("text", "") for b in res.get("content", []) if b.get("type") == "text").strip()
    txt = txt[txt.find("{"): txt.rfind("}") + 1]
    v = json.loads(txt)
    flag = "red" if str(v.get("flag")).lower() == "red" else "none"
    return dict(flag=flag, note=str(v.get("note", "")).strip()[:300], news=len(nws), filings=len(fil),
                model=model, at=datetime.now(TZ).strftime("%Y-%m-%d %H:%M"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", help="check one ticker and print the result")
    a = ap.parse_args()
    cfg, ac = cfg_agent()
    key = os.getenv("ANTHROPIC_API_KEY", "").strip()

    if a.test:
        t = a.test.upper()
        nws, fil = news(t), filings(t, cfg)
        print(f"{t}: {len(nws)} news, {len(fil)} filings")
        for x in nws + fil:
            print("  ", x)
        if key:
            print(ask(t, {"price": "?", "buy_score": "?", "plan": {}}, nws, fil, ac["model"], key))
        else:
            print("(no ANTHROPIC_API_KEY – inputs only)")
        return

    if not ac["enabled"]:
        print("agent disabled in config")
        return
    if not key:
        print("agent: no ANTHROPIC_API_KEY secret – skipped")
        return
    res = json.load(open(RESULTS, encoding="utf-8"))
    try:
        cache = json.load(open(CACHE, encoding="utf-8"))
    except Exception:
        cache = {}
    today = datetime.now(TZ).date().isoformat()
    month = today[:7]
    used = cache.setdefault("_usage", {}).get(month, 0)
    buys = sorted([r for r in res["results"] if r["signal"] == "BUY" and r.get("plan")], key=lambda r: -r["buy_score"])
    calls = 0
    for r in buys:
        t = r["ticker"]
        hit = cache.get(t)
        if hit and hit.get("date") == today:
            r["risk"] = hit["risk"]
            continue
        if calls >= ac["max_calls_per_run"] or used + calls >= ac["monthly_cap"]:
            print(f"agent: limit reached ({calls} this run, {used + calls}/{ac['monthly_cap']} this month)")
            break
        try:
            v = ask(t, r, news(t), filings(t, cfg), ac["model"], key)
            calls += 1
            r["risk"] = v
            cache[t] = {"date": today, "risk": v}
            print(f"agent {t}: {v['flag']} – {v['note']}")
        except Exception as e:
            print(f"agent {t} failed: {e}", file=sys.stderr)
    cache["_usage"][month] = used + calls
    for t in [k for k, v in cache.items() if k != "_usage" and v.get("date", "") < (datetime.now(TZ) - timedelta(days=30)).date().isoformat()]:
        cache.pop(t)
    json.dump(res, open(RESULTS, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    json.dump(cache, open(CACHE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"agent: {calls} checks this run · {used + calls}/{ac['monthly_cap']} this month")


if __name__ == "__main__":
    main()
