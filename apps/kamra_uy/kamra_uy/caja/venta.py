"""Caja Mayor: todo lo cobrado por la estancia de un movimiento, una sola vez, con la forma de pago de cada cobro. Es el
importe de su factura (D-HR-163: «el hotel debe facturar el importe cobrado al cliente»; D-HR-164: «la factura, por la
venta»).

Cada reserva tiene un solo movimiento y solo él se factura (D-HR-153): lo cobrado en Kamra que su monto no incluye (la
tarjeta virtual, un enlace, el mostrador, lo que puso la plataforma) no tenía por dónde facturarse. La factura es por:

- el monto del movimiento, menos lo que ya se le devolvió al huésped de él (`given_back`);
- más lo cobrado en Kamra por esa habitación (`saldo.apart_rows`; la principal, también lo de la cuenta del grupo), menos
  lo ya devuelto ahí. Lo que el monto ya incluye no se suma otra vez (`_inside`);
- menos lo que va a volver al huésped o a la tarjeta, con las cifras que dicen la ficha y la salida (`_going_back`).

Lo que a la estancia le queda por cobrar no entra: `still_due` lo dice, para avisar antes de facturar (69C2). Ni, facturando
otra habitación de un grupo, lo cobrado en Kamra a la principal: lo dice `main_apart` (70D).

Solo lee. Sin reserva, o si no hay nada de eso, el importe del movimiento, tal cual."""

from __future__ import annotations

import frappe
from frappe.utils import flt

from kamra.channel_payments import VIRTUAL_CARD, is_virtual_card_payment
from kamra_uy.caja import rules, saldo

CAJA, KAMRA = "caja", "kamra"  # dónde se cobró
CARD, GUEST, PLATFORM = "card", "guest", "platform"  # de quién es lo cobrado en Kamra
BILL_BUSY = "La cuenta de la reserva está ocupada en este momento. Vuelva a intentarlo."
NO_RATE = ("Falta la cotización del dólar para sumar a la factura lo cobrado en Kamra. Vuelva a intentarlo en unos "
           "minutos.")


@saldo.only_own_rate()
def collected(doc) -> list[dict]:
	"""[{"where", "mode", "amount"}], en la moneda del movimiento: lo suyo primero y después lo de Kamra. Suman el importe de
	la factura; vacía, si todo lo cobrado se devuelve."""
	alone = [{"where": CAJA, "mode": doc.payment_method, "amount": flt(doc.amount, 2)}]
	if not doc.reservation or flt(doc.amount, 2) <= 0:
		return alone
	res = frappe.get_doc("Reservation", doc.reservation)
	position, bill = saldo._group_bill(res.get("group_booking"))
	apart = _in_kamra(res.name, bill if position and position.main_name == res.name else None)
	worth = saldo._worth([doc]).get(doc.name)
	if not worth:  # en pesos y sin la cotización de su día: la espera, salvo que el importe sea el del monto, sin sumar ni
		# devolver nada, que no depende de ella. Lo que se devuelve lo dicen ya las pantallas con la última guardada: sin
		# mirarlo, la factura iba por 17.200 pesos mientras la salida avisaba de devolver 1.200 (70F)
		with saldo.only_own_rate(False):
			last = saldo._worth([doc]).get(doc.name)
			if apart or (last and _parts(res, doc, apart, *last) != alone):
				frappe.throw(NO_RATE, rules.CajaConflict)
		return alone
	return _parts(res, doc, apart, *worth)


