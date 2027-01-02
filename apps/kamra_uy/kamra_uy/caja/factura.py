"""Caja Mayor: «Generar factura» y la nota de crédito de un movimiento (HR-485; D-HR-153, D-HR-154, D-HR-74, D-HR-46;
kickoff D-SC-4 a D-SC-7 y D-SC-12).

La factura sale cuando el dueño (o recepción, en la ficha de la reserva) pulsa «Generar factura», por todo lo cobrado por
la estancia, una sola vez, con el IVA dentro (D-HR-163/164): el importe puesto a mano en el movimiento más lo cobrado en
Kamra que no incluye, menos lo que se devuelve (`caja/venta.py`). El contrato está pinado en el kickoff de Caja Mayor (§4 y su añadido del 13-12):

- `preview(name, buyer?, issue_date?)` (RES; manual, ADMIN): el tipo de comprobante, las líneas con su tasa, el comprador y lo que la
  ley pide de él y falta (`needs`), para el modal de confirmación.
- `generate(name, buyer?, mail_to?, issue_date?)` (RES; manual, ADMIN): pide el CFE a core. 409 si ya tiene factura viva; 422 con `needs` si falta
  un dato del comprador que la ley pide. Si core no contesta, la fila queda «Pending» y la manda el barrido
  (fiscal/sync.py).
- `send_mail(uy_cfe, email)` (RES; manual, ADMIN): manda por correo una factura ya emitida, o cambia a quién irá (101B; la
  que lleva `mail_to` sale sola: fiscal/envio.py).
- `record_manual(uy_cfe, serie, number, issued_at, unverified_ok?)` (ADMIN, 71G): el puente sin Gsoft (D-HR-46), el número que dio el portal de Factura Express (fiscal.api.record_manual).
- la estancia que cruza el cambio de IVA sale en DOS facturas (D-HR-57, HR-500): core no las emite juntas (422
  `split_required`) y `_split` hace de la fila pedida una por parte, cada una con su número, su estado y sus notas. Las
  partes llevan en `task` la fila pedida; `invoice.parts` las enseña, y el movimiento las cuenta como una sola venta.
- `credit_note(name, amount, reason, guest_in_hand?, notes_seen?)` (ADMIN): la nota de crédito de core (102/112/122) por `amount` ≤ lo facturado vivo
  (`invoice.total − invoice.credited`), repartida entre las líneas de la factura en proporción, con el motivo.

Las filas UY CFE de un movimiento llevan `movement` y `purpose = "Movement"` y NO llevan `reservation`: el conector de la
reserva (`connector.covered`, la conciliación, /facturas por reserva) no las cuenta. `folio` en core = el movimiento
(`CM-00001`); `invoice_number` = `CM-00001-F1`, `-F2`… (una por original); la de la nota, `CM-00001-NC1`…; la
`Idempotency-Key`, `caja:CM-00001:F1` / `caja:CM-00001:NC1` (D-SC-5).

Después del aviso de core (`fiscal.webhook`, por `core_cfe_id`), la API del movimiento lee la factura EN VIVO de sus filas
UY CFE (`invoice_block`, `credit_notes_block`): el aviso escribe la fila con `frappe.db.set_value`, que no despierta a
ningún controlador. Los campos `invoice_*` guardados en el movimiento (el buscador y la exportación de Caja Mayor) los
pone al día `refresh_movement`: al emitir, al apuntar a mano, al pedir la nota y en cada barrido.
"""

from __future__ import annotations

import inspect
import json
import re
from datetime import date
from decimal import Decimal

import frappe
from frappe.core.doctype.file.utils import attach_files_to_document
from frappe.rate_limiter import rate_limit
from frappe.utils import cint, cstr, flt, get_first_day, getdate, now_datetime

from kamra.authz import ADMIN, act_as, assert_property_access
from kamra.lost_race import property_of, retry_lost_race
from kamra.reads import reads_only
from kamra_uy.caja import rules, saldo, venta
from kamra_uy.caja.api import RES, READ_METHODS, _money, _movement, _reference_amounts, _require_admin_for, _resident_charged_of, caja_roles, is_admin
from kamra_uy.caja.rules import DOCTYPE
from kamra_uy.core.client import CoreError
from kamra_uy.fiscal import agency, connector, envio, forfeit, fx, model, texts

CFE = connector.DOCTYPE
CREDIT_CHILD = "UY Cash Movement Credit Note"
PURPOSE = "Movement"
# El domicilio del comprador (HR-495): calle y número, ciudad, provincia y país (ISO 2), con lo que admite cada uno el CFE
# (Formato de los CFE v25-2, A-C64 a A-C66.1) y el `buyer.address` de core.
ADDRESS_MAX = {"address": 70, "city": 30, "state": 30, "address_country": 2}
BUYER_KEYS = ("name", "doc_type", "doc", "country", "rut", *ADDRESS_MAX)
DOC_TYPES = ("ci", "rut", "dni", "passport", "nife", "nie", "other")  # CfeBuyer.doc_type de core
YES, NO = rules.RESIDENT
# «No» sin el país del documento todavía: solo para la vista previa (determineIva decide la residencia por
# `document.country`, y cualquier país que no sea UY es no residente). `generate` pide el país antes (`needs`).
UNKNOWN_FOREIGN = "ZZ"
# El tope del e-Ticket sin identificar al receptor (Tabla E), para que el modal pida el documento ANTES de emitir: lo da
# core (connector.eticket_threshold, HR-545), de su services/core/config/cfe.uy.yaml, sin copia aquí. Quien decide es
# core, y su 422 en /body/buyer/doc_number también vuelve como `needs`.
# El comprobante de un huésped extranjero sin RUT (exportación de servicios): "e-factura-exportacion", que lleva su
# domicilio entero, o "e-ticket", que no pide nada más. Copia de `export_consumer` de services/core/config/cfe.uy.yaml:
# MISMO VALOR que allí, cambiados los dos en el mismo commit; quien decide es core. Espera la respuesta del contador.
EXPORT_INVOICE = "e-factura-exportacion"
EXPORT_CONSUMER_TYPE = "e-factura-exportacion"
# D-HR-57 (HR-500): las noches exentas en una factura y las demás en otra. Copia de `exempt_mix: split` de
# services/core/config/cfe.uy.yaml, para que el modal diga ANTES de emitir cuántas salen: si cambia allí, cambia aquí (lo
# vigila tests/unit/fiscal/test_wiring.py). Quien parte de verdad es core.
EXEMPT_MIX = "split"
EXEMPT_CATEGORY, TAXED_CATEGORIES = "exempt", ("minimum", "basic")
AND = " y "  # «A-123 y A-124»: las dos facturas de un movimiento, en un solo dato
NO_NUMBER_YET = "pendiente"
TOTAL_ROOM_KIND, FORFEIT_KIND = "room", "forfeit"
STAY_FEES = ("Cleaning Fee", "Pet Charge")  # los cargos únicos de la estancia (kamra.folio.stay_fees)
FULL_TOLERANCE = Decimal("0.005")

LINE_RESERVATION = "Alojamiento · Reserva {reservation}"  # D-SC-6 (sale en el CFE)
LINE_MANUAL = "Alojamiento"  # un manual sin descripción (sale en el CFE)
ALREADY_INVOICED = "El movimiento ya tiene factura: para corregirla, primero una nota de crédito."
ALL_GOES_BACK = "Todo lo cobrado por esta estadía se devuelve: no hay nada que facturar."
NOT_POSITIVE = "Solo se factura un movimiento con monto mayor que 0."
NEEDS_RESIDENT = "Indique en el movimiento si es «Residente uruguayo» antes de facturar."
NEEDS_BUYER = "Faltan datos del comprador que la ley pide para esta factura."
# lo más atrás que se puede fechar una factura: desde el día 1 de tantos meses antes del de hoy. Es del hotel, no de la DGI
# (que no pone tope hacia atrás): el fundador puede cambiarlo, aquí y solo aquí (112D)
ISSUE_MONTHS_BACK = 1
BAD_ISSUE_DATE = "La fecha de la factura tiene que estar entre el {oldest} y el {today}."
SPLIT_REFUSED = ("El servicio de facturación pide partir esta factura en dos comprobantes; no se emitió. "
                 "Avise a Finanzas.")  # D-SC-6 (no se parte solo)
NO_LIVE_INVOICE = "El movimiento no tiene una factura viva que acreditar."
NOTE_NOT_YET = "La factura todavía no salió: la nota de crédito se pide cuando salga."
NOTE_SINCE = "Ya se hizo otra nota de crédito de esta factura hace un momento. Revísela antes de hacer otra."
BAD_NOTE_AMOUNT = "El importe de la nota de crédito tiene que ser mayor que 0 y como mucho {live} {currency}."
NOTE_ASKS = "De estos {amount} {currency}, ¿cuánto se le devolvió al huésped en mano?"
NOTE_ASKS_BESIDES = ("Ya hay {recorded} {currency} apuntados como devueltos al huésped. De estos {amount} {currency}, ¿cuánto se le "
                     "devolvió además de eso?")
BAD_IN_HAND = "Lo devuelto al huésped en mano tiene que ser entre 0 y {top} {currency}."
NEEDS_REASON = "Escriba el motivo de la nota de crédito."
NOT_A_MOVEMENT_CFE = "Ese comprobante no es de un movimiento de Caja Mayor."
UNKNOWN_TYPE = "Todavía no se sabe el tipo de este comprobante: se podrá apuntar cuando el servicio lo decida."
WAITS_FOR_ORIGINAL = "La nota de crédito espera a que salga su factura."
NEVER_ISSUED = ("Esta factura no llegó a emitirse: no lleva nota de crédito. Corrija los datos y use «Generar "
                "factura».")
CORE_DOWN = ("El servicio de facturación no contesta: no se puede calcular el IVA ahora. La factura se puede emitir igual "
             "y sale sola cuando vuelva.")


class NeedsBuyer(frappe.ValidationError):
	"""Falta un dato del comprador que la ley pide (422; en la respuesta, `needs`)."""

	http_status_code = 422


class Unprocessable(frappe.ValidationError):
	http_status_code = 422


class CoreDown(frappe.ValidationError):
	"""La vista previa necesita a core (las tasas): sin él, 503; «Emitir factura» sí funciona y sale sola al volver."""

	http_status_code = 503


def _retryable(error: CoreError) -> bool:
	"""Lo que se arregla reintentando (como connector.process_reservation): core no contesta, la clave sin permiso."""
	return error.retryable or error.status is None or error.status in connector.KEY_REFUSED


class WaitingForOriginal(connector.ResidenceMissingError):
	"""La nota de crédito no sale hasta que su factura llegue a core: la fila espera «Pending», sin pasar a Finanzas."""


# --- la factura, leída de sus filas UY CFE ------------------------------------------------------------------------

def _state(row) -> str:
	if row.get("status") == "Needs attention" or row.get("core_status") == "rejected":
		return "needs_attention"
	if row.get("status") == "Sent" and row.get("core_status") == "issued":
		return "issued"
	return "pending"


def _dead(row) -> bool:
	"""Una factura que core nunca emitió y ya no va a salir sola: parada («Needs attention») sin CFE en core, o rechazada.
	No está viva (ni bloquea «Generar factura» ni lleva nota de crédito); la siguiente la retira y sale con el número
	siguiente."""
	return (row.kind == "Original" and _state(row) == "needs_attention"
	        and (not row.get("core_cfe_id") or row.get("core_status") == "rejected"))


def _dated(row) -> str | None:
	"""La fecha de la factura (`model.invoice_date`); la que se paró sin salir no tiene."""
	return model.invoice_date(row) if row.get("issued_at") or not _dead(row) else None


def _lines(row) -> list | None:
	return json.loads(row.lines_json) if row.get("lines_json") else None


def _row_total(row) -> Decimal:
	"""Lo que factura (o acredita) la fila: lo que dijo core y, antes, lo pedido."""
	if row.get("total"):
		return model.dec(row.total)
	lines = _lines(row)
	if lines:
		if row.kind == "Original":
			return sum((model.dec(ln["unit_amount"]) * model.dec(ln.get("quantity") or 1) for ln in lines), Decimal(0))
		return sum((model.dec(ln["amount"]) for ln in lines), Decimal(0))
	snapshot = json.loads(row.get("request_json") or "{}").get("caja") or {}
	return model.dec(snapshot.get("amount") or 0)


