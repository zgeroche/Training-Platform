"""The daily calorie target, and WHOOP's burn to compare it with.

The target comes in versions that start on a date (like the week plan), so raising it later
doesn't change how earlier days are judged. WHOOP's daily burn already includes runs, so run
calories are never added on top. Today's burn is partial until the WHOOP day ends.

A day's balance (eaten minus burned) is only given for days marked complete whose WHOOP day has
ended: an unfinished log or a partial burn would make it meaningless.
"""

from datetime import date, datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.days import cycle_day
from app.db import SessionLocal, utcnow
from app.food_log import Day
from app.models import FoodTarget, WhoopCycle

router = APIRouter(prefix="/api/food", tags=["food"])

KJ_PER_KCAL = 4.184


class TargetIn(BaseModel):
    starts_on: Day
    kcal: Annotated[float, Field(ge=500, le=10_000, allow_inf_nan=False)]


def target_dict(t: FoodTarget) -> dict:
    return {"id": t.id, "starts_on": t.starts_on.isoformat(), "kcal": t.kcal, "updated_at": t.updated_at}


def live_targets(s: Session) -> list[FoodTarget]:
    return list(s.scalars(select(FoodTarget).where(FoodTarget.deleted_at.is_(None)).order_by(FoodTarget.starts_on)))


def target_for(s: Session, day: date) -> FoodTarget | None:
    """The target version in use on a day: the latest one starting on or before it."""
    return s.scalars(
        select(FoodTarget).where(FoodTarget.deleted_at.is_(None), FoodTarget.starts_on <= day)
        .order_by(FoodTarget.starts_on.desc()).limit(1)
    ).first()


def burns_between(s: Session, first: date, last: date) -> dict[date, dict]:
    """WHOOP's burn for each day that has one: {"kcal", "partial"}. A WHOOP day (cycle) counts for
    the calendar day you woke up in it. If two cycles land on one day, the later one is used."""
    lo = datetime.combine(first - timedelta(days=2), datetime.min.time())
    hi = datetime.combine(last + timedelta(days=2), datetime.min.time())
    out: dict[date, dict] = {}
    for c in s.scalars(select(WhoopCycle).where(WhoopCycle.start.between(lo, hi)).order_by(WhoopCycle.start)):
        d = cycle_day(c)
        if first <= d <= last and c.kilojoule is not None:
            out[d] = {"kcal": round(c.kilojoule / KJ_PER_KCAL), "partial": c.end is None}
    return out


def target_and_burn(s: Session, day: date, eaten_kcal: float, complete: bool) -> dict:
    target = target_for(s, day)
    burn = burns_between(s, day, day).get(day)
    balance = round(eaten_kcal - burn["kcal"]) if complete and burn and not burn["partial"] else None
    return {
        "target": None if target is None else {"kcal": target.kcal, "starts_on": target.starts_on.isoformat()},
        "burn": burn,
        "balance": balance,
    }


def average_burn(s: Session, days: int = 28) -> dict | None:
    """Average burn over the last `days` finished WHOOP days, as a guide for setting a target."""
    today = utcnow().date()
    burns = [b["kcal"] for b in burns_between(s, today - timedelta(days=days), today).values() if not b["partial"]]
    if not burns:
        return None
    return {"kcal": round(sum(burns) / len(burns)), "days": len(burns), "min": min(burns), "max": max(burns)}


# ---------- endpoints ----------

@router.get("/targets")
def list_targets() -> dict:
    with SessionLocal() as s:
        return {"targets": [target_dict(t) for t in live_targets(s)], "average_burn": average_burn(s)}


@router.put("/targets/{target_id}")
def save_target(target_id: UUID, body: TargetIn) -> dict:
    with SessionLocal() as s:
        key, now = str(target_id), utcnow()
        target = s.get(FoodTarget, key)
        if target is not None and target.deleted_at is not None:
            raise HTTPException(410, "This target was deleted. Add a new one.")
        clash = s.scalars(select(FoodTarget).where(
            FoodTarget.deleted_at.is_(None), FoodTarget.starts_on == body.starts_on, FoodTarget.id != key)).first()
        if clash is not None:
            d = body.starts_on
            raise HTTPException(409, f"Another target already starts on {d:%b} {d.day}, {d.year}. Pick another date.")
        if target is None:
            target = FoodTarget(id=key, created_at=now)
            s.add(target)
        target.starts_on, target.kcal, target.updated_at = body.starts_on, body.kcal, now
        s.commit()
        return target_dict(target)


@router.delete("/targets/{target_id}", status_code=204)
def delete_target(target_id: UUID) -> None:
    with SessionLocal() as s:
        target = s.get(FoodTarget, str(target_id))
        if target is not None and target.deleted_at is None:
            target.deleted_at = target.updated_at = utcnow()
            s.commit()
