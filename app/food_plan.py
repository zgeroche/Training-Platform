"""The weekly food plan: what you usually eat on each weekday, in versions that start on a date.

On the Day page, the plan for that weekday shows as planned rows. "Ate it" logs a planned item as a
normal log entry linked to it (plan_item_id), copying its nutrition then; "Skip" hides it for that
day. Only logged entries count in a day's totals. A planned item's own nutrition always comes from
the food or meal as it is now, since nothing has been eaten yet.

Like the rest of the food tracker, ids are client-chosen UUIDs, saves are repeatable PUTs, and
deletes are soft, so the phone can later sync.
"""

from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, StringConstraints, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import SessionLocal, utcnow
from app.food import NUTRIENTS, Quantity, _rounded, add_up
from app.food_log import SLOTS, Day, Time, _amount, _copy_food, _copy_meal
from app.models import Food, FoodLogEntry, FoodPlan, FoodPlanItem, FoodPlanSkip, Meal

router = APIRouter(prefix="/api/food", tags=["food"])

WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


class PlanItemIn(BaseModel):
    id: UUID
    weekday: Annotated[int, Field(ge=0, le=6)]  # 0 = Monday
    slot: Literal[SLOTS]
    time: Time
    food_id: UUID | None = None
    meal_id: UUID | None = None
    quantity: Quantity
    unit: Literal["serving", "g", "portion"] = "serving"

    @model_validator(mode="after")
    def _one_source(self) -> "PlanItemIn":
        if (self.food_id is None) == (self.meal_id is None):
            raise ValueError("plan either a food or a meal")
        if self.meal_id is not None and self.unit != "portion":
            raise ValueError("a meal is planned by portion")
        if self.food_id is not None and self.unit == "portion":
            raise ValueError("a food is planned by serving or gram")
        return self


class PlanIn(BaseModel):
    starts_on: Day
    name: Annotated[str, StringConstraints(strip_whitespace=True, max_length=80)] | None = None
    items: Annotated[list[PlanItemIn], Field(max_length=500)] = []


class SkipIn(BaseModel):
    skipped: bool


# ---------- planned item values ----------

def _resolve(s: Session, item: FoodPlanItem) -> dict:
    """A planned item's name, amount and nutrition from its food or meal as they are now.
    If the food or meal was deleted (or can't be measured that way any more), it's marked unavailable."""
    probe = FoodLogEntry(quantity=item.quantity, unit=item.unit)  # never added to the session
    try:
        if item.food_id:
            _copy_food(s, probe, item.food_id, item.quantity, item.unit)
        else:
            _copy_meal(s, probe, item.meal_id, item.quantity)
    except HTTPException as err:
        source = s.get(Food, item.food_id) if item.food_id else s.get(Meal, item.meal_id)
        gone = source is None or source.deleted_at is not None
        return {"available": False, "name": source.name if source else "Unavailable item", "brand": None, "amount": "",
                "problem": "Deleted from My foods." if gone else err.detail, **{n: 0.0 for n in NUTRIENTS}}
    return {"available": True, "problem": None, "name": probe.name, "brand": probe.brand,
            "amount": _amount(probe), **{n: getattr(probe, n) for n in NUTRIENTS}}


def item_dict(s: Session, item: FoodPlanItem) -> dict:
    values = _resolve(s, item)
    return {
        "id": item.id, "weekday": item.weekday, "slot": item.slot, "time": item.time,
        "food_id": item.food_id, "meal_id": item.meal_id, "quantity": item.quantity, "unit": item.unit,
        **values, **_rounded({n: values[n] for n in NUTRIENTS}),
    }


def _items(s: Session, plan_id: str, weekday: int | None = None) -> list[FoodPlanItem]:
    query = select(FoodPlanItem).where(FoodPlanItem.plan_id == plan_id)
    if weekday is not None:
        query = query.where(FoodPlanItem.weekday == weekday)
    items = s.scalars(query).all()
    return sorted(items, key=lambda i: (i.weekday, SLOTS.index(i.slot), i.time, i.position))


def plan_dict(s: Session, plan: FoodPlan) -> dict:
    return {"id": plan.id, "starts_on": plan.starts_on.isoformat(), "name": plan.name,
            "updated_at": plan.updated_at, "items": [item_dict(s, i) for i in _items(s, plan.id)]}


def plan_for(s: Session, day: date) -> FoodPlan | None:
    """The plan version in use on a day: the latest one starting on or before it."""
    return s.scalars(
        select(FoodPlan).where(FoodPlan.deleted_at.is_(None), FoodPlan.starts_on <= day)
        .order_by(FoodPlan.starts_on.desc()).limit(1)
    ).first()


