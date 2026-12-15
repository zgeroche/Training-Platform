"""Food logging from the phone app, which works offline and syncs when the PC is reachable.

One call does a whole sync, POST /api/phone/food/sync (with the upload key):
1. The phone sends what it changed since its last sync: log entries, water, days marked complete,
   and skipped planned items. Each change carries the phone's updated_at.
2. The server keeps whichever version of each record is newer (by updated_at), except that a
   delete is final: a stale edit can't bring back something deleted on either device.
3. The server answers with a complete fresh copy of what the phone needs: the food library, the
   week plan versions, the calorie target versions, and the last 8 days (today and the 7 before
   it, by the phone's calendar), each with WHOOP's burn for it.
   The phone replaces its copy with this, so nothing can drift.

Log entries from the phone arrive with their nutrition already copied in (the phone did that
offline from its copy of the library), and the server stores them as sent.

Times are epoch milliseconds (UTC). Each change is checked on its own: a bad one is reported back
in "rejected" and the rest still apply, so one bad entry can't block the phone's outbox forever.
"""

from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, StringConstraints, TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import SessionLocal, utcnow
from app.food import NUTRIENTS, Amount, Name, OptionalText, Quantity, get_library
from app.food_log import SLOTS, Day, Time, _amount
from app.food_plan import list_plans
from app.food_target import burns_between, live_targets
from app.models import FoodDay, FoodLogEntry, FoodPlanSkip, WaterLogEntry

WINDOW_DAYS = 7  # the phone keeps today and this many days before it

Millis = Annotated[int, Field(ge=946_684_800_000, le=4_102_444_800_000)]  # 2000-01-01 .. 2100-01-01


def _from_ms(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).replace(tzinfo=None)


def _to_ms(dt: datetime | None) -> int | None:
    return None if dt is None else int(dt.replace(tzinfo=timezone.utc).timestamp() * 1000)


# ---------- what the phone sends ----------

class PhoneEntry(BaseModel):
    id: UUID
    day: Day
    slot: Literal[SLOTS]
    time: Time
    food_id: UUID | None = None
    meal_id: UUID | None = None
    plan_item_id: UUID | None = None
    name: Name
    brand: OptionalText | None = None
    serving_name: Name
    serving_grams: Quantity | None = None
    quantity: Quantity
    unit: Literal["serving", "g", "portion"]
    kcal: Amount
    protein_g: Amount
    carbs_g: Amount
    fat_g: Amount
    created_at: Millis
    updated_at: Millis
    deleted_at: Millis | None = None


class PhoneWater(BaseModel):
    id: UUID
    day: Day
    fl_oz: Annotated[float, Field(gt=0, le=500, allow_inf_nan=False)]
    created_at: Millis
    updated_at: Millis
    deleted_at: Millis | None = None


class PhoneDay(BaseModel):
    day: Day
    complete: bool
    updated_at: Millis


class PhoneSkip(BaseModel):
    day: Day
    plan_item_id: UUID
    skipped: bool
    updated_at: Millis


class SyncIn(BaseModel):
    today: Day  # the phone's local date, which sets the 8-day window it gets back
    entries: Annotated[list[dict], Field(max_length=2000)] = []
    water: Annotated[list[dict], Field(max_length=2000)] = []
    days: Annotated[list[dict], Field(max_length=500)] = []
    skips: Annotated[list[dict], Field(max_length=2000)] = []


# ---------- applying changes ----------

def _newer(current_ms: int | None, incoming_ms: int) -> bool:
    return current_ms is None or incoming_ms > current_ms


def _apply_entry(s: Session, e: PhoneEntry, now: datetime) -> None:
    row = s.get(FoodLogEntry, str(e.id))
    if row is not None and (row.deleted_at is not None or not _newer(_to_ms(row.updated_at), e.updated_at)):
        return  # deleted already (final), or the server's copy is as new or newer
    if row is None:
        row = FoodLogEntry(id=str(e.id), created_at=min(_from_ms(e.created_at), now))
        s.add(row)
    row.day, row.slot, row.time = e.day, e.slot, e.time
    row.food_id = str(e.food_id) if e.food_id else None
    row.meal_id = str(e.meal_id) if e.meal_id else None
    row.plan_item_id = str(e.plan_item_id) if e.plan_item_id else None
    row.name, row.brand, row.serving_name, row.serving_grams = e.name, e.brand, e.serving_name, e.serving_grams
    row.quantity, row.unit = e.quantity, e.unit
    for n in NUTRIENTS:
        setattr(row, n, getattr(e, n))
    row.updated_at = min(_from_ms(e.updated_at), now)  # a phone clock running fast can't win forever
    row.deleted_at = min(_from_ms(e.deleted_at), now) if e.deleted_at else None


def _apply_water(s: Session, w: PhoneWater, now: datetime) -> None:
    row = s.get(WaterLogEntry, str(w.id))
    if row is not None and (row.deleted_at is not None or not _newer(_to_ms(row.updated_at), w.updated_at)):
        return
    if row is None:
        row = WaterLogEntry(id=str(w.id), created_at=min(_from_ms(w.created_at), now))
        s.add(row)
    row.day, row.fl_oz = w.day, w.fl_oz
    row.updated_at = min(_from_ms(w.updated_at), now)
    row.deleted_at = min(_from_ms(w.deleted_at), now) if w.deleted_at else None


