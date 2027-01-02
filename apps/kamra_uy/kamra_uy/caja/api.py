"""Caja Mayor: el registro de los movimientos de caja (HR-484; D-HR-153, D-HR-154; kickoff D-SC-1, 3, 8, 9, 10).

El contrato está pinado en el kickoff de Caja Mayor (§4 y su añadido del 13-12); las pantallas (HR-487), la factura
(HR-485), el recibo (HR-489) y el saldado del folio (HR-490) lo leen tal cual.

- `movement_for_reservation` (GET, RES): `{movement: Movement | null, defaults: {...}}`.
- `paid_before` (GET, RES): en una habitación de un grupo, lo cobrado antes en Kamra y si el monto parece incluirlo
  (HR-512); la respuesta de recepción se guarda en `includes_paid`, y la cifra que vio al contestar, en `paid_before`.
- `save_movement` (POST, RES; manual, ADMIN): crea o cambia; uno por reserva, también con dos clics a la vez.
- `delete_movement` (POST, ADMIN): solo un manual que nunca tuvo factura.
- `movement_properties` (GET, ADMIN): los hoteles que admite un manual, `[{name, property_name}]` (L39-1).
- `list_movements` (GET, ADMIN): filtros, página, totales por moneda sobre todo lo filtrado, y las fechas aplicadas.
- `export_movements` (GET, ADMIN): las mismas filas filtradas, enteras, en xlsx o CSV.
- `history` (GET, RES; manual, ADMIN): quién cambió qué y cuándo (Version de Frappe, `track_changes`).

Quién: RES = los papeles de los perfiles del panel con Reservas (Front Desk, Night Auditor) + kamra.authz.ADMIN;
Caja Mayor, solo ADMIN. La cuenta del conserje de IA (`Kamra Agent`) nunca, aunque se le diera otro papel.

`Movement.invoice` y `credit_notes` los lee en vivo de sus filas UY CFE kamra_uy.caja.factura (HR-485); `null` y `[]`
sin factura. Su forma (los campos `invoice_*` de la fila guardan lo mismo, puesto al día por factura.refresh_movement): `{state "pending"|"issued"|"needs_attention", uy_cfe,
cfe_type, serie|null, number|null, invoice_date|null, pdf_url|null, qr_url|null, total "0.00", currency, credited
"0.00", cae|null, dgi_status|null, by_hand bool}`. Si la venta salió en dos facturas (la estancia que cruza el cambio de
IVA, HR-500), además `parts`: cada una con esos mismos campos, `rates`, `missing` (no salió) y `error`. Las reglas que dependen de la factura (D-SC-8: 403 a recepción,
409 `invoice_mismatch`, borrado) ya leen esos campos aquí. `settled` lee las líneas que HR-490 apunta en el folio
(clave `caja:<movimiento>:<folio>:<n>`, con `virtual-card:` delante lo de la tarjeta virtual): vacía hasta que HR-490
salde algo.
"""

from __future__ import annotations

import csv
import io
import json
import random
import re
import time
from functools import wraps

import frappe
from frappe.utils import add_days, cint, cstr, flt, get_fullname, getdate, nowdate

from kamra.authz import ADMIN, assert_property_access, require_roles, restricted_properties
from kamra.lost_race import ATTEMPTS, LOST, retry_lost_race, stay_property
from kamra.reads import reads_only
from kamra_uy.caja import rules
from kamra_uy.caja.rules import DOCTYPE

RES = ("Front Desk", "Night Auditor") + tuple(ADMIN)
# las lecturas del contrato son GET, y también POST: el panel manda todo por POST con la sesión (kamra_uy/puerta.py da
# 405 a un GET con sesión que no esté en su READS). La descarga de la exportación va por GET: está pedida en READS.
READ_METHODS = ["GET", "POST"]
AGENT = "Kamra Agent"
DEFAULT_DAYS = 14  # hoy − 14 … hoy: 15 días con hoy
MAX_PAGE = 500
NO_DELETE_FISCAL = "Un movimiento con un intento de factura no se borra: se guarda su rastro fiscal."
# lo que una persona escribe en el formulario; lo demás (factura, banderas, autor) lo pone el sistema
EDITABLE = ("movement_date", "amount", "currency", "description", "payment_method", "reference", "collection_date",
            "resident", "includes_paid", "paid_before", "virtual_card", "platform_part")
FISCAL = ("amount", "currency", "resident")  # D-SC-8: lo que la factura emitida fija
MONEY_FIELDS = ("amount", "paid_before", "platform_part", "invoice_amount", "invoice_credited")
LIKE_FIELDS = ("m.name", "m.reservation", "m.guest_name", "m.description", "m.reference", "m.payment_method")

# columnas de la exportación (todas las del listado, con la moneda)
EXPORT_COLUMNS = (
	("name", "Número"),
	("movement_date", "Fecha"),
	("reservation", "Reserva"),
	("guest_name", "Cliente"),
	("description", "Descripción"),
	("amount", "Monto"),
	("currency", "Moneda"),
	("payment_method", "Medio de pago"),
	("reference", "Referencia"),
	("collection_date", "Fecha de cobro"),
	("resident", "Residente uruguayo"),
	("invoice_date", "Fecha de facturación"),
	("invoice_serie", "Serie"),
	("invoice_number", "Número de factura"),
	("invoice_mismatch", "La factura no coincide"),  # del plan (D-SC-8)
	("property", "Hotel"),
	("created_by", "Creado por"),
	("created_at", "Creado el"),
)
EXPORT_NAME = "caja-mayor-{date_from}-{date_to}"
YES, NO = "Sí", "No"  # (la bandera en la exportación)


# --- quién --------------------------------------------------------------------------------------------------------

def _roles() -> set:
	return set(frappe.get_roles())


def is_admin() -> bool:
	return frappe.session.user == "Administrator" or bool(set(ADMIN) & _roles())


def _deny_agent() -> None:
	# Administrator tiene todos los papeles en Frappe, también el del conserje: él sí entra
	if frappe.session.user != "Administrator" and AGENT in _roles():
		frappe.throw(rules.NO_AGENT, frappe.PermissionError)


def caja_roles(*roles, scope: dict | None = None):
	"""require_roles de Kamra (papeles + alcance por Property de los argumentos) sin la cuenta del conserje."""
	inner = require_roles(*roles, scope=scope)

	def deco(fn):
		checked = inner(fn)

		@wraps(fn)
		def guarded(*args, **kwargs):
			_deny_agent()
			return checked(*args, **kwargs)

		guarded._kamra_roles = set(checked._kamra_roles) - {AGENT}
		return guarded

	return deco


