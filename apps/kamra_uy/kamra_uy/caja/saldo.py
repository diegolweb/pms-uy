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
- Con tarjeta virtual de una plataforma por cobrar (HR-507b): esa parte (`kamra.channel_payments.card_due`) va en su
  línea, con la marca de la tarjeta delante (`virtual-card:caja:…`), y el resto, lo del huésped, en la de siempre. Sin
  la marca, el check-out volvía a pedir la tarjeta.
- En un grupo (HR-508), el movimiento de una habitación salda también lo de las demás, aquí sí contando su importe
  (menos lo que ya saldó, en cualquier cuenta): al salir ella (`on_reservation_update`), al guardarlo si ya salió
  (`api.save_movement`) y, si algo quedó sin apuntar, en la salida de las que quedan, paga la cuenta del grupo hasta
  donde alcance, con las noches por venir (`pay_group`); lo que falte se le pide a las que quedan. Y una habitación sin
  movimiento sale con el de otra solo si alcanza para todo (`_settle_with_another`). La última con movimiento propio
  salda todo lo que quede, como una reserva suelta. Rebajar o anular un movimiento no quita líneas.
- Lo pagado aparte por esa habitación (una seña, un enlace, el mostrador, lo que puso o se quedó la plataforma) puede ir
  ya dentro del importe o no (HR-508b). El importe es lo que se factura: por defecto incluye lo pagado aparte, y se le
  resta una vez. Solo es dinero nuevo si coincide justo con lo que faltaba por pagar (de esa habitación, de la cuenta del
  grupo o de todo el grupo) y no coincide también con un total entero (`_counted_apart`). Lo que Caja pagó y se devolvió
  no vuelve a pagar nada.
- Recibos y correos: ninguno. A esa hora la reserva está alojada, cancelada o no presentada (`receipts.model.kind_for`
  ya no da recibo), y `receipts.issue.on_folio_update` salta las claves `caja:`.

`api._settled` lee estas líneas por su clave para la ficha del movimiento («Saldado por Caja Mayor»).

