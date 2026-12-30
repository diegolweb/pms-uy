"""El 10 % de IVA del residente se cobra AL RESERVAR (HR-266, D-HR-47): la residencia declarada y el IVA de cada noche.

D-HR-47 (22-11, el fundador): «Al momento del check-in la factura ya debería estar pagada». La reserva en línea cobra el
total con el IVA que toque (D-HR-40): el 10 % en las noches del residente del 16 de noviembre al domingo de Pascua, y
todas las de un comprador residente con RUT; al extranjero, 0. Para saberlo al reservar, el huésped declara en el paso
de datos si reside en Uruguay (es la única forma: el documento se ve en el check-in).

- `book` (kamra.public_api.book, que pasa por aquí: override_whitelisted_methods de hooks.py) exige la declaración, `uy_resident` = «1» o «0», en una
  propiedad de Uruguay: sin ella rechaza (`ResidenceRequiredError`) antes de cotizar ni retener nada, así que una
  llamada directa sin la residencia no cobra un IVA equivocado. La web la manda (web/src/booking); la página /book de
  Kamra no la pregunta, así que en Uruguay no reserva (lo dice su motivo).
- La declaración viaja en `frappe.flags` hasta la reserva (kamra.authz.act_as vacía form_dict) y queda en su campo
  `uy_declared_residence` (before_insert, `remember_declaration`), que recepción ve.
- `on_reservation_validate` (antes que el de fiscal) pone en `night_rates` la tasa de cada noche que facturará core
  (`uy_tax.booking_room_rates`, la misma regla que services/core/config/iva-rules.uy.yaml) y corrige el total: Kamra
  calcula con él lo que se paga al reservar (`advance_due`), y de ahí salen el enlace de pago, la tarjeta y el saldo de
  Mercado Pago (kamra_uy.payments). Lo hace mientras la reserva no esté en casa: en el check-in manda core.
- Lo declarado es si el DOCUMENTO es uruguayo (D-HR-74: manda el país del documento, no dónde vive; HR-350 cambió la
  pregunta de la web, HR-346 lo que guarda recepción y HR-361 su pregunta). El valor guardado no cambió («Reside en
  Uruguay» = documento uruguayo).
- En el check-in core decide con el documento (fiscal.connector.adjust_iva): recepción indica de qué país es (el paso
  «residence» de Kamra guarda `Guest.uy_document_country`; sin escribirlo, la cédula es uruguaya si nada lo contradice,
  HR-447) y sin él no hay check-in. Si coincide con lo declarado, las tasas no cambian y no se cobra nada. Si lo
  contradice, `on_reservation_update` apunta en la cuenta del huésped la diferencia de IVA a cobrar o a devolver (un comentario; las noches se cargan de una en una con la auditoría nocturna, así que el
  saldo del folio aún no la enseña entera). La factura (CFE) sigue saliendo en el check-in.
- `booking_status` y `book` devuelven el desglose (`uy_iva`): sin IVA, IVA, total, la tasa y cuántas noches la llevan.

Con `Property.rates_include_tax` el precio configurado ya lleva el IVA (uruguay.calculate_room_tax lo saca a la tasa de
habitación): no se toca nada aquí.
"""

from __future__ import annotations

from contextlib import contextmanager
from decimal import Decimal

import frappe
from frappe.utils import cint, flt, getdate

from kamra_uy.booking import bloqueo, grupo
from kamra_uy.fiscal import agency, connector, model, texts
from kamra_uy.fiscal.texts import desk_text
from kamra_uy.notifications import confirmation
from kamra_uy.pure import uy_tax
from kamra_uy.savepoint import deshaz_hasta

MODULE = "Kamra UY"
FIELD = "uy_declared_residence"
PARAM = "uy_resident"
FLAG = "kamra_uy_declared_residence"
SOURCE = "Website"
AT_HOME = connector.AT_HOME

FIELDS = {
	"Reservation": [
		{"fieldname": FIELD, "label": "Documento declarado al reservar", "fieldtype": "Select",
		 "options": "\n".join(["", uy_tax.RESIDENT, uy_tax.NON_RESIDENT]), "no_copy": 1, "print_hide": 1,
		 "insert_after": "source", "module": MODULE,
		 "description": "Lo que el huésped declaró en la reserva en línea: «Reside en Uruguay» es documento uruguayo y «No "
		                "reside en Uruguay», documento extranjero. Con eso la reserva lleva desde que se crea el IVA de "
		                "cada noche (10 % con documento uruguayo del 16 de noviembre al domingo de Pascua; 0 con documento "
		                "extranjero). En el check-in manda el documento: si no coincide, se cobra o se devuelve la "
		                "diferencia."},
		{"fieldname": connector.PHOTO_DELETED, "label": "Un administrador eliminó la foto del documento",
		 "fieldtype": "Check", "hidden": 1, "read_only": 1, "no_copy": 1, "print_hide": 1, "insert_after": FIELD,
		 "module": MODULE,
		 "description": "Con el check-in ya hecho: la foto estaba cuando se decidió el IVA, así que quitarla no cambia "
		                "ningún importe (fiscal.connector.has_copy)."},
	],
}

# El motivo del rechazo, en el idioma de la página (aprobado con todos los textos el 22-11, D-HR-48). La web no lo enseña
# nunca (la pregunta es obligatoria en su formulario); sí una llamada sin ella.
MISSING = {
	"es": "Indica si tu documento es uruguayo: el IVA de tu reserva depende de eso.",
	"pt": "Informe se o seu documento é uruguaio: o IVA da sua reserva depende disso.",
	"en": "Tell us whether your ID document is Uruguayan: the VAT on your booking depends on it.",
}

# La nota de recepción en la cuenta del huésped (aprobada con D-HR-48): el escritorio va en español.
NOTE = ("IVA: al reservar, el huésped declaró «{declared}», pero el documento del check-in no coincide. "
        "Diferencia de IVA {word}: {amount}.")
