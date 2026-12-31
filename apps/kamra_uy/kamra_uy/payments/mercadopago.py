"""La pasarela «Mercado Pago» de Uruguay para Kamra (HR-30): lo que devuelve `uruguay.payment_provider("Mercado Pago")`.

Kamra no habla con Mercado Pago: pide el enlace y las devoluciones al servicio de cobros (`kamra_uy.core.client`) y
recibe de él avisos firmados (`kamra_uy.payments.webhook`). Implementa lo que piden `kamra.localization`
(`create_link`, `test_link`, `info`, `webhook_folio`, `verify_webhook`; desde HR-429, `cancel_link` y `link_status`) y
`kamra.payments.refund_via_gateway` (`refund`); y lo que `kamra_uy.payments.card` pide para la web: el enlace con su
`public_key`, el cobro con tarjeta y la preferencia del saldo (HR-222). Las credenciales son las del Payment Gateway Settings de la propiedad: `key_id` = el
código de la propiedad en el servicio, `key_secret` = su clave, `webhook_secret` = el secreto de sus avisos.
"""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import frappe
from frappe.utils import date_diff, get_datetime, get_system_timezone, get_url, now_datetime, nowdate

from kamra.lost_race import no_way_back
from kamra_uy.core.client import DEFAULT_TIMEOUT, CoreClient, CoreError, core_base_url
from kamra_uy.payments import estado, texts
from kamra_uy.pure.core_signature import verify
from kamra_uy.pure.payments import (
	CURRENCIES,
	amount_to_float,
	charged_fx,
	link_expires_at,
	link_purpose,
	link_request,
	money_text,
	parse_core_event,
	payment_mode,
	refund_idempotency_key,
	unsettled,
)

GATEWAY = "Mercado Pago"
SIGNUP_URL = "https://www.mercadopago.com.uy/"
WEBHOOK_PATH = "/api/method/kamra_uy.payments.webhook.core_event"
LINKS_PATH = "/v1/payments/links"


# HR-455: core espera a Mercado Pago hasta 45 s en un cobro con tarjeta (CARD_CHARGE_BUDGET_MS): Kamra, algo más
CARD_TIMEOUT = 70


def _client(settings, timeout: float = DEFAULT_TIMEOUT, *, only_asks: bool = False) -> CoreClient:
	"""`only_asks`: preguntar por un enlace, anularlo o alargarlo, que dos veces deja lo mismo que una: la petición que la
	base deshaga después puede repetirse (HR-522)."""
	key = settings.get_password("key_secret", raise_exception=False)
	if not settings.get("key_id") or not key:
		raise CoreError(None, "not_configured", texts.SETTINGS_INCOMPLETE)
	if not only_asks:
		no_way_back()  # lo que se le pida a core ya no se deshace: esa petición no se repite sola (HR-502)
	return CoreClient(core_base_url(), key, timeout=timeout)


def _throw(error: CoreError, failed_text: str):
	if error.code == "not_configured":
		frappe.throw(error.detail or texts.NOT_CONFIGURED)
	if error.retryable or error.status is None:
		frappe.throw(_unavailable())
	frappe.throw(failed_text.format(reason=error.detail or error.code))


def _unavailable() -> str:
	"""Lo lee el huésped en la web (en el idioma de su página) y recepción (en el de su usuario)."""
	lang = str(getattr(frappe.local, "lang", None) or "")[:2] if getattr(frappe.local, "request", None) else ""
	return texts.UNAVAILABLE_WEB.get(lang, texts.UNAVAILABLE)


def _aware(value):
	"""Un Datetime de frappe (sin zona, en la del sistema) con su zona."""
	return get_datetime(value).replace(tzinfo=ZoneInfo(get_system_timezone()))


