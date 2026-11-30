from uuid import uuid4

from fastapi.testclient import TestClient

from app.db import SessionLocal
from app.main import app
from app.models import Food, Meal, MealItem

local = TestClient(app, client=("127.0.0.1", 50000))

OATS = {"name": "Rolled oats", "serving_name": "1/2 cup", "serving_grams": 40,
        "kcal": 150, "protein_g": 5, "carbs_g": 27, "fat_g": 3}
EGG = {"name": "Egg", "serving_name": "1 large", "kcal": 72, "protein_g": 6.3, "carbs_g": 0.4, "fat_g": 4.8}


def _food(body, **changes):
    fid = str(uuid4())
    r = local.put(f"/api/food/foods/{fid}", json={**body, **changes})
    assert r.status_code == 200, r.text
    return fid


def _meal(items, name="Breakfast", portions=1, mid=None):
    mid = mid or str(uuid4())
    return mid, local.put(f"/api/food/meals/{mid}", json={"name": name, "portions": portions, "items": items})


def _library():
    return local.get("/api/food/library").json()


def test_food_save_is_repeatable_and_trims_text():
    fid = _food(OATS, name="  Rolled oats ", brand="  ")
    local.put(f"/api/food/foods/{fid}", json={**OATS, "kcal": 155})  # a retry or edit replaces, never duplicates
    foods = _library()["foods"]
    assert len(foods) == 1
    assert foods[0]["name"] == "Rolled oats" and foods[0]["brand"] is None and foods[0]["kcal"] == 155


def test_meal_nutrition_by_serving_by_gram_and_per_portion():
    oats, egg = _food(OATS), _food(EGG)
    _, r = _meal([{"food_id": oats, "quantity": 60, "unit": "g"},  # 1.5 servings
                  {"food_id": egg, "quantity": 2}], portions=2)
    meal = r.json()
    assert meal["total"] == {"kcal": 369.0, "protein_g": 20.1, "carbs_g": 41.3, "fat_g": 14.1}
    assert meal["per_portion"]["kcal"] == 184.5
    assert [i["food_name"] for i in meal["items"]] == ["Rolled oats", "Egg"]  # order kept
    assert _library()["meals"][0]["total"] == meal["total"]


def test_totals_are_rounded_after_adding_not_before():
    spice = _food(EGG, name="Spice", kcal=0.04, protein_g=0, carbs_g=0, fat_g=0)
    _, r = _meal([{"food_id": spice, "quantity": 1}] * 5)  # the same food may appear more than once
    assert r.json()["items"][0]["kcal"] == 0.0
    assert r.json()["total"]["kcal"] == 0.2


def test_editing_a_food_updates_meals_and_resaving_a_meal_replaces_its_items():
    oats, egg = _food(OATS), _food(EGG)
    mid, _ = _meal([{"food_id": oats, "quantity": 1}, {"food_id": egg, "quantity": 1}])
    local.put(f"/api/food/foods/{oats}", json={**OATS, "kcal": 200})
    assert _library()["meals"][0]["total"]["kcal"] == 272.0

    _meal([{"food_id": egg, "quantity": 3}], mid=mid)
    meals = _library()["meals"]
    assert len(meals) == 1 and len(meals[0]["items"]) == 1 and meals[0]["total"]["kcal"] == 216.0
    with SessionLocal() as s:
        assert s.query(MealItem).count() == 1


def test_a_food_in_use_cannot_be_deleted():
    oats = _food(OATS)
    mid, _ = _meal([{"food_id": oats, "quantity": 1}], name="Overnight oats")
    r = local.delete(f"/api/food/foods/{oats}")
    assert r.status_code == 409 and "Overnight oats" in r.json()["detail"]

    assert local.delete(f"/api/food/meals/{mid}").status_code == 204
    assert local.delete(f"/api/food/foods/{oats}").status_code == 204  # no longer in use
    assert _library() == {"foods": [], "meals": []}


def test_deletes_are_recorded_repeatable_and_not_undone_by_a_stale_edit():
    oats, egg = _food(OATS), _food(EGG)
    mid, _ = _meal([{"food_id": egg, "quantity": 1}])
    for url in (f"/api/food/foods/{oats}", f"/api/food/meals/{mid}", f"/api/food/foods/{uuid4()}"):
        assert local.delete(url).status_code == 204
        assert local.delete(url).status_code == 204  # retrying is fine
    with SessionLocal() as s:
        assert s.get(Food, oats).deleted_at == s.get(Food, oats).updated_at
        assert s.get(Meal, mid).deleted_at is not None

    assert local.put(f"/api/food/foods/{oats}", json=OATS).status_code == 410
    assert _meal([{"food_id": egg, "quantity": 1}], mid=mid)[1].status_code == 410
    assert _meal([{"food_id": oats, "quantity": 1}])[1].status_code == 422  # can't use a deleted food


def test_grams_need_a_serving_weight_and_it_cannot_be_removed_while_used():
    oats, egg = _food(OATS), _food(EGG)
    assert _meal([{"food_id": egg, "quantity": 50, "unit": "g"}])[1].status_code == 422

    mid, _ = _meal([{"food_id": oats, "quantity": 60, "unit": "g"}], name="Porridge")
    no_weight = {**OATS, "serving_grams": None}
    r = local.put(f"/api/food/foods/{oats}", json=no_weight)
    assert r.status_code == 409 and "Porridge" in r.json()["detail"]
    assert _library()["foods"][1]["serving_grams"] == 40  # unchanged (Egg sorts first)

    _meal([{"food_id": oats, "quantity": 1}], mid=mid)  # measured by serving instead
    assert local.put(f"/api/food/foods/{oats}", json=no_weight).status_code == 200


def test_a_rejected_meal_edit_leaves_the_meal_as_it_was():
    egg = _food(EGG)
    mid, _ = _meal([{"food_id": egg, "quantity": 2}], name="Eggs")
    r = _meal([{"food_id": str(uuid4()), "quantity": 1}], name="Broken", mid=mid)[1]
    assert r.status_code == 422
    meal = _library()["meals"][0]
    assert meal["name"] == "Eggs" and meal["total"]["kcal"] == 144.0


def test_validation():
    url = f"/api/food/foods/{uuid4()}"
    for bad in ({"name": "   "}, {"kcal": -1}, {"serving_grams": 0}, {"protein_g": None}, {"serving_name": ""}):
        assert local.put(url, json={**OATS, **bad}).status_code == 422, bad
    assert local.put("/api/food/foods/not-a-uuid", json=OATS).status_code == 422
    egg = _food(EGG)
    assert _meal([])[1].status_code == 422
    assert _meal([{"food_id": egg, "quantity": 0}])[1].status_code == 422
    assert _meal([{"food_id": egg, "quantity": 1, "unit": "cup"}])[1].status_code == 422
    assert _meal([{"food_id": egg, "quantity": 1}], portions=0)[1].status_code == 422


def test_other_devices_cannot_reach_food_yet():
    phone = TestClient(app)
    assert phone.get("/api/food/library").status_code == 403
    assert phone.put(f"/api/food/foods/{uuid4()}", json=EGG).status_code == 403
    assert phone.get("/food").status_code == 403


def test_home_page_links_to_food_even_with_no_runs_yet():
    r = local.get("/")
    assert r.status_code == 200 and "href=/food" in r.text
