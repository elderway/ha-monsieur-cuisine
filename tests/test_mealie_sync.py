"""Mealie sync: conversion in both directions and the engine against two simulated services."""
import asyncio
import copy
from datetime import date, timedelta
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

import pytest

sys.path.append(str(Path(__file__).parents[1] / "custom_components" / "monsieur_cuisine"))

from mcbridge.client import McApiError  # noqa: E402
from mcbridge.mealie import (RecipeIncomplete, content, content_from_api, minutes, patch_for_mealie,  # noqa: E402
                             recipe_from_mealie)
from mcbridge.payload import build_payload  # noqa: E402
from mcbridge.sync import MealieMissing, SyncAborted, SyncEngine, new_state  # noqa: E402

TODAY = date(2026, 12, 28)
GRAM = {"name": "Gramm", "abbreviation": "g", "useAbbreviation": True}
SPOON = {"name": "Teelöffel", "abbreviation": "TL", "useAbbreviation": True}


def mealie_recipe(name="Tomatensuppe", **changes):
    return {
        "name": name, "description": "Schnell und **mild**.", "recipeServings": 3.0, "recipeYield": "",
        "recipeYieldQuantity": 0.0, "prepTime": "10 Min.", "performTime": "20 Min.", "totalTime": "30 Min.",
        "recipeCategory": [{"name": "Abendessen"}], "nutrition": {"proteinContent": "12"}, "image": None, "extras": {},
        "recipeIngredient": [
            {"quantity": 500.0, "unit": GRAM, "food": {"name": "Tomaten"}, "note": "(reif)", "display": "500 g Tomaten"},
            {"quantity": 0.5, "unit": SPOON, "food": {"name": "Kümmel, gemahlen"}, "note": "", "display": "¹/₂ TL Kümmel"},
            {"quantity": 0.0, "unit": None, "food": None, "note": "Salz und Pfeffer", "display": "Salz und Pfeffer"}],
        "recipeInstructions": [
            {"title": "", "summary": "Tomaten zugeben", "text": "Tomaten in den Mixtopf geben."},
            {"title": "", "summary": "Suppe garen", "text": "**15 Min. / 100 °C / Linkslauf / Stufe 1** garen."},
            {"title": "", "summary": "Würzen", "text": "Mit Kümmel, Salz und Pfeffer würzen."}],
        **changes}


class FakeMealie:
    def __init__(self):
        self.store, self.entries, self.images, self.clock, self.next_id = {}, [], {}, 0, 1

    def tick(self, raw):
        self.clock += 1
        raw["updatedAt"] = f"t{self.clock}"

    def put(self, name="Tomatensuppe", **changes):
        key = f"id-{len(self.store) + 1}"
        raw = {"id": key, "slug": name.lower().replace(" ", "-"), **mealie_recipe(name, **changes)}
        self.tick(raw)
        self.store[key] = raw
        return key

    def edit(self, key, **changes):
        self.store[key].update(changes)
        self.tick(self.store[key])

    def remove(self, key):
        del self.store[key]
        self.entries = [e for e in self.entries if e["recipeId"] != key]

    def dish(self, day, key, meal="dinner"):
        self.entries.append({"id": self.next_id, "date": day.isoformat(), "entryType": meal, "recipeId": key,
                             "title": "", "text": "Hinweis"})
        self.next_id += 1

    async def recipes(self):
        return [{k: raw.get(k) for k in ("id", "slug", "name", "updatedAt", "image", "recipeCategory")}
                for raw in self.store.values()]

    async def recipe(self, key):
        raw = self.store.get(key) or next((r for r in self.store.values() if r["slug"] == key), None)
        if raw is None:
            raise MealieMissing(key)
        return copy.deepcopy(raw)

    async def create_recipe(self, name):
        key = self.put(name, recipeIngredient=[], recipeInstructions=[], description="", prepTime=None,
                       totalTime=None, performTime=None)
        return self.store[key]["slug"]

    async def patch_recipe(self, slug, patch):
        raw = next(r for r in self.store.values() if r["slug"] == slug)
        raw.update(copy.deepcopy(patch))
        self.tick(raw)

    async def image(self, recipe_id):
        return self.images.get(recipe_id)

    async def put_image(self, slug, image):
        raw = next(r for r in self.store.values() if r["slug"] == slug)
        self.images[raw["id"]] = image
        raw["image"] = f"img{self.clock}"
        self.tick(raw)

    async def plan(self, first, last):
        return [copy.deepcopy(e) for e in self.entries if first.isoformat() <= e["date"] <= last.isoformat()]

    async def add_plan(self, day, meal, *, recipe_id=None, title="", text=""):
        self.dish(day, recipe_id, meal)
        self.entries[-1].update(title=title, text=text)
        return self.entries[-1]

    async def move_plan(self, entry, day):
        next(e for e in self.entries if e["id"] == entry["id"])["date"] = day.isoformat()

    async def delete_plan(self, entry_id):
        self.entries = [e for e in self.entries if e["id"] != entry_id]