def _delete_problem(doc) -> str | None:
	"""D-SC-8 (rules.delete_problem) y, además, el rastro fiscal (HR-485): un manual con CUALQUIER fila `UY CFE`
	enlazada, en cualquier estado (también un intento que core rechazó, «Not needed»), no se borra; frappe.delete_doc
	chocaría con el enlace (LinkExistsError) y el rastro se perdería."""
	problem = rules.delete_problem(doc)
	if not problem and doc.name and frappe.db.exists("UY CFE", {"movement": doc.name}):
		problem = NO_DELETE_FISCAL
	return problem


def _require_admin_for(doc_or_values) -> None:
	"""Un manual (sin reserva) es de Caja Mayor: solo ADMIN (D-SC-9)."""
	if not doc_or_values.get("reservation") and not is_admin():
		frappe.throw(rules.ONLY_ADMIN_MANUAL, frappe.PermissionError)


# --- lo que se devuelve -------------------------------------------------------------------------------------------

def _money(value) -> str:
	return f"{flt(value, 2):.2f}"


def _date(value) -> str | None:
	return str(getdate(value)) if value else None


def _stamp(value) -> str | None:
	return str(value).split(".")[0] if value else None


def _settled(name: str, reservation: str | None, currency: str | None) -> list[dict]:
	"""Lo que este movimiento saldó (HR-490), en la cuenta de su reserva o en otra de su grupo (HR-508; solo lectura)."""
	if not reservation:
		return []
	from kamra_uy.caja.saldo import CARD_KEY, KEY

	rows = frappe.db.sql(
		"""SELECT fp.parent AS folio, fp.amount, fp.currency, fp.creation
		   FROM `tabFolio Payment` fp
		   WHERE fp.parenttype = 'Folio' AND (fp.idempotency_key LIKE %(key)s OR fp.idempotency_key LIKE %(card)s)
		   ORDER BY fp.creation ASC, fp.idx ASC""",
		{"key": f"{KEY}{name}:%", "card": f"{CARD_KEY}{name}:%"}, as_dict=True)
	return [{"folio": r.folio, "amount": _money(r.amount), "currency": r.currency or currency, "at": _stamp(r.creation)}
	        for r in rows]


def _reference_amounts(reservation: str, property: str) -> dict | None:
	"""«Total de la reserva» y «Cobrado en Kamra»: la cuenta de la ficha de la reserva (kamra.api.stay_account, las
	mismas reglas que su cajón; una lectura: la proyección del check-out se deshace). De una habitación de un grupo, solo
	lo suyo, también de la última en salir: lo que falta de la cuenta del grupo está en esa cuenta, y al pagarlo por su
	enlace se va a ella (HR-501); con ella alojada o ya salida, `group_owes` dice cuánto falta ahí (HR-508),
	menos lo que ya hay para eso en Caja, como la ficha y la última salida (69F). None si no se puede calcular."""
	from kamra.api import _stay_balance, stay_account
	from kamra.channel_payments import paid_outside_shown

	account = stay_account(reservation, with_group=False)
	if not account:
		return None
	out = {"total": _money(account["total"]), "paid": _money(account["paid"]),
	       "currency": frappe.get_cached_value("Property", property, "currency")}
	if frappe.db.get_value("Reservation", reservation, "group_booking"):
		money = paid_outside_shown({reservation: _stay_balance(reservation)})[reservation]
		# la última en salir la salda con lo suyo: ahí Kamra lo llama `group_part` y, tras lo de Caja, `group_left`
		owes = flt(money.get("group_owes") or money.get("group_left", money.get("group_part")), 2)
		if owes > 0:
			out["group_owes"] = _money(owes)
	return out


def _movement(doc, *, heavy: bool = True) -> dict:
	"""Un movimiento con la forma del contrato. `heavy=False` (las filas del listado): sin `reference_amounts`,
	`resident_charged` ni `settled` (`null` y `[]`); la vista previa de la factura trae el suyo."""
	from kamra_uy.caja import factura  # factura importa este módulo

	admin = is_admin()
	live = rules.live_invoice(doc)
	manual = not doc.reservation
	invoice = factura.invoice_block(doc)  # en vivo desde su UY CFE (HR-485)
	# de una venta en dos facturas (HR-500), una no salió: «Generar factura» pide solo esa
	missing = any(part["missing"] for part in (invoice or {}).get("parts") or [])
	return {
		"name": doc.name,
		"property": doc.property,
		"reservation": doc.reservation or None,
		"guest_name": doc.guest_name or None,
		"movement_date": _date(doc.movement_date),
		"amount": _money(doc.amount),
		"currency": doc.currency,
		"description": doc.description,
		"payment_method": doc.payment_method,
		"reference": doc.reference or None,
		"collection_date": _date(doc.collection_date),
		"resident": doc.resident or None,
		"includes_paid": doc.includes_paid or None,
		"paid_before": _money(doc.paid_before) if flt(doc.paid_before) else None,
		# D-HR-231: lo que recepción dijo que pagó la plataforma («0.00» es una respuesta); null, sin contestar
		"platform_part": _money(doc.platform_part) if doc.platform_said else None,
		"virtual_card": doc.virtual_card or None,  # HR-559: si «Tarjeta», «MO-TO MP» u «Otro» fue la tarjeta virtual
		"resident_charged": _resident_charged_of(doc) if heavy else None,
		"invoice": invoice,
		"invoice_mismatch": bool(cint(doc.invoice_mismatch)),
		"credit_notes": factura.credit_notes_block(doc),
		"had_invoice": bool(cint(doc.had_invoice)),
		# recepción cambia el de su reserva hasta que tiene factura (ni pendiente); ADMIN, todo y siempre (D-SC-8)
		"can_edit_fiscal": admin or (not manual and not live),
		"can_delete": admin and _delete_problem(doc) is None,
		# «Generar factura»: sin factura viva (o falta una de las dos), con monto positivo; los manuales, solo ADMIN (D-SC-4)
		"can_invoice": (admin or not manual) and (not live or missing) and flt(doc.amount, 2) > 0,
		"reference_amounts": _reference_amounts(doc.reservation, doc.property) if heavy and doc.reservation else None,
		"settled": _settled(doc.name, doc.reservation, doc.currency) if heavy else [],
		"created_by": get_fullname(doc.owner),
		"created_at": _stamp(doc.creation),
		"modified_by": get_fullname(doc.modified_by),
		"modified_at": _stamp(doc.modified),
	}


