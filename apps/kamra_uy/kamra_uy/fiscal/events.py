"""Los ganchos de documento del conector fiscal (HR-28), registrados en hooks.py (doc_events).

Ninguno impide trabajar a recepción: un fallo queda en el registro de errores y en UY CFE, nunca en una excepción
que pare el check-in, el cierre o la anulación (como los ganchos de factura electrónica de kamra.localization).
"""

from __future__ import annotations

import re
from decimal import Decimal

import frappe
from frappe.utils import getdate
from kamra.lost_race import LOST

from kamra_uy.fiscal import connector, forfeit, model, texts

# lo que, si cambia con el huésped en casa, cambia el IVA de las noches
IVA_INPUTS = ("status", "check_in_date", "check_out_date", "guest", "id_document", "id_document_discarded",
              "company", "room_type")
GUEST_INPUTS = ("residence_country", "uy_document_country", "id_type", "id_number", "id_file")


def _safe(title: str, fn, *args):
	sp = "kamra_uy_fiscal"
	frappe.db.savepoint(sp)
	try:
		return fn(*args)
	except LOST:
		raise  # la base ya deshizo la transacción entera, y lo que se guardaba con ella
	except Exception:
		frappe.db.rollback(save_point=sp)
		frappe.log_error(title=f"kamra_uy fiscal: {title}")
		return None


def _changed(doc, fields) -> bool:
	before = doc.get_doc_before_save()
	return before is None or any(before.get(f) != doc.get(f) for f in fields)


def _platform_took_iva(doc) -> dict[str, Decimal]:
	"""El IVA que tenía cada noche, si una plataforma mandó otro precio (kamra.channel_manager): entra sin IVA, también
	en las noches que ya lo llevaban. Vacío si no cambió el de ninguna."""
	before = doc.get_doc_before_save()
	if not before or not doc.flags.get("kamra_from_channel"):
		return {}
	was, now = ({str(getdate(r.stay_date)): Decimal(str(r.gst_rate or 0)) for r in d.get("night_rates") or []}
	            for d in (before, doc))
	return was if any(was.get(night, 0) != rate for night, rate in now.items()) else {}


def on_reservation_validate(doc, method=None):
	"""El IVA de cada noche, antes de que Kamra abra el folio y cobre nada (handle_check_in va en on_update)."""
	if doc.status != "Checked In" or not connector.is_uruguay(doc.property):
		return
	was = _platform_took_iva(doc)
	if not was and not _changed(doc, IVA_INPUTS):
		return
	try:
		connector.adjust_iva(doc)
	except Exception:
		if was:
			connector.apply_room_rates(doc, was)  # el que ya se había decidido, noche a noche
		# core caído: mientras vuelve, el IVA de las reglas que Kamra ya usa al reservar, también en el check-in (HR-458): se
		# puede ir antes, y la cuenta se cobra con el IVA con el que saldrá la factura
		frappe.log_error(title="kamra_uy fiscal: ajuste de IVA en el check-in")
		_safe("IVA de la estancia sin core", _iva_without_core, doc)
		before = doc.get_doc_before_save()
		if before is not None and before.status == "Checked In":
			# en el check-in lo repite su tarea del CFE (connector._run_task); ya alojado, una al guardar (HR-460,
			# on_reservation_update)
			doc.flags.uy_iva_unasked = True


def _iva_without_core(doc) -> None:
	from kamra_uy.booking import residence

	rates = residence.iva_rates_in_house(doc)
	if rates:
		connector.apply_room_rates(doc, rates)


def on_reservation_update(doc, method=None):
	before = doc.get_doc_before_save()
	was = before.status if before else None
	if doc.status == "Checked In" and was != "Checked In":
		if connector.is_uruguay(doc.property):
			_safe("país del documento en el check-in", connector.keep_document_country, doc)
		_safe("CFE del check-in", connector.queue_task, doc, "Check-in")
	elif was == "Checked In" and doc.status in ("Confirmed", "Cancelled", "No Show"):
		_safe("check-in deshecho", connector.queue_task, doc, "Void", None, texts.REASON_CHECK_IN_UNDONE)
	elif doc.status == "Checked In" and connector.is_uruguay(doc.property):
		if doc.flags.pop("uy_iva_unasked", None):
			_safe("IVA de la estancia, otra vez", connector.document_changed, doc.name, texts.REASON_STAY)
		elif before.get("company") != doc.get("company"):
			_safe("factura a otra empresa", connector.document_changed, doc.name, texts.REASON_COMPANY)
	elif before and doc.status not in (*connector.AT_HOME, *forfeit.STATUSES) and connector.is_uruguay(doc.property):
		# antes de llegar, con la cuenta ya abierta (una seña) y otro IVA en sus noches (dijo de qué país es su documento,
		# cambió las fechas): lo cargado en ella lleva el mismo (L45-23)
		_safe("IVA de los extras antes de llegar", connector.correct_extra_tax, doc, texts.REASON_STAY)


