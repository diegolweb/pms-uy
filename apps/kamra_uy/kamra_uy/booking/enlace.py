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
import re
import secrets
from contextlib import contextmanager

import frappe
from frappe.rate_limiter import rate_limit
from frappe.utils import add_to_date, cint, date_diff, get_datetime, getdate, now_datetime, nowdate
from kamra.authz import assert_property_access, require_roles
from kamra.business_date import arrives_now, hotel_today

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
@require_roles("Front Desk", "Revenue Manager", "Hotel Admin")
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
@require_roles("Front Desk", "Revenue Manager", "Hotel Admin")
def importe(property: str, check_in_date: str, check_out_date: str, adults: int = 2, room_type: str = "",
            voucher_code: str = "", rooms: str = "", price: str = "", short_stay: int = 0) -> dict:
	"""HR-529: lo que pagará al reservar quien abra un enlace con esos datos. No es otro cálculo: la búsqueda de la web
	(`kamra.public_api.search_stay`, el mismo plan que reserva: el primero) con el IVA que pone `book` según el documento
	(`residence.quote_for`) y su mismo reparto (`_payment_split`). Solo lee. Se llama a la función de Kamra por dentro, sin el
	presupuesto por IP de la pública (booking/stay_search.py): es recepción.

	{"rooms": [{"room_type", "room_type_name", "foreign": {"due", "pesos"}, "resident": {"due", "pesos"} | None}],
	 "reason": None | {"code": …, "n"?, "text"?} (por qué no hay ninguna), "voucher": None | {"reason": …} (por qué el cupón no
	cuenta)}. `resident` es None si paga lo mismo que el extranjero; `pesos`, None sin cotización del BCU; `total`, lo que
	cuesta la estadía (`due` es lo que se paga al reservar). Con `room_type`, solo esa; sin él, todas las que se pueden
	reservar.

	HR-560, `rooms`: JSON con una lista de selecciones, cada una `[{room_type, guests}, …]` (una entrada por habitación, con
	el reparto de la web). Entonces da `{"selections": [{"key": "TIPO:n,…", "foreign", "resident", "error"}], "voucher"}`,
	una fila por selección y en su orden, con lo que cobra `book_rooms` (`cobro_varias`).

	HR-561, `price` (con UNA selección en `rooms`): lo que se cobraría con ese precio a medida (`reparto` y
	`cobro_noches`, lo mismo que guardará `fija_precio` y cobrará la reserva), en la misma fila; sin cupón.

	`short_stay` (82B): recepción marcó «Permitir de todas formas»: lo mismo, sin que frene el mínimo de noches."""
	assert_property_access(property)
	with menos_noches(short_stay):
		return _importe(property, check_in_date, check_out_date, adults, room_type, voucher_code, rooms, price)


def _importe(property: str, check_in_date: str, check_out_date: str, adults, room_type: str, voucher_code: str, rooms,
             price) -> dict:
	from kamra import public_api

	from kamra_uy.booking import residence
	from kamra_uy.pure.voucher import motivo

	hoy, personas, noches = getdate(nowdate()), cint(adults), date_diff(check_out_date, check_in_date)
	fuera = enlace.fuera_de_la_web(getdate(check_in_date), getdate(hotel_today(property)))
	if fuera:
		return {"rooms": [], "reason": fuera, "voucher": None}
	codigo = (voucher_code or "").strip().upper()
	if rooms and price:
		return _importe_a_medida(property, check_in_date, check_out_date, rooms, price)
	if rooms:
		return _importe_varias(property, check_in_date, check_out_date, rooms, codigo, hoy, noches)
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
		return {"due": due, "total": public_api._money(property, q["amount_after_tax"]),
		        "pesos": round(due * cambio) if cambio else None}

	rooms = []
	for fila in filas:
		if not (fila["available"] and fila["quote"]):
			continue
		extranjero, residente = paga(fila, False), paga(fila, True)
		rooms.append({"room_type": fila["room_type"], "room_type_name": tipos[fila["room_type"]].room_type_name,
		              "foreign": extranjero, "resident": residente if residente["due"] != extranjero["due"] else None})
	vale = frappe.db.get_value("Discount Voucher", {"property": property, "voucher_code": codigo}, FIELDS,
	                           as_dict=True) if codigo else None
	if not rooms:
		_nota_minimos(property, check_in_date, check_out_date, filas)
	return {
		"rooms": rooms,
		"reason": None if rooms else enlace.sin_sitio(
			filas, {n: cint(t.adults_capacity) for n, t in tipos.items()}, personas, bool(room_type)),
		"voucher": motivo(dict(vale) if vale else None, hoy, noches) if codigo else None,
	}