def _parts(res, doc, apart: list[dict], own: float, margin: float) -> list[dict]:
	"""Los cobros de `collected` con el monto en la moneda del hotel (`own`) y el margen del cambio."""
	kamra = round(sum(p["amount"] for p in apart), 2)
	back = _going_back(res, doc, own, margin)
	per = flt(doc.amount) / own
	off = 0.0  # lo que del monto no es dinero nuevo, o ya no está
	if doc.payment_method == rules.FROM_KAMRA:  # documenta lo ya cobrado en Kamra: ese dinero va con su medio, «Saldo MP»
		_take(apart, min(own, kamra), (GUEST, PLATFORM, CARD))
	else:
		off = min(own, saldo.given_back(doc) / per + (_inside(res, doc, own, margin, kamra) if apart else 0.0))
	mine = [{"whose": CAJA, "where": CAJA, "mode": doc.payment_method, "amount": round(own - off, 2)}]
	parts = mine + apart
	_take(parts, back[CARD], (CARD, GUEST, PLATFORM, CAJA))
	_take(parts, back[GUEST], (GUEST, PLATFORM, CAJA, CARD))
	_take(parts, back[CAJA], (CAJA, GUEST, PLATFORM, CARD))
	out = []
	for p in parts:
		# el monto escrito, tal cual, si nada de él se devuelve ni es de Kamra
		amount = flt(doc.amount, 2) if p["whose"] == CAJA and p["amount"] == round(own, 2) else flt(p["amount"] * per, 2)
		if amount > 0:
			out.append({"where": p["where"], "mode": p["mode"], "amount": amount})
	return out


def still_due(doc) -> float:
	"""Lo que a la estancia de un movimiento le queda por cobrar, en la moneda de la Property: no entra en su factura. Es la
	cifra de la ficha: con tarjeta virtual, la de su aviso de cobro (lo que se le cobra a la tarjeta y, aparte, lo que
	debe el huésped de lo suyo); si no, su «Pendiente». La principal de un grupo, alojada, también lo que falta en la cuenta del
	grupo, que factura ella, menos lo que ya hay para eso en Caja. 0 sin reserva o sin poder calcularla ahora."""
	from kamra.api import _stay_balance
	from kamra.channel_payments import collection, paid_outside_shown
	from kamra.reservation_state import paid_outside_bills_of

	if not doc.reservation:
		return 0.0
	res = frappe.get_doc("Reservation", doc.reservation)
	money = _stay_balance(res.name)
	if money.get("unknown"):
		return 0.0
	said = collection(res, money) if res.get("ota_collect") == VIRTUAL_CARD else None
	if said:
		owes = max(0.0, flt(said["due"])) + flt(said["guest_owes"])
	else:
		owes = max(0.0, flt(paid_outside_shown({res.name: money})[res.name].get("due")))
	if (lacks := flt(money.get("group_owes"))) > saldo.CENT \
			and frappe.db.get_value("Group Booking", res.group_booking, "master_reservation") == res.name:
		rooms = _rooms_with(res)
		spare, _others, bill, slack = _group_in_caja(res, money, rooms, paid_outside_bills_of(list(rooms)))
		lacks = min(lacks, round(bill - sum(spare.values()), 2))
		owes += lacks if lacks > (slack if spare else 0.0) else 0.0
	return round(owes, 2) if owes > saldo.CENT else 0.0


def main_apart(doc) -> float:
	"""Lo cobrado en Kamra a la habitación principal del grupo y en la cuenta del grupo, en la moneda de la Property, cuando
	el movimiento es de otra habitación y la principal no tiene el suyo: no va en esta factura ni en ninguna. No se suma:
	puede ser de otra persona, y el comprador lo decide quien factura (D-HR-153); solo se avisa (70D). Si no, 0."""
	group = frappe.db.get_value("Reservation", doc.reservation, "group_booking") if doc.reservation else None
	position, bill = saldo._group_bill(group)
	main = position.main_name if position else None
	if not main or main == doc.reservation or frappe.db.exists(rules.DOCTYPE, {"reservation": main, "amount": (">", 0)}):
		return 0.0
	return round(sum(p["amount"] for p in _in_kamra(main, bill)), 2)


