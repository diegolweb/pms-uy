"""El receptor de los avisos firmados del servicio de cobros (HR-30): cobro, devolución y contracargo en el folio.

`POST /api/method/kamra_uy.payments.webhook.core_event`, con `X-HR-Signature`, `X-HR-Event-Id` y `X-HR-Event-Type`.
Respuestas: cuerpo que no es un aviso → 400; firma mala, propiedad desconocida, `X-HR-Event-Id` cambiado o folio de
otra propiedad → 403; aviso ya recibido → 200 {"duplicate": true}; lo que no se arregla reintentando (folio cerrado,
otra moneda, folio que no existe, todo contracargo, el pago que llega con la reserva ya cancelada, el cobro de un
enlace que recepción anuló —que se asienta igual, HR-429—, el segundo cobro de un enlace y la devolución que no se hizo
—HR-444—) → 200, «Needs attention», un correo a Finanzas y la campana de recepción. El segundo pago sin devolver de un
enlace de pago extra (HR-525), que no es de ningún folio: solo el correo a Finanzas. Un error inesperado no guarda nada y da 500: el servicio reintenta todo lo que no
sea 2xx.

Cada aviso queda en UY Core Event (una vez por `event_id`); cada pago y cada devolución, una vez por su referencia.
"""

from __future__ import annotations

import time

import frappe
from frappe.utils import now_datetime
from kamra.lost_race import wait_turn

from kamra_uy.payments import payer, texts
from kamra_uy.payments.mercadopago import GATEWAY, refund_settled
from kamra_uy.pure.core_signature import verify
from kamra_uy.pure.payments import EXTRA_NOT_REFUNDED, amount_to_float, charged_fx, parse_core_event
from kamra_uy.savepoint import deshaz_hasta

EVENT_DOCTYPE = "UY Core Event"
APPLIED, DUPLICATE, NEEDS_ATTENTION = "Applied", "Duplicate", "Needs attention"
_KIND = {"payment.approved": texts.KIND_PAYMENT, "payment.refunded": texts.KIND_REFUND,
         "payment.refund_rejected": texts.KIND_REFUND_REJECTED, "payment.charged_back": texts.KIND_CHARGEBACK}
# una reserva así ya no espera ningún pago: si llega uno (la retención venció mientras el huésped pagaba), es tardío
LATE = ("Cancelled", "No Show")


class InvalidEvent(frappe.ValidationError):
	http_status_code = 400


@frappe.whitelist(allow_guest=True, methods=["POST"])
def core_event():
	"""Lo llama el servicio de cobros; la ruta la fija el servicio (`x-hr-target-path`)."""
	headers = {k.lower(): v for k, v in (frappe.request.headers or {}).items()}
	out = receive_with_retry(frappe.request.get_data() or b"", headers)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional
	return out


_LOST_TRANSACTION_ATTEMPTS = 3


def receive_with_retry(payload: bytes, headers: dict) -> dict:
	"""`receive`, otra vez desde una transacción limpia cuando la base de datos tiró aquella en la que corría (un
	interbloqueo o el 1020 del aislamiento por instantánea: QueryDeadlockError). Tras el último intento lo lanza: la
	respuesta no es 2xx y el servicio de cobros manda el aviso de nuevo; no se guardó nada de él, así que se asienta una
	vez (HR-365)."""
	for attempt in range(1, _LOST_TRANSACTION_ATTEMPTS + 1):
		try:
			return receive(payload, headers)
		except frappe.QueryDeadlockError:
			frappe.db.rollback()
			if attempt == _LOST_TRANSACTION_ATTEMPTS:
				raise