def _nota_minimos(property: str, check_in_date: str, check_out_date: str, filas: list[dict]) -> None:
	"""El mínimo de una «Restricción de tarifa» llega de `search_stay` solo como frase: cuando es lo único que frena un tipo,
	su `minimum_nights`, para que la pantalla lo diga como el de una temporada y no como una fecha cerrada (82B)."""
	from kamra.pricing import stay_minimum, stay_restriction_error

	for f in filas:
		donde = (property, f["room_type"], None, check_in_date, check_out_date)
		if f.get("rooms_left") and f.get("reason") and f["reason"] == stay_restriction_error(*donde) \
				and not stay_restriction_error(*donde, True):
			f["minimum_nights"] = stay_minimum(*donde)


MAX_SELECCIONES = 20  # el generador pide las 6 a la vista (COMBOS_A_LA_VISTA de la web) o una


def _selecciones(property: str, rooms) -> list[list[tuple[str, int]]]:
	"""`rooms` de `importe`: [[{room_type, guests}, …], …] (JSON o lista), hasta MAX_SELECCIONES, cada una como `lineas`."""
	if isinstance(rooms, str):
		try:
			rooms = json.loads(rooms or "[]")
		except ValueError:
			rooms = None
	if not isinstance(rooms, list) or not rooms or len(rooms) > MAX_SELECCIONES:
		frappe.throw(frappe._("This booking link is not valid."))
	return [lineas(property, sel) for sel in rooms]


def lineas(property: str, seleccion) -> list[tuple[str, int]]:
	"""Una selección `[{room_type, guests}, …]` como [(room_type, guests)]: una habitación o varias, de los tipos a la venta,
	cada una con 1 persona o más y no más de las que caben, hasta las personas que admite la web (como `book_rooms`)."""
	from kamra import public_api

	if not isinstance(seleccion, list) or not seleccion or not all(isinstance(r, dict) for r in seleccion):
		frappe.throw(frappe._("This booking link is not valid."))
	if len(seleccion) > 1:
		return public_api._web_rooms(property, seleccion)
	en_venta = set(frappe.get_all("Room Type", filters=public_api._room_type_filters(property), pluck="name"))
	((tipo, personas),) = [(r.get("room_type"), cint(r.get("guests"))) for r in seleccion]
	if tipo not in en_venta or personas < 1:
		frappe.throw(frappe._("This booking link is not valid."))
	public_api._web_party(personas)
	if personas > public_api._sleeps(frappe.get_cached_doc("Room Type", tipo)):
		frappe.throw(public_api.TOO_MANY_GUESTS)
	return [(tipo, personas)]


def clave(lineas_: list[tuple[str, int]]) -> str:
	"""«TIPO:n,TIPO:n»: cuántas de cada tipo, en el orden en que salen (el `habitaciones` de la web)."""
	cuantas: dict[str, int] = {}
	for tipo, _personas in lineas_:
		cuantas[tipo] = cuantas.get(tipo, 0) + 1
	return ",".join(f"{tipo}:{n}" for tipo, n in cuantas.items())


def cobro_varias(property: str, lineas_: list[tuple[str, int]], check_in_date: str, check_out_date: str,
                 codigo: str | None) -> dict:
	"""Lo que cobra `residence.book_rooms` por esas habitaciones, con documento extranjero y con uruguayo: el precio de Kamra
	(`public_api._price_rooms`, el mismo cálculo que usa `book_rooms`), cada habitación con el IVA de lo declarado
	(`residence.quote_for`: lo que pone `residence.apply` al guardarla) y lo que se paga al reservar, de cada una como lo
	pide book_rooms sobre lo guardado (`_advance_terms`), sumado. {"precio": el de Kamra, "foreign": {"due", "total"},
	"resident": {"due", "total"}}. Solo lee."""
	from kamra import public_api

	from kamra_uy.booking import residence

	precio = public_api._price_rooms(property, lineas_, check_in_date, check_out_date, None, codigo or None)
	prop = frappe.get_cached_doc("Property", property)
	noches = date_diff(check_out_date, check_in_date)

	def paga(residente: bool) -> dict:
		due = total = 0.0
		for (tipo, _personas), q in zip(lineas_, precio["rooms"], strict=True):
			q = residence.quote_for(q, residente, {
				"property": property, "room_type": tipo, "check_in_date": check_in_date, "check_out_date": check_out_date})
			importe_ = public_api._money(property, q["amount_after_tax"])
			total += importe_
			due += public_api._advance_terms(prop, importe_, q.get("stay_rules") or {}, noches)[0]
		return {"due": round(due, 2), "total": round(total, 2)}

	return {"precio": precio, "foreign": paga(False), "resident": paga(True)}


