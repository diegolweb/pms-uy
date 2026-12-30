"""«Pagar tu reserva» en la web del hotel: la página a la que llevan los enlaces de pago de recepción (HR-418) y el de
la reserva hecha en la web (HR-478).

Con `hr_payment_page_url` en la configuración del sitio (`https://<web>/{lang}/reserva/pagar`), los dos botones de
recepción de Kamra («Enviar enlace de pago» del panel de la reserva y el enlace del folio) y el enlace de la seña de una
reserva de la web (`public_api._deposit_link`, HR-478) dan al huésped `<plantilla>#t=<token>` en vez de la página de
Mercado Pago (`mercadopago.create_link`). Sin ella, todo como antes.

El enlace es el de siempre: core lo crea con los pesos fijados al dólar del BCU de la víspera hábil (HR-410) y el pago,
venga de la tarjeta de esta página o del saldo de Mercado Pago, vuelve por el aviso firmado de core a
`settle_payment_link` en ESE folio (el Advance, la confirmación y el correo de HR-413). Aquí no se toca nada de eso.

Las tres llamadas son públicas (sin sesión, solo POST, con su `rate_limit`) y se apoyan en el token firmado del enlace
(`kamra_uy.pure.link_page`):

- `view(token)`: lo que enseña la página (los datos de la reserva, este pago y, si se puede pagar con tarjeta, la clave
  pública y los pesos); `code` dice por qué no se puede pagar.
- `pay(token, …)`: cobra con el token de un solo uso del Card Payment Brick, sin importe: core cobra el del enlace y
  solo compara los pesos que vio el huésped (`charge_changed`, HR-366).
- `wallet(token)`: la preferencia de Mercado Pago que solo admite el saldo; vuelve a la vuelta del enlace (/pago).

HR-525: las tres sirven también a los enlaces de pago sueltos, que no son de ninguna reserva: un token con su forma va a
`kamra_uy.payments.loose_link`, que no toca nada de Kamra.

Antes de pedir nada a core, `pay` y `wallet` comprueban lo mismo que `view` (D-S418-3, en `_payable_link`): un enlace
que no se puede pagar no llega nunca al cobro. Ni el token de la página, ni el de la tarjeta, ni el documento, ni el
email salen en un Error Log.

HR-427 (el fundador, 05-12): sin correo del huésped, la página le pide el suyo a quien paga (HR-424) y le promete el
recibo por correo. `pay` lo deja en el folio junto al enlace (PAYER_EMAIL_FIELD y PAYER_LINK_FIELD, sin historial, como
el documento de HR-360) ANTES de cobrar, porque el aviso de core puede llegar antes de que `pay` termine; el aviso
(kamra_uy.payments.webhook) lo usa como destinatario del correo de ese pago (confirmation.al_pagador) y lo borra; una
tarjeta rechazada también lo borra. Nunca va al huésped: quien paga puede ser otro. Los dos campos los crea `ensure_fields` (after_install y after_migrate).
"""

from __future__ import annotations

from datetime import UTC, datetime
from functools import cached_property

import frappe
from frappe.rate_limiter import rate_limit
from frappe.utils import date_diff, get_system_timezone

from kamra import sold_terms
from kamra.business_date import booked_to_arrive_now
from kamra.guest_email import is_relay, of_booking
from kamra.public_api import GUEST_AGENT, _hold_is_live
from kamra.reads import reading
from kamra.token_limit import rate_limit_token
from kamra_uy.core.client import CoreError
from kamra_uy.payments import card, mercadopago
from kamra_uy.pure import link_page as rules
from kamra_uy.pure import loose_link as loose_rules
from kamra_uy.pure.payments import (
	CURRENCIES,
	EMAIL_MAX,
	card_code,
	card_idempotency_key,
	card_payment_request,
	card_result,
	core_error_is_logged,
	is_payer_email,
	unsettled,
	wallet_idempotency_key,
)