def on_folio_update(doc, method=None):
	before = doc.get_doc_before_save()
	if doc.status != "Closed" or (before and before.status == "Closed") or not doc.reservation:
		return
	if doc.get("folio_type") == "Account":
		return
	if doc.get("folio_type") == "Group":
		# el maestro de un grupo es de su pagador, no de su ancla si esta no se alojó (HR-375); si no hay ninguna
		# habitación viva, el grupo entero no se alojó y se sale como abajo
		res = frappe.get_doc("Reservation", connector.group_payer(doc))
	else:
		res = frappe.get_doc("Reservation", doc.reservation)
	if res.status in forfeit.STATUSES:
		# lo de una reserva que no se alojó es la seña retenida: la factura fiscal.forfeit (HR-347), no la cuenta
		return
	_safe("ajuste al cerrar la cuenta", connector.queue_task, res, "Close", doc.name)


def on_invoice_cancelled(doc, method=None):
	"""Cancelled Invoice (kamra.folio.cancel_invoice): la nota de crédito de lo que ya no está facturado."""
	reservation = frappe.db.get_value("Folio", doc.folio, "reservation") if doc.folio else None
	if not reservation:
		return
	res = frappe.get_doc("Reservation", reservation)
	if res.status in forfeit.STATUSES:
		# anular la factura de Kamra no cambia lo retenido (HR-347): la nota de crédito la decide forfeit
		return
	reason = texts.REASON_VOID.format(reason=(doc.reason or "").strip()) if doc.reason else texts.REASON_CHECK_IN_UNDONE
	_safe("nota de crédito al anular", connector.queue_task, res, "Void", doc.folio, reason)


def on_guest_update(doc, method=None):
	"""Se corrigió la residencia o el documento de un huésped en casa."""
	if not _changed(doc, GUEST_INPUTS):
		return
	for name in frappe.get_all("Reservation", filters={"guest": doc.name, "status": "Checked In"}, pluck="name"):
		if connector.is_uruguay(frappe.db.get_value("Reservation", name, "property")):
			on_document_changed(name)


def on_document_changed(reservation: str):
	"""El documento de un huésped en casa, o su foto, cambió: al guardar su ficha (on_guest_update) o por donde Kamra lo
	escribe sin eventos (kamra.localization.guest_document_changed: la foto del check-in o de la ficha y los datos del
	check-in, HR-447). El IVA de sus noches y su comprobante, también el que esperaba a ese dato (HR-304)."""
	from kamra_uy.booking import residence

	_redo(reservation, texts.REASON_DOCUMENT)
	_safe("nota de la foto que faltaba", residence.drop_photo_note, reservation)


def on_arriving_document_changed(reservation: str):
	"""Lo mismo con el check-in deshecho: la nota de la foto que faltaba se va cuando llega, antes de volver a entrar."""
	from kamra_uy.booking import residence

	_safe("nota de la foto que faltaba", residence.drop_photo_note, reservation)


def on_stay_company_changed(reservation: str):
	"""La empresa a la que se factura a un huésped en casa cambió por donde Kamra la escribe sin eventos
	(kamra.api.change_stay_company), o se corrigió su RUT: el IVA de sus noches (con RUT es el 10 % todo el año) y la nota
	de crédito y la factura a nombre de quien toca (HR-460)."""
	_redo(reservation, texts.REASON_COMPANY)


def _redo(reservation: str, reason: str) -> None:
	was_total = frappe.db.get_value("Reservation", reservation, "amount_after_tax")
	if not _safe("ajuste de IVA del huésped", connector.readjust, reservation):
		# core caído (HR-460): se puede ir antes de que vuelva, y la cuenta se cobra con el IVA con el que saldrá la factura.
		# La tarea de abajo se lo pregunta otra vez
		_safe("IVA del huésped sin core", connector.readjust, reservation, _iva_without_core)
	_safe("factura con los datos corregidos", connector.document_changed, reservation, reason)
	_safe("enlaces de pago de antes", connector.annul_outdated_links, reservation, was_total)


# ── la ficha de la empresa (HR-460) ──────────────────────────────────────────────────────────────────────────────
def only_uruguay() -> bool:
	"""Si todas las propiedades son de Uruguay: la ficha de la empresa no es de ninguna, y fuera lleva otro número."""
	names = frappe.get_all("Property", pluck="name")
	return bool(names) and all(connector.is_uruguay(n) for n in names)


def on_company_validate(doc, method=None):
	"""Un RUT mal escrito no se guarda: la factura saldría a nombre del huésped sin que nadie lo viera. Solo el que se
	acaba de escribir: lo guardado de antes no impide tocar lo demás."""
	rut = (doc.get("gstin") or "").strip()
	before = doc.get_doc_before_save()
	if not rut or (before and (before.get("gstin") or "").strip() == rut) or not only_uruguay():
		return
	if not model.valid_rut(re.sub(r"[\s.\-/]", "", rut)):
		frappe.throw(texts.desk_text(texts.BAD_RUT).format(rut=rut))


def on_company_update(doc, method=None):
	"""Se corrigió el RUT de una empresa con huéspedes en casa: sus facturas, al bueno."""
	before = doc.get_doc_before_save()
	if not before or (before.get("gstin") or "") == (doc.get("gstin") or ""):
		return
	for name in frappe.get_all("Reservation", filters={"company": doc.name, "status": "Checked In"}, pluck="name"):
		if connector.is_uruguay(frappe.db.get_value("Reservation", name, "property")):
			on_stay_company_changed(name)