def _counts(row) -> bool:
	"""Una nota de crédito que acredita (como connector.covered): pedida o enviada, y no rechazada."""
	return row.status in ("Sent", "Pending") and row.core_status != "rejected"


ROW_FIELDS = ("name", "kind", "status", "core_status", "references_cfe", "cfe_type", "serie", "number", "issued_at",
              "issue_date", "issued_via", "cae", "dgi_status", "qr_url", "total", "currency", "lines_json", "request_json",
              "core_cfe_id", "reference_number", "creation", "task", "error", "mail_to", "mail_sent_on", "mail_queue",
              "mail_failed")


def _rows(movement: str) -> list:
	return frappe.get_all(CFE, filters={"movement": movement, "status": ["!=", "Not needed"]}, fields=list(ROW_FIELDS),
	                      order_by="creation asc, name asc")


def _invoice(originals: list) -> list:
	"""La factura de hoy: la última original o, si core la partió (HR-500), sus partes (las filas con la misma `task`, la
	que se pidió entera), en el orden de sus líneas: primero las noches exentas."""
	if not originals or not originals[-1].task:
		return originals[-1:]
	return sorted((r for r in originals if r.task == originals[-1].task),
	              key=lambda r: ((_lines(r) or [{}])[0].get("line_id") or ""))


def _credited(row, notes: list) -> Decimal:
	"""Lo acreditado de una factura. Con el IVA dentro, hay importes a los que no llega ningún neto y core emitía la nota un
	céntimo corta (hasta 73A); pero de las líneas de la factura descuenta lo pedido. Cuenta lo pedido: si no, quedaba por acreditar un
	céntimo que core ya no admite y la venta no se terminaba de anular (L45-24)."""
	def asked(note) -> Decimal:
		return sum((model.dec(ln["amount"]) for ln in _lines(note) or []), Decimal(0))
	return sum((max(_row_total(n), asked(n)) for n in notes if n.references_cfe == row.name and _counts(n)), Decimal(0))


def _number(row) -> str:
	return "-".join(x for x in (row.serie, row.number) if x)


def _split_values(parts: list, notes: list) -> dict:
	"""Los campos `invoice_*` de una venta que salió en varias facturas: UNA venta, con la suma de las dos. Emitida, solo
	cuando lo están todas. `invoice_cfe` es la fila que se pidió entera, y queda vacío si de las partes no hay ninguna
	viva que acreditar: entonces «Generar factura» vuelve a hacer la venta entera."""
	states = [_state(r) for r in parts]
	numbers = [_number(r) for r in parts]
	credited = {r.name: _credited(r, notes) for r in parts}
	dead = [r for r in parts if _dead(r)]
	open_ = [r for r in parts if not _dead(r) and credited[r.name] < _row_total(r)]
	return {
		"invoice_cfe": parts[0].task if open_ or not dead else None,
		"invoice_state": next((s for s in ("needs_attention", "pending") if s in states), "issued"),
		"invoice_cfe_type": parts[0].cfe_type or None,
		"invoice_number": AND.join(n or NO_NUMBER_YET for n in numbers) if any(numbers) else None,
		"invoice_date": max((d for d in map(_dated, parts) if d), default=None),
		"invoice_by_hand": int(any(model.by_hand(r) for r in parts)),
		"invoice_amount": flt(sum(map(_row_total, parts), Decimal(0)), 2),
		"invoice_currency": parts[0].currency or None,
		"invoice_credited": flt(sum(credited.values(), Decimal(0)), 2)}


def _computed(doc, rows: list | None = None) -> tuple[dict, list[dict], list]:
	"""Los campos `invoice_*` del movimiento, sus notas de crédito y las filas de la última factura (la que enseña la API;
	dos, si la estancia cruza el cambio de IVA), según sus filas UY CFE. Una factura muerta (`_dead`) se enseña, pero
	`invoice_cfe` (lo que hace viva la factura en `rules.live_invoice`) queda vacío: no bloquea «Generar factura»."""
	rows = _rows(doc.name) if rows is None else rows
	invoice = _invoice([r for r in rows if r.kind == "Original"])
	notes = [r for r in rows if r.kind == "Credit note"]
	values = {"invoice_cfe": None, "invoice_state": None, "invoice_cfe_type": None, "invoice_serie": None,
	          "invoice_number": None, "invoice_date": None, "invoice_by_hand": 0, "invoice_amount": 0,
	          "invoice_currency": None, "invoice_credited": 0, "invoice_cae": None, "invoice_dgi_status": None,
	          "invoice_pdf_url": None, "invoice_qr_url": None}
	if invoice and invoice[0].task:
		values.update(_split_values(invoice, notes))
	elif invoice:
		[current] = invoice
		credited = _credited(current, notes)
		values.update({
			"invoice_cfe": None if _dead(current) else current.name, "invoice_state": _state(current), "invoice_cfe_type": current.cfe_type or None,
			"invoice_serie": current.serie or None, "invoice_number": current.number or None,
			"invoice_date": _dated(current), "invoice_by_hand": int(model.by_hand(current)),
			"invoice_amount": flt(_row_total(current), 2), "invoice_currency": current.currency or None,
			"invoice_credited": flt(credited, 2), "invoice_cae": current.cae or None,
			"invoice_dgi_status": current.dgi_status or None, "invoice_pdf_url": model.print_url(current),
			"invoice_qr_url": current.qr_url or None})
	credit_notes = [{"uy_cfe": n.name, "state": _state(n), "serie": n.serie or None, "number": n.number or None,
	                 "amount": flt(_row_total(n), 2), "date": _dated(n)} for n in notes]
	return values, credit_notes, invoice


def _waiting(row) -> dict:
	"""Lo que el panel dice de un comprobante sin emitir (71G): `way`, si sale solo («retry»), si se hace en el portal
	(«portal»), si hay que buscarlo allí («search») o si puede no arreglarse solo («call»); `recordable`, si se le puede apuntar
	un número; `lacks`, los datos del comprador que faltan en el que se paró por eso (los pide «Generar factura»); `reason`, a
	quien administra, por qué no salió."""
	way = model.pending_way(row, now_datetime())
	stopped = _state(row) == "needs_attention"
	lacks = _lacks(row) if stopped else []
	show = is_admin() and not lacks and (stopped or way == model.CALL)
	return {"way": way, "recordable": model.recordable(row), "lacks": lacks,
	        "reason": (row.error or None) if show else None}


def _lacks(row) -> list[str]:
	"""Los `needs` con que se paró una factura que salía sola, leídos de su error: los de `_deliver` o el 422 de core."""
	error = row.error or ""
	if error.startswith(NEEDS_BUYER):
		return re.findall(r"\w+", error[len(NEEDS_BUYER):])
	return _path_needs(set(re.findall(r"(/body/buyer/[\w/]+)", error)))


def _mail(row, notes: list) -> dict | None:
	"""Si la factura salió por correo, y a quién (101B)."""
	return envio.estado(row, _credited(row, notes) >= _row_total(row))


def _part_block(row, notes: list) -> dict:
	"""Una de las facturas de la venta, con la forma de `invoice`; `missing`, no salió y hay que volver a pedirla."""
	return {"state": _state(row), "uy_cfe": row.name, "cfe_type": row.cfe_type or None, "serie": row.serie or None,
	        "number": row.number or None, "invoice_date": _dated(row), "pdf_url": model.print_url(row),
	        "qr_url": row.qr_url or None, "total": _money(_row_total(row)), "currency": row.currency or None,
	        "credited": _money(_credited(row, notes)), "cae": row.cae or None, "dgi_status": row.dgi_status or None,
	        "by_hand": bool(model.by_hand(row)), "rates": sorted({ln["rate"] for ln in _lines(row) or []}),
	        "missing": _dead(row), "mail": _mail(row, notes), **_waiting(row)}


def invoice_block(doc) -> dict | None:
	"""`Movement.invoice` (contrato, añadido del 13-12, punto 4), en vivo desde su UY CFE. Solo si la venta salió en dos
	facturas (HR-500), además, `parts`: cada una con lo suyo; arriba, la suma de las dos."""
	if not doc.get("invoice_cfe") and not cint(doc.get("had_invoice")):
		return None
	rows = _rows(doc.name)
	values, _notes, invoice = _computed(doc, rows)
	if not invoice:
		return None
	split = {}
	notes = [r for r in rows if r.kind == "Credit note"]
	if invoice[0].task:
		split["parts"] = [_part_block(r, notes) for r in invoice]
	return {**split, "state": values["invoice_state"], "uy_cfe": invoice[0].task or invoice[0].name,
	        "cfe_type": values["invoice_cfe_type"],
	        "serie": values["invoice_serie"], "number": values["invoice_number"],
	        "invoice_date": values["invoice_date"], "pdf_url": values["invoice_pdf_url"],
	        "qr_url": values["invoice_qr_url"], "total": _money(values["invoice_amount"]),
	        "currency": values["invoice_currency"], "credited": _money(values["invoice_credited"]),
	        "cae": values["invoice_cae"], "dgi_status": values["invoice_dgi_status"],
	        "by_hand": bool(values["invoice_by_hand"]), "mail": None if split else _mail(invoice[0], notes),
	        **({} if split else _waiting(invoice[0]))}


def credit_notes_block(doc) -> list[dict]:
	"""`Movement.credit_notes`, en vivo desde sus filas UY CFE."""
	if not doc.get("invoice_cfe") and not cint(doc.get("had_invoice")):
		return []
	rows = _rows(doc.name)
	_values, notes, invoice = _computed(doc, rows)
	by_name = {r.name: r for r in rows}
	out = [{**n, "amount": _money(n["amount"]), "pdf_url": model.print_url(by_name[n["uy_cfe"]]),
	        **_waiting(by_name[n["uy_cfe"]])} for n in notes]
	if invoice and invoice[0].task:  # de una venta en dos facturas (HR-500): cuál corrige cada una
		original = {r.name: r.references_cfe for r in rows}
		out = [{**n, "references_cfe": original[n["uy_cfe"]]} for n in out]
	return out


def refresh_movement(name: str, resident: str | None = None, asking: bool = False, apart: float | None = None) -> bool:
	"""Copia al movimiento lo que dicen sus filas UY CFE (sin Version ni `modified`: no es un cambio de una persona) y
	recalcula «La factura no coincide». `resident`: la residencia con que se emitió una factura nueva. `asking`: todavía no se
	mandó a core, que puede rechazarla: aún no cuenta como «tuvo factura». `apart`: lo que esa factura nueva lleva además del
	monto del movimiento (`rules.mismatch`). True si cambió."""
	doc = frappe.get_doc(DOCTYPE, name)
	values, notes, invoice = _computed(doc)
	if values["invoice_cfe"] and values["invoice_cfe"] != doc.invoice_cfe:
		values["invoice_resident"] = resident or doc.resident
	if apart is not None:
		values["invoice_apart"] = apart
	if invoice and not asking:
		values["had_invoice"] = 1
	before = {k: doc.get(k) for k in values}
	before["invoice_mismatch"] = cint(doc.invoice_mismatch)
	doc.update(values)
	values["invoice_mismatch"] = int(rules.mismatch(doc))
	had_notes = [(c.uy_cfe, c.state, c.serie, c.number, flt(c.amount, 2), str(c.date) if c.date else None)
	             for c in doc.get("credit_notes") or []]
	now_notes = [(n["uy_cfe"], n["state"], n["serie"], n["number"], n["amount"], n["date"]) for n in notes]
	changed = any(_differs(before.get(k), v) for k, v in values.items()) or had_notes != now_notes
	if not changed:
		return False
	# no `doc.db_set`: lee antes la fila «de antes» con sus notas de crédito FOR UPDATE, el mismo hueco del índice (`_lock`)
	frappe.db.set_value(DOCTYPE, name, values, update_modified=False)
	if had_notes != now_notes:
		# cada una en su fila, cambiada en su sitio: borradas y vueltas a escribir bloqueaban el hueco del índice de `parent`,
		# y dos notas de dos movimientos a la vez se esperaban la una a la otra (1213, 72A)
		olds = [c.name for c in doc.get("credit_notes") or []]
		for i, note in enumerate(notes, 1):
			if i <= len(olds):
				frappe.db.set_value(CREDIT_CHILD, olds[i - 1], {"idx": i, **note}, update_modified=False)
			else:
				frappe.get_doc({"doctype": CREDIT_CHILD, "name": frappe.generate_hash(length=10), "parent": name,
				                "parenttype": DOCTYPE, "parentfield": "credit_notes", "idx": i, **note}).db_insert()
		for extra in olds[len(notes):]:
			frappe.db.delete(CREDIT_CHILD, {"name": extra})
	frappe.clear_document_cache(DOCTYPE, name)
	return True


