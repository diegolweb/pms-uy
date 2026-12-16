"""Caja Mayor: el movimiento salda en el folio de Kamra lo que quede pendiente (HR-490; D-HR-153; kickoff D-SC-2 B).

Lo que recepción cobró fuera de Kamra está en el movimiento de caja de la reserva (HR-484). Para que el check-out de
Kamra no frene a una reserva que ya pagó, el movimiento salda el SALDO pendiente del folio (no su importe: lo que ya
cobró Mercado Pago no se repite), con el patrón de `kamra.channel_payments.post_platform_payment` (R5): una línea
`Payment` sin caja, sin PIN y sin asiento de caja, con su crédito en el libro Guest (`record_payment_ledger`), así
folio y libro cuadran.

- Cuándo: al abrir el diálogo de check-out (`settle_for_checkout`, que el diálogo llama antes de cargar
  `checkout_context` si `property_locale` trae `caja_settles`; desde el día de la salida prevista, con las noches que
  falten ya publicadas, como hace el check-out), antes del check-out automático (`before_auto_check_out`, gancho
  `kamra_before_auto_check_out`, con la misma condición y el mismo camino; R2-4), y al guardar el movimiento de una reserva Cancelada o No
  Show (`api.save_movement`: no hay check-out; salda la penalidad). Nunca antes de la llegada: no se toca el anticipo,
  que confirma la reserva y manda recibo y correo.
- Qué: por cada folio del lado del huésped con saldo (los que `kamra.checkout.settlement_position` cuenta en `owed`;
  nunca lo que va al city ledger de una empresa, ni su parte de la cuenta del grupo: `company_part`), una línea por su
  saldo, `mode "Other"` (modo de núcleo), en la moneda
  de la Property, `reference "Caja Mayor CM-… · <medio>"`, `idempotency_key "caja:<movimiento>:<folio>:<n>"` y la
  fecha de negocio. Nada si lo pendiente es ≤ 0,01 o si se le debe algo al huésped (`refund_due`: un cobro doble real,
  lo resuelve recepción como hoy). Un cargo posterior (una noche más) lo salda la siguiente llamada con `:<n+1>`.
- Recibos y correos: ninguno. A esa hora la reserva está alojada, cancelada o no presentada (`receipts.model.kind_for`
  ya no da recibo), y `receipts.issue.on_folio_update` salta las claves `caja:`.

`api._settled` lee estas líneas por su clave para la ficha del movimiento («Saldado por Caja Mayor»).

Usa dos funciones privadas de Kamra (`kamra.folio._recalculate`, `kamra.api._paid_with_key`):
`tests/test_saldo.py` fija su forma, así que una subida de Kamra que las cambie la pone en rojo.
"""

from __future__ import annotations

import frappe
from frappe.utils import flt, getdate

from kamra.authz import assert_property_access, require_perm
from kamra_uy.caja.rules import DOCTYPE

KEY = "caja:"
MODE = "Other"
STAY = "Checked In"
ENDED = ("Cancelled", "No Show")
SETTLES = (STAY, *ENDED)
CENT = 0.01
REFERENCE = "Caja Mayor {movement} · {method}"  # (la referencia de la línea en el folio)


def key_prefix(movement: str, folio: str) -> str:
	"""Las claves de las líneas de un movimiento en un folio; la n-ésima es este prefijo + n. Con los dos puntos del
	final, CM-0001 no casa con CM-00012."""
	return f"{KEY}{movement}:{folio}:"


def settle(reservation) -> list[str]:
	"""Salda con el movimiento de la reserva lo que quede pendiente en sus folios del lado del huésped. Devuelve las
	líneas `Folio Payment` apuntadas (vacía si no había nada que saldar). No confirma: lo hace quien la llama."""
	res = reservation if not isinstance(reservation, str) else frappe.get_doc("Reservation", reservation)
	if res.status not in SETTLES:
		return []  # antes de la llegada (o ya salida): nada
	movement = frappe.db.get_value(DOCTYPE, {"reservation": res.name}, ["name", "payment_method"], as_dict=True)
	if not movement:
		return []
	from kamra.checkout import settlement_position

	position = settlement_position(res.name)
	if flt(position["refund_due"]) > 0 or flt(position["owed"]) <= CENT:
		return []
	lines = []
	for folio in position["folios"]:
		if folio.get("city_ledger_company") or flt(folio.get("balance")) <= CENT:
			continue
		line = _settle_folio(folio["name"], movement, flt(folio.get("company_part")))
		if line:
			lines.append(line)
	return lines


