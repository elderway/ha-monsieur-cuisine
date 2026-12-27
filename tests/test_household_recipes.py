"""Recipes with Markdown emphasis and a direction outside the setting chain."""
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "custom_components" / "monsieur_cuisine"))

from mcbridge.sources import from_schema_org  # noqa: E402
from mcbridge.translator import translate_step  # noqa: E402


def _recipe(*steps, **extra):
    return from_schema_org({"name": "**Suppe**", "recipeIngredient": ["100 g **Mehl**"],
                            "recipeInstructions": [{"@type": "HowToStep", "text": s} for s in steps], **extra})


def test_markdown_does_not_reach_the_smart():
    r = _recipe("Beides in den Mixtopf geben und **5 Sek. / Stufe 5** zerkleinern.", description="🍛 **Mild**")
    assert r.title == "Suppe" and r.description == "🍛 Mild"
    assert r.groups[0].ingredients[0].name == "Mehl"
    assert r.steps[0].title == "Zerkleinern"
    assert (r.steps[0].setting.time_s, r.steps[0].setting.speed) == (5, 5)
    assert not any("*" in s.title + s.description for s in r.steps)


def test_direction_after_the_chain():
    step, = translate_step("Öl zugeben und 20 Sek. / Stufe 2 mit Linkslauf mischen.", [])
    assert step.setting.clockwise is False


def test_negated_direction_stays_clockwise():
    step, = translate_step("20 Sek. / Stufe 2 ohne Linkslauf mischen.", [])
    assert step.setting.clockwise is True


def test_ambiguous_direction_is_reported():
    warnings = []
    steps = translate_step("Erst 5 Sek. / Stufe 5, dann 2 Min. / Stufe 1 im Linkslauf rühren.", warnings)
    assert all(s.setting.clockwise for s in steps if s.setting)
    assert any("Linkslauf" in w for w in warnings)


def test_other_negation_keeps_the_direction_and_gives_a_short_title():
    step, = translate_step("Hack zugeben und 8 Min. / 120 °C / Stufe 1 mit Linkslauf anbraten, "
                           "bis es krümelig und nicht mehr rosa ist.", [])
    assert step.setting.clockwise is False
    assert step.title == "Mit Linkslauf anbraten"


def test_title_without_trailing_colon():
    step, = translate_step("Öl dazu: 3 Min. / 120 °C / Stufe 1.", [])
    assert step.title == "Öl dazu"