class FakeAccount:
    """Behaves like the service: a new recipe stays a draft until it is saved once more."""

    def __init__(self):
        self.store, self.planner, self.next_id, self.clock = {}, [], 100, 0
        self.writes, self.lose_plans, self.refuse = [], False, None

    def _save(self, recipe_id, payload, status):
        self.clock += 1
        saved = copy.deepcopy(payload)
        for name in ("detailsImage", "thumbnail"):
            if media := saved.get(name):
                saved[name] = {"landscapeMedia": {"id": media["landscapeMediaId"],
                                                  "isAiGenerated": media["landscapeIsAiGenerated"]}}
        self.store[recipe_id] = {**saved, "id": recipe_id, "status": status, "lastUpdated": f"c{self.clock}"}

    async def list_own_recipes(self, page=1, size=50, query=""):
        rows = [{k: r.get(k) for k in ("id", "title", "status", "lastUpdated")} for r in self.store.values()
                if r["status"] != "trash"]
        return {"total": len(rows), "recipes": rows[(page - 1) * size:page * size]}

    async def get_own_recipe(self, recipe_id):
        if recipe_id not in self.store:
            raise McApiError(404)
        return copy.deepcopy(self.store[recipe_id])

    async def upload_cover(self, image, role):
        assert image
        self.next_id += 1
        self.writes.append("cover")
        return self.next_id

    async def create_recipe(self, payload):
        if self.refuse:
            raise self.refuse
        self.next_id += 1
        self._save(self.next_id, payload, "draft")
        self.writes.append("create")
        return {"id": self.next_id}

    async def update_recipe(self, recipe_id, payload):
        if self.refuse:
            raise self.refuse
        self._save(recipe_id, payload, payload["status"])
        self.writes.append("update")
        return self.store[recipe_id]

    async def trash_recipe(self, recipe_id):
        self.store[recipe_id]["status"] = "trash"
        self.writes.append("trash")

    async def get_weekly_planner(self, lower, upper):
        return {"weeklyPlanner": copy.deepcopy(self.planner)}

    async def add_planner_entry(self, recipe_id, day):
        self.writes.append("plan")
        if not self.lose_plans:
            self.next_id += 1
            self.planner.append({"id": self.next_id, "plannedTime": f"{day} 00:00:00",
                                 "recipe": {"id": recipe_id, "name": self.store.get(recipe_id, {}).get("title", "Katalog"),
                                            "url": f"https://www.monsieur-cuisine.com/de/rezepte/{recipe_id}"}})

    async def remove_planner_entries(self, ids):
        if ids:
            self.writes.append("unplan")
        self.planner = [e for e in self.planner if e["id"] not in ids]


class World:
    def __init__(self):
        self.mealie, self.account, self.state, self.time = FakeMealie(), FakeAccount(), new_state(), 0

    def sync(self, **options):
        async def covers(raw, source):
            return {"details": b"d", "thumbnail": b"t", "ai_generated": source is None}

        async def save():
            pass

        engine = SyncEngine(self.mealie, self.account, self.state, covers=covers, save=save, today=lambda: TODAY,
                            zone=ZoneInfo("Europe/Berlin"), now=lambda: self.time)
        self.account.writes.clear()
        return asyncio.run(engine.run(**options))

    def link(self, key):
        return self.account.store[self.state["links"][key]["mc"]]

    def edit_account(self, key, change):
        stored = self.link(key)
        change(stored)
        self.account.clock += 1
        stored["lastUpdated"] = f"c{self.account.clock}"

    def days(self):
        return sorted((e["plannedTime"][:10], e["recipe"]["name"]) for e in self.account.planner)


@pytest.fixture
def world():
    return World()


# --- Conversion ------------------------------------------------------------