def _in_kamra(room: str, bill: str | None) -> list[dict]:
	"""Lo cobrado en Kamra por la habitación, por medio y de quién es, sin lo ya devuelto: una devolución se resta del cobro
	que devuelve."""
	rows = saldo.apart_rows(room, bill)
	paid = {p.name: p for p in rows}
	sums: dict[tuple, float] = {}
	for p in rows:
		of = paid.get(p.refund_of) or p
		whose = CARD if is_virtual_card_payment(of) else PLATFORM if of.mode == "OTA Prepaid" else GUEST
		sums[whose, of.mode] = round(sums.get((whose, of.mode), 0.0) + flt(p.amount), 2)
	parts = [{"whose": whose, "where": KAMRA, "mode": mode, "amount": amount}
	         for (whose, mode), amount in sums.items() if amount > 0]
	for (whose, _mode), amount in sums.items():
		if amount < 0:  # una devolución que no dice de qué cobro es
			_take(parts, -amount, (whose, GUEST, PLATFORM, CARD))
	return [p for p in parts if p["amount"] > 0]


def _take(parts: list[dict], amount: float, order: tuple) -> None:
	"""Quita `amount` de los cobros, por el orden de quién es el dinero; de los del mismo, del último al primero."""
	left = round(amount, 2)
	for whose in order:
		for p in reversed(parts):
			if left <= 0:
				return
			if p["whose"] == whose:
				x = min(left, p["amount"])
				p["amount"], left = round(p["amount"] - x, 2), round(left - x, 2)


def _inside(res, doc, own: float, margin: float, kamra: float) -> float:
	"""Lo cobrado en Kamra que el monto ya incluye. En un grupo, lo que contestó recepción (`saldo._included`, D-HR-167). Con
	tarjeta virtual, nada: la tarjeta («Sí») no incluye lo que pagó el huésped, ni su dinero («No») la tarjeta (D-HR-170);
	en un grupo, con «No», lo que contestó. En una suelta no se pregunta (D-HR-167): si el monto era lo que faltaba, no lo
	incluye; si era todo lo que costaba, sí (como `saldo.seems_included`); y si no cuadra con nada, es dinero aparte mientras los
	dos juntos no pasen de lo que vale la estancia."""
	virtual, group = res.get("ota_collect") == VIRTUAL_CARD, res.get("group_booking")
	if virtual and not (group and saldo.pays_the_card(doc) is False):
		return 0.0
	slack = saldo.ROUNDING + own * (margin - 1)
	if group:
		if theirs := saldo._said(doc, group, own):
			# lo que pagó la plataforma va en el importe: su línea de la cuenta no se suma otra vez (D-HR-231)
			(position, bill), room = saldo._group_bill(group), doc.reservation
			at_home = sum(flt(p.amount) for p in saldo.apart_rows(room, bill if position and position.main_name == room else None)
			              if p.mode == "OTA Prepaid") if res.get("ota_collect") == saldo.PLATFORM else 0.0
			# si vino sin la comisión, la línea es mayor que lo suyo: lo demás del importe es del huésped y también se factura
			return round(min(at_home, theirs) + saldo._guest_inside(doc, group, own - theirs), 2)
		got = saldo._included(doc, group, own, margin, sale=False)
		return got if got <= own + slack or doc.includes_paid == rules.YES else 0.0  # más de lo que trae, no lo incluye
	at = saldo._collected_at(doc)
	before, late = _paid_then(res.name, at)
	if before + late <= saldo.CENT or (doc.stay_due_set and abs(own - flt(doc.stay_due)) <= slack):
		return 0.0

	def is_(x: float) -> bool:
		return x > saldo.CENT and x / margin - saldo.ROUNDING <= own <= x * margin + saldo.ROUNDING

	price, extras = saldo._booked_then(res.name, at)
	for cost in (price + extras, price):
		if is_(cost):
			return before + late
		if is_(cost - before):
			return 0.0
	from kamra.api import _stay_balance

	cost = max(price + extras, flt(_stay_balance(res.name)["total"]))
	return before + late if own + min(kamra, before + late) > cost + slack else 0.0


