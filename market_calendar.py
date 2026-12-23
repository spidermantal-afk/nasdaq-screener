"""
NASDAQ trading calendar: holidays (market closed) and early closes – for the daily digest and weekly summary.
Uses pandas_market_calendars (official exchange holiday rules, no internet needed).
"""
from datetime import date, timedelta

import pandas as pd

NAMES = {1: "ראש השנה האזרחית", 2: "יום הנשיאים", 5: "יום הזיכרון האמריקאי", 6: "ג'ונטינת'",
         7: "יום העצמאות האמריקאי", 9: "יום העבודה האמריקאי", 11: "חג ההודיה", 12: "חג המולד"}


def _name(d):
    if d.month == 1 and d.day > 2:
        return "יום מרטין לותר קינג"
    if d.month in (3, 4):
        return "יום שישי הטוב (Good Friday)"
    if d.month == 12 and d.day >= 30:
        return "ראש השנה האזרחית"
    return NAMES.get(d.month, "חג")


def special_days(start, days=10):
    """[(date, 'closed'|'early', name, close_time_il)] for weekdays in [start, start+days)."""
    try:
        import pandas_market_calendars as mcal
    except ImportError:
        return []
    cal = mcal.get_calendar("NASDAQ")
    end = start + timedelta(days=days - 1)
    sched = cal.schedule(start_date=start, end_date=end)
    open_days = {d.date() for d in sched.index}
    out = []
    for d in pd.bdate_range(start, end):
        d = d.date()
        if d not in open_days:
            out.append((d, "closed", _name(d), None))
    try:
        early = cal.early_closes(sched)
        for i, r in early.iterrows():
            t = r["market_close"].tz_convert("Asia/Jerusalem").strftime("%H:%M")
            out.append((i.date(), "early", _name(i.date()), t))
    except Exception:
        pass
    return sorted(out)


DAYS_HE = ["שני", "שלישי", "רביעי", "חמישי", "שישי", "שבת", "ראשון"]


def line(item, today=None):
    d, kind, name, t = item
    today = today or date.today()
    when = "היום" if d == today else "מחר" if d == today + timedelta(days=1) else f"ביום {DAYS_HE[d.weekday()]} {d:%d/%m}"
    if kind == "closed":
        return f"🏖️ <b>{when} הבורסה סגורה</b> ({name})"
    return f"⏰ <b>{when} מסחר מקוצר</b>: נסגר ב־{t} שעון ישראל ({name})"