def create_link(settings, *, amount: float, currency: str, reference: str, description: str, customer: dict,
                notes: dict, return_url: str | None = None, expires_at=None,
                guest_page: bool = False) -> tuple[str, str]:
	"""(link_id, url) de un enlace que el servicio de cobros pide a Mercado Pago. `reference` es el folio.

	`return_url` es adónde vuelve el huésped tras pagar cuando Kamra la pide (la reserva web: /kamra/book?booking=…,
	HR-31); sin ella, `hr_payment_return_url` del sitio o la página /pago. `expires_at` es cuándo deja de cobrar cuando
	Kamra lo pide (el de la web, con su retención; el que manda el hotel, a las 24 h, HR-456; HR-398b: la diferencia de un
	cambio de fechas, a las 2 h, con la solicitud); sin él, la caducidad de la
	retención de la reserva, si la tiene.

	`guest_page` (HR-418: los dos botones de recepción; HR-478: el enlace de la seña de una reserva de la web) da, en vez
	de la página de Mercado Pago, la de la web del hotel («Pagar tu reserva», `link_page.page_url`) con el token firmado
	del enlace y lo pagado en el folio ahora, si el sitio tiene `hr_payment_page_url` y el folio es de una reserva; si
	no, la de Mercado Pago, como siempre. El enlace en core es el mismo en los dos casos."""
	if (currency or "").upper() not in CURRENCIES:
		frappe.throw(texts.CURRENCY)
	folio = frappe.get_doc("Folio", reference)
	status, hold = (frappe.db.get_value("Reservation", folio.reservation, ["status", "hold_expires_on"])
	                if folio.reservation else (None, None))
	now = _aware(now_datetime())
	try:
		body = link_request(
			property_code=settings.key_id,
			folio=folio.name,
			reservation=folio.reservation,
			amount=amount,
			currency=currency,
			purpose=link_purpose(status, bool(folio.get("charges"))),
			guest_name=customer.get("name") or folio.get("guest_name"),
			guest_email=customer.get("email"),
			return_url=return_url or frappe.conf.get("hr_payment_return_url") or get_url("/pago"),
			expires_at=link_expires_at(now, _aware(expires_at or hold)) if (expires_at or hold) else None,
		)
	except ValueError as e:
		frappe.throw(texts.LINK_FAILED.format(reason=e))
	try:
		with estado.intento():
			link = _client(settings).post(LINKS_PATH, body, str(uuid.uuid4()))
	except CoreError as e:
		_throw(e, texts.LINK_FAILED)
	if guest_page and folio.reservation:
		page = _guest_page_url(link["link_id"], folio)
		if page:
			return link["link_id"], page
	return link["link_id"], link["url"]


def loose_link(settings, body: dict, idempotency_key: str) -> dict:
	"""Un enlace suelto (HR-525): {link_id, url…}. CoreError si core no lo crea. Kamra no guarda nada de él."""
	with estado.intento():
		return _client(settings).post(LINKS_PATH, body, idempotency_key)


def _guest_page_url(link_id: str, folio) -> str | None:
	"""La dirección de «Pagar tu reserva» del enlace (HR-418) en el idioma de la reserva, o None sin `hr_payment_page_url`
	o si core dio un enlace que no tiene la forma de los suyos (entonces, la página de Mercado Pago)."""
	from kamra_uy.payments import link_page
	from kamra_uy.pure.link_page import page_language

	if not frappe.conf.get(link_page.CONF_KEY):
		return None
	try:
		token = link_page.token_for(link_id, folio.payments_total)
	except ValueError:
		frappe.log_error(title=link_page.LOG_TITLE,
		                 message=f"folio {folio.name}: core dio un enlace sin la forma de los suyos; va el de Mercado Pago")
		return None
	lang = page_language(frappe.get_doc("Reservation", folio.reservation).get(link_page.LANGUAGE_FIELD))
	url = link_page.page_url(token, lang)
	if not url:
		frappe.log_error(title=link_page.LOG_TITLE,
		                 message=f"folio {folio.name}: {link_page.CONF_KEY} no vale (https, con {{lang}}, sin ? ni #); "
		                         "va el enlace de Mercado Pago")
	return url


def _link_path(link_id: str, tail: str = "") -> str:
	from urllib.parse import quote

	return f"{LINKS_PATH}/{quote(str(link_id), safe='')}{tail}"


def link_card(settings, link_id: str) -> dict:
	"""El enlace tal como lo tiene core (`GET /v1/payments/links/{id}`), con `card: {public_key} | null` (HR-221)."""
	return _client(settings, only_asks=True).get(_link_path(link_id))


