from uuid import uuid4

from fastapi.testclient import TestClient

from app.main import app

local = TestClient(app, client=("127.0.0.1", 50000))

OATS = {"name": "Rolled oats", "serving_name": "1/2 cup", "serving_grams": 40,
        "kcal": 150, "protein_g": 5, "carbs_g": 27, "fat_g": 3}
EGG = {"name": "Egg", "serving_name": "1 large", "kcal": 72, "protein_g": 6.3, "carbs_g": 0.4, "fat_g": 4.8}
DAY = "2026-12-13"


def _food(body, **changes):
    fid = str(uuid4())
    assert local.put(f"/api/food/foods/{fid}", json={**body, **changes}).status_code == 200
    return fid


def _meal(items, portions=1, name="Oats and eggs"):
    mid = str(uuid4())
    assert local.put(f"/api/food/meals/{mid}", json={"name": name, "portions": portions, "items": items}).status_code == 200
    return mid


def _log(eid=None, **body):
    eid = eid or str(uuid4())
    body = {"day": DAY, "slot": "breakfast", "time": "07:30", "quantity": 1, **body}
    return eid, local.put(f"/api/food/log/{eid}", json=body)


def _day(day=DAY):
    r = local.get(f"/api/food/days/{day}")
    assert r.status_code == 200, r.text
    return r.json()


def test_an_empty_day_is_not_complete_and_has_zero_totals():
    assert _day() == {"day": DAY, "complete": False, "entries": [], "water": [],
                      "totals": {"kcal": 0, "protein_g": 0, "carbs_g": 0, "fat_g": 0}, "water_fl_oz": 0,
                      "plan": None, "planned": [], "planned_totals": None,
                      "target": None, "burn": None, "balance": None}


def test_logging_foods_and_meals_adds_up_the_day_in_time_order():
    oats, egg = _food(OATS), _food(EGG)
    meal = _meal([{"food_id": oats, "quantity": 1}, {"food_id": egg, "quantity": 2}], portions=2)
    _log(food_id=oats, quantity=60, unit="g", slot="lunch", time="12:00")  # 1.5 servings: 225 kcal
    _log(food_id=egg, quantity=2)  # 144 kcal
    _log(meal_id=meal, quantity=1, unit="portion", slot="dinner", time="18:30")  # half of 294: 147 kcal

    day = _day()
    assert [(e["slot"], e["name"], e["amount"], e["kcal"]) for e in day["entries"]] == [
        ("breakfast", "Egg", "2 × 1 large", 144), ("lunch", "Rolled oats", "60 g", 225),
        ("dinner", "Oats and eggs", "1 portion", 147)]
    # protein 7.5 + 12.6 + (5 + 12.6) / 2; carbs 40.5 + 0.8 + 13.9; fat 4.5 + 9.6 + 6.3
    assert day["totals"] == {"kcal": 516, "protein_g": 28.9, "carbs_g": 55.2, "fat_g": 20.4}


def test_past_entries_keep_their_values_when_the_food_changes_or_is_deleted():
    oats = _food(OATS)
    _log(food_id=oats, quantity=2)
    local.put(f"/api/food/foods/{oats}", json={**OATS, "name": "Steel-cut oats", "kcal": 999})
    assert local.delete(f"/api/food/foods/{oats}").status_code == 204  # logged foods can still be deleted
    [entry] = _day()["entries"]
    assert entry["name"] == "Rolled oats" and entry["kcal"] == 300 and entry["serving_name"] == "1/2 cup"


def test_changing_the_amount_rescales_the_saved_values_not_the_current_food():
    oats = _food(OATS)
    eid, _ = _log(food_id=oats, quantity=1)
    local.put(f"/api/food/foods/{oats}", json={**OATS, "kcal": 999, "serving_grams": 50})
    _, r = _log(eid, food_id=oats, quantity=80, unit="g", slot="snack", time="15:05")  # 2 servings of the saved 40 g
    assert r.status_code == 200
    assert (r.json()["kcal"], r.json()["protein_g"], r.json()["slot"], r.json()["time"]) == (300, 10, "snack", "15:05")
    assert len(_day()["entries"]) == 1  # an edit, not a second entry