CONF_KEY = "hr_payment_page_url"
MODULE = "Kamra UY"
PAYER_EMAIL_FIELD = "uy_link_payer_email"  # HR-427: el correo que escribió quien paga, si la reserva no tiene
PAYER_LINK_FIELD = "uy_link_payer_link"  # el enlace de ese pago: el correo solo vale para él
FIELDS = {
	"Folio": [
		{"fieldname": PAYER_LINK_FIELD, "label": "Enlace pagado con el correo de quien paga", "fieldtype": "Data",
		 "read_only": 1, "hidden": 1, "no_copy": 1, "print_hide": 1, "insert_after": "payment_link_amount",
		 "module": MODULE},
		{"fieldname": PAYER_EMAIL_FIELD, "label": "Correo de quien paga el enlace", "fieldtype": "Data",
		 "length": EMAIL_MAX, "read_only": 1, "hidden": 1, "no_copy": 1, "print_hide": 1, "insert_after": PAYER_LINK_FIELD,
		 "module": MODULE,
		 "description": "HR-427: el que escribió en «Pagar tu reserva» quien paga una reserva sin correo; el recibo de ese "
		                "pago va a él. Se borra al llegar el pago."},
	],
}
RENEWED_SECONDS = 7 * 24 * 3600  # más que lo que se guarda una habitación con un pago en revisión
LOG_TITLE = "kamra_uy: página de pago del enlace de recepción"
LANGUAGE_FIELD = "uy_booking_language"


class _Link:
	"""Un enlace de la página ya comprobado: su folio, su reserva, lo que dice core y por qué no se paga (`code`)."""

	def __init__(self, folio, res, link_id: str, cents: int, settings, core_link: dict | None, code: str | None):
		self.folio, self.res, self.link_id, self.cents = folio, res, link_id, cents
		self.settings, self.core_link, self.code = settings, core_link, code

	@cached_property
	def account(self) -> dict | None:
		"""{total, paid, due} de la cuenta del enlace ahora (kamra.payments.folio_account), o None si no se puede saber."""
		from kamra.payments import folio_account

		return folio_account(self.folio)

	@cached_property
	def most(self) -> float | None:
		"""Lo más que puede cobrar el enlace ahora: lo pendiente de su cuenta (`account`) y, de una estadía por llegar o
		alojada, nunca lo ya pagado en Caja Mayor (`kamra.payments.most_a_link_may_charge`, D-HR-172, HR-553d)."""
		from kamra.payments import most_a_link_may_charge

		return most_a_link_may_charge(self.folio, self.account) if self.account else None

	def charges_too_much(self, amount) -> bool:
		return rules.charges_too_much(amount, self.most) if self.account else False


def ensure_fields() -> None:
	"""Crea o pone al día los campos del Folio (after_install, after_migrate). Idempotente."""
	from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

	create_custom_fields(FIELDS, update=True)


def payer_email_for(folio: str | None, link_id: str | None) -> str | None:
	"""HR-427: el correo que escribió quien paga el enlace `link_id` del folio, o None (otro enlace, o ninguno)."""
	if not folio or not link_id:
		return None
	got = frappe.db.get_value("Folio", folio, [PAYER_LINK_FIELD, PAYER_EMAIL_FIELD], as_dict=True)
	if not got or got.get(PAYER_LINK_FIELD) != str(link_id):
		return None
	return got.get(PAYER_EMAIL_FIELD) or None


def forget_payer_email_of(folio: str | None, event: dict) -> None:
	"""HR-427: el correo de quien pagó fuera del folio si el aviso `payment.approved` de SU enlace no llega a asentarse
	(core lo ignora, folio cerrado, otra moneda): ese pago ya no manda correo y es un dato personal."""
	if event.get("type") == "payment.approved" and payer_email_for(folio, event.get("link_id")):
		forget_payer_email(folio)


def forget_payer_email(folio: str | None) -> None:
	"""HR-427: el correo de quien pagó fuera del folio, en cuanto su pago llegó (es un dato personal)."""
	if folio and frappe.db.get_value("Folio", folio, PAYER_EMAIL_FIELD):
		frappe.db.set_value("Folio", folio, {PAYER_LINK_FIELD: None, PAYER_EMAIL_FIELD: None}, update_modified=False)


