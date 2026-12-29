"""Convert recipes between Mealie and the Monsieur Cuisine account.

Pure data logic without Home Assistant. Mealie recipes are the raw JSON of
``GET /api/recipes/{slug}`` (checked with Mealie 3.29). A Mealie instruction maps to
one Smart step when it carries one action: ``summary`` is the step title, ``text``
the instruction including a setting chain such as "5 Min. / 100 °C / Stufe 1".
Longer instructions are split by the translator.
"""
from __future__ import annotations

from difflib import SequenceMatcher
import re
from typing import Any

from .models import (CATEGORIES_DE, CATEGORIES_EN, MAX_DESCRIPTION, MAX_TITLE, IngredientGroup, MachineSetting,
                     Recipe)
from .payload import recipe_from_api
from .programmes import PROGRAMMES, chain_for
from .sources import _plain, from_schema_org
from .translator import map_ingredient

# Household category names that the manufacturer editor does not know.
_CATEGORY_ALIASES = {
    "de": {"snack": "snacks", "vorbereitung": "snacks", "mittagessen": "hauptgerichte", "mittag": "hauptgerichte",
           "hauptgericht": "hauptgerichte", "hauptspeise": "hauptgerichte", "abendbrot": "abendessen",
           "dessert": "desserts", "nachtisch": "desserts", "nachspeise": "desserts", "salat": "salate",
           "suppe": "suppen & eintöpfe", "suppen": "suppen & eintöpfe", "eintopf": "suppen & eintöpfe",
           "getränk": "getränke", "beilage": "beilagen", "vorspeise": "vorspeisen", "kuchen": "backen",
           "brot": "backen", "gebäck": "backen", "soße": "saucen & dips", "dip": "saucen & dips"},
    "en": {"snack": "snacks", "lunch": "main courses", "main course": "main courses", "main dish": "main courses",
           "dessert": "desserts", "salad": "salads", "soup": "soups & stews", "stew": "soups & stews",
           "drink": "drinks", "side dish": "side dishes", "side": "side dishes", "starter": "starters",
           "bread": "baking", "cake": "baking", "sauce": "sauces & dips", "dip": "sauces & dips"},
}
_CATEGORY_DEFAULT = {"de": "hauptgerichte", "en": "main courses"}


class RecipeIncomplete(ValueError):
    """The Mealie recipe lacks something the manufacturer requires (``args[0]`` names it)."""


# --- Mealie -> Monsieur Cuisine -------------------------------------------

def minutes(raw: dict[str, Any], field: str) -> int:
    """Whole minutes of a Mealie time: the seconds, else the text ("1 Std. 5 Min.", "1 hour", "PT45M").

    Mealie 3.29 shows both, the text as a remark behind the number ("35 minutes plus 2 h rest").
    """
    seconds = raw.get(f"{field}Seconds")
    if isinstance(seconds, (int, float)) and seconds > 0:
        return round(seconds / 60)
    text = str(raw.get(field) or "")
    iso = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:\d+S)?", text.strip(), re.I)
    if iso:
        return int(iso[1] or 0) * 60 + int(iso[2] or 0)
    total = 0.0
    for number, unit in re.findall(r"(\d+(?:[.,]\d+)?)\s*(h|std|stunde|hour|hr|min|m\b)", text, re.I):
        total += float(number.replace(",", ".")) * (1 if unit.lower().startswith("m") else 60)
    return round(total)


def _unit_name(unit: dict[str, Any] | None, quantity: float) -> str:
    if not unit:
        return ""
    if unit.get("useAbbreviation") and unit.get("abbreviation"):
        return unit["abbreviation"]
    return (unit.get("pluralName") if quantity > 1 else None) or unit.get("name") or ""


def _amount(quantity: Any) -> str:
    if not isinstance(quantity, (int, float)) or not quantity:
        return ""
    return f"{round(quantity, 3):g}"


