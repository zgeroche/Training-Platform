"""Look up foods in USDA FoodData Central (public domain), to fill in the food editor.

Nothing is saved here: the page fills in its form from a result, and the user checks and saves it.

USDA gives nutrients per 100 g (per 100 ml for packaged liquids). Packaged foods also carry the
numbers printed on the label for one serving, which are used as-is when present. A value USDA
doesn't have stays None, never 0, so the form asks for it.

Only the search text and the API key are sent. The key goes in a header, so it can't end up in logged URLs.
"""

import re
import string
import unicodedata
from difflib import SequenceMatcher
from functools import lru_cache
from typing import Annotated, Literal

import httpx
from fastapi import APIRouter, HTTPException, Path, Query

from app.config import get_settings

API_BASE = "https://api.nal.usda.gov/fdc/v1"
DATA_TYPES = {
    "basic": ("Foundation", "SR Legacy", "Survey (FNDDS)"),
    "packaged": ("Branded",),
}
# Shown with basic foods, which often appear under the same name in more than one USDA set.
SOURCES = {"Foundation": "Lab-tested", "SR Legacy": "Standard reference", "Survey (FNDDS)": "As eaten"}
# USDA nutrient ids, best first. Lab-tested foods may only have energy under the Atwater ids.
NUTRIENT_IDS = {
    "kcal": (1008, 2048, 2047),
    "protein_g": (1003,),
    "carbs_g": (1005, 1050),
    "fat_g": (1004, 1085),
}
LABEL_KEYS = {"kcal": "calories", "protein_g": "protein", "carbs_g": "carbohydrates", "fat_g": "fat"}
UNITS = {"g": "g", "grm": "g", "ml": "ml", "mlt": "ml"}

SMALL_WORDS = {"a", "an", "and", "for", "in", "of", "on", "or", "the", "to", "with"}

router = APIRouter(prefix="/api/food/lookup", tags=["food"])


# ---------- search words ----------

def _words(text: str) -> list[str]:
    """Plain lowercase words: no accents, punctuation or possessive 's ("Stouffer's" -> "stouffer")."""
    text = unicodedata.normalize("NFKD", text.lower().replace("\u2019", "'"))
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.findall(r"[a-z0-9]+", re.sub(r"'s\b", "", text).replace("'", ""))


def _search_words(text: str) -> list[str]:
    words = _words(text)
    return [w for w in words if w not in SMALL_WORDS] or words


def _close_query(words: list[str]) -> str:
    """A USDA query where every word must appear, exactly or (for longer words) nearly.

    "fettucine alfredo" -> "+(fettucine fettucine~2) +(alfredo alfredo~1)". USDA's own matching is strict about
    spelling, and labels vary (fettucine, fettuccine, fettuccini). Both forms are needed: USDA stores shortened
    words ("cooked" as "cook"), which only the exact form is converted to match. USDA doesn't document this
    syntax. If it stops matching, search_foods() falls back to a plain search.
    """
    def term(w: str) -> str:
        typos = 2 if len(w) >= 8 else 1 if len(w) >= 5 else 0
        return f"+({w} {w}~{typos})" if typos else f"+{w}"
    return " ".join(term(w) for w in words)


def _words_matched(words: list[str], item: dict) -> int:
    """How many search words (allowing small spelling differences) are in a result's name or brand."""
    have = _words(f"{item['name']} {item['brand'] or ''}")
    return sum(any(SequenceMatcher(None, w, h).ratio() >= 0.8 for h in have) for w in words)


# ---------- talking to USDA ----------

def _request(method: str, path: str, **kwargs) -> dict:
    key = get_settings().usda_api_key or "DEMO_KEY"
    try:
        resp = httpx.request(
            method, f"{API_BASE}{path}", timeout=20,
            headers={"X-Api-Key": key, "User-Agent": "TrainingPlatform/1.0"}, **kwargs,
        )
    except httpx.HTTPError:
        raise HTTPException(502, "Couldn't reach the USDA food database. Check the internet connection, then try again.")
    if resp.status_code == 429:
        hint = " Add your own free key as USDA_API_KEY in .env to raise the limit." if key == "DEMO_KEY" else ""
        raise HTTPException(503, f"The USDA lookup limit has been reached. Try again later.{hint}")
    if resp.status_code in (401, 403):
        raise HTTPException(502, "USDA didn't accept the API key. Check USDA_API_KEY in .env, then restart the server.")
    if resp.status_code == 404:
        raise HTTPException(404, "USDA no longer has this food. Try another result.")
    try:
        data = resp.json() if resp.is_success else None
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise HTTPException(502, f"The USDA food database had a problem (status {resp.status_code}). Try again later.")
    return data


# Repeated lookups don't use up the hourly limit. Errors aren't cached.
@lru_cache(maxsize=200)
def _search(query: str, kind: str) -> dict:
    return _request("POST", "/foods/search", json={"query": query, "dataType": list(DATA_TYPES[kind]), "pageSize": 50})