def _remember_payer_email(link: _Link, email: str) -> None:
	"""HR-427: el correo de quien paga, en el folio junto a su enlace y confirmado antes de cobrar (el aviso de core
	puede llegar antes de que `pay` termine). Sin historial de cambios: es un dato personal."""
	frappe.db.set_value("Folio", link.folio.name, {PAYER_LINK_FIELD: link.link_id, PAYER_EMAIL_FIELD: email},
	                    update_modified=False)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- el correo de quien paga, en el folio antes de cobrarlo


def _loose():
	from kamra_uy.payments import loose_link  # él usa esta página: no puede ir arriba

	return loose_link


def _key() -> str:
	from frappe.utils.password import get_encryption_key

	return get_encryption_key()


def token_for(link_id: str, payments_total: float) -> str:
	"""El token de la página de un enlace de core, con lo pagado en el folio al crearlo. ValueError si el enlace no tiene
	la forma de uno de core."""
	return rules.make_token(_key(), link_id, rules.paid_cents(payments_total))


def page_url(token: str, lang: str) -> str | None:
	"""La dirección de la página en `lang` con `#t=<token>`, o None si el sitio no tiene `hr_payment_page_url` (o no
	vale: https, con {lang}, sin consulta ni fragmento)."""
	return rules.page_url(frappe.conf.get(CONF_KEY), token, lang)


def _log(link: _Link | None, what: str, secrets: tuple[str, ...] = ()) -> None:
	"""El Error Log de un fallo, sin variables de los marcos y con el token de la página y los de la tarjeta tachados."""
	res = link.res.name if link else None
	message = f"reserva {res or '-'}, enlace {link.link_id if link else '-'}: {what}"
	for secret in secrets:
		if secret:
			message = message.replace(secret, card.REDACTED)
	frappe.log_error(title=LOG_TITLE, message=message,
	                 reference_doctype="Reservation" if res else None, reference_name=res)


def _forbidden(reply: dict) -> dict:
	"""Los de `rules.FORBIDDEN`: 403, sin nada de la reserva."""
	frappe.local.response.http_status_code = 403
	return reply


def _renewed_key(link_id: str) -> str:
	return f"kamra_uy_link_renewed:{link_id}"


def _folio_of(link_id: str) -> tuple[str | None, str]:
	"""(folio, enlace) del enlace de un token: el suyo, o el que lo renovó (`_renew`), para que la dirección que tiene el
	huésped siga valiendo."""
	while True:
		folio = frappe.db.get_value("Folio", {"payment_link_id": link_id}, "name")
		newer = None if folio else frappe.cache.get_value(_renewed_key(link_id), use_local_cache=False)
		if not newer:
			return folio, link_id
		link_id = newer


def _renew(link: _Link) -> bool:
	"""HR-444 y HR-456: el enlace venció pero la habitación se sigue guardando (el hotel lo mandó más tarde de crearlo y
	core no contestó al alargarlo): se pide otro por el mismo importe, en el mismo folio, y el huésped puede volver a pagar. False si no toca
	o no se pudo; entonces sigue `expired` y la siguiente vez se vuelve a intentar."""
	from kamra.authz import act_as
	from kamra.payments import create_payment_link

	amount = float(link.folio.payment_link_amount or 0)
	if (link.folio.folio_type != "Guest" or amount <= 0 or not _hold_is_live(link.res)
			or rules.paid_since(link.folio.payments_total, link.cents) or link.charges_too_much(amount)):
		return False
	# dos a la vez (dos pestañas): la segunda espera aquí y encuentra el enlace que ya pidió la primera
	if frappe.db.get_value("Folio", link.folio.name, "payment_link_id", for_update=True) == link.link_id:
		savepoint = "kamra_uy_renew_link"
		frappe.db.savepoint(savepoint)
		try:
			with reading(False), act_as(GUEST_AGENT):  # esto sí guarda
				new = create_payment_link(link.folio.name, amount=amount, purpose="Booking deposit", guest_page=True,
				                          expires_at=link.res.hold_expires_on, keep_hold=True)
		except frappe.ValidationError as error:
			frappe.db.rollback(save_point=savepoint)
			frappe.clear_last_message()
			_log(link, f"el enlace venció y no se pudo pedir otro: {type(error).__name__}")
			return False
		frappe.cache.set_value(_renewed_key(link.link_id), new["link_id"], expires_in_sec=RENEWED_SECONDS)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- el enlace nuevo, en el folio antes de cobrarlo
	return True