# HR-447: la misma nota cuando lo que pasa es que falta la foto del documento extranjero
NOTE_COPY = ("IVA: falta la foto del documento del huésped, que es lo que permite no cobrarle el IVA. Diferencia de IVA a "
             "cobrar: {amount}. Se quita sola al subir la foto.")
# lo declarado, como lo lee recepción en la nota (el valor guardado no cambió con D-HR-74)
DECLARED_TEXT = {uy_tax.RESIDENT: "documento uruguayo", uy_tax.NON_RESIDENT: "documento extranjero"}
# HR-304 y HR-346: el check-in de una propiedad de Uruguay no se hace sin el país del documento (nunca se supone).
# HR-519: estos avisos salen en el idioma del panel de quien lo lee (desk_text).
CHECK_IN_NEEDS = {
	"es": "Antes del check-in, indique si el documento del huésped es uruguayo y, si no, de qué país es: de eso "
	      "depende el IVA de la factura.",
	"pt": "Antes do check-in, informe se o documento do hóspede é uruguaio e, se não for, de que país é: disso "
	      "depende o IVA da fatura.",
	"en": "Before check-in, say whether the guest's document is Uruguayan and, if not, which country it is from: the VAT "
	      "on the invoice depends on it.",
}
UNKNOWN_COUNTRY = {
	"es": "No se reconoce el país «{country}»: elíjalo de la lista.",
	"pt": "O país «{country}» não foi reconhecido: escolha-o na lista.",
	"en": "The country «{country}» is not recognised: choose it from the list.",
}
AT_HOME_DECLARED = {
	"es": "El huésped ya está en el hotel: indique el país del documento en el check-in, no en la reserva.",
	"pt": "O hóspede já está no hotel: informe o país do documento no check-in, não na reserva.",
	"en": "The guest is already in house: give the country of the document at check-in, not on the booking.",
}
NOT_ASKED = {
	"es": "Esta propiedad no pregunta la residencia.",
	"pt": "Esta propriedade não pergunta a residência.",
	"en": "This property does not ask for the residence.",
}
COLLECT_WORD = "a cobrar"
REFUND_WORD = "a devolver"


class ResidenceRequiredError(frappe.ValidationError):
	"""La reserva en línea de una propiedad de Uruguay sin la residencia declarada."""


def ensure_fields() -> None:
	"""Crea o pone al día el campo de la Reservation (after_install, after_migrate). Idempotente."""
	from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

	create_custom_fields(FIELDS, update=True)


def applies(property: str | None) -> bool:
	"""Si la propiedad es de Uruguay (y existe): solo ahí se pregunta y se cobra el IVA al reservar."""
	return bool(property) and bool(frappe.db.exists("Property", property)) and connector.is_uruguay(property)


def _has_field() -> bool:
	return frappe.get_meta("Reservation").has_field(FIELD)


def require(property: str, value) -> str | None:
	"""Lo declarado (uy_tax.RESIDENT o NON_RESIDENT) si la propiedad es de Uruguay; si no hay, ResidenceRequiredError
	con el motivo en el idioma de la página. Fuera de Uruguay, None: no se pregunta."""
	if not applies(property):
		return None
	declared = uy_tax.declared_residence(value)
	if declared is None:
		frappe.throw(MISSING.get(_language(property), MISSING["es"]), exc=ResidenceRequiredError)
	return declared


def _language(property: str) -> str:
	"""El idioma de la página que llama (`_lang` o el de la petición); sin él, el de la propiedad; sin ese, español."""
	return confirmation._page_language() or confirmation._codigo(
		frappe.db.get_value("Property", property, "booking_language")) or "es"


@frappe.whitelist(allow_guest=True, methods=["POST"])
def book(property: str, uy_resident=None, precio: str = "", **kwargs):
	"""kamra.public_api.book que, en Uruguay, exige la residencia declarada (`uy_resident`, «1» o «0»): sin ella rechaza
	antes de cotizar ni retener nada, y con ella la reserva nace con el IVA de cada noche y la respuesta lleva su
	desglose. Fuera de Uruguay es la de Kamra tal cual. El límite de book (rate_limit de Kamra) sigue contando en su
	función, con su mismo contador. HR-561, `precio`: el token de un «Enlace de reserva» con precio a medida; la reserva
	se hace con ese precio o no se hace (enlace.con_precio)."""
	from kamra import public_api

	from kamra_uy.booking import enlace

	ninos = cint(kwargs.get("children")) + len(frappe.parse_json(kwargs.get("child_ages") or "[]") or [])
	# con `precio`, el cerrojo de la oferta lo primero, antes de leer nada más (HR-561, revisión del 66)
	with enlace.con_precio(
			precio, property, kwargs.get("check_in_date"), kwargs.get("check_out_date"),
			[(kwargs.get("room_type"), cint(kwargs.get("adults", 2)))], children=ninos,
			voucher_code=kwargs.get("voucher_code") or "", idempotency_key=kwargs.get("idempotency_key") or "",
			replaces=kwargs.get("replaces") or ""):
		with declaring(require(property, uy_resident)):
			data = frappe.call(public_api.book, property=property, **kwargs)
	if isinstance(data, dict):  # HR-454: la que nace confirmada, con un cupón del 100 %: su correo y la copia al hotel
		from kamra_uy.notifications import confirmation

		confirmation.tras_reservar(data.get("reservation"), repetida=bool(data.get("idempotent_replay")))
		if data.get("status") == "Pending Payment" and not data.get("idempotent_replay"):
			bloqueo.tras_reservar(property, data.get("reservation"))  # HR-469: muchas sin pagar a la vez, a la campana
	return with_breakdown(data)