def _resident(res) -> str:
	"""D-SC-6: lo que se propone en «Residente uruguayo», editable hasta facturar: aquello con lo que se COBRÓ.

	- En el hotel o ya salió: como se le cobraron las noches (`residence.charged_as`); el extranjero sin la foto de su
	  documento paga el IVA del residente, «Sí».
	- Antes del check-in: el país del documento; sin él, lo que declaró al reservar, que es con lo que se le cobró el IVA.
	- Cancelada o no presentada: el país del documento. Lo declarado no cuenta: su e-Ticket no necesita el documento.
	Sin nada de eso, «Sí»."""
	from kamra_uy.booking import residence
	from kamra_uy.caja import saldo
	from kamra_uy.fiscal import model
	from kamra_uy.pure import uy_tax

	taxed_as = residence.charged_as(res) if res.status in residence.AT_HOME else None
	if not taxed_as:
		country = residence.document_country(res)
		if country:
			taxed_as = uy_tax.RESIDENT if country == model.HOME_COUNTRY else uy_tax.NON_RESIDENT
		elif res.status not in saldo.ENDED:
			taxed_as = res.get(residence.FIELD)
	return rules.RESIDENT[1] if taxed_as == uy_tax.NON_RESIDENT else rules.RESIDENT[0]


def _resident_charged(res) -> str | None:
	"""Con qué «Residente uruguayo» se COBRÓ la estancia de quien está en el hotel o ya salió, para avisar si el movimiento
	dice otra cosa (se guardó antes del check-in, o lo cambió una persona): nunca lo cambia. None en las demás, y si sus
	noches no lo dicen (fuera de temporada no hay IVA que avisar)."""
	from kamra_uy.booking import residence
	from kamra_uy.pure import uy_tax

	if res.status not in residence.AT_HOME:
		return None
	taxed_as, charged = residence.charged_as(res), residence.iva_charged(res)
	if charged is None or charged != (taxed_as == uy_tax.RESIDENT):
		return None
	return rules.RESIDENT[0] if charged else rules.RESIDENT[1]


def _resident_charged_of(doc) -> str | None:
	"""Lo mismo de un movimiento: None el manual y el que ya tiene factura viva."""
	if not doc.reservation or rules.live_invoice(doc):
		return None
	return _resident_charged(frappe.get_doc("Reservation", doc.reservation))


def _defaults(res) -> dict:
	from kamra.business_date import hotel_today

	return {"property": res.property, "reservation": res.name, "guest_name": rules.guest_name(res) or None,
	        "movement_date": hotel_today(res.property), "description": rules.default_description(res.name),
	        "resident": _resident(res), "resident_charged": _resident_charged(res),
	        "reference_amounts": _reference_amounts(res.name, res.property),
	        "virtual_card_channel": _card_channel(res.name)}


def _card_channel(reservation: str) -> str | None:
	"""HR-559 (D-HR-169): el canal de una reserva cuya tarjeta virtual está por cobrar, si la hay: con una tarjeta u «Otro»,
	el formulario pregunta si fue esa tarjeta antes de guardar (`virtual_card`)."""
	from kamra.channel_payments import VIRTUAL_CARD, card_due

	res = frappe.db.get_value("Reservation", reservation, ["ota_collect", "channel"], as_dict=True)
	if not res or res.ota_collect != VIRTUAL_CARD or card_due(reservation) <= 0.01:
		return None
	return res.channel or "OTA"


# --- la ficha de la reserva ---------------------------------------------------------------------------------------

@frappe.whitelist(methods=READ_METHODS)
@caja_roles(*RES)
@reads_only
def movement_for_reservation(reservation: str):
	"""El movimiento de la reserva (o `null`) y lo que el formulario precarga si no lo hay (añadido del 13-12)."""
	if not frappe.db.exists("Reservation", reservation):
		frappe.throw(rules.NO_RESERVATION.format(name=reservation), frappe.DoesNotExistError)
	res = frappe.get_doc("Reservation", reservation)
	name = frappe.db.get_value(DOCTYPE, {"reservation": reservation})
	return {"movement": _movement(frappe.get_doc(DOCTYPE, name)) if name else None, "defaults": _defaults(res)}


@frappe.whitelist(methods=READ_METHODS)
@caja_roles(*RES)
@reads_only
def paid_before(reservation: str, amount=None, currency=None, movement_date=None, collection_date=None, platform_part=None):
	"""HR-512: en una habitación de un grupo, lo que se cobró en Kamra antes de este movimiento y si el monto parece incluirlo
	(`{paid, currency, includes: "Sí" | "No" | "earlier" | null, earlier}`); `null` si no es de un grupo. Con `paid` a 0 no hay nada
	que preguntar, y la hoja guarda ese «No» (HR-515b). `earlier`, lo que ya incluía antes de cambiarle el monto, si después se
	cobró algo más (HR-515); se guarda como «Sí» con esa cifra. `platform` (D-HR-231): `{name, part}` si una del grupo la cobra
	Airbnb o Despegar, y entonces la hoja pregunta cuánto del monto pagó: `part`, lo contestado (`platform_part` o, con el monto
	guardado, lo guardado), y lo demás de la respuesta habla solo del dinero del huésped; `null` si no hay que preguntarlo."""
	from kamra_uy.caja import saldo

	res = frappe.db.get_value("Reservation", reservation, ["name", "property", "status", "group_booking"], as_dict=True)
	if not res:
		frappe.throw(rules.NO_RESERVATION.format(name=reservation), frappe.DoesNotExistError)
	values = _clean({"amount": amount or "0", "currency": currency, "movement_date": movement_date or nowdate(),
	                 "collection_date": collection_date, "platform_part": platform_part})
	platform = saldo.platform_of(res.name)
	if platform and values["platform_part"] is None:
		saved = frappe.db.get_value(DOCTYPE, {"reservation": res.name}, ["amount", "currency", "platform_said", "platform_part"], as_dict=True)
		if saved and saved.platform_said and flt(saved.amount, 2) == values["amount"] and saved.currency == values["currency"]:
			values["platform_part"] = flt(saved.platform_part, 2)
	part = values["platform_part"] if platform else None
	if part is not None and not 0 <= part <= max(0.0, values["amount"]):
		frappe.throw(rules.PLATFORM_PART.format(platform=platform))
	asked = saldo.asks_includes(res, {**values, "platform_said": int(part is not None), "platform_part": flt(part)})
	return asked and {"platform": platform and {"name": platform, "part": None if part is None else _money(part)},
	                  "paid": _money(asked["paid"]), "includes": asked["includes"],
	                  "earlier": _money(asked["earlier"]) if asked.get("earlier") else None, "currency": frappe.get_cached_value("Property", res.property, "currency")}


# --- guardar y borrar ---------------------------------------------------------------------------------------------

def _uy_properties() -> list[str]:
	"""Las Property de Uruguay que ve el usuario (como /facturas)."""
	from kamra_uy.fiscal import connector

	allowed = restricted_properties()
	names = [p for p in frappe.get_all("Property", pluck="name", order_by="name") if connector.is_uruguay(p)]
	return names if allowed is None else [p for p in names if p in allowed]