def _importe_varias(property: str, check_in_date: str, check_out_date: str, rooms, codigo: str, hoy, noches: int) -> dict:
	"""`importe` con `rooms` (HR-560): una fila por selección. Un cupón que no se puede usar no cuenta, como en la búsqueda
	de la web (`_usable_voucher`), y `voucher` dice por qué; una selección que Kamra no vende (una noche cerrada, una regla
	de la temporada) lleva su motivo en `error`."""
	from kamra import public_api

	from kamra_uy.pure.voucher import motivo

	selecciones = _selecciones(property, rooms)
	cambio = _pesos_por_unidad(property, frappe.get_cached_value("Property", property, "currency"))
	vale = public_api._usable_voucher(property, codigo, noches) if codigo else None

	def con_pesos(a: dict) -> dict:
		return {**a, "pesos": round(a["due"] * cambio) if cambio else None}

	filas = []
	for sel in selecciones:
		fila = {"key": clave(sel), "foreign": None, "resident": None, "error": None}
		try:
			cobro = cobro_varias(property, sel, check_in_date, check_out_date, vale)
		except frappe.ValidationError as e:
			frappe.clear_last_message()
			fila["error"] = str(e) or frappe._("These dates are closed to new bookings.")
		else:
			fila["foreign"] = con_pesos(cobro["foreign"])
			if cobro["resident"] != cobro["foreign"]:
				fila["resident"] = con_pesos(cobro["resident"])
		filas.append(fila)
	datos = frappe.db.get_value("Discount Voucher", {"property": property, "voucher_code": codigo}, FIELDS,
	                            as_dict=True) if codigo else None
	return {"selections": filas, "voucher": motivo(dict(datos) if datos else None, hoy, noches) if codigo else None}


def _importe_a_medida(property: str, check_in_date: str, check_out_date: str, rooms, price) -> dict:
	"""`importe` con `rooms` (una selección) y `price` (HR-561): esa fila con el precio a medida."""
	(sel,) = _selecciones(property, rooms)[:1] or [None]
	cambio = _pesos_por_unidad(property, frappe.get_cached_value("Property", property, "currency"))
	fila = {"key": clave(sel), "foreign": None, "resident": None, "error": None}
	try:
		repartido = reparto(property, sel, check_in_date, check_out_date, price)
		cobro = cobro_noches(property, sel, check_in_date, check_out_date, repartido["noches"])
	except frappe.ValidationError as e:
		frappe.clear_last_message()
		fila["error"] = str(e)
	else:
		con_pesos = lambda a: {**a, "pesos": round(a["due"] * cambio) if cambio else None}  # noqa: E731
		fila["foreign"] = con_pesos(cobro["foreign"])
		if cobro["resident"] != cobro["foreign"]:
			fila["resident"] = con_pesos(cobro["resident"])
	return {"selections": [fila], "voucher": None}


@frappe.whitelist(methods=["GET"])
@require_roles("Front Desk", "Revenue Manager", "Hotel Admin")
def habitaciones(property: str, check_in_date: str, check_out_date: str, adults: int = 2, voucher_code: str = "",
                 short_stay: int = 0) -> dict:
	"""HR-560: lo que da la búsqueda de varias habitaciones de la web (`kamra.public_api.search_rooms`) para esas fechas y
	personas, para que el generador arme las mismas combinaciones que la web (las funciones de web/src/booking/reglas.ts).
	Se llama a la función de Kamra por dentro, sin el presupuesto por IP de la pública: es recepción. Solo lee. Una llegada
	que la web no busca (pasada o a más de dos años), sin tipos.

	82B: `minimum_nights`, el menor mínimo de noches que esas fechas no cumplen (None si ninguno las frena), y `short_types`,
	los tipos que solo se venden permitiendo menos noches: no dependen de `short_stay`, con el que las habitaciones salen
	como si el mínimo no frenara."""
	from kamra import public_api

	assert_property_access(property)
	if enlace.fuera_de_la_web(getdate(check_in_date), getdate(hotel_today(property))):
		return {"types": [], "minimum_nights": None, "short_types": []}
	with menos_noches(short_stay):
		datos = public_api.search_rooms(property, check_in_date, check_out_date, guests=cint(adults),
		                                voucher_code=(voucher_code or "").strip().upper())
	return {**datos, **_minimos(property, check_in_date, check_out_date, [t["room_type"] for t in datos["types"]])}


def _minimos(property: str, check_in_date: str, check_out_date: str, tipos: list[str]) -> dict:
	from kamra.pricing import is_short_stay, stay_minimum

	if arrives_now(property, check_in_date):  # de madrugada, para entrar ahora: el mínimo no frena y no hay nada que permitir (90A)
		return {"minimum_nights": None, "short_types": []}
	donde = (None, check_in_date, check_out_date)
	noches = date_diff(check_out_date, check_in_date)
	piden = [m for m in (stay_minimum(property, t, *donde) for t in tipos) if m > noches]
	return {"minimum_nights": min(piden) if piden else None,
	        "short_types": [t for t in tipos if is_short_stay(property, t, *donde)] if piden else []}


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