@frappe.whitelist(allow_guest=True, methods=["POST"])
def book_rooms(property: str, uy_resident=None, precio: str = "", **kwargs):
	"""HR-524: kamra.public_api.book_rooms (varias habitaciones de una vez) como `book`: en Uruguay, la residencia
	declarada, UNA para todas las habitaciones, antes de cotizar ni retener nada; cada habitación nace con el IVA de cada
	noche de lo declarado, y el enlace de pago de Kamra (la suma de lo guardado) ya lo lleva. La respuesta trae el
	desglose del grupo (la suma de los de sus habitaciones). La que nace confirmada (un cupón del 100 %), su correo, uno,
	desde la principal; la que queda esperando el pago, a la campana de bloqueos como las de `book`. El límite de
	book_rooms (rate_limit de Kamra) sigue contando en su función. HR-561, `precio`: como en `book`."""
	from kamra import public_api

	from kamra_uy.booking import enlace

	rooms = kwargs.get("rooms")
	rooms = frappe.parse_json(rooms) if isinstance(rooms, str) else rooms
	lineas = [(r.get("room_type"), cint(r.get("guests"))) for r in rooms if isinstance(r, dict)] \
		if precio and isinstance(rooms, list) else []
	with enlace.con_precio(  # como en `book`: el cerrojo de la oferta, lo primero
			precio, property, kwargs.get("check_in_date"), kwargs.get("check_out_date"), lineas,
			voucher_code=kwargs.get("voucher_code") or "", idempotency_key=kwargs.get("idempotency_key") or "",
			replaces=kwargs.get("replaces") or ""):
		with declaring(require(property, uy_resident)):
			data = frappe.call(public_api.book_rooms, property=property, **kwargs)
	if isinstance(data, dict):
		from kamra_uy.notifications import confirmation

		confirmation.tras_reservar(data.get("reservation"), repetida=bool(data.get("idempotent_replay")))
		if data.get("status") == "Pending Payment" and not data.get("idempotent_replay"):
			bloqueo.tras_reservar_varias(property, data.get("reservation"))
	return with_breakdown(data)


@contextmanager
def declaring(declared: str | None):
	"""La declaración, en frappe.flags mientras Kamra crea la reserva (act_as vacía form_dict)."""
	frappe.flags[FLAG] = declared
	try:
		yield
	finally:
		frappe.flags.pop(FLAG, None)


def remember_declaration(doc, method=None) -> None:
	"""before_insert de Reservation: lo que declaró el huésped en la reserva en línea."""
	declared = frappe.flags.get(FLAG)
	if declared and doc.get("source") == SOURCE and not doc.get(FIELD) and _has_field():
		doc.set(FIELD, declared)


def buyer_has_rut(res) -> bool:
	"""Si la reserva se factura a una empresa con un RUT válido (como fiscal.connector.guest_inputs)."""
	if not res.get("company"):
		return False
	gstin = frappe.db.get_value("Corporate Account", res.company, "gstin") or ""
	return model.valid_rut("".join(ch for ch in gstin if ch.isdigit()))


def agency_until(res):
	"""Hasta cuándo la empresa de la reserva es agencia de viajes con su constancia del MINTUR (HR-236), o None."""
	until = agency.constancia_until(res.get("company"))
	return getdate(until) if until else None


def _room_pct(res):
	"""La tasa de habitación de la propiedad (o la del tipo de habitación), como uruguay.calculate_room_tax."""
	rates = frappe.db.get_value("Property", res.property, ["uy_iva_room_pct", "rates_include_tax"], as_dict=True) or {}
	room_type_pct = frappe.db.get_value("Room Type", res.room_type, "tax_percent") if res.get("room_type") else None
	return uy_tax.room_rate(room_type_pct, rates.get("uy_iva_room_pct")), bool(rates.get("rates_include_tax"))


def iva_rates(res, declared: str) -> dict[str, Decimal] | None:
	"""{AAAA-MM-DD: tasa} de cada noche de la estancia con ese documento (RESIDENT o NON_RESIDENT); None con precios con
	el IVA incluido, que no se tocan."""
	pct, included = _room_pct(res)
	if included:
		return None
	return uy_tax.booking_room_rates(declared, getdate(res.check_in_date), getdate(res.check_out_date),
	                                 buyer_has_rut=buyer_has_rut(res), room_pct=pct, agency_until=agency_until(res))


def apply(res) -> bool:
	"""El IVA de cada noche de lo declarado, en la reserva en memoria (la guarda quien llamó). True si cambió algo."""
	declared = res.get(FIELD)
	if declared not in (uy_tax.RESIDENT, uy_tax.NON_RESIDENT) or res.get("status") in AT_HOME:
		return False
	if not res.get("night_rates") or not applies(res.property):
		return False
	rates = iva_rates(res, declared)
	return connector.apply_room_rates(res, rates) if rates is not None else False


def on_reservation_validate(doc, method=None) -> None:
	"""validate de Reservation (antes que fiscal.events): el IVA de lo declarado, desde que se crea."""
	if doc.get(connector.PHOTO_DELETED):
		before = doc.get_doc_before_save()
		if doc.status not in AT_HOME or (before and before.guest != doc.guest):
			doc.set(connector.PHOTO_DELETED, 0)  # el check-in se deshizo, o es otra persona: la foto se pide otra vez
	if doc.get(FIELD):
		apply(doc)


def breakdown(res) -> dict | None:
	"""El desglose de lo que se cobra: sin IVA, IVA, total, la tasa, cuántas noches la llevan y el vale (su descuento y
	su código). None sin declaración. HR-524: el de la principal de una reserva de varias habitaciones es el de todas:
	la suma de los de cada una (`_group_breakdown`)."""
	rooms = grupo.habitaciones(res)
	if rooms:
		return _group_breakdown(rooms)
	return _room_breakdown(res)