def _paid_then(room: str, at) -> tuple[float, float]:
	"""(lo cobrado en Kamra por una suelta cuando se puso el monto; lo que la plataforma puso después: su línea llega al
	alojarse y el monto puede llevarla). El momento de un cobro es el de su primer asiento (`saldo.first_booked`)."""
	rows = saldo.apart_rows(room, None)
	first = saldo.first_booked([p.name for p in rows])
	then = [p for p in rows if p.name not in first or first[p.name] <= at]
	late = [p for p in rows if p not in then and p.mode == "OTA Prepaid"]
	return round(sum(flt(p.amount) for p in then), 2), round(sum(flt(p.amount) for p in late), 2)


def _going_back(res, doc, own: float, margin: float) -> dict[str, float]:
	"""Lo que todavía se tiene que devolver, en la moneda del hotel, por de dónde sale: a la tarjeta virtual y al huésped, de
	lo cobrado en Kamra, y de Caja. Son las cifras de «Por cobrar» en la ficha (`channel_payments.collection`) y las de
	la salida para lo que sobra en Caja."""
	from kamra.api import _stay_balance
	from kamra.channel_payments import _card_back_said, _loose_left_in_caja, collection
	from kamra.reservation_state import paid_outside_bills_of

	money = _stay_balance(res.name)
	if money.get("unknown"):
		frappe.throw(BILL_BUSY, rules.CajaConflict)
	said = collection(res, money) or {}
	refund, parts = flt(said.get("refund")), said.get("refund_parts")
	after = flt((said.get("outside_back") or {}).get("amount"))
	if res.get("ota_collect") == VIRTUAL_CARD:
		# lo del huésped, también lo que se le devuelve después de cobrar la tarjeta (D-HR-170)
		back = {CARD: flt(parts["card"]) if parts else refund, GUEST: flt(said.get("guest_refund")) - after, CAJA: after}
	else:
		back = {CARD: 0.0, GUEST: refund, CAJA: 0.0}
	group, rooms = res.get("group_booking"), _rooms_with(res)
	got = paid_outside_bills_of(list(rooms))
	mine = got.get(res.name) or {}
	if mine.get("card") is True:
		back[CAJA] += _card_back_said(mine, res.name)
	elif group:
		back[CAJA] += _left_of_group(res, doc, money, rooms, got)
	elif mine.get("upto") is not None and res.status not in saldo.ENDED:
		back[CAJA] += _loose_left_in_caja(money, mine)
	return {whose: max(0.0, round(x, 2)) for whose, x in back.items()}


def left_now(res, doc, own: float, margin: float) -> float:
	"""Lo que sobra en Caja y todavía se tiene que devolver, en la moneda del hotel: de una suelta, de su movimiento
	(`_going_back`); de un grupo, de todo él, sea cual sea el movimiento que lo tiene."""
	from kamra.api import _stay_balance
	from kamra.reservation_state import paid_outside_bills_of

	if not res.get("group_booking") or res.get("ota_collect") == VIRTUAL_CARD:
		back = _going_back(res, doc, own, margin)  # con tarjeta virtual, lo del huésped es lo suyo de Caja, cobrada ya la tarjeta o no
		return back[CAJA] + (back[GUEST] if res.get("ota_collect") == VIRTUAL_CARD else 0.0)
	money, rooms = _stay_balance(res.name), _rooms_with(res)
	return 0.0 if money.get("unknown") else _over_in_group(*_group_in_caja(res, money, rooms, paid_outside_bills_of(list(rooms))))


def _over_in_group(spare: dict, others: float, bill: float, slack: float) -> float:
	"""Lo que sobra en Caja a un grupo (`_group_in_caja`); 0 si cabe en el redondeo o en el cambio."""
	left = round(sum(spare.values()) - others - bill, 2)
	return left if left > slack else 0.0


def _rooms_with(res) -> dict:
	"""{reserva: su fila} de su grupo; una suelta, ella."""
	group = res.get("group_booking")
	return {r.name: r for r in frappe.get_all("Reservation", filters={"group_booking": group} if group else {
		"name": res.name}, fields=["name", "status", "ota_collect", "group_booking", "check_out_date"])}