def cancel_link(settings, link_id: str) -> dict:
	"""Anula el enlace en core (`POST …/cancel`, HR-429): ya no se cobra y core vence lo que quede en Mercado Pago. Si
	core dice que ya está pagado, `LinkAlreadyPaid` de Kamra (con LINK_ALREADY_PAID), para que no se mande otro encima;
	sin respuesta, UNAVAILABLE. Kamra no toca nada si falla."""
	from kamra.payments import LinkAlreadyPaid

	try:
		return _client(settings, only_asks=True).post(_link_path(link_id, "/cancel"), {}, str(uuid.uuid4()))
	except CoreError as e:
		if e.status == 409 and e.code == "link_paid":
			frappe.throw(texts.LINK_ALREADY_PAID, exc=LinkAlreadyPaid)
		_throw(e, texts.UNAVAILABLE)


def extend_link(settings, link_id: str, expires_at) -> None:
	"""El enlace se manda ahora y vale hasta `expires_at` (`POST …/extend`, HR-456): su plazo cuenta desde el envío."""
	body = {"expires_at": _aware(expires_at).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}
	try:
		_client(settings, only_asks=True).post(_link_path(link_id, "/extend"), body, str(uuid.uuid4()))
	except CoreError as e:
		_throw(e, texts.UNAVAILABLE)


def link_status(settings, link_id: str) -> dict | None:
	"""Lo que dice core del enlace ahora (`GET …`): {status, expires_at, reference, pending_since}; None si core no contesta (la lista de
	enlaces de recepción no se rompe por eso). `reference` es el pago con el que se pagó, el mismo `payment_id` del aviso
	`payment.approved` (`verify_webhook`): con él sabe Kamra si ya está en el folio (HR-429). `pending_since`, desde cuándo
	hay un pago que Mercado Pago no resolvió (HR-444): mientras lo haya no se cobra otro. Una verificación del banco a
	medias no lo es (HR-455): quien la dejó no ha pagado, y su reserva se suelta a su hora como la de quien no lo intentó."""
	try:
		got = link_card(settings, link_id)
	except CoreError:
		return None
	if not isinstance(got, dict):
		return None
	return {"status": got.get("status"), "expires_at": got.get("expires_at"), "reference": got.get("payment_id"),
	        "pending_since": got["pending_payment"].get("since") if unsettled(got)[0] else None}


def card_payment(settings, link_id: str, body: dict, idempotency_key: str) -> dict:
	"""Cobra el enlace con el token de una tarjeta (`POST …/card-payments`, HR-221). CoreError si core no lo cobra."""
	with estado.intento():
		return _client(settings, CARD_TIMEOUT).post(_link_path(link_id, "/card-payments"), body, idempotency_key)


def wallet_link(settings, link_id: str, idempotency_key: str, return_url: str | None = None) -> dict:
	"""La preferencia que solo admite el saldo de Mercado Pago (`POST …/wallet`, HR-221): {"url"}. Una por enlace.

	`return_url`, adónde vuelve el huésped tras pagar; sin ella, la del enlace. Core solo la usa en la primera llamada.
	La `idempotency_key` tiene que ir con el cuerpo (`wallet_idempotency_key(link_id, return_url)`): con otra vuelta y
	la misma clave, core da 409 `idempotency_conflict` (HR-238)."""
	body = {"return_url": return_url} if return_url else {}
	with estado.intento():
		return _client(settings).post(_link_path(link_id, "/wallet"), body, idempotency_key)


def card_last4(settings, reference: str, timeout: float) -> str | None:
	"""Los últimos 4 números de la tarjeta de un pago (`GET /v1/payments/{payment_id}`), para la declaración de la hoja del
	check-in (D-HR-203; kamra.guest_card); None si se pagó sin tarjeta (con saldo de Mercado Pago). CoreError si core no
	contesta en `timeout` segundos en total: recepción se los pregunta al huésped y el check-in sigue."""
	from urllib.parse import quote

	return _ask(settings, f"/v1/payments/{quote(str(reference), safe='')}", timeout).get("card_last_four") or None


# 84A: lo cobrado en otra moneda que la del hotel es lo apuntado si no se aparta más que esto de la cotización de ese día
FX_SLACK = Decimal("0.03")


