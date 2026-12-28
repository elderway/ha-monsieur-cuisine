"""The Smart's programmes: recipe text -> step -> account -> comparable content -> recipe text."""
import pytest

from mcbridge.mealie import content, content_from_api, instruction_from_step
from mcbridge.models import MachineSetting, Recipe, Step
from mcbridge.payload import build_payload
from mcbridge.programmes import PROGRAMMES, chain_for, find_programme
from mcbridge.translator import translate_step

GERMAN = [
    ("**Programm Dampfgaren / 18 Min.** Deckel schließen.", MachineSetting("steaming", 1080)),
    ("Programm Anbraten / 130 °C / 4 Min.", MachineSetting("roasting", 240, temperature=130)),
    ("Programm Fester Teig / 2 Min. kneten.", MachineSetting("kneading_solid_dough", 120)),
    ("Programm Weicher Teig / 1 Min. 30 Sek.", MachineSetting("kneading_soft_dough", 90)),
    ("Programm Flüssiger Teig / 60 Sek.", MachineSetting("kneading_liquid_dough", 60)),
    ("Programm Reis kochen / 25 Min.", MachineSetting("rice_cooking", 1500)),
    ("Programm Food Processor / 30 Sek.", MachineSetting("food_processor", 30)),
    ("Programm Pürieren / 60 Sek.", MachineSetting("puree", 60)),
    ("Programm Smoothie / 45 Sek.", MachineSetting("smoothie", 45)),
    ("Programm Turbo / 2 Sek.", MachineSetting("turbo", 2)),
    ("Programm Fermentieren / 40 °C / 8 Std.", MachineSetting("fermentation", 28800, temperature=40)),
    ("Programm Sous-vide / 62 °C / 45 Min.", MachineSetting("sous_vide", 2700, temperature=62)),
    ("Programm Slow Cooking / 90 °C / 4 Std.", MachineSetting("slow_cooking", 14400, temperature=90)),
    ("Programm Eier kochen / Größe M / hart", MachineSetting("cooking_eggs", size="medium", texture="hard")),
]


def translate(text, language="de-DE"):
    warnings = []
    return translate_step(text.replace("**", ""), warnings, language=language), warnings


@pytest.mark.parametrize(("text", "setting"), GERMAN)
def test_german_chain_becomes_the_programme(text, setting):
    steps, warnings = translate(text)
    assert ([s.setting for s in steps], warnings) == ([setting], [])


def test_every_programme_is_covered():
    assert {setting.mode for _, setting in GERMAN} == set(PROGRAMMES)


@pytest.mark.parametrize("language", ["de-DE", "en-US"])
@pytest.mark.parametrize("setting", [s for _, s in GERMAN], ids=lambda s: s.mode)
def test_round_trip_through_account_and_mealie(setting, language):
    step = Step("Titel", "Danach kurz ruhen lassen.", setting)
    recipe = Recipe(title="x", steps=[step], language=language)
    payload = build_payload(recipe)
    # The service adds its own speed, direction and temperature to a programme.
    for row in payload["servingSizes"][0]["steps"][0]["mode"]["deviceSettings"] or []:
        row.update({"speed": None, "clockwise": False, "temperature": row.get("temperature", 0)})
    stored = content_from_api({**payload, "servingSizes": payload["servingSizes"]})["steps"]
    assert stored == content(recipe)["steps"]
    steps, warnings = translate(instruction_from_step(stored[0], language=language)["text"], language)
    assert [(s.setting, s.description) for s in steps] == [(setting, step.description)] and not warnings
    assert find_programme(chain_for(setting, language))[1] == setting


@pytest.mark.parametrize("text", [
    "Programm Dampfgaren / 90 Min.", "Programm Fester Teig / 10 Sek.", "Programm Anbraten / 200 °C / 3 Min.",
    "Programm Eier kochen / 12 Min.", "Programm Food Processor / Stufe 4", "Programm Pürieren / 60 °C / 60 Sek."])
def test_values_outside_the_programme_stay_text_with_a_note(text):
    steps, warnings = translate(text)
    assert [s.setting for s in steps] == [None] and len(warnings) == 1


def test_words_without_a_chain_stay_text():
    assert [s.setting for s in translate("Am Gerät das Programm Dampfgaren wählen.")[0]] == [None]


@pytest.mark.parametrize(("text", "weight"), [
    ("250 g Magerquark in den Mixtopf einwiegen.", 250), ("0,5 kg Mehl abwiegen.", 500),
    ("3 g Salz abwiegen.", None), ("6 kg Kartoffeln abwiegen.", None), ("200 g Skyr und 150 g Joghurt einwiegen.", None)])
def test_scale_step_within_the_limits_of_the_editor(text, weight):
    setting = translate(text)[0][0].setting
    assert (setting.weight if setting else None) == weight