def _gone(link_id: str) -> str:
	"""Por qué ningún folio tiene ya el enlace: `replaced`, `annulled` u `outdated` (HR-456: se anuló porque la reserva
	cambió). Si la reserva se canceló, la cuenta se cerró o no queda nada por pagar (tampoco tras lo pagado en Caja Mayor,
	`most_a_link_may_charge`), el hotel no manda otro: `annulled`."""
	from kamra.payments import most_a_link_may_charge

	row = frappe.db.get_value("Payment Link Record", {"link_id": link_id}, ["state", "outdated", "folio"], as_dict=True)
	if not row or row.state != "Annulled":
		return "replaced"
	if not row.outdated or not frappe.db.exists("Folio", row.folio):
		return "annulled"
	folio = frappe.get_doc("Folio", row.folio)
	if rules.local_refusal(frappe.db.get_value("Reservation", folio.reservation, "status"), folio.status):
		return "annulled"
	return "outdated" if most_a_link_may_charge(folio) else "annulled"


def _inspect(token: str, renew: bool = True) -> _Link:
	"""El enlace del token con el primer rechazo de D-S418-3 que le aplique (`code`, None si se puede pagar).

	_Refused solo con `invalid` (forma o firma; o un folio sin reserva, que nunca tiene página), `annulled` (ningún folio
	tiene ese enlace y su Payment Link Record está anulado: recepción lo anuló, HR-429), `outdated` (HR-456) y `replaced` (ningún folio lo
	tiene: recepción mandó otro). Después, en su orden: `cancelled`, `closed` (sin preguntar a core),
	`paid`, `payment_in_process`, `expired`, `paid_since`, `unavailable` (core no contesta, o la propiedad ya no cobra con
	Mercado Pago) y `changed` (HR-444: pide más de lo que queda por pagar ahora; nunca se cobra de más)."""
	parsed = rules.parse_token(_key(), token)
	if not parsed:
		raise card._Refused("invalid")
	link_id, cents = parsed
	folio_name, link_id = _folio_of(link_id)
	if not folio_name:
		raise card._Refused(_gone(link_id))
	folio = frappe.get_doc("Folio", folio_name)
	if not folio.reservation:
		raise card._Refused("invalid")
	res = frappe.get_doc("Reservation", folio.reservation)
	link = _Link(folio, res, link_id, cents, None, None, None)
	link.code = rules.local_refusal(res.status, folio.status)
	if link.code:
		return link
	link.settings = card._settings(folio.property)
	if link.settings is None:
		_log(link, "la propiedad no tiene Mercado Pago activo")
	else:
		try:
			got = mercadopago.link_card(link.settings, link_id)
			link.core_link = got if isinstance(got, dict) else None
		except CoreError as error:
			if core_error_is_logged(error.status, error.code):
				_log(link, f"core respondió {error.status or 'sin respuesta'} {error.code}")
	status = link.core_link.get("status") if link.core_link else None
	expired = rules.expired_at(link.core_link.get("expires_at"), datetime.now(UTC)) if link.core_link else False
	in_process, _ = unsettled(link.core_link)
	link.code = rules.remote_refusal(status, expired, folio.payments_total, cents, in_process)
	if not link.code and link.charges_too_much(link.core_link.get("amount")):
		link.code = "changed"
	if link.code == "expired" and renew and _renew(link):
		return _inspect(token, renew=False)
	return link


def _payable_link(token: str) -> _Link:
	"""El enlace, si se puede cobrar; si no, _Refused con su código (D-S418-3). Sin llamar al cobro de core."""
	link = _inspect(token)
	if link.code:
		raise card._Refused(link.code)
	return link


