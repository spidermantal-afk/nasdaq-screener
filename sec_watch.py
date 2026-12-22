"""Alerts from SEC (EDGAR) filings for the stocks in the scan – runs after each scan.

What triggers an alert:
  🔑 Form 4 – an insider (CEO/CFO/director/10% holder) BOUGHT on the open market (code P) above a set amount.
             When several insiders buy within 14 days it is flagged as a "cluster" (stronger).
  📄 8-K   – a material event: agreement/acquisition, CEO/CFO change, delisting, etc. (results/press releases are skipped).
  🦈 13D   – an activist investor crossed 5%.

Source: EDGAR's "latest filings" feeds (free, official). The SEC requires a User-Agent with contact details –
set sec.user_agent in config.yaml.
State (filings already seen + purchase history) is saved to docs/sec_state.json.
"""
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

BASE = Path(__file__).parent
STATE = BASE / "docs" / "sec_state.json"
RESULTS = BASE / "docs" / "results.json"
FEED = "https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type={t}&owner=include&count=100&start={s}&output=atom"

ITEMS_8K = {  # material items only (2.02 results, 7.01/9.01 press releases/exhibits are skipped)
    "1.01": "הסכם מהותי חדש", "1.02": "סיום הסכם מהותי", "1.03": "פשיטת רגל",
    "2.01": "השלמת רכישה/מכירה של נכסים", "2.05": "תוכנית צמצומים/ארגון מחדש", "2.06": "מחיקת נכסים מהותית",
    "3.01": "אזהרת מחיקה מהמסחר", "4.01": "החלפת רואה חשבון", "4.02": "דוחות קודמים לא אמינים",
    "5.01": "שינוי שליטה", "5.02": "חילופי מנכ\"ל/סמנכ\"ל כספים/דירקטורים", "8.01": "אירוע מהותי אחר",
}


# ------------------------------------------------------------------ http
def ua(cfg):
    """SEC requires a name + a real email. Taken from the SEC_USER_AGENT Secret (preferred, not public) or from config."""
    return (os.getenv("SEC_USER_AGENT") or (cfg.get("sec") or {}).get("user_agent")
            or "nasdaq-screener spidermantal-afk@users.noreply.github.com").strip()


def get(url, agent, tries=3):
    import gzip
    import urllib.error
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": agent, "Accept-Encoding": "gzip, deflate",
                                                       "Host": urllib.parse.urlparse(url).netloc})
            with urllib.request.urlopen(req, timeout=30) as r:
                data = r.read()
                return gzip.decompress(data) if r.headers.get("Content-Encoding") == "gzip" else data
        except urllib.error.HTTPError as e:
            body = e.read()[:300].decode("utf-8", "replace")
            print(f"SEC answered {e.code} for {url}\nUser-Agent sent: {agent}\n{body}", file=sys.stderr)
            if e.code in (401, 403) or i == tries - 1:
                raise SystemExit(f"SEC blocked the request ({e.code}). Make sure the SEC_USER_AGENT Secret "
                                 f"holds a name + real email, e.g.: Rotem Screener rotem@gmail.com")
            time.sleep(2 * (i + 1))
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(2 * (i + 1))
    return b""


# ------------------------------------------------------------------ feeds
NS = {"a": "http://www.w3.org/2005/Atom"}


def utc(ts):
    """'2026-12-18T16:05:12-05:00' → '2026-12-18T21:05:12' (UTC), for consistent comparison."""
    try:
        return datetime.fromisoformat(ts.strip()).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    except Exception:
        return ""


def parse_feed(xml_bytes):
    """Returns a list of {form, name, cik, role, link, acc, updated, summary}."""
    out = []
    root = ET.fromstring(xml_bytes)
    for e in root.findall("a:entry", NS):
        title = (e.findtext("a:title", "", NS) or "").strip()
        m = re.match(r"(.+?) - (.+) \((\d{10})\) \((\w[\w ]*)\)", title)
        if not m:
            continue
        link = (e.find("a:link", NS).get("href") if e.find("a:link", NS) is not None else "")
        acc = re.search(r"(\d{10}-\d{2}-\d{6})", link or "") or re.search(r"(\d{10}-\d{2}-\d{6})", e.findtext("a:id", "", NS))
        out.append(dict(form=m.group(1).strip(), name=m.group(2).strip(), cik=str(int(m.group(3))),
                        role=m.group(4).strip(), link=link, acc=acc.group(1) if acc else None,
                        updated=utc(e.findtext("a:updated", "", NS)),
                        summary=e.findtext("a:summary", "", NS) or ""))
    return out


