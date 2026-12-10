"""«Enlaces de reserva» hacia la web del hotel (HR-474, kamra_uy/pure/enlace.py): dónde está la página de reserva de la
web en cada idioma y qué cupones se pueden poner en un enlace hoy."""

import json
from datetime import date
from pathlib import Path

import pytest

from kamra_uy.pure.enlace import RUTAS, paginas, vigentes

RAIZ = Path(__file__).resolve().parents[4]
HOY = date(2026, 12, 10)
VALE = {"voucher_code": "VERANO10", "discount_type": "Percent", "value": 10, "disabled": 0, "valid_from": None,
        "valid_to": None, "min_nights": 1, "max_uses": 0, "times_used": 0}


def test_paginas_desde_el_primer_origen() -> None:
    web = "https://hotelrooseveltpunta.com"
    assert paginas([web, "https://otra.example.com"]) == {
        "es": f"{web}/reservar", "pt": f"{web}/pt/reservar", "en": f"{web}/en/book"}
    assert paginas(["https://web-dev.example.com:8443/"])["es"] == "https://web-dev.example.com:8443/reservar"


@pytest.mark.parametrize("origenes", [
    None, [], ["http://x.com"], ["https://x.com/a"], ["https://x.com?a=1"], ["https://x.com#a"],
    ["https://usuario:clave@example.com"], [3], "https://x.com",
])
def test_paginas_sin_una_direccion_valida(origenes) -> None:
    assert paginas(origenes) is None


def test_vigentes_solo_los_que_se_pueden_ofrecer_hoy() -> None:
    vales = [
        {**VALE, "voucher_code": "ZETA", "max_uses": 0},  # sin límite de usos: dentro
        {**VALE, "voucher_code": "APAGADO", "disabled": 1},
        {**VALE, "voucher_code": "VIEJO", "valid_to": "2026-12-09"},
        {**VALE, "voucher_code": "GASTADO", "max_uses": 1, "times_used": 1},
        {**VALE, "voucher_code": "MANANA", "discount_type": "Amount", "value": "25.5", "valid_from": date(2026, 12, 11),
         "valid_to": "2027-03-31 00:00:00", "min_nights": 3, "max_uses": 5, "times_used": 2},
        {**VALE, "voucher_code": "HOY", "valid_to": "2026-12-10", "min_nights": None},
    ]
    assert vigentes(vales, HOY) == [
        {"code": "HOY", "discount_type": "Percent", "value": 10.0, "valid_from": None, "valid_to": "2026-12-10",
         "min_nights": 1, "max_uses": 0, "times_used": 0},
        {"code": "MANANA", "discount_type": "Amount", "value": 25.5, "valid_from": "2026-12-11",
         "valid_to": "2027-03-31", "min_nights": 3, "max_uses": 5, "times_used": 2},
        {"code": "ZETA", "discount_type": "Percent", "value": 10.0, "valid_from": None, "valid_to": None,
         "min_nights": 1, "max_uses": 0, "times_used": 0},
    ]
    assert vigentes([], HOY) == []


def test_rutas_son_las_de_la_web() -> None:
    for idioma, ruta in RUTAS.items():
        texto = (RAIZ / "web" / "content" / idioma / "reservar.md").read_text(encoding="utf-8")
        cabecera = texto.split("---", 2)[1]
        assert json.loads(cabecera)["ruta"] == ruta