def _differs(old, new) -> bool:
	if isinstance(new, (int, float)) and not isinstance(new, bool):
		return flt(old, 2) != flt(new, 2)
	return cstr(old if old is not None else "") != cstr(new if new is not None else "")


# --- el comprador ---------------------------------------------------------------------------------------------------

def _empty_buyer() -> dict:
	return dict.fromkeys(BUYER_KEYS)


def _from_model(b: dict) -> dict:
	"""El receptor de model.buyer con la forma del contrato ({name, doc_type, doc, country, rut})."""
	out = _empty_buyer()
	name = (b.get("name") or "").strip()
	out["name"] = name if name and name != model.CONSUMER_NAME else None
	if b.get("type") == "rut":
		out["rut"] = b.get("rut")
		return out
	out.update(doc_type=b.get("doc_type"), doc=b.get("doc_number"), country=b.get("country"))
	return out


def _reservation_buyer(res) -> tuple[dict, dict]:
	"""D-SC-7: el huésped (nombre, documento, país) o la empresa con RUT de la reserva, como connector.guest_inputs; y lo
	que acompaña a la factura (la copia del documento, el anexo de huéspedes, la constancia del MINTUR)."""
	try:
		inputs = connector.guest_inputs(res)
	except connector.ResidenceMissingError:  # sin el país del documento: el nombre (y la empresa); el modal pide el resto
		name = rules.guest_name(res)
		rut = None
		if res.get("company"):
			company = frappe.db.get_value("Corporate Account", res.company, ["company_name", "gstin"], as_dict=True)
			if company and model.valid_rut(re.sub(r"\D", "", company.gstin or "")):
				rut, name = company.gstin, company.company_name
		return _with_company_address(_from_model(model.buyer(name, None, rut=rut)), res), {}
	extra = {"copy_url": inputs["copy_url"], "annex": inputs["annex"],
	         "mintur_agency_until": inputs["mintur_agency_until"],
	         "rut": inputs["buyer"].get("rut") if inputs["buyer"]["type"] == "rut" else None}
	return _with_company_address(_from_model(inputs["buyer"]), res), extra


def _with_company_address(b: dict, res) -> dict:
	"""El domicilio fiscal que ya guarda la ficha de la empresa, si la factura va a su RUT (HR-495)."""
	if b["rut"]:
		b.update(agency.fiscal_address(res.company))
	return b


def _guest_home(res) -> tuple[dict, bool]:
	"""Dónde vive el huésped, para la e-Factura de Exportación: lo de su ficha. Sin país de residencia, se PROPONE el del
	documento, que no prueba dónde vive: True = recepción lo tiene que confirmar en el modal."""
	g = frappe.db.get_value("Guest", res.guest, ["address_line", "city", "residence_country", "id_type", "nationality",
	                                             "uy_document_country"], as_dict=True) if res.guest else None
	if not g:
		return {}, False
	lives = connector._iso(g.residence_country)
	return {"address": g.address_line, "city": g.city,
	        "address_country": lives or connector.guest_document_country(g, res)}, not lives


def _remember_address(snap: dict) -> None:
	"""El domicilio fiscal que se escribió en el modal, a la ficha de la empresa de la reserva: la próxima factura ya no
	lo pide (HR-495). En la transacción de la fila UY CFE, y antes de mandar nada a core."""
	given = snap.get("buyer") or {}
	if not snap.get("reservation") or not (given.get("address") and given.get("city")):
		return
	res = frappe.get_doc("Reservation", snap["reservation"])
	default = _merged(_reservation_buyer(res)[0], {})
	b = _merged(default, given)
	if default["rut"] and b["rut"] == default["rut"] and b["address"] and b["city"] and (
			(b["address"], b["city"]) != (default["address"], default["city"])):
		agency.save_fiscal_address(res.company, b["address"], b["city"])


def _parse(buyer) -> dict:
	if buyer in (None, ""):
		return {}
	value = json.loads(buyer) if isinstance(buyer, str) else buyer
	if not isinstance(value, dict):
		frappe.throw(rules.BAD_FIELD.format(field="buyer", value=cstr(buyer)[:40]), Unprocessable)
	return value


def _merged(default: dict, given: dict) -> dict:
	"""Lo que viene del modal manda sobre lo de la reserva (también para borrar un dato, con null)."""
	out = dict(default)
	for key in BUYER_KEYS:
		if key in given:
			value = cstr(given.get(key)).strip() if given.get(key) is not None else ""
			out[key] = value or None
	if out["doc_type"]:
		out["doc_type"] = out["doc_type"].lower()
	if out["country"]:
		out["country"] = out["country"].upper()
	if out["rut"]:
		out["rut"] = re.sub(r"\D", "", out["rut"]) or None
	if out["name"]:
		out["name"] = out["name"][:150]
	if out["doc"]:
		out["doc"] = out["doc"][:40]
	if default.get("rut") and out["rut"] != default["rut"]:  # a otro comprador: el domicilio de la empresa no vale
		out.update({key: None for key in ADDRESS_MAX if key not in given})
	for key, most in ADDRESS_MAX.items():
		out[key] = " ".join(cstr(out[key]).split())[:most].strip() or None
	if out["address_country"]:
		out["address_country"] = out["address_country"].upper()
	return out


def _model_buyer(b: dict) -> dict:
	"""El `buyer` de core. A un RUT, del domicilio solo van dirección y ciudad (A-C64 y A-C65): la provincia y el país son
	de dónde vive una persona, y una e-Factura emitida con ellos no se corrige."""
	doc = ({"doc_type": b["doc_type"], "country": b["country"], "doc_number": b["doc"]}
	       if b["doc"] and b["doc_type"] and b["country"] else None)
	block = model.buyer(b["name"], doc, rut=b["rut"] if b["rut"] and model.valid_rut(b["rut"]) else None)
	if b["address"] and b["city"]:
		block["address"] = {"street": b["address"], "city": b["city"]}
		if b["state"] and block["type"] != "rut":
			block["address"]["state"] = b["state"]
		if _is_iso(b["address_country"]) and block["type"] != "rut":
			block["address"]["country"] = b["address_country"]
	return block


def _is_iso(country: str | None) -> bool:
	return bool(re.fullmatch(r"[A-Z]{2}", country or ""))


def _over_threshold(lines: list[dict], currency: str, fx_rate: str | None, property: str, unsure: bool = True,
                    on: str | None = None) -> bool:
	"""Si el neto en pesos pasa el tope del e-Ticket sin identificar (Tabla E), el de core para la fecha de la factura. Sin cotización o sin tope (core
	no contesta) no se sabe (`unsure`): se identifica, como hace core (compute.needsReceiverId)."""
	if currency != "UYU" and not fx_rate:
		return unsure
	threshold = connector.eticket_threshold(property, on)
	if threshold is None:
		return unsure
	net = sum((model.dec(ln["unit_amount"]) * 100 / (100 + model.dec(ln["rate"])) for ln in lines), Decimal(0))
	return net * model.dec(fx_rate or 1) > threshold


def _needs(b: dict, resident: str, lines: list[dict], currency: str, fx_rate: str | None, cfe_type: str,
           property: str, unsure: bool = True, on: str | None = None) -> list[str]:
	"""D-SC-7: lo que la ley pide del comprador y falta. La e-Factura, el RUT con su dígito verificador, el nombre y el
	domicilio fiscal (dirección y ciudad); la exportación (no residente) y el e-Ticket por encima del tope, nombre, tipo y
	número de documento y país; y la e-Factura de Exportación, además, dónde vive (HR-495)."""
	needs: list[str] = []
	if b["rut"]:
		if not model.valid_rut(b["rut"]):
			needs.append("rut")
		if not b["name"]:
			needs.append("name")
		return needs + [key for key in ("address", "city") if not b[key]]
	given = any(b[k] for k in ("doc_type", "doc", "country"))
	identify = resident == NO or given or _over_threshold(lines, currency, fx_rate, property, unsure, on)
	if not identify:
		return needs
	if not b["name"]:
		needs.append("name")
	if not b["doc_type"] or b["doc_type"] not in DOC_TYPES or (
			b["doc_type"] == "dni" and b["country"] and b["country"] not in model.DNI_COUNTRIES):
		needs.append("doc_type")
	if not b["doc"]:
		needs.append("doc")
	if not _is_iso(b["country"]) or (resident == NO and b["country"] == model.HOME_COUNTRY):
		needs.append("country")
	if cfe_type == EXPORT_INVOICE:
		needs += [key for key in ("address", "city", "state") if not b[key]]
		if not _is_iso(b["address_country"]):
			needs.append("address_country")
	return needs


# --- la fecha de la factura (112D; cambia el punto 1 de D-HR-153) ----------------------------------------------------

def _limits(property: str) -> tuple[date, date]:
	"""(la más antigua que se puede elegir, hoy), por el reloj de Montevideo y no por el día de negocio."""
	today = fx._now(property).date()
	return getdate(get_first_day(today, d_months=-ISSUE_MONTHS_BACK)), today


def _date_of_the_other(name: str) -> str | None:
	"""De una venta en dos facturas (HR-500), la fecha de la que ya se hizo: la que falta va con la misma."""
	return next((day for day in map(_dated, _invoice([r for r in _rows(name) if r.kind == "Original"])) if day), None)


def _chosen(property: str, given, other: str | None = None) -> str | None:
	"""La fecha elegida, comprobada: ni futura ni más vieja que el límite. `other`, la de la otra factura de la venta, que vale
	siempre y es la que se toma si no se dice ninguna. None: sin fecha, la del día en que salga, como antes."""
	value = cstr(given).strip()
	if not value or value == other:
		return other
	oldest, today = _limits(property)
	try:
		day = date.fromisoformat(value) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) else None
	except ValueError:
		day = None
	if day is None or not oldest <= day <= today:
		frappe.throw(BAD_ISSUE_DATE.format(oldest=oldest.strftime("%d/%m/%Y"), today=today.strftime("%d/%m/%Y")), Unprocessable)
	return value


def _proposed(doc) -> str | None:
	"""La fecha con que se pidió la factura que se paró sin salir, si todavía se puede elegir: al completarla no se pierde."""
	last = _invoice([r for r in _rows(doc.name) if r.kind == "Original"])
	day = str(last[0].issue_date) if last and last[0].issue_date and _dead(last[0]) else None
	return day if day and _limits(doc.property)[0] <= getdate(day) else None


def _issue_block(doc, on: str | None, currency: str, other: str | None = None) -> dict:
	"""Lo que enseña el modal de la fecha: la que lleva, entre cuáles se puede elegir y, en dólares, la cotización de esa
	fecha y de qué día es (`fx`; None, todavía no está: la factura la espera)."""
	oldest, today = _limits(doc.property)
	day = on or str(today)
	out = {"date": day, "min": min(str(oldest), other or str(oldest)), "max": str(today)}
	if currency != fx.HOME:
		try:
			rate, of = connector.fx_quote(doc.property, currency, day)
			out["fx"] = {"rate": rate, "day": of}
		except fx.FxPendingError:
			out["fx"] = None
	return out


# --- las líneas y el cuerpo del CFE ---------------------------------------------------------------------------------

def _snapshot(doc, b: dict) -> dict:
	"""Lo que se confirmó en el modal: la factura sale con esto aunque el movimiento cambie después (D-SC-8). `amount`, toda
	la venta; `payments`, cada cobro con su medio y dónde se hizo (`venta.collected`)."""
	payments = [{**p, "amount": _money(p["amount"])} for p in venta.collected(doc)]
	if not payments:
		frappe.throw(ALL_GOES_BACK, Unprocessable)
	amount = sum((model.dec(p["amount"]) for p in payments), Decimal(0))
	return {"amount": model.money(amount), "payments": payments, "currency": doc.currency, "resident": doc.resident,
	        "payment_method": doc.payment_method, "movement_date": str(doc.movement_date),
	        "description": cstr(doc.description).strip(), "reservation": doc.reservation or None, "buyer": b}


def _kind(res) -> str:
	return FORFEIT_KIND if res is not None and res.status in forfeit.STATUSES else TOTAL_ROOM_KIND