def _apply_day(s: Session, d: PhoneDay, now: datetime) -> None:
    row = s.get(FoodDay, d.day)
    if row is not None and not _newer(_to_ms(row.updated_at), d.updated_at):
        return
    if row is None:
        row = FoodDay(day=d.day)
        s.add(row)
    row.complete, row.updated_at = d.complete, min(_from_ms(d.updated_at), now)


def _apply_skip(s: Session, k: PhoneSkip, now: datetime) -> None:
    key = (k.day, str(k.plan_item_id))
    row = s.get(FoodPlanSkip, key)
    if row is not None and not _newer(_to_ms(row.updated_at), k.updated_at):
        return
    if row is None:
        row = FoodPlanSkip(day=k.day, plan_item_id=key[1])
        s.add(row)
    row.skipped, row.updated_at = k.skipped, min(_from_ms(k.updated_at), now)


KINDS = {
    "entries": (TypeAdapter(PhoneEntry), _apply_entry),
    "water": (TypeAdapter(PhoneWater), _apply_water),
    "days": (TypeAdapter(PhoneDay), _apply_day),
    "skips": (TypeAdapter(PhoneSkip), _apply_skip),
}


def _describe(err: ValidationError) -> str:
    first = err.errors()[0]
    where = ".".join(str(p) for p in first["loc"]) or "item"
    return f"{where}: {first['msg']}"


# ---------- the copy sent back ----------

def _entry_out(e: FoodLogEntry) -> dict:
    return {
        "id": e.id, "day": e.day.isoformat(), "slot": e.slot, "time": e.time,
        "food_id": e.food_id, "meal_id": e.meal_id, "plan_item_id": e.plan_item_id,
        "name": e.name, "brand": e.brand, "serving_name": e.serving_name, "serving_grams": e.serving_grams,
        "quantity": e.quantity, "unit": e.unit, "amount": _amount(e),
        **{n: getattr(e, n) for n in NUTRIENTS},
        "created_at": _to_ms(e.created_at), "updated_at": _to_ms(e.updated_at),
    }


def _water_out(w: WaterLogEntry) -> dict:
    return {"id": w.id, "day": w.day.isoformat(), "fl_oz": w.fl_oz,
            "created_at": _to_ms(w.created_at), "updated_at": _to_ms(w.updated_at)}


def _days_out(s: Session, first: date, last: date) -> list[dict]:
    entries = s.scalars(select(FoodLogEntry).where(
        FoodLogEntry.day.between(first, last), FoodLogEntry.deleted_at.is_(None))
        .order_by(FoodLogEntry.time, FoodLogEntry.created_at)).all()
    water = s.scalars(select(WaterLogEntry).where(
        WaterLogEntry.day.between(first, last), WaterLogEntry.deleted_at.is_(None))
        .order_by(WaterLogEntry.created_at)).all()
    status = {d.day: d for d in s.scalars(select(FoodDay).where(FoodDay.day.between(first, last)))}
    skips = s.scalars(select(FoodPlanSkip).where(FoodPlanSkip.day.between(first, last))).all()
    burns = burns_between(s, first, last)
    out = []
    for i in range((last - first).days + 1):
        day = first + timedelta(days=i)
        st = status.get(day)
        out.append({
            "day": day.isoformat(),
            "complete": bool(st and st.complete),
            "complete_updated_at": _to_ms(st.updated_at) if st else None,
            "entries": [_entry_out(e) for e in entries if e.day == day],
            "water": [_water_out(w) for w in water if w.day == day],
            "skips": [{"plan_item_id": k.plan_item_id, "skipped": k.skipped, "updated_at": _to_ms(k.updated_at)}
                      for k in skips if k.day == day],
            "burn": burns.get(day),  # WHOOP's burn {"kcal", "partial"}, or None
        })
    return out


# ---------- endpoint ----------

def make_router(require_key) -> APIRouter:
    """The router, protected by the same upload key as run uploads (passed in by app.main)."""
    router = APIRouter(prefix="/api/phone/food", tags=["phone"], dependencies=[Depends(require_key)])

    @router.post("/sync")
    def sync(body: SyncIn) -> dict:
        now = utcnow()
        rejected = []
        with SessionLocal() as s:
            for kind, (adapter, apply) in KINDS.items():
                for raw in getattr(body, kind):
                    try:
                        item = adapter.validate_python(raw)
                    except ValidationError as err:
                        rejected.append({"kind": kind, "id": raw.get("id") or raw.get("day"), "reason": _describe(err)})
                        continue
                    with s.no_autoflush:
                        apply(s, item, now)
            s.commit()
            first = body.today - timedelta(days=WINDOW_DAYS)
            days = _days_out(s, first, body.today)
            targets = [{"starts_on": t.starts_on.isoformat(), "kcal": t.kcal} for t in live_targets(s)]
        return {
            "server_time": _to_ms(now),
            "rejected": rejected,
            "library": get_library(),
            "plans": list_plans()["plans"],
            "targets": targets,
            "days": days,
        }

    return router