def test_mealie_recipe_becomes_device_steps():
    recipe = recipe_from_mealie(mealie_recipe())
    assert [s.title for s in recipe.steps] == ["Tomaten zugeben", "Suppe garen", "Würzen"]
    machine = recipe.steps[1].setting
    assert (machine.time_s, machine.temperature, machine.speed, machine.clockwise) == (900, 100, 1, False)
    assert [(i.amount, i.unit, i.name) for i in recipe.groups[0].ingredients] == [
        ("500", "g", "Tomaten (reif)"), ("0.5", "Tl", "Kümmel, gemahlen"), ("", "", "Salz und Pfeffer")]
    assert (recipe.servings, recipe.preparation_min, recipe.ready_in_min) == (3, 10, 30)
    assert recipe.description == "Schnell und mild."
    assert recipe.category_ids == [332] and recipe.nutrients_per_serving == {"protein": 12}


def test_ingredient_sections_become_groups():
    raw = mealie_recipe()
    raw["recipeIngredient"][0]["title"] = "Suppe"
    raw["recipeIngredient"][2]["title"] = "Gewürze"
    assert [(g.name, len(g.ingredients)) for g in recipe_from_mealie(raw).groups] == [("Suppe", 2), ("Gewürze", 1)]


@pytest.mark.parametrize("text, expected", [
    ("1 Std. 5 Min.", 65), ("45 Min.", 45), ("1 hour 30 minutes", 90), ("1,5 Stunden", 90), ("PT1H10M", 70),
    ("2 h", 120), ("", 0)])
def test_times(text, expected):
    assert minutes({"totalTime": text}, "totalTime") == expected


@pytest.mark.parametrize("raw, expected", [
    ({"totalTime": None, "totalTimeSeconds": 2400}, 40), ({"totalTime": "plus 2 h rest", "totalTimeSeconds": 2100}, 35),
    ({"totalTime": "40 Min.", "totalTimeSeconds": None}, 40), ({"totalTime": "40 Min.", "totalTimeSeconds": 0}, 40),
    ({"totalTime": None, "totalTimeSeconds": None}, 0)])
def test_number_comes_before_text(raw, expected):
    assert minutes(raw, "totalTime") == expected


def _account_times(raw, prep, ready):
    base = content(recipe_from_mealie(raw))
    return patch_for_mealie(base, {**base, "prep": prep, "ready": ready}, raw)


def test_times_from_the_account_fill_only_the_number():
    raw = mealie_recipe(prepTimeSeconds=600, performTimeSeconds=1200, totalTimeSeconds=1800)
    assert _account_times(raw, 15, 45) == {
        "prepTimeSeconds": 900, "prepTime": None, "totalTimeSeconds": 2700, "totalTime": None,
        "performTimeSeconds": 1800, "performTime": None}
    assert _account_times(raw, 30, 30) == {
        "prepTimeSeconds": 1800, "prepTime": None, "performTimeSeconds": None, "performTime": None}


def test_times_from_the_account_without_number_field_stay_text():
    assert _account_times(mealie_recipe(), 15, 45) == {"prepTime": "15 Min.", "totalTime": "45 Min.", "performTime": "30 Min."}


@pytest.mark.parametrize("changes, missing", [
    ({"recipeIngredient": []}, "ingredients"), ({"recipeInstructions": []}, "steps"),
    ({"prepTime": None, "performTime": None, "totalTime": None}, "times")])
def test_incomplete_recipe_is_named(changes, missing):
    with pytest.raises(RecipeIncomplete, match=missing):
        recipe_from_mealie(mealie_recipe(**changes))


def test_unknown_category_uses_main_courses():
    assert recipe_from_mealie(mealie_recipe(recipeCategory=[])).category_ids == [260]
    assert recipe_from_mealie(mealie_recipe(recipeCategory=[{"name": "Snack"}])).category_ids == [252]


def test_account_edit_changes_only_what_changed():
    raw = mealie_recipe()
    base = content(recipe_from_mealie(raw))
    new = copy.deepcopy(base)
    new["steps"][1][2][1] = 1200  # 20 instead of 15 minutes
    new["ingredients"][0][2] = "600"
    patch = patch_for_mealie(base, new, raw)
    assert list(patch) == ["recipeIngredient", "recipeInstructions"]
    assert patch["recipeInstructions"][0] == raw["recipeInstructions"][0]
    assert "**20 Min. / 100 °C / Stufe 1 / Linkslauf** garen." == patch["recipeInstructions"][1]["text"]
    assert patch["recipeIngredient"][0]["quantity"] == 600 and patch["recipeIngredient"][0]["food"] == {"name": "Tomaten"}
    assert patch["recipeIngredient"][1:] == raw["recipeIngredient"][1:]
    assert content(recipe_from_mealie({**raw, **patch})) == new


