"""Health checks – a Telegram alert when the system isn't working properly.

  python health.py check  → after the scan: few stocks analyzed (Yahoo broken?) or stale data.
  python health.py fail   → runs only if a step in the workflow failed (if: failure()).

Throttling: an alert at the first failure, then once every 6 consecutive failures (≈ every 6 hours) – not every hour.
"""
import json
import os
import sys
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

BASE = Path(__file__).parent
HEALTH = BASE / "docs" / "health.json"


def send(text):
    import notify
    token, chat = os.getenv("TELEGRAM_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if token and not chat:
        chat = notify.discover_chat_id(token)
    if token and chat:
        notify.send(text, token, chat, _expand=False)   # system health – only to you
    print(text)


def run_link():
    s, r, i = os.getenv("GITHUB_SERVER_URL"), os.getenv("GITHUB_REPOSITORY"), os.getenv("GITHUB_RUN_ID")
    return f"{s}/{r}/actions/runs/{i}" if s and r and i else ""


def previous_failures():
    """How many runs of the workflow before this one failed in a row (GitHub API)."""
    repo, token = os.getenv("GITHUB_REPOSITORY"), os.getenv("GITHUB_TOKEN")
    if not repo or not token:
        return 0
    try:
        req = urllib.request.Request(
            f"https://api.github.com/repos/{repo}/actions/workflows/scan.yml/runs?per_page=30&status=completed",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
        runs = json.load(urllib.request.urlopen(req, timeout=20))["workflow_runs"]
    except Exception as e:
        print("GitHub API failed:", e, file=sys.stderr)
        return 0
    n = 0
    for r in runs:
        if str(r["id"]) == os.getenv("GITHUB_RUN_ID"):
            continue
        if r["conclusion"] == "failure":
            n += 1
        else:
            break
    return n


def fail():
    n = previous_failures()
    if n == 0 or (n + 1) % 6 == 0:
        send(f"❌ <b>הסריקה נכשלה</b>" + (f" ({n + 1} פעמים ברצף)" if n else "")
             + "\nההתראות והמעקב לא מתעדכנים עד שזה יסתדר. בדרך כלל זו תקלה זמנית אצל Yahoo או GitHub."
             + (f'\n<a href="{run_link()}">לפרטי הריצה</a>' if run_link() else ""))
    else:
        print(f"failure #{n + 1} in a row – alert throttled")


def check():
    p = BASE / "docs" / "results.json"
    if not p.exists():
        return
    res = json.load(open(p, encoding="utf-8"))
    problems = []
    scanned, analyzed = res.get("scanned", 0), res.get("analyzed", 0)
    if scanned and analyzed < scanned * 0.5:
        problems.append(f"רק {analyzed} מתוך {scanned} מניות נותחו. ייתכן ש־Yahoo חוסם או מחזיר נתונים חלקיים")
    dates = [r.get("date") for r in res.get("results", []) if r.get("date")]
    if dates:
        last = max(dates)
        age = (datetime.now(ZoneInfo("America/New_York")).date() - datetime.fromisoformat(last).date()).days
        if age > 4:
            problems.append(f"הנתון האחרון הוא מ־{last}, לפני {age} ימים. הנתונים לא מתעדכנים")

    state = json.load(open(HEALTH, encoding="utf-8")) if HEALTH.exists() else {"bad": 0}
    if problems:
        state["bad"] = state.get("bad", 0) + 1
        if state["bad"] == 1 or state["bad"] % 6 == 0:
            send("⚠️ <b>בעיה בנתונים</b>\n" + "\n".join(f"• {x}" for x in problems)
                 + (f'\n<a href="{run_link()}">לפרטי הריצה</a>' if run_link() else ""))
    else:
        if state.get("bad", 0) >= 1:
            send("✅ הנתונים חזרו להתעדכן כרגיל.")
        state["bad"] = 0
    state["checked"] = datetime.now(ZoneInfo("Asia/Jerusalem")).strftime("%Y-%m-%d %H:%M")
    HEALTH.parent.mkdir(parents=True, exist_ok=True)
    json.dump(state, open(HEALTH, "w", encoding="utf-8"), ensure_ascii=False)


if __name__ == "__main__":
    {"fail": fail, "check": check}.get(sys.argv[1] if len(sys.argv) > 1 else "check", check)()
