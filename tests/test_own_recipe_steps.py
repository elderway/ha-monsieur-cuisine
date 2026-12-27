"""Eigene Rezepte und Reinigungsprogramm (Hinweise aus Issue #12)."""
import json
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "custom_components" / "monsieur_cuisine"))

from mcbridge.status import DEVICE_MODE, decode_extra_info  # noqa: E402
from mcbridge.steps import schritt_info  # noqa: E402

EIGENES = {"id": 9, "servingSizes": [{"id": 1, "steps": [
    {"step": 1, "title": "Teig  kneten", "description": ""},
    {"step": 2, "title": "Backen", "description": "30 Minuten backen"}]}]}


def test_schritttitel_aus_title():
    assert schritt_info(EIGENES, 1, 1) == {
        "schritte_gesamt": 2, "text": "Teig kneten", "titel": "Teig kneten"}
    assert schritt_info(EIGENES, 1, 2)["text"] == "30 Minuten backen"


def test_reinigungsprogramm():
    assert DEVICE_MODE[7] == "reinigen"
    assert decode_extra_info(json.dumps({"cookMode": 122})).cook_mode == "reinigen"