def receive(payload: bytes, headers: dict) -> dict:
	"""Comprueba, deduplica, asienta y guarda un aviso. `headers` en minúsculas."""
	try:
		event = parse_core_event(payload)
	except ValueError as e:
		frappe.throw(str(e), InvalidEvent)
	settings = _settings_for(event["property"])
	secret = settings.get_password("webhook_secret", raise_exception=False)
	ok, _ = verify(secret, headers.get("x-hr-signature"), payload, int(time.time())) if secret else (False, "")
	if not ok:
		frappe.throw("Invalid webhook signature", frappe.PermissionError)
	if headers.get("x-hr-event-id") != event["event_id"]:
		frappe.throw("The event id does not match the signed event", frappe.PermissionError)
	prop = settings.property
	# HR-518: con la firma ya buena, detrás de quien esté reservando o cobrando: con la reserva leída antes, chocaba con
	# recepción las tres veces y el pago no se asentaba hasta el reenvío
	wait_turn(prop)
	if frappe.db.exists(EVENT_DOCTYPE, event["event_id"]):
		return {"duplicate": True}
	if event["type"] == EXTRA_NOT_REFUNDED:
		return _extra_not_refunded(event, prop)
	folio_property = frappe.db.get_value("Folio", event["folio"], "property")
	if folio_property and folio_property != prop:
		frappe.throw("This event belongs to another property", frappe.PermissionError)
	folio = event["folio"] if folio_property else None

	status, detail, action = _apply(event, folio, prop, payload, headers)
	doc = frappe.get_doc({
		"doctype": EVENT_DOCTYPE, "event_id": event["event_id"], "event_type": event["type"],
		"core_property": event["property"], "property": prop, "folio": folio, "payment_id": event["payment_id"],
		"refund_id": event.get("refund_id"), "status": status, "detail": detail, "received_at": now_datetime(),
	}).insert(ignore_permissions=True)
	if action:
		_mail_finance(doc, event, action)
		_ring_the_desk(doc, event, action)
	if event["type"] in ("payment.refunded", "payment.refund_rejected"):
		refund_settled(event["payment_id"], event["amount"], event.get("refund_id"), made=event["type"] == "payment.refunded")
	return {"ok": True, "status": status}


def _extra_not_refunded(event: dict, prop: str) -> dict:
	"""HR-525: un enlace de pago extra se cobró dos veces y, a las 24 horas, Mercado Pago no devolvió el segundo pago. Lo
	devuelve una persona en Mercado Pago: un correo a Finanzas y nada más (ni folio, ni caja, ni campana: de esos enlaces solo
	saben los administradores). Si no hay a quién o no se puede mandar, la campana, para que no se quede callado."""
	doc = frappe.get_doc({
		"doctype": EVENT_DOCTYPE, "event_id": event["event_id"], "event_type": event["type"],
		"core_property": event["property"], "property": prop, "payment_id": event["payment_id"],
		"refund_id": event["refund_id"], "status": NEEDS_ATTENTION,
		"detail": f"extra link paid twice: refund it in Mercado Pago ({event['provider_payment_id'][:60]})",
		"received_at": now_datetime(),
	}).insert(ignore_permissions=True)
	from frappe.utils import escape_html
	from kamra.notifications import in_desk_language, record

	from kamra_uy.fiscal.texts import desk_text

	subject = in_desk_language(prop, lambda: desk_text(texts.EXTRA_SUBJECT)).format(
		property=frappe.get_cached_value("Property", prop, "property_name") or prop)
	body = in_desk_language(prop, lambda: desk_text(texts.EXTRA_BODY)).format(
		amount=escape_html(in_desk_language(prop, lambda: _extra_amount(event))),
		payment=escape_html(event["provider_payment_id"]))
	if not _send_finance(doc, subject, body):
		record(prop, "finance", subject)
	return {"ok": True, "status": NEEDS_ATTENTION}


def _extra_amount(event: dict) -> str:
	"""Lo que falta por devolver como se ve en Mercado Pago (en lo que cobró) y, si es otra moneda, lo que pedía el enlace."""
	from kamra_uy.notifications.formato import importe
	from kamra_uy.pure.contact import language

	lang = language(frappe.local.lang)
	asked, charged = importe(event["amount"], event["currency"], lang), event.get("charged")
	return f"{importe(charged['amount'], charged['currency'], lang)} ({asked})" if charged else asked


def _settings_for(core_property: str):
	name = frappe.db.get_value("Payment Gateway Settings",
	                           {"gateway": GATEWAY, "enabled": 1, "key_id": core_property})
	if not name:
		frappe.throw("No property takes Mercado Pago payments with this code", frappe.PermissionError)
	return frappe.get_doc("Payment Gateway Settings", name)