def desk_card_last4(settings, operation: str, amount: float, timeout: float) -> str | None:
	"""Los últimos 4 números de la tarjeta de un cobro hecho en la cuenta de Mercado Pago del hotel FUERA de Kamra y
	apuntado a mano con su número de operación (84A; kamra.guest_card). Solo si sigue aprobado, sin nada devuelto, y es de lo
	apuntado (`amount`, en la moneda del hotel): el número lo tecleó una persona, y la tarjeta de otro huésped en una hoja
	firmada es peor que preguntar. None si no hay tal cobro, no cuadra o no fue con tarjeta. CoreError como en `card_last4`."""
	try:
		got = _ask(settings, f"/v1/payments/mercadopago/{operation}", timeout)
	except CoreError as e:
		if e.status in (404, 422):
			return None
		raise
	if got.get("status") != "approved" or not got.get("card_last_four") or not _is_that_money(settings.property, amount, got):
		return None
	return got["card_last_four"]


def _ask(settings, path: str, timeout: float) -> dict:
	"""Una pregunta a core, sin repetirla, que tarda como mucho `timeout` segundos en total."""
	connect = min(1.0, timeout / 2)
	return _client(settings, only_asks=True).get(path, timeout=(connect, timeout - connect), retry=False)


def _is_that_money(property: str, amount: float, operation: dict) -> bool:
	"""Si lo que cobró Mercado Pago es lo apuntado: al céntimo en la moneda del hotel; en la otra (pesos o dólares), con la
	cotización del BCU del día del cobro que Kamra ya tiene, la de Caja Mayor. CoreError si no la tiene: se pide al fondo."""
	home = frappe.get_cached_value("Property", property, "currency")
	paid, written = Decimal(operation["amount"]), Decimal(str(round(float(amount), 2)))
	if operation["currency"] == home:
		return paid == written
	if {operation["currency"], home} != {"UYU", "USD"} or not operation.get("paid_at"):
		return False
	from kamra_uy.fiscal import fx
	from kamra_uy.localization.uruguay import DEFAULT_TIMEZONE

	day = datetime.fromisoformat(operation["paid_at"]).astimezone(ZoneInfo(DEFAULT_TIMEZONE)).date()
	rate = fx.stored_rate(property, "USD", day) or fx.last_known(property, "USD", day)
	if not rate:
		fx.fetch_later(property, "USD", day)
		raise CoreError(None, "no_rate", retryable=True)
	worth = written * Decimal(str(rate)) if home == "USD" else written / Decimal(str(rate))
	return abs(paid - worth) <= worth * FX_SLACK


def test_link(link_id: str) -> str:
	"""El modo prueba de Kamra: nada se cobra (lo asienta `kamra.api.simulate_payment_link`)."""
	return get_url("/pago?demo=1")


def info() -> dict:
	return {"gateway": GATEWAY, "webhook_url": get_url(WEBHOOK_PATH), "signup_url": SIGNUP_URL, "needs_webhook": False}


def webhook_folio(payload: bytes) -> str | None:
	"""El folio de un `payment.approved`; de los demás avisos, nada (los asienta el receptor propio)."""
	try:
		event = parse_core_event(payload)
	except ValueError:
		return None
	return event["folio"] if event["type"] == "payment.approved" else None


def verify_webhook(settings, payload: bytes, headers: dict) -> dict | None:
	"""Firmado con el secreto de la propiedad, y de ESA propiedad: con su firma válida, una propiedad no asienta en el
	folio de otra. Devuelve lo que asienta `kamra.payments.settle_payment_link`."""
	secret = settings.get_password("webhook_secret", raise_exception=False)
	ok, _ = verify(secret, headers.get("x-hr-signature"), payload, int(time.time())) if secret else (False, "")
	if not ok:
		frappe.throw("Invalid webhook signature", frappe.PermissionError)
	try:
		event = parse_core_event(payload)
	except ValueError:
		return None
	if event["property"] != settings.key_id:
		frappe.throw("This event belongs to another property", frappe.PermissionError)
	out = {"link_id": event.get("link_id") or "", "reference": event["payment_id"],
	       "amount": amount_to_float(event["amount"]), "mode": payment_mode(event)}
	fx = charged_fx(event)  # D-HR-68: cobrado en otra moneda; `amount` es lo que pedía el enlace
	if fx:
		out["fx"] = {k: fx[k] for k in ("currency", "fx_amount", "exchange_rate")}
	return out


REFUND_KEY_SECONDS = 7 * 24 * 3600
REFUND_DAYS = 180  # los de Mercado Pago para devolver, desde que aprueba el pago


def _unanswered_key(reference: str, amount) -> str:
	return f"kamra_uy_refund_unanswered:{reference}:{money_text(amount)}"


