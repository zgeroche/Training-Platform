from datetime import datetime, timedelta
from uuid import uuid4

from fastapi.testclient import TestClient

from app.db import SessionLocal, utcnow
from app.main import app
from app.models import WhoopCycle

local = TestClient(app, client=("127.0.0.1", 50000))
phone = TestClient(app, client=("192.168.4.20", 50000))
DAY = "2026-12-13"
SHAKE = {"name": "Protein shake", "serving_name": "1 shake", "kcal": 160, "protein_g": 30, "carbs_g": 5, "fat_g": 3}


def _target(kcal, starts_on="2026-12-01", tid=None):
    tid = tid or str(uuid4())
    return tid, local.put(f"/api/food/targets/{tid}", json={"starts_on": starts_on, "kcal": kcal})


def _cycle(start_utc: datetime, kj: float | None, ended=True, cid=None):
    """A WHOOP cycle; the server is UTC-7 here, so a 08:00 UTC start is 1 AM local (that day)."""
    with SessionLocal() as s:
        s.add(WhoopCycle(id=cid or int(uuid4().int % 2**31), start=start_utc,
                         end=start_utc + timedelta(hours=24) if ended else None,
                         timezone_offset="-07:00", kilojoule=kj, raw={}))
        s.commit()


def _day(day=DAY):
    r = local.get(f"/api/food/days/{day}")
    assert r.status_code == 200, r.text
    return r.json()


def test_the_day_uses_the_target_version_started_by_then():
    _target(2300)
    _target(2600, starts_on="2026-12-13")
    assert _day("2026-11-30")["target"] is None
    assert _day("2026-12-12")["target"] == {"kcal": 2300, "starts_on": "2026-12-01"}
    assert _day(DAY)["target"] == {"kcal": 2600, "starts_on": "2026-12-13"}
    listed = local.get("/api/food/targets").json()["targets"]
    assert [(t["starts_on"], t["kcal"]) for t in listed] == [("2026-12-01", 2300), ("2026-12-13", 2600)]


def test_target_versions_cant_share_a_start_date_and_can_be_deleted():
    tid, r = _target(2300)
    assert r.status_code == 200
    assert _target(2400)[1].status_code == 409
    assert _target(2500, tid=tid)[1].status_code == 200  # edit
    assert _day()["target"]["kcal"] == 2500
    assert local.delete(f"/api/food/targets/{tid}").status_code == 204
    assert _day()["target"] is None
    assert _target(2500, tid=tid)[1].status_code == 410
    for bad in [100, 20_000]:
        assert _target(bad, starts_on="2026-12-05")[1].status_code == 422
    assert phone.get("/api/food/targets").status_code == 403


def test_burn_comes_from_the_whoop_cycle_you_woke_up_in():
    _cycle(datetime(2026, 12, 13, 8, 23), 12252.339)  # 1:23 AM Dec 13 local
    _cycle(datetime(2026, 12, 14, 5, 51), 8368.0)  # 10:51 PM Dec 13 local: you wake up Dec 14 in it
    assert _day()["burn"] == {"kcal": 2928, "partial": False}
    assert _day("2026-12-14")["burn"] == {"kcal": 2000, "partial": False}
    assert _day("2026-12-12")["burn"] is None


def test_balance_needs_a_complete_day_and_a_finished_whoop_day():
    fid = str(uuid4())
    assert local.put(f"/api/food/foods/{fid}", json=SHAKE).status_code == 200
    assert local.put(f"/api/food/log/{uuid4()}", json={"day": DAY, "slot": "breakfast", "time": "07:30",
                                                        "food_id": fid, "quantity": 10}).status_code == 200
    _cycle(datetime(2026, 12, 13, 8, 23), 8368.0)  # 2000 kcal
    assert _day()["balance"] is None  # not complete yet
    assert local.put(f"/api/food/days/{DAY}", json={"complete": True}).json()["balance"] == -400


def test_todays_burn_is_partial_and_gives_no_balance():
    today = utcnow().date()
    _cycle(datetime.combine(today, datetime.min.time()) + timedelta(hours=8), 4184.0, ended=False)
    local.put(f"/api/food/days/{today.isoformat()}", json={"complete": True})
    day = _day(today.isoformat())
    assert day["burn"] == {"kcal": 1000, "partial": True} and day["balance"] is None


def test_average_burn_uses_finished_days_only():
    today = utcnow().date()
    for back, kj in [(3, 8368.0), (2, 12552.0), (1, None)]:  # 2000, 3000, no score
        _cycle(datetime.combine(today - timedelta(days=back), datetime.min.time()) + timedelta(hours=8), kj)
    _cycle(datetime.combine(today, datetime.min.time()) + timedelta(hours=8), 4184.0, ended=False)
    assert local.get("/api/food/targets").json()["average_burn"] == {"kcal": 2500, "days": 2, "min": 2000, "max": 3000}


def test_the_phone_gets_targets_and_each_days_burn():
    _target(2300)
    _cycle(datetime(2026, 12, 13, 8, 23), 8368.0)
    got = phone.post("/api/phone/food/sync", headers={"X-API-Key": "test-upload-key"}, json={"today": "2026-12-15"}).json()
    assert got["targets"] == [{"starts_on": "2026-12-01", "kcal": 2300}]
    burns = {d["day"]: d["burn"] for d in got["days"]}
    assert burns["2026-12-13"] == {"kcal": 2000, "partial": False} and burns["2026-12-14"] is None