def _apply(event: dict, folio: str | None, prop: str, payload: bytes, headers: dict) -> tuple[str, str, str | None]:
	"""(estado, detalle sin datos personales, qué hacer si lo tiene que revisar Finanzas)."""
	if not folio:
		return NEEDS_ATTENTION, f"folio_not_found: {event['folio'][:140]}", texts.ACTION_NO_FOLIO
	from kamra_uy.payments import link_page

	currency = (frappe.get_cached_value("Property", prop, "currency") or "").upper()
	if currency != event["currency"]:
		link_page.forget_payer_email_of(folio, event)  # HR-427: ese pago no se asienta, su correo no se usa
		return NEEDS_ATTENTION, f"currency {event['currency']} != {currency or '-'}", texts.ACTION_CURRENCY
	if event["type"] == "payment.refund_rejected":  # HR-444: se dijo «se está devolviendo» y Mercado Pago no la hizo
		return NEEDS_ATTENTION, "refund not made: ask again", texts.ACTION_REFUND_REJECTED
	if event["type"] == "payment.approved" and _booking_status(folio) in LATE:
		return _late_payment(folio, payload, headers, event)
	if frappe.db.get_value("Folio", folio, "status") == "Closed":
		link_page.forget_payer_email_of(folio, event)  # HR-427: ídem
		return NEEDS_ATTENTION, "folio_closed", texts.ACTION_FOLIO_CLOSED

	from kamra import payments

	kind = event["type"]
	if kind == "payment.approved":
		from kamra_uy.notifications import confirmation

		antes = _booking_status(folio)  # HR-413 (C-2): antes de asentar, que la retenida la confirma el propio pago
		# HR-429 (C1 = A): el cobro de un enlace que recepción anuló (o sustituyó) se asienta igual y lo revisa Finanzas
		anulado = frappe.db.get_value("Payment Link Record", {"link_id": event["link_id"]}, "state") in (
			"Annulled", "Replaced")
		# HR-427: sin correo del huésped, el de quien pagó en «Pagar tu reserva»: su confirmación o su «pago», con el
		# recibo, van a él (el gancho de la reserva que confirma una retenida y _mail_the_payment)
		quien_paga = link_page.payer_email_for(folio, event["link_id"])
		from kamra_uy.receipts import issue

		with confirmation.al_pagador(frappe.db.get_value("Folio", folio, "reservation"), quien_paga):
			# HR-427 (D-HR-112): con el huésped ya alojado, la línea del enlace también lleva recibo (receipts.model)
			frappe.flags[issue.STAY_LINK_FLAG] = antes == "Checked In"
			try:
				out = payments.handle_webhook(GATEWAY, payload, headers)
			finally:
				frappe.flags[issue.STAY_LINK_FLAG] = False
			if out.get("ignored"):
				if quien_paga:
					link_page.forget_payer_email(folio)  # HR-427: core no lo asienta; su correo no se usa
				return NEEDS_ATTENTION, "ignored by the gateway door", texts.ACTION_NO_FOLIO
			_remember_payer(folio, event)
			if out.get("posted") and antes in ("Confirmed", "Checked In"):
				_mail_the_payment(folio, event, antes)
		if quien_paga:
			link_page.forget_payer_email(folio)
		if not out.get("posted"):
			return DUPLICATE, "payment already posted", None
		if anulado:
			return NEEDS_ATTENTION, "paid on an annulled link: posted" + _charged_note(event), texts.ACTION_ANNULLED_LINK
		if event.get("already_paid_by"):  # HR-444: el enlace ya estaba pagado con otro pago
			return NEEDS_ATTENTION, "second payment of the same link: posted" + _charged_note(event), texts.ACTION_SECOND_PAYMENT
		return APPLIED, "posted" + _charged_note(event), None

	payment_id = event["payment_id"]
	doc = frappe.get_doc("Folio", folio)
	mode = next((p.mode for p in doc.payments if p.reference == payment_id and p.payment_kind != "Refund"),
	            None) or "Payment Link"
	amount = amount_to_float(event["amount"])
	if kind == "payment.refunded":
		out = payments.record_gateway_refund(
			folio, payments.gateway_refund_reference("refund", payment_id, event["refund_id"]), amount, mode,
			texts.REFUND_REASON, fx=charged_fx(event))
		return _refund_outcome(out, None)

	# contracargo: lo que quedaba del pago, y siempre lo revisa una persona
	left = round(amount - payments.refunded_for_payment(doc, payment_id), 2)
	if left <= 0:
		return NEEDS_ATTENTION, "chargeback of a payment already refunded: nothing posted", texts.ACTION_CHARGEBACK
	out = payments.record_gateway_refund(
		folio, payments.gateway_refund_reference("chargeback", payment_id), left, mode, texts.CHARGEBACK_REASON)
	if out.get("reason") == "duplicate":
		return DUPLICATE, "chargeback already posted", None
	return NEEDS_ATTENTION, f"chargeback posted: {left:.2f}", texts.ACTION_CHARGEBACK


