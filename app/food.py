"""Foods and saved meals: nutrition math and the /api/food endpoints.

Ids are UUIDs chosen by the client, and saves are PUTs, so a device that was offline can retry
safely. Deletes are soft (deleted_at), and a deleted id can't be saved again: otherwise a stale
edit from an offline device would bring back something that was removed.

A meal's nutrition is always worked out from its foods' current values. (The food log, a later
step, will instead save its numbers at the time of eating, so editing a food never changes history.)
"""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.db import SessionLocal, utcnow
from app.models import Food, Meal, MealItem

router = APIRouter(prefix="/api/food", tags=["food"])

NUTRIENTS = ("kcal", "protein_g", "carbs_g", "fat_g")

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
OptionalText = Annotated[str, StringConstraints(strip_whitespace=True, max_length=120)]
Amount = Annotated[float, Field(ge=0, le=10_000, allow_inf_nan=False)]
Quantity = Annotated[float, Field(gt=0, le=10_000, allow_inf_nan=False)]


class FoodIn(BaseModel):
    """A food, with nutrition for one serving."""

    name: Name
    brand: OptionalText | None = None
    serving_name: Name
    serving_grams: Quantity | None = None
    kcal: Amount
    protein_g: Amount
    carbs_g: Amount
    fat_g: Amount


class MealItemIn(BaseModel):
    food_id: UUID
    quantity: Quantity
    unit: Literal["serving", "g"] = "serving"


class MealIn(BaseModel):
    name: Name
    portions: Annotated[float, Field(gt=0, le=100, allow_inf_nan=False)] = 1
    items: list[MealItemIn] = Field(min_length=1, max_length=50)


# ---------- nutrition ----------

def item_nutrition(food: Food, quantity: float, unit: str) -> dict[str, float]:
    """Nutrition for an amount of a food (unrounded). Grams need the food's serving weight."""
    if unit == "g":
        if not food.serving_grams:
            raise ValueError(f"{food.name} has no serving weight, so it can't be measured in grams")
        servings = quantity / food.serving_grams
    else:
        servings = quantity
    return {n: getattr(food, n) * servings for n in NUTRIENTS}


def add_up(parts: list[dict[str, float]]) -> dict[str, float]:
    return {n: sum(p[n] for p in parts) for n in NUTRIENTS}


def _rounded(values: dict[str, float]) -> dict[str, float]:
    return {n: round(v, 1) for n, v in values.items()}


def food_dict(food: Food) -> dict:
    return {
        "id": food.id, "name": food.name, "brand": food.brand,
        "serving_name": food.serving_name, "serving_grams": food.serving_grams,
        **{n: getattr(food, n) for n in NUTRIENTS},
        "updated_at": food.updated_at,
    }


def meal_dict(meal: Meal, items: list[MealItem], foods: dict[str, Food]) -> dict:
    parts = [item_nutrition(foods[i.food_id], i.quantity, i.unit) for i in items]
    total = add_up(parts)  # add first, round last, so small items don't drift
    return {
        "id": meal.id, "name": meal.name, "portions": meal.portions,
        "items": [
            {"food_id": i.food_id, "food_name": foods[i.food_id].name, "quantity": i.quantity, "unit": i.unit,
             "serving_name": foods[i.food_id].serving_name, **_rounded(part)}
            for i, part in zip(items, parts)
        ],
        "total": _rounded(total),
        "per_portion": _rounded({n: v / meal.portions for n, v in total.items()}),
        "updated_at": meal.updated_at,
    }


# ---------- queries ----------

def _items_by_meal(session: Session, meal_ids: list[str]) -> dict[str, list[MealItem]]:
    out: dict[str, list[MealItem]] = {m: [] for m in meal_ids}
    for item in session.scalars(
        select(MealItem).where(MealItem.meal_id.in_(meal_ids)).order_by(MealItem.meal_id, MealItem.position)
    ):
        out[item.meal_id].append(item)
    return out


