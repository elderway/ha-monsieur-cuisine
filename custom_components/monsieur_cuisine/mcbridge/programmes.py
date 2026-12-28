"""The Smart's own programmes: names, limits and how a recipe text states them.

Limits and mode names come from the manufacturer's recipe editor for the MC Smart (its public
script, read on 28 December 2026). The stored names are the ones the public catalogue returns,
for example ``food_processor`` and ``kneading_solid_dough``.

A recipe text states a programme as one chain, in German or English:

    Programm Dampfgaren / 18 Min.
    Programm Slow Cooking / 90 °C / 4 Std.
    Programm Eier kochen / Größe M / hart
    Programme Food Processor / 30 sec
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .models import MachineSetting


@dataclass(frozen=True)
class Programme:
    mode: str
    german: str
    english: str
    seconds: tuple[int, int]
    temperatures: tuple[int, ...] = ()
    aliases: tuple[str, ...] = ()


_LOW = (37, *range(40, 131, 5))

PROGRAMMES = {p.mode: p for p in (
    Programme("steaming", "Dampfgaren", "Steaming", (1, 3600), aliases=("Steam",)),
    Programme("roasting", "Anbraten", "Roast", (1, 840), _LOW, ("Roasting",)),
    Programme("kneading_solid_dough", "Fester Teig", "Solid dough", (45, 240)),
    Programme("kneading_soft_dough", "Weicher Teig", "Soft dough", (45, 240)),
    Programme("kneading_liquid_dough", "Flüssiger Teig", "Liquid dough", (45, 360)),
    Programme("rice_cooking", "Reis kochen", "Rice cooking", (1200, 2400), aliases=("Rice",)),
    Programme("cooking_eggs", "Eier kochen", "Cooking eggs", (0, 0), aliases=("Eggs",)),
    Programme("food_processor", "Food Processor", "Food Processor", (1, 300)),
    Programme("puree", "Pürieren", "Puree", (30, 120)),
    Programme("smoothie", "Smoothie", "Smoothie", (30, 120)),
    Programme("turbo", "Turbo", "Turbo", (1, 20)),
    Programme("fermentation", "Fermentieren", "Fermentation", (1800, 43200), tuple(t for t in _LOW if t <= 65)),
    Programme("sous_vide", "Sous-vide", "Sous-vide", (900, 43200), tuple(range(40, 86)), ("Sous vide",)),
    Programme("slow_cooking", "Slow Cooking", "Slow cooking", (900, 28800), tuple(t for t in _LOW if t <= 95)),
)}

SIZES = {"small": ("Größe S", "size S"), "medium": ("Größe M", "size M"), "large": ("Größe L", "size L")}
TEXTURES = {"soft": ("weich", "soft"), "waxy_soft": ("wachsweich", "waxy"), "hard": ("hart", "hard")}

_NAMES = {name.lower(): p for p in PROGRAMMES.values() for name in (p.german, p.english, *p.aliases)}
_WORDS = {name.lower(): (field, key) for field, words in (("size", SIZES), ("texture", TEXTURES))
          for key, names in words.items() for name in names}


def _either(words) -> str:
    return "|".join(sorted(map(re.escape, words), key=len, reverse=True))


_UNIT = r"(Sekunden|Sek|Minuten|Min|Stunden|Std|seconds|sec|minutes|min|hours|h)\b\.?"
_DURATION = re.compile(rf"(\d+)\s*{_UNIT}", re.IGNORECASE)
_TIME = rf"\d+\s*{_UNIT}(?:\s+\d+\s*{_UNIT})*".replace("(Sek", "(?:Sek")
_VALUE = rf"(?:{_TIME}|\d+\s*°\s*C\b|(?:{_either(_WORDS)})\b)"
CHAIN = re.compile(rf"\bProgramm(?:e)?\s+(?P<name>{_either(_NAMES)})\b(?P<parts>(?:\s*/\s*{_VALUE})*)", re.IGNORECASE)


def find_programme(sentence: str) -> tuple[str, MachineSetting | None, str] | None:
    """The programme chain in a sentence: (chain, setting or None, reason why it cannot be used)."""
    match = CHAIN.search(sentence)
    if not match:
        return None
    chain, rest = match.group(), sentence[match.end():]
    if re.match(r"\s*/", rest):
        return chain, None, " ".join(rest.split())[:40]
    if not match["parts"]:
        return None  # only named, for example "das Programm Dampfgaren wählen"
    programme = _NAMES[match["name"].lower()]
    setting = MachineSetting(mode=programme.mode)
    for part in (" ".join(p.split()) for p in match["parts"].split("/")[1:]):
        if part.lower() in _WORDS:
            field, key = _WORDS[part.lower()]
            setattr(setting, field, key)
        elif "°" in part:
            setting.temperature = int(re.match(r"\d+", part).group())
        else:
            setting.time_s += sum(int(n) * (3600 if unit.lower().startswith(("st", "h")) else
                                            60 if unit.lower().startswith("m") else 1)
                                  for n, unit in _DURATION.findall(part))
    if programme.mode == "cooking_eggs":
        complete = setting.size and setting.texture and not setting.time_s and not setting.temperature
        return (chain, setting, "") if complete else (chain, None, "size, texture")
    low, high = programme.seconds
    if setting.size or setting.texture or not low <= setting.time_s <= high:
        return chain, None, f"{low}\N{EN DASH}{high} s"
    allowed = programme.temperatures or (0,)
    if setting.temperature not in allowed:
        return chain, None, f"{allowed[0]}\N{EN DASH}{allowed[-1]} °C"
    return chain, setting, ""


def chain_for(setting: MachineSetting, language: str = "de-DE") -> str | None:
    """The chain that find_programme() reads back into the same setting. None for unknown modes."""
    programme = PROGRAMMES.get(setting.mode)
    if programme is None:
        return None
    english = language.startswith("en")
    parts = [f"Programme {programme.english}" if english else f"Programm {programme.german}"]
    if setting.mode == "cooking_eggs":
        parts += [words[setting_value][english] for words, setting_value in
                  ((SIZES, setting.size), (TEXTURES, setting.texture)) if setting_value in words]
        return " / ".join(parts)
    if setting.temperature and programme.temperatures:
        parts.append(f"{setting.temperature} °C")
    hours, rest = divmod(setting.time_s, 3600)
    minutes, seconds = divmod(rest, 60)
    names = ("h", "min", "sec") if english else ("Std.", "Min.", "Sek.")
    parts.append(" ".join(f"{n} {unit}" for n, unit in zip((hours, minutes, seconds), names) if n))
    return " / ".join(parts)