def _mail_the_payment(folio: str, event: dict, antes: str = "Confirmed") -> None:
	"""HR-413 (C-2, el fundador, 03-12): el enlace o la tarjeta de la web que paga una reserva que ya estaba confirmada
	manda al huésped el correo de ese pago, con su recibo (kamra_uy.notifications.pago.tras_pago: nunca lanza). La línea
	es la de la referencia del pago (kamra.payments.settle_payment_link: una por referencia y folio). La que confirma una
	retenida ya lleva su confirmación (confirmation.on_reservation_update): aquí no pasa. HR-427 (el fundador, 05-12): con el
	huésped ya alojado (`antes` Checked In), también: su «pago» con el recibo (pago.ENLACE_ALOJADO). HR-466: venga de donde
	venga la reserva (`por_enlace`)."""
	from kamra_uy.notifications import pago

	reservation = frappe.db.get_value("Folio", folio, "reservation")
	fila = frappe.db.get_value("Folio Payment", {"parenttype": "Folio", "parent": folio,
	                                             "reference": event["payment_id"], "payment_kind": ["!=", "Refund"]},
	                           "name")
	if reservation:
		pago.tras_pago(reservation, pago.ENLACE_ALOJADO if antes == pago.ALOJADO else "Confirmed", fila, True)


def _remember_payer(folio: str, event: dict) -> None:
	"""HR-360: el documento de quien pagó queda en la reserva; si la seña retenida ya esperaba un documento, se rehace."""
	reservation = payer.remember(folio, event)
	if not reservation:
		return
	from kamra_uy.fiscal import forfeit

	if forfeit._waiting_document(reservation):
		forfeit._safe("seña retenida: documento de quien pagó", forfeit.queue, frappe.get_doc("Reservation", reservation))


def _charged_note(event: dict) -> str:
	"""D-HR-68: lo que Mercado Pago cobró en otra moneda, para quien mire el aviso («; charged UYU 4478.14 at 40.71»)."""
	fx = charged_fx(event)
	return f"; charged {fx['currency']} {event['charged']['amount']} at {fx['charged_rate']}" if fx else ""


def _booking_status(folio: str) -> str | None:
	reservation = frappe.db.get_value("Folio", folio, "reservation")
	return frappe.db.get_value("Reservation", reservation, "status") if reservation else None


def _late_payment(folio: str, payload: bytes, headers: dict, event: dict) -> tuple[str, str, str | None]:
	"""El pago de una reserva que ya no lo esperaba (HR-31): el dinero existe, así que se asienta si el folio está
	abierto, y desde ahí se puede devolver; pero la reserva NO se reactiva sola (su habitación pudo venderse otra vez).
	Siempre lo revisa Finanzas."""
	if frappe.db.get_value("Folio", folio, "status") == "Closed":
		return NEEDS_ATTENTION, "late payment: folio closed, not posted", texts.ACTION_LATE_PAYMENT
	from kamra import payments

	out = payments.handle_webhook(GATEWAY, payload, headers)
	if out.get("ignored"):
		return NEEDS_ATTENTION, "ignored by the gateway door", texts.ACTION_NO_FOLIO
	_remember_payer(folio, event)
	from kamra_uy.payments import link_page

	link_page.forget_payer_email(folio)  # HR-427: una reserva que ya no lo esperaba no manda el correo del pago
	if not out.get("posted"):
		return DUPLICATE, "payment already posted", None
	return NEEDS_ATTENTION, "late payment: posted", texts.ACTION_LATE_PAYMENT