@frappe.whitelist(methods=READ_METHODS)
@caja_roles(*ADMIN)
def movement_properties():
	"""Los hoteles que admite un movimiento manual (L39-1): las Property de Uruguay que ve el usuario, con su nombre.
	Con más de una, el formulario pide elegir; con una, la pone save_movement sola."""
	names = _uy_properties()
	labels = dict(frappe.get_all("Property", filters={"name": ["in", names]}, fields=["name", "property_name"],
	                             as_list=True)) if names else {}
	return [{"name": n, "property_name": labels.get(n) or n} for n in names]


def _clean(values: dict) -> dict:
	"""Lo que viene del formulario, recortado y validado en forma (Frappe vuelve a validar al guardar)."""
	out = {}
	for field in EDITABLE + ("reservation", "guest_name", "property"):
		if field not in values:
			continue
		value = values.get(field)
		value = cstr(value).strip() if value is not None else ""
		if field == "amount":
			if not re.fullmatch(r"-?\d+(\.\d{1,2})?", value.replace(",", ".")):
				frappe.throw(rules.BAD_FIELD.format(field="amount", value=value or "-"))
			out[field] = flt(value.replace(",", "."), 2)
			continue
		if field == "platform_part":  # lo que pagó la plataforma; vacío, sin contestar (D-HR-231)
			value = value.replace(",", ".")
			if value and not re.fullmatch(r"-?\d+(\.\d{1,2})?", value):
				frappe.throw(rules.BAD_FIELD.format(field=field, value=value))
			out[field] = flt(value, 2) if value else None
			continue
		if field == "paid_before":  # la cifra que enseñó la hoja (HR-515)
			if value and not re.fullmatch(r"\d+(\.\d{1,2})?", value):
				frappe.throw(rules.BAD_FIELD.format(field=field, value=value))
			out[field] = flt(value, 2)
			continue
		if field in ("movement_date", "collection_date") and value:
			if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
				frappe.throw(rules.BAD_DATE.format(value=value))
		choices = {"currency": rules.CURRENCIES, "payment_method": rules.PAYMENT_METHODS,
		           "resident": rules.RESIDENT, "includes_paid": rules.INCLUDES_PAID,
		           "virtual_card": rules.VIRTUAL_CARD_ANSWERS}.get(field)
		if choices and value and value not in choices:
			frappe.throw(rules.BAD_FIELD.format(field=field, value=value))
		out[field] = value or None
	return out


def _platform_said(clean: dict, doc, reservation: str | None) -> dict:
	"""Lo que recepción dijo que pagó la plataforma, en los dos campos del movimiento (D-HR-231). Sin contestar si no lo dijo o si no
	se pregunta: nadie del grupo cobra por ella, el medio Saldo MP o la tarjeta virtual («Sí»)."""
	from kamra_uy.caja import saldo

	part, now = clean["platform_part"], frappe._dict({**doc.as_dict(), **clean, "reservation": reservation})
	platform = saldo.platform_of(reservation) if part is not None else None
	if not platform or now.payment_method == rules.FROM_KAMRA or saldo._card_money(now):
		return {"platform_said": 0, "platform_part": 0}
	if not 0 <= part <= max(0.0, flt(now.amount, 2)):
		frappe.throw(rules.PLATFORM_PART.format(platform=platform))
	return {"platform_said": 1, "platform_part": part}


def _insert(doc, asked: dict) -> str:
	"""D-SC-3: inserta; si la reserva ya tiene movimiento (otro clic ganó la carrera), devuelve el suyo, nunca un
	segundo. El intento fallido se deshace entero (también el número de la serie que tomó). Si lo pedido (`asked`, lo
	que mandó el formulario) no es lo que ya está guardado, no es el mismo clic: no se guarda nada y se dice cuál tiene
	la reserva (`_same_click`, HR-556).

	Con dos conexiones de verdad (medido en el banco, MariaDB con `innodb_snapshot_isolation`), el clic que pierde no
	llega siempre al «duplicado»: su transacción ya tiene instantánea y, al tomar la serie (o releer con cerrojo) que el
	otro acaba de confirmar, MariaDB responde 1020 «Record has changed since last read» (QueryDeadlockError). Antes del
	INSERT esta petición solo ha leído, así que entonces se deshace la transacción entera y se relee en una nueva, que
	sí ve el movimiento del otro clic."""
	sp = f"caja_insert_{frappe.generate_hash(length=8)}"  # propio: otro guardado en la misma transacción no lo pisa
	messages = len(frappe.local.message_log or [])
	frappe.db.savepoint(sp)
	try:
		doc.insert(ignore_permissions=True)
		return doc.name
	except (frappe.UniqueValidationError, frappe.DuplicateEntryError, frappe.QueryDeadlockError):
		del frappe.local.message_log[messages:]  # «Reserva must be unique» no es para el usuario
		try:
			frappe.db.rollback(save_point=sp)
			existing = frappe.db.get_value(DOCTYPE, {"reservation": doc.reservation}, "name", for_update=True)
		except Exception:  # la base ya deshizo la transacción, o la relectura choca con la instantánea (1020)
			existing = None
		if not existing:
			frappe.db.rollback()
			existing = frappe.db.get_value(DOCTYPE, {"reservation": doc.reservation}, "name")
		if not existing:
			raise
		_same_click(existing, asked)
		return existing


def _same_click(existing: str, asked: dict) -> None:
	"""HR-556: el movimiento que ya tiene la reserva es este mismo clic repetido si lleva lo mismo en cada campo que
	mandó el formulario. Si no (otra pantalla abierta antes de que se guardara el primero, con otro importe), devolverlo
	como guardado haría creer a recepción que quedó apuntado lo suyo: 409 con el que ya hay, sin guardar nada."""
	# lo que el formulario dejó vacío lo pone el servidor al guardar (la descripción por defecto…); la cifra de la hoja,
	# también
	fields = [f for f in asked if f in (*EDITABLE, "platform_said") and f != "paid_before" and (asked[f] or f == "platform_part")]
	row = frappe.db.get_value(DOCTYPE, existing, list(dict.fromkeys(
		["name", "reservation", "property", "amount", "currency", *fields])), as_dict=True)
	if all(flt(row[f], 2) == flt(asked[f], 2) if f in ("amount", "platform_part") else cstr(row[f] or "") == cstr(asked[f] or "")
	       for f in fields):
		return
	from kamra_uy.caja import saldo

	frappe.throw(rules.RESERVATION_HAS_ONE.format(name=row.reservation, movement=row.name,
	                                              amount=saldo._money(row.property, flt(row.amount), row.currency)),
	             rules.CajaConflict)


