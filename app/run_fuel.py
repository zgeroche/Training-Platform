"""Fuel for a run: what you ate the day before, and what you ate that day before the run started.

Days are local calendar days, as in the food log. The run's local start comes from the offset
Samsung recorded with it ("UTC-0700"), or the home time zone if it has none. Food times are
approximate (picked when logging), so "before the run" means logged at an earlier time that day.
"""

from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.food import NUTRIENTS, _rounded, add_up
from app.food_log import _amount, day_dict
from app.models import FoodLogEntry, SamsungRun
from app.timefmt import to_local


def run_local_start(run: SamsungRun) -> datetime:
    """The run's start as local wall-clock time (naive)."""
    label = run.timezone_offset or ""
    if len(label) == 8 and label.startswith("UTC") and label[3] in "+-" and label[4:].isdigit():
        sign = -1 if label[3] == "-" else 1
        return run.start + sign * timedelta(hours=int(label[4:6]), minutes=int(label[6:8]))
    return to_local(run.start).replace(tzinfo=None)


def _day_before(s: Session, day: date) -> dict:
    d = day_dict(s, day)
    return {
        "day": d["day"], "logged": bool(d["entries"]), "complete": d["complete"],
        "totals": d["totals"], "target": d["target"], "burn": d["burn"], "balance": d["balance"],
    }


def run_fuel(s: Session, run: SamsungRun) -> dict:
    start = run_local_start(run)
    day, at = start.date(), f"{start:%H:%M}"
    eaten = s.scalars(
        select(FoodLogEntry).where(FoodLogEntry.day == day, FoodLogEntry.deleted_at.is_(None), FoodLogEntry.time < at)
        .order_by(FoodLogEntry.time, FoodLogEntry.created_at)
    ).all()
    logged_that_day = s.scalar(
        select(FoodLogEntry.id).where(FoodLogEntry.day == day, FoodLogEntry.deleted_at.is_(None)).limit(1)) is not None
    minutes_since = None
    if eaten:
        h, m = map(int, eaten[-1].time.split(":"))
        minutes_since = start.hour * 60 + start.minute - (h * 60 + m)
    return {
        "run_day": day.isoformat(),
        "run_time": at,
        "day_before": _day_before(s, day - timedelta(days=1)),
        "before_run": {
            "logged_that_day": logged_that_day,
            "items": [{"name": e.name, "brand": e.brand, "time": e.time, "slot": e.slot, "amount": _amount(e),
                       **_rounded({n: getattr(e, n) for n in NUTRIENTS})} for e in eaten],
            "totals": _rounded(add_up([{n: getattr(e, n) for n in NUTRIENTS} for e in eaten])),
            "minutes_since_last": minutes_since,
        },
    }
