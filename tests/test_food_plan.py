from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import inspect, text

from app.db import engine, init_db
from app.main import app

local = TestClient(app, client=("127.0.0.1", 50000))
phone = TestClient(app, client=("192.168.1.50", 50000))

OATS = {"name": "Rolled oats", "serving_name": "1/2 cup", "serving_grams": 40,
        "kcal": 150, "protein_g": 5, "carbs_g": 27, "fat_g": 3}
SHAKE = {"name": "Protein shake", "serving_name": "1 shake", "kcal": 160, "protein_g": 30, "carbs_g": 5, "fat_g": 3}
SUNDAY, MONDAY = "2026-12-13", "2026-12-14"  # weekday 6 and 0


def _food(body):
    fid = str(uuid4())
    assert local.put(f"/api/food/foods/{fid}", json=body).status_code == 200
    return fid


def _item(weekday, slot="breakfast", time="07:30", **source):
    return {"id": str(uuid4()), "weekday": weekday, "slot": slot, "time": time, "quantity": 1, **source}


def _plan(items, starts_on="2026-12-01", pid=None, name=None):
    pid = pid or str(uuid4())
    r = local.put(f"/api/food/plans/{pid}", json={"starts_on": starts_on, "name": name, "items": items})
    return pid, r


def _day(day=SUNDAY):
    r = local.get(f"/api/food/days/{day}")
    assert r.status_code == 200, r.text
    return r.json()


def test_a_plan_lists_its_items_by_day_and_meal_with_current_nutrition():
    oats, shake = _food(OATS), _food(SHAKE)
    items = [_item(6, "snack", "15:00", food_id=shake), _item(6, food_id=oats, quantity=80, unit="g"), _item(0, food_id=shake)]
    pid, r = _plan(items, name="Winter")
    assert r.status_code == 200, r.text
    plan = local.get("/api/food/plans").json()["plans"][0]
    assert plan["id"] == pid and plan["name"] == "Winter" and plan["starts_on"] == "2026-12-01"
    got = [(i["weekday"], i["slot"], i["name"], i["amount"], i["kcal"]) for i in plan["items"]]
    assert got == [(0, "breakfast", "Protein shake", "1 shake", 160), (6, "breakfast", "Rolled oats", "80 g", 300),
                   (6, "snack", "Protein shake", "1 shake", 160)]


def test_the_day_uses_the_latest_version_started_by_then():
    shake = _food(SHAKE)
    _plan([_item(6, food_id=shake)], starts_on="2026-12-01", name="December")
    _plan([_item(6, food_id=shake, quantity=2)], starts_on="2026-12-13", name="Later")
    assert _day("2026-11-29")["plan"] is None  # a Sunday before any plan
    assert _day("2026-12-06")["plan"]["name"] == "December"
    day = _day(SUNDAY)
    assert day["plan"]["name"] == "Later" and day["planned"][0]["kcal"] == 320


def test_two_versions_cant_start_on_the_same_day_and_deleted_ones_stop_counting():
    pid, _ = _plan([])
    assert _plan([], name="Copy")[1].status_code == 409
    assert local.delete(f"/api/food/plans/{pid}").status_code == 204
    assert local.delete(f"/api/food/plans/{pid}").status_code == 204
    assert _plan([], pid=pid)[1].status_code == 410
    assert _day()["plan"] is None
    assert _plan([], name="Copy")[1].status_code == 200  # the date is free again


def test_saving_again_keeps_item_ids_and_drops_left_out_items():
    shake = _food(SHAKE)
    keep, drop = _item(6, food_id=shake), _item(6, "lunch", "12:00", food_id=shake)
    pid, _ = _plan([keep, drop])
    _, r = _plan([{**keep, "quantity": 3}], pid=pid)
    assert [(i["id"], i["quantity"]) for i in r.json()["items"]] == [(keep["id"], 3)]
    assert _plan([_item(0, food_id=shake, id=keep["id"])], starts_on="2027-01-04")[1].status_code == 422  # id taken


