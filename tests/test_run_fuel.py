from datetime import datetime
from uuid import uuid4

from fastapi.testclient import TestClient

from app.db import SessionLocal
from app.main import app
from app.models import SamsungRun

local = TestClient(app, client=("127.0.0.1", 50000))
OATS = {"name": "Rolled oats", "serving_name": "1/2 cup", "serving_grams": 40,
        "kcal": 150, "protein_g": 5, "carbs_g": 27, "fat_g": 3}
SHAKE = {"name": "Protein shake", "serving_name": "1 shake", "kcal": 160, "protein_g": 30, "carbs_g": 5, "fat_g": 3}


def _run(start_utc: datetime, offset="UTC-0700"):
    rid = str(uuid4())
    with SessionLocal() as s:
        s.add(SamsungRun(id=rid, exercise_type=1002, start=start_utc, timezone_offset=offset,
                         imported_at=datetime(2026, 12, 14), raw={}))
        s.commit()
    return rid


def _food(body):
    fid = str(uuid4())
    assert local.put(f"/api/food/foods/{fid}", json=body).status_code == 200
    return fid


def _log(fid, day, time, quantity=1, slot="breakfast"):
    r = local.put(f"/api/food/log/{uuid4()}", json={"day": day, "slot": slot, "time": time, "food_id": fid, "quantity": quantity})
    assert r.status_code == 200, r.text


def _fuel(rid):
    r = local.get(f"/api/runs/{rid}?route=false")
    assert r.status_code == 200, r.text
    return r.json()["fuel"]


def test_before_the_run_counts_only_food_logged_earlier_that_day():
    oats, shake = _food(OATS), _food(SHAKE)
    rid = _run(datetime(2026, 12, 13, 15, 25))  # 8:25 AM Sunday, Mountain
    _log(oats, "2026-12-13", "06:15", quantity=2)
    _log(shake, "2026-12-13", "07:40")
    _log(shake, "2026-12-13", "08:25")  # logged at the start time: not before it
    _log(oats, "2026-12-13", "12:00", slot="lunch")
    _log(oats, "2026-12-14", "06:00")  # next day
    fuel = _fuel(rid)
    assert (fuel["run_day"], fuel["run_time"]) == ("2026-12-13", "08:25")
    before = fuel["before_run"]
    assert [(i["name"], i["time"], i["amount"]) for i in before["items"]] == [
        ("Rolled oats", "06:15", "2 × 1/2 cup"), ("Protein shake", "07:40", "1 shake")]
    assert before["totals"] == {"kcal": 460, "protein_g": 40, "carbs_g": 59, "fat_g": 9}
    assert before["minutes_since_last"] == 45 and before["logged_that_day"] is True


def test_the_day_before_has_totals_target_and_whether_it_counts():
    oats = _food(OATS)
    tid = str(uuid4())
    assert local.put(f"/api/food/targets/{tid}", json={"starts_on": "2026-12-01", "kcal": 2300}).status_code == 200
    _log(oats, "2026-12-12", "18:30", quantity=10, slot="dinner")
    assert local.put("/api/food/days/2026-12-12", json={"complete": True}).status_code == 200
    before = _fuel(_run(datetime(2026, 12, 13, 15, 25)))["day_before"]
    assert before["day"] == "2026-12-12" and before["logged"] and before["complete"]
    assert before["totals"]["kcal"] == 1500 and before["target"]["kcal"] == 2300
    assert before["burn"] is None and before["balance"] is None  # no WHOOP day in this test


def test_nothing_logged_is_reported_as_such():
    fuel = _fuel(_run(datetime(2026, 12, 13, 15, 25)))
    assert fuel["before_run"] == {"logged_that_day": False, "items": [], "minutes_since_last": None,
                                  "totals": {"kcal": 0, "protein_g": 0, "carbs_g": 0, "fat_g": 0}}
    assert fuel["day_before"]["logged"] is False


def test_an_evening_run_uses_its_own_local_day_and_time():
    shake = _food(SHAKE)
    rid = _run(datetime(2026, 12, 14, 1, 30))  # 6:30 PM Sunday in UTC-7, though Monday in UTC
    _log(shake, "2026-12-13", "15:00", slot="snack")
    fuel = _fuel(rid)
    assert (fuel["run_day"], fuel["run_time"]) == ("2026-12-13", "18:30")
    assert fuel["before_run"]["minutes_since_last"] == 210
    assert _fuel(_run(datetime(2026, 12, 14, 1, 30), offset=None))["run_day"] == "2026-12-13"  # home time zone
