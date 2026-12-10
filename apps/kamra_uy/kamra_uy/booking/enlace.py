"""«Enlaces de reserva» de Kamra hacia la web del hotel (HR-474): lo que necesita el generador de la pantalla «Motor de
reservas → Enlaces» (vendor/kamra/frontend/src/components/HotelBookingLinks.tsx).

El enlace lleva a la página de reserva de la WEB del hotel (`/reservar`, `/pt/reservar`, `/en/book`), no a la /book de
Kamra, con el cupón en la consulta (`cupon`). La web lo aplica por el mismo camino que su casilla «Cupón de descuento»:
lo valida `kamra_uy.booking.voucher.check_voucher` y lo calculan `search_stay` y `book` de Kamra. Aquí solo se lee:
dónde está la web (site config `booking_return_origins`) y qué cupones de la propiedad se pueden ofrecer hoy. Las reglas,
sin frappe, en `kamra_uy/pure/enlace.py`.
"""

from __future__ import annotations

import json

import frappe
from frappe.utils import getdate, nowdate
from kamra.authz import assert_property_access, require_roles

from kamra_uy.pure import enlace

FIELDS = ["voucher_code", "discount_type", "value", "valid_from", "valid_to", "min_nights", "max_uses", "times_used",
          "disabled"]


def _origenes():
	"""`booking_return_origins` como lista: la site config puede traerla como lista o como texto (JSON o, como la lee
	Kamra en public_api._return_origins, separada por comas)."""
	conf = frappe.conf.get("booking_return_origins")
	if not isinstance(conf, str):
		return conf
	try:
		return json.loads(conf)
	except ValueError:
		return [o for o in conf.split(",") if o.strip()]


@frappe.whitelist(methods=["GET"])
@require_roles("Revenue Manager", "Hotel Admin")
def contexto(property: str) -> dict:
	"""«Enlaces de reserva» (HR-474): las páginas de reserva de la web por idioma y los cupones vigentes de la
	propiedad. {"paginas": {"es","pt","en"} | None, "cupones": [...]}"""
	assert_property_access(property)
	vales = frappe.get_all("Discount Voucher", filters={"property": property}, fields=FIELDS)
	return {
		"paginas": enlace.paginas(_origenes()),
		"cupones": enlace.vigentes(vales, getdate(nowdate())),
	}