def _besides_nights(res) -> list[tuple[str | None, Decimal]]:
	"""Lo que vale la estancia y no es de ninguna noche: los extras elegidos al reservar, la limpieza y las mascotas, [(día,
	importe sin IVA)]. Lo que ya está en la cuenta, con el día en que se cargó, que decide su tasa (connector.charge_rate),
	y sin lo anulado; lo que espera a que la cuenta se abra, sin día: se cargará al llegar. También la diferencia por persona
	adicional de una de plataforma, con el día por el que lleva su IVA."""
	from kamra.folio import party_lines, stay_fees, voided_rows

	out = [(None, model.dec(a.amount)) for a in res.get("addons") or [] if not a.posted]
	folios = frappe.get_all("Folio", filters={"reservation": res.name, "folio_type": ["!=", "Account"]}, pluck="name")
	if not folios:
		return out + [(None, model.dec(amount)) for amount, _rate in stay_fees(res)]
	moved = frappe.get_all("Folio Charge", filters={"reservation": res.name, "parenttype": "Folio"}, pluck="parent")
	for name in dict.fromkeys([*folios, *moved]):
		folio = frappe.get_doc("Folio", name)
		voided = voided_rows(folio)
		for c in folio.charges:
			if c.name in voided or c.get("reversal_of") or (c.get("reservation") or folio.reservation) != res.name:
				continue
			if c.charge_type in STAY_FEES or connector._from_addon(c):
				out.append((str(c.posting_date), model.dec(c.amount)))
	return out + [(str(x.night), model.dec(x.amount)) for x in party_lines(res.name)]


def _night_lines(snap: dict, res, kind: str) -> list[dict]:
	"""D-SC-6: con estancia, una línea por noche con lo que vale sin su IVA (connector.stay_lines, con su pensión y su
	parte del vale), para que core diga la tasa de cada una; el monto cobrado lo reparte `_share` después. `meals`, la
	pensión que va dentro de ese valor. Lo que no es de ninguna noche va entero a la del día en que se carga, la primera, con
	cuya tasa lo cobra la cuenta (L45-21): repartido entre todas, pasaba dinero de la factura exenta a la otra. Sin estancia (un manual, la seña de una cancelada o un no-show), una línea con el
	monto y la fecha del movimiento."""
	nights: dict[str, dict[str, Decimal]] = {}
	if res is not None and kind == TOTAL_ROOM_KIND:
		for ln in connector.stay_lines(res):
			nights.setdefault(ln["date"], {})[ln["line_id"].split(":")[1]] = model.dec(ln["amount"])
		for day, amount in _besides_nights(res) if nights else []:
			parts = connector.nearest_night(nights, day)
			parts["Extras"] = parts.get("Extras", Decimal(0)) + amount
	out = []
	for day, parts in sorted(nights.items()):
		value, meals = sum(parts.values()), parts.get("Meal Plan", Decimal(0))
		if value <= 0:
			continue
		if meals and "Discount" in parts:  # el vale rebaja por igual la habitación y la pensión
			meals += parts["Discount"] * meals / sum(x for k, x in parts.items() if k in connector.DISCOUNTED)
		out.append({"line_id": day, "kind": kind, "amount": model.money(value), "date": day, "meals": meals})
	day = snap["movement_date"]
	return out or [{"line_id": day, "kind": kind, "amount": model.money(snap["amount"]), "date": day}]


def _payable(amount: str, rate: str) -> bool:
	"""Si un comprobante con el IVA dentro puede sumar `amount` justo: neto + su IVA al céntimo (core, `netInsideGross`)."""
	cents = int(model.dec(amount) * 100)
	guess = int(cents * 100 / (100 + model.dec(rate)))
	return any(net + int(net * model.dec(rate) / 100 + Decimal("0.5")) == cents for net in range(guess - 1, guess + 2))


def _to_the_cent(pieces: list[tuple[str, str]], determined: list[dict]) -> list[tuple[str, str]]:
	"""Con el IVA dentro hay importes a los que no llega ningún neto (al 10 %, uno de cada once) y core pone el céntimo que
	falta en una línea de redondeo (73A). Si la venta va en dos facturas, ese céntimo pasa a la exenta: las dos suman lo
	cobrado sin esa línea (HR-500)."""
	exempt = next((ln["rate"] for ln in determined if ln.get("tax_category") == EXEMPT_CATEGORY), None)
	out = {rate: model.dec(piece) for rate, piece in pieces}
	if exempt not in out:
		return pieces
	for rate in out:
		if rate != exempt and not _payable(model.money(out[rate]), rate):
			out[rate] -= model.CENT
			out[exempt] += model.CENT
	return [(rate, model.money(piece)) for rate, piece in out.items()]


def _share(snap: dict, res, determined: list[dict]) -> list[dict]:
	"""El monto cobrado (con el IVA dentro) repartido entre las noches según lo que vale cada una CON su IVA, que es lo
	que la cuenta cobra por ella (L45-2): 110 exentas y 110 al 10 % son 110 y 121, no la mitad cada una. La pensión
	cuenta con el IVA con que la cobra la cuenta. Primero entre las tasas y después dentro de cada una, así que el redondeo
	de las noches no pasa dinero de una tasa a otra y el IVA de la factura es el de la cuenta."""
	from kamra.folio import _fnb_gst

	meal_rate = model.dec(_fnb_gst(res.property)) if any(ln.get("meals") for ln in determined) else Decimal(0)
	rates: dict[str, dict[str, Decimal]] = {}
	for ln in determined:
		meals = ln.get("meals") or Decimal(0)
		value = (model.dec(ln["amount"]) - meals) * (1 + model.dec(ln["rate"]) / 100) + meals * (1 + meal_rate / 100)
		rates.setdefault(ln["rate"], {})[ln["line_id"]] = value
	pieces: dict[str, str] = {}
	by_rate = connector.spread(snap["amount"], {rate: sum(nights.values()) for rate, nights in rates.items()})
	for rate, part in _to_the_cent(by_rate, determined):
		pieces.update(connector.spread(part, rates[rate]))
	return [{**ln, "amount": pieces[ln["line_id"]]} for ln in determined if ln["line_id"] in pieces]


def _description(snap: dict, res) -> str:
	if res is None:
		return snap["description"] or LINE_MANUAL
	if res.status in forfeit.STATUSES:
		return forfeit._line_text(res)
	return LINE_RESERVATION.format(reservation=res.name)


def _guest(resident: str, b: dict) -> dict:
	"""El `guest` de determineIva desde «Residente uruguayo» (D-SC-6): Sí → documento uruguayo (o ninguno) → residente;
	No → documento extranjero con su copia → no residente (exportación)."""
	if resident == YES:
		return {"document": {"country": model.HOME_COUNTRY, "copy_on_file": False}}
	return {"document": {"country": b["country"] if b["country"] and b["country"] != model.HOME_COUNTRY
	                     else UNKNOWN_FOREIGN, "copy_on_file": True}}


def _grouped(determined: list[dict], description: str) -> list[dict]:
	"""Las noches agrupadas por tasa y motivo: casi siempre una línea; dos si la estancia cruza la alta temporada."""
	groups: dict[tuple, dict] = {}
	for ln in determined:
		key = (ln["rate"], ln["reason_code"], json.dumps(ln.get("rebate"), sort_keys=True))
		group = groups.setdefault(key, {"src": ln, "amount": Decimal(0), "rules": set()})
		group["amount"] += model.dec(ln["amount"])
		group["rules"].add(ln.get("rule_id"))
	out = []
	for i, group in enumerate(groups.values(), 1):
		src = dict(group["src"])
		if len(group["rules"]) > 1:
			src["rule_id"] = None
		out.append(model._cfe_line(f"caja-{i}", description, group["amount"], src))
	return out


def _documents(lines: list[dict], rut: bool) -> list[dict]:
	"""Los comprobantes en que saldrán estas líneas, [{"cfe_type", "lines"}]: la regla de core (`planOriginal`,
	services/core/src/fiscal/cfe/compute.ts), para enseñarlos antes de emitir. Casi siempre uno."""
	own = "e-factura" if rut else "e-ticket"
	export = [ln for ln in lines if ln.get("tax_category") == model.EXPORT_CATEGORY]
	rest = [ln for ln in lines if ln.get("tax_category") != model.EXPORT_CATEGORY]
	if not export or rut or EXPORT_CONSUMER_TYPE == own:
		documents = [(own, lines)]
	else:
		documents = [(EXPORT_CONSUMER_TYPE, export), *([(own, rest)] if rest else [])]
	out = []
	for cfe_type, some in documents:
		exempt = [ln for ln in some if ln.get("tax_category") == EXEMPT_CATEGORY]
		taxed = any(ln.get("tax_category") in TAXED_CATEGORIES for ln in some)
		groups = [exempt, [ln for ln in some if ln not in exempt]] if EXEMPT_MIX == "split" and exempt and taxed else [some]
		out += [{"cfe_type": cfe_type, "lines": group} for group in groups]
	return out


def _type_of(buyer_block: dict, export: bool) -> str:
	return "e-factura" if buyer_block["type"] == "rut" else EXPORT_CONSUMER_TYPE if export else "e-ticket"


def _asked(property: str, snap: dict, res, b: dict, lines: list[dict], fx_rate: str | None,
           cfe_type: str, unsure: bool = True, on: str | None = None) -> tuple[dict, list[str]]:
	"""El comprador, con dónde vive si va a una exportación, y lo que la ley pide de él y falta."""
	given = snap.get("buyer") or {}
	confirm_country = False
	if cfe_type == EXPORT_INVOICE and res is not None:
		home, proposed = _guest_home(res)
		b = _merged({**b, **home}, given)
		confirm_country = proposed and "address_country" not in given
	needs = _needs(b, snap["resident"], lines, snap["currency"], fx_rate, cfe_type, property, unsure, on)
	if confirm_country and "address_country" not in needs:
		needs.append("address_country")
	return b, needs


def _asked_without_core(property: str, snap: dict, on: str | None = None) -> tuple[dict, list[str]]:
	"""Lo mismo con core caído (71G), solo lo que ya se sabe: al no residente que se aloja le toca la exportación, con tasa o
	sin ella. El tope del e-Ticket se mira con el IVA del alojamiento; si no se conoce, no se le pide el documento a cada
	residente: la que de verdad lo necesite se para al volver y dice qué le falta (`_lacks`)."""
	res = frappe.get_doc("Reservation", snap["reservation"]) if snap.get("reservation") else None
	b = _merged(_reservation_buyer(res)[0] if res is not None else _empty_buyer(), snap.get("buyer") or {})
	try:
		fx_rate = connector.fx_rate(property, snap["currency"], on)
	except fx.FxPendingError:
		fx_rate = None
	cfe_type = _type_of(_model_buyer(b), snap["resident"] == NO and _kind(res) == TOTAL_ROOM_KIND)
	return _asked(property, snap, res, b, [{"unit_amount": snap["amount"], "rate": 10}], fx_rate, cfe_type,
	              unsure=False, on=on)


def _plan(property: str, snap: dict, client=None, core_property: str | None = None, on: str | None = None) -> dict:
	"""Las líneas con su tasa (determineIva), el comprador, lo que falta de él y el cuerpo del CFE. CoreError si core no
	contesta. `on`: la fecha elegida, que decide la cotización y el tope del e-Ticket (las tasas son de cada noche)."""
	res = frappe.get_doc("Reservation", snap["reservation"]) if snap.get("reservation") else None
	default, extra = _reservation_buyer(res) if res is not None else (_empty_buyer(), {})
	given = snap.get("buyer") or {}
	b = _merged(default, given)
	if core_property is None:
		core_property, client = connector.client_for(property, timeout=connector.INLINE_TIMEOUT)
	kind = _kind(res)
	buyer_block = _model_buyer(b)
	# para decidir las tasas, como siempre, el medio del movimiento; al comprobante, cada cobro con el suyo
	pays = [{"mode": snap["payment_method"], "amount": snap["amount"]}]
	mintur = extra.get("mintur_agency_until") if buyer_block["type"] == "rut" and b["rut"] == extra.get("rut") else None
	determined, version = connector.determine(
		client, core_property, res, _night_lines(snap, res, kind),
		{"guest": _guest(snap["resident"], b), "buyer": buyer_block, "mintur_agency_until": mintur},
		snap["currency"], pays)
	lines = _grouped(_share(snap, res, determined), _description(snap, res))
	try:
		fx_rate = connector.fx_rate(property, snap["currency"], on)
	except fx.FxPendingError:
		fx_rate = None
	export = any(ln.get("tax_category") == model.EXPORT_CATEGORY for ln in lines)
	cfe_type = _type_of(buyer_block, export)
	b, needs = _asked(property, snap, res, b, lines, fx_rate, cfe_type, on=on)
	return {"buyer": b, "buyer_block": _model_buyer(b), "lines": lines, "rules_version": version, "fx": fx_rate,
	        "needs": needs, "cfe_type": cfe_type, "export": export,
	        "copy_url": extra.get("copy_url") if snap["resident"] == NO else None,
	        "annex": extra.get("annex") or [], "core_property": core_property,
	        "payments": [{"mode": p["mode"], "amount": p["amount"]} for p in snap.get("payments") or pays],
	        "night_rates": {ln["date"]: ln["rate"] for ln in determined}}