# ---- HR-561: el precio a medida del enlace ------------------------------------------------------------------------------
# Recepción escribe en el generador otro precio para una opción (un tipo o una combinación): `fija_precio` lo guarda en
# una «UY Booking Link Price» con un token aleatorio y el enlace es `/reservar?precio=<token>`; el precio nunca viaja en la
# URL. La web lo lee con `precio` y reserva con él (`residence.book` / `book_rooms` con `precio`), y la garantía es del
# servidor (`con_precio`): la misma propiedad, fechas, personas y habitaciones, ningún cupón, y las reservas vivas del enlace
# por debajo de `max_uses` (C1: una; una cancelada o caída por no pagar no cuenta). Los precios por noche llegan a Kamra por
# frappe.flags (public_api.AGREED_NIGHT_PRICES), nunca por un parámetro público; Kamra los guarda como noches puestas a mano.
# C2 (D-HR-173): son el precio sin el IVA del residente, como el habitual: el residente suma su IVA encima.

# 82B: «Permitir de todas formas». El enlace por menos noches que el mínimo es una oferta más, con dos campos: `short_stay` y
# `expires_at` (HORAS_CORTA desde que se crea, o el final del día de llegada si es antes; lo que cuenta es el momento de
# reservar). El permiso viaja igual que el precio, por frappe.flags (public_api.AGREED_SHORT_STAY), que solo pone
# `menos_noches` alrededor de su llamada. Las ofertas sin `expires_at` no caducan.

OFERTA = "UY Booking Link Price"
CAMPO = "uy_link_price"
BANDERA = "kamra_uy_link_price"
MODULE = "Kamra UY"
USOS = 1  # C1 del fundador (D-HR-173): una reserva por enlace
HORAS_CORTA = 24  # D-HR-122
_TOKEN = re.compile(r"[A-Za-z0-9_-]{16,64}")

CAMPOS_RESERVA = {
	"Reservation": [
		{"fieldname": CAMPO, "label": "Precio del enlace de reserva", "fieldtype": "Link", "options": OFERTA,
		 "read_only": 1, "no_copy": 1, "print_hide": 1, "search_index": 1, "insert_after": "uy_declared_residence",
		 "module": MODULE,
		 "description": "La reserva se hizo con el precio a medida de un «Enlace de reserva» (HR-561)."},
	],
}

# Al huésped (de tú), en el idioma de la página; aprobados por el hub (KICKOFF-66 §6 y RESPUESTAS-66).
RECHAZO = {
	"invalido": {"es": "Este enlace no es válido. Pide uno nuevo al hotel.",
	             "pt": "Este link não é válido. Peça um novo ao hotel.",
	             "en": "This link is not valid. Ask the hotel for a new one."},
	"otra": {"es": "Este precio es para otras fechas, personas o habitaciones. Vuelve a abrir el enlace del hotel.",
	         "pt": "Este preço é para outras datas, pessoas ou quartos. Abra de novo o link do hotel.",
	         "en": "This price is for other dates, guests or rooms. Open the hotel's link again."},
	"cupon": {"es": "Este precio ya es especial: no admite cupón.",
	          "pt": "Este preço já é especial: não aceita cupom.",
	          "en": "This price is already special: it doesn't take a discount code."},
	"vencido": {"es": "Este enlace venció. Pide uno nuevo al hotel.",
	            "pt": "Este link venceu. Peça um novo ao hotel.",
	            "en": "This link has expired. Ask the hotel for a new one."},
	"usado": {"es": "Este enlace ya se usó para una reserva. Si necesitas otra, escríbenos.",
	          "pt": "Este link já foi usado para uma reserva. Se precisar de outra, fale com a gente.",
	          "en": "This link has already been used for a booking. If you need another one, write to us."},
}


class LinkPriceRefused(frappe.ValidationError):
	"""Una reserva con el precio de un enlace que no es el de ese enlace (u otro cupón, o ya usado): nada se reserva."""


def ensure_fields() -> None:
	"""El campo de la Reservation que la enlaza con su precio a medida (after_install, after_migrate). Idempotente."""
	from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

	create_custom_fields(CAMPOS_RESERVA, update=True)


@contextmanager
def menos_noches(si):
	"""82B: lo de dentro se calcula y se reserva sin que frene el mínimo de noches (y solo él), si `si`. Al salir, también con
	un error, la marca queda como estaba."""
	from kamra import public_api

	marca = public_api.AGREED_SHORT_STAY
	antes = frappe.flags.get(marca)
	frappe.flags[marca] = bool(cint(si))
	try:
		yield
	finally:
		if antes is None:
			frappe.flags.pop(marca, None)
		else:
			frappe.flags[marca] = antes


