"""«Enlaces de reserva» de Kamra hacia la web del hotel (HR-474): lo que necesita el generador de la pantalla «Motor de
reservas → Enlaces» (vendor/kamra/frontend/src/components/HotelBookingLinks.tsx).

El enlace lleva a la página de reserva de la WEB del hotel (`/reservar`, `/pt/reservar`, `/en/book`), no a la /book de
Kamra, con el cupón en la consulta (`cupon`). La web lo aplica por el mismo camino que su casilla «Cupón de descuento»:
lo valida `kamra_uy.booking.voucher.check_voucher` y lo calculan `search_stay` y `book` de Kamra. Aquí solo se lee:
dónde está la web (site config `booking_return_origins`), qué cupones de la propiedad se pueden ofrecer hoy y, con las
fechas puestas, cuánto pagará el huésped que abra el enlace (`importe`, HR-529). Las reglas, sin frappe, en
`kamra_uy/pure/enlace.py`.
"""

from __future__ import annotations

import json

import frappe
from frappe.utils import cint, date_diff, getdate, nowdate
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


@frappe.whitelist(methods=["GET"])
@require_roles("Revenue Manager", "Hotel Admin")
def importe(property: str, check_in_date: str, check_out_date: str, adults: int = 2, room_type: str = "",
            voucher_code: str = "") -> dict:
	"""HR-529: lo que pagará al reservar quien abra un enlace con esos datos. No es otro cálculo: la búsqueda de la web
	(`kamra.public_api.search_stay`, el mismo plan que reserva: el primero) con el IVA que pone `book` según el documento
	(`residence.quote_for`) y su mismo reparto (`_payment_split`). Solo lee. Se llama a la función de Kamra por dentro, sin el
	presupuesto por IP de la pública (booking/stay_search.py): es recepción.

	{"rooms": [{"room_type", "room_type_name", "foreign": {"due", "pesos"}, "resident": {"due", "pesos"} | None}],
	 "reason": None | {"code": …, "n"?, "text"?} (por qué no hay ninguna), "voucher": None | {"reason": …} (por qué el cupón no
	cuenta)}. `resident` es None si paga lo mismo que el extranjero; `pesos`, None sin cotización del BCU. Con `room_type`,
	solo esa; sin él, todas las que se pueden reservar."""
	from kamra import public_api

	from kamra_uy.booking import residence
	from kamra_uy.pure.voucher import motivo

	assert_property_access(property)
	hoy, personas, noches = getdate(nowdate()), cint(adults), date_diff(check_out_date, check_in_date)
	fuera = enlace.fuera_de_la_web(getdate(check_in_date), hoy)
	if fuera:
		return {"rooms": [], "reason": fuera, "voucher": None}
	codigo = (voucher_code or "").strip().upper()
	filas = public_api.search_stay(property, check_in_date, check_out_date, adults=personas, children=0,
	                               voucher_code=codigo or None)
	tipos = {t.name: t for t in frappe.get_all("Room Type", filters={"property": property},
	                                           fields=["name", "room_type_name", "adults_capacity"])}
	if room_type:
		filas = [f for f in filas if f["room_type"] == room_type]
	prop = frappe.get_cached_doc("Property", property)
	cambio = _pesos_por_unidad(property, prop.currency)

	def paga(fila: dict, residente: bool) -> dict:
		q = residence.quote_for(fila["quote"], residente, {
			"property": property, "room_type": fila["room_type"], "check_in_date": check_in_date,
			"check_out_date": check_out_date})
		due = public_api._payment_split(prop, q["amount_after_tax"], q.get("stay_rules"), noches)["advance_due"]
		return {"due": due, "pesos": round(due * cambio) if cambio else None}

	rooms = []
	for fila in filas:
		if not (fila["available"] and fila["quote"]):
			continue
		extranjero, residente = paga(fila, False), paga(fila, True)
		rooms.append({"room_type": fila["room_type"], "room_type_name": tipos[fila["room_type"]].room_type_name,
		              "foreign": extranjero, "resident": residente if residente["due"] != extranjero["due"] else None})
	vale = frappe.db.get_value("Discount Voucher", {"property": property, "voucher_code": codigo}, FIELDS,
	                           as_dict=True) if codigo else None
	return {
		"rooms": rooms,
		"reason": None if rooms else enlace.sin_sitio(
			filas, {n: cint(t.adults_capacity) for n, t in tipos.items()}, personas, bool(room_type)),
		"voucher": motivo(dict(vale) if vale else None, hoy, noches) if codigo else None,
	}


def _pesos_por_unidad(property: str, moneda: str | None) -> float | None:
	"""La cotización con que core cobra la tarjeta en pesos (BCU, comprador, víspera hábil: D-HR-80), para el aproximado; None
	en una propiedad en pesos o sin cotización: el importe no espera por ella."""
	from kamra_uy.fiscal import fx

	if not moneda or moneda == fx.HOME:
		return None
	try:
		found = fx.fiscal_rate(property, moneda)
	except Exception:
		return None
	return float(found.rate) if found else None