def _whose(data, *args, **kwargs) -> str | None:
	"""La Property del movimiento que se guarda: la de su reserva o, en uno ya guardado, la suya."""
	values = json.loads(data) if isinstance(data, str) else dict(data or {})
	if values.get("name"):
		return frappe.db.get_value(DOCTYPE, cstr(values["name"]).strip(), "property")
	return stay_property(values["reservation"]) if values.get("reservation") else None


def _leaves_a_trace(fn):
	"""Un movimiento que no se guardó porque la base estaba ocupada (tres choques, o una espera agotada) deja una línea en el
	registro de errores: si recepción cierra la hoja pese al aviso, es lo único que queda (HR-521b). Se escribe cuando ya se
	deshizo todo y se confirma sola. Sin `frappe.log_error`, que añade el formulario entero, con el huésped y la descripción."""
	@wraps(fn)
	def wrapper(data, *args, **kwargs):
		try:
			return fn(data, *args, **kwargs)
		except frappe.ValidationError as refused:
			if isinstance(refused.__context__, LOST):  # lo que dice `retry_lost_race` al rendirse
				try:
					_log_not_saved(json.loads(data) if isinstance(data, str) else dict(data or {}))
				except Exception:  # el aviso a recepción sale igual
					frappe.db.rollback()
			raise
	return wrapper


def _log_not_saved(values: dict) -> None:
	name = cstr(values.get("name")).strip()
	saved = name and frappe.db.get_value(DOCTYPE, name, ["reservation", "amount", "currency"], as_dict=True) or {}
	reservation, amount, currency = (cstr(values.get(f) or saved.get(f)).strip() for f in ("reservation", "amount", "currency"))
	frappe.get_doc({
		"doctype": "Error Log", "method": "kamra_uy: movimiento de Caja Mayor sin guardar",
		"error": f"Reserva {reservation or '-'} · {currency} {amount} · {name or 'nuevo'} · lo guardaba {frappe.session.user}",
	}).insert(ignore_permissions=True)
	frappe.db.commit()


@frappe.whitelist(methods=["POST"])
@caja_roles(*RES)
@_leaves_a_trace
@retry_lost_race(turn=_whose)
def save_movement(data, confirm_mismatch=False):
	"""Crea (sin `name`) o cambia un movimiento. D-SC-8/9: un manual, solo ADMIN; recepción cambia el de su reserva
	hasta que tiene factura (después, 403); ADMIN cambia todo siempre, pero si con factura viva el monto, la moneda o la
	residencia dejan de casar con ella, sin `confirm_mismatch` responde 409 `invoice_mismatch` (en la respuesta, `code`
	y `invoice`); confirmado, guarda y el movimiento queda con `invoice_mismatch`."""
	values = json.loads(data) if isinstance(data, str) else dict(data or {})
	confirm = cint(confirm_mismatch) if not isinstance(confirm_mismatch, str) else confirm_mismatch.lower() in (
		"1", "true", "yes")
	admin = is_admin()
	clean = _clean(values)
	name = cstr(values.get("name")).strip()
	if name:
		doc = frappe.get_doc(DOCTYPE, name, for_update=True)
		assert_property_access(doc.property)
		_require_admin_for(doc)
		if not admin:
			if rules.live_invoice(doc):
				frappe.throw(rules.DESK_WITH_INVOICE, frappe.PermissionError)
			if "reservation" in clean and clean["reservation"] != doc.reservation:
				frappe.throw(rules.DESK_MOVES_RESERVATION, frappe.PermissionError)
	else:
		doc = frappe.new_doc(DOCTYPE)
		_require_admin_for(clean)

	reservation = clean.get("reservation", doc.reservation)
	if reservation:
		if not frappe.db.exists("Reservation", reservation):
			frappe.throw(rules.NO_RESERVATION.format(name=reservation), frappe.DoesNotExistError)
		assert_property_access(frappe.db.get_value("Reservation", reservation, "property"))
		clean.pop("property", None)  # la de la reserva (el controlador la pone)
		clean.pop("guest_name", None)  # el huésped de la reserva
	else:
		_require_admin_for({"reservation": None})
		choices = _uy_properties()
		wanted = clean.pop("property", None) or doc.property
		if wanted:
			assert_property_access(wanted)
			if wanted not in choices:
				frappe.throw(rules.NEEDS_PROPERTY)
		elif len(choices) == 1:
			wanted = choices[0]
		clean["property"] = wanted

	before = {f: doc.get(f) for f in FISCAL}
	method = doc.payment_method
	was = None if doc.is_new() else (doc.reservation, doc.currency, flt(doc.amount, 2))
	said, told = (cstr(doc.includes_paid), flt(doc.paid_before, 2)), (cint(doc.platform_said), flt(doc.platform_part, 2))
	if "platform_part" in clean:
		clean.update(_platform_said(clean, doc, reservation))
	if "includes_paid" in clean:
		clean.setdefault("paid_before", 0)  # otra respuesta: la cifra de la anterior ya no vale
	doc.update(clean)
	if reservation is None or "reservation" in clean:
		doc.reservation = reservation or None
	if "platform_part" not in clean and was != (doc.reservation, doc.currency, flt(doc.amount, 2)):
		doc.platform_said, doc.platform_part = 0, 0  # otro monto: lo contestado para el de antes no vale (D-HR-231)
	if reservation and doc.includes_paid and "paid_before" in values and (
			doc.is_new() or before["currency"] != doc.currency or flt(before["amount"], 2) != flt(doc.amount, 2)):
		from kamra_uy.caja import saldo

		saldo.platform_came_meanwhile(doc)
	# HR-559 (D-HR-169): una tarjeta u «Otro» con la tarjeta virtual por cobrar no se guarda sin decir si fue ella
	if reservation and doc.payment_method not in rules.GUESTS_OWN and not doc.virtual_card and (
			doc.is_new() or method != doc.payment_method or "virtual_card" in clean) and (
			channel := _card_channel(reservation)):
		frappe.local.response["code"] = "virtual_card_ask"
		frappe.throw(rules.ASK_VIRTUAL_CARD.format(channel=channel))
	# lo que debía la reserva cuando se puso el monto (68J): se mira después de confirmar; hasta entonces, como antes
	due_now = bool(doc.reservation) and was != (doc.reservation, doc.currency, flt(doc.amount, 2))
	if due_now or not doc.reservation:
		doc.stay_due, doc.stay_due_set = 0, 0
	if was and flt(doc.given_back) and was != (doc.reservation, doc.currency, flt(doc.amount, 2)):
		from kamra_uy.caja import saldo

		saldo.lowered_by_hand(doc, *was)
	if not doc.is_new() and rules.live_invoice(doc) and not confirm:
		changed = any(cstr(before[f]) != cstr(doc.get(f)) if f != "amount" else
		              flt(before[f], 2) != flt(doc.get(f), 2) for f in FISCAL)
		if changed and rules.mismatch(doc):
			frappe.local.response["code"] = "invoice_mismatch"
			frappe.local.response["invoice"] = _movement(doc, heavy=False)["invoice"]
			frappe.throw(rules.INVOICE_MISMATCH, rules.InvoiceMismatch)

	if doc.is_new() and doc.reservation:
		saved = _insert(doc, clean)
	elif doc.is_new():
		doc.insert(ignore_permissions=True)
		saved = doc.name
	else:
		try:
			doc.save(ignore_permissions=True)
		except frappe.UniqueValidationError:
			frappe.throw(rules.RESERVATION_TAKEN.format(name=doc.reservation), rules.CajaConflict)
		saved = doc.name
		# lo que cuenta de él cambió: puede que lo que ya pagó por el grupo no le alcance (HR-515). Marcado hasta que se mire
		if doc.reservation and any(map(doc.has_value_changed, (
				"amount", "currency", "payment_method", "includes_paid", "paid_before", "platform_said", "platform_part"))) and frappe.db.get_value(
				"Reservation", doc.reservation, "group_booking"):
			doc.db_set("recheck_group", 1, update_modified=False)
	movement = frappe.get_doc(DOCTYPE, saved)
	if movement.reservation:
		_settle_saved(movement)  # en la misma transacción: si choca, se repite entero o no se guarda nada (HR-521)
	# confirmado antes de leer la cuenta de la reserva: su proyección, si choca, ya no se lleva el cambio
	frappe.db.commit()
	told = movement.reservation and told != (cint(movement.platform_said), flt(movement.platform_part, 2))
	answered = told or movement.reservation and said != (cstr(movement.includes_paid), flt(movement.paid_before, 2))
	if due_now or answered:
		from kamra_uy.caja import saldo

		# de una que ya salió, también con el monto cambiado: con «Sí», nuevo o de antes, lo que no le alcanza se pide (97G); y con
		# cualquier respuesta, si en el grupo se sabe de cada movimiento cuánto pagó la plataforma (104A, D-HR-231)
		gone = due_now and was and was[0] == movement.reservation \
			and frappe.db.get_value("Reservation", movement.reservation, "status") == saldo.GONE and (
				answered or movement.includes_paid == rules.YES
				or saldo.all_said(frappe.db.get_value("Reservation", movement.reservation, "group_booking")))
		saldo.note_stay_due(movement, answered=bool(gone or not due_now), told=bool(told))
	return _read_saved(movement)