def _vence(property: str, check_in_date):
	"""Hasta cuándo se puede reservar con un enlace corto creado ahora, al segundo. Con la noche en curso, de madrugada (90A):
	hasta que el hotel la cierra."""
	if arrives_now(property, check_in_date):
		from kamra.folio import audit_due_at

		return audit_due_at(property, nowdate())
	return min(add_to_date(now_datetime(), hours=HORAS_CORTA).replace(microsecond=0),
	           get_datetime(f"{getdate(check_in_date)} 23:59:59"))


def _vencido(oferta) -> bool:
	return bool(oferta.expires_at) and get_datetime(oferta.expires_at) <= now_datetime()


def _rechaza(motivo: str, property: str) -> None:
	from kamra_uy.booking import residence

	textos = RECHAZO[motivo]
	frappe.throw(textos.get(residence._language(property), textos["es"]), exc=LinkPriceRefused)


def usos(oferta: str, sin: tuple = (), bloquea: bool = False) -> int:
	"""Las reservas vivas hechas con el enlace: un grupo de varias habitaciones cuenta una; ni las canceladas (también las
	que vencieron sin pagar) ni las de `sin` (nombres de reserva o de grupo: la que se está guardando, la que el huésped
	reemplaza o la que repite con su misma clave). `bloquea` (al reservar, con la oferta ya bloqueada): las cuenta con
	una lectura bloqueante (FOR UPDATE, por el índice de `uy_link_price`), que lee lo último guardado y no la foto de la
	transacción: la reserva que otra pestaña guardó mientras esta esperaba el cerrojo de la oferta cuenta (HR-561,
	revisión del 66), sea cual sea el aislamiento de la base."""
	if bloquea:
		filas = frappe.db.sql(f"select name, group_booking from `tabReservation` where `{CAMPO}` = %s"
		                      " and status != 'Cancelled' for update", oferta, as_dict=True)
	else:
		filas = frappe.get_all("Reservation", filters={CAMPO: oferta, "status": ["!=", "Cancelled"]},
		                       fields=["name", "group_booking"])
	return len({f.group_booking or f.name for f in filas if (f.group_booking or f.name) not in sin and f.name not in sin})


def _agotado(oferta, sin: tuple = (), bloquea: bool = False) -> bool:
	return cint(oferta.max_uses) > 0 and usos(oferta.name, sin, bloquea) >= cint(oferta.max_uses)


def _propias(property: str, oferta: str, idempotency_key: str, replaces: str) -> tuple:
	"""Las reservas del propio huésped que no gastan otro uso: la de su misma clave (un reintento: Kamra devuelve esa) y
	la suya sin pagar que esta reemplaza (`replaces`, Kamra la suelta al reservar)."""
	from kamra import public_api
	from kamra.reservation_state import find_by_idempotency

	suyas = []
	repetida = find_by_idempotency(property, (idempotency_key or "").strip()) if idempotency_key else None
	if repetida:
		suyas.append(repetida)
	cedida = public_api._unpaid_hold(replaces, property) if replaces else None
	if cedida:
		suyas.append(cedida.name)
	filas = frappe.get_all("Reservation", filters={"name": ["in", suyas], CAMPO: oferta},
	                       fields=["name", "group_booking"]) if suyas else []
	return tuple({x for f in filas for x in (f.name, f.group_booking) if x})


def _habitaciones(oferta) -> list[dict]:
	return json.loads(oferta.rooms) if isinstance(oferta.rooms, str) else list(oferta.rooms or [])


def _noches_de(oferta) -> list[tuple[str, int, list[dict]]]:
	"""Cada habitación de la oferta: (room_type, guests, [{date, price}]): su precio entre sus noches por igual."""
	dias = _dias(oferta.check_in_date, oferta.check_out_date)
	return [(r["room_type"], cint(r["guests"]), enlace.por_noches(enlace.centimos(r["price"]), dias))
	        for r in _habitaciones(oferta)]


def _seleccion(lineas_: list[tuple[str, int]]) -> dict:
	"""Lo que la web pone en la URL (seleccionEnLaUrl): `tipo` con una habitación, `habitaciones` con varias."""
	return {"tipo": lineas_[0][0]} if len(lineas_) == 1 else {"habitaciones": clave(lineas_)}


def _libres(property: str, oferta) -> bool:
	"""Las habitaciones de la oferta, todas libres para sus fechas ahora (lo que la web ve: search_rooms)."""
	from collections import Counter

	from kamra import public_api

	try:
		tipos = {t["room_type"]: t for t in public_api.search_rooms(
			property, str(oferta.check_in_date), str(oferta.check_out_date), cint(oferta.guests))["types"]}
	except frappe.ValidationError:
		frappe.clear_last_message()
		return False
	lineas_ = [(r["room_type"], cint(r["guests"])) for r in _habitaciones(oferta)]
	for tipo, cuantas in Counter(t for t, _g in lineas_).items():
		if cint((tipos.get(tipo) or {}).get("free")) < cuantas:
			return False
	return all(str(g) in ((tipos.get(t) or {}).get("by_guests") or {}) for t, g in lineas_)