def _settle_folio(folio: str, movement, company_part: float = 0.0) -> str | None:
	"""Una línea por el saldo de este folio, menos lo que paga de él una empresa a crédito, escrita como la de
	`post_platform_payment`."""
	from kamra.api import _paid_with_key
	from kamra.folio import _recalculate

	# en fila: un segundo clic (o el check-out en otra pestaña) ve la línea del primero
	frappe.db.get_value("Folio", folio, "name", for_update=True)
	doc = frappe.get_doc("Folio", folio)
	amount = round(flt(doc.balance) - company_part, 2)
	if amount <= CENT:
		return None
	prefix = key_prefix(movement.name, folio)
	n = 1 + sum(1 for p in doc.payments if (p.get("idempotency_key") or "").startswith(prefix))
	key = f"{prefix}{n}"
	if _paid_with_key(key, folio=folio):
		return None  # la apuntó otra petición entre medias
	from kamra.business_date import get_business_date
	from kamra.localization import assert_payment_mode, default_currency, pack_for

	assert_payment_mode(doc.property, MODE)
	reference = REFERENCE.format(movement=movement.name, method=movement.payment_method or "")
	doc.append("payments", {
		"posting_date": get_business_date(doc.property),
		"payment_kind": "Payment",
		"mode": MODE,
		"amount": amount,
		"reference": reference.strip(" ·")[:140],
		# la moneda de la Property, nunca la del esquema (Kamra #341)
		"currency": (frappe.get_cached_value("Property", doc.property, "currency")
		             or default_currency(pack_for(doc.property))),
		"idempotency_key": key,
	})
	_recalculate(doc)
	doc.save(ignore_permissions=True)
	row = doc.payments[-1]
	try:
		from kamra.ledger import record_payment_ledger

		record_payment_ledger(doc, row.as_dict())
	except frappe.QueryDeadlockError:
		raise  # la transacción ya no está, y la línea con ella
	except Exception:
		from kamra.privacy import guest_traceback

		frappe.log_error(title="kamra_uy: asiento del saldado de Caja Mayor sin escribir",
		                 message=guest_traceback(doc))
	from kamra.localization import money_text
	from kamra.savings import log_action

	log_action("payment_received", "Folio", doc.name, doc.property,
	           rationale=f"{money_text(doc.property, amount)} saldado por Caja Mayor {movement.name}")
	return row.name


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "check_in_out")
def settle_for_checkout(reservation: str) -> list[str]:
	"""El diálogo de check-out de Kamra lo llama antes de cargar `checkout_context` (solo con `caja_settles`): salda lo
	pendiente de una reserva alojada que tiene movimiento. Sin movimiento, o sin nada pendiente, no apunta nada y el
	freno del check-out sigue como siempre. El día de la salida prevista (o después, en el día del hotel), publica antes
	las noches que falten con la misma función que el check-out (`post_remaining_nights`). El permiso es el del check-out
	(como R5); la cuenta del conserje, nunca."""
	from kamra_uy.caja.api import _deny_agent

	_deny_agent()
	res = frappe.get_doc("Reservation", reservation)
	assert_property_access(res.property)
	return _settle_stay(res)


def before_auto_check_out(reservation: str) -> list[str]:
	"""Gancho `kamra_before_auto_check_out` (`kamra.auto_stay`, con `auto_check_out = 1`): lo mismo que el diálogo de
	check-out antes de su `check_out`, con la misma condición (`caja_settles` en el `locale` del paquete de país), así
	que una estancia con movimiento sale saldada en lugar de quedarse «Checked In» para recepción. Corre dentro del
	punto de guardado de esa estancia: si el check-out no se hace, sus líneas se deshacen con él."""
	res = frappe.get_doc("Reservation", reservation)
	if not _caja_settles(res.property):
		return []
	return _settle_stay(res)


def _caja_settles(property: str) -> bool:
	"""Lo que el diálogo lee en `property_locale` para llamar a `settle_for_checkout`."""
	from kamra.localization import pack_for

	locale = getattr(pack_for(property), "locale", None)
	return bool(locale and (locale(frappe.get_cached_doc("Property", property)) or {}).get("caja_settles"))


def _settle_stay(res) -> list[str]:
	"""El saldo de una reserva alojada antes de su check-out, del diálogo o del automático."""
	if res.status != STAY:
		return []
	from kamra.business_date import hotel_today

	if getdate(hotel_today(res.property)) >= getdate(res.check_out_date):
		# lo que hará check_out un momento después (_assert_settled): la noche que la auditoría aún no publicó entra
		# en el folio antes de saldar. Si sale antes de tiempo, nada: el diálogo acorta la estancia y recepción salda
		# el resto como hoy
		from kamra.folio import post_remaining_nights

		post_remaining_nights(res)
	return settle(res)