def _group_breakdown(rooms: list) -> dict | None:
	"""HR-524: los importes, la suma de los desgloses de las habitaciones (lo que cobra el enlace de la principal); la
	tasa y sus noches, las de la estadía (todas tienen las mismas fechas y la misma declaración); el vale, el de la
	reserva. None si alguna no lleva declaración."""
	parts = [_room_breakdown(r) for r in rooms]
	if not parts or any(p is None for p in parts):
		return None
	out = dict(parts[0])
	for key in ("amount_before_tax", "tax_amount", "amount_after_tax", "discount_amount"):
		out[key] = round(sum(flt(p[key]) for p in parts), 2)
	out["iva_pct"] = max(p["iva_pct"] for p in parts)
	out["iva_nights"] = max(p["iva_nights"] for p in parts)
	return out


def _room_breakdown(res) -> dict | None:
	declared = res.get(FIELD) if _has_field() else None
	if declared not in (uy_tax.RESIDENT, uy_tax.NON_RESIDENT):
		return None
	taxed = [flt(r.gst_rate) for r in res.get("night_rates") or [] if flt(r.gst_rate) > 0]
	return {
		"residence": "resident" if declared == uy_tax.RESIDENT else "non_resident",
		"amount_before_tax": round(flt(res.amount_before_tax), 2),
		"tax_amount": round(flt(res.tax_amount), 2),
		"amount_after_tax": round(flt(res.amount_after_tax), 2),
		"iva_pct": max(taxed) if taxed else 0.0,
		"iva_nights": len(taxed),
		# el vale de la reserva (HR-377): la web enseña «Estadía sin IVA» = sin IVA + descuento y la fila del cupón
		"discount_amount": round(flt(res.get("discount_amount")), 2),
		"voucher_code": (frappe.db.get_value("Discount Voucher", res.voucher, "voucher_code")
		                 if res.get("voucher") else None),
	}


@frappe.whitelist(allow_guest=True)
def booking_status(token: str) -> dict:
	"""kamra.public_api.booking_status con el desglose del IVA (`uy_iva`, null sin declaración) y el Room Type de la
	reserva (`room_type`, HR-273): la web casa por él la ficha de la habitación del resumen, no por su nombre."""
	from kamra import public_api

	data = frappe.call(public_api.booking_status, token=token)
	if isinstance(data, dict) and data.get("reservation"):
		res = frappe.get_doc("Reservation", data["reservation"])
		data["uy_iva"] = breakdown(res)
		data["room_type"] = res.room_type or None
		if data.get("group_booking"):
			data["reservation"] = _referencia_conocida(token, data["group_booking"], res)
	return data


def _referencia_conocida(token: str, group: str, res) -> str:
	"""HR-534: con varias habitaciones, la referencia que el huésped conoce, la de su confirmación, aunque recepción
	cancelara esa habitación y la principal pasara a otra: la página no le enseña un número que nunca recibió. La del
	enlace si fue ella la que mandó la confirmación; si no, la primera de ese huésped que la mandó; si ninguna, `res`."""
	del_enlace = (token or "").strip().rpartition(".")[0]  # el token ya lo validó kamra.public_api.booking_status
	fila = frappe.db.get_value("Reservation", del_enlace, ["group_booking", confirmation.SENT_FIELD], as_dict=True) \
		if del_enlace else None
	if fila and fila.group_booking == group and fila.get(confirmation.SENT_FIELD):
		return del_enlace
	return grupo.referencia(group, res.guest) or res.name


def with_breakdown(data):
	"""La respuesta de book con su desglose (`uy_iva`)."""
	if isinstance(data, dict) and data.get("reservation"):
		data["uy_iva"] = breakdown(frappe.get_doc("Reservation", data["reservation"]))
	return data


# ── el check-in ─────────────────────────────────────────────────────────────────────────────────────────────────
def on_reservation_update(doc, method=None) -> None:
	"""on_update de Reservation: al entrar en casa, si core (con el documento) cambió el IVA de lo declarado, la
	diferencia a cobrar o a devolver, apuntada en la cuenta del huésped. Nunca para el check-in."""
	_home_nationality(doc)
	before = doc.get_doc_before_save()
	if before and doc.status not in (*AT_HOME, "Cancelled", "No Show") and doc.get(FIELD) \
			and before.get(FIELD) != doc.get(FIELD) and applies(doc.property):
		# lo que ya está en la cuenta lleva el IVA de su noche (booked_rates): si el documento se dice antes de llegar, sigue
		# al de las noches en ese momento, y no solo al entrar (correct_stay_tax). Si no, se pide una cifra y se cobra otra
		connector.correct_extra_tax(doc, texts.REASON_DOCUMENT)
	if doc.status != "Checked In" or (before and before.status == "Checked In") or not before:
		return
	if not doc.get(FIELD) or not applies(doc.property):
		return
	_note_difference(doc, doc.get(FIELD), before)


def _tax_with_extras(res) -> Decimal:
	"""El IVA que paga el huésped con las noches como las lleva la reserva en memoria: el de las noches y los huéspedes de
	más (`tax_amount`), el de los extras, elegidos al reservar o ya en la cuenta, que van a la tasa de su noche, y el de la
	limpieza y las mascotas, esté dentro de `tax_amount` o aparte (`_fees_tax`). Cada uno por la función que lo cobra
	(45j)."""
	from kamra.folio import STAY_FEES, waiting_extras

	on_account = [{"line_id": c.name, "date": connector.extra_day(c), "amount": c.amount}
	              for _folio, c in connector.extras_on_account(res)
	              if not (cint(c.auto_posted) and c.charge_type in STAY_FEES.values())]
	rates = connector.booked_rates(res, on_account) or {}
	waiting = waiting_extras(res) - sum(flt(a.amount) for a in res.get("addons") or [] if not a.posted)
	return sum((Decimal(str(flt(flt(ln["amount"]) * float(rates.get(ln["line_id"], 0)) / 100, 2))) for ln in on_account),
	           Decimal(str(flt(res.tax_amount))) + Decimal(str(flt(waiting, 2))) + _fees_tax(res))