def _body(movement: str, reference_number: str, snap: dict, plan: dict, on: str | None = None) -> dict:
	"""El CFE de core: el monto es lo cobrado, con el IVA dentro (`prices_include_iva`), en la moneda del movimiento.

	`fx_rate` va (la cotización fiscal del BCU, fiscal.fx, como todo CFE de Kamra, HR-348): con
	`fx_from_provider: false` en services/core/config/cfe.uy.yaml, core responde 422 en /body/fx_rate a un CFE en dólares
	sin ella; cuando Gsoft la ponga (`true`), core no la manda al proveedor y no estorba."""
	if plan["fx"] is None:
		raise fx.FxPendingError(fx.FX_PENDING)
	body = model.cfe_request(plan["core_property"], movement, reference_number, plan["buyer_block"], snap["currency"],
	                         plan["fx"], plan["lines"], plan["payments"], plan["rules_version"], annex=plan["annex"])
	body["prices_include_iva"] = True
	if on:
		body["issue_date"] = on
	return body


# --- el envío -------------------------------------------------------------------------------------------------------

def _key(row) -> str:
	"""`caja:CM-00001:F1` / `caja:CM-00001:NC1` (D-SC-5): el doble clic, o el reintento, reusa la clave → el mismo CFE."""
	return f"caja:{row.movement}:{row.reference_number.rsplit('-', 1)[1]}"


def _send(row, client) -> dict:
	"""Como connector._send, con la clave de Caja Mayor."""
	if row.kind == "Original":
		return connector.post_cfe(client, "/v1/fiscal/cfe", json.loads(row.request_json), _key(row))
	original = frappe.db.get_value(CFE, row.references_cfe, "core_cfe_id")
	if not original:
		raise WaitingForOriginal(WAITS_FOR_ORIGINAL)
	body = {"reason": row.reason, "lines": model.credit_note_lines(_lines(row))}
	return connector.post_cfe(client, f"/v1/fiscal/cfe/{original}/credit-note", body, _key(row))


def _on(row) -> str | None:
	"""La fecha elegida de una fila, la que conserva mientras espera."""
	return str(row.issue_date) if row.get("issue_date") else None


def _built(row) -> bool:
	return row.kind != "Original" or "lines" in json.loads(row.request_json or "{}")


def _build(row, client, core_property) -> list[str]:
	"""El cuerpo de una factura que se pidió con core caído: se calcula ahora con lo que se confirmó. Devuelve `needs`."""
	snap = json.loads(row.request_json)["caja"]
	plan = _plan(row.property, snap, client, core_property, _on(row))
	if plan["needs"]:
		return plan["needs"]
	body = _body(row.movement, row.reference_number, snap, plan, _on(row))
	frappe.db.set_value(CFE, row.name, {"request_json": json.dumps(body), "lines_json": json.dumps(plan["lines"])})
	row.request_json, row.lines_json = json.dumps(body), json.dumps(plan["lines"])
	# la copia que se unió al pedirla, si la factura va con ese documento; con otro, o sin ella, la que hay ahora
	if not (row.document_copy and snap.get("copy_of") == _copy_of(plan["buyer"])):
		_attach_copy(row, plan["copy_url"])
	return []


def _copy_of(b: dict) -> str:
	"""De qué documento es la copia que lleva la factura."""
	return "|".join(str(b.get(k) or "") for k in ("doc", "country"))


def _copy_when_asked(property: str, snap: dict) -> dict:
	"""La factura que espera a core o a la cotización se queda, como la que sale en el momento, su copia del documento del no
	residente: es la prueba del 0 % (D-HR-74), y mientras espera la foto puede cambiar (89D)."""
	if snap["resident"] != NO or not snap.get("reservation"):
		return {}
	default, extra = _reservation_buyer(frappe.get_doc("Reservation", snap["reservation"]))
	asked = {**snap, "copy_of": _copy_of(_merged(default, snap.get("buyer") or {}))}
	return {"request_json": json.dumps({"caja": asked}), "document_copy": extra.get("copy_url")}


def _attach_copy(row, url: str | None) -> None:
	"""Pone la copia en una fila ya creada, con su propio `File`: el que Frappe le une al insertarla (`_insert`)."""
	if url == row.document_copy:
		return
	with act_as("Administrator"):
		doc = frappe.get_doc(CFE, row.name)
		doc.document_copy = url
		attach_files_to_document(doc, "on_update")
	frappe.db.set_value(CFE, row.name, "document_copy", url)
	row.document_copy = url


def _with_fx(row) -> bool:
	"""Una parte que se vuelve a pedir (`_reissue`) lleva la cotización de su fecha o, sin ella, del día en que sale. True si
	la puso ahora."""
	body = json.loads(row.request_json or "{}")
	if row.kind != "Original" or "lines" not in body or "fx_rate" in body:
		return False
	row.request_json = json.dumps({**body, "fx_rate": connector.fx_rate(row.property, row.currency, _on(row))})
	frappe.db.set_value(CFE, row.name, "request_json", row.request_json)
	return True


def _keep(row) -> bool:
	"""Lo que se va a mandar queda guardado ANTES de mandarlo (L45-19): si el proceso se corta después de que core lo
	acepte, la fila sigue «Pending» con ese cuerpo y el barrido repite lo mismo con la misma clave, cambie lo que cambie
	entretanto (el comprador, la reserva, la cotización), y core devuelve el mismo CFE. Guardar suelta el cerrojo del
	movimiento: se vuelve a tomar, y False si otro la mandó mientras tanto."""
	connector.commit()
	_lock(row.movement)
	return frappe.db.get_value(CFE, row.name, "status") == "Pending"


def _split(row, parts: list[dict] | None) -> bool:
	"""Core no emite lo pedido en un solo comprobante (422 `split_required`, D-HR-57, HR-500): como `connector.split`, una
	fila «Pending» por parte, con su número y sus líneas, y la pedida queda «Not needed». Todo se guarda de una vez y
	antes de mandar ninguna: lo que se corte aquí lo termina el barrido, con las mismas claves. False si no hay partes o
	no son las líneas que se mandaron."""
	if not parts or row.kind != "Original" or row.task:
		return False
	try:
		pieces = model.split_request(json.loads(row.request_json), _lines(row) or [], parts)
	except ValueError:
		return False
	n = frappe.db.count(CFE, {"movement": row.movement, "kind": "Original"})
	copy = frappe.db.get_value(CFE, row.name, "document_copy")
	for i, (piece, part) in enumerate(zip(pieces, parts, strict=True), 1):
		number = f"{row.movement}-F{n + i}"
		_insert({"kind": "Original", "purpose": PURPOSE, "status": "Pending", "property": row.property,
		         "movement": row.movement, "task": row.name, "reference_number": number, "cfe_type": part["type"],
		         "currency": row.currency, "document_copy": copy, "lines_json": json.dumps(piece["lines"]),
		         "mail_to": row.mail_to, "issue_date": _on(row),
		         "request_json": json.dumps({**piece["body"], "invoice_number": number})})
	titles = ", ".join(model.TYPE_TITLES.get(p["type"] or "", p["type"] or "") for p in parts)
	frappe.db.set_value(CFE, row.name, {"status": "Not needed",
	                                    "error": texts.SPLIT_INTO.format(count=len(parts), types=titles)})
	refresh_movement(row.movement)
	connector.commit()
	return True


def _together(row) -> list[str]:
	"""Las otras partes de la misma venta."""
	if not row.task or row.kind != "Original":
		return []
	return frappe.get_all(CFE, filters={"task": row.task, "kind": "Original", "status": ["!=", "Not needed"],
	                                    "name": ["!=", row.name]}, pluck="name")


def _refused(row, error: Exception, status: str, others: list[str]) -> bool:
	"""Lo que core rechaza por los datos. `others`, lo que sale junto con esta fila (la otra factura de la venta, la otra
	nota): si ninguna está en core, no sale ninguna y quedan todas en `status`; si alguna está, solo falta esta, que
	queda «Needs attention» para volver a pedirla. Devuelve si ya había alguna fuera."""
	rows = [frappe.get_doc(CFE, name) for name in others]
	if any(other.core_cfe_id for other in rows):
		connector._fail(row, error, "Needs attention")
		return True
	connector._fail(row, error, status)
	for other in rows:
		if other.status == "Pending":
			connector._fail(other, error, status)
	return False


def _deliver(row, client, core_property) -> str:
	"""Manda una fila a core: «sent», «again» (hay que releer la cola: core la quiere en dos y sus partes esperan, o la
	mandó otro entretanto), «pending» (core no contesta, la clave sin permiso, sin cotización, la nota que espera a su factura: lo reintenta el barrido) o
	«attention» (lo que no se arregla reintentando)."""
	try:
		built = _built(row)
		if not built:
			needs = _build(row, client, core_property)
			if needs:
				connector._fail(row, NeedsBuyer(f"{NEEDS_BUYER} ({', '.join(needs)})"), "Needs attention")
				return "attention"
		if (_with_fx(row) or not built) and not _keep(row):
			return "again"
		connector.store_cfe(row.name, _send(row, client), status="Sent")
		return "sent"
	except CoreError as e:
		if _retryable(e):
			connector._fail(row, e, "Pending")
			return "pending"
		if e.status == 422 and _split(row, model.split_parts(e.errors)):
			return "again"
		_refused(row, e, "Needs attention", _together(row))
		return "attention"
	except connector.ResidenceMissingError as e:
		connector._fail(row, e, "Pending")
		return "pending"
	except (connector.FiscalError, ValueError) as e:
		connector._fail(row, e, "Needs attention")
		return "attention"


def process_movement(name: str) -> dict:
	"""El barrido (fiscal/sync.py): manda en orden las filas «Pending» del movimiento (la factura antes que su nota) y
	para en la primera que no sale. Devuelve {"sent", "pending", "attention"}."""
	out = {"sent": 0, "pending": 0, "attention": 0}
	core_property = client = None
	while True:
		_lock(name)  # en cada vuelta: guardar lo enviado suelta el cerrojo
		rows = frappe.get_all(CFE, filters={"movement": name, "status": "Pending"}, fields=["*"],
		                      order_by="creation asc, name asc")
		if not rows:
			break
		if client is None:
			try:
				core_property, client = connector.client_for(rows[0].property)
			except CoreError as e:
				connector._fail(rows[0], e, "Pending")
				out["pending"] = len(rows)
				break
		outcome = _deliver(rows[0], client, core_property)
		if outcome == "again":
			continue
		out[outcome] += 1
		if outcome != "sent":
			break
		connector.commit()
	refresh_movement(name)
	return out


def _insert(values: dict) -> str:
	"""La fila UY CFE, a nombre de quien la pide (como connector._insert: la copia del documento la une el sistema). Se
	llama como su número (`reference_number`, único: se cuenta con el movimiento bloqueado) y no por la serie: la serie es
	una fila que comparten todas las facturas y aquí se pide después de calcular la venta con core, así que con otra
	generada entretanto MariaDB la daba por cambiada (1020) y dos recepcionistas a la vez veían un 500 (72A)."""
	user = frappe.session.user
	with act_as("Administrator"):
		row = frappe.get_doc({"doctype": CFE, **values}).insert(ignore_permissions=True, set_name=f"UYCFE-{values['reference_number']}")
	row.db_set({"owner": user, "modified_by": user}, update_modified=False)
	return row.name