def recent(form, agent, since, max_pages=10):
    """All filings of a form type since `since` (newest first, page by page)."""
    items = []
    for p in range(max_pages):
        try:
            page = parse_feed(get(FEED.format(t=urllib.request.quote(form), s=p * 100), agent))
        except Exception as e:
            print(f"feed {form} page {p} failed: {e}", file=sys.stderr)
            break
        if not page:
            break
        items += page
        if page[-1]["updated"] and page[-1]["updated"] < since:
            break
        time.sleep(0.25)
    return [x for x in items if x["updated"] >= since]


# ------------------------------------------------------------------ Form 4
def form4_xml(item, agent):
    """Finds the raw XML file of a Form 4 through the filing's index.json."""
    acc = item["acc"].replace("-", "")
    base = f"https://www.sec.gov/Archives/edgar/data/{item['cik']}/{acc}/"
    idx = json.loads(get(base + "index.json", agent))
    for f in idx.get("directory", {}).get("item", []):
        n = f.get("name", "")
        if n.endswith(".xml") and not n.startswith("xsl") and "index" not in n:
            return get(base + n, agent), base
    return None, base


def parse_form4(xml_bytes):
    """Open-market purchases (code P) from a Form 4. Returns (owner, title, [(date, shares, price)])."""
    root = ET.fromstring(xml_bytes)
    t = lambda path: (root.findtext(path) or "").strip()
    owner = t("reportingOwner/reportingOwnerId/rptOwnerName")
    rel = root.find("reportingOwner/reportingOwnerRelationship")
    roles = []
    if rel is not None:
        if (rel.findtext("isDirector") or "").strip() in ("1", "true"):
            roles.append("דירקטור")
        if (rel.findtext("isOfficer") or "").strip() in ("1", "true"):
            roles.append((rel.findtext("officerTitle") or "נושא משרה").strip())
        if (rel.findtext("isTenPercentOwner") or "").strip() in ("1", "true"):
            roles.append("בעל 10%+")
    buys = []
    for tr in root.findall("nonDerivativeTable/nonDerivativeTransaction"):
        code = (tr.findtext("transactionCoding/transactionCode") or "").strip()
        ad = (tr.findtext("transactionAmounts/transactionAcquiredDisposedCode/value") or "").strip()
        if code != "P" or ad != "A":
            continue
        try:
            sh = float(tr.findtext("transactionAmounts/transactionShares/value") or 0)
            px = float(tr.findtext("transactionAmounts/transactionPricePerShare/value") or 0)
        except ValueError:
            continue
        buys.append(((tr.findtext("transactionDate/value") or "").strip()[:10], sh, px))
    return owner, " / ".join(roles), t("issuer/issuerTradingSymbol").upper(), buys


# ------------------------------------------------------------------ filing summary
def _text(html_bytes):
    import html as _h
    t = html_bytes.decode("utf-8", "replace")
    t = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", t)
    t = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>", "\n", t)
    t = _h.unescape(re.sub(r"<[^>]+>", " ", t)).replace("\xa0", " ")
    t = re.sub(r"[ \t]+", " ", t)
    return re.sub(r"\n\s*\n+", "\n", t).strip()


def _sentences(t, max_chars=320):
    t = re.sub(r"\s+", " ", t).strip()
    out = ""
    for s in re.split(r"(?<=[.!?])\s+(?=[A-Z])", t):
        if len(out) + len(s) > max_chars:
            break
        out += (" " if out else "") + s
    return out or t[:max_chars].rsplit(" ", 1)[0] + "…"