def _fees_tax(res) -> Decimal:
	"""El IVA de la limpieza y las mascotas que `tax_amount` no lleva: el que cobran, a la tasa de su noche
	(kamra.folio._stay_fee; HR-504), menos el que ya va dentro. En una directa van en el precio de la reserva, y su IVA,
	en `tax_amount`: se sumaba dos veces (35 donde se cobraron 31, L68d-p-1). En una de plataforma, o si el documento
	cambió la tasa, `tax_amount` no lo lleva. Los que la cuenta ya tiene cuentan por su cargo, si no se anuló; y los que no,
	solo si la cuenta aún los va a cobrar: a quien ya salió no se le cobran."""
	from kamra.folio import _BILLS_OF_STAYS, _OF_STAYS, NOT_VOIDED, STAY_FEES, _cleaning_fee, _pet_charge

	if not res.get("name"):
		return Decimal(0)
	fees = [(kind, amount, rate) for kind, (amount, rate) in (("Cleaning Fee", _cleaning_fee(res)),
	                                                          ("Pet Charge", _pet_charge(res))) if amount > 0]
	billed: dict[str, list] = {}
	for c in frappe.db.sql(
			f"""SELECT fc.name, fc.charge_type, fc.posting_date, fc.amount, fc.total, f.status, {NOT_VOIDED} AS stands
			    FROM `tabFolio Charge` fc JOIN `tabFolio` f ON fc.parent = f.name {_BILLS_OF_STAYS}
			    WHERE fc.parenttype = 'Folio' AND f.folio_type != 'Account' AND fc.auto_posted = 1
			      AND IFNULL(fc.reversal_of, '') = '' AND fc.charge_type IN %(fees)s AND {_OF_STAYS}""",
			{"names": (res.name,), "fees": tuple(STAY_FEES.values())}, as_dict=True):
		billed.setdefault(c.charge_type, []).append(c)
	if not fees and not billed:
		return Decimal(0)
	tax = 0.0
	for c in (c for rows in billed.values() for c in rows if c.stands):
		rate = (connector.booked_rates(res, [{"line_id": c.name, "date": str(getdate(c.posting_date))}]) or {}).get(c.name) \
			if c.status == "Open" else None  # en la cuenta abierta sigue a su noche; en la cerrada, lo que se cobró
		tax += flt(c.amount * float(rate) / 100, 2) if rate is not None else flt(c.total) - flt(c.amount)
	if res.get("status") not in ("Checked Out", "Cancelled", "No Show"):
		tax += sum(flt(amount * rate / 100, 2) for kind, amount, rate in fees if kind not in billed)
	return Decimal(str(flt(tax, 2))) - _fees_tax_inside(
		res, sum(amount for _kind, amount, _rate in fees) or sum(flt(rows[0].amount) for rows in billed.values()))


def _fees_tax_inside(res, fees: float) -> Decimal:
	"""El IVA de esos cargos (`fees`, lo que valen) que ya va en `tax_amount`: lo que lleva de más que el de sus noches."""
	nights = res.held_night_rows()
	if not nights:
		return Decimal(0)
	left = res._voucher_left(nights, res.discount_amount)
	inside = flt(res.tax_amount) - sum(res._night_money(row, left=left)[1] for row in nights)
	if inside <= 0.01 * (len(nights) + 1):  # cada noche se redondea por su cuenta
		return Decimal(0)
	most = fees * float(_room_pct(res)[0] or 0) / 100
	return Decimal(str(flt(most if abs(inside - most) <= 0.01 * (len(nights) + 1) else min(inside, most), 2)))


def tax_charged(res) -> Decimal:
	"""El IVA con que se cobró la estancia, para el aviso de su factura (caja.factura._vat_differs): `_tax_with_extras` y, de
	las cuentas ya cerradas, el de los extras que se cargaron en ellas."""
	from kamra.folio import _BILLS_OF_STAYS, _OF_STAYS, NOT_VOIDED, STAY_FEES

	closed = frappe.db.sql(
		f"""SELECT fc.charge_type, fc.total - fc.amount AS tax
		    FROM `tabFolio Charge` fc JOIN `tabFolio` f ON fc.parent = f.name {_BILLS_OF_STAYS}
		    WHERE fc.parenttype = 'Folio' AND f.folio_type NOT IN ('Account', 'Group') AND f.status != 'Open'
		      AND NOT (fc.auto_posted = 1 AND fc.charge_type IN %(fees)s) AND {NOT_VOIDED} AND {_OF_STAYS}""",
		{"names": (res.name,), "fees": tuple(STAY_FEES.values())}, as_dict=True)
	return _tax_with_extras(res) + sum((Decimal(str(flt(c.tax, 2))) for c in closed if connector._is_extra(c.charge_type)),
	                                   Decimal(0))


def _note_difference(doc, declared: str, before) -> None:
	"""La nota en la cuenta (o en la reserva, si aún no tiene) con la diferencia de IVA frente a lo declarado, también el
	de los extras (_tax_with_extras). `before`: la reserva antes de guardarla."""
	sp = "kamra_uy_residence"
	frappe.db.savepoint(sp)
	try:
		diff = _tax_with_extras(doc) - _tax_with_extras(before)
		if abs(diff) < uy_tax.CENT:
			return
		from kamra.localization import money_text
		from kamra.notifications import in_desk_language
		amount = in_desk_language(doc.property, lambda: money_text(doc.property, abs(diff)))
		if diff > 0 and _copy_missing(doc, document_country(doc)):
			text = NOTE_COPY.format(amount=amount)
		else:
			text = NOTE.format(declared=DECLARED_TEXT.get(declared, declared),
			                   word=COLLECT_WORD if diff > 0 else REFUND_WORD, amount=amount)
		folio = connector._guest_folio(doc.name)
		frappe.get_doc({"doctype": "Comment", "comment_type": "Comment",
		                "reference_doctype": "Folio" if folio else "Reservation",
		                "reference_name": folio or doc.name, "content": text}).insert(ignore_permissions=True)
	except Exception:
		deshaz_hasta(sp)
		frappe.log_error(title="kamra_uy: diferencia de IVA en el check-in")


