import time
from uuid import uuid4

from fastapi.testclient import TestClient

from app.main import app

KEY = {"X-API-Key": "test-upload-key"}  # set in conftest
phone = TestClient(app, client=("192.168.4.20", 50000))
local = TestClient(app, client=("127.0.0.1", 50000))

TODAY = "2026-12-15"
SHAKE = {"name": "Protein shake", "serving_name": "1 shake", "kcal": 160, "protein_g": 30, "carbs_g": 5, "fat_g": 3}


def ms(seconds_from_now=0.0):
    return int((time.time() + seconds_from_now) * 1000)


def _sync(key=KEY, **changes):
    r = phone.post("/api/phone/food/sync", headers=key, json={"today": TODAY, **changes})
    assert r.status_code == 200, r.text
    return r.json()


def _entry(**changes):
    return {"id": str(uuid4()), "day": TODAY, "slot": "breakfast", "time": "07:30", "food_id": str(uuid4()),
            "name": "Protein shake", "serving_name": "1 shake", "quantity": 2, "unit": "serving",
            "kcal": 320, "protein_g": 60, "carbs_g": 10, "fat_g": 6,
            "created_at": ms(-60), "updated_at": ms(-60), **changes}


def _day(result, day=TODAY):
    return next(d for d in result["days"] if d["day"] == day)


def test_sync_needs_the_upload_key_and_is_the_only_food_path_the_phone_can_reach():
    assert phone.post("/api/phone/food/sync", json={"today": TODAY}).status_code == 401
    assert phone.post("/api/phone/food/sync", headers={"X-API-Key": "wrong"}, json={"today": TODAY}).status_code == 401
    assert phone.get("/api/food/library", headers=KEY).status_code == 403
    assert phone.post("/api/phone/food/sync", headers=KEY, json={}).status_code == 422  # no "today"


def test_an_empty_sync_returns_the_library_plans_and_the_last_eight_days():
    fid = str(uuid4())
    assert local.put(f"/api/food/foods/{fid}", json=SHAKE).status_code == 200
    pid = str(uuid4())
    assert local.put(f"/api/food/plans/{pid}", json={"starts_on": "2026-12-01", "items": [
        {"id": str(uuid4()), "weekday": 1, "slot": "snack", "time": "15:00", "food_id": fid, "quantity": 1}]}).status_code == 200
    got = _sync()
    assert got["rejected"] == [] and abs(got["server_time"] - ms()) < 60_000 and got["targets"] == []
    assert [f["name"] for f in got["library"]["foods"]] == ["Protein shake"]
    assert got["plans"][0]["id"] == pid and got["plans"][0]["items"][0]["kcal"] == 160
    assert [d["day"] for d in got["days"]] == [f"2026-12-{n:02d}" for n in range(8, 16)]
    assert _day(got) == {"day": TODAY, "complete": False, "complete_updated_at": None, "entries": [], "water": [], "skips": [], "burn": None}


def test_entries_from_the_phone_are_stored_as_sent_and_show_on_the_pc():
    e = _entry(plan_item_id=str(uuid4()))
    got = _sync(entries=[e])
    stored = _day(got)["entries"][0]
    assert stored["id"] == e["id"] and stored["amount"] == "2 × 1 shake" and stored["kcal"] == 320
    assert stored["plan_item_id"] == e["plan_item_id"] and stored["updated_at"] == e["updated_at"]
    pc = local.get(f"/api/food/days/{TODAY}").json()
    assert pc["totals"]["kcal"] == 320 and pc["entries"][0]["name"] == "Protein shake"  # food id unknown here: kept as sent
    assert _day(_sync(entries=[e]))["entries"] == [stored]  # sending it again changes nothing


def test_the_newer_edit_wins_whichever_device_made_it():
    e = _entry()
    _sync(entries=[e])
    # Edited on the PC just now (the PC dialog rescales from the saved values: 1 shake = 160 kcal).
    body = {"day": TODAY, "slot": "lunch", "time": "12:00", "food_id": e["food_id"], "quantity": 1, "unit": "serving"}
    assert local.put(f"/api/food/log/{e['id']}", json=body).status_code == 200
    older = _sync(entries=[{**e, "quantity": 3, "kcal": 480, "updated_at": ms(-30)}])  # phone edit made before that
    assert (_day(older)["entries"][0]["slot"], _day(older)["entries"][0]["kcal"]) == ("lunch", 160)
    newer = _sync(entries=[{**e, "quantity": 3, "kcal": 480, "updated_at": ms(5)}])
    assert _day(newer)["entries"][0]["kcal"] == 480
    future = _sync(entries=[{**e, "quantity": 4, "kcal": 640, "updated_at": ms(10 * 86400)}])  # clock far ahead
    assert _day(future)["entries"][0]["updated_at"] <= ms(1)  # stored as "now", so it can't win forever


def test_a_delete_is_final_on_either_device():
    on_phone, on_pc = _entry(), _entry(slot="dinner", time="18:30")
    _sync(entries=[on_phone, on_pc])
    _sync(entries=[{**on_phone, "deleted_at": ms(), "updated_at": ms()}])
    assert local.delete(f"/api/food/log/{on_pc['id']}").status_code == 204
    got = _sync(entries=[{**on_phone, "updated_at": ms(5)}, {**on_pc, "updated_at": ms(5)}])  # stale edits
    assert _day(got)["entries"] == []


def test_water_days_and_skips_sync_with_the_newer_change_winning():
    item = str(uuid4())
    w = {"id": str(uuid4()), "day": TODAY, "fl_oz": 16, "created_at": ms(-10), "updated_at": ms(-10)}
    got = _sync(water=[w], days=[{"day": TODAY, "complete": True, "updated_at": ms(-10)}],
                skips=[{"day": TODAY, "plan_item_id": item, "skipped": True, "updated_at": ms(-10)}])
    d = _day(got)
    assert d["complete"] is True and [x["fl_oz"] for x in d["water"]] == [16]
    assert [(k["plan_item_id"], k["skipped"]) for k in d["skips"]] == [(item, True)]
    assert local.get(f"/api/food/days/{TODAY}").json()["water_fl_oz"] == 16

    assert local.put(f"/api/food/days/{TODAY}", json={"complete": False}).status_code == 200  # reopened on the PC
    stale = _sync(days=[{"day": TODAY, "complete": True, "updated_at": ms(-5)}])
    assert _day(stale)["complete"] is False
    got = _sync(water=[{**w, "deleted_at": ms(), "updated_at": ms()}],
                skips=[{"day": TODAY, "plan_item_id": item, "skipped": False, "updated_at": ms()}])
    assert _day(got)["water"] == [] and _day(got)["skips"][0]["skipped"] is False


def test_a_bad_change_is_rejected_on_its_own_and_the_rest_still_apply():
    good, bad = _entry(), _entry(time="7:30")
    got = _sync(entries=[good, bad, {"id": "nope"}], water=[{"id": str(uuid4()), "day": TODAY, "fl_oz": 0,
                                                            "created_at": ms(), "updated_at": ms()}])
    assert [e["id"] for e in _day(got)["entries"]] == [good["id"]]
    assert [(r["kind"], r["id"]) for r in got["rejected"]] == [("entries", bad["id"]), ("entries", "nope"), ("water", got["rejected"][2]["id"])]
    assert got["rejected"][0]["reason"].startswith("time:")


def test_changes_outside_the_window_are_kept_but_not_sent_back():
    old = _entry(day="2026-11-30")
    got = _sync(entries=[old])
    assert all(d["entries"] == [] for d in got["days"])
    assert local.get("/api/food/days/2026-11-30").json()["totals"]["kcal"] == 320
