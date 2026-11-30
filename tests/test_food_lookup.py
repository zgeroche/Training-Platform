"""USDA lookup. The sample records are trimmed from real USDA responses; no test uses the network."""

import httpx
import pytest
from fastapi.testclient import TestClient

from app import food_lookup
from app.main import app

local = TestClient(app, client=("127.0.0.1", 50000))


def _hit(fdc_id, name, nutrients, **more):
    return {"fdcId": fdc_id, "description": name, **more,
            "foodNutrients": [{"nutrientId": i, "value": v} for i, v in nutrients.items()]}


def _record(fdc_id, name, nutrients, **more):
    return {"fdcId": fdc_id, "description": name, **more,
            "foodNutrients": [{"nutrient": {"id": i}, "amount": v} for i, v in nutrients.items()]}


UNKNOWN = {"id": 9999, "name": "undetermined"}
BANANA = _record(173944, "Bananas, raw", {1008: 89, 1003: 1.09, 1005: 22.84, 1004: 0.33}, foodPortions=[
    {"amount": 1, "modifier": "cup, sliced", "measureUnit": UNKNOWN, "gramWeight": 150, "sequenceNumber": 2},
    {"amount": 1, "modifier": 'medium (7" to 7-7/8" long)', "measureUnit": UNKNOWN, "gramWeight": 118, "sequenceNumber": 1}])
RICE = _record(2708408, "Rice, white, cooked, no added fat", {1008: 129, 1003: 2.67, 1005: 28, 1004: 0.28}, foodPortions=[
    {"portionDescription": "Quantity not specified", "modifier": "90000", "measureUnit": UNKNOWN, "gramWeight": 118},
    {"portionDescription": "1 cup, cooked", "modifier": "10043", "measureUnit": UNKNOWN, "gramWeight": 158}])
YOGURT = _record(2755534, "Chobani Plain Low- Fat Greek Yogurt", {1003: 9.4444, 1005: 3.8889, 1004: 1.9444},
                 brandName="Chobani", brandOwner="", servingSize=180.0, servingSizeUnit="g", householdServingFullText="",
                 labelNutrients={"fat": {"value": 3.5}, "carbohydrates": {"value": 7.0}, "protein": {"value": 17.0}})


@pytest.fixture(autouse=True)
def usda(monkeypatch):
    """Stands in for USDA: set .reply, and read back .calls."""
    class Fake:
        reply: object = None
        calls: list = []

        def __call__(self, method, url, **kwargs):
            self.calls.append((method, url, kwargs))
            if isinstance(self.reply, Exception):
                raise self.reply
            if isinstance(self.reply, httpx.Response):
                return self.reply
            return httpx.Response(200, json=self.reply)

    fake = Fake()
    fake.calls = []
    monkeypatch.setattr(food_lookup.httpx, "request", fake)
    monkeypatch.setattr(food_lookup.get_settings(), "usda_api_key", "")
    food_lookup._search.cache_clear()
    food_lookup._details.cache_clear()
    return fake


def _search(q="oats", kind="packaged"):
    return local.get("/api/food/lookup", params={"q": q, "kind": kind})


def _servings(usda, record):
    usda.reply = record
    r = local.get(f"/api/food/lookup/{record['fdcId']}")
    assert r.status_code == 200, r.text
    return r.json()["servings"]


def test_search_tidies_names_and_merges_repeats(usda):
    oats = {1008: 375, 1003: 12.5, 1005: 67.5, 1004: 6.25}
    more = {"brandName": "HARRIS TEETER", "servingSize": 40, "servingSizeUnit": "GRM"}
    usda.reply = {"foods": [_hit(1, "OLD FASHIONED OATS", oats, **more), _hit(2, "OLD FASHIONED OATS", oats, **more),
                            _hit(3, "OLD FASHIONED OATS", {**oats, 1004: 7.5}, **more),
                            _hit(4, "Odd unit", oats, servingSizeUnit="IU")]}
    results = _search().json()["results"]
    assert [r["fdc_id"] for r in results] == [1, 3]
    assert results[0] == {"fdc_id": 1, "name": "Old Fashioned Oats", "brand": "Harris Teeter", "source": None, "per_unit": "g",
                          "per_100": {"kcal": 375, "protein_g": 12.5, "carbs_g": 67.5, "fat_g": 6.2}}