def _home_nationality(doc) -> None:
	"""Quien declara documento uruguayo es uruguayo mientras nadie escriba otra cosa; de quien declara documento
	extranjero, o no dice nada, no se supone ninguna nacionalidad (kamra.localization.likely_nationality, HR-458)."""
	if doc.get("guest") and doc.get(FIELD) == uy_tax.RESIDENT and applies(doc.property) \
			and not frappe.db.get_value("Guest", doc.guest, "nationality"):
		frappe.db.set_value("Guest", doc.guest, "nationality", model.DEMONYM_OF[model.HOME_COUNTRY],
		                    update_modified=False)


def drop_photo_note(reservation: str) -> None:
	"""Quita de la cuenta la nota de la foto que faltaba (NOTE_COPY) en cuanto ya no falta: la foto llegó o el documento
	resultó uruguayo (HR-447). Con el uruguayo se olvida también la que eliminó un administrador (photo_deleted): si vuelve
	a ser extranjero, su foto hace falta."""
	res = frappe.get_doc("Reservation", reservation)
	country = document_country(res)
	if country == model.HOME_COUNTRY and res.get(connector.PHOTO_DELETED):
		res.db_set(connector.PHOTO_DELETED, 0, update_modified=False)
	if not country or _copy_missing(res, country):
		return
	_drop_notes(reservation, NOTE_COPY)


def photo_deleted(reservation: str) -> None:
	"""Un administrador va a eliminar la foto del documento de un huésped que ya entró (kamra.localization.
	guest_document_deleted): si la tenía, la reserva lo recuerda, y sus noches, su cuenta y su factura siguen
	como se decidieron con ella, también al guardarla después. La foto que se suba luego manda sobre esto. La de un
	documento uruguayo no decidió nada: si luego se corrige a uno extranjero, su foto hace falta como siempre."""
	res = frappe.get_doc("Reservation", reservation)
	if res.status in AT_HOME and res.meta.has_field(connector.PHOTO_DELETED) \
			and document_country(res) != model.HOME_COUNTRY \
			and connector.has_copy(res, frappe.db.get_value("Guest", res.guest, "id_file")):
		res.db_set(connector.PHOTO_DELETED, 1, update_modified=False)


def _drop_notes(reservation: str, note: str) -> int:
	folios = frappe.get_all("Folio", filters={"reservation": reservation}, pluck="name")
	names = frappe.get_all("Comment", pluck="name", filters={
		"reference_doctype": ["in", ["Folio", "Reservation"]], "reference_name": ["in", [*folios, reservation]],
		"comment_type": "Comment", "content": ["like", note.split("{")[0] + "%"]})
	for name in names:
		frappe.delete_doc("Comment", name, ignore_permissions=True)
	return len(names)


# ── recepción (HR-304, HR-346): lo que el paquete de Uruguay le da a Kamra (kamra.localization, «residence») ───────
# El paso de Kamra se llama «residence», pero en Uruguay lo que pregunta es el país del DOCUMENTO (D-HR-74): «home» es
# documento uruguayo y el país de «abroad», el que emitió el documento. Desde HR-361 también lo DICE: el paquete lleva
# `RESIDENCE_BASIS = "document"` (localization/uruguay.py) y Kamra pregunta «¿El documento del huésped es de Uruguay?»,
# ofrece «Documento extranjero» con el «País del documento», y la reserva enseña «Declaró al reservar: documento …». Lo guarda Guest.uy_document_country; el país de
# residencia (Guest.residence_country) queda como dato.
def document_country(res) -> str | None:
	"""El país (ISO) del documento del huésped de la reserva (model.document_country), o None si no se sabe."""
	if not res.get("guest"):
		return None
	g = frappe.db.get_value("Guest", res.guest, ["id_type", "uy_document_country", "nationality"], as_dict=True)
	return connector.guest_document_country(g or {}, res)


def _country_name(code: str | None) -> str | None:
	return frappe.db.get_value("Country", {"code": code.lower()}, "name") if code else None


def desk_residence(reservation: str) -> dict | None:
	"""Lo que recepción ve en el paso del documento de una reserva de Uruguay (None fuera de Uruguay): lo declarado al
	reservar (`declared`, «resident» = documento uruguayo, «non_resident» = extranjero, o None), el país del documento
	(`country`, el nombre del país), si aún se puede declarar en la reserva (`can_declare`: antes del check-in) y si
	falta para facturar (`missing`: sin el país del documento; el check-in no se hace así, HR-346) y lo que se suma por no
	tener la foto de un documento extranjero (`photo_missing_tax`, HR-447)."""
	res = frappe.db.get_value("Reservation", reservation, ["name", "property", "status", "guest", FIELD],
	                          as_dict=True) if _has_field() else None
	if not res or not applies(res.property):
		return None
	country = document_country(res)
	return {
		"home_country": connector.COUNTRY,
		"declared": {uy_tax.RESIDENT: "resident", uy_tax.NON_RESIDENT: "non_resident"}.get(res.get(FIELD)),
		"country": _country_name(country),
		"can_declare": res.status not in AT_HOME,
		"missing": country is None,
		"photo_missing_tax": photo_missing_tax(reservation, country, res.get(FIELD)),
	}


def _copy_missing(res, country: str | None) -> bool:
	"""Si el documento es extranjero y su foto no está: sin ella core factura como al residente (D-HR-74)."""
	if not country or country == model.HOME_COUNTRY:
		return False
	return not connector.has_copy(res, frappe.db.get_value("Guest", res.guest, "id_file") if res.get("guest") else None)


def iva_rates_in_house(res) -> dict[str, Decimal] | None:
	"""El IVA de cada noche de un huésped en casa por su documento, sin preguntar a core (HR-460): el extranjero con su
	foto, como no residente; el uruguayo y el extranjero sin ella, como residente. None sin el país del documento."""
	country = document_country(res)
	if not country:
		return None
	foreign = country != model.HOME_COUNTRY and not _copy_missing(res, country)
	return iva_rates(res, uy_tax.NON_RESIDENT if foreign else uy_tax.RESIDENT)