def _inline(name: str, client, others: list[str] | None = None) -> None:
	"""Manda la fila recién creada en el momento; lo que no contesta queda «Pending» para el barrido. Lo que core rechaza
	por los datos (4xx) se le dice a quien pulsó, que puede corregir y volver a pulsar. Core guarda también el 4xx bajo
	la `Idempotency-Key` (solo libera los 5xx): la fila no se deshace, queda «Not needed» con el error y se guarda antes
	del error, así el número no vuelve atrás y el siguiente intento lleva la clave siguiente (`F<n+1>`, `NC<k+1>`); con
	la misma clave y otro cuerpo, core respondería 409 idempotency_conflict para siempre.

	Si core la quiere en dos facturas, salen las dos (`_split`, `_send_parts`). `others`: lo que sale junto con esta fila
	(`_refused`); si algo de eso ya está en core no hay error que dar: el movimiento enseña cuál falta y por qué.

	La fila llega ya guardada (`_keep`): aquí solo se vuelve a guardar si se le pone la cotización."""
	row = frappe.get_doc(CFE, name)
	try:
		if _with_fx(row) and not _keep(row):
			return
		connector.store_cfe(name, _send(row, client), status="Sent")
	except CoreError as e:
		if _retryable(e):
			connector._fail(row, e, "Pending")
			return
		if e.status == 422 and _split(row, model.split_parts(e.errors)):
			_send_parts(row.movement, row.name, client)
			return
		if _refused(row, e, "Not needed", others or []):
			return
		refresh_movement(row.movement)
		connector.commit()  # el error de abajo deshace la petición: lo de core ya consumió el número
		if e.status == 422 and model.split_parts(e.errors):
			frappe.throw(SPLIT_REFUSED, Unprocessable)
		needs = _core_needs(e)
		if needs:
			_throw_needs(needs)
		frappe.throw(str(e)[:1000], Unprocessable)
	except connector.ResidenceMissingError as e:  # la nota que espera a su factura, la parte sin cotización
		connector._fail(row, e, "Pending")


def _send_parts(movement: str, task: str, client) -> None:
	"""Manda las facturas «Pending» de una venta partida, en orden: cada una queda guardada antes de pedir la siguiente, y
	se para en la primera que no contesta (la manda el barrido, con su misma clave). El cerrojo del movimiento se vuelve
	a tomar en cada vuelta, y se relee qué falta: si el barrido mandó una entretanto, no se manda otra vez."""
	tried: set[str] = set()
	while True:
		_lock(movement)
		pending = frappe.get_all(CFE, filters={"movement": movement, "task": task, "kind": "Original",
		                                       "status": "Pending"}, order_by="creation asc, name asc", pluck="name")
		if not pending or pending[0] in tried:
			return
		tried.add(pending[0])
		_inline(pending[0], client, _together(frappe.get_doc(CFE, pending[0])))
		connector.commit()


def _core_needs(error: CoreError) -> list[str]:
	"""El 422 de core por el comprador (compute.checkBuyer), como `needs`."""
	return _path_needs({e.get("path") for e in error.errors if isinstance(e, dict)}) if error.status == 422 else []


def _path_needs(paths: set) -> list[str]:
	needs = []
	if "/body/buyer/rut" in paths:
		needs.append("rut")
	if "/body/buyer/doc_number" in paths:
		needs += ["doc_type", "doc", "country"]
	if "/body/buyer/doc_type" in paths and "doc_type" not in needs:
		needs.append("doc_type")
	if "/body/buyer/address" in paths:
		needs += ["address", "city"]
	if "/body/buyer/address/state" in paths:
		needs.append("state")
	if "/body/buyer/address/country" in paths:
		needs.append("address_country")
	return needs


def _throw_needs(needs: list[str]) -> None:
	"""422 con `needs` en la respuesta (como `code` e `invoice` en el 409 de save_movement)."""
	frappe.local.response["needs"] = needs
	try:
		frappe.throw(NEEDS_BUYER, NeedsBuyer)
	except NeedsBuyer as e:
		e.needs = needs
		raise


# --- la API -----------------------------------------------------------------------------------------------------------

def _lock(name: str) -> None:
	"""El movimiento, bloqueado hasta guardar. Solo su fila: `get_doc(…, for_update=True)` bloquea también el hueco de sus
	notas de crédito en el índice, y dos notas de dos movimientos a la vez se esperaban la una a la otra (1213, 72A)."""
	frappe.db.get_value(DOCTYPE, name, "name", for_update=True)


def _movement_for(name: str, *, lock: bool = False):
	if lock:
		_lock(name)
	doc = frappe.get_doc(DOCTYPE, name)
	assert_property_access(doc.property)
	_require_admin_for(doc)  # un manual es de Caja Mayor: solo ADMIN (D-SC-4, D-SC-9)
	return doc


def _locked(name: str):
	"""El movimiento con `SELECT … FOR UPDATE`. Con dos clics a la vez, el que espera al cerrojo puede no llegar a leer
	lo que el otro confirmó: su transacción ya tiene instantánea y MariaDB (`innodb_snapshot_isolation`) responde 1020
	«Record has changed since last read» (QueryDeadlockError), como midió HR-484 en `api._insert`. Hasta aquí la
	petición solo ha leído: se deshace la transacción y se relee en una nueva, que ya ve la factura del otro clic (→ 409
	«ya tiene factura», nunca una doble ni un error de base de datos). Con el turno del hotel tomado (`credit_note`) lo
	repite entera `retry_lost_race`: deshecha aquí, lo soltaba (78D)."""
	try:
		return _movement_for(name, lock=True)
	except frappe.QueryDeadlockError:
		if frappe.flags.kamra_retrying:
			raise
		frappe.db.rollback()
		return _movement_for(name, lock=True)


def _retire_dead(name: str) -> None:
	"""La factura muerta (`_dead`) y las notas que la esperaban pasan a «Not needed»: la siguiente la rehace con los datos
	corregidos y el número siguiente (también el barrido deja de pararse en esa nota). De una venta en dos facturas, las
	que no salieron."""
	for row in frappe.get_all(CFE, filters={"movement": name, "kind": "Original", "status": ["!=", "Not needed"]},
	                          fields=["name", "kind", "status", "core_status", "core_cfe_id"]):
		if not _dead(row):
			continue
		frappe.db.set_value(CFE, row.name, {"status": "Not needed", "error": texts.REDONE})
		for note in frappe.get_all(CFE, filters={"references_cfe": row.name, "kind": "Credit note",
		                                         "status": ["in", ["Pending", "Needs attention"]]}, pluck="name"):
			frappe.db.set_value(CFE, note, {"status": "Not needed", "error": texts.REDONE})


def _check_still_matches(doc, values: dict, invoice: list) -> None:
	"""Una factura que no salió lleva lo que se confirmó entonces. Si el movimiento cambió después (el monto, la moneda, la
	residencia), no sale: se facturaría otra cosa que lo que dice el movimiento (L45-20). Con una de las dos ya emitida,
	primero su nota de crédito; sin ninguna, «Generar factura» hace otra con los datos de ahora."""
	asked = frappe._dict(doc.as_dict())
	asked.update(values, invoice_cfe=values["invoice_cfe"] or invoice[0].name)
	if rules.mismatch(asked):
		todo = ALREADY_INVOICED if any(not _dead(r) for r in invoice) else NEVER_ISSUED
		frappe.throw(f"{rules.INVOICE_MISMATCH}. {todo}", rules.CajaConflict)


def check_retry(movement: str) -> None:
	"""«Reintentar» de Finanzas sobre una factura de Caja Mayor que quedó para revisar (`fiscal.api.retry`)."""
	doc = _locked(movement)
	values, _notes, invoice = _computed(doc)
	if invoice:
		_check_still_matches(doc, values, invoice)


def _check_invoiceable(doc) -> list:
	"""Si se puede facturar. Devuelve las facturas que faltan de una venta en dos (una salió y la otra no, HR-500): solo
	se piden esas, con lo que se confirmó entonces; vacío, la venta entera."""
	values, _notes, invoice = _computed(doc)
	doc.update(values)  # en memoria: lo que dicen ahora sus filas (una rechazada por el aviso de core, muerta)
	if rules.live_invoice(doc):
		missing = [r for r in invoice if _dead(r)]
		if missing:
			_check_still_matches(doc, values, invoice)
			return missing
		frappe.throw(ALREADY_INVOICED, rules.CajaConflict)
	if flt(doc.amount, 2) <= 0:
		frappe.throw(NOT_POSITIVE, Unprocessable)  # un manual negativo es una salida de caja (D-SC-8)
	if doc.resident not in rules.RESIDENT:
		frappe.throw(NEEDS_RESIDENT, Unprocessable)
	return []


def _missing_plan(doc, missing: list, given: dict, on: str | None) -> dict:
	"""Lo que falta de una venta en dos facturas: sus mismas líneas y su comprador, con lo que se corrija en el modal."""
	was = json.loads(missing[0].request_json)["buyer"]
	address = was.get("address") or {}
	default = {**_from_model(was), "address": address.get("street"), "city": address.get("city"),
	           "state": address.get("state"), "address_country": address.get("country")}
	b = _merged(default, given)
	try:
		fx_rate = connector.fx_rate(doc.property, missing[0].currency, on)
	except fx.FxPendingError:
		fx_rate = json.loads(missing[0].request_json).get("fx_rate")
	resident = doc.invoice_resident or doc.resident
	lines = [ln for r in missing for ln in _lines(r)]
	needs = [key for r in missing
	         for key in _needs(b, resident, _lines(r), r.currency, fx_rate, r.cfe_type, doc.property, on=on)]
	return {"buyer": b, "needs": list(dict.fromkeys(needs)), "lines": lines, "cfe_type": missing[0].cfe_type,
	        "export": any(ln.get("tax_category") == model.EXPORT_CATEGORY for ln in lines),
	        "documents": [{"cfe_type": r.cfe_type, "lines": _lines(r)} for r in missing]}


def _reissue(doc, missing: list, given: dict, mail_to: str | None, on: str | None) -> dict:
	"""Vuelve a pedir SOLO las facturas que faltan de la venta, con el número siguiente (core guarda el rechazo bajo la
	clave del anterior) y la fecha `on`. La que salió no se toca. `mail_to`: lo que quedó en el modal, que propone el de la
	que falta."""
	plan = _missing_plan(doc, missing, given, on)
	if plan["needs"]:
		_throw_needs(plan["needs"])
	try:
		_, client = connector.client_for(doc.property, timeout=connector.INLINE_TIMEOUT)
	except CoreError as e:
		if not _retryable(e):
			frappe.throw(str(e)[:1000], Unprocessable)
		client = None  # las manda el barrido
	_retire_dead(doc.name)
	n = frappe.db.count(CFE, {"movement": doc.name, "kind": "Original"})
	for i, row in enumerate(missing, 1):
		number = f"{doc.name}-F{n + i}"
		body = {**json.loads(row.request_json), "buyer": _model_buyer(plan["buyer"]), "invoice_number": number}
		for key in ("fx_rate", "issue_date", "manual", "manual_history"):  # la cotización la pone `_with_fx`
			body.pop(key, None)
		if on:
			body["issue_date"] = on
		_insert({"kind": "Original", "purpose": PURPOSE, "status": "Pending", "property": doc.property,
		         "movement": doc.name, "task": row.task, "reference_number": number, "cfe_type": row.cfe_type,
		         "currency": row.currency, "lines_json": row.lines_json, "request_json": json.dumps(body), "mail_to": mail_to,
		         "issue_date": on, "document_copy": frappe.db.get_value(CFE, row.name, "document_copy")})
	connector.commit()
	if client is not None:
		_send_parts(doc.name, missing[0].task, client)
	refresh_movement(doc.name)
	connector.commit()
	return _movement(frappe.get_doc(DOCTYPE, doc.name))