def _read_saved(movement) -> dict:
	"""El movimiento recién guardado, con los importes de su reserva. Esa lectura prueba la salida y la deshace, así que puede
	chocar con una de verdad: se repite, y si sigue chocando responde sin esos importes (HR-508b)."""
	messages = len(frappe.local.message_log or [])
	for attempt in range(1, ATTEMPTS + 1):
		try:
			return _movement(movement)
		except LOST as e:
			frappe.db.rollback()
			del frappe.local.message_log[messages:]
			if isinstance(e, frappe.QueryTimeoutError):
				break
			time.sleep(random.uniform(0.02, 0.08) * attempt)
	return {**_movement(movement, heavy=False), "resident_charged": _resident_charged_of(movement),
	        "settled": _settled(movement.name, movement.reservation, movement.currency)}


def _settle_saved(movement) -> None:
	"""Lo que salda un movimiento recién guardado cuya reserva ya no pasa por el check-out."""
	from kamra_uy.caja import saldo

	saldo.keep_rate(movement)  # su cotización, guardada ya: si no, las pantallas y la salida daban otra cifra (HR-553m)
	res = frappe.db.get_value("Reservation", movement.reservation, ["name", "status", "group_booking"], as_dict=True)
	saldo.platform_fees(res.group_booking)  # el cargo de una de Airbnb cancelada, si se sabe cuánto pagó: antes que nada (D-HR-231)
	if movement.recheck_group and res.group_booking:
		# con lo devuelto con su nota aún apuntado, como al hacerla: cambiar el medio de pago no deja debiendo la cuenta (74D)
		saldo.give_back(res, noted=res.status == saldo.GONE and saldo.given_back(movement) > saldo.CENT)
	if res.status in saldo.ENDED:  # HR-490: una Cancelada o No Show no pasa por el check-out: aquí salda su penalidad pendiente
		saldo.settle(res.name)
	else:  # la tarjeta virtual de una que ya salió, suya o de otra de su grupo (94A, 95A)
		saldo.card_after_leaving(res.name, movement)
	if res.group_booking and res.status in (saldo.GONE, *saldo.ENDED):
		saldo.pay_late(res)  # HR-508: su salida ya pasó; lo que pagó por el grupo se apunta aquí


@frappe.whitelist(methods=["POST"])
@caja_roles(*RES, scope={"movement": DOCTYPE})
def answer_virtual_card(movement: str, card):
	"""HR-559 (D-HR-169): lo que contesta recepción en la ficha sobre un movimiento con una tarjeta u «Otro» guardado sin
	decir si fue la tarjeta virtual de la plataforma: «Sí» (`card` 1), esa tarjeta, cobrada en el POS (HR-507b); «No», la
	tarjeta del huésped, dinero suyo (D-HR-170). No es un dato fiscal: se contesta también con factura. Lo que el movimiento
	salda con eso, como al guardarlo."""
	doc = frappe.get_doc(DOCTYPE, movement, for_update=True)
	assert_property_access(doc.property)
	if not doc.reservation or doc.payment_method in rules.GUESTS_OWN:
		frappe.throw(rules.NO_ASK_VIRTUAL_CARD)
	doc.virtual_card = rules.YES if cint(card) else rules.NO
	doc.save(ignore_permissions=True)
	_settle_saved(doc)
	frappe.db.commit()
	return _read_saved(doc)