def test_same_food_from_different_usda_sets_is_kept_and_labelled(usda):
    nutrients = {1008: 89, 1003: 1.1, 1005: 22.8, 1004: 0.3}
    usda.reply = {"foods": [_hit(1, "Bananas, raw", nutrients, dataType="SR Legacy"),
                            _hit(2, "Bananas, raw", nutrients, dataType="Survey (FNDDS)")]}
    assert [r["source"] for r in _search("banana", "basic").json()["results"]] == ["Standard reference", "As eaten"]


def test_search_sends_only_the_text_and_keeps_the_key_out_of_the_url(usda, monkeypatch):
    monkeypatch.setattr(food_lookup.get_settings(), "usda_api_key", "my-key")
    usda.reply = {"foods": [_hit(1, "Rice, white", {1008: 130})]}
    assert _search("  White   rice ", "basic").json()["close"] is True
    _search("white rice", "basic")  # the same search again is answered from memory
    [(method, url, kwargs)] = usda.calls
    assert method == "POST" and "my-key" not in url and kwargs["headers"]["X-Api-Key"] == "my-key"
    assert kwargs["json"] == {"query": "+(white white~1) +rice", "dataType": ["Foundation", "SR Legacy", "Survey (FNDDS)"],
                              "pageSize": 50}
    _search("white rice", "packaged")
    assert usda.calls[1][2]["json"]["dataType"] == ["Branded"]


@pytest.mark.parametrize("typed, query", [
    ("Stouffer's Fettucine Alfredo", "+(stouffer stouffer~2) +(fettucine fettucine~2) +(alfredo alfredo~1)"),
    ("stouffer\u2019s mac and cheese", "+(stouffer stouffer~2) +mac +(cheese cheese~1)"),  # curly ', small word
    ("jalape\u00f1o + (egg) ~2 OR *", "+(jalapeno jalapeno~2) +egg +2"),  # accents and search symbols are removed
    ("the", "+the"),
])
def test_search_allows_small_spelling_differences(usda, typed, query):
    usda.reply = {"foods": [_hit(1, "Anything", {1008: 1})]}
    assert _search(typed).status_code == 200
    assert [c[2]["json"]["query"] for c in usda.calls] == [query]


def test_search_falls_back_to_similar_foods_when_nothing_matches_every_word(usda, monkeypatch):
    sent = []

    def request(method, url, **kwargs):
        sent.append(kwargs["json"]["query"])
        return httpx.Response(200, json={"foods": [] if "+" in sent[-1] else [_hit(1, "Alfredo sauce", {1008: 200})]})

    monkeypatch.setattr(food_lookup.httpx, "request", request)
    body = _search("purple alfredo").json()
    assert sent == ["+(purple purple~1) +(alfredo alfredo~1)", "purple alfredo"]
    assert body["close"] is False and [r["name"] for r in body["results"]] == ["Alfredo sauce"]


def test_results_matching_more_words_in_name_or_brand_come_first_and_ties_keep_their_order(usda):
    usda.reply = {"foods": [
        _hit(1, "CHICKEN ALFREDO WITH FETTUCINE", {1008: 258}, brandOwner="MamaMancini's Inc."),
        _hit(2, "FETTUCINE", {1008: 368}, brandName="HODGSON MILL"),
        _hit(3, "STOUFFER'S CHICKEN FETTUCCINI ALFREDO", {1008: 131}, brandName="STOUFFER'S"),
        _hit(4, "Fettuccini Alfredo Frozen Entre", {1008: 196}, brandName="STOUFFER'S")]}
    results = _search("stouffer's fettucine alfredo").json()["results"]
    assert [r["fdc_id"] for r in results] == [3, 4, 1, 2]