def test_new_account_recipe_survives_the_round_trip():
    original = recipe_from_mealie(mealie_recipe())
    stored = {**build_payload(original), "id": 7}
    new = content_from_api(stored)
    assert new == content(original)
    raw = {**mealie_recipe(recipeIngredient=[], recipeInstructions=[]), **patch_for_mealie(None, new, {})}
    # Lines without a Mealie food are kept as written, amounts included.
    again = content(recipe_from_mealie(raw))
    assert again["steps"] == new["steps"] and again["ready"] == 30
    assert raw["recipeIngredient"][0]["note"] == "500 g Tomaten (reif)"


# --- Recipes ---------------------------------------------------------------

def test_new_recipe_is_saved_privately_once(world):
    key = world.mealie.put()
    world.sync()
    assert world.link(key)["status"] == "private-publish"
    assert world.account.writes == ["cover", "cover", "create", "update"]
    assert world.mealie.images[key] == b"d", "the drawn cover is shown in Mealie as well"
    for _ in range(3):
        report = world.sync()
        assert world.account.writes == [] and report.actions == [] and not report.problems


def test_same_recipe_in_both_is_linked_without_writing(world):
    key = world.mealie.put()
    world.sync()
    world.state.clear()
    report = world.sync()
    assert world.account.writes == [] and len(world.account.store) == 1
    assert world.state["links"][key] and "link in account" in report.actions[0]


def test_mealie_edit_updates_in_place_and_keeps_the_cover(world):
    key = world.mealie.put()
    world.sync()
    world.sync()
    before = world.link(key)["id"], world.link(key)["thumbnail"]
    world.mealie.edit(key, name="Tomatensuppe mild", prepTime="12 Min.")
    world.sync()
    assert world.account.writes == ["update"]
    assert (world.link(key)["id"], world.link(key)["thumbnail"]) == before
    assert world.link(key)["title"] == "Tomatensuppe mild" and world.link(key)["status"] == "private-publish"
    assert world.link(key)["servingSizes"][0]["preparationTime"] == 12


def test_rating_or_last_made_does_not_rewrite(world):
    key = world.mealie.put()
    world.sync()
    world.sync()
    world.mealie.edit(key, rating=5)
    assert world.sync().actions == []


def test_new_picture_is_uploaded(world):
    key = world.mealie.put()
    world.sync()
    world.sync()
    asyncio.run(world.mealie.put_image(world.mealie.store[key]["slug"], b"photo"))
    world.sync()
    assert world.account.writes == ["cover", "cover", "update"]
    assert world.link(key)["thumbnail"]["landscapeMedia"]["isAiGenerated"] is False
    assert world.sync().actions == []


def test_account_edit_reaches_mealie(world):
    key = world.mealie.put()
    world.sync()
    world.sync()

    def longer(stored):
        stored["servingSizes"][0]["steps"][1]["mode"]["deviceSettings"][0]["time"] = 1200
    world.edit_account(key, longer)
    report = world.sync()
    assert "20 Min." in world.mealie.store[key]["recipeInstructions"][1]["text"]
    assert world.account.writes == [] and report.mealie_changed and report.notices[0][0] == "pulled"
    assert world.sync().actions == [] and world.sync().actions == []


def test_conflict_is_won_by_mealie_and_reported(world):
    key = world.mealie.put()
    world.sync()
    world.sync()
    world.edit_account(key, lambda stored: stored.update(title="Aus der App"))
    world.mealie.edit(key, name="Aus Mealie")
    report = world.sync()
    assert world.link(key)["title"] == "Aus Mealie" and ("conflict", {"name": "Aus Mealie"}) in report.notices
    assert world.sync().actions == []


def test_programme_from_the_editor_survives_a_mealie_edit(world):
    key = world.mealie.put()
    world.sync()
    world.sync()
    # "ramp" is a mode the translator does not know.
    steam = {"type": "ramp", "modeSetting": None, "deviceSettings": [{"order": 0, "time": 1080}]}
    world.edit_account(key, lambda stored: stored["servingSizes"][0]["steps"][1].update(mode=steam, description="Dämpfen"))
    world.sync()
    assert "ramp" in world.mealie.store[key]["recipeInstructions"][1]["text"]
    world.sync()
    steps = copy.deepcopy(world.mealie.store[key]["recipeInstructions"])
    steps[2]["text"] = "Kräftig würzen."
    world.mealie.edit(key, recipeInstructions=steps)
    world.sync()
    stored = world.link(key)["servingSizes"][0]["steps"]
    assert stored[1]["mode"]["type"] == "ramp" and stored[2]["description"] == "Kräftig würzen."
    assert world.sync().actions == []