def planned_for_day(s: Session, day: date, entries: list[FoodLogEntry]) -> dict:
    """The day's planned items not yet eaten (skipped ones included, marked), and where the day
    lands if the rest are eaten as planned."""
    plan = plan_for(s, day)
    if plan is None:
        return {"plan": None, "planned": [], "planned_totals": None}
    eaten = {e.plan_item_id for e in entries if e.plan_item_id}
    skipped = set(s.scalars(select(FoodPlanSkip.plan_item_id).where(
        FoodPlanSkip.day == day, FoodPlanSkip.skipped.is_(True))))
    planned, still_to_eat = [], []
    for item in _items(s, plan.id, day.weekday()):
        if item.id in eaten:
            continue
        d = item_dict(s, item)
        d["skipped"] = item.id in skipped
        planned.append(d)
        if d["available"] and not d["skipped"]:
            still_to_eat.append(_resolve(s, item))
    logged = [{n: getattr(e, n) for n in NUTRIENTS} for e in entries]
    return {
        "plan": {"id": plan.id, "name": plan.name, "starts_on": plan.starts_on.isoformat()},
        "planned": planned,
        "planned_totals": _rounded(add_up(logged + [{n: v[n] for n in NUTRIENTS} for v in still_to_eat])),
    }


# ---------- endpoints ----------

@router.get("/plans")
def list_plans() -> dict:
    with SessionLocal() as s:
        plans = s.scalars(select(FoodPlan).where(FoodPlan.deleted_at.is_(None)).order_by(FoodPlan.starts_on)).all()
        return {"plans": [plan_dict(s, p) for p in plans]}


@router.put("/plans/{plan_id}")
def save_plan(plan_id: UUID, body: PlanIn) -> dict:
    """Save a whole plan version with its items. Items left out are removed; item ids are kept."""
    with SessionLocal() as s:
        key, now = str(plan_id), utcnow()
        plan = s.get(FoodPlan, key)
        if plan is not None and plan.deleted_at is not None:
            raise HTTPException(410, "This plan was deleted. Make a new one.")
        clash = s.scalars(select(FoodPlan).where(
            FoodPlan.deleted_at.is_(None), FoodPlan.starts_on == body.starts_on, FoodPlan.id != key)).first()
        if clash is not None:
            d = body.starts_on
            raise HTTPException(409, f"Another version already starts on {d:%b} {d.day}, {d.year}. Pick another date.")
        ids = [str(i.id) for i in body.items]
        if len(set(ids)) != len(ids):
            raise HTTPException(422, "Each planned item needs its own id.")
        if ids:
            taken = s.scalars(select(FoodPlanItem.id).where(FoodPlanItem.id.in_(ids), FoodPlanItem.plan_id != key)).first()
            if taken:
                raise HTTPException(422, "A planned item id belongs to another plan.")

        old = {i.id: i for i in s.scalars(select(FoodPlanItem).where(FoodPlanItem.plan_id == key))}
        with s.no_autoflush:
            new_items = []
            for position, src in enumerate(body.items):
                item = old.pop(str(src.id), None) or FoodPlanItem(id=str(src.id), plan_id=key)
                food_id = str(src.food_id) if src.food_id else None
                meal_id = str(src.meal_id) if src.meal_id else None
                unchanged = (item.food_id, item.meal_id, item.quantity, item.unit) == (food_id, meal_id, src.quantity, src.unit)
                if not unchanged:  # a new or changed source must exist now; an untouched one may since have gone
                    probe = FoodLogEntry()
                    if food_id:
                        _copy_food(s, probe, food_id, src.quantity, src.unit)
                    else:
                        _copy_meal(s, probe, meal_id, src.quantity)
                item.weekday, item.slot, item.time, item.position = src.weekday, src.slot, src.time, position
                item.food_id, item.meal_id, item.quantity, item.unit = food_id, meal_id, src.quantity, src.unit
                new_items.append(item)
        if plan is None:
            plan = FoodPlan(id=key, created_at=now)
            s.add(plan)
        plan.starts_on, plan.name, plan.updated_at = body.starts_on, body.name or None, now
        for gone in old.values():
            s.delete(gone)
        s.add_all(new_items)
        s.commit()
        return plan_dict(s, plan)


@router.delete("/plans/{plan_id}", status_code=204)
def delete_plan(plan_id: UUID) -> None:
    with SessionLocal() as s:
        plan = s.get(FoodPlan, str(plan_id))
        if plan is not None and plan.deleted_at is None:
            plan.deleted_at = plan.updated_at = utcnow()
            s.commit()


@router.put("/days/{day}/skips/{item_id}")
def set_skip(day: Day, item_id: UUID, body: SkipIn) -> dict:
    """Skip a planned item on one day, or bring it back."""
    from app.food_log import day_dict

    with SessionLocal() as s:
        key = str(item_id)
        if s.get(FoodPlanItem, key) is None:
            raise HTTPException(404, "This planned item no longer exists.")
        skip = s.get(FoodPlanSkip, (day, key)) or FoodPlanSkip(day=day, plan_item_id=key)
        skip.skipped, skip.updated_at = body.skipped, utcnow()
        s.add(skip)
        s.commit()
        return day_dict(s, day)