def _dias(check_in_date: str, check_out_date: str) -> list:
	from datetime import timedelta

	llegada = getdate(check_in_date)
	return [llegada + timedelta(days=i) for i in range(date_diff(check_out_date, check_in_date))]


def reparto(property: str, lineas_: list[tuple[str, int]], check_in_date: str, check_out_date: str, total) -> dict:
	"""El precio a medida `total` de esas habitaciones: el habitual de cada una (`public_api._price_rooms`, el de
	book_rooms), `total` repartido en proporción a él (la última, el redondeo) y cada parte entre sus noches por igual.
	{"habitual": el de Kamra, "partes": [Decimal], "noches": [[{date, price}]]}. Rechaza un total que no es un precio (más
	de 0, 2 decimales como mucho) o que no llega a un céntimo por noche."""
	from kamra import public_api

	precio_ = enlace.centimos(total)
	if precio_ is None:
		frappe.throw(frappe._("Write a price above zero, with two decimals at most."))
	habitual = public_api._price_rooms(property, lineas_, check_in_date, check_out_date)
	partes = enlace.reparte(precio_, [public_api._money(property, q["amount_after_tax"]) for q in habitual["rooms"]])
	dias = _dias(check_in_date, check_out_date)
	if any(p < enlace.CENTIMO * len(dias) for p in partes):
		frappe.throw(frappe._("Write a price above zero, with two decimals at most."))
	return {"habitual": habitual, "partes": partes, "noches": [enlace.por_noches(p, dias) for p in partes]}


def cobro_noches(property: str, lineas_: list[tuple[str, int]], check_in_date: str, check_out_date: str,
                 noches: list[list[dict]]) -> dict:
	"""Lo que cobra la reserva con esos precios por noche (los de un enlace con precio a medida): el de Kamra con ellos
	(`_price_rooms`), con el IVA de lo declarado (C2: el residente lo suma) y la parte que se paga al reservar, como
	`cobro_varias`. {"foreign": {"due", "total"}, "resident": {"due", "total"}}."""
	from kamra import public_api

	from kamra_uy.booking import residence

	precio_ = public_api._price_rooms(property, lineas_, check_in_date, check_out_date, night_prices=noches)
	prop = frappe.get_cached_doc("Property", property)
	n = date_diff(check_out_date, check_in_date)

	def paga(residente: bool) -> dict:
		total = due = 0.0
		for (tipo, _g), q in zip(lineas_, precio_["rooms"], strict=True):
			q = residence.quote_for(q, residente, {"property": property, "room_type": tipo, "check_in_date": check_in_date,
			                                      "check_out_date": check_out_date})
			importe_ = public_api._money(property, q["amount_after_tax"])
			total += importe_
			due += public_api._advance_terms(prop, importe_, q.get("stay_rules") or {}, n)[0]
		return {"due": round(due, 2), "total": round(total, 2)}

	return {"foreign": paga(False), "resident": paga(True)}


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Revenue Manager", "Hotel Admin")
def fija_precio(property: str, check_in_date: str, check_out_date: str, adults: int, rooms: str, total,
                source_tag: str = "", short_stay: int = 0) -> dict:
	"""HR-561: el enlace con un precio a medida. `rooms`, la opción elegida en el generador, `[{room_type, guests}, …]`
	(una habitación o varias, con el reparto de la web); `total`, lo que pagará el huésped con documento extranjero por toda
	la estadía (más de 0, 2 decimales como mucho; el residente suma su IVA, C2). El habitual se vuelve a calcular aquí
	(`public_api._price_rooms`, el de book_rooms); el total se reparte entre las habitaciones en proporción a su habitual
	(la última, el redondeo) y se guarda. Mientras nada cambie (y el enlace no se haya usado), el mismo usuario recibe el
	mismo token. {"token", "url", "expires_at"}: la reserva de la web con `precio` (y `src`), o None sin la dirección de la
	web; `expires_at`, «AAAA-MM-DD HH:MM:SS» en la hora del sitio, o None si no caduca.

	`short_stay` (82B, «Permitir de todas formas»): el enlace puede ser por menos noches que el mínimo. Si lo es, caduca
	(`_vence`) y es siempre uno nuevo, con sus horas enteras. Un agente de IA no puede.

	Quién (87A): quien puede poner el precio de una reserva (`_can_price_booking`), recepción incluida; un agente de IA
	que actúa por recepción, no."""
	from kamra.api import _require_booking_price_right, agent_channel

	assert_property_access(property)
	_require_booking_price_right()
	if cint(short_stay) and agent_channel():
		frappe.throw("Un agente no puede crear enlaces por menos noches que el mínimo.", frappe.PermissionError)
	with menos_noches(short_stay):
		return _fija_precio(property, check_in_date, check_out_date, adults, rooms, total, source_tag, cint(short_stay))