def summarize_8k(item, items, agent):
    """Short summary from the filing itself: the important item's text, or the headline/opening of the press release
    (EX-99.1) when the item only says 'see the attached release'."""
    acc = item["acc"].replace("-", "")
    base = f"https://www.sec.gov/Archives/edgar/data/{item['cik']}/{acc}/"
    files = json.loads(get(base + "index.json", agent)).get("directory", {}).get("item", [])
    htm = [f["name"] for f in files if f["name"].lower().endswith((".htm", ".html")) and "index" not in f["name"].lower()]
    ex99 = [n for n in htm if re.search(r"ex-?99", n, re.I)]
    main = [n for n in htm if n not in ex99]
    snippet = ""
    if main:
        body = _text(get(base + main[0], agent)[:600000])
        for code in items:
            m = re.search(rf"Item\s*{re.escape(code)}\.?\s*[^\n]{{0,120}}\n?(.{{40,1500}}?)(?=Item\s*\d\.\d\d|SIGNATURE|$)", body, re.S | re.I)
            if m:
                snippet = _sentences(m.group(1))
                break
    if ex99 and (not snippet or re.search(r"Exhibit\s*99|press release", snippet, re.I)):
        pr = _text(get(base + ex99[0], agent)[:600000])
        lines = [l.strip() for l in pr.split("\n") if len(l.split()) >= 4
                 and not re.search(r"^(Exhibit|FOR IMMEDIATE|Contact|Media|Investor|\(?Nasdaq)", l.strip(), re.I)]
        if lines:
            head = lines[0] if len(lines[0]) <= 160 else ""
            body2 = _sentences(" ".join(lines[1:] if head else lines), 260)
            snippet = (head + " — " if head else "") + body2
    return snippet


# ------------------------------------------------------------------ main
def money(v):
    return f"${v / 1e6:.1f}M" if v >= 1e6 else f"${v / 1e3:.0f}K"


WATCH_NOTE = "\n<i>ℹ️ מידע לרשימת מעקב, לא איתות קנייה</i>"
ALWAYS = set()   # stocks that always get filing alerts (config sec: always), filled in main()


def score_line(tk, res):
    r = res.get(tk)
    if not r:
        if tk in ALWAYS:
            return "📊 מניה חדשה: עדיין אין מספיק היסטוריה לציון (צריך 220 ימי מסחר)" + WATCH_NOTE
        return "📊 לא בסריקה" + WATCH_NOTE
    s = f'📊 ציון במערכת: {r["buy_score"]} · {dict(BUY="קנייה", WATCH="מעקב", SELL="מכירה").get(r["signal"], "ללא איתות")}'
    if r.get("plan"):
        p = r["plan"]
        s += f' · כניסה {p["entry"]} · סטופ {p["stop"]}'
    return s + WATCH_NOTE


