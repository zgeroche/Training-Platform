"""The day log: what was eaten and drunk on a day, its totals, and whether the day is complete.

Entries copy in their name, serving and nutrition when logged, so editing or deleting a food or
meal later never changes a past day. Changing an entry's amount rescales its own saved values;
choosing a different food or meal takes that one's current values.

Like foods and meals, ids are client-chosen UUIDs, saves are repeatable PUTs, and deletes are soft,
so the phone can later log offline and send everything when the PC is reachable.
"""

import re
from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException
from pydantic import AfterValidator, BaseModel, Field, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import SessionLocal, utcnow
from app.food import NUTRIENTS, Quantity, _items_by_meal, _rounded, add_up, item_nutrition
from app.models import Food, FoodDay, FoodLogEntry, Meal, WaterLogEntry

router = APIRouter(prefix="/api/food", tags=["food"])

SLOTS = ("breakfast", "lunch", "dinner", "snack")


def _check_time(value: str) -> str:
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", value):
        raise ValueError("use 24-hour HH:MM, e.g. 07:30")
    return value


def _check_day(value: date) -> date:
    if not date(2000, 1, 1) <= value <= date(2100, 1, 1):
        raise ValueError("pick a day between 2000 and 2100")
    return value


Time = Annotated[str, AfterValidator(_check_time)]
Day = Annotated[date, AfterValidator(_check_day)]


class LogEntryIn(BaseModel):
    """Log a food (by serving or gram) or a saved meal (by portion)."""

    day: Day
    slot: Literal[SLOTS]
    time: Time
    food_id: UUID | None = None
    meal_id: UUID | None = None
    quantity: Quantity
    unit: Literal["serving", "g", "portion"] = "serving"
    plan_item_id: UUID | None = None  # the planned item this was logged from ("Ate it"); kept if left out

    @model_validator(mode="after")
    def _one_source(self) -> "LogEntryIn":
        if (self.food_id is None) == (self.meal_id is None):
            raise ValueError("log either a food or a meal")
        if self.meal_id is not None and self.unit != "portion":
            raise ValueError("a meal is logged by portion")
        if self.food_id is not None and self.unit == "portion":
            raise ValueError("a food is logged by serving or gram")
        return self


class WaterIn(BaseModel):
    day: Day
    fl_oz: Annotated[float, Field(gt=0, le=500, allow_inf_nan=False)]


class DayIn(BaseModel):
    complete: bool


# ---------- copying nutrition into an entry ----------

def _servings(entry: FoodLogEntry, quantity: float, unit: str) -> float:
    """How many servings (or portions) an amount is, using the entry's own saved serving weight."""
    if unit != "g":
        return quantity
    if not entry.serving_grams:
        raise HTTPException(422, f"{entry.name} has no serving weight, so it can't be measured in grams.")
    return quantity / entry.serving_grams


def _copy_food(s: Session, entry: FoodLogEntry, food_id: str, quantity: float, unit: str) -> None:
    food = s.get(Food, food_id)
    if food is None or food.deleted_at is not None:
        raise HTTPException(422, "This food doesn't exist or was deleted.")
    try:
        values = item_nutrition(food, quantity, unit)
    except ValueError as err:
        raise HTTPException(422, f"{err}.")
    entry.food_id, entry.meal_id = food.id, None
    entry.name, entry.brand = food.name, food.brand
    entry.serving_name, entry.serving_grams = food.serving_name, food.serving_grams
    for n in NUTRIENTS:
        setattr(entry, n, values[n])


def _copy_meal(s: Session, entry: FoodLogEntry, meal_id: str, portions: float) -> None:
    meal = s.get(Meal, meal_id)
    if meal is None or meal.deleted_at is not None:
        raise HTTPException(422, "This meal doesn't exist or was deleted.")
    items = _items_by_meal(s, [meal.id])[meal.id]
    foods = {f.id: f for f in s.scalars(select(Food).where(Food.id.in_({i.food_id for i in items})))}
    total = add_up([item_nutrition(foods[i.food_id], i.quantity, i.unit) for i in items])
    entry.food_id, entry.meal_id = None, meal.id
    entry.name, entry.brand = meal.name, None
    entry.serving_name, entry.serving_grams = "portion", None
    for n in NUTRIENTS:
        setattr(entry, n, total[n] / meal.portions * portions)


def _rescale(entry: FoodLogEntry, quantity: float, unit: str) -> None:
    """Same food or meal, new amount: scale the entry's own saved values."""
    factor = _servings(entry, quantity, unit) / _servings(entry, entry.quantity, entry.unit)
    for n in NUTRIENTS:
        setattr(entry, n, getattr(entry, n) * factor)


# ---------- shapes ----------

def _amount(entry: FoodLogEntry) -> str:
    q = f"{entry.quantity:g}"
    if entry.unit == "g":
        return f"{q} g"
    if entry.unit == "portion":
        return f"{q} portion{'' if entry.quantity == 1 else 's'}"
    return entry.serving_name if entry.quantity == 1 else f"{q} × {entry.serving_name}"