def test_ate_it_logs_the_item_and_deleting_the_entry_brings_it_back():
    oats, shake = _food(OATS), _food(SHAKE)
    breakfast, snack = _item(6, food_id=oats, quantity=2), _item(6, "snack", "15:00", food_id=shake)
    _plan([breakfast, snack, _item(0, food_id=shake)])
    day = _day()
    assert [p["id"] for p in day["planned"]] == [breakfast["id"], snack["id"]]  # only Sunday's
    assert day["totals"]["kcal"] == 0 and day["planned_totals"]["kcal"] == 460

    eid = str(uuid4())
    ate = {"day": SUNDAY, "slot": "breakfast", "time": "07:30", "food_id": oats, "quantity": 2,
           "unit": "serving", "plan_item_id": breakfast["id"]}
    assert local.put(f"/api/food/log/{eid}", json=ate).status_code == 200
    day = _day()
    assert [p["id"] for p in day["planned"]] == [snack["id"]]
    assert day["totals"]["kcal"] == 300 and day["planned_totals"]["kcal"] == 460

    edit = {k: v for k, v in ate.items() if k != "plan_item_id"} | {"quantity": 1}  # the Day dialog's edit
    assert local.put(f"/api/food/log/{eid}", json=edit).json()["plan_item_id"] == breakfast["id"]
    assert [p["id"] for p in _day()["planned"]] == [snack["id"]]

    assert local.delete(f"/api/food/log/{eid}").status_code == 204
    assert [p["id"] for p in _day()["planned"]] == [breakfast["id"], snack["id"]]
    assert _day(MONDAY)["planned"][0]["name"] == "Protein shake"  # eating on Sunday doesn't touch Monday


def test_skipping_hides_an_item_from_the_planned_total_for_that_day_only():
    shake = _food(SHAKE)
    item = _item(6, food_id=shake)
    _plan([item])
    r = local.put(f"/api/food/days/{SUNDAY}/skips/{item['id']}", json={"skipped": True})
    assert r.status_code == 200 and r.json()["planned"][0]["skipped"] is True
    assert r.json()["planned_totals"]["kcal"] == 0
    assert _day("2026-12-20")["planned"][0]["skipped"] is False  # next Sunday
    day = local.put(f"/api/food/days/{SUNDAY}/skips/{item['id']}", json={"skipped": False}).json()
    assert day["planned"][0]["skipped"] is False and day["planned_totals"]["kcal"] == 160
    assert local.put(f"/api/food/days/{SUNDAY}/skips/{uuid4()}", json={"skipped": True}).status_code == 404


def test_planned_items_follow_library_changes_and_show_deleted_foods_as_unavailable():
    oats, shake = _food(OATS), _food(SHAKE)
    item = _item(6, food_id=shake)
    pid, _ = _plan([item])
    assert local.put(f"/api/food/foods/{shake}", json={**SHAKE, "kcal": 200}).status_code == 200
    assert _day()["planned"][0]["kcal"] == 200
    assert local.delete(f"/api/food/foods/{shake}").status_code == 204
    planned = _day()["planned"][0]
    assert planned["available"] is False and planned["kcal"] == 0 and _day()["planned_totals"]["kcal"] == 0
    assert (planned["name"], planned["problem"]) == ("Protein shake", "Deleted from My foods.")
    # The plan can still be saved with the untouched item; a new item needs a food that exists.
    assert _plan([item, _item(6, "lunch", "12:00", food_id=oats)], pid=pid)[1].status_code == 200
    assert _plan([item, _item(6, "lunch", "12:00", food_id=shake, quantity=2)], pid=pid)[1].status_code == 422


def test_bad_plans_are_refused_and_other_devices_cant_reach_plans():
    shake = _food(SHAKE)
    for bad in [_item(7, food_id=shake), _item(6, time="7:30", food_id=shake), _item(6),
                _item(6, meal_id=str(uuid4())), _item(6, food_id=shake, unit="portion")]:
        assert _plan([bad])[1].status_code == 422, bad
    item = _item(6, food_id=shake)
    assert _plan([item, item])[1].status_code == 422  # same id twice
    assert phone.get("/api/food/plans").status_code == 403
    assert phone.put(f"/api/food/plans/{uuid4()}", json={"starts_on": SUNDAY, "items": []}).status_code == 403


def test_startup_adds_new_optional_columns_to_existing_tables():
    with engine.begin() as conn:
        conn.execute(text("DROP INDEX ix_food_log_plan_item_id"))
        conn.execute(text("ALTER TABLE food_log DROP COLUMN plan_item_id"))
    init_db()
    inspector = inspect(engine)
    assert "plan_item_id" in {c["name"] for c in inspector.get_columns("food_log")}
    assert "ix_food_log_plan_item_id" in {i["name"] for i in inspector.get_indexes("food_log")}