def _groups(raw: dict[str, Any], language: str) -> list[IngredientGroup]:
    groups = [IngredientGroup(name="Ingredients" if language.startswith("en") else "Zutaten")]
    for item in raw.get("recipeIngredient") or []:
        if title := " ".join(str(item.get("title") or "").split()):
            if groups[-1].ingredients:
                groups.append(IngredientGroup(name=title))
            else:
                groups[-1].name = title
        note = _plain(" ".join(str(item.get("note") or "").split()))
        food = item.get("food") or {}
        quantity = item.get("quantity") or 0
        if not food.get("name"):
            # A plain line keeps its wording. Mealie stores quantity 0 or 1 for it.
            line = note or _plain(str(item.get("display") or item.get("originalText") or "")).strip()
            if line:
                groups[-1].ingredients.append(map_ingredient(line, None, None, language=language))
            continue
        name = " ".join(part for part in (food["name"].strip(), note) if part)
        groups[-1].ingredients.append(
            map_ingredient(name, _amount(quantity), _unit_name(item.get("unit"), quantity), language=language))
    return [g for g in groups if g.ingredients]


def _instruction_text(text: Any) -> str:
    """One paragraph without Markdown lists, headings and links; the Smart shows plain text."""
    lines = []
    for line in str(text or "").splitlines():
        line = re.sub(r"^\s*(?:#{1,6}|[-*+]|\d+[.)])\s+", "", line)
        line = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", line)
        lines.append(re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", line).strip())
    # An emoji in front of a setting ("🔥 200 °C") is decoration in Mealie.
    return re.sub(r"🔥\s*", "", " ".join(x for x in lines if x))


def instructions(raw: dict[str, Any]) -> list[dict[str, Any]]:
    return [i for i in raw.get("recipeInstructions") or [] if _instruction_text(i.get("text"))]


def recipe_from_mealie(raw: dict[str, Any], *, language: str = "de-DE") -> Recipe:
    """Build the recipe for the account. Raises RecipeIncomplete when it cannot be saved privately."""
    key = "en" if language.startswith("en") else "de"
    known = CATEGORIES_EN if key == "en" else CATEGORIES_DE
    categories = []
    for category in raw.get("recipeCategory") or []:
        name = " ".join(str(category.get("name") or "").casefold().split())
        name = _CATEGORY_ALIASES[key].get(name, name)
        if name in known and name not in categories:
            categories.append(name)

    total, prep, perform = (minutes(raw, field) for field in ("totalTime", "prepTime", "performTime"))
    total = total or prep + perform
    prep = prep or max(total - perform, 0) or total
    servings = raw.get("recipeServings") or raw.get("recipeYieldQuantity") or 0
    unit = "" if raw.get("recipeServings") else str(raw.get("recipeYield") or "").strip()
    nutrition = {k: v for k, v in (raw.get("nutrition") or {}).items() if v}
    recipe = from_schema_org({
        "name": " ".join(str(raw.get("name") or "").split()),
        "description": raw.get("description") or "",
        "recipeYield": f"{max(round(servings), 1)} {unit}".strip() if servings else None,
        "prepTime": f"PT{prep}M", "totalTime": f"PT{total}M",
        "recipeCategory": categories or [_CATEGORY_DEFAULT[key]],
        "recipeInstructions": [
            {"@type": "HowToStep", "text": _instruction_text(i.get("text")),
             "name": " ".join(str(i.get("summary") or i.get("title") or "").split())}
            for i in instructions(raw)],
        "nutrition": nutrition,
    }, language=language)
    recipe.groups = _groups(raw, language)
    if not recipe.groups:
        raise RecipeIncomplete("ingredients")
    if not recipe.steps:
        raise RecipeIncomplete("steps")
    if recipe.preparation_min < 1 or recipe.ready_in_min < 1:
        raise RecipeIncomplete("times")
    return recipe


# --- Comparable content ----------------------------------------------------

def _setting(mode: str, values: dict[str, Any], choice: dict[str, Any] | None = None) -> list[Any]:
    if mode == "cooking_eggs":
        return [mode, 0, 0, 0, 0, True, (choice or {}).get("size") or "", (choice or {}).get("texture") or ""]
    if mode in PROGRAMMES:
        # Speed and direction belong to the programme, whatever the service returns for them.
        return [mode, values.get("time") or 0,
                (values.get("temperature") or 0) if PROGRAMMES[mode].temperatures else 0, 0, 0, True]
    return [mode, *(values.get(k) or 0 for k in ("time", "temperature", "speed", "weight")),
            values.get("clockwise") is not False]


def content(recipe: Recipe) -> dict[str, Any]:
    """The compared content of a recipe as plain JSON data."""
    steps = []
    for s in recipe.steps:
        m = s.setting
        steps.append([s.title, s.description, None if m is None else _setting(m.mode, {
            "time": m.time_s, "temperature": m.temperature, "speed": m.speed, "weight": m.weight,
            "clockwise": m.clockwise}, {"size": m.size, "texture": m.texture})])
    return {
        "title": recipe.title, "description": recipe.description, "servings": recipe.servings,
        "prep": recipe.preparation_min, "ready": recipe.ready_in_min,
        "ingredients": [[g.name if len(recipe.groups) > 1 else "", i.name, str(i.amount or ""), i.unit or ""]
                        for g in recipe.groups for i in g.ingredients],
        "steps": steps,
    }


def content_from_api(data: dict[str, Any]) -> dict[str, Any]:
    """The same content of a recipe read from the account."""
    recipe = recipe_from_api(data)
    recipe.steps = []
    result = content(recipe)
    size = (data.get("servingSizes") or [{}])[0]
    for step in size.get("steps") or []:
        mode = step.get("mode") or {}
        kind = mode.get("type")
        values = (mode.get("deviceSettings") or [{}])[0] or {}
        result["steps"].append([step.get("title") or "", step.get("description") or "",
                                _setting(str(kind), values, mode.get("modeSetting")) if kind else None])
    return result


def differences(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    return [key for key in new if new[key] != old.get(key)]


def keep_account_steps(payload: dict[str, Any], base_mealie: list, base_account: list, stored: dict[str, Any],
                       new_mealie: list) -> int:
    """Keep steps that were set up in the manufacturer editor, for example a steaming programme.

    A step counts as set up there when the account's version differs from the one Mealie
    produced and Mealie has not changed this step since. Returns how many were kept.
    """
    raw_steps = ((stored.get("servingSizes") or [{}])[0].get("steps")) or []
    if not len(base_mealie) == len(base_account) == len(raw_steps):
        return 0
    target = payload["servingSizes"][0]["steps"]
    kept = 0
    for tag, i1, i2, j1, _ in SequenceMatcher(None, [repr(s) for s in base_mealie],
                                              [repr(s) for s in new_mealie], autojunk=False).get_opcodes():
        if tag != "equal":
            continue
        for offset in range(i2 - i1):
            if base_mealie[i1 + offset] == base_account[i1 + offset]:
                continue
            raw = raw_steps[i1 + offset]
            step = {"id": None, "title": raw.get("title") or "", "description": raw.get("description") or "",
                    "ingredients": []}
            if mode := raw.get("mode"):
                step["mode"] = {"type": mode.get("type"), "modeSetting": mode.get("modeSetting"),
                                "deviceSettings": mode.get("deviceSettings") or []}
            target[j1 + offset] = step
            kept += 1
    return kept


# --- Monsieur Cuisine -> Mealie -------------------------------------------

def instruction_from_step(step: list, *, language: str = "de-DE") -> dict[str, Any]:
    """A Mealie instruction that translates back into the same step where the translator can."""
    title, description, setting = step
    text = description or title
    if setting:
        mode, time_s, temperature, speed, weight, clockwise, *eggs = setting
        machine = MachineSetting(mode=mode, time_s=time_s, speed=speed, temperature=temperature,
                                 clockwise=clockwise, weight=weight, **dict(zip(("size", "texture"), eggs)))
        english = language.startswith("en")
        if mode == "customized":
            text = f"**{machine.describe(language)}** {description}".strip()
        elif mode == "scale":
            already = re.search(rf"\b{weight}\s*g\b", description)
            text = description if already else (
                f"Weigh **{weight} g**. {description}" if english else f"**{weight} g** abwiegen. {description}").strip()
        elif chain := chain_for(machine, language):
            text = f"**{chain}** {description}".strip()
        else:
            text = f"{'Programme' if english else 'Programm'} {mode}. {description}".strip()
    return {"title": "", "summary": title, "text": text, "ingredientReferences": []}


def _duration(value: int, language: str) -> str:
    hours, rest = divmod(int(value), 60)
    names = ("h", "min") if language.startswith("en") else ("Std.", "Min.")
    return " ".join(f"{n} {unit}" for n, unit in ((hours, names[0]), (rest, names[1])) if n) or f"0 {names[1]}"


def _time_patch(field: str, value: int, raw: dict[str, Any], language: str) -> dict[str, Any]:
    """Mealie shows number and text one after the other, so only one of them may hold the time."""
    if f"{field}Seconds" in raw:
        return {f"{field}Seconds": value * 60 if value > 0 else None, field: None}
    return {field: _duration(value, language) if value > 0 or field != "performTime" else None}  # Mealie without the number


def _ingredient_line(item: list) -> str:
    _, name, amount, unit = item
    unit = {"El": "EL", "Tl": "TL"}.get(unit, unit)
    amount = amount.replace(".", ",") if re.fullmatch(r"\d+\.\d+", amount) else amount
    return " ".join(x for x in (amount, unit, name) if x)


def _merge_ingredients(base: list, new: list, raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep Mealie's structured ingredients, replace only what changed in the account."""
    aligned = raw if len(raw) == len(base) else []
    result = []
    matcher = SequenceMatcher(None, [repr(x) for x in base], [repr(x) for x in new], autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        for offset in range(j2 - j1):
            item = new[j1 + offset]
            old = aligned[i1 + offset] if aligned and i1 + offset < i2 else None
            if tag == "equal" and old is not None:
                result.append(old)
                continue
            before = base[i1 + offset] if i1 + offset < i2 else None
            try:
                quantity = float(item[2])
            except ValueError:
                quantity = None
            if old is not None and quantity is not None and old.get("food") and before[1] == item[1] and before[3] == item[3]:
                result.append({**old, "quantity": quantity, "display": "", "originalText": _ingredient_line(item)})
            else:
                line = _ingredient_line(item)
                result.append({"quantity": 0, "unit": None, "food": None, "note": line, "originalText": line,
                               "title": item[0] or None})
    return result


def _merge_instructions(base: list, new: list, raw: list[dict[str, Any]], language: str) -> list[dict[str, Any]]:
    aligned = raw if len(raw) == len(base) else []
    result = []
    matcher = SequenceMatcher(None, [repr(x) for x in base], [repr(x) for x in new], autojunk=False)
    for tag, i1, _, j1, j2 in matcher.get_opcodes():
        for offset in range(j2 - j1):
            if tag == "equal" and aligned:
                result.append(aligned[i1 + offset])
            else:
                result.append(instruction_from_step(new[j1 + offset], language=language))
    return result


def patch_for_mealie(base: dict[str, Any] | None, new: dict[str, Any], raw: dict[str, Any], *,
                     language: str = "de-DE") -> dict[str, Any]:
    """The Mealie fields to change so that Mealie follows an edit made in the account.

    base: account content at the last sync, None for a recipe that is new in Mealie.
    raw: the current Mealie recipe. Unchanged fields, steps and ingredients stay as they are.
    """
    changed = differences(base or {}, new)
    patch: dict[str, Any] = {}
    if "title" in changed:
        patch["name"] = new["title"]
    if "description" in changed:
        patch["description"] = new["description"]
    if "servings" in changed:
        patch["recipeServings"] = float(new["servings"] or 0)
    if "prep" in changed:
        patch |= _time_patch("prepTime", new["prep"], raw, language)
    if "ready" in changed:
        patch |= _time_patch("totalTime", new["ready"], raw, language)
    if "prep" in changed or "ready" in changed:
        patch |= _time_patch("performTime", new["ready"] - new["prep"], raw, language)
    if "ingredients" in changed:
        patch["recipeIngredient"] = _merge_ingredients(
            (base or {}).get("ingredients") or [], new["ingredients"], raw.get("recipeIngredient") or [])
    if "steps" in changed:
        patch["recipeInstructions"] = _merge_instructions(
            (base or {}).get("steps") or [], new["steps"], instructions(raw) if base else [], language)
    return patch


def same_title(left: Any, right: Any) -> bool:
    def norm(value):
        return " ".join(str(value or "").split()).casefold()[:MAX_TITLE]
    return bool(norm(left)) and norm(left) == norm(right)


__all__ = ["RecipeIncomplete", "content", "content_from_api", "differences", "instruction_from_step", "instructions",
           "keep_account_steps", "minutes", "patch_for_mealie", "recipe_from_mealie", "same_title", "MAX_DESCRIPTION"]