@lru_cache(maxsize=200)
def _details(fdc_id: int) -> dict:
    return _request("GET", f"/food/{fdc_id}")


# ---------- reading USDA's records ----------

def _tidy(text: str | None) -> str:
    """Trim, and undo ALL CAPS (many packaged foods are written that way)."""
    text = " ".join((text or "").split())
    return (string.capwords(text) if text.isupper() else text)[:120].strip()


def _per_100(food: dict) -> dict[str, float | None]:
    # Search results and full records lay out the same nutrients differently.
    amounts = {}
    for n in food.get("foodNutrients") or []:
        nutrient_id = n.get("nutrientId") or (n.get("nutrient") or {}).get("id")
        amount = n.get("value", n.get("amount"))
        if amount is not None and amount >= 0:
            amounts[nutrient_id] = amount
    return {k: next((amounts[i] for i in ids if i in amounts), None) for k, ids in NUTRIENT_IDS.items()}


def _round(values: dict[str, float | None]) -> dict[str, float | None]:
    return {k: None if v is None else round(v, 1) for k, v in values.items()}


def _unit(food: dict) -> str | None:
    """What the nutrients are per 100 of: g or ml. None if the record uses a unit we can't interpret."""
    return UNITS.get((food.get("servingSizeUnit") or "g").strip().lower())


def _summary(food: dict) -> dict:
    return {
        "fdc_id": food["fdcId"],
        "name": _tidy(food.get("description")),
        "brand": _tidy(food.get("brandName") or food.get("brandOwner")) or None,
        "source": SOURCES.get(food.get("dataType")),
        "per_unit": _unit(food),
        "per_100": _round(_per_100(food)),
    }


def _portion_name(portion: dict) -> str | None:
    text = (portion.get("portionDescription") or "").strip()
    if text.lower() == "quantity not specified":
        return None
    if text:
        return text  # survey foods: "1 cup, cooked" (their modifier is only a code)
    unit = (portion.get("measureUnit") or {}).get("name") or ""
    words = [w for w in (unit if unit != "undetermined" else "", portion.get("modifier") or "") if w]
    return f"{portion.get('amount') or 1:g} {' '.join(words)}" if words else None


def _servings(food: dict) -> list[dict]:
    """Ways to measure this food, each with its nutrition. The most useful one is first."""
    per_100, unit = _per_100(food), _unit(food)
    out = []

    def add(name: str, size: float, label: dict | None = None) -> None:
        values = {k: None if v is None else v * size / 100 for k, v in per_100.items()}
        out.append({
            "serving_name": name[:120], "serving_grams": round(size, 2) if unit == "g" else None,
            **_round({**values, **(label or {})}),
        })

    size = food.get("servingSize")
    if size and size > 0:
        printed = food.get("labelNutrients") or {}
        label = {k: printed[key]["value"] for k, key in LABEL_KEYS.items()
                 if (printed.get(key) or {}).get("value") is not None}
        household = " ".join((food.get("householdServingFullText") or "").split()).lower()
        household = household.split(" (")[0]  # "1/2 cup dry (40 g)": the weight is kept separately
        if unit == "ml" and household:
            household += f" ({size:g} ml)"  # no weight to keep, so the volume stays in the name
        add(household or f"{size:g} {unit}", size, label)

    for p in sorted(food.get("foodPortions") or [], key=lambda p: p.get("sequenceNumber") or 999):
        name, grams = _portion_name(p), p.get("gramWeight")
        if name and grams and grams > 0:
            add(name, grams)

    add(f"100 {unit}", 100)
    return out


# ---------- endpoints ----------

@router.get("")
def search_foods(
    q: Annotated[str, Query(min_length=2, max_length=100)],
    kind: Literal["basic", "packaged"] = "basic",
) -> dict:
    """Matching foods, best first. close is False if nothing matched every word, so these are only similar foods."""
    words = _search_words(q)
    if len("".join(words)) < 2:
        raise HTTPException(422, "Type at least 2 letters to search.")
    foods = _search(_close_query(words), kind).get("foods")
    close = bool(foods)
    if not foods:
        foods = _search(" ".join(words), kind).get("foods")

    results, seen = [], set()
    for food in foods or []:
        item = _summary(food)
        # USDA lists the same packaged food many times (one per package size or label update).
        same = (item["name"].lower(), (item["brand"] or "").lower(), item["source"], *item["per_100"].values())
        if item["name"] and item["per_unit"] and same not in seen:
            seen.add(same)
            results.append(item)
    # USDA also matches ingredients, so put name and brand matches first. Ties keep USDA's order.
    results.sort(key=lambda item: -_words_matched(words, item))
    return {"close": close, "results": results}


@router.get("/{fdc_id}")
def food_details(fdc_id: Annotated[int, Path(gt=0)]) -> dict:
    food = _details(fdc_id)
    summary = _summary(food)
    if not summary["per_unit"]:
        raise HTTPException(422, "USDA lists this food in a unit that can't be used here. Try another result.")
    return {"fdc_id": fdc_id, "name": summary["name"], "brand": summary["brand"], "servings": _servings(food)}