@frappe.whitelist(methods=["POST"])
@caja_roles(*RES, scope={"movement": DOCTYPE})
def given_back(movement: str, undo=0):
	"""HR-553b (D-HR-170): recepción apunta en la ficha que ya le devolvió al huésped su dinero de Caja Mayor que la reserva
	decía «se le devuelven», con la tarjeta virtual ya cobrada: guarda cuánto (en la moneda del movimiento), quién y cuándo,
	y desde entonces ni la ficha, ni «Hoy», ni la salida lo piden. `undo` lo deshace. Nada se devuelve solo: esto solo
	apunta lo que hizo recepción. No es un dato fiscal (la nota de crédito, si hay factura, la hace el administrador). Vale
	también, sin tarjeta virtual, para lo que queda de una reserva cancelada o no presentada, todo o parte (74A)."""
	from frappe.utils import now_datetime
	from kamra.api import _stay_balance
	from kamra.channel_payments import collection
	from kamra.reservation_state import paid_outside_bills_of

	from kamra_uy.caja import saldo

	doc = frappe.get_doc(DOCTYPE, movement, for_update=True)
	assert_property_access(doc.property)
	if cint(undo):
		doc.given_back, doc.given_back_by, doc.given_back_on = 0, None, None
	else:
		res = frappe.get_doc("Reservation", doc.reservation) if doc.reservation else None
		told = (collection(res, _stay_balance(res.name)) or {}).get("outside_back") if res else None
		got = paid_outside_bills_of([res.name]).get(res.name) or {} if res else {}
		if not told or told.get("movement") != doc.name:
			if not (left := saldo.to_return(doc)):
				frappe.throw(rules.NOTHING_TO_GIVE_BACK, rules.CajaConflict)
			for name, amount in left:
				row = doc if name == doc.name else frappe.get_doc(DOCTYPE, name, for_update=True)
				row.given_back = min(flt(row.amount), round(saldo.given_back(row) + amount, 2))
				row.given_back_by, row.given_back_on = frappe.session.user, now_datetime()
				row.save(ignore_permissions=True)
			frappe.db.commit()
			return _read_saved(doc)
		# lo devuelto tras esto, con lo que leyó la ficha (`given`, lo de antes que ella vio), nunca sobre lo que otra
		# pulsación apuntó entre medias: dos a la vez, lo apunta una (`doc`, leído con el cerrojo); nunca más que el monto
		given = min(flt(doc.amount), round(flt(got.get("given")) + flt(told["amount"]) * (flt(got.get("per")) or 1.0), 2))
		if given <= flt(doc.given_back) + saldo.CENT:
			frappe.throw(rules.NOTHING_TO_GIVE_BACK, rules.CajaConflict)
		doc.given_back = given
		doc.given_back_by, doc.given_back_on = frappe.session.user, now_datetime()
	doc.save(ignore_permissions=True)
	frappe.db.commit()
	return _read_saved(doc)


@frappe.whitelist(methods=["POST"])
@caja_roles(*ADMIN, scope={"name": DOCTYPE})
def delete_movement(name: str):
	"""Borra un manual que nunca tuvo factura ni un intento de ella; los de reserva y los demás, 409 (D-SC-8)."""
	doc = frappe.get_doc(DOCTYPE, name, for_update=True)
	problem = _delete_problem(doc)
	if problem:
		frappe.throw(problem, rules.CajaConflict)
	frappe.delete_doc(DOCTYPE, name, ignore_permissions=True)  # on_trash lo vuelve a comprobar
	return {"ok": True}


# --- Caja Mayor: listado y exportación ----------------------------------------------------------------------------

def _range(date_from: str | None, date_to: str | None) -> tuple[str, str]:
	"""Las fechas aplicadas: con las dos vacías, hoy − 14 … hoy en el día del hotel; con una sola, la otra a 14 días."""
	for value in (date_from, date_to):
		if value and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", cstr(value)):
			frappe.throw(rules.BAD_DATE.format(value=value))
	if date_from and date_to:
		return str(date_from), str(date_to)
	if date_to:
		return str(add_days(date_to, -DEFAULT_DAYS)), str(date_to)
	if date_from:
		return str(date_from), str(add_days(date_from, DEFAULT_DAYS))
	from kamra.business_date import hotel_today

	props = _uy_properties()
	today = hotel_today(props[0] if props else None)
	return str(add_days(today, -DEFAULT_DAYS)), str(today)


def _like(q: str) -> str:
	return "%" + q.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _uy_amount(q: str) -> str | None:
	"""Un importe escrito a la uruguaya (miles con punto, decimales con coma), como lo guarda la base: «12.000,00» →
	«12000.00», «12.000» → «12000», «1500,50» → «1500.50». Lo demás, None (se busca tal cual)."""
	if re.fullmatch(r"-?\d{1,3}(\.\d{3})+(,\d{1,2})?|-?\d+,\d{1,2}", q):
		return q.replace(".", "").replace(",", ".")
	return None


def _where(date_from: str, date_to: str, q, payment_method, currency) -> tuple[str, dict]:
	sql = ["m.movement_date BETWEEN %(date_from)s AND %(date_to)s"]
	args = {"date_from": date_from, "date_to": date_to}
	allowed = restricted_properties()
	if allowed is not None:
		sql.append("m.property IN %(props)s" if allowed else "1=0")
		args["props"] = tuple(sorted(allowed)) or ("",)
	if payment_method:
		sql.append("m.payment_method = %(payment_method)s")
		args["payment_method"] = payment_method
	if currency:
		sql.append("m.currency = %(currency)s")
		args["currency"] = currency
	q = cstr(q).strip()
	if q:
		texts = [f"LOWER(IFNULL({f}, '')) LIKE %(q)s" for f in LIKE_FIELDS]
		texts.append("CAST(ROUND(m.amount, 2) AS CHAR) LIKE %(q)s")  # el monto como texto: 350.00
		uy = _uy_amount(q)
		if uy:  # L39X-3: escrito a la uruguaya («12.000», «12.000,00», «1500,50»)
			texts.append("CAST(ROUND(m.amount, 2) AS CHAR) LIKE %(q_amount)s")
			args["q_amount"] = _like(uy)
		texts.append("LOWER(CONCAT(IFNULL(m.invoice_serie, ''), '-', IFNULL(m.invoice_number, ''))) LIKE %(q)s")
		sql.append("(" + " OR ".join(texts) + ")")
		args["q"] = _like(q)
	return " AND ".join(sql), args


def _filtered(date_from, date_to, q, payment_method, currency, start: int = 0, page_length: int | None = None):
	date_from, date_to = _range(date_from, date_to)
	where, args = _where(date_from, date_to, q, payment_method, currency)
	limit = ""
	if page_length is not None:
		args["start"], args["page_length"] = max(0, cint(start)), min(max(1, cint(page_length)), MAX_PAGE)
		limit = " LIMIT %(start)s, %(page_length)s"
	names = frappe.db.sql(f"""SELECT m.name FROM `tab{DOCTYPE}` m WHERE {where}
	                          ORDER BY m.movement_date DESC, m.creation DESC{limit}""", args, pluck=True)
	return date_from, date_to, where, args, names