def _asks_email(guest_email: str) -> bool:
	"""Si la página pide el correo a quien paga: la reserva no tiene uno que valga, o es el de relevo de la plataforma."""
	return not is_payer_email(guest_email) or is_relay(guest_email)


def _reservation(link: _Link) -> dict:
	"""Los datos de la reserva que enseña la página (D-S418-5): nunca el email, el teléfono ni el documento. HR-424: solo
	si la reserva tiene un email con que cobrar (`has_email`; HR-454: el mismo al que sale el correo del pago, que en una
	directa nunca es el de relevo de una plataforma): con él, la página no lo pide y `pay` usa el de la reserva. HR-466: el
	de relevo tampoco vale en una de plataforma: la página pide el suyo y el recibo va ahí."""
	res = link.res
	first_name = frappe.db.get_value("Guest", res.guest, "first_name") if res.guest else None
	sold = sold_terms.of(res)
	return {
		"name": res.name,
		"property_name": frappe.get_cached_value("Property", res.property, "property_name") or res.property,
		"room_type_name": (frappe.get_cached_value("Room Type", res.room_type, "room_type_name") or res.room_type)
		if res.room_type else None,
		"check_in_date": str(res.check_in_date) if res.check_in_date else None,
		"check_out_date": str(res.check_out_date) if res.check_out_date else None,
		"nights": max(date_diff(res.check_out_date, res.check_in_date), 0)
		if res.check_in_date and res.check_out_date else None,
		"adults": int(res.adults or 0),
		"children": int(res.children or 0),
		"first_name": first_name or None,
		# HR-464: se vendió sin devolución; la de una plataforma, no: manda la política de la plataforma
		"non_refundable": res.source != "OTA" and sold["non_refundable"],
		# NR-3 (D-HR-178): vendida con la tarifa no reembolsable de la web, no solo en fechas no reembolsables (T3)
		"non_refundable_rate": bool(sold.get("rate_plan")),
		# HR-468: los días gratis con que se vendió, si hoy ya pasaron y cancelar cuesta el 100 %; al alojado, no
		"late_cancel_days": 0 if res.source == "OTA" or res.status in ("Checked In", "Checked Out")
		else sold_terms.late_cancel_days(sold, res.check_in_date, sold_terms.counted_on(res)),
		# 90A: la reservó de madrugada para entrar en ese momento: la página no le dice cuántos días faltan
		"arrives_now": booked_to_arrive_now(res),
		"has_email": not _asks_email(of_booking(res)),
		**_totals(link),
		"currency": card._currency(res),
	}


def _totals(link: _Link) -> dict:
	"""El total, lo pagado y lo pendiente que enseña la página: los de la cuenta que decide si deja pagar (`_Link.account`).
	Si esa cuenta no se puede saber, la del panel de recepción. Solo lo del huésped: lo que paga una empresa a crédito no
	entra, y total − pagado = pendiente (`rules.guest_total`). Lo que pagó por la cuenta de su grupo cuenta en los dos: lo
	pagó él (HR-514), también lo que pagó a medias y aún está en la suya (HR-513c). De una reserva cancelada sin cargos, su total."""
	from kamra.api import _stay_balance
	from kamra.folio import paid_for_group

	account = link.account or _stay_balance(link.res.name)
	total, pending = rules.guest_total(account), account["due"]
	if link.res.status in rules.CANCELLED_STATUSES and not total:
		total = float(link.res.amount_after_tax or 0)
	del_grupo = paid_for_group(link.res.name, account["paid"])
	return {"total": round(total + del_grupo, 2), "paid": round(account["paid"] + del_grupo, 2),
	        "pending": round(pending, 2)}


def _this_payment(link: _Link) -> dict:
	"""Este pago: el importe del enlace (el de core; si no contesta, el que guardó el folio), su motivo y su caducidad."""
	core = link.core_link or {}
	try:
		amount = float(core.get("amount"))
	except (TypeError, ValueError):
		amount = float(link.folio.payment_link_amount or 0)
	currency = core.get("currency") if core.get("currency") in CURRENCIES else card._currency(link.res)
	purpose = core.get("purpose") if isinstance(core.get("purpose"), str) else None
	return {"amount": amount, "currency": currency, "purpose": purpose,
	        "expires_at": rules.in_zone(core.get("expires_at"), get_system_timezone())}