def test_own_recipe_from_the_app_is_imported_and_never_deleted_there(world):
    payload = build_payload(recipe_from_mealie(mealie_recipe("App-Rezept")), status="private-publish")
    media = {"landscapeMediaId": 1, "landscapeIsAiGenerated": False}
    world.account._save(50, {**payload, "detailsImage": media, "thumbnail": media}, "private-publish")
    world.account._save(51, {**payload, "title": "Entwurf"}, "draft")
    report = world.sync()
    assert [r["name"] for r in world.mealie.store.values()] == ["App-Rezept"], "a draft is left alone"
    assert report.notices == [("imported", {"name": "App-Rezept"})]
    assert world.sync().actions == [] and world.account.writes == []
    world.mealie.put("Etwas anderes")
    world.sync()
    world.mealie.remove(next(iter(world.mealie.store)))
    report = world.sync()
    assert world.account.store[50]["status"] == "private-publish" and report.notices[0][0] == "kept_in_account"
    assert world.sync().actions == [], "it is not imported again"


def test_deleted_in_mealie_is_deleted_in_the_account(world):
    keys = [world.mealie.put(f"Rezept {n}") for n in range(5)]
    world.sync()
    for key in keys[:2]:
        world.mealie.remove(key)
    world.sync()
    assert world.account.writes == ["trash", "trash"]
    assert world.sync().actions == []


def test_many_deletions_wait_for_confirmation(world):
    keys = [world.mealie.put(f"Rezept {n}") for n in range(5)]
    world.sync()
    for key in keys[:3]:
        world.mealie.remove(key)
    report = world.sync()
    assert "trash" not in world.account.writes and report.problems[0][0] == "deletions_held"
    world.sync(manual=True)
    assert world.account.writes.count("trash") == 3


def test_empty_mealie_answer_changes_nothing(world):
    world.mealie.put()
    world.sync()
    world.mealie.store.clear()
    with pytest.raises(SyncAborted):
        world.sync()
    assert world.account.writes == []


def test_deleted_in_the_account_is_saved_again(world):
    key = world.mealie.put()
    world.mealie.dish(TODAY, key)
    world.sync()
    old = world.state["links"][key]["mc"]
    del world.account.store[old]
    world.account.planner.clear()
    report = world.sync()
    assert world.state["links"][key]["mc"] != old and ("restored_in_account", {"name": "Tomatensuppe"}) in report.notices
    assert len(world.mealie.entries) == 1 and world.days() == [("2026-12-28", "Tomatensuppe")]
    assert world.sync().actions == []


def test_refused_recipe_waits_and_the_others_continue(world):
    world.mealie.put("Eins")
    world.account.refuse = McApiError(400, 40009, "Invalid complexity")
    report = world.sync()
    assert report.problems[0][0] == "recipe_failed" and "Invalid complexity" in report.problems[0][1]["reason"]
    assert world.sync().actions == [], "not sent again right away"
    world.account.refuse = None
    world.time = 700
    assert world.sync().problems == [] and len(world.account.store) == 1


def test_interrupted_save_leaves_no_duplicate(world):
    key = world.mealie.put()
    original, world.account.update_recipe = world.account.update_recipe, None

    async def lost(recipe_id, payload):
        raise TimeoutError
    world.account.update_recipe = lost
    world.sync()
    assert [r["status"] for r in world.account.store.values()] == ["draft"]
    world.account.update_recipe, world.time = original, 700
    world.sync()
    assert [r["status"] for r in world.account.store.values()] == ["private-publish"] and world.link(key)


def test_incomplete_recipe_is_only_a_hint(world):
    world.mealie.put(prepTime=None, performTime=None, totalTime=None)
    report = world.sync()
    assert report.hints == [("incomplete_times", {"name": "Tomatensuppe"})] and not report.problems
    assert world.account.store == {}


def test_dry_run_writes_nothing(world):
    key = world.mealie.put()
    world.mealie.dish(TODAY, key)
    report = world.sync(dry_run=True)
    assert report.actions == ["create in account: Tomatensuppe"]
    assert world.account.writes == [] and world.state == new_state() and not world.mealie.images