def _fija_precio(property: str, check_in_date: str, check_out_date: str, adults, rooms, total, source_tag: str,
                 permitida: int) -> dict:
	from urllib.parse import urlencode

	from kamra.pricing import is_short_stay

	personas = cint(adults)
	lineas_ = lineas(property, frappe.parse_json(rooms) if isinstance(rooms, str) else rooms)
	if sum(g for _t, g in lineas_) != personas or enlace.fuera_de_la_web(getdate(check_in_date), getdate(hotel_today(property))):
		frappe.throw(frappe._("This booking link is not valid."))
	repartido = reparto(property, lineas_, check_in_date, check_out_date, total)
	precio, habitual, partes = enlace.centimos(total), repartido["habitual"], repartido["partes"]
	oferta = frappe._dict(property=property, check_in_date=check_in_date, check_out_date=check_out_date, guests=personas,
	                      rooms=[{"room_type": t, "guests": g} for t, g in lineas_])
	if not _libres(property, oferta):
		frappe.throw(frappe._("These rooms are no longer free for those dates."))
	habitaciones = json.dumps([{"room_type": t, "guests": g, "price": float(p)}
	                           for (t, g), p in zip(lineas_, partes, strict=True)], separators=(",", ":"))
	# la etiqueta como la limpia el generador (hotelBookingLink.ts, limpiaSrc) y la web (delEnlace)
	etiqueta = re.sub(r"[^A-Za-z0-9_.-]+", "-", (source_tag or "").strip()).strip("-")[:60]
	corta = bool(permitida) and any(
		is_short_stay(property, t, None, check_in_date, check_out_date) for t in {t for t, _g in lineas_})
	vence = _vence(property, check_in_date) if corta else None
	datos = {"property": property, "check_in_date": str(getdate(check_in_date)), "check_out_date": str(getdate(check_out_date)),
	         "guests": personas, "rooms": habitaciones, "total": float(precio), "source_tag": etiqueta,
	         "short_stay": int(corta)}
	token = None
	iguales = [] if corta else frappe.get_all(OFERTA, filters={
		**{k: v for k, v in datos.items() if k != "rooms"}, "owner": frappe.session.user}, fields=["name", "token", "rooms"])
	for ya in iguales:
		if json.dumps(json.loads(ya.rooms), separators=(",", ":")) == habitaciones and not frappe.db.exists(
				"Reservation", {CAMPO: ya.name}):
			token = ya.token
			break
	if not token:
		token = secrets.token_urlsafe(16)
		frappe.get_doc({"doctype": OFERTA, **datos, "usual_total": habitual["list_total"], "max_uses": USOS, "expires_at": vence,
		                "currency": frappe.get_cached_value("Property", property, "currency"), "token": token}).insert(
			ignore_permissions=True)
	paginas = enlace.paginas(_origenes())
	consulta = urlencode({"precio": token, **({"src": etiqueta} if etiqueta else {})})
	return {"token": token, "url": f"{paginas['es']}?{consulta}" if paginas else None,
	        "expires_at": str(vence) if vence else None}


@frappe.whitelist(allow_guest=True, methods=["GET"])
@rate_limit(limit=60, seconds=3600)
def precio(token: str = "") -> dict:
	"""HR-561, para la web (pública, en web/src/booking/rutas-kamra.json): el precio a medida de un enlace. {"state":
	"ok" | "used" | "past" | "invalid" | "full", "llegada", "salida", "huespedes", "seleccion": {"tipo"} | {"habitaciones"},
	"rooms": [{room_type, guests}], "total", "resident_total" (None si es el mismo), "due" (lo que se paga al reservar),
	"currency"}; con "invalid", nada más. Nada de quién lo hizo ni del precio habitual. Uno vencido (82B) es "invalid": es
	el estado que la web publicada sabe decir («Este enlace no es válido. Pide uno nuevo al hotel.»)."""
	nombre = frappe.db.get_value(OFERTA, {"token": token}, "name") if _TOKEN.fullmatch(token or "") else None
	if not nombre:
		return {"state": "invalid"}
	oferta = frappe.db.get_value(OFERTA, nombre, ["name", "property", "check_in_date", "check_out_date", "guests", "rooms",
	                                               "total", "currency", "max_uses", "short_stay", "expires_at"], as_dict=True)
	with menos_noches(oferta.short_stay):
		return _precio(oferta)