@frappe.whitelist(methods=READ_METHODS)
@caja_roles(*RES, scope={"name": DOCTYPE})
@reads_only
def preview(name: str, buyer=None, issue_date=None):
	"""Lo que enseña el modal de «Generar factura» (D-SC-4): tipo de comprobante, líneas con su tasa (el IVA va dentro),
	el comprador y lo que la ley pide de él y falta; `export`, si lleva alguna línea de exportación (se guarda la copia del
	documento, sea cual sea el comprobante); `resident_charged`, con qué residencia se cobró la estancia, para avisar si el
	movimiento dice otra, y entonces `reference_amounts`, el total de la reserva; `vat_differs`, si esta factura no lleva el
	IVA con que se cobraron las noches (`_vat_differs`); `amount`, el importe de la factura, y `payments`, de dónde sale cada
	parte (lo del movimiento y lo cobrado en Kamra: `venta.collected`); `still_due`, lo que a la estancia le queda por cobrar, que
	no entra en ella (`venta.still_due`; solo avisa); `main_apart`, lo cobrado en Kamra a la principal del grupo que no va en
	ninguna (`venta.main_apart`; solo avisa); `mail`, a quién se propone mandarla por correo (`envio.propuesto`; de una de dos que
	falta, a quien iba); `platform_later`, la plataforma que cobra la estancia, si aún no llegó: lo suyo
	entra en la cuenta en el check-in y esta factura saldría solo por lo del hotel (solo avisa); `issue`, la fecha de la
	factura y su cotización (`_issue_block`). `buyer` e `issue_date` (opcionales): lo que ya se puso en el modal."""
	doc = _movement_for(name)
	missing = _check_invoiceable(doc)
	if missing:
		other = _date_of_the_other(name)
		on = _chosen(doc.property, issue_date, other)
		plan = _missing_plan(doc, missing, _parse(buyer), on)
		mail = {"to": missing[0].mail_to, "platform": None} if missing[0].mail_to else envio.propuesto(doc.reservation, plan["buyer"]["rut"])
		return {**_previewed(plan, missing=True), "mail": mail, "issue": _issue_block(doc, on, missing[0].currency, other)}
	on = _chosen(doc.property, issue_date) or _proposed(doc)
	try:
		snap = _snapshot(doc, _parse(buyer))
		plan = _plan(doc.property, snap, on=on)
	except CoreError as e:
		if not _retryable(e):
			frappe.throw(str(e)[:1000], Unprocessable)
		b, needs = _asked_without_core(doc.property, snap, on)
		frappe.local.response.update(buyer=b, needs=needs, mail=envio.propuesto(doc.reservation, b["rut"]),
		                             issue=_issue_block(doc, on, doc.currency))
		frappe.throw(CORE_DOWN, CoreDown)
	shown = _previewed({**plan, "documents": _documents(plan["lines"], plan["buyer_block"]["type"] == "rut")})
	charged = _resident_charged_of(doc)
	# el aviso dice también el total de la reserva, por si el movimiento se quedó en el de antes de llegar (HR-503)
	total = _reference_amounts(doc.reservation, doc.property) if charged and charged != doc.resident else None
	left = venta.still_due(doc)
	home = frappe.get_cached_value("Property", doc.property, "currency")
	due = {"amount": model.money(left), "currency": home} if left else None
	main = venta.main_apart(doc)
	return {**shown, "issue": _issue_block(doc, on, doc.currency), "mail": envio.propuesto(doc.reservation, plan["buyer"]["rut"]), "platform_later": _platform_later(doc.reservation), "still_due": due, "main_apart": {"amount": model.money(main), "currency": home} if main else None, "amount": snap["amount"], "payments": snap["payments"], "resident_charged": charged,
	        "reference_amounts": total, "vat_differs": _vat_differs(doc, plan)}


def _platform_later(reservation: str | None) -> str | None:
	"""El canal de una reserva que cobra la plataforma y aún no llegó: lo que ella puso entra en la cuenta en el check-in
	(kamra.channel_payments.post_platform_payment), y su factura se hace después para que salga por todo. Si no, None."""
	from kamra.channel_payments import PLATFORM

	res = frappe.db.get_value("Reservation", reservation, ["status", "ota_collect", "channel"], as_dict=True) \
		if reservation else None
	return (res.channel or "OTA") if res and res.status == "Confirmed" and res.ota_collect == PLATFORM else None


def _vat_differs(doc, plan: dict) -> dict | None:
	"""Si la factura que se prepara no lleva el IVA con que se cobraron las noches de la estancia (L68c-d4-2), en cualquier
	estado de la reserva: {"charged": True, "vat", "currency"}, se cobró con IVA (lo que pagó de IVA, en la moneda de la
	reserva) y sale sin él; {"charged": False}, al revés. Se cobró con IVA si las noches llevan el que paga un residente
	(`residence.iva_charged`, también antes de llegar: el RUT de una empresa uruguaya lo pone al no residente, D-HR-179); la
	factura lo lleva si alguna de esas noches sale con tasa. Solo avisa: el comprobante es el de su comprador (D-HR-179/180) y lo decide
	quien factura (D-HR-153). None sin reserva, con la seña de una cancelada o un no-show (no factura las noches) y donde
	ninguno paga IVA (fuera de temporada)."""
	from kamra_uy.booking import residence
	from kamra_uy.pure import uy_tax

	if not doc.reservation:
		return None
	res = frappe.get_doc("Reservation", doc.reservation)
	if _kind(res) != TOTAL_ROOM_KIND:
		return None
	charged = residence.iva_charged(res)
	# solo las noches en que un residente lo paga: otra línea con tasa no dice nada de ellas
	taxed = residence.iva_rates(res, uy_tax.RESIDENT) or {}
	billed = [model.dec(rate) > 0 for day, rate in plan["night_rates"].items() if taxed.get(day)]
	if charged is None or not billed or charged == any(billed):
		return None
	if not charged:
		return {"charged": False}
	return {"charged": True, "vat": model.money(_vat_charged(res)),
	        "currency": frappe.get_cached_value("Property", res.property, "currency")}


def _vat_charged(res) -> Decimal:
	"""El IVA que se cobró por las habitaciones que entran en la factura de esta: la suya y, si es la principal de un grupo,
	el de las que paga la cuenta del grupo, que factura ella, menos las que tienen su movimiento (su factura es otra) y las
	que no se alojaron. Con una empresa a crédito, que paga esa cuenta, solo la suya. Decía solo el de la principal: 48 de
	96 (70D)."""
	from kamra_uy.booking import residence

	total = residence.tax_charged(res)
	position, _bill = saldo._group_bill(res.get("group_booking"))
	if not position or position.main_name != res.name or position.on_credit:
		return total
	others = [n for n in position.covered if n != res.name]
	apart = set(frappe.get_all(DOCTYPE, filters={"reservation": ("in", others or [""]), "amount": (">", 0)},
	                           pluck="reservation"))
	for other in (frappe.get_doc("Reservation", n) for n in others if n not in apart):
		if _kind(other) == TOTAL_ROOM_KIND:
			total += residence.tax_charged(other)
	return total


def _previewed(plan: dict, missing: bool = False) -> dict:
	"""La respuesta de `preview`. Solo si salen dos facturas (o falta una de las dos, `missing`), `parts`: cada una con su
	importe."""
	def shown(lines: list[dict]) -> list[dict]:
		return [{"rate": ln["rate"], "reason_code": ln["reason_code"], "amount": ln["unit_amount"]} for ln in lines]

	split = {}
	if missing or len(plan["documents"]) > 1:
		split = {"missing": missing, "parts": [
			{"cfe_type": d["cfe_type"], "lines": shown(d["lines"]),
			 "amount": model.money(sum((model.dec(ln["unit_amount"]) for ln in d["lines"]), Decimal(0)))}
			for d in plan["documents"]]}
	return {**split, "cfe_type": plan["cfe_type"], "export": plan["export"], "lines": shown(plan["lines"]),
	        "buyer": plan["buyer"], "needs": plan["needs"]}


@frappe.whitelist(methods=["POST"])
@caja_roles(*RES, scope={"name": DOCTYPE})
def generate(name: str, buyer=None, mail_to=None, issue_date=None):
	"""Emite la factura del movimiento (D-SC-4..7). Toma el movimiento con `SELECT … FOR UPDATE` antes de crear la fila
	UY CFE: con una factura viva, 409; el doble clic reusa la `Idempotency-Key` y core devuelve el mismo CFE (D-SC-5). La
	estancia que cruza el cambio de IVA sale en dos facturas (HR-500); si una salió y la otra no, solo se pide la que
	falta. `mail_to`: a quién se manda por correo cuando esté emitida (101B); sin él, no se manda. `issue_date`: la fecha de
	la factura (112D), con su cotización; la fila la guarda y sale con ella aunque espere. Sin ella, la del día en que salga."""
	mail_to = envio.destino(mail_to)  # una dirección que no vale, antes de emitir nada
	doc = _locked(name)
	missing = _check_invoiceable(doc)
	on = _chosen(doc.property, issue_date, _date_of_the_other(name) if missing else None)
	if missing:
		return _reissue(doc, missing, _parse(buyer), mail_to, on)
	_retire_dead(name)
	snap = _snapshot(doc, _parse(buyer))
	apart = flt(flt(snap["amount"]) - flt(doc.amount), 2)
	n = frappe.db.count(CFE, {"movement": name, "kind": "Original"}) + 1
	reference_number = f"{name}-F{n}"
	sp = f"caja_factura_{frappe.generate_hash(length=8)}"
	frappe.db.savepoint(sp)
	values = {"kind": "Original", "purpose": PURPOSE, "status": "Pending", "property": doc.property, "movement": name,
	          "reference_number": reference_number, "currency": doc.currency, "mail_to": mail_to,
	          "issue_date": on, "request_json": json.dumps({"caja": snap})}
	_remember_address(snap)
	try:
		core_property, client = connector.client_for(doc.property, timeout=connector.INLINE_TIMEOUT)
		plan = _plan(doc.property, snap, client, core_property, on)
	except CoreError as e:
		if not _retryable(e):
			frappe.throw(str(e)[:1000], Unprocessable)
		# core no contesta: la factura queda pedida y la calcula y la manda el barrido cuando vuelva. Lo que la ley pide y ya
		# se sabe que falta se pide ahora: al volver, la pararía (71G)
		needs = _asked_without_core(doc.property, snap, on)[1]
		if needs:
			frappe.db.rollback(save_point=sp)
			_throw_needs(needs)
		row = _insert({**values, **_copy_when_asked(doc.property, snap)})
		connector._fail(frappe.get_doc(CFE, row), e, "Pending")
	else:
		if plan["needs"]:
			frappe.db.rollback(save_point=sp)
			_throw_needs(plan["needs"])
		try:
			body = _body(name, reference_number, snap, plan, on)
		except fx.FxPendingError as e:  # sin la cotización del BCU todavía: sale sola cuando llegue
			row = _insert({**values, **_copy_when_asked(doc.property, snap)})
			connector._fail(frappe.get_doc(CFE, row), e, "Pending")
		else:
			row = _insert({**values, "request_json": json.dumps(body), "lines_json": json.dumps(plan["lines"]),
			               "document_copy": plan["copy_url"]})
			# lo que se ve si se corta: en curso, sin «Generar factura»
			refresh_movement(name, resident=doc.resident, asking=True, apart=apart)
			if _keep(frappe.get_doc(CFE, row)):
				_inline(row, client)
	refresh_movement(name, resident=doc.resident, apart=apart)
	connector.commit()
	return _movement(frappe.get_doc(DOCTYPE, name))


@frappe.whitelist(methods=["POST"])
@caja_roles(*RES)
@rate_limit(key="uy_cfe", limit=5, seconds=3600)
def send_mail(uy_cfe: str, email: str):
	"""«Reenviar» y «Cambiar el correo» de «Ver factura» (101B): la manda ya a `email` o, si todavía no salió y no le toca,
	solo cambia a quién irá. La factura no se toca. Devuelve el movimiento; si el correo anterior ya había salido a otra
	dirección, su `mail` la trae en `earlier`, solo en esta respuesta."""
	movement = frappe.db.get_value(CFE, uy_cfe, "movement")
	if not movement:
		frappe.throw(NOT_A_MOVEMENT_CFE, frappe.DoesNotExistError)
	_movement_for(movement)
	to = envio.destino(email)
	if not to:
		frappe.throw(envio.NO_VALIDO, Unprocessable)
	earlier = envio.reenvia(uy_cfe, to)
	out = _movement(frappe.get_doc(DOCTYPE, movement))
	for block in (out["invoice"], *(out["invoice"].get("parts") or [])) if earlier else ():
		if block["uy_cfe"] == uy_cfe and block["mail"]:
			block["mail"]["earlier"] = earlier
	return out