def _refund_outcome(out: dict, action: str | None) -> tuple[str, str, str | None]:
	if out.get("posted"):
		return APPLIED, "posted", action
	if out.get("reason") == "duplicate":
		return DUPLICATE, "refund already posted", None
	return NEEDS_ATTENTION, str(out.get("reason") or "not posted"), texts.ACTION_FOLIO_CLOSED


def _finance_users() -> list[str]:
	holders = frappe.get_all("Has Role", filters={"role": "Finance", "parenttype": "User"}, pluck="parent")
	if not holders:
		return []
	users = frappe.get_all("User", filters={"name": ["in", holders], "enabled": 1}, pluck="name")
	return sorted(u for u in users if u not in ("Administrator", "Guest"))


def _amount_text(doc, event: dict) -> str:
	"""El importe, escrito como el texto que lo lleva: en el idioma de recepción, no en el de la petición de core."""
	from kamra.localization import money_text
	from kamra.notifications import in_desk_language

	return in_desk_language(doc.property, lambda: money_text(doc.property, amount_to_float(event["amount"])))


def _ring_the_desk(doc, event: dict, action: str) -> None:
	"""HR-444: la campana de recepción, además del correo a Finanzas (que puede no tener a nadie): un cobro para revisar
	no se queda callado. `record` nunca lanza."""
	from kamra.notifications import record

	reservation = frappe.db.get_value("Folio", doc.folio, "reservation") if doc.folio else None
	record(doc.property, "front-desk", texts.BELL.format(
		reservation=reservation or event["folio"], kind=_KIND[event["type"]],
		amount=_amount_text(doc, event), action=action),
		doctype="Folio" if doc.folio else None, name=doc.folio, route=f"/billing/{doc.folio}" if doc.folio else None)


def _mail_finance(doc, event: dict, action: str) -> None:
	from frappe.utils import escape_html

	prop_name = frappe.get_cached_value("Property", doc.property, "property_name") or doc.property
	subject = texts.REVIEW_SUBJECT.format(property=prop_name)
	message = f"<p>{escape_html(subject)}</p>" + texts.REVIEW_BODY.format(
		kind=_KIND[event["type"]], folio=escape_html(event["folio"]),
		amount=escape_html(_amount_text(doc, event)),
		action=escape_html(action))
	_send_finance(doc, subject, message)


def _send_finance(doc, subject: str, message: str) -> bool:
	"""Si el correo quedó en la cola de alguien de Finanzas."""
	recipients = _finance_users()
	if not recipients:
		return False
	# El aviso vale más que su correo: si no se puede encolar (sin cuenta saliente, sendmail LANZA OutgoingEmailError,
	# HTTP 501), se deshace solo el correo, el aviso se guarda y queda en «Needs attention», y el porqué va al Error Log
	# del aviso. Antes, el error tumbaba la transacción entera y core reintentaba un aviso que nunca entraba (HR-224).
	savepoint = "kamra_uy_mail_finance"
	frappe.db.savepoint(savepoint)
	try:
		frappe.sendmail(recipients=recipients, subject=subject, message=message,
		                reference_doctype=EVENT_DOCTYPE, reference_name=doc.name)
	except Exception as e:
		deshaz_hasta(savepoint)
		frappe.log_error(title="kamra_uy cobros: correo a Finanzas sin enviar",  # sin traza: ni destinatarios ni locales
		                 message=f"{type(e).__name__}: {e}", reference_doctype=EVENT_DOCTYPE, reference_name=doc.name)
		return False
	frappe.db.release_savepoint(savepoint)
	return True