def _precio(oferta) -> dict:
	property, llegada, salida = oferta.property, str(oferta.check_in_date), str(oferta.check_out_date)
	cuartos = _noches_de(oferta)
	lineas_ = [(t, g) for t, g, _n in cuartos]
	if getdate(llegada) < getdate(hotel_today(property)):
		state = "past"
	elif _agotado(oferta):
		state = "used"
	elif _vencido(oferta):
		return {"state": "invalid"}
	else:
		state = "ok" if _libres(property, oferta) else "full"
	salida_ = {"state": state, "llegada": llegada, "salida": salida, "huespedes": cint(oferta.guests),
	           "seleccion": _seleccion(lineas_), "rooms": [{"room_type": t, "guests": g} for t, g in lineas_],
	           "total": float(oferta.total), "resident_total": None, "due": float(oferta.total),
	           "currency": oferta.currency}
	if state == "past":
		return salida_
	try:
		cobro = cobro_noches(property, lineas_, llegada, salida, [n for _t, _g, n in cuartos])
	except frappe.ValidationError:
		frappe.clear_last_message()
		return {**salida_, "state": "full"}
	extranjero, residente = cobro["foreign"], cobro["resident"]
	salida_.update(total=extranjero["total"], due=extranjero["due"],
	               resident_total=residente["total"] if residente["total"] != extranjero["total"] else None)
	return salida_


@contextmanager
def con_precio(token: str, property: str, check_in_date: str, check_out_date: str, lineas_: list[tuple[str, int]],
               children: int = 0, voucher_code: str = "", idempotency_key: str = "", replaces: str = ""):
	"""HR-561, la garantía (residence.book y book_rooms con `precio`): sin token, nada. Con él, la oferta bloqueada
	(SELECT … FOR UPDATE) y, si no es la misma propiedad, las mismas fechas, las mismas personas (adultos; sin niños) y las
	mismas habitaciones `(room_type, guests)` como multiconjunto, o trae cualquier cupón, o ya tiene sus reservas vivas
	(contadas con lectura bloqueante: `usos`), se rechaza antes de reservar nada (LinkPriceRefused). Quien llama la abre
	antes de leer nada más. Si vale, los precios por noche de cada habitación, en el orden de
	`lineas_`, van a Kamra por frappe.flags (public_api.AGREED_NIGHT_PRICES) y la oferta, a `apunta_oferta`.

	82B: vencido, solo pasa la repetición del mismo envío (la misma clave: Kamra devuelve la reserva que ya hizo), y el
	permiso de menos noches que el mínimo es el de la oferta (`menos_noches`), nunca el de la petición."""
	from collections import Counter

	from kamra import public_api

	if not token:
		yield
		return
	filas = frappe.db.sql(f"select name from `tab{OFERTA}` where token = %s for update", token) \
		if _TOKEN.fullmatch(str(token)) else ()
	if not filas:
		_rechaza("invalido", property)
	oferta = frappe.get_doc(OFERTA, filas[0][0])
	cuartos = _noches_de(oferta)
	if (oferta.property != property or str(oferta.check_in_date) != str(getdate(check_in_date))
			or str(oferta.check_out_date) != str(getdate(check_out_date)) or cint(children)
			or Counter((t, g) for t, g, _n in cuartos) != Counter(lineas_)):
		_rechaza("otra", property)
	if (voucher_code or "").strip():
		_rechaza("cupon", property)
	if _agotado(oferta, _propias(property, oferta.name, idempotency_key, replaces), bloquea=True):
		_rechaza("usado", property)
	if _vencido(oferta) and not _propias(property, oferta.name, idempotency_key, ""):
		_rechaza("vencido", property)
	quedan = list(cuartos)
	noches = []
	for linea in lineas_:  # en el orden en que se reservan
		i = next(i for i, (t, g, _n) in enumerate(quedan) if (t, g) == linea)
		noches.append(quedan.pop(i)[2])
	frappe.flags[BANDERA] = oferta.name
	frappe.flags[public_api.AGREED_NIGHT_PRICES] = noches
	try:
		with menos_noches(oferta.short_stay):
			yield
	finally:
		frappe.flags.pop(BANDERA, None)
		frappe.flags.pop(public_api.AGREED_NIGHT_PRICES, None)


def apunta_oferta(doc, method=None) -> None:
	"""before_insert de Reservation: la reserva web hecha con el precio de un enlace queda enlazada con él. Se vuelven a
	contar sus usos aquí, dentro del cerrojo de inventario de Kamra (un segundo intento tras perder la carrera lo vuelve a
	tomar): sin las habitaciones del mismo grupo, que son la misma reserva."""
	nombre = frappe.flags.get(BANDERA)
	if not nombre or doc.get("source") != "Website":
		return
	maximo = cint(frappe.db.get_value(OFERTA, nombre, "max_uses"))
	if maximo and usos(nombre, sin=(doc.get("group_booking"),) if doc.get("group_booking") else (), bloquea=True) >= maximo:
		_rechaza("usado", doc.property)
	doc.set(CAMPO, nombre)