def _note_lines(original, amount: Decimal) -> list[dict]:
	"""`amount` repartido entre las líneas de la factura en proporción a lo que le queda a cada una (como la nota de
	«Void» del conector, con el IVA dentro igual que la factura)."""
	lines = _lines(original)
	if not lines:
		frappe.throw(NOTE_NOT_YET, rules.CajaConflict)
	credited: dict[str, Decimal] = {}
	for note in frappe.get_all(CFE, filters={"references_cfe": original.name, "kind": "Credit note"},
	                           fields=["status", "core_status", "lines_json"]):
		if _counts(note):
			for ln in _lines(note) or []:
				credited[ln["line_id"]] = credited.get(ln["line_id"], Decimal(0)) + model.dec(ln["amount"])
	left = {ln["line_id"]: model.dec(ln["unit_amount"]) * model.dec(ln.get("quantity") or 1)
	        - credited.get(ln["line_id"], Decimal(0)) for ln in lines}
	return [{"line_id": line_id, "amount": piece} for line_id, piece in connector.spread(amount, left)]


def _by_invoice(invoice: list, notes: list, amount: Decimal) -> list[tuple]:
	"""Cuánto de `amount` acredita cada factura de la venta, [(fila, importe)]. De dos (HR-500), a cada una según lo que
	pagaron sus noches, contando lo ya acreditado: si de una devolución salió una nota y la otra no, pedir lo que falta
	completa la que faltó."""
	if len(invoice) == 1:
		return [(invoice[0], amount)]
	rows = {str(i): r for i, r in enumerate(invoice)}
	done = {i: _credited(r, notes) for i, r in rows.items()}
	target = dict(connector.spread(sum(done.values(), amount), {i: _row_total(r) for i, r in rows.items()}))
	due = {i: max(Decimal(0), model.dec(target.get(i) or 0) - done[i]) for i in rows}
	return [(rows[i], model.dec(piece)) for i, piece in connector.spread(amount, due)]


def _in_hand(doc, amount: Decimal, answer) -> Decimal | None:
	"""Lo contestado a «¿cuánto se le devolvió al huésped en mano?» en una nota por `amount`, además de lo que ya hubiera
	apuntado; None si no hay que preguntarlo (`saldo.note_question`)."""
	ask = saldo.note_question(doc, flt(amount))
	text = cstr(answer).strip().replace(",", ".")
	if ask and not text:
		recorded = {"recorded": _money(ask["recorded"])} if ask.get("recorded") else {}
		frappe.local.response["credit_ask"] = {"amount": _money(amount), "guess": _money(ask["guess"]), "top": _money(ask["top"]),
		                                       **recorded, **saldo.asked_again(doc)}
		frappe.throw((NOTE_ASKS_BESIDES if recorded else NOTE_ASKS).format(amount=_money(amount), currency=doc.currency, **recorded),
		             Unprocessable)
	top = model.dec(_money(ask["top"])) if ask else amount
	if text and (not re.fullmatch(r"\d+(\.\d{1,2})?", text) or model.dec(text) > top):
		frappe.throw(BAD_IN_HAND.format(top=_money(top), currency=doc.currency), Unprocessable)
	return model.dec(text) if ask else None


def _with_in_hand(pieces: list[tuple], in_hand: Decimal | None) -> list[tuple]:
	"""Cada nota con lo suyo de lo contestado (`_in_hand`), a cada una según su importe: los campos que lo guardan."""
	if in_hand is None:
		return [(piece, {}) for piece in pieces]
	parts = dict(connector.spread(in_hand, {str(i): amount for i, (_row, amount) in enumerate(pieces)})) if in_hand else {}
	out = []
	for i, piece in enumerate(pieces):
		hand = min(piece[1], model.dec(parts.get(str(i)) or 0))
		out.append((piece, {"given_in_hand": _money(hand), "given_in_kamra": _money(piece[1] - hand)}))
	return out


def _note_given(doc, in_hand: float) -> None:
	"""Apunta en «Ya se le devolvió» lo contestado en una nota, además de lo que ya hubiera; sin lo que el monto ya bajó. Si su
	habitación ya salió o se canceló y ese dinero había pagado la cuenta del grupo, se quita de ahí, y lo paga lo que le sobre a
	otra que ya salió: hecha la nota tras la última salida, la cuenta cerrada quedaba debiendo (revisión 74, 74D). Alojada y
	con su hoja de salida ya abierta, lo que ese dinero dejó pagado se vuelve a deber (78C; suelta, 78D)."""
	back = round(in_hand - saldo.lowered(doc), 2)
	if back <= saldo.CENT:
		return
	frappe.db.set_value(DOCTYPE, doc.name, {"given_back": round(saldo.given_back(doc) + back, 2), "given_back_by": frappe.session.user,
	                                        "given_back_on": now_datetime()}, update_modified=False)
	res = frappe.db.get_value("Reservation", doc.reservation, ["name", "status", "group_booking"], as_dict=True)
	if res.group_booking and res.status in (saldo.GONE, *saldo.ENDED):
		saldo.give_back(res, noted=res.status == saldo.GONE)
		saldo.pay_late(res)
	elif res.status == saldo.STAY:
		saldo.owed_again(res)


@frappe.whitelist(methods=["POST"])
@caja_roles(*ADMIN, scope={"name": DOCTYPE})
@retry_lost_race(turn=property_of(DOCTYPE, "name"))
def credit_note(name: str, amount, reason: str, guest_in_hand=None, notes_seen=None):
	"""La nota de crédito de la factura viva del movimiento (D-SC-8, D-HR-153 punto 5), por `amount` ≤ lo facturado vivo
	(`invoice.total − invoice.credited`, nunca el monto del movimiento). La total devuelve «Generar factura». De una
	venta en dos facturas, una nota por factura (HR-500).

	`guest_in_hand`: cuánto de ella se le devolvió al huésped en mano, además de lo ya apuntado; el resto ya volvió en Kamra (la
	tarjeta, la pasarela, el mostrador) o no se devolvió. Se pregunta siempre que haya dinero suyo en Caja
	(`saldo.note_question`): sin él, 422 con `credit_ask` (lo que se propone, `guess`, y lo más que puede ser, `top`; de
	una por llegar o alojada, desde cuánto la salida lo volvería a pedir, `spare`, y lo que cuesta, `price`). Queda
	guardado en la nota y en «Ya se le devolvió», que es lo que leen la ficha, la salida y la factura siguiente (D-HR-199).

	`notes_seen`: las notas (`uy_cfe`, en JSON) que tenía delante quien la pide. Con otra más, 409 y no se hace nada: la primera
	pudo perder su respuesta, y la DGI no deshace la segunda (104D). Sin él (un panel de antes), no se mira.

	Espera el turno del hotel, como la salida: a la vez, van una detrás de otra y cada una ve lo que hizo la otra. Lo suelta al
	guardar la nota, antes de mandarla (`_keep`): nadie espera a que contesten core y la DGI (78D)."""
	_locked(name)
	if notes_seen is not None:
		seen = frappe.parse_json(notes_seen)
		if any(r.kind == "Credit note" and r.name not in seen for r in _rows(name)):
			frappe.throw(NOTE_SINCE, rules.CajaConflict)
	refresh_movement(name)
	doc = frappe.get_doc(DOCTYPE, name)
	invoice = _computed(doc)[2]
	issuable = [r for r in invoice if not _dead(r)]
	if invoice and not issuable:
		frappe.throw(NEVER_ISSUED, Unprocessable)
	if not rules.live_invoice(doc):
		frappe.throw(NO_LIVE_INVOICE, rules.CajaConflict)
	if any(not r.core_cfe_id and not r.task for r in issuable):
		# core aún puede partirla en dos (_split): la nota quedaría apuntando a la fila retirada y, delante en la cola, no
		# dejaría salir ninguna (L45, H1)
		frappe.throw(NOTE_NOT_YET, rules.CajaConflict)
	reason = cstr(reason).strip()
	if not reason:
		frappe.throw(NEEDS_REASON, Unprocessable)
	notes = [r for r in _rows(name) if r.kind == "Credit note"]
	live = model.dec(model.money(sum((_row_total(r) - _credited(r, notes) for r in issuable), Decimal(0))))
	text = cstr(amount).strip().replace(",", ".")
	want = model.dec(text) if re.fullmatch(r"\d+(\.\d{1,2})?", text) else Decimal(0)
	if want <= 0 or want > live + FULL_TOLERANCE:
		frappe.throw(BAD_NOTE_AMOUNT.format(live=_money(live), currency=doc.invoice_currency or ""), Unprocessable)
	want = min(want, live)
	in_hand = _in_hand(doc, want, guest_in_hand)
	_note_given(doc, flt(in_hand))
	pieces = [(original, _note_lines(original, piece), said)
	          for (original, piece), said in _with_in_hand(_by_invoice(issuable, notes, want), in_hand)]
	if len(invoice) > 1:  # la nota de una de las dos facturas que core no aceptó: la sustituye esta
		for note in notes:
			if note.status == "Needs attention" and not note.core_cfe_id:
				frappe.db.set_value(CFE, note.name, {"status": "Not needed", "error": texts.REDONE})
	k = frappe.db.count(CFE, {"movement": name, "kind": "Credit note"})
	names = [_insert({"kind": "Credit note", "purpose": PURPOSE, "status": "Pending", "property": doc.property,
	                  "movement": name, "references_cfe": original.name, "reference_number": f"{name}-NC{k + i}",
	                  "reason": reason[:500], "currency": original.currency, "lines_json": json.dumps(lines), **said})
	         for i, (original, lines, said) in enumerate(pieces, 1)]
	try:
		_, client = connector.client_for(doc.property, timeout=connector.INLINE_TIMEOUT)
	except CoreError as e:
		for row in names:
			connector._fail(frappe.get_doc(CFE, row), e, "Pending")
	else:
		refresh_movement(name)  # lo que se ve si se corta: la nota en curso, y no se pide otra vez
		for row in names:
			if not _keep(frappe.get_doc(CFE, row)):
				continue  # la mandó el barrido entretanto
			_inline(row, client, [other for other in names if other != row])
			if frappe.db.get_value(CFE, row, "status") == "Pending":
				break  # core no contesta: las manda el barrido
	refresh_movement(name)
	connector.commit()
	return _movement(frappe.get_doc(DOCTYPE, name))


def _portal_issued_at(value: str) -> str:
	"""La fecha del portal: con hora (`AAAA-MM-DDTHH:MM`, como /facturas) o solo el día (al mediodía de Montevideo, así
	la fecha de facturación es la que se apuntó)."""
	value = cstr(value).strip()
	return f"{value}T12:00" if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) else value


@frappe.whitelist(methods=["POST"])
@caja_roles(*RES)
def record_manual(uy_cfe: str, serie: str, number: str, issued_at: str, unverified_ok: int | str = 0):
	"""El puente sin Gsoft (D-HR-46, D-SC-4): la serie, el número y la fecha que dio el portal de Factura Express, para la
	factura o la nota de crédito de un movimiento (envuelve fiscal.api.record_manual; core acepta el código del tipo de la
	fila, original o nota). Solo ADMIN (71G: recepción no va al portal, llama al Gerente). Si Gsoft ya la había emitido,
	vuelve esa, con `already_issued`; si no se puede saber, 409 con `unverified`, salvo con `unverified_ok`."""
	from kamra_uy.fiscal import api as fiscal_api

	row = frappe.db.get_value(CFE, uy_cfe, ["name", "movement", "kind", "cfe_type", "references_cfe", "property"],
	                          as_dict=True)
	if not row or not row.movement:
		frappe.throw(NOT_A_MOVEMENT_CFE, frappe.DoesNotExistError)
	doc = _locked(row.movement)
	if not is_admin():
		frappe.throw(texts.BY_ADMIN, frappe.PermissionError)
	cfe_type = row.cfe_type
	if not cfe_type and row.kind == "Credit note":
		original_type = frappe.db.get_value(CFE, row.references_cfe, "cfe_type")
		cfe_type = f"nc-{original_type}" if original_type else None
	if cfe_type not in model.TYPE_CODES:
		frappe.throw(UNKNOWN_TYPE, Unprocessable)
	# los papeles ya los comprobó Caja Mayor (Night Auditor no está en los de /facturas): la función, sin su guarda
	done = inspect.unwrap(fiscal_api.record_manual)(uy_cfe, "portal", model.TYPE_CODES[cfe_type][0], serie, number,
	                                                _portal_issued_at(issued_at), unverified_ok=unverified_ok)
	refresh_movement(doc.name)
	connector.commit()
	return {**_movement(frappe.get_doc(DOCTYPE, doc.name)), "already_issued": bool(done.get("already_issued"))}