def _meals_using(session: Session, food_id: str, unit: str | None = None) -> list[str]:
    q = (
        select(Meal.name).join(MealItem, MealItem.meal_id == Meal.id)
        .where(MealItem.food_id == food_id, Meal.deleted_at.is_(None)).distinct().order_by(Meal.name)
    )
    if unit:
        q = q.where(MealItem.unit == unit)
    return list(session.scalars(q))


# ---------- endpoints ----------

@router.get("/library")
def get_library() -> dict:
    """Every current food and saved meal, by name."""
    with SessionLocal() as s:
        foods = s.scalars(select(Food).where(Food.deleted_at.is_(None)).order_by(func.lower(Food.name), Food.id)).all()
        meals = s.scalars(select(Meal).where(Meal.deleted_at.is_(None)).order_by(func.lower(Meal.name), Meal.id)).all()
        items = _items_by_meal(s, [m.id for m in meals])
        by_id = {f.id: f for f in foods}
        return {"foods": [food_dict(f) for f in foods], "meals": [meal_dict(m, items[m.id], by_id) for m in meals]}


@router.put("/foods/{food_id}")
def save_food(food_id: UUID, body: FoodIn) -> dict:
    with SessionLocal() as s:
        key, now = str(food_id), utcnow()
        food = s.get(Food, key)
        if food is None:
            food = Food(id=key, created_at=now)
            s.add(food)
        elif food.deleted_at is not None:
            raise HTTPException(410, "This food was deleted. Add it again as a new food.")
        elif food.serving_grams and not body.serving_grams:
            with s.no_autoflush:
                used = _meals_using(s, key, unit="g")
            if used:
                raise HTTPException(409, f"Keep the serving weight: it's measured in grams in {', '.join(used)}.")
        for field, value in body.model_dump().items():
            setattr(food, field, value)
        food.brand = food.brand or None
        food.updated_at = now
        s.commit()
        return food_dict(food)


@router.delete("/foods/{food_id}", status_code=204)
def delete_food(food_id: UUID) -> None:
    with SessionLocal() as s:
        food = s.get(Food, str(food_id))
        if food is None or food.deleted_at is not None:
            return  # already gone: retrying a delete is fine
        used = _meals_using(s, food.id)
        if used:
            raise HTTPException(409, f"{food.name} is used in {', '.join(used)}. Remove it there first.")
        food.deleted_at = food.updated_at = utcnow()
        s.commit()


@router.put("/meals/{meal_id}")
def save_meal(meal_id: UUID, body: MealIn) -> dict:
    """Create or replace a meal and all of its items."""
    with SessionLocal() as s:
        key, now = str(meal_id), utcnow()
        meal = s.get(Meal, key)
        if meal is not None and meal.deleted_at is not None:
            raise HTTPException(410, "This meal was deleted. Add it again as a new meal.")

        # Check every item before changing anything.
        wanted = {str(i.food_id) for i in body.items}
        foods = {f.id: f for f in s.scalars(select(Food).where(Food.id.in_(wanted), Food.deleted_at.is_(None)))}
        if wanted - foods.keys():
            raise HTTPException(422, "One of this meal's foods doesn't exist or was deleted.")
        for i in body.items:
            food = foods[str(i.food_id)]
            if i.unit == "g" and not food.serving_grams:
                raise HTTPException(422, f"Add a serving weight to {food.name} before measuring it in grams.")

        if meal is None:
            meal = Meal(id=key, created_at=now)
            s.add(meal)
        meal.name, meal.portions, meal.updated_at = body.name, body.portions, now
        s.execute(delete(MealItem).where(MealItem.meal_id == key))
        items = [MealItem(meal_id=key, position=n, food_id=str(i.food_id), quantity=i.quantity, unit=i.unit)
                 for n, i in enumerate(body.items)]
        s.add_all(items)
        s.commit()
        return meal_dict(meal, items, foods)


@router.delete("/meals/{meal_id}", status_code=204)
def delete_meal(meal_id: UUID) -> None:
    with SessionLocal() as s:
        meal = s.get(Meal, str(meal_id))
        if meal is not None and meal.deleted_at is None:
            meal.deleted_at = meal.updated_at = utcnow()
            s.commit()