def _left_of_group(res, doc, money: dict, rooms: dict, got: dict) -> float:
	"""De lo que sobra en Caja a un grupo (D-HR-165: lo que ninguna habitación debe), la parte de este movimiento: sale de los
	últimos que se guardaron, así que entre todas las facturas se descuenta una vez. Una diferencia que cabe en el
	redondeo o en el cambio no se devuelve (`saldo._left_over`)."""
	spare, others, bill, slack = _group_in_caja(res, money, rooms, got)
	if res.name not in spare:
		return 0.0
	left = _over_in_group(spare, others, bill, slack)
	for m in reversed(saldo._movements(res)):
		part = min(left, spare.get(m.reservation, 0.0))
		if m.name == doc.name:
			return part
		left = round(left - part, 2)
	return 0.0


def _group_in_caja(res, money: dict, rooms: dict, got: dict) -> tuple[dict, float, float, float]:
	"""({habitación con movimiento: lo que su dinero tiene más allá de lo suyo}, lo que deben de lo suyo las que no lo tienen y el
	cargo sin pagar de las que no vienen (`group_money.fees_alone`, 76B), lo que falta en la cuenta del grupo, la diferencia que no
	se dice)."""
	from kamra.api import _stay_balances
	from kamra.channel_payments import _OUTSIDE_COUNTS, _fees_apart, _outside_in_groups, _own_part, _own_reach
	from kamra.group_money import fees_alone, in_the_end

	counted = {n: o for n, o in got.items() if o.get("amount") is not None
	           and not (rooms[n].ota_collect == VIRTUAL_CARD and o.get("card") is True)}
	live = {n: _own_part(m) for n, m in _stay_balances([n for n, r in rooms.items() if r.status in _OUTSIDE_COUNTS]).items()
	        if not m.get("unknown")}
	# lo que paga de su propia habitación, como `_outside_in_groups`: de una con tarjeta virtual, lo de su huésped
	asks: dict = {}  # y lo que ese dinero pagó por otras que ya salieron y ya no está (77B)
	late: dict = {}  # y lo que paga de las que ya salieron, un minibar cargado después (110B)
	taken = _outside_in_groups({res.name: money}, rooms, got, _OUTSIDE_COUNTS, asks=asks, late=late)
	own = {n: flt(taken.get(n)) for n in counted if rooms[n].ota_collect == VIRTUAL_CARD}
	bill, others = 0.0, sum(owed for _room, _folio, owed in fees_alone(res.get("group_booking")))
	others += sum(sum(x["of"].values()) for x in asks.values()) + sum(late.values())
	for n, m in live.items():
		if rooms[n].ota_collect == VIRTUAL_CARD:
			continue
		shared = max(0.0, flt(m.get("group_share"))) + max(0.0, flt(m.get("group_part")))
		mine = max(0.0, flt(m["due"]) - shared)
		bill += shared
		if n in counted:
			reach = _own_reach(counted[n], mine)  # lo que subió después y no cubre lo paga antes lo que sobra a las demás (73D)
			own[n] = mine if reach is None else min(mine, reach)
			others += mine - own[n]
		else:
			others += mine
	# lo que falta en la cuenta del grupo: repartido entre las que están por llegar, en la última o, si no la pide ninguna
	# todavía, lo que dicen las alojadas (`group_owes`)
	bill = max([bill, *(flt(m.get("group_owes")) for m in live.values())])
	if live and not any(r.ota_collect == VIRTUAL_CARD for r in rooms.values()) and (position := in_the_end(res.get("group_booking"))):
		others += _fees_apart(position, bill)  # con principal, el cargo de la que no viene que esas cifras no llevan (77B)
	# sin lo que ya saldó en otra cuenta (`elsewhere`, 70B): ese dinero pagó la del grupo o la de otra habitación, y contado
	# como sobrante la factura decía «Todo lo cobrado por esta estadía se devuelve» con 150 cobrados (71C)
	spare = {n: max(0.0, flt(o["amount"]) - flt(o.get("elsewhere")) - own.get(n, 0.0)) for n, o in counted.items()}
	return spare, others, bill, max(saldo.ROUNDING, sum(flt(o.get("slack")) for o in counted.values()))