def test_basic_food_offers_usda_portions_then_100_g(usda):
    servings = _servings(usda, BANANA)
    assert [(s["serving_name"], s["serving_grams"]) for s in servings] == [
        ('1 medium (7" to 7-7/8" long)', 118), ("1 cup, sliced", 150), ("100 g", 100)]
    assert servings[0]["kcal"] == 105.0 and servings[0]["carbs_g"] == 27.0


def test_survey_food_uses_its_description_and_skips_unspecified_amounts(usda):
    servings = _servings(usda, RICE)
    assert [s["serving_name"] for s in servings] == ["1 cup, cooked", "100 g"]
    assert servings[0]["kcal"] == 203.8


def test_packaged_food_uses_the_printed_label_and_leaves_missing_values_empty(usda):
    label, per_100 = _servings(usda, YOGURT)
    assert label == {"serving_name": "180 g", "serving_grams": 180, "kcal": None,
                     "protein_g": 17.0, "carbs_g": 7.0, "fat_g": 3.5}
    assert per_100["protein_g"] == 9.4 and per_100["kcal"] is None


def test_packaged_food_without_label_values_is_scaled_to_its_serving(usda):
    oats = _record(5, "Oats", {1008: 375, 1003: 12.5, 1005: 67.5, 1004: 7.5}, servingSize=40, servingSizeUnit="GRM",
                   householdServingFullText="1/2 cup dry (40 g)")
    first = _servings(usda, oats)[0]
    assert first == {"serving_name": "1/2 cup dry", "serving_grams": 40, "kcal": 150, "protein_g": 5,
                     "carbs_g": 27, "fat_g": 3}


def test_liquids_are_never_given_a_weight(usda):
    milk = _record(6, "Milk", {1008: 50, 1003: 3.3, 1005: 5, 1004: 2}, servingSize=240, servingSizeUnit="MLT",
                   householdServingFullText="1 CUP")
    servings = _servings(usda, milk)
    assert [(s["serving_name"], s["serving_grams"], s["kcal"]) for s in servings] == [
        ("1 cup (240 ml)", None, 120), ("100 ml", None, 50)]


def test_lab_tested_foods_fall_back_to_other_energy_ids_and_zero_is_a_real_value(usda):
    pepper = _record(2747660, "Peppers, banana", {2047: 23.9398, 2048: 21.0, 1003: 0.72, 1005: 4.97, 1004: 0})
    [only] = _servings(usda, pepper)
    assert only["kcal"] == 21.0 and only["fat_g"] == 0


@pytest.mark.parametrize("reply, status, text", [
    (httpx.ConnectError("offline"), 502, "Couldn't reach"),
    (httpx.Response(429), 503, "USDA_API_KEY"),
    (httpx.Response(403), 502, "API key"),
    (httpx.Response(500), 502, "status 500"),
    (httpx.Response(200, text="<html>"), 502, "had a problem"),
])
def test_usda_problems_are_explained_and_not_remembered(usda, reply, status, text):
    usda.reply = reply
    r = _search()
    assert r.status_code == status and text in r.json()["detail"]
    usda.reply = {"foods": []}
    assert _search().status_code == 200


def test_lookup_is_checked_and_only_available_on_this_pc(usda):
    assert _search("a").status_code == 422
    assert _search("   ").status_code == 422
    assert _search("!!!").status_code == 422
    assert _search(kind="other").status_code == 422
    assert local.get("/api/food/lookup/0").status_code == 422
    usda.reply = httpx.Response(404)
    assert local.get("/api/food/lookup/99").status_code == 404
    usda.reply = _record(7, "Odd unit", {1008: 1}, servingSizeUnit="IU")
    assert local.get("/api/food/lookup/7").status_code == 422

    before = len(usda.calls)
    assert TestClient(app).get("/api/food/lookup", params={"q": "oats"}).status_code == 403
    assert len(usda.calls) == before