def _http_url(value) -> str | None:
	from urllib.parse import urlsplit

	if not isinstance(value, str) or not value:
		return None
	return value if urlsplit(value).scheme in ("https", "http") and urlsplit(value).netloc else None


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=1200, seconds=3600)
@rate_limit_token(240)
def view(token: str) -> dict:
	"""Lo que enseña la página. Abrir el enlace no cobra, ni pide nada nuevo a core salvo otro enlace si venció con la
	habitación aún guardada (`_renew`).

	{code: None | cancelled | closed | paid | payment_in_process | expired | paid_since | changed | unavailable,
	language: es | pt | en,
	reservation: {name, property_name, room_type_name, check_in_date, check_out_date, nights, adults, children,
	first_name, has_email, total, paid, pending, currency}, link: {amount, currency, purpose, expires_at},
	challenge: bool (HR-455: el último intento espera la verificación del banco; no está cobrado y se puede pagar de nuevo),
	card: bool, public_key, charge: {amount, currency, exchange_rate, rate_as_of} | None, equivalents: [{amount, currency}],
	mp_url}. Con tarjeta (core da la clave pública y los pesos, HR-410), `card` True; pagable, con tarjeta o sin ella,
	`mp_url`, la página de Mercado Pago del enlace (D-HR-105 C2-A; con tarjeta, la red de seguridad si el formulario de la
	tarjeta no carga, HR-478). `invalid`, `replaced`, `annulled` y `outdated`: 403 y {code}. Un
	fallo inesperado: 503 y {code: unavailable}, con su Error Log sin el token (la página lo trata como el fallo del
	servidor de hoy)."""
	if loose_rules.is_token(token):
		return _loose().view(token)
	link = None
	try:
		with reading():  # mirar no guarda nada: si otro guarda a la vez, la cuenta se vuelve a calcular (kamra.reads)
			link = _inspect(token)
			return _view_of(link)
	except card._Refused as refused:
		return _forbidden({"code": refused.code})
	except Exception:
		_log(link, frappe.get_traceback(with_context=False), (token,))
		frappe.local.response.http_status_code = 503
		return {"code": "unavailable"}


def _view_of(link: _Link) -> dict:
	"""La respuesta de `view` para un enlace ya inspeccionado."""
	out = {"code": link.code, "language": rules.page_language(link.res.get(LANGUAGE_FIELD)),
	       "reservation": _reservation(link), "link": _this_payment(link), "challenge": unsettled(link.core_link)[1]}
	return {**out, **ways_to_pay(None if link.code else link.core_link)}