Usa funciones privadas de Kamra (`kamra.folio._recalculate`, `kamra.api._paid_with_key` y `_stay_balance`,
`kamra.group_money._lock`): `tests/test_saldo.py` las usa, así que una subida de Kamra que las cambie lo pone en rojo.
"""

from __future__ import annotations

import frappe
from frappe.utils import flt, getdate

from kamra.authz import assert_property_access, require_perm
from kamra.channel_payments import VIRTUAL_CARD, VIRTUAL_CARD_KEY, card_due, follow_card
from kamra.lost_race import retry_lost_race
from kamra_uy.caja.rules import DOCTYPE

KEY = "caja:"
CARD_KEY = f"{VIRTUAL_CARD_KEY}{KEY}"  # lo que el movimiento cobró a la tarjeta virtual de la plataforma
MODE = "Other"
STAY = "Checked In"
GONE = "Checked Out"
ENDED = ("Cancelled", "No Show")
SETTLES = (STAY, *ENDED)
CENT = 0.01
FROM_KAMRA = "Saldo MP"  # el medio de un movimiento que documenta lo ya cobrado en Kamra
FX_MARGIN = 1.05  # el cambio del mostrador no es el del BCU
REFERENCE = "Caja Mayor {movement} · {method}"  # (la referencia de la línea en el folio)


def key_prefix(movement: str, folio: str) -> str:
	"""Las claves de las líneas de un movimiento en un folio; la n-ésima es este prefijo + n. Con los dos puntos del
	final, CM-0001 no casa con CM-00012."""
	return f"{KEY}{movement}:{folio}:"


def is_caja_line(key: str | None) -> bool:
	"""La clave de una línea del saldado de Caja Mayor, también la de la tarjeta virtual."""
	return (key or "").startswith((KEY, CARD_KEY))


def settle(reservation) -> list[str]:
	"""Salda con el movimiento de la reserva lo que quede pendiente en sus folios del lado del huésped y, en un grupo, con
	los de las demás habitaciones lo que alcancen. Devuelve las líneas `Folio Payment` apuntadas (vacía si no había nada
	que saldar). No confirma: lo hace quien la llama."""
	res = reservation if not isinstance(reservation, str) else frappe.get_doc("Reservation", reservation)
	if res.status not in SETTLES:
		return []  # antes de la llegada (o ya salida): nada
	movements = _movements(res)
	own = next((m for m in movements if m.reservation == res.name), None)
	if not (res.get("group_booking") and res.status == STAY):
		return _settle_own(res, own) if own else []
	if not movements:
		return []
	lines = pay_group(res.group_booking, [m for m in movements if m is not own and m.status == GONE])
	if own:
		_lock_group(res.group_booking)
		return lines + _settle_own(res, own)
	return lines + _settle_with_another(res, movements)


def _movements(res) -> list:
	"""El movimiento de la reserva y, si es de un grupo, los de sus habitaciones, del más antiguo al más nuevo."""
	group = res.get("group_booking")
	rooms = dict(frappe.get_all("Reservation", filters={"group_booking": group}, fields=["name", "status"],
	                            as_list=True)) if group else {res.name: res.status}
	rows = frappe.get_all(DOCTYPE, filters={"reservation": ("in", list(rooms))}, order_by="creation asc, name asc", fields=[
		"name", "property", "reservation", "amount", "currency", "payment_method", "movement_date", "collection_date"])
	for row in rows:
		row.status = rooms[row.reservation]
	return rows


def _settle_own(res, movement) -> list[str]:
	"""Con el movimiento de la propia reserva: todo lo que su salida pediría, sin mirar el importe (D-HR-153)."""
	from kamra.checkout import settlement_position

	position = settlement_position(res.name)
	if flt(position["refund_due"]) > 0 or flt(position["owed"]) <= CENT:
		return []
	lines = []
	for folio in position["folios"]:
		if folio.get("city_ledger_company") or flt(folio.get("balance")) <= CENT:
			continue
		part = flt(folio.get("company_part"))
		if res.get("ota_collect") == VIRTUAL_CARD and folio.get("folio_type") == "Guest":
			card = card_due(res.name)
			line = _settle_folio(folio["name"], movement, part, card) if card > CENT else None
			if line:
				lines.append(line)
				follow_card(res.name)  # la comisión que se quedó la plataforma, antes de mirar lo que falta
		line = _settle_folio(folio["name"], movement, part)
		if line:
			lines.append(line)
	return lines


# --- el grupo (HR-508) --------------------------------------------------------------------------------------------

def pay_group(group: str, movements: list) -> list[str]:
	"""Lo que les queda a estos movimientos, de habitaciones que ya salieron, a la cuenta del grupo: no más de lo que le
	falta al final (`group_money`: las noches por venir y los cargos de las que no vinieron, sin la parte de una empresa a
	crédito). Se le resta antes lo pagado aparte que su importe ya incluye (`_counted_apart`). Nada sin cuenta de grupo
	abierta, ni con un movimiento en pesos sin cotización: lo recoge la salida siguiente."""
	from kamra import group_money

	bill, lacks, _main = _group_lacks(group) if movements else (None, 0.0, None)
	if not bill or lacks <= CENT:
		return []
	worth = _worth(movements)  # antes de bloquear: puede preguntar al BCU
	if not worth:
		return []
	_lock_group(group)
	lines = []
	for movement in movements:
		bill, lacks, _main = _group_lacks(group)
		if not bill or lacks <= CENT:
			break
		if movement.name not in worth:
			continue
		amount, margin = worth[movement.name]
		left = amount - _posted(movement) - _counted_apart(movement, group, amount, margin)
		line = _settle_folio(bill, movement, amount=lacks if left * margin >= lacks else left)
		if line:
			lines.append(line)
			group_money.settle(group)  # y de ahí, los cargos de las que no vinieron
	return lines


def _settle_with_another(res, movements: list) -> list[str]:
	"""Una habitación sin movimiento, con el de otra del grupo que está alojada o ya salió: solo si a ese, sin lo que debe
	su habitación, lo que falta de la cuenta del grupo y lo pagado aparte que ya incluye, le alcanza para TODO lo que debe
	esta. Aquí sin el margen del cambio: un extra pequeño cabría en él y quedaría perdonado sin que nadie lo pagara."""
	from kamra.api import stay_account
	from kamra.checkout import settlement_position

	if res.get("ota_collect") == VIRTUAL_CARD and card_due(res.name) > CENT:
		return []  # esa parte es de la tarjeta de la plataforma
	movements = [m for m in movements if m.status in (STAY, GONE)]
	worth = _worth(movements) if _owes(settlement_position(res.name), res.name) else {}
	if not worth:
		return []
	_lock_group(res.group_booking)
	owes = _owes(settlement_position(res.name), res.name)
	total = round(sum(owes.values()), 2)
	_bill, lacks, _main = _group_lacks(res.group_booking)
	for movement in movements:
		account = stay_account(movement.reservation, with_group=False) if movement.name in worth else None
		if not total or not account:
			continue
		amount, margin = worth[movement.name]
		left = amount - _posted(movement) - flt(account["due"]) - lacks \
			- _counted_apart(movement, res.group_booking, amount, margin)
		if round(left - total, 2) >= 0:
			lines = [_settle_folio(folio, movement, amount=amount) for folio, amount in owes.items()]
			return [line for line in lines if line]
	return []


def _owes(position: dict, reservation: str) -> dict:
	"""{folio: lo que el huésped debe} de los folios de la propia habitación; nada si se le debe algo."""
	if flt(position["refund_due"]) > 0:
		return {}
	owes = {f["name"]: round(flt(f["balance"]) - flt(f["company_part"]), 2) for f in position["folios"]
	        if f["reservation"] == reservation and f["folio_type"] != "Group" and not f["city_ledger_company"]}
	return {folio: amount for folio, amount in owes.items() if amount > CENT}


def _group_lacks(group: str) -> tuple[str | None, float, str | None]:
	"""(la cuenta abierta del grupo, si la hay; lo que le falta al final; su habitación principal)."""
	from kamra import group_money

	position = group_money.in_the_end(group)
	if not position:
		return None, 0.0, None
	return (position.bill.name if position.bill else None) or None, position.unpaid(), position.main_name


def _lock_group(group: str) -> None:
	"""En fila con las demás salidas del grupo, en el orden de Kamra: la reserva y después las cuentas."""
	from kamra import group_money

	group_money._lock(group_money.Position(group))


def _worth(movements: list) -> dict:
	"""{movimiento: (su importe en la moneda de la Property, margen del cambio)}; sin el que espera la cotización."""
	from kamra_uy.fiscal import fx

	out = {}
	for m in movements:
		home = frappe.get_cached_value("Property", m.property, "currency")
		if m.currency == home:
			out[m.name] = (flt(m.amount), 1.0)
			continue
		try:
			rate = flt(fx.quote(m.property, "USD", m.collection_date or m.movement_date)[0])
		except fx.FxPendingError:
			continue
		out[m.name] = (round(flt(m.amount) / rate if home == "USD" else flt(m.amount) * rate, 2), FX_MARGIN)
	return out


def _posted(movement) -> float:
	"""Lo que este movimiento ya saldó, en cualquier cuenta."""
	return sum(flt(p.amount) for p in _lines(movement))


def _lines(movement) -> list:
	"""Las líneas de este movimiento, en cualquier cuenta."""
	return frappe.get_all("Folio Payment", filters={"parenttype": "Folio"}, or_filters=[
		["idempotency_key", "like", f"{KEY}{movement.name}:%"],
		["idempotency_key", "like", f"{CARD_KEY}{movement.name}:%"]], fields=["parent", "amount"])


def _counted_apart(movement, group: str, amount: float, margin: float) -> float:
	"""Lo pagado aparte por una habitación, que se le resta al importe de su movimiento, o 0 si ese importe es dinero nuevo:
	el que coincide (en pesos, con el margen del cambio) con lo que faltaba después de lo aparte, en su habitación, en la
	cuenta del grupo o en todo el grupo con los extras, y no con un total entero de los tres. Si su estancia la cobra una
	plataforma, solo se mira su habitación: el movimiento puede ser solo para facturar. El que ya pagó de la cuenta del
	grupo no se compara otra vez, que esa cuenta puede haber crecido: era nuevo si gastó más de lo que le quedaba sin lo
	aparte."""
	from kamra import group_money

	room, position = movement.reservation, group_money.in_the_end(group)
	in_bill = bool(position)  # si no, cada una paga lo suyo en su cuenta
	position = position or group_money.Position(group)
	bill = position.bill.name if in_bill else None
	apart, platform = _paid_apart(room, bill if room == position.main_name else None)
	if apart <= CENT:
		return 0.0
	if movement.payment_method == FROM_KAMRA:
		return apart
	lines = _lines(movement)
	posted = sum(flt(p.amount) for p in lines)
	if bill and any(p.parent == bill for p in lines):
		return 0.0 if posted > (amount - apart) * margin + CENT else apart

	def is_(x: float) -> bool:
		return x > CENT and x / margin - CENT <= amount <= x * margin + CENT

	# lo que cuesta cada habitación en su propia cuenta, y lo que le falta ahí: también lo que está por cargar
	costs = dict.fromkeys(position.rooms, 0.0)
	for f in frappe.get_all("Folio", filters={"reservation": ("in", list(costs)), "folio_type": ("!=", "Group")},
	                        fields=["reservation", "grand_total"]):
		costs[f.reservation] += flt(f.grand_total)
	to_come = {n: position.theirs.get(n, 0.0) if n in position.covered else position.to_bill[n] for n in costs}
	owed = sum(max(0.0, position.own[n].balance + to_come[n]) for n in costs
	           if n in position.own and position.rooms[n].status == STAY)
	nights = flt(position.on_bill.get(room)) + position.to_bill[room] \
		if room in position.covered and not position.on_credit else 0.0  # las de una empresa a crédito las debe ella
	stay = costs[room] + to_come[room] + nights
	whole_bill = flt(frappe.db.get_value("Folio", bill, "grand_total")) + position.to_bill_partly \
		+ sum(position.to_bill[n] for n in position.covered) if in_bill else 0.0
	if any(map(is_, (flt(position.rooms[room].amount_after_tax), stay, whole_bill,
	                 whole_bill + sum(costs.values()) + sum(to_come.values())))):
		return apart
	lacked = [stay - apart]
	if not platform:
		unpaid = position.unpaid() if in_bill else 0.0
		lacked += [unpaid, unpaid + owed + posted]
	return 0.0 if any(map(is_, lacked)) else apart


def _paid_apart(room: str, bill: str | None) -> tuple[float, bool]:
	"""(lo que se pagó en Kamra por una habitación fuera de Caja, menos lo devuelto; si algo es de la plataforma): una seña,
	un enlace, el mostrador, lo que la plataforma puso o se quedó de comisión (`OTA Prepaid`) y lo que recepción le cobró a
	su tarjeta virtual. En su cuenta y, la
	principal, también en la del grupo (`bill`). Sin la fianza, ni lo que paga una empresa, ni lo que Kamra pasa de una
	cuenta a otra, ni lo devuelto de una línea de Caja: ese dinero ya se gastó."""
	from kamra.deposit import REFUND_REASON
	from kamra.folio import ADVANCE_FROM, ADVANCE_TO

	folios = frappe.get_all("Folio", filters={"reservation": room, "folio_type": "Guest"}, pluck="name")
	rows = frappe.get_all("Folio Payment", filters={
		"parenttype": "Folio", "parent": ("in", [*folios, *([bill] if bill else [])] or [""])},
		fields=["name", "payment_kind", "mode", "amount", "reference", "refund_of", "idempotency_key"])
	out = {p.name for p in rows if p.payment_kind == "Security Deposit" or is_caja_line(p.idempotency_key)}
	rows = [p for p in rows if not (
		p.name in out or p.refund_of in out or p.mode == "Company Credit"
		or (p.reference or "").startswith((REFUND_REASON, ADVANCE_FROM, ADVANCE_TO)))]
	return round(sum(flt(p.amount) for p in rows), 2), any(
		p.mode == "OTA Prepaid" or (p.idempotency_key or "").startswith(VIRTUAL_CARD_KEY) for p in rows)


def on_reservation_update(doc, method=None) -> None:
	"""Gancho de Reservation: al salir una habitación de un grupo (en el diálogo o sola), lo que queda de su movimiento paga
	la cuenta del grupo. Con la estancia ya acortada y sus noches cargadas; cerrar el diálogo sin salir no apunta nada. Un
	fallo aquí no frena la salida: queda en el registro y lo recoge la siguiente del grupo."""
	before = doc.get_doc_before_save()
	if not (doc.get("group_booking") and before and before.status == STAY and doc.status == GONE) \
			or not _caja_settles(doc.property):
		return
	frappe.db.savepoint("caja_group")
	try:
		pay_late(doc)
	except frappe.QueryDeadlockError:
		raise  # la transacción ya no está: se repite la salida entera
	except Exception:
		from kamra.privacy import guest_traceback

		frappe.db.rollback(save_point="caja_group")
		frappe.log_error(title="kamra_uy: la cuenta del grupo sin saldar por Caja Mayor", message=guest_traceback(doc))


def pay_late(res) -> list[str]:
	"""Lo que queda del movimiento de una habitación que ya salió, a la cuenta de su grupo."""
	return pay_group(res.group_booking, [m for m in _movements(res) if m.reservation == res.name])


# --- la línea -----------------------------------------------------------------------------------------------------

def _settle_folio(folio: str, movement, company_part: float = 0.0, card: float | None = None,
                  amount: float | None = None) -> str | None:
	"""Una línea por el saldo de este folio, menos lo que paga de él una empresa a crédito, escrita como la de
	`post_platform_payment`. Con `card`, la de la tarjeta virtual: no más que eso, y con su marca. Con `amount`, por ese
	importe, que puede pasar del saldo de hoy (las noches por venir de un grupo)."""
	from kamra.api import _paid_with_key
	from kamra.folio import _recalculate

	# en fila: un segundo clic (o el check-out en otra pestaña) ve la línea del primero
	frappe.db.get_value("Folio", folio, "name", for_update=True)
	doc = frappe.get_doc("Folio", folio)
	amount = round(flt(doc.balance) - company_part if amount is None else amount, 2)
	if card is not None:
		amount = min(amount, card)
	if amount <= CENT:
		return None
	prefix = key_prefix(movement.name, folio)
	own = (prefix, f"{VIRTUAL_CARD_KEY}{prefix}")
	n = 1 + sum(1 for p in doc.payments if (p.get("idempotency_key") or "").startswith(own))
	key = f"{own[0] if card is None else own[1]}{n}"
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
@retry_lost_race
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