def photo_missing_tax(reservation: str, country: str | None, declared: str | None) -> float | None:
	"""Cuánto IVA lleva la estancia solo porque falta la foto del documento extranjero: lo que se suma en el check-in, o
	ya sumado con el huésped en casa. None si la foto está, si el documento es uruguayo o si no cambia nada (fuera de
	temporada). Antes de saber el país, vale lo declarado al reservar. Con las noches van los huéspedes de más y los
	extras, elegidos al reservar o ya en la cuenta, que llevan el IVA de su noche (_tax_with_extras).
	Se calcula sin preguntar a core y sin guardar."""
	res = frappe.get_doc("Reservation", reservation)
	if res.status not in ("Confirmed", "Checked In"):
		return None
	if not (_copy_missing(res, country) if country else declared == uy_tax.NON_RESIDENT and _copy_missing(res, "XX")):
		return None
	taxes = []
	for taxed_as in (uy_tax.NON_RESIDENT, uy_tax.RESIDENT):
		rates = iva_rates(res, taxed_as)
		if rates is None:
			return None
		connector.apply_room_rates(res, rates)
		taxes.append(_tax_with_extras(res))
	extra = taxes[1] - taxes[0]
	return float(extra) if extra >= uy_tax.CENT else None


def declare(reservation: str, resident: bool) -> None:
	"""Recepción declara la residencia de una reserva antes del check-in (la del teléfono o la de una plataforma): la
	reserva lleva desde ahí el IVA de cada noche (on_reservation_validate), y el enlace de pago, lo que falta con él."""
	doc = frappe.get_doc("Reservation", reservation)
	frappe.has_permission("Reservation", "handle_stays", throw=True)
	if not applies(doc.property):
		frappe.throw(desk_text(NOT_ASKED))
	if doc.status in AT_HOME:
		frappe.throw(desk_text(AT_HOME_DECLARED))
	doc.set(FIELD, uy_tax.RESIDENT if resident else uy_tax.NON_RESIDENT)
	doc.save(ignore_permissions=True)  # HR-470: recepción no escribe la tabla; la función ya miró el permiso


def by_document(reservation: str) -> None:
	"""Antes del check-in, con el documento delante (kamra.checkin, HR-458): la reserva lleva el IVA de ese documento,
	dijera lo que dijera al reservar, y «Quién paga» ya lo enseña. Si contradice lo declarado, queda la nota de la
	diferencia; si recepción lo corrige y vuelve a lo declarado, la nota se va. La foto que falta no entra aquí: de eso
	avisa `photo_missing_tax`. Con el permiso del check-in, que también guarda la reserva."""
	doc = frappe.get_doc("Reservation", reservation)
	country = document_country(doc) if _has_field() and applies(doc.property) else None
	if doc.status in AT_HOME or country is None:
		return
	was, was_tax = doc.get(FIELD), flt(doc.tax_amount)
	now = uy_tax.RESIDENT if country == model.HOME_COUNTRY else uy_tax.NON_RESIDENT
	if was == now:
		return
	doc.set(FIELD, now)
	doc.save(ignore_permissions=True)
	back_to_declared = _drop_notes(reservation, NOTE)
	# a devolver, solo si ya pagó más que el total nuevo
	if was and not back_to_declared and (flt(doc.tax_amount) > was_tax
	                                     or flt(doc.advance_paid) > flt(doc.amount_after_tax)):
		_note_difference(doc, was, doc.get_doc_before_save())


def on_new_booking(doc, resident: bool) -> None:
	"""La reserva de recepción que se va a crear (kamra.api.create_booking) con lo declarado por teléfono."""
	if _has_field() and applies(doc.get("property")):
		doc.set(FIELD, uy_tax.RESIDENT if resident else uy_tax.NON_RESIDENT)


def quote_for(quote: dict, resident: bool, inputs: dict) -> dict:
	"""La cotización de recepción (kamra.api.get_quote) con el IVA de cada noche de lo declarado, como la reserva que
	se va a crear con ella y como la reserva en línea: el 10 % del residente en alta temporada (D-HR-40, D-HR-47).
	Fuera de Uruguay, con precios con IVA incluido o sin noches, la de Kamra tal cual. Lleva `residence` y
	`account_tax_rate`: el IVA con que la cuenta cobrará lo que se le cargue al llegar, como una experiencia elegida al
	reservar (el de la noche de ese día, la primera: fiscal.connector.charge_rate), para que lo que enseña el diálogo
	sea lo que cobra la cuenta. Y `residence_tax`: lo que esa declaración suma al total, que en una reserva vendida por una
	plataforma se paga en el hotel (L45-1). Sin reserva previa (`arriving`), además, el aviso de la foto (_warn_photo)."""
	property = inputs.get("property")
	if not isinstance(quote, dict) or not applies(property):
		return quote
	declared = uy_tax.RESIDENT if resident else uy_tax.NON_RESIDENT
	out = dict(quote)
	if quote.get("nightly"):
		rates = iva_rates(frappe._dict(inputs), declared)
		if rates is not None:
			out = uy_tax.quote_with_rates(quote, rates)
			out["residence_tax"] = round(flt(out["amount_after_tax"]) - flt(quote["amount_after_tax"]), 2)
			if inputs.get("arriving") and not resident:
				_warn_photo(out, quote, inputs)
	out["residence"] = "resident" if resident else "non_resident"
	if out.get("nightly"):
		first = min(out["nightly"], key=lambda n: str(n.get("date")))
		out["account_tax_rate"] = float(first.get("gst_rate") or 0)
	return out