# --- Meal plan -------------------------------------------------------------

def planned_world(world, count=1):
    keys = [world.mealie.put(f"Gericht {n}") for n in range(count)]
    for n, key in enumerate(keys):
        world.mealie.dish(TODAY + timedelta(days=n), key)
    world.sync()
    world.sync()
    return keys


def test_plan_reaches_the_account_once(world):
    key = world.mealie.put()
    world.mealie.dish(TODAY, key, "lunch")
    world.mealie.dish(TODAY, key, "dinner")
    world.mealie.dish(TODAY - timedelta(days=1), key)
    world.mealie.dish(TODAY + timedelta(days=3), key)
    world.sync()
    assert world.days() == [("2026-12-28", "Tomatensuppe"), ("2026-12-31", "Tomatensuppe")]
    assert world.sync().actions == []


def test_plan_removed_in_mealie_is_removed_in_the_account(world):
    planned_world(world, 4)
    world.mealie.entries.clear()
    world.sync()
    assert world.days() == [] and world.sync().actions == []


def test_dish_added_in_the_app_reaches_mealie(world):
    keys = planned_world(world, 2)
    world.mealie.edit(keys[1], recipeCategory=[{"name": "Frühstück"}])
    world.sync()
    asyncio.run(world.account.add_planner_entry(world.state["links"][keys[1]]["mc"], date(2027, 1, 2)))
    world.sync()
    assert [(e["date"], e["entryType"]) for e in world.mealie.entries if e["recipeId"] == keys[1]][-1] == (
        "2027-01-02", "breakfast")
    assert world.sync().actions == []


def test_dish_removed_in_the_app_is_removed_in_mealie(world):
    planned_world(world, 4)
    world.account.planner.pop(0)
    report = world.sync()
    assert len(world.mealie.entries) == 3 and report.notices[0][0] == "plan_removed"
    assert world.sync().actions == []


def test_dish_moved_in_the_app_keeps_meal_and_hint(world):
    planned_world(world, 3)
    world.mealie.entries[0]["entryType"] = "lunch"
    world.account.planner[0]["plannedTime"] = "2027-01-05 00:00:00"
    world.sync()
    moved = next(e for e in world.mealie.entries if e["date"] == "2027-01-05")
    assert (moved["entryType"], moved["text"]) == ("lunch", "Hinweis") and len(world.mealie.entries) == 3
    assert world.sync().actions == []


def test_empty_planner_does_not_clear_mealie(world):
    planned_world(world, 5)
    world.account.planner.clear()
    report = world.sync()
    assert len(world.mealie.entries) == 5 and len(world.days()) == 5
    assert report.notices[0] == ("plan_restored", {"count": 5})


def test_planner_that_loses_entries_is_not_filled_again_and_again(world):
    keys = [world.mealie.put(f"Gericht {n}") for n in range(4)]
    for n, key in enumerate(keys):
        world.mealie.dish(TODAY + timedelta(days=n), key)
    world.account.lose_plans = True
    report = world.sync()
    assert world.account.writes.count("plan") == 1 and report.problems == [("plan_blocked", {"count": 4})]
    world.sync()
    assert "plan" not in world.account.writes
    world.account.lose_plans = False
    world.sync(manual=True)
    assert len(world.days()) == 4


def test_catalogue_dish_becomes_a_note_with_link(world):
    planned_world(world, 1)
    asyncio.run(world.account.add_planner_entry(999, date(2026, 12, 30)))
    world.sync()
    note = world.mealie.entries[-1]
    assert (note["date"], note["entryType"], note["title"], note["recipeId"]) == ("2026-12-30", "dinner", "Katalog", None)
    assert note["text"].startswith("https://") and world.sync().actions == []
    asyncio.run(world.mealie.delete_plan(note["id"]))
    world.sync()
    assert len(world.days()) == 1 and world.sync().actions == []


def test_deleted_recipe_leaves_no_planner_entry_or_note(world):
    keys = planned_world(world, 3)
    world.mealie.remove(keys[0])
    world.sync()
    assert len(world.days()) == 2 and all(e["recipeId"] for e in world.mealie.entries)
    assert world.sync().actions == []


def test_past_days_are_left_alone(world):
    planned_world(world, 2)
    world.state["plan"]["2026-12-01|id-1"] = [1]
    world.sync()
    assert "2026-12-01|id-1" not in world.state["plan"] and len(world.mealie.entries) == 2