def entry_dict(e: FoodLogEntry) -> dict:
    return {
        "id": e.id, "day": e.day.isoformat(), "slot": e.slot, "time": e.time,
        "food_id": e.food_id, "meal_id": e.meal_id, "plan_item_id": e.plan_item_id, "name": e.name, "brand": e.brand,
        "serving_name": e.serving_name, "serving_grams": e.serving_grams,
        "quantity": e.quantity, "unit": e.unit, "amount": _amount(e),
        **_rounded({n: getattr(e, n) for n in NUTRIENTS}),
        "updated_at": e.updated_at,
    }


def water_dict(w: WaterLogEntry) -> dict:
    return {"id": w.id, "day": w.day.isoformat(), "fl_oz": w.fl_oz, "updated_at": w.updated_at}


def day_dict(s: Session, day: date) -> dict:
    from app.food_plan import planned_for_day  # imports this module
    from app.food_target import target_and_burn

    entries = s.scalars(
        select(FoodLogEntry).where(FoodLogEntry.day == day, FoodLogEntry.deleted_at.is_(None))
        .order_by(FoodLogEntry.time, FoodLogEntry.created_at)
    ).all()
    water = s.scalars(
        select(WaterLogEntry).where(WaterLogEntry.day == day, WaterLogEntry.deleted_at.is_(None))
        .order_by(WaterLogEntry.created_at)
    ).all()
    status = s.get(FoodDay, day)
    complete = bool(status and status.complete)
    totals = add_up([{n: getattr(e, n) for n in NUTRIENTS} for e in entries])  # add first, round last
    return {
        "day": day.isoformat(),
        "complete": complete,
        "entries": [entry_dict(e) for e in entries],
        "water": [water_dict(w) for w in water],
        "totals": _rounded(totals),
        "water_fl_oz": round(sum(w.fl_oz for w in water), 1),
        **planned_for_day(s, day, entries),
        **target_and_burn(s, day, totals["kcal"], complete),
    }


# ---------- endpoints ----------

@router.get("/days/{day}")
def get_day(day: Day) -> dict:
    with SessionLocal() as s:
        return day_dict(s, day)


@router.put("/days/{day}")
def set_day(day: Day, body: DayIn) -> dict:
    """Mark a day complete (it then counts in balances and trends) or not."""
    with SessionLocal() as s:
        status = s.get(FoodDay, day) or FoodDay(day=day)
        status.complete, status.updated_at = body.complete, utcnow()
        s.add(status)
        s.commit()
        return day_dict(s, day)


@router.put("/log/{entry_id}")
def save_entry(entry_id: UUID, body: LogEntryIn) -> dict:
    with SessionLocal() as s:
        key, now = str(entry_id), utcnow()
        entry = s.get(FoodLogEntry, key)
        if entry is not None and entry.deleted_at is not None:
            raise HTTPException(410, "This entry was deleted. Log it again as a new entry.")
        food_id = str(body.food_id) if body.food_id else None
        meal_id = str(body.meal_id) if body.meal_id else None

        if entry is None:
            entry = FoodLogEntry(id=key, created_at=now)
            same_source = False
        else:
            same_source = (entry.food_id, entry.meal_id) == (food_id, meal_id)
        with s.no_autoflush:
            if same_source:
                _rescale(entry, body.quantity, body.unit)
            elif food_id:
                _copy_food(s, entry, food_id, body.quantity, body.unit)
            else:
                _copy_meal(s, entry, meal_id, body.quantity)
        entry.day, entry.slot, entry.time = body.day, body.slot, body.time
        entry.quantity, entry.unit, entry.updated_at = body.quantity, body.unit, now
        if "plan_item_id" in body.model_fields_set:
            entry.plan_item_id = str(body.plan_item_id) if body.plan_item_id else None
        s.add(entry)
        s.commit()
        return entry_dict(entry)


@router.delete("/log/{entry_id}", status_code=204)
def delete_entry(entry_id: UUID) -> None:
    with SessionLocal() as s:
        entry = s.get(FoodLogEntry, str(entry_id))
        if entry is not None and entry.deleted_at is None:
            entry.deleted_at = entry.updated_at = utcnow()
            s.commit()


@router.put("/water/{entry_id}")
def save_water(entry_id: UUID, body: WaterIn) -> dict:
    with SessionLocal() as s:
        key, now = str(entry_id), utcnow()
        water = s.get(WaterLogEntry, key)
        if water is None:
            water = WaterLogEntry(id=key, created_at=now)
            s.add(water)
        elif water.deleted_at is not None:
            raise HTTPException(410, "This water entry was deleted. Add it again as a new entry.")
        water.day, water.fl_oz, water.updated_at = body.day, body.fl_oz, now
        s.commit()
        return water_dict(water)


@router.delete("/water/{entry_id}", status_code=204)
def delete_water(entry_id: UUID) -> None:
    with SessionLocal() as s:
        water = s.get(WaterLogEntry, str(entry_id))
        if water is not None and water.deleted_at is None:
            water.deleted_at = water.updated_at = utcnow()
            s.commit()