def _warn_photo(out: dict, quote: dict, inputs: dict) -> None:
	"""81A: a quien llega sin reserva se le hace el check-in enseguida, y sin la foto de su documento extranjero ese check-in
	suma el IVA (D-HR-74, `_copy_missing`). `photo_missing_tax` es cuánto, lo mismo que dirá el check-in
	(`photo_missing_tax`), y `photo_missing_rates`, la tasa de cada noche, para la que vendió una plataforma a su precio. El
	total no cambia: la reserva se guarda con lo declarado, y con la foto no se suma nada."""
	guest = frappe._dict(guest=inputs.get("guest"), **{FIELD: uy_tax.NON_RESIDENT})
	if not _copy_missing(guest, document_country(guest) or "XX"):
		return
	rates = iva_rates(frappe._dict(inputs), uy_tax.RESIDENT)
	taxed = uy_tax.quote_with_rates(quote, rates)
	extra = round(flt(taxed["amount_after_tax"]) - flt(out["amount_after_tax"]), 2)
	if extra >= 0.01:
		out["photo_missing_tax"] = extra
		out["photo_missing_rates"] = [flt(n.get("gst_rate")) for n in taxed["nightly"]]


def _document_taxed_as(res) -> str | None:
	"""Como qué documento factura core las noches del huésped en casa (services/core/config/iva-rules.uy.yaml): extranjero
	con su copia, NON_RESIDENT; uruguayo, o extranjero sin la copia, RESIDENT. None sin el país del documento."""
	country = document_country(res)
	if country is None:
		return None
	copy = connector.has_copy(res, frappe.db.get_value("Guest", res.guest, "id_file"))
	return uy_tax.NON_RESIDENT if country != model.HOME_COUNTRY and copy else uy_tax.RESIDENT


def iva_charged(res) -> bool | None:
	"""Si las noches de la estancia llevan el IVA que paga un residente. None donde ninguno lo paga (fuera de temporada): no
	dice nada del huésped."""
	resident = iva_rates(res, uy_tax.RESIDENT) or {}
	charged = [flt(r.gst_rate) for r in res.held_night_rows() if resident.get(str(getdate(r.stay_date)))]
	return any(charged) if charged else None


def charged_as(res) -> str | None:
	"""Como qué documento se le COBRARON las noches a quien está en el hotel o ya salió: lo que propone su factura (Caja
	Mayor). Al extranjero, el IVA que llevan sus noches donde un residente lo paga: la foto que llega después de la salida no
	lo quita de la cuenta, y la que se borra después (privacidad) no lo pone. Donde ninguno lo paga (fuera de temporada), el
	documento; una foto descartada tras la salida cuenta como tenida. None sin el país del documento ni IVA en la cuenta."""
	country = document_country(res)
	if country == model.HOME_COUNTRY:
		return uy_tax.RESIDENT
	charged = iva_charged(res)
	if charged:
		return uy_tax.RESIDENT
	if country is None:
		return None
	if charged is False:
		return uy_tax.NON_RESIDENT
	if res.status == "Checked Out" and res.get("id_document_discarded"):
		return uy_tax.NON_RESIDENT
	return _document_taxed_as(res)


def quote_stay(quote: dict, res) -> dict:
	"""La cotización con que Kamra vuelve a poner precio a una reserva (Reservation.requote: precios por noche, fechas,
	habitación), con el IVA que tendrá cada noche al guardar: la vista previa, lo que se confirma y lo que queda son el
	mismo total (HR-441). Antes del check-in manda lo declarado, como en `apply`. En casa, las noches que la reserva ya
	tiene conservan el IVA que les puso core y las nuevas llevan el del documento, sin preguntar a core: al cambiar un
	precio el guardado no le pregunta y la noche perdía su IVA. Sin documento, la de Kamra tal cual."""
	if not quote.get("nightly") or not applies(res.property):
		return quote
	at_home = res.get("status") in AT_HOME
	declared = _document_taxed_as(res) if at_home else res.get(FIELD)
	rates = iva_rates(res, declared) if declared in (uy_tax.RESIDENT, uy_tax.NON_RESIDENT) else {}
	if rates is None:
		return quote
	if at_home:
		rates.update({str(getdate(r.stay_date)): Decimal(str(r.gst_rate or 0)) for r in res.get("night_rates") or []})
	return uy_tax.quote_with_rates(quote, rates) if rates else quote


def save_country(guest: str, country: str) -> None:
	"""El país del documento del huésped que recepción indica en el check-in (Guest.uy_document_country): el nombre del
	país o su código ISO; uno que no existe se rechaza. Cambiarlo con el huésped en casa reajusta el IVA de las noches
	que faltan y saca el comprobante que esperaba (fiscal.events.on_guest_update)."""
	value = (country or "").strip()
	name = frappe.db.exists("Country", value) or (
		frappe.db.get_value("Country", {"code": value.lower()}, "name") if len(value) == 2 else None)
	if not name:
		frappe.throw(desk_text(UNKNOWN_COUNTRY).format(country=value))
	doc = frappe.get_doc("Guest", guest)
	nationality = doc.nationality or model.DEMONYM_OF.get(connector._iso(name))  # sin escribir, la del documento (HR-458)
	if doc.get("uy_document_country") != name or doc.nationality != nationality:
		doc.uy_document_country, doc.nationality = name, nationality
		doc.save(ignore_permissions=True)  # HR-470: quien llama (el check-in de Kamra) ya miró el permiso


def require_at_check_in(doc, method=None) -> None:
	"""validate de Reservation (el primero): en Uruguay, el check-in no se hace sin el país del documento del huésped
	(`document_country`): la factura sale en el check-in y nunca supone de dónde es (HR-304, HR-346)."""
	if doc.get("status") != "Checked In" or not applies(doc.get("property")):
		return
	before = doc.get_doc_before_save()
	if before is not None and before.status == "Checked In":
		return
	if document_country(doc) is None:
		frappe.throw(desk_text(CHECK_IN_NEEDS), exc=ResidenceRequiredError)