def refund_settled(reference: str, amount, refund_id: str | None, made: bool = True) -> None:
	"""Llegó el aviso de una devolución (hecha o rechazada): si era la que se quedó sin respuesta, ya se sabe cómo acabó,
	y otra igual pedida después es otra. La que core sí contestó no es esa: su aviso no toca la clave guardada.
	Si no se hizo (`made`), su clave ya no sirve: core contestaría siempre lo de la primera vez, y el dinero no salió."""
	if not frappe.cache.get_value(f"kamra_uy_refund_answered:{refund_id}", use_local_cache=False):
		kept = frappe.cache.get_value(_unanswered_key(reference, amount), use_local_cache=False)
		if kept and not made:
			frappe.cache.set_value(f"kamra_uy_refund_not_made:{kept['key']}", 1, expires_in_sec=REFUND_KEY_SECONDS)
		frappe.cache.delete_value(_unanswered_key(reference, amount))


def refund(settings, *, reference: str, amount: float, reason: str, idempotency_key: str | None = None) -> dict:
	"""Pide al servicio que devuelva (parte de) un pago. {"status": "approved" | "pending" | "rejected", "message"}.

	Una pulsación es UNA devolución (HR-444): la clave que ve core sale de `idempotency_key`, la del botón de recepción.
	Si core no contesta, nadie sabe si la pidió: su clave se guarda y la siguiente devolución del mismo pago por el mismo
	importe la usa, aunque venga de otra pulsación, hasta que haya respuesta o llegue su aviso (`refund_settled`). Una rechazada no salió: volver a pulsar pide
	otra, así que esa pulsación ya no repite su clave."""
	paid_on = frappe.db.get_value("Folio Payment", {"reference": reference, "payment_kind": ["!=", "Refund"]}, "posting_date")
	if paid_on and date_diff(nowdate(), paid_on) > REFUND_DAYS:
		frappe.throw(texts.REFUND_TOO_OLD)
	body = {"amount": money_text(amount), "reason": (reason or "").strip()[:500]}
	unanswered = _unanswered_key(reference, amount)
	refused = f"kamra_uy_refund_refused:{reference}:{idempotency_key}"
	kept = frappe.cache.get_value(unanswered, use_local_cache=False)
	if kept:
		key, body = kept["key"], kept["body"]  # el mismo cuerpo: core compara los dos
	elif idempotency_key and not frappe.cache.get_value(refused, use_local_cache=False):
		key = refund_idempotency_key(reference, idempotency_key)
		if frappe.cache.get_value(f"kamra_uy_refund_not_made:{key}", use_local_cache=False):
			key = str(uuid.uuid4())
	else:
		key = str(uuid.uuid4())
	# antes de pedirla: si esta petición muere a medias, la siguiente usa la misma clave
	frappe.cache.set_value(unanswered, {"key": key, "body": body}, expires_in_sec=REFUND_KEY_SECONDS)
	try:
		out = _client(settings).post(f"/v1/payments/{reference}/refunds", body, key)
	except CoreError as e:
		if e.code != "not_configured" and (e.retryable or e.status is None or e.status < 400):
			if not frappe.cache.get_value(unanswered, use_local_cache=False):
				# su aviso llegó antes que la respuesta: salió; pedirla otra vez sería otra
				return {"status": "pending", "message": texts.REFUND_PENDING}
			frappe.throw(texts.REFUND_UNANSWERED)
		frappe.cache.delete_value(unanswered)
		if e.status == 422:
			return {"status": "rejected", "message": texts.REFUND_REJECTED.format(reason=e.detail or e.code)}
		_throw(e, texts.REFUND_REJECTED)
	frappe.cache.delete_value(unanswered)
	if out.get("refund_id"):
		frappe.cache.set_value(f"kamra_uy_refund_answered:{out['refund_id']}", 1, expires_in_sec=REFUND_KEY_SECONDS)
	status = out.get("status")
	if status == "rejected":
		if idempotency_key:
			frappe.cache.set_value(refused, 1, expires_in_sec=REFUND_KEY_SECONDS)
		reason_text = (out.get("error") or {}).get("message") or (out.get("error") or {}).get("code") or ""
		return {"status": "rejected", "message": texts.REFUND_REJECTED.format(reason=reason_text)}
	return {"status": status or "pending",
	        "message": texts.REFUND_REQUESTED if status == "approved" else texts.REFUND_PENDING}