def test_choosing_a_different_food_takes_its_current_values():
    oats, egg = _food(OATS), _food(EGG)
    eid, _ = _log(food_id=oats)
    _, r = _log(eid, food_id=egg, quantity=3)
    assert (r.json()["name"], r.json()["kcal"]) == ("Egg", 216)


def test_an_entry_can_move_to_another_day():
    egg = _food(EGG)
    eid, _ = _log(food_id=egg)
    _log(eid, food_id=egg, day="2026-12-12")
    assert _day()["entries"] == [] and len(_day("2026-12-12")["entries"]) == 1


def test_deleted_entries_are_gone_repeatable_and_not_undone_by_a_stale_edit():
    egg = _food(EGG)
    eid, _ = _log(food_id=egg)
    assert local.delete(f"/api/food/log/{eid}").status_code == 204
    assert local.delete(f"/api/food/log/{eid}").status_code == 204
    assert _day()["entries"] == []
    assert _log(eid, food_id=egg)[1].status_code == 410


def test_water_adds_up_and_can_be_removed():
    ids = [str(uuid4()) for _ in range(3)]
    for wid, oz in zip(ids, [16, 8, 24.5]):
        assert local.put(f"/api/food/water/{wid}", json={"day": DAY, "fl_oz": oz}).status_code == 200
    assert local.put(f"/api/food/water/{ids[0]}", json={"day": DAY, "fl_oz": 16}).status_code == 200  # retry
    day = _day()
    assert day["water_fl_oz"] == 48.5 and [w["fl_oz"] for w in day["water"]] == [16, 8, 24.5]  # order added
    assert local.delete(f"/api/food/water/{ids[2]}").status_code == 204
    assert _day()["water_fl_oz"] == 24
    assert local.put(f"/api/food/water/{ids[2]}", json={"day": DAY, "fl_oz": 1}).status_code == 410


def test_a_day_can_be_marked_complete_and_reopened():
    assert local.put(f"/api/food/days/{DAY}", json={"complete": True}).json()["complete"] is True
    assert _day()["complete"] is True and _day("2026-12-12")["complete"] is False
    assert local.put(f"/api/food/days/{DAY}", json={"complete": False}).json()["complete"] is False


def test_validation():
    oats, egg = _food(OATS), _food(EGG)
    meal = _meal([{"food_id": egg, "quantity": 1}])
    bad = [
        {"food_id": egg, "time": "7:30"}, {"food_id": egg, "time": "24:00"}, {"food_id": egg, "slot": "brunch"},
        {"food_id": egg, "day": "1999-12-31"}, {"food_id": egg, "quantity": 0},
        {}, {"food_id": egg, "meal_id": meal}, {"food_id": egg, "unit": "portion"}, {"meal_id": meal},  # a meal needs portion
    ]
    for body in bad:
        assert _log(**body)[1].status_code == 422, body
    assert _log(food_id=egg, quantity=50, unit="g")[1].status_code == 422  # no serving weight
    assert _log(food_id=str(uuid4()))[1].status_code == 422
    assert _log(meal_id=str(uuid4()), unit="portion")[1].status_code == 422
    assert _log(food_id=oats)[1].status_code == 200
    assert local.get("/api/food/days/not-a-day").status_code == 422
    assert local.put(f"/api/food/water/{uuid4()}", json={"day": DAY, "fl_oz": 0}).status_code == 422
    assert _day()["totals"]["kcal"] == 150  # nothing rejected was saved


def test_other_devices_cannot_reach_the_day_log_yet():
    phone = TestClient(app)
    assert phone.get(f"/api/food/days/{DAY}").status_code == 403
    assert phone.put(f"/api/food/water/{uuid4()}", json={"day": DAY, "fl_oz": 8}).status_code == 403
