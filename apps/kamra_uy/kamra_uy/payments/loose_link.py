"""«Enlace de Pagos Extra» (HR-525): un enlace de pago de solo un importe, que no es de ninguna reserva.

Lo genera un administrador en el panel (`create`) y lleva a la página de pago de la web del hotel sin los pasos ni los
datos de una reserva. Kamra no guarda nada de él: ni folio, ni Payment Link Record, ni caja, ni correos. Core lo guarda,
lo cobra una sola vez y no avisa a Kamra de nada (services/core/src/payments/README.md, «Enlace suelto»), salvo de un
segundo pago que no logra devolver (`webhook._extra_not_refunded`); si se pagó, se mira en Mercado Pago.

La página llama a los mismos tres métodos públicos que «Pagar tu reserva» (`link_page.view`, `pay` y `wallet`, con sus
topes de intentos y su paso en el borde), que traen aquí los tokens con la forma de uno suelto (`pure/loose_link.py`).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import frappe
from frappe.utils import get_system_timezone

from kamra.authz import ADMIN
from kamra_uy.caja.api import caja_roles
from kamra_uy.core.client import CoreError
from kamra_uy.fiscal.texts import desk_text
from kamra_uy.payments import card, link_page, mercadopago
from kamra_uy.pure import link_page as page_rules
from kamra_uy.pure import loose_link as rules
from kamra_uy.pure.payments import (
	CURRENCIES,
	card_code,
	card_idempotency_key,
	card_payment_request,
	card_result,
	core_error_is_logged,
	loose_link_request,
	money_text,
	unsettled,
	wallet_idempotency_key,
)

LOG_TITLE = "kamra_uy: enlace de pago extra"
BAD_AMOUNT = {
	"es": "Escriba un importe mayor que cero.",
	"pt": "Digite um valor maior que zero.",
	"en": "Enter an amount greater than zero.",
}
NOT_CONFIGURED = {
	"es": "Falta configurar los cobros con Mercado Pago.",
	"pt": "Falta configurar os pagamentos com Mercado Pago.",
	"en": "Payments with Mercado Pago are not set up yet.",
}
NOT_CREATED = {
	"es": "No se pudo generar el enlace. Inténtelo de nuevo en unos minutos.",
	"pt": "Não foi possível gerar o link. Tente novamente em alguns minutos.",
	"en": "The link could not be generated. Please try again in a few minutes.",
}


def _log(link_id: str | None, what: str, secrets: tuple[str, ...] = ()) -> None:
	"""El Error Log de un fallo: ni el importe, ni el token de la página, ni nada de la tarjeta o de quien paga."""
	for secret in secrets:
		if secret:
			what = what.replace(secret, card.REDACTED)
	frappe.log_error(title=LOG_TITLE, message=f"enlace {link_id or '-'}: {what}")


def _page(lang: str) -> str | None:
	return rules.page(frappe.conf.get(link_page.CONF_KEY), lang)


@frappe.whitelist(methods=["POST"])
@caja_roles(*ADMIN)
def create(property: str, amount, currency: str) -> dict:
	"""Un enlace nuevo por `amount` (USD o UYU), que vale 72 horas y un pago: {url, amount, currency}."""
	currency = str(currency or "").strip().upper()
	try:
		text = money_text(amount)
	except ValueError:
		frappe.throw(desk_text(BAD_AMOUNT))
	if currency not in CURRENCIES:
		frappe.throw(mercadopago.texts.CURRENCY)
	settings, page = card._settings(property), _page(page_rules.DEFAULT_LANGUAGE)
	if settings is None or not page:
		frappe.throw(desk_text(NOT_CONFIGURED))
	body = loose_link_request(property_code=settings.key_id, amount=text, currency=currency, return_url=page,
	                          expires_at=datetime.now(UTC) + timedelta(hours=rules.HOURS))
	try:
		link = mercadopago.loose_link(settings, body, str(uuid.uuid4()))
		token = rules.make_token(link_page._key(), settings.key_id, link["link_id"])
	except CoreError as error:
		if error.code == "not_configured":
			frappe.throw(desk_text(NOT_CONFIGURED))
		_log(None, f"core no lo creó: {error}")
		frappe.throw(desk_text(NOT_CREATED))
	return {"url": f"{page}#t={token}", "amount": text, "currency": currency}


def _open(token: str) -> tuple[object, str, dict | None, str | None]:
	"""(ajustes de la pasarela, link_id, lo que dice core, por qué no se puede pagar) del enlace de un token. `_Refused`
	con `invalid` si no lo firmó una propiedad que cobra con Mercado Pago."""
	rows = frappe.get_all("Payment Gateway Settings", filters={"enabled": 1, "gateway": mercadopago.GATEWAY},
	                      fields=["name", "key_id"])
	by_code = {row.key_id: row.name for row in rows if row.key_id}
	parsed = rules.parse_token(link_page._key(), by_code, token)
	if not parsed:
		raise card._Refused("invalid")
	code, link_id = parsed
	settings = frappe.get_doc("Payment Gateway Settings", by_code[code])
	try:
		core_link = mercadopago.link_card(settings, link_id)
	except CoreError as error:
		if core_error_is_logged(error.status, error.code):
			_log(link_id, f"core respondió {error.status or 'sin respuesta'} {error.code}")
		return settings, link_id, None, "unavailable"
	expired = page_rules.expired_at(core_link.get("expires_at"), datetime.now(UTC))
	in_process, _ = unsettled(core_link)
	return settings, link_id, core_link, page_rules.remote_refusal(core_link.get("status"), expired, 0, 0, in_process)


def _payable(token: str) -> tuple[object, str]:
	settings, link_id, _, code = _open(token)
	if code:
		raise card._Refused(code)
	return settings, link_id


def view(token: str) -> dict:
	"""Lo mismo que `link_page.view`, sin reserva (`reservation`: None)."""
	try:
		_, _, core_link, code = _open(token)
		core = core_link or {}
		return {"code": code, "reservation": None,
		        "link": {"amount": float(core.get("amount") or 0), "currency": core.get("currency"), "purpose": None,
		                 "expires_at": page_rules.in_zone(core.get("expires_at"), get_system_timezone())},
		        "challenge": unsettled(core_link)[1], **link_page.ways_to_pay(None if code else core_link)}
	except card._Refused as refused:
		return link_page._forbidden({"code": refused.code})
	except Exception:
		_log(None, frappe.get_traceback(with_context=False), (token,))
		frappe.local.response.http_status_code = 503
		return {"code": "unavailable"}


def pay(token: str, card_fields: dict) -> dict:
	"""Cobra el enlace con el token de la tarjeta, como `link_page.pay`: sin importe (core cobra el del enlace) y sin guardar
	el correo, que solo va a Mercado Pago."""
	link_id = None
	secrets = (token, card_fields["card_token"], card_fields["identification_number"], card_fields["payer_email"])
	try:
		settings, link_id = _payable(token)
		try:
			body = card_payment_request(**card_fields)
		except ValueError as error:
			_log(link_id, f"los datos de la tarjeta no pasan: {error}", secrets)
			return card._failed("invalid")
		try:
			return card_result(mercadopago.card_payment(settings, link_id, body, card_idempotency_key(link_id, body["token"])))
		except CoreError as error:
			code = card_code(error.status, error.code)
			if core_error_is_logged(error.status, error.code) or code == "invalid":
				_log(link_id, f"core no aceptó el cobro: {error}", secrets)
			return card._failed(code)
	except card._Refused as refused:
		failed = card._failed(refused.code)
		return link_page._forbidden(failed) if refused.code == "invalid" else failed
	except Exception:
		_log(link_id, frappe.get_traceback(with_context=False), secrets)
		return card._failed("unavailable")


def wallet(token: str) -> dict:
	"""La dirección de Mercado Pago para pagar el enlace con el saldo de la cuenta: {url, code}. Vuelve a esta misma página de
	la web, en su idioma, sin el token (que no sale nunca en una dirección que ve otro servidor)."""
	link_id = None
	try:
		settings, link_id = _payable(token)
		back = _page(frappe.local.lang)
		try:
			reply = mercadopago.wallet_link(settings, link_id, wallet_idempotency_key(link_id, back), back)
		except CoreError as error:
			if core_error_is_logged(error.status, error.code):
				_log(link_id, f"core respondió {error.status or 'sin respuesta'} {error.code}")
			return {"url": None, "code": card_code(error.status, error.code)}
	except card._Refused as refused:
		failed = {"url": None, "code": refused.code}
		return link_page._forbidden(failed) if refused.code == "invalid" else failed
	except Exception:
		_log(link_id, frappe.get_traceback(with_context=False), (token,))
		return {"url": None, "code": "unavailable"}
	url = link_page._http_url(reply.get("url") if isinstance(reply, dict) else None)
	if not url:
		_log(link_id, "core no dio la dirección del saldo")
	return {"url": url, "code": None if url else "unavailable"}