@frappe.whitelist(methods=READ_METHODS)
@caja_roles(*ADMIN)
def list_movements(date_from=None, date_to=None, q=None, payment_method=None, currency=None, start=0,
                   page_length=100):
	"""Caja Mayor: la página pedida, en orden de fecha (la más nueva primero), el total de filas y la suma por moneda
	de TODO lo filtrado (nunca convertida), con las fechas que aplicó."""
	date_from, date_to, where, args, names = _filtered(date_from, date_to, q, payment_method, currency, start,
	                                                   page_length)
	count = frappe.db.sql(f"SELECT COUNT(*) FROM `tab{DOCTYPE}` m WHERE {where}", args)[0][0]
	sums = dict(frappe.db.sql(f"""SELECT m.currency, SUM(m.amount) FROM `tab{DOCTYPE}` m WHERE {where}
	                             GROUP BY m.currency""", args))
	return {"rows": [_movement(frappe.get_doc(DOCTYPE, n), heavy=False) for n in names], "count": cint(count),
	        "totals": {c: _money(sums.get(c) or 0) for c in rules.CURRENCIES},
	        "date_from": date_from, "date_to": date_to}


def _export_invoices(parts: list[dict]) -> dict:
	"""Las dos facturas de una venta (HR-500) en la fila de su movimiento: una sola fila, así el monto no se repite."""
	from kamra_uy.caja.factura import AND, NO_NUMBER_YET

	def distinct(key: str) -> str | None:
		return AND.join(sorted({p[key] for p in parts if p[key]})) or None

	number = AND.join(p["number"] or NO_NUMBER_YET for p in parts) if any(p["number"] for p in parts) else None
	return {"invoice_date": distinct("invoice_date"), "invoice_serie": distinct("serie"), "invoice_number": number}


def _export_value(row: dict, field: str):
	if field == "invoice_mismatch":
		return YES if row[field] else NO
	return row.get(field)


def _csv_cell(value) -> str:
	"""RFC 4180, y contra la inyección de fórmulas en una planilla un texto que empieza por = + - @ (o tabulador o
	retorno) va precedido de ' (como core/src/fiscal/cfe/csv.ts); un número (-120,00) queda número."""
	text = cstr(value) if value is not None else ""
	if re.match(r"[=+\-@\t\r]", text) and not re.fullmatch(r"-?\d+([.,]\d+)?", text):
		text = "'" + text
	return text


@frappe.whitelist(methods=READ_METHODS)
@caja_roles(*ADMIN)
def export_movements(fmt="xlsx", date_from=None, date_to=None, q=None, payment_method=None, currency=None):
	"""Todas las filas que el listado filtra (sin página), con todas sus columnas y la moneda: xlsx o CSV (UTF-8 con
	BOM para Excel, RFC 4180, fin de línea CRLF). El CSV, como lo abre con doble clic un Excel en la configuración
	regional de Uruguay: separador `;` y el monto con coma decimal y sin separador de miles (1234,50)."""
	if fmt not in ("xlsx", "csv"):
		frappe.throw(rules.BAD_FIELD.format(field="fmt", value=fmt))
	date_from, date_to, _where_sql, _args, names = _filtered(date_from, date_to, q, payment_method, currency)
	header = [label for _field, label in EXPORT_COLUMNS]
	body = []
	for n in names:
		doc = frappe.get_doc(DOCTYPE, n)
		row = {**_movement(doc, heavy=False), "invoice_date": _date(doc.invoice_date),
		       "invoice_serie": doc.invoice_serie or None, "invoice_number": doc.invoice_number or None}
		if (row["invoice"] or {}).get("parts"):
			row.update(_export_invoices(row["invoice"]["parts"]))
		body.append([_export_value(row, field) for field, _label in EXPORT_COLUMNS])
	filename = EXPORT_NAME.format(date_from=date_from, date_to=date_to)
	from frappe.desk.utils import provide_binary_file

	if fmt == "xlsx":
		from frappe.utils.xlsxutils import make_xlsx

		amount = [f for f, _l in EXPORT_COLUMNS].index("amount")
		for line in body:
			line[amount] = flt(line[amount], 2)  # número en la planilla (se suma)
		provide_binary_file(filename, "xlsx", make_xlsx([header, *body], "Caja Mayor").getvalue())
		return
	amount = [f for f, _l in EXPORT_COLUMNS].index("amount")
	for line in body:
		line[amount] = _money(line[amount]).replace(".", ",")
	out = io.StringIO()
	writer = csv.writer(out, delimiter=";", lineterminator="\r\n", quoting=csv.QUOTE_MINIMAL)
	for line in [header, *body]:
		writer.writerow([_csv_cell(v) for v in line])
	provide_binary_file(filename, "csv", ("﻿" + out.getvalue()).encode("utf-8"))


# --- historial ----------------------------------------------------------------------------------------------------

def _plain(field: str, value):
	"""Version guarda los importes formateados («$ 1,234.50», con el símbolo que Frappe adivina): aquí, «1234.50»."""
	if field not in MONEY_FIELDS or not isinstance(value, str) or not value.strip():
		return value
	from frappe.utils import get_number_format

	fmt = get_number_format()  # Frappe 16: un NumberFormat
	decimal, group = fmt.decimal_separator, fmt.thousands_separator
	digits = re.sub(r"[^0-9\-" + re.escape(decimal) + "]", "", value.replace(group, "") if group else value)
	return _money(digits.replace(decimal, ".")) if re.fullmatch(r"-?\d+(\.\d+)?", digits.replace(decimal, ".")) else value


@frappe.whitelist(methods=READ_METHODS)
@caja_roles(*RES, scope={"name": DOCTYPE})
def history(name: str):
	"""«Cambios» de la ficha (D-SC-10): de lo más nuevo a lo más viejo, quién, cuándo y cada campo antes → después."""
	doc = frappe.get_doc(DOCTYPE, name)
	_require_admin_for(doc)
	out = []
	for v in frappe.get_all("Version", filters={"ref_doctype": DOCTYPE, "docname": name},
	                        fields=["owner", "creation", "data"], order_by="creation desc, name desc"):
		try:
			data = json.loads(v.data or "{}")
		except ValueError:
			continue
		changes = [{"field": f, "from": _plain(f, old), "to": _plain(f, new)} for f, old, new in data.get("changed") or []]
		if told := next((c for c in changes if c["field"] == "platform_said"), None):  # contestado o quitado: 0 no es «sin contestar»
			part = next((c for c in changes if c["field"] == "platform_part"), None) or {"from": "0.00", "to": "0.00"}
			changes = [c for c in changes if c["field"] not in ("platform_said", "platform_part")] + [{
				"field": "platform_part", "from": part["from"] if cint(told["from"]) else None, "to": part["to"] if cint(told["to"]) else None}]
		if changes:
			out.append({"at": _stamp(v.creation), "by": get_fullname(v.owner), "changes": changes})
	return out