def ways_to_pay(core_link: dict | None) -> dict:
	"""Cómo se paga un enlace de core: {card, public_key, charge, equivalents, mp_url}; sin enlace, de ninguna forma."""
	out = {"card": False, "public_key": None, "charge": None, "equivalents": [], "mp_url": None}
	if not core_link:
		return out
	out["mp_url"] = _http_url(core_link.get("url"))
	core_card = core_link.get("card") if isinstance(core_link.get("card"), dict) else {}
	key = core_card.get("public_key") or None
	charge = card._charge_of(core_card.get("charge"))
	if key and charge:
		as_of = core_card["charge"].get("rate_as_of")
		out.update(card=True, public_key=key, equivalents=card._equivalents_of(core_card.get("equivalents")),
		           charge={**charge, "rate_as_of": as_of if isinstance(as_of, str) else None})
	return out


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=40, seconds=3600)
def pay(token: str, card_token: str, payment_method_id: str, issuer_id: str = "", payer_email: str = "",
        identification_type: str = "", identification_number: str = "", device_id: str = "",
        charge_amount: str = "", charge_currency: str = "") -> dict:
	"""Cobra este enlace con el token de la tarjeta. La respuesta de `card.pay` ({status, status_detail, payment_id,
	provider_payment_id, three_ds, code}).

	Sin importe: core cobra el del enlace. `charge_amount`/`charge_currency` son los pesos que enseñó `view`, solo para
	que core compare (`charge_changed` si cambiaron, sin cobrar). Si el enlace no se puede pagar, su código de D-S418-3
	sin llamar al cobro; `invalid`, `replaced`, `annulled` y `outdated`, con 403."""
	if loose_rules.is_token(token):
		return _loose().pay(token, {
			"card_token": card_token, "payment_method_id": payment_method_id, "issuer_id": issuer_id,
			"payer_email": payer_email, "identification_type": identification_type,
			"identification_number": identification_number, "device_id": device_id, "charge_amount": charge_amount,
			"charge_currency": charge_currency})
	secrets = (token, card_token, identification_number, payer_email)
	link = None
	try:
		link = _payable_link(token)
		guest_email = of_booking(link.res)
		email = payer_email or guest_email
		secrets = (*secrets, email)
		try:
			body = card_payment_request(
				card_token=card_token, payment_method_id=payment_method_id, issuer_id=issuer_id, payer_email=email,
				identification_type=identification_type, identification_number=identification_number,
				device_id=device_id, charge_amount=charge_amount, charge_currency=charge_currency)
		except ValueError as error:
			_log(link, f"los datos de la tarjeta no pasan: {error}", secrets)
			return card._failed("invalid")
		remembered = _asks_email(guest_email) and not is_relay(body["payer"]["email"])
		if remembered:
			# HR-427: sin correo del huésped (la página lo pidió: `has_email` falso), el recibo va al que escribió
			_remember_payer_email(link, body["payer"]["email"])
		try:
			reply = mercadopago.card_payment(link.settings, link.link_id, body,
			                                 card_idempotency_key(link.link_id, body["token"]))
		except CoreError as error:  # el correo se queda: sin respuesta, core pudo cobrar igual
			code = card_code(error.status, error.code)
			if core_error_is_logged(error.status, error.code) or code == "invalid":
				_log(link, f"core no aceptó el cobro: {error}", secrets)
			return card._failed(code)
		result = card_result(reply)
		if remembered and result["status"] == "rejected":
			forget_payer_email(link.folio.name)  # rechazada: no hay pago que avisar; si reintenta, lo vuelve a dejar
		return result
	except card._Refused as refused:
		if refused.code in rules.FORBIDDEN:
			return _forbidden(card._failed(refused.code))
		return card._failed(refused.code)
	except Exception:
		_log(link, frappe.get_traceback(with_context=False), secrets)
		return card._failed("unavailable")


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=20, seconds=3600)
def wallet(token: str) -> dict:
	"""La dirección de Mercado Pago para pagar este enlace con el saldo de la cuenta: {url, code}. Vuelve a la vuelta del
	enlace (la página /pago de Kamra). Si el enlace no se puede pagar, su código sin pedir nada; `invalid`, `replaced`,
	`annulled` y `outdated`, con 403."""
	if loose_rules.is_token(token):
		return _loose().wallet(token)
	link = None
	try:
		link = _payable_link(token)
		try:
			reply = mercadopago.wallet_link(link.settings, link.link_id, wallet_idempotency_key(link.link_id, None))
		except CoreError as error:
			if core_error_is_logged(error.status, error.code):
				_log(link, f"core respondió {error.status or 'sin respuesta'} {error.code}")
			return {"url": None, "code": card_code(error.status, error.code)}
	except card._Refused as refused:
		if refused.code in rules.FORBIDDEN:
			return _forbidden({"url": None, "code": refused.code})
		return {"url": None, "code": refused.code}
	except Exception:
		_log(link, frappe.get_traceback(with_context=False), (token,))
		return {"url": None, "code": "unavailable"}
	url = _http_url(reply.get("url") if isinstance(reply, dict) else None)
	if not url:
		_log(link, "core no dio la dirección del saldo")
		return {"url": None, "code": "unavailable"}
	return {"url": url, "code": None}