def main():
    cfg = yaml.safe_load(open(BASE / "config.yaml", encoding="utf-8"))
    scfg = cfg.get("sec") or {}
    agent = ua(cfg)
    min_buy = float(scfg.get("min_insider_buy_usd", 100000))
    # companies whose 8-Ks are routine (e.g. Strategy's weekly bitcoin purchases) – no 8-K alert,
    # insider buys and 13D still alert. Change in config.yaml under sec: ignore_8k
    ignore_8k = {str(t).upper() for t in scfg.get("ignore_8k", ["MSTR"])}
    # filing alerts only for stocks with a score of at least min_score (default 55) – stocks you hold always get them
    min_score = int(scfg.get("min_score", 55))
    held = {str(t).upper() for t in ((cfg.get("notify") or {}).get("holdings") or [])}
    # always get filing alerts, whatever the score – e.g. new listings with no score yet. config.yaml → sec: always
    ALWAYS.update(str(t).upper() for t in scfg.get("always", ["ANT"]))
    held |= ALWAYS

    def relevant(tk):
        r = res_all.get(tk)
        return tk in held or (r is not None and r.get("buy_score", 0) >= min_score)

    from scanner import load_universe
    universe = set(load_universe(cfg)) | ALWAYS
    res = {}
    if RESULTS.exists():
        res = {r["ticker"]: r for r in json.load(open(RESULTS, encoding="utf-8"))["results"]}
    res_all = res

    tick_map = json.loads(get("https://www.sec.gov/files/company_tickers.json", agent))
    cik2tk = {str(v["cik_str"]): v["ticker"].upper() for v in tick_map.values() if v["ticker"].upper() in universe}

    first = not STATE.exists()
    state = json.load(open(STATE, encoding="utf-8")) if not first else {"seen": [], "buys": []}
    seen = set(state["seen"])
    now = datetime.now(timezone.utc)
    since = state.get("last_run") or (now - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%S")
    since = min(since, (now - timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%S"))  # overlap – seen prevents duplicates

    msgs = []

    # ---- Form 4: insider purchases
    for it in recent("4", agent, since):
        if it["role"] != "Issuer" or it["cik"] not in cik2tk or not it["acc"] or it["acc"] in seen:
            continue
        seen.add(it["acc"])
        tk = cik2tk[it["cik"]]
        try:
            x, base = form4_xml(it, agent)
            if not x:
                continue
            owner, role, _, buys = parse_form4(x)
        except Exception as e:
            print(f"form4 {tk} {it['acc']}: {e}", file=sys.stderr)
            continue
        val = sum(s * p for _, s, p in buys)
        if not buys:
            continue
        state["buys"].append(dict(ticker=tk, owner=owner, role=role, value=round(val),
                                  date=max(d for d, _, _ in buys), acc=it["acc"]))
        if first or val < min_buy or not relevant(tk):
            continue
        cutoff = (now - timedelta(days=14)).strftime("%Y-%m-%d")
        recent_buys = [b for b in state["buys"] if b["ticker"] == tk and b["date"] >= cutoff]
        owners = {b["owner"] for b in recent_buys}
        total = sum(b["value"] for b in recent_buys)
        avg_px = sum(s * p for _, s, p in buys) / max(sum(s for _, s, _ in buys), 1)
        head = "🔑🔑 <b>קניית מנהלים, כמה מנהלים יחד</b>" if len(owners) >= 2 else "🔑 <b>קניית מנהל</b>"
        msgs.append(f"{head}: <b>{tk}</b>\n{owner} ({role or 'insider'}) קנה ב־{money(val)} במחיר ממוצע {avg_px:.2f}"
                    + (f"\nב־14 הימים האחרונים: {len(owners)} מנהלים, סה\"כ {money(total)}" if len(owners) >= 2 else "")
                    + f"\n{score_line(tk, res)}\n📄 <a href=\"{it['link']}\">הדיווח ב־SEC</a>")

    # ---- 8-K: material events
    for it in recent("8-K", agent, since):
        if it["cik"] not in cik2tk or not it["acc"] or it["acc"] in seen:
            continue
        seen.add(it["acc"])
        items = sorted(set(re.findall(r"Item (\d\.\d\d)", it["summary"])))
        important = [i for i in items if i in ITEMS_8K]
        tk = cik2tk[it["cik"]]
        if first or not important or tk in ignore_8k or not relevant(tk):
            continue
        try:
            summ = summarize_8k(it, important, agent)
        except Exception as e:
            print(f"summary {tk}: {e}", file=sys.stderr)
            summ = ""
        import html as _h
        msgs.append(f"📄 <b>דיווח מהותי (8-K): {tk}</b>\n" + "\n".join(f"• {ITEMS_8K[i]} (Item {i})" for i in important)
                    + (f"\n📝 <b>מה כתוב בדיווח:</b> <i>{_h.escape(summ)}</i>" if summ else "")
                    + f"\n{score_line(tk, res)}\n📄 <a href=\"{it['link']}\">הדיווח ב־SEC</a>")

    # ---- 13D: activist above 5%
    for form in ("SCHEDULE 13D", "SC 13D"):
        feed = recent(form, agent, since, max_pages=3)
        filers = {x["acc"]: x["name"] for x in feed if x["role"].lower().startswith("filed")}
        for it in feed:
            if it["role"] != "Subject" or it["cik"] not in cik2tk or not it["acc"] or it["acc"] in seen:
                continue
            seen.add(it["acc"])
            tk = cik2tk[it["cik"]]
            if first or not relevant(tk):
                continue
            who = filers.get(it["acc"])
            msgs.append(f"🦈 <b>משקיע אקטיביסטי עבר 5%: {tk}</b> ({it['form']})"
                        + (f"\nהמשקיע: <b>{who}</b>" if who else "")
                        + f"\n{score_line(tk, res)}"
                        f"\n📄 <a href=\"{it['link']}\">הדיווח ב־SEC</a>")

    # ---- save state
    keep = (now - timedelta(days=30)).strftime("%Y-%m-%d")
    state["buys"] = [b for b in state["buys"] if b["date"] >= keep]
    state["seen"] = list(seen)[-5000:]
    state["last_run"] = now.strftime("%Y-%m-%dT%H:%M:%S")
    STATE.parent.mkdir(parents=True, exist_ok=True)
    json.dump(state, open(STATE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"{'first run – saved state only' if first else ''} alerts: {len(msgs)} · buys stored: {len(state['buys'])}")

    if msgs:
        import notify
        token, chat = os.getenv("TELEGRAM_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
        if token and not chat:
            chat = notify.discover_chat_id(token)
        if token and chat:
            for m in msgs[:12]:
                notify.send(m, token, chat)
            if len(msgs) > 12:
                notify.send(f"…ועוד {len(msgs) - 12} דיווחים מ־SEC", token, chat)


if __name__ == "__main__":
    main()
