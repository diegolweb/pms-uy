"""Caja Mayor: el movimiento salda en el folio de Kamra lo que quede pendiente (HR-490; D-HR-153; kickoff D-SC-2 B). En un
grupo, la cuenta de todos solo hasta donde alcance lo pagado (HR-508 y HR-510; D-HR-165).

Lo que recepción cobró fuera de Kamra está en el movimiento de caja de la reserva (HR-484). Para que el check-out de
Kamra no frene a una reserva que ya pagó, el movimiento salda el SALDO pendiente del folio (no su importe: lo que ya
cobró Mercado Pago no se repite), con el patrón de `kamra.channel_payments.post_platform_payment` (R5): una línea
`Payment` sin caja, sin PIN y sin asiento de caja, con su crédito en el libro Guest (`record_payment_ledger`), así
folio y libro cuadran.

- Cuándo: al abrir el diálogo de check-out (`settle_for_checkout`, que el diálogo llama antes de cargar
  `checkout_context` si `property_locale` trae `caja_settles`; desde el día de la salida prevista, con las noches que
  falten ya publicadas, como hace el check-out), antes de los check-outs sin diálogo, el automático y los de varias a la vez (`before_auto_check_out`, gancho
  `kamra_before_auto_check_out`, con la misma condición y el mismo camino; R2-4), y al guardar el movimiento de una reserva Cancelada o No
  Show (`api.save_movement`: no hay check-out; salda la penalidad), y al pasar a Cancelada o No Show una reserva que ya lo
  tiene (`on_reservation_update`; el No Show de la auditoría, por el gancho `kamra_after_no_show`: HR-548). Nunca antes
  de la llegada: no se toca el anticipo, que confirma la reserva y manda recibo y correo. Antes de llegar, Kamra lo ve
  por `paid_outside` (gancho `kamra_paid_outside_bills`): una reserva que espera su pago no se cancela al vencer el
  plazo y una llegada cuenta como garantizada.
- Quien se va antes del día previsto (HR-511): abrir el diálogo salda lo ya cargado, pero no publica noches. Las que
  publica el check-out (las que se quedó o, si el hotel no perdona las demás, todas) las salda ese mismo check-out un
  momento antes de mirar la cuenta (`before_check_out`, gancho `kamra_before_check_out`), y solo ellas: un cargo añadido
  con el diálogo abierto se pide, como en la salida prevista. El diálogo hace lo mismo y lo deshace: dice que ya está
  pagado y no apunta nada. Si pagó noches que no se queda, dice cuánto sobra (todo lo que pagó, en Caja y aparte, menos lo
  que cuesta: `_left_over`); no lo devuelve ni toca el movimiento.
- Qué: por cada folio del lado del huésped con saldo (los que `kamra.checkout.settlement_position` cuenta en `owed`;
  nunca lo que va al city ledger de una empresa, ni su parte de la cuenta del grupo: `company_part`), una línea por su
  saldo, `mode "Other"` (modo de núcleo), en la moneda
  de la Property, `reference "Caja Mayor CM-… · <medio>"`, `idempotency_key "caja:<movimiento>:<folio>:<n>"` y la
  fecha de negocio. Nada si lo pendiente es ≤ 0,01 o si se le debe algo al huésped (`refund_due`: un cobro doble real,
  lo resuelve recepción como hoy; el dinero que espera las noches por publicar no lo es: `_refund_due`). Un cargo posterior (una noche que publica la auditoría) lo salda la siguiente llamada con `:<n+1>`.
- Suelta y sin tarjeta virtual, el movimiento salda lo que la reserva debía fuera de Caja cuando se le puso el monto (la
  cifra de su ficha, guardada al confirmar: `stay_due`, `note_stay_due`) y no más (68J): lo que la cuenta suba después (el
  IVA de la foto que falta, un extra, una noche añadida) se pide, y si baja (acortada), la salida dice cuánto sobra en Caja
  (`_loose_over`, saliendo antes o no): lo menor entre esa cifra y su importe, menos lo saldado. Lo que salda nunca mira
  el monto (D-HR-153); lo que sobra nunca pasa del dinero que entró (HR-511). Un movimiento de antes, sin esa cifra, salda
  todo lo pendiente.
- En un grupo, la habitación que paga sus noches, igual: lo suyo de cuando se puso el monto o, si es más, lo que quede de su
  importe; lo que suba después se pide (`_own_left`, 73D).
- Con tarjeta virtual de una plataforma por cobrar (HR-507b): esa parte (`kamra.channel_payments.card_due`) va en su
  línea, con la marca de la tarjeta delante (`virtual-card:caja:…`), y el resto, lo del huésped, en la de siempre. Sin
  la marca, el check-out volvía a pedir la tarjeta. Solo si el movimiento puede ser la tarjeta (`pays_the_card`): el
  efectivo, la transferencia y el Saldo MP son dinero del huésped, nunca pagan ni marcan la tarjeta, que se sigue pidiendo
  entera; ese dinero paga lo suyo y lo demás se le devuelve después (D-HR-170/172, HR-553).
- Antes de salir, «Hoy» y la ficha cuentan el movimiento como cobrado, por llegar y alojada (`paid_outside_of`, gancho
  `kamra_paid_outside_bills_of`; D-HR-172): suelta, todo; en un grupo, hasta su importe.
- En un grupo (HR-508), el movimiento de una habitación salda también lo de las demás, aquí sí contando su importe
  (menos lo que ya saldó, en cualquier cuenta): al salir ella (`on_reservation_update`), al guardarlo si ya salió
  (`api.save_movement`) y, si algo quedó sin apuntar, en la salida de las que quedan (en la de la última que paga el grupo,
  también el de una alojada que paga lo suyo, sin lo que ella debe, y el de una que no vino: HR-515), paga la cuenta del grupo hasta
  donde alcance, con las noches por venir (`pay_group`); lo que falte se le pide a las que quedan. Y lo de una habitación sin
  movimiento lo paga el de otra hasta donde alcance (`_settle_with_another`). Si al corregir un movimiento resulta que
  pagó de más a la cuenta del grupo, y sigue abierta, se le quita con una línea en contra: se le pide a las que quedan y la
  hoja dice que falta (`give_back`, HR-515). De una cuenta cerrada no se quita nada. Se hace al guardarlo, en la misma
  transacción: si choca, se repite, y al tercer choque no se guarda nada (HR-521). El movimiento corregido lleva una marca
  (`recheck_group`) hasta que eso se mira: si falta la cotización del día, lo hace la próxima hoja de salida del grupo que se
  abra, o el próximo guardado (HR-517).
- En un grupo sin principal, un movimiento que ya saldó cuentas de otras y cuyo monto baja después (o se le da otra habitación u
  otra moneda, o se devuelve con una nota): lo que ya no le alcanza lo pide su propia habitación, que con él paga eso de menos
  de lo suyo; si ya salió, la última en salir; y si no queda nadie, su ficha. Se calcula en cada lectura, con la misma cuenta en
  las pantallas, la factura y la salida (`kamra.channel_payments._short_for_others`, 77B); solo lo que no cabe en la cuenta de
  quien lo pide se apunta, en contra, al abrir su salida (`_ask_short`).
- La última en salir con movimiento propio (HR-510, D-HR-165) salda sus cuentas como una reserva suelta, sin mirar el
  importe; la del grupo y los cargos de las que no vinieron, solo hasta donde alcance lo que le queda (`_settle_rest`),
  con la misma cuenta que las demás. Lo que falte se le pide, y no sale sola. Hasta 1 dólar de diferencia no se pide, ni
  la del cambio de lo que el grupo pagó en pesos (hasta un 5 %). Recepción cobra lo que falta y sube el monto del
  movimiento, o rebaja la cuenta del grupo con un descuento, y vuelve a abrir la salida.
- Lo cobrado en Kamra por esa habitación (una seña, un enlace, el mostrador, lo que puso o se quedó la plataforma) puede
  ir ya dentro del importe o no. Lo dice recepción en la hoja (`includes_paid`, HR-512) y eso manda: «Sí», se le resta
  una vez lo cobrado antes de ponerle ese importe (la cifra que enseñó la hoja: `paid_before`, HR-515); «No», es todo dinero nuevo. Lo cobrado después nunca va dentro. Sin
  respuesta se deduce del importe (`seems_included`), que es también lo que la hoja propone. Lo que Caja pagó y se
  devolvió no vuelve a pagar nada.
- Recibos y correos: ninguno. A esa hora la reserva está alojada, cancelada o no presentada (`receipts.model.kind_for`
  ya no da recibo), y `receipts.issue.on_folio_update` salta las claves `caja:`.

`api._settled` lee estas líneas por su clave para la ficha del movimiento («Saldado por Caja Mayor»).

Usa funciones privadas de Kamra (`kamra.folio._recalculate`, `kamra.api._paid_with_key` y `_stay_balance`,
`kamra.group_money._lock`, `kamra.checkout._NoTrace`): `tests/test_saldo.py` las usa, así que una subida de Kamra que las cambie lo pone en rojo.
"""

from __future__ import annotations

import json
import re
from contextlib import contextmanager

import frappe
from frappe.utils import add_days, flt, get_datetime, getdate, now_datetime, nowdate

from kamra.authz import assert_property_access, require_perm
from kamra.channel_payments import PLATFORM, VIRTUAL_CARD, VIRTUAL_CARD_KEY, card_due, follow_card
from kamra.lost_race import LOST, retry_lost_race, stay_property
from kamra_uy.caja.rules import DOCTYPE, FROM_KAMRA, GUESTS_OWN, NO, YES, is_card, live_invoice, mismatch

KEY = "caja:"
CARD_KEY = f"{VIRTUAL_CARD_KEY}{KEY}"  # lo que el movimiento cobró a la tarjeta virtual de la plataforma
MODE = "Other"
STAY = "Checked In"
GONE = "Checked Out"
ENDED = ("Cancelled", "No Show")
SETTLES = (STAY, *ENDED)
CENT = 0.01
# en la última de un grupo, una diferencia de hasta 1 dólar no se pide, ni cambia si un movimiento es dinero nuevo
ROUNDING = 1.0
NET_OF_FEE = 0.75  # de una venta, lo menos que deja la plataforma: la comisión más cara (Despegar, 20 % y su IVA) es un 24,4 %
FX_MARGIN = 1.05  # el cambio del mostrador no es el del BCU
OWN_RATE = "kamra_uy_caja_own_rate"  # en `frappe.flags`: solo la cotización del día de cada cobro (`only_own_rate`)
REFERENCE = "Caja Mayor {movement} · {method}"  # (la referencia de la línea en el folio)


def key_prefix(movement: str, folio: str) -> str:
	"""Las claves de las líneas de un movimiento en un folio; la n-ésima es este prefijo + n. Con los dos puntos del
	final, CM-0001 no casa con CM-00012."""
	return f"{KEY}{movement}:{folio}:"


def is_caja_line(key: str | None) -> bool:
	"""La clave de una línea del saldado de Caja Mayor, también la de la tarjeta virtual."""
	return (key or "").startswith((KEY, CARD_KEY))


def settle(reservation, keep: dict | None = None, nights_in: bool = False) -> list[str]:
	"""Salda con el movimiento de la reserva lo que quede pendiente en sus folios del lado del huésped y, en un grupo, con
	los de las demás habitaciones y el suyo lo que alcancen. `keep`, {folio: lo que de sus propias cuentas se le sigue
	pidiendo}. `nights_in`: sus noches ya están todas en su cuenta (con `keep`, siempre). Devuelve las líneas `Folio Payment` apuntadas (vacía si no había nada que saldar). No confirma: lo hace
	quien la llama."""
	from kamra import group_money

	res = reservation if not isinstance(reservation, str) else frappe.get_doc("Reservation", reservation)
	if res.status not in SETTLES:
		return []  # antes de la llegada (o ya salida): nada
	movements = _movements(res)
	own = next((m for m in movements if m.reservation == res.name), None) or _card_of_another(res.name, res.get("group_booking"), movements)
	if not res.get("group_booking"):
		return _settle_own(res, own, keep) if own else []
	if not movements or not (own or res.status == STAY):
		return []
	for m in movements:
		if m.recheck_group:  # se corrigió y, sin cotización, lo que pagó de más sigue sin quitar (HR-517)
			give_back(frappe._dict(name=m.reservation, group_booking=res.group_booking))
	gone = [m for m in movements if m is not own and m.status == GONE]
	worth = _worth([own, *gone]) if own else {}  # antes de bloquear: puede preguntar al BCU
	lines = _ask_short(res, movements) + pay_group(res.group_booking, gone) if res.status == STAY else []
	if own:
		_lock_group(res.group_booking)
		if not _waits_answer(res, own):  # sin contestar si fue la tarjeta virtual, nada (HR-553h)
			lines += _settle_own(res, own, keep, worth)
			alone = res.status in ENDED and group_money.fees_alone(res.group_booking)  # su cargo, solo calculado mientras quede alguna
			if not alone and _own_left(res, own, worth) is not None:  # lo que subió después y no cubre, con lo que les sobra a los de las demás
				lines += _settle_with_another(res, [m for m in movements if m is not own], own)
			lines += _settle_rest(res, own, gone, worth, nights_in=nights_in or keep is not None)
	else:
		lines += _settle_with_another(res, movements)
	if res.status == STAY and group_money.settled_with(res):  # y lo que le sobre a una alojada que paga lo suyo o a una que no vino
		lines += pay_group(res.group_booking, [m for m in movements if m is not own and m.status in SETTLES])
	return lines


def _movements(res) -> list:
	"""El movimiento de la reserva y, si es de un grupo, los de sus habitaciones, del más antiguo al más nuevo."""
	group = res.get("group_booking")
	rooms = dict(frappe.get_all("Reservation", filters={"group_booking": group}, fields=["name", "status"],
	                            as_list=True)) if group else {res.name: res.status}
	rows = frappe.get_all(DOCTYPE, filters={"reservation": ("in", list(rooms))}, order_by="creation asc, name asc", fields=[
		"name", "property", "reservation", "amount", "currency", "payment_method", "virtual_card", "movement_date",
		"collection_date", "includes_paid", "paid_before", "platform_said", "platform_part", "recheck_group", "stay_due",
		"stay_due_set", "given_back", "invoice_amount", "invoice_credited", "invoice_currency", "invoice_apart", "invoice_cfe"])
	for row in rows:
		row.status = rooms[row.reservation]
	return rows


def card_after_leaving(reservation: str, movement) -> list[str]:
	"""Una que salió con la tarjeta virtual sin cobrar porque la pagó el huésped (kamra: `left_uncharged`, 94A), y esa tarjeta se
	cobra después en Caja («Sí»): se apunta en su cuenta, como en una No Show (D-HR-176), y lo del huésped queda a devolver. Sin
	esto Kamra la seguía pidiendo y se podía cobrar dos veces. Lo mismo la de otra del grupo cuya tarjeta va en ese importe
	(`_cards_in`). Y si el «Sí» era un error y se corrige, lo que apuntó se deshace (`_card_undone`; 95A)."""
	from kamra.channel_payments import left_uncharged

	res = frappe.get_doc("Reservation", reservation)
	if movement.reservation != res.name or res.get("ota_collect") != VIRTUAL_CARD:
		return []
	movements = _movements(res)
	_card_undone(res, movement, movements)
	own = next((m for m in movements if m.name == movement.name), None)
	if not own or pays_the_card(own) is not True:
		return []
	lines = []
	for room in [res.name, *(n for n, m in _cards_in(res.get("group_booking"), movements).items() if m.name == own.name)]:
		doc = frappe.get_doc("Reservation", room)
		if left_uncharged(doc) and card_due(room) > CENT:
			lines += _settle_own(doc, own)
	return lines


def _card_undone(res, movement, movements: list) -> None:
	"""Lo que un movimiento cobró a la tarjeta virtual de una que ya salió (o con su salida abierta) y, corregido, ya no paga: el «Sí» era un error, o el
	importe ya no alcanza para la de otra. Vuelve a «Por cobrar», como antes: se deshace contra su misma línea, así que no cuenta
	como devuelto a la tarjeta. Con ella, lo que ese «Sí» saldó además (el IVA que su cobro lleva dentro, D-HR-181), que se apunta
	detrás. Sin esto quedaba cobrada y se pedía devolver al huésped lo suyo sin haberla cobrado (95A)."""
	from kamra.channel_payments import CARD_LEFT_ON, left_uncharged

	lines, card = [], set()
	for line in frappe.db.sql("""SELECT p.name, p.amount, p.parent, p.idempotency_key, f.reservation FROM `tabFolio Payment` p
		JOIN `tabFolio` f ON f.name = p.parent WHERE p.parenttype = 'Folio' AND p.amount > 0 AND f.folio_type = 'Guest'
		AND (p.idempotency_key LIKE %s OR p.idempotency_key LIKE %s) ORDER BY p.parent, p.idx""",
			(f"{CARD_KEY}{movement.name}:%", f"{KEY}{movement.name}:%"), as_dict=True):
		if line.idempotency_key.startswith(CARD_KEY):
			card.add(line.parent)
		if line.parent in card:
			lines.append(line)
	if not lines:
		return
	pays = {res.name} if pays_the_card(movement) is True else set()
	pays |= {n for n, m in _cards_in(res.get("group_booking"), movements).items() if m.name == movement.name}
	rooms = {n: frappe.get_doc("Reservation", n) for n in {line.reservation for line in lines} - pays}
	owing = {n for n, room in rooms.items() if left_uncharged(room)}
	for line in lines:
		room = rooms.get(line.reservation)
		if not room or room.status not in (STAY, GONE) or (room.status == GONE and room.name not in owing and (
				not line.idempotency_key.startswith(CARD_KEY) or (room.name == res.name and pays_the_card(movement) is not False))):
			continue  # alojada, con la salida ya abierta, se deshace todo; de la que ya salió, vuelve la tarjeta y nada más
		net = flt(line.amount) + sum(map(flt, frappe.get_all("Folio Payment", filters={
			"parenttype": "Folio", "refund_of": line.name}, pluck="amount")))
		its = {"card": -net} if line.idempotency_key.startswith(CARD_KEY) else {}
		if net > CENT and _settle_folio(line.parent, movement, amount=-net, back=True, of=line.name, **its):
			if room.status == GONE and room.name not in owing:  # salió con ese «Sí», suyo o de la otra: ahora hay que cobrarla
				frappe.db.set_value("Reservation", room.name, CARD_LEFT_ON, now_datetime(), update_modified=False)
			follow_card(room.name)


def _card_of_another(room: str, group: str | None, movements: list):
	"""El movimiento de otra habitación del grupo que lleva dentro la tarjeta virtual de esta (`_cards_in`), o None."""
	return _cards_in(group, movements).get(room) if group else None


def _cards_in(group: str | None, movements: list | None = None) -> dict:
	"""{habitación con tarjeta virtual y sin movimiento propio: el de otra de su grupo que también cobró la suya}. Recepción cobra de
	una vez las tarjetas de dos habitaciones de la misma plataforma y lo apunta en una («Sí», 2.100): la otra se seguía pidiendo y
	se cobraba dos veces (95A). Solo la tarjeta ENTERA, con lo que trae después de la suya: lo que no llega vuelve a la tarjeta, como
	siempre (`_card_left`). Y sin lo que su propia reserva bajó desde entonces: la estancia se acortó y eso también vuelve."""
	from kamra.channel_payments import _card_net, _guest_payments, card_declined, left_uncharged

	if not group:
		return {}
	movements = _movements(frappe._dict(name=None, group_booking=group)) if movements is None else movements
	yes = [m for m in movements if m.payment_method != FROM_KAMRA and flt(m.amount) > CENT and m.status not in ENDED and _card_money(m)]
	if not yes:
		return {}
	rooms = {r.name: r for r in frappe.get_all("Reservation", filters={
		"group_booking": group, "ota_collect": VIRTUAL_CARD, "status": ("not in", ENDED)}, fields=["name", "channel"], order_by="name asc")}
	waiting = [n for n in rooms if n not in {m.reservation for m in movements}]
	worth = _worth(yes, ask=False, later=False) if waiting else {}
	out: dict = {}

	def whole(n: str) -> float:
		"""Lo que paga la tarjeta de una reserva, cobrado ya o por cobrar."""
		res = frappe.get_doc("Reservation", n)
		return card_due(n) + _card_net(res, _guest_payments(res))

	for m in yes:
		if m.name not in worth or m.reservation not in rooms:
			continue
		amount, margin = worth[m.name]
		has, fell = amount - whole(m.reservation) - _given(m, amount), None
		if abs(has - flt(frappe.db.get_value("Reservation", m.reservation, "tax_amount"))) <= ROUNDING + amount * (margin - 1):
			continue  # la suya con el IVA de su documento, que el «Sí» lleva dentro (D-HR-181): no es la tarjeta de otra
		for n in waiting:
			if n in out or rooms[n].channel != rooms[m.reservation].channel or has * margin <= CENT:
				continue
			res = frappe.get_doc("Reservation", n)
			mine = _posted_to_card(m, n)
			due = round(card_due(n) + mine, 2)
			if due <= CENT or has * margin < due - ROUNDING or card_declined(res) or (
					res.status == GONE and mine <= CENT and not left_uncharged(res)):
				continue
			if fell is None:
				total, tax = _was_then(m.reservation, _collected_at(m))
				now = frappe.db.get_value("Reservation", m.reservation, ["amount_after_tax", "tax_amount"])
				fell = max(0.0, round(total - tax - flt(now[0]) + flt(now[1]), 2))
				has -= fell
				if has * margin < due - ROUNDING:
					break
			out[n], has = m, has - due
	return out


def _posted_to_card(movement, room: str) -> float:
	"""Lo que un movimiento tiene cobrado a la tarjeta virtual de una reserva, sin lo que se deshizo o volvió a ella."""
	lines = frappe.db.sql("""SELECT p.name, p.amount FROM `tabFolio Payment` p JOIN `tabFolio` f ON f.name = p.parent
		WHERE p.parenttype = 'Folio' AND f.reservation = %s AND p.idempotency_key LIKE %s AND p.amount > 0""",
		(room, f"{CARD_KEY}{movement.name}:%"), as_dict=True)
	return round(sum(flt(p.amount) for p in lines) + sum(map(flt, frappe.get_all("Folio Payment", filters={
		"parenttype": "Folio", "refund_of": ("in", [p.name for p in lines])}, pluck="amount") if lines else [])), 2)


def _settle_own(res, movement, keep: dict | None = None, worth: dict | None = None) -> list[str]:
	"""Con el movimiento de la propia reserva: todo lo que su salida pediría de sus cuentas, sin mirar el importe
	(D-HR-153). Lo demás que pide la última de un grupo, en `_settle_rest`. Con tarjeta virtual y dinero del huésped («No»),
	la tarjeta entera y lo suyo POR SU IMPORTE (`_guests_left`, HR-553l). Si el movimiento ES la tarjeta virtual de la
	plataforma («Sí»), lo de la tarjeta y lo de la estancia, nunca lo tecleado (`_billed_of`: extras, una seña perdida): eso
	lo sigue debiendo el huésped y la salida se lo pide (D-HR-170; HR-553g), con la cifra de la ficha (`_paid_outside`), y las
	noches que añadió el hotel y lo que cobra aparte tampoco (D-HR-181; revisión 68). Sin
	contestar si fue la tarjeta (`_waits_answer`), nada: saldado como dinero del huésped, el «Sí» de después daba lo
	tecleado por pagado con la tarjeta (HR-553h)."""
	from kamra.channel_payments import _billed_of, hotel_sales_due
	from kamra.checkout import settlement_position

	if _waits_answer(res, movement):
		return []
	position = settlement_position(res.name)
	# terminada con «Sí»: la tarjeta, ENTERA, antes que nada, también si el dinero del huésped pagó solo una parte: topada
	# a lo pendiente, se seguía pidiendo lo demás de la tarjeta y lo suyo no salía a devolver (HR-553p, D-HR-170)
	lines = _card_over_theirs(res, movement, position)
	if lines:
		position = settlement_position(res.name)
	# con dinero del huésped («No»), lo que la tarjeta trajo de más que lo que paga ahora (acortada) vuelve a la tarjeta: no
	# es lo que se le debe a él, ni quita lo que él debe de lo suyo, que su dinero sigue pagando (67E)
	back = _card_back(res, movement)
	refund = round(_refund_due(res, position) - back, 2)
	if res.get("ota_collect") == VIRTUAL_CARD and res.get("group_booking") and not _someone_left_early(res.group_booking):
		# lo que la cuenta del GRUPO tiene a favor es dinero del grupo, que la salida devuelve de esa cuenta: no es lo que el
		# huésped pagó de más que lo suyo. Contado como suyo, su dinero («No») no pagaba su IVA y el «Sí» pagaba la tarjeta y
		# no ese IVA (D-HR-181): la salida se lo pedía otra vez y devolvía los 100 del grupo, 80 de neto con la ficha en 100
		# (revisión 68u, 🟠 1). Si alguna se fue antes, `_refund_due` ya lo quita
		refund = round(refund + sum(min(0.0, flt(f["balance"])) for f in position["folios"] if f["folio_type"] == "Group"), 2)
	card_only = res.get("ota_collect") == VIRTUAL_CARD and pays_the_card(movement) is True
	# el que ES la tarjeta («Sí»): la tarjeta ENTERA en su cuenta en cuanto se abre la salida, el día que sea, aunque las
	# noches aún no estén en la cuenta o la dejen a favor (68J). Topada al saldo mientras faltaban noches, la salida la
	# apuntaba en dos pasadas que no casaban: la de verdad, al abrirla, por lo que la cuenta tenía; la que la prueba y la
	# deshace, con las noches, por el resto. Pedía devolver lo que la cuenta de verdad no tenía a favor y el check-out no
	# dejaba salir (G3A); y alargada en casa, antes del día de salida, pedía a la tarjeta lo que Caja ya le había cobrado
	# (RES-2026-01589). Terminada, lo hace `_card_over_theirs`
	card_whole = card_only and res.status not in ENDED and card_due(res.name) > CENT
	# con lo del huésped que ya sobra (pagado aparte, la estancia acortada), la tarjeta y nada más: lo suyo se le devuelve.
	# Sin esto no saldaba nada: la salida devolvía a la tarjeta todo lo que trajo, le pedía otra vez su parte y, sin
	# ofrecer al huésped lo suyo, no dejaba salir (revisión 67DE)
	card_first = card_whole and refund > 0
	# lo tecleado: del huésped, menos lo que ya pagó él (HR-553k: si no, lo que el movimiento salda, el IVA de su documento,
	# se le pedía también; sobre todo con la salida abierta antes de publicar las noches, cuando la tarjeta paga los extras)
	# y las noches que añadió el hotel (`hotel_nights_due`): son una venta del hotel y se le piden al huésped; el «Sí» paga
	# lo que vendió la plataforma y nada más (D-HR-181). Antes las pagaba también y nadie las pedía (RES-2026-01589). Lo
	# mismo lo que el hotel cobra aparte (la limpieza, las mascotas, el huésped de más, con su IVA) y el cargo de la salida
	# anticipada por esas noches: `hotel_sales_due` lo suma. Antes el «Sí» los daba por pagados y nadie los pedía
	# (revisión 68, 🔴 1). Por debajo de 0, lo que el huésped pagó de más que lo suyo, quede como quede de más (las noches
	# del hotel que quitó la salida anticipada o «Cambiar fechas», su IVA pagado en Kamra antes del «Sí»): se le devuelve
	# entero y el «Sí» paga siempre lo que vendió la plataforma con el IVA de su documento (D-HR-181, pregunta 4). Topado
	# en 0, la cuenta a favor dejaba al «Sí» solo la tarjeta y ese IVA salía de lo que se le devolvía (L68-d2-1: 370,50 de
	# 434,50, con la limpieza de 44); topado en lo que quitó la salida anticipada (68N), con «Cambiar fechas» devolvía 200
	# de 220 y su IVA pagado antes del «Sí» se le devolvía o no según la estancia (revisión 68b, 🔴 1 y 🟠 2; 68N-3)
	typed = round(_billed_of([res.name])[res.name][1] + hotel_sales_due(res) - guest_paid_of([res.name])[res.name], 2) \
		if card_only else 0.0
	# eso, con la cuenta a favor: el «Sí» salda todavía ese IVA, también con la tarjeta ya apuntada. Por llegar o alojada:
	# la terminada la salda `_card_over_theirs` (HR-553o/p)
	gone = typed < -CENT and res.status not in ENDED
	if not card_whole and not gone and (refund > 0 or flt(position["owed"]) + max(0.0, -refund) <= CENT):
		return lines
	for folio in position["folios"]:
		theirs = back if folio.get("folio_type") == "Guest" and folio.get("reservation") == res.name else 0.0
		back -= theirs  # una vez: en su primera cuenta del huésped
		if folio.get("city_ledger_company") or _of_the_rest(res, folio) or (
				flt(folio.get("balance")) + theirs <= CENT and not ((card_whole or gone) and folio.get("folio_type") == "Guest")):
			continue
		if card_only and folio.get("folio_type") != "Guest":
			continue  # la tarjeta paga la cuenta del huésped, no otra
		part = flt(folio.get("company_part")) + flt((keep or {}).get(folio["name"]))
		if res.get("ota_collect") == VIRTUAL_CARD and folio.get("folio_type") == "Guest":
			card = card_due(res.name)
			if pays_the_card(movement) is False:
				# dinero del huésped: la tarjeta se sigue pidiendo entera (D-HR-170/172) y su dinero paga lo suyo POR SU
				# IMPORTE, también lo que ya se debía antes de una salida anticipada (`keep`): lo que falte lo paga él y lo
				# que sobre se le devuelve después de cobrar la tarjeta (`_after_card`). Sin mirar el importe (D-HR-153),
				# el día de la salida no se le pedía lo que faltaba y antes de tiempo se le pedía todo lo de antes y se le
				# devolvía después la diferencia: tres cifras según cuándo saliera (HR-553l)
				# y sin lo que vuelve a la tarjeta (`_card_back`): netado con eso, la salida le volvía a pedir lo suyo, y en un
				# grupo su dinero iba todo a las demás o salía como sobrante (67E)
				part = flt(folio.get("company_part")) + max(0.0, card)
				more = min(round(flt(folio.get("balance")) + theirs - part, 2), _guests_left(res))
				line = _settle_folio(folio["name"], movement, part, amount=more) if more > CENT else None
				if line:
					lines.append(line)
				continue
			if card > CENT and not pays_the_card(movement):
				part += card
				card = 0.0
			# la tarjeta ENTERA (`card_whole`), también si el dinero del huésped ya pagó más que lo suyo: topada al saldo, una
			# estancia acortada (antes de llegar o al salir antes) dejaba sin apuntar parte de la tarjeta, la salida se la
			# pedía a la tarjeta otra vez y lo que sobraba del huésped no salía a devolverle; con la cuenta a cero, después no
			# dejaba salir (D-HR-170, como `card_due` y el check-out de Kamra). Lo que el movimiento traiga de más que la
			# tarjeta lo dice la salida (`_card_left`)
			line = _settle_folio(folio["name"], movement, part, card, amount=card) if card > CENT else None
			if line:
				lines.append(line)
				follow_card(res.name)  # la comisión que se quedó la plataforma, antes de mirar lo que falta
			if card_first and not gone:
				card_first = False  # con lo del huésped a favor, nada más: lo suyo se le devuelve
				continue
			if card_only:
				# lo que falta, salvo lo tecleado (extras), que lo paga el huésped
				rest = round(flt(frappe.db.get_value("Folio", folio["name"], "balance")) - part, 2)
				more = round(rest - typed, 2)
				typed = max(0.0, round(typed - max(0.0, rest), 2))
				line = _settle_folio(folio["name"], movement, part, amount=more) if more > CENT else None
				if line:
					lines.append(line)
				continue
		upto = _own_left(res, movement, worth, sum(max(0.0, flt(f["balance"]) - flt(f["company_part"])) for f in settlement_position(
			res.name)["folios"] if not f["city_ledger_company"] and not _of_the_rest(res, f)) if res.get("group_booking") else None)
		if others := _fee_by_others(res, movement, worth):  # el resto sigue debido: lo paga la última salida (`_pay_fees`)
			most = max(0.0, round(flt(folio.get("balance")) - part - others, 2))
			upto = most if upto is None else min(upto, most)
		line = _settle_folio(folio["name"], movement, part, upto=upto)
		if line:
			lines.append(line)
	return lines


def _loose_left(res, movement) -> float | None:
	"""De una reserva suelta sin tarjeta virtual, lo que el movimiento puede saldar todavía: lo que debía la reserva fuera de
	Caja cuando se le puso el monto (`stay_due`, la cifra de su ficha), menos lo que ya saldó. Lo que la cuenta suba después
	(el IVA de la foto que falta, un extra, una noche más) se pide, y si baja, lo que sobra lo dice la salida (`_loose_over`);
	sin leer el monto (D-HR-153, 68J). None si no aplica o si no se sabe (un movimiento de antes): salda todo lo pendiente,
	como antes."""
	if res.get("group_booking") or res.get("ota_collect") == VIRTUAL_CARD or not movement.get("stay_due_set"):
		return None
	return max(0.0, round(flt(movement.stay_due) - _posted(movement) - _given_of_stay(movement), 2))


def _fee_by_others(res, movement, worth: dict | None = None) -> float:
	"""De una que no viene en un grupo en el que cada una paga lo suyo, lo que de su cargo cubre lo que les sobra a las demás, sin lo
	que trae su propio movimiento: su ficha pide solo lo que falta (`group_money.fees_alone`, 76B). Saldado el cargo entero con esos
	40, lo de las demás quedaba libre y lo que subiera después (un extra, el precio, una nota) no lo pedía nadie (revisión 76B)."""
	from kamra import group_money
	from kamra.channel_payments import paid_outside_now

	if res.status not in ENDED or not group_money.fees_alone(res.get("group_booking")):
		return 0.0
	covered = flt((paid_outside_now(frappe.get_doc("Reservation", res.name)) or {}).get("amount"))
	amount, margin = (worth or _worth([movement])).get(movement.name) or (0.0, 1.0)
	mine = amount - _posted(movement) - _given(movement, amount) - _included(movement, res.group_booking, amount, margin)
	return max(0.0, round(covered - max(0.0, mine), 2))


def _own_left(res, movement, worth: dict | None = None, owes: float | None = None) -> float | None:
	"""Lo que el movimiento puede saldar todavía de las cuentas de su propia habitación. Suelta, `_loose_left`. En un grupo, si
	la habitación paga sus noches: lo que debía de lo suyo al ponerle el monto (`stay_due`), sin mirar el importe, o lo que le
	quede de su importe, si es más (D-HR-165). Lo que la cuenta suba después por encima de eso se pide (73D: 330 en Caja, el
	precio a 422,21 y salía debiendo 92,21), y lo que ese dinero pagó por otras que ya salieron y ya no está, también: es la
	cuenta de las pantallas (`kamra.channel_payments._own_reach`, 77B). `owes`, lo que deben ahora sus cuentas (sin él, lo que
	deberán a la salida). `worth`, el de `_worth`; sin la cotización, solo lo primero. None, todo."""
	from kamra.api import stay_account
	from kamra.channel_payments import _own_reach

	if not res.get("group_booking"):
		return _loose_left(res, movement)
	if res.get("ota_collect") == VIRTUAL_CARD:
		return None
	given = _given(movement)
	upto = round(flt(movement.stay_due) - _posted(movement, res.name) - given, 2) if movement.get("stay_due_set") else None
	if movement.payment_method == FROM_KAMRA or movement.name not in (worth or {}):
		return None if upto is None else max(0.0, upto)
	amount, margin = worth[movement.name]
	others = _on_others(movement, res.group_booking)
	if others and owes is None:
		owes = flt((stay_account(res.name, with_group=False) or {}).get("due"))
	return _own_reach({"upto": upto, "amount": amount - _posted(movement) - _included(movement, res.group_booking, amount, margin) - given,
	                   "on_others": others, "margin": amount * (margin - 1)}, flt(owes))


def _on_others(movement, group: str | None) -> bool:
	"""¿Un movimiento saldó también cuentas de otras habitaciones de su grupo, y en él cada una paga lo suyo (sin principal ni
	empresa, ni tarjeta virtual)? Si su monto baja después, ese dinero ya no está y alguien lo tiene que pedir
	(`kamra.channel_payments._short_for_others`, 77B). Con el medio Saldo MP, no: su monto no es dinero de Caja. Y el que en la
	suya saldó más de lo que ahora cuenta como suyo (`_short_after_leaving`)."""
	if not group or movement.payment_method == FROM_KAMRA:
		return False
	if movement.get("stay_due_set") and _posted(movement, movement.reservation) > flt(movement.stay_due) + CENT:
		return _each_its_own(group) or _own_by_answer(movement, group)
	return bool(frappe.db.sql("""SELECT 1 FROM `tabFolio Payment` p JOIN `tabFolio` f ON f.name = p.parent
		WHERE p.parenttype = 'Folio' AND p.idempotency_key LIKE %s AND (f.folio_type = 'Group' OR f.reservation != %s) LIMIT 1""",
		(f"{KEY}{movement.name}:%", movement.reservation))) and _each_its_own(group)


def _each_its_own(group: str) -> bool:
	"""¿Un grupo sin principal ni empresa que pague, ni ninguna con tarjeta virtual? (como `group_money.fees_alone`). Con una principal
	que no paga nada de las demás, también: corregido a 100 menos lo de una que ya salió, esos 100 no los pedía nadie (110F)."""
	position = _group_bill(group)[0]
	alone = position.main and not position.covered and not position.partly and not (position.bill and position.bill.credit())
	return (alone or not position.pays()) and not frappe.db.exists("Reservation", {"group_booking": group, "ota_collect": VIRTUAL_CARD})


def _own_by_answer(movement, group: str) -> bool:
	"""En un grupo con principal, ¿el movimiento de una que cobra la plataforma, dicho cuánto pagó ella? Lo demás es de su huésped
	y paga lo suyo: su cuenta, no la del grupo. Corregido a menos tras su salida, los 100 que ya no están no los pedía nadie
	(D-HR-231). Con una de tarjeta virtual en el grupo, no, como `_each_its_own`."""
	return frappe.db.get_value("Reservation", movement.reservation, "ota_collect") == PLATFORM \
		and _said(movement, group, flt(movement.amount)) is not None \
		and not frappe.db.exists("Reservation", {"group_booking": group, "ota_collect": VIRTUAL_CARD})


def _ask_short(res, movements: list) -> list[str]:
	"""Al abrir la salida de una, lo que se le pide además de su cuenta: lo que un movimiento pagó por otras que ya salieron y, con
	el monto que tiene ahora, no le alcanza, cuando quien pagó también salió o le falta más de lo suyo. Las pantallas ya lo
	calculan (`_outside_in_groups`, `asks`); la salida solo cobra el saldo de una cuenta, así que aquí, y no antes, se
	apunta en contra en la suya. No hay que deshacerlo: si el monto vuelve a subir, a ese movimiento le sobra justo eso y la
	paga (77B)."""
	from kamra.channel_payments import _OUTSIDE_COUNTS, _outside_in_groups

	if not any(_on_others(m, res.group_booking) for m in movements):
		return []
	worth = _worth(movements)
	if not any(m.name in worth and _posted(m) + _given(m, worth[m.name][0]) + _included(m, res.group_booking, *worth[m.name])
	           > worth[m.name][0] + CENT for m in movements):
		return []  # a ninguno le falta: nada, sin mirar las cuentas
	_lock_group(res.group_booking)
	rooms = {r.name: r for r in frappe.get_all("Reservation", filters={"group_booking": res.group_booking}, fields=[
		"name", "status", "ota_collect", "group_booking", "booked_check_out_date", "check_out_date"])}
	asks: dict = {}
	_outside_in_groups({}, rooms, paid_outside_of(list(rooms), ask=True), _OUTSIDE_COUNTS, asks=asks)
	folio = frappe.db.get_value("Folio", {"reservation": res.name, "folio_type": "Guest", "status": ("!=", "Closed")}, "name",
	                            order_by="creation desc")
	lines = [_settle_folio(folio, m, amount=-asks[res.name]["of"][m.reservation], back=True) for m in movements
	         if m.reservation in asks[res.name]["of"]] if folio and res.name in asks else []
	return [line for line in lines if line]


def _own_due(res) -> float | None:
	"""Lo que una reserva debe ahora de sus propias cuentas, fuera de Caja Mayor: la cifra de su ficha. En un grupo, sin su
	parte de la cuenta del grupo ni lo que ya le paga lo que sobra a los movimientos de las demás (contado también aquí, ese
	dinero pagaba dos veces); None si esa cuenta paga sus noches (ahí manda el importe) o si no se puede calcular."""
	from kamra.api import _stay_balance, stay_account
	from kamra.channel_payments import _OUTSIDE_COUNTS, _outside_in_groups, _own_part

	if not res.group_booking:
		return (stay_account(res.name, with_group=False) or {}).get("due")
	position, _bill = _group_bill(res.group_booking)
	money = _stay_balance(res.name)
	if res.name in position.covered or money.get("unknown"):
		return None
	money = _own_part(money)
	rooms = {r.name: r for r in frappe.get_all("Reservation", filters={"group_booking": res.group_booking}, fields=[
		"name", "status", "ota_collect", "group_booking", "booked_check_out_date", "check_out_date"])}
	others = paid_outside_of([n for n in rooms if n != res.name])
	shared = max(0.0, flt(money.get("group_share"))) + max(0.0, flt(money.get("group_part")))
	theirs = _outside_in_groups({res.name: money}, rooms, others, _OUTSIDE_COUNTS).get(res.name) or 0.0
	return max(0.0, round(flt(money.get("due")) - shared - max(0.0, theirs - shared), 2))


def note_stay_due(movement, answered: bool = False, told: bool = False) -> None:
	"""Al ponerle el monto (o la moneda, o la reserva) a un movimiento, ya confirmado: lo que su reserva debía de lo suyo
	entonces fuera de Caja Mayor (`_own_due`), más lo que este movimiento ya le había
	saldado. Se mira después de confirmar el guardado, porque la cuenta de una alojada prueba la salida y la deshace (como
	`api._read_saved`); si no se puede, queda sin ella y el movimiento salda todo lo pendiente, como antes. De una de un
	grupo que paga sus noches, con tarjeta virtual, ya salida, cancelada o no presentada, nada: su importe y sus reglas
	mandan (la ya salida, si cambia la respuesta, o el monto con «Sí», y queda alguien, `_short_after_leaving`). Con `answered` cambió solo lo que
	recepción dijo de si el monto lleva dentro lo cobrado antes: su cifra vale, y se mira de cero lo que falta en el grupo. Con «Sí»
	puesto después, los 500 de seña no se pedían, o se pedían 250 (96C). Con `told`, lo que cambió es cuánto pagó la plataforma
	(D-HR-231): también se mira de cero, de quien sea la habitación."""

	res = frappe.db.get_value("Reservation", movement.reservation, [
		"name", "status", "group_booking", "ota_collect"], as_dict=True)
	if not res or res.ota_collect == VIRTUAL_CARD or res.status in ENDED or res.status == GONE and not answered:
		return
	try:
		if answered:
			if res.status == GONE and not _short_after_leaving(res, movement):
				return
			position, bill = _group_bill(res.group_booking)
			main = position and res.name == position.main_name
			if position and (told or res.ota_collect != PLATFORM and _paid_apart(
					res.name, bill if main else None, _collected_at(movement))[0] > CENT):
				cover_short(res.group_booking, again=True)
				frappe.db.commit()
			return
		due = _own_due(res)
		if due is None:
			return
		frappe.db.set_value(DOCTYPE, movement.name, {
			# y lo ya devuelto, que se resta de esta cifra al leerla (`_given`)
			"stay_due": round(flt(due) + _posted(movement, res.name if res.group_booking else None) + _given(movement), 2),
			"stay_due_set": 1}, update_modified=False)
		if res.group_booking:
			cover_short(res.group_booking)
		frappe.db.commit()
	except LOST:
		frappe.db.rollback()  # otra salida o un guardado a la vez: sin la cifra, como antes
	except Exception:
		from kamra.privacy import guest_traceback

		frappe.db.rollback()
		frappe.log_error(title="kamra_uy: lo que debía la reserva al poner el monto, sin guardar",
		                 message=guest_traceback(movement))


def _short_after_leaving(res, movement) -> bool:
	"""Una que ya salió, si cambia la respuesta y en su grupo, en el que cada una paga lo suyo, queda alguien: lo que saldó de su
	cuenta y con esa respuesta no le alcanza deja de contar como suyo (`stay_due`), y se le pide a la que queda, como si se hubiera
	corregido antes de salir (`_on_others`). Su cuenta no se toca (97C)."""
	from kamra.group_money import LIVE

	worth = _worth([movement]).get(movement.name)
	if not worth or not res.group_booking or not (_each_its_own(res.group_booking) or _own_by_answer(movement, res.group_booking)) \
			or res.ota_collect == PLATFORM and _said(movement, res.group_booking, worth[0]) is None \
			or not frappe.db.exists("Reservation", {"group_booking": res.group_booking, "status": ("in", LIVE)}):
		return False
	left = max(0.0, worth[0] - _included(movement, res.group_booking, *worth))
	own = round(min(left, posted := _posted(movement, res.name)), 2)
	# con el monto también cambiado, su cifra se borró al guardarlo: vale de nuevo si falta más que la diferencia del cambio (97G)
	short = posted - own > max(CENT, worth[0] * (worth[1] - 1))
	frappe.db.set_value(DOCTYPE, movement.name, {"stay_due": own, **({"stay_due_set": 1} if short else {})}, update_modified=False)
	return True


def cover_short(group: str, again: bool = False) -> list[str]:
	"""Lo que en un grupo les sobra a unos movimientos paga lo que les faltó a otros, los de las habitaciones que pagan sus
	noches: deja de contar en lo que ellos saldan sin mirar el importe (`stay_due`). Hoy nadie paga más ni menos, y lo que suba
	después se pide: con 200 en una de 300 y después 400 en la otra, los 100 de más se contaban otra vez para la noche que se
	añadía. Al revés ya era así (`_own_due`) (74A). Con `again`, de cero (`note_stay_due`). Los movimientos que cambia."""
	from kamra.channel_payments import _OUTSIDE_COUNTS, _outside_in_groups

	rooms = {r.name: r for r in frappe.get_all("Reservation", filters={"group_booking": group}, fields=[
		"name", "status", "ota_collect", "group_booking", "booked_check_out_date", "check_out_date"])}
	everyone = _movements(frappe._dict(name=None, group_booking=group))
	mine = [m for m in everyone if m.stay_due_set and m.payment_method != FROM_KAMRA and m.status in _OUTSIDE_COUNTS
	        and rooms[m.reservation].ota_collect != VIRTUAL_CARD]
	worth = _worth(mine, ask=False)
	# si de alguno no se sabe si lleva dentro lo cobrado antes, solo se pide lo de siempre: 500 de seña y 800 por cada una lo pagan
	# todo, y se pedían 500 (96C)
	sure = not _unanswered(everyone, group)
	was = _uncut(group, [m for m in mine if m.name in worth], rooms, sure and not again)
	short = {}
	for m in mine:
		if m.name not in worth:
			continue
		amount, margin = worth[m.name]
		lacks = flt(m.stay_due) - _posted(m, m.reservation) - max(0.0, amount - _posted(m) - _included(m, group, amount, margin))
		if lacks > max(CENT, amount * (margin - 1)):
			short[m.name] = (lacks, flt(m.stay_due))
		elif lacks > CENT and m.name in was:  # cabe en el margen del cambio: como estaba
			frappe.db.set_value(DOCTYPE, m.name, "stay_due", was.pop(m.name), update_modified=False)
	out = [name for name in was if name not in short]
	if not short:
		return out
	free: dict = {}
	_outside_in_groups({}, rooms, paid_outside_of(list(rooms)), _OUTSIDE_COUNTS, free=free)
	left = flt(free.get(group))
	# y lo que le falta a una que cobra el hotel se pide (D-HR-165), esté al lado de quien esté: 500 por 1.050 junto a otra del hotel
	# salía sin pedir los 550 (96A). Ese dinero no es de nadie más: no paga ni sobra
	sale = sum(flt(x) for x in _read_sale_in(group).values())
	# y a una que cobra la plataforma, si se dijo cuánto de ese importe es de ella: lo demás es del huésped (D-HR-231)
	collected = {m.name for m in mine if rooms[m.reservation].ota_collect != PLATFORM or _said(m, group, flt(m.amount)) is not None}
	for name, (lacks, due) in short.items():
		if (sale > CENT or sure and (name in was or lacks > ROUNDING)) and name in collected:
			frappe.db.set_value(DOCTYPE, name, "stay_due", round(due - lacks, 2), update_modified=False)
			out.append(name)
		elif (cut := round(min(lacks, left), 2)) > CENT:
			frappe.db.set_value(DOCTYPE, name, "stay_due", round(due - cut, 2), update_modified=False)
			left = round(left - cut, 2)
			out.append(name)
		elif name in was:
			out.append(name)
	return out


def _unanswered(movements: list, group: str) -> bool:
	"""Si alguno de esos movimientos de un grupo lleva sin contestar lo que la hoja pregunta (`asks_includes`), con algo cobrado
	antes en Kamra, y su importe no cuadra con nada o no se puede comparar (sin cotización): no se sabe si va dentro."""
	waiting = [m for m in movements if not m.includes_paid and m.payment_method != FROM_KAMRA]
	if not waiting:
		return False
	(position, bill), worth = _group_bill(group), _worth(waiting, ask=False)
	for m in waiting:
		at, amount = _collected_at(m), (worth.get(m.name) or (0.0,))[0]
		theirs = _said(m, group, amount)
		guests, own = theirs is not None, amount - flt(theirs)  # dicho lo de la plataforma, solo se compara lo del huésped
		if guests and m.name in worth and own <= CENT:
			continue
		if _paid_apart(m.reservation, bill if position and m.reservation == position.main_name else None, at, guests=guests)[0] > CENT and (
				m.name not in worth or seems_included(m.reservation, own, _rate_margin(m), position, bill, at, guests=guests) is None):
			return True
	return False


def _uncut(group: str, movements: list, rooms: dict, sure: bool = True) -> dict:
	"""Antes de mirar otra vez lo que falta (`cover_short`), a las que cobra el hotel, lo que deben de verdad: lo que les recortó una
	venta de la plataforma que iba en su importe deja de valer si después esa venta, o el IVA de la otra, se apunta aparte. Con 2.100
	en la del hotel y luego 1.155 en la de Airbnb, sobran 945. Y, si no es `sure`, lo que se les recortó antes de no saberse, sin lo
	que se les cargó después, que sí se pide (96C). {movimiento: lo que tenía}."""
	sold = _read_sale_in(group)
	if not sold and sure:
		return {}
	was = {}
	for m in movements:
		if rooms[m.reservation].ota_collect == PLATFORM and _said(m, group, flt(m.amount)) is None:
			continue
		due = _own_due(rooms[m.reservation])
		due = None if due is None else round(flt(due) + _posted(m, m.reservation) + _given(m), 2)
		if due is not None and not sold:
			due = round(due - _owed_since(m.reservation, _collected_at(m))[1], 2)
		if due is not None and due > flt(m.stay_due) + CENT:
			was[m.name], m.stay_due = flt(m.stay_due), due
			frappe.db.set_value(DOCTYPE, m.name, "stay_due", due, update_modified=False)
	return was


def _card_back(res, movement=None) -> float:
	"""Con tarjeta virtual, lo que se le cobró a la tarjeta de más que lo que paga ahora (la estancia se acortó), menos lo ya
	devuelto: vuelve a la tarjeta, no al huésped, y no paga nada suyo (`kamra.channel_payments.card_paid_over`, como la
	salida y la ficha). Con `movement`, solo si es dinero del huésped («No»); el que ES la tarjeta lo dice `_card_left`."""
	if res.get("ota_collect") != VIRTUAL_CARD or (movement is not None and pays_the_card(movement) is not False):
		return 0.0
	from kamra.channel_payments import _guest_payments, card_paid_over

	return card_paid_over(res, _guest_payments(res))


def _card_over_theirs(res, movement, position: dict) -> list[str]:
	"""Una Cancelada o No Show cuyo movimiento ES la tarjeta virtual de la plataforma («Sí»): la tarjeta, ENTERA, en su
	cuenta, aunque la deje a favor del huésped porque su dinero (efectivo, su tarjeta en «Cuenta») ya pagó la penalidad o
	una parte; eso es lo suyo, a devolver ya (D-HR-170). Sin esto el «Sí» no apuntaba nada con todo pagado (HR-553o), y con
	una parte pagada apuntaba la tarjeta solo hasta lo pendiente (HR-553p): la ficha y «Hoy» seguían pidiendo el resto de
	la tarjeta y «Cuenta» dejaba cobrarlo otra vez. Antes de llegar o alojada no: la salida la salda
	(`settle_for_checkout`); con dinero del huésped («No»), nada, como siempre."""
	if res.status not in ENDED or res.get("ota_collect") != VIRTUAL_CARD or pays_the_card(movement) is not True \
			or (card := card_due(res.name, guess=False)) <= CENT:
		return []  # sin adivinar (D-HR-169): un cobro con tarjeta aún sin contestar no es la tarjeta; el «Sí» dice que fue esta
	folio = next((f for f in position["folios"] if f.get("folio_type") == "Guest" and not f.get("city_ledger_company")
	              and not _of_the_rest(res, f)), None)
	line = _settle_folio(folio["name"], movement, card=card, amount=card) if folio else None
	if not line:
		return []
	follow_card(res.name)  # la comisión que se quedó la plataforma, como al saldar la tarjeta con lo pendiente
	return [line]


def _guests_left(res) -> float:
	"""Lo que le queda por saldar al dinero del huésped en Caja Mayor de una reserva con tarjeta virtual («No»), en la
	moneda de la Property: lo pagado, menos lo ya devuelto y lo que ya saldó (`paid_outside_of`, con la cotización que
	pide la salida). Sin ella, nada: no cuenta, como en la ficha."""
	got = paid_outside_of([res.name], ask=True).get(res.name) or {}
	return max(0.0, round(flt(got.get("amount")), 2)) if got.get("card") is False and got.get("amount") is not None else 0.0


# --- el grupo (HR-508) --------------------------------------------------------------------------------------------

def _of_the_rest(res, folio: dict) -> bool:
	"""De lo que salda la última de un grupo: la cuenta del grupo o el cargo de una que no vino, no su propia cuenta."""
	return bool(res.get("group_booking")) and (folio["folio_type"] == "Group" or folio["reservation"] != res.name)


def _settle_rest(res, movement, gone: list, worth: dict, nights_in: bool = False) -> list[str]:
	"""La última de un grupo, con su propio movimiento (HR-510, D-HR-165): la cuenta del grupo y los cargos de las que no
	vinieron, por lo que se debe hoy y hasta donde alcance lo que le queda después de su cuenta. Lo que falte se le pide,
	salvo una diferencia de hasta 1 dólar o la del cambio: la de su movimiento y la de los que ya salieron, que pagaron en
	pesos lo suyo. Con un movimiento sin cotización, nada: se pide, y lo salda otra apertura de la salida. Lo que sobra en
	su propia cuenta se le devuelve aparte (HR-517); si se va antes, solo con sus noches ya cargadas (`nights_in`): hasta
	entonces las espera. Con el movimiento que ES la tarjeta virtual de la plataforma («Sí»), nada: ese dinero es de la
	tarjeta y lo que traiga de más vuelve a ella (`_card_left`), nunca paga otra habitación; lo del grupo se le pide."""
	from kamra.checkout import settlement_position

	position = settlement_position(res.name)
	owes = {f["name"]: round(flt(f["balance"]) - flt(f["company_part"]), 2) for f in position["folios"]
	        if _of_the_rest(res, f) and not f["city_ledger_company"]}
	owes = {folio: amount for folio, amount in owes.items() if amount > CENT}
	over = any(flt(f["balance"]) < -CENT for f in position["folios"] if _of_the_rest(res, f))
	waits = flt(position["refund_due"]) > 0 and not nights_in and _nights_to_come(res)
	if over or waits or not owes or movement.name not in worth or _card_money(movement):
		return []

	def left(m) -> tuple[float, float]:
		"""Lo que le queda a un movimiento, sin el margen del cambio y con él."""
		amount, margin = worth[m.name]
		spent = _posted(m) + _included(m, res.group_booking, amount, margin) + _given(m, amount)
		return max(0.0, round(amount - spent, 2)), max(0.0, round(amount * margin - spent, 2))

	has, reach = left(movement)
	for m in gone:
		if m.name in worth:
			without, with_margin = left(m)
			reach += with_margin - without
	if max(reach, has + ROUNDING) >= sum(owes.values()) - CENT / 2:
		has = sum(owes.values())
	lines = []
	for folio, amount in owes.items():
		line = _settle_folio(folio, movement, amount=min(amount, has))
		if line:
			lines.append(line)
			has -= min(amount, has)
	return lines


def pay_group(group: str, movements: list) -> list[str]:
	"""Lo que les queda a estos movimientos, de habitaciones que ya salieron (a los de una alojada, sin lo que debe la suya), a
	la cuenta del grupo: no más de lo que le falta al final (`group_money`: las noches por venir y los cargos de las que no vinieron, sin la parte de una empresa a
	crédito). Se le resta antes lo pagado aparte que su importe ya incluye (`_included`). Nada sin cuenta de grupo
	abierta, ni con un movimiento en pesos sin cotización: lo recoge la salida siguiente. Nunca el que ES la tarjeta virtual
	de la plataforma («Sí», `_card_money`)."""
	from kamra import group_money

	movements = [m for m in movements if not _card_money(m)]  # el de la tarjeta de la plataforma, solo su reserva
	bill, lacks = _group_lacks(group) if movements else (None, 0.0)
	if not bill or lacks <= CENT:
		return []
	worth = _worth(movements)  # antes de bloquear: puede preguntar al BCU
	if not worth:
		return []
	_lock_group(group)
	# sin lo que su dinero paga antes de lo suyo cargado tras salir: la ficha de la última pedía 4 y su salida no los pedía (110B)
	late = _paid_of_the_gone(group) if any(m.status == GONE for m in movements) else {}
	lines = []
	for movement in movements:
		bill, lacks = _group_lacks(group)
		if not bill or lacks <= CENT:
			break
		if movement.name not in worth:
			continue
		left = _left(movement, group, *worth[movement.name]) - late.get(movement.reservation, 0.0)
		line = _settle_folio(bill, movement, amount=lacks if left * _rate_margin(movement) >= lacks else left)
		if line:
			lines.append(line)
			group_money.settle(group)  # y de ahí, los cargos de las que no vinieron
	return lines


def _left(movement, group: str, amount: float, margin: float) -> float:
	"""Lo que le queda a un movimiento para el grupo: sin lo que ya saldó, lo pagado aparte que ya incluye, lo que ya se le
	devolvió al huésped y, si su habitación sigue alojada, lo que ella debe."""
	from kamra.api import stay_account

	account = stay_account(movement.reservation, with_group=False) if movement.status == STAY else None
	return amount - _posted(movement) - _included(movement, group, amount, margin) - _given(movement, amount) \
		- _owes_of_its_money(movement, account)


def _given(movement, worth: float | None = None) -> float:
	"""Lo ya devuelto al huésped de un movimiento (`given_back`), en la moneda de la Property (`worth`, su importe en ella): ya no
	paga nada, ni de lo suyo ni del grupo, ni sobra."""
	given = given_back(movement)
	if given <= CENT:
		return 0.0
	if worth is None:
		worth = (_worth([movement], ask=False, later=False).get(movement.name) or (0.0,))[0]
	return round(given * worth / flt(movement.amount), 2)


def _given_of_stay(movement, worth: float | None = None) -> float:
	"""De una suelta, lo ya devuelto que era para pagar su estancia: sin lo que trajo de más sobre lo que debía al ponerle el
	monto (`stay_due`), que al devolverlo no quita nada de ella (350 por 300 y 50 devueltos: la salida pedía 50)."""
	if (given := _given(movement, worth)) <= CENT:
		return 0.0
	if worth is None:
		worth = (_worth([movement], ask=False, later=False).get(movement.name) or (0.0,))[0]
	return max(0.0, round(given - max(0.0, worth - flt(movement.stay_due)), 2))


def _owes_of_its_money(movement, account: dict | None) -> float:
	"""Lo que la habitación de un movimiento debe y su dinero paga antes que el grupo (`stay_account`, sin el grupo). Con
	tarjeta virtual y dinero del huésped («No»), sin la tarjeta: esa la paga la plataforma, cobrada o no, y su dinero paga
	solo lo suyo (D-HR-165/170), como lo cuentan las pantallas (`kamra.channel_payments._outside_in_groups`). Restando
	también la tarjeta, la salida de otra habitación del grupo antes de cobrarla le pedía lo que sus pantallas ya daban por
	pagado (los 50 de más de su dinero) y `_left_over` se los devolvía al final (HR-553n)."""
	due = flt((account or {}).get("due"))
	if due > CENT and pays_the_card(movement) is False \
			and frappe.db.get_value("Reservation", movement.reservation, "ota_collect") == VIRTUAL_CARD:
		due = max(0.0, due - card_due(movement.reservation))
	return due


def give_back(res, noted: bool = False) -> None:
	"""Lo que el movimiento de esta habitación pagó por el grupo y, con el importe o la respuesta que tiene ahora, no le
	alcanzaba: a la cuenta del grupo o, en la suya, a otra habitación (HR-521). Todo se quita de la del grupo, que es la que se le
	pide a la última en salir; si hay una empresa, solo lo que pagó en ella. Lo que saldó de cuentas propias no, que esas se saldan
	sin mirar el importe. Una vez mirado, quita la marca de corregido (`recheck_group`); sin cotización no se puede mirar, y la
	deja para la próxima. Con `noted`, lo devuelto con una nota de crédito a quien ya salió: hecha la última salida no queda a
	quién pedírselo ni precio que bajar, así que solo se quita lo que ahí sobra o paga el de otra que ya salió (74D)."""
	movement = next(m for m in _movements(res) if m.reservation == res.name)
	worth = _worth([movement]).get(movement.name)  # antes de bloquear: puede preguntar al BCU
	if not worth:
		return
	position, bill = _group_bill(res.group_booking)
	if bill:
		_lock_group(res.group_booking)
	if movement.recheck_group:
		frappe.db.set_value(DOCTYPE, movement.name, "recheck_group", 0, update_modified=False)
	if not bill:  # cada una paga lo suyo: solo pudo pagar el cargo de una que no vino
		amount, margin = worth
		left = _left(movement, res.group_booking, amount, margin)
		if left > CENT or -left > amount * (margin - 1) + ROUNDING:
			_fees_back(res, movement, left)
		return
	own = frappe.get_all("Folio", filters={"reservation": res.name, "folio_type": ("!=", "Group")}, pluck="name")
	paid = sum(flt(p.amount) for p in frappe.get_all("Folio Payment", filters={
		"idempotency_key": ("like", f"{KEY}{movement.name}:%")}, fields=["parent", "amount"])
		if p.parent == bill or not (position.company or p.parent in own))
	amount, margin = worth
	over = -_left(movement, res.group_booking, amount, margin)
	if noted and not frappe.db.exists("Reservation", {
			"group_booking": res.group_booking, "status": ("not in", (GONE, *ENDED))}):
		paid = min(paid, _spare_when_all_left(res, movement))
	if paid > CENT and over > amount * (margin - 1) + ROUNDING:
		_settle_folio(bill, movement, amount=-min(paid, over), back=True)


def owed_again(res) -> None:
	"""Una nota devuelve dinero de una alojada con la hoja de salida ya abierta: lo que ese dinero había pagado, de su cuenta o, en un
	grupo, de la de todos (`give_back`), se vuelve a deber, como si la nota se hubiera hecho antes de abrirla; si no, salía y nadie
	cobraba los 100 (78C; suelta, 78D). Lo que pagó por otras sin principal lo pide `_ask_short`."""
	if res.group_booking:
		give_back(res)
	movement = next((m for m in _movements(res) if m.reservation == res.name), None)
	posted = _posted(movement, res.name) if movement and not _card_money(movement) else 0.0
	card = frappe.db.get_value("Reservation", res.name, "ota_collect") == VIRTUAL_CARD
	if posted <= CENT or _on_others(movement, res.group_booking) or (card and res.group_booking) \
			or not (worth := _worth([movement]).get(movement.name)):
		return
	given = _given(movement, worth[0])
	if res.group_booking:
		left = worth[0] - _posted(movement) - _included(movement, res.group_booking, *worth) - given
		if movement.stay_due_set:
			left = max(left, flt(movement.stay_due) - posted - given)
	elif card:  # suelta con tarjeta virtual: el dinero del huésped («No») paga lo suyo por su importe (`_guests_left`)
		left = worth[0] - posted - given
	elif movement.stay_due_set:  # la cuenta de `_loose_left`, sin mirar el monto (D-HR-153)
		left = flt(movement.stay_due) - posted - _given_of_stay(movement, worth[0])
	else:
		return  # un movimiento de antes: salda todo lo pendiente
	over = min(-left, given, posted)
	for folio in frappe.get_all("Folio", filters={"reservation": res.name, "folio_type": ("!=", "Group"), "status": ("!=", "Closed")},
	                            pluck="name", order_by="creation desc") if over > CENT else ():
		paid = sum(map(flt, frappe.get_all("Folio Payment", filters={
			"parenttype": "Folio", "parent": folio, "idempotency_key": ("like", f"{key_prefix(movement.name, folio)}%")}, pluck="amount")))
		if (back := round(min(over, paid), 2)) > CENT and _settle_folio(folio, movement, amount=-back, back=True):
			over -= back


def _spare_when_all_left(res, movement) -> float:
	"""Hecha la última salida de un grupo, lo que se puede quitar de su cuenta sin que quede debiendo: lo que tiene de más y lo
	que les queda a los movimientos de las otras que ya salieron (`pay_late`)."""
	from kamra import group_money

	position = group_money.in_the_end(res.group_booking)
	others = [m for m in _movements(res) if m.status == GONE and m.name != movement.name and not _card_money(m)]
	worth = _worth(others) if others else {}
	return round(max(0.0, -position.needs() if position else 0.0)
	             + sum(max(0.0, _left(m, res.group_booking, *worth[m.name])) for m in others if m.name in worth), 2)


def _settle_with_another(res, movements: list, own=None) -> list[str]:
	"""Una habitación sin movimiento, con el de otra del grupo que está alojada o ya salió: hasta donde le alcance a ese, sin lo
	que debe su habitación, lo que falta de la cuenta del grupo y lo pagado aparte que ya incluye. Lo demás se le pide (HR-515b).
	Aquí sin el margen del cambio: un extra pequeño cabría en él y quedaría perdonado sin que nadie lo pagara. El que ES la
	tarjeta virtual de otra («Sí», `_card_money`), nunca: es dinero de la plataforma. Y con `own`, el suyo, lo que subió
	después y él no cubre (`_own_left`). Lo que así les falta a otras con el suyo va antes, como en las pantallas (73D)."""
	from kamra.api import stay_account
	from kamra.channel_payments import _OUTSIDE_COUNTS
	from kamra.checkout import settlement_position

	card = max(0.0, card_due(res.name)) if res.get("ota_collect") == VIRTUAL_CARD else 0.0

	def mine() -> dict:
		"""Lo que debe sin lo que aún se cobra a la tarjeta de la plataforma, que este dinero nunca paga: sus extras sí, como los paga
		el del propio huésped; se le pedían en mano y luego la salida decía que sobraban (104A)."""
		owed, left = _owes(res, settlement_position(res.name)), card
		for folio in sorted(owed, key=owed.get, reverse=True) if left else ():
			left, owed[folio] = max(0.0, round(left - owed[folio], 2)), max(0.0, round(owed[folio] - left, 2))
		return {folio: x for folio, x in owed.items() if x > CENT}

	waiting = [m for m in movements if m.stay_due_set and m.status not in (GONE, *ENDED) and (not own or m.reservation < res.name)]
	# también lo de las que se cancelaron o no vinieron, sin lo que el hotel se quedó: es dinero del grupo, y las pantallas ya
	# lo contaban; la salida pedía 200 y al final decía que sobraban 300 (74A)
	# y al salir, lo de una que aún no ha llegado, sin lo que ella debe: la ficha ya decía 0 y la salida pedía 50 (97B)
	counts = (*_OUTSIDE_COUNTS, GONE, *ENDED) if res.status == STAY else (STAY, GONE, *ENDED)
	movements = [m for m in movements if m.status in counts and not _card_money(m)]
	worth = _worth(movements) if mine() else {}
	if not worth:
		return []
	short = 0.0
	for m, got in ((m, _worth([m])) for m in waiting):
		reach = _own_left(frappe._dict(name=m.reservation, group_booking=res.group_booking), m, got)
		short += max(0.0, flt((stay_account(m.reservation, with_group=False) or {}).get("due")) - reach)
	_lock_group(res.group_booking)
	owes = mine()
	_bill, lacks = _group_lacks(res.group_booking)
	# de una por llegar que paga el grupo, lo que debe ya lleva su parte de lo que le falta a esa cuenta (la principal, todo): restado
	# otra vez, se pedían en mano 105 ya pagados. Y lo que falta se resta una vez entre todos los movimientos, no a cada uno: es la
	# cuenta de las pantallas (`kamra.channel_payments._outside_in_groups`, 106C)
	parts = _group_parts(res.group_booking) if lacks > CENT else {}
	# y si no alcanza para todas, lo que las pantallas dicen que le toca a esta: reparten por orden, no a la que sale antes
	reach = _paid_by_mates(res) if lacks > CENT and not own else None
	lines = []
	for movement in movements:
		account = stay_account(movement.reservation, with_group=False) if movement.name in worth else None
		if not account and movement.status not in ENDED or movement.name not in worth:
			continue
		amount, margin = worth[movement.name]
		left = amount - _posted(movement) - _owes_of_its_money(movement, account) + parts.get(movement.reservation, 0.0) \
			- _included(movement, res.group_booking, amount, margin) - _given(movement, amount)
		pays = min(lacks, max(0.0, left))
		lacks, left = lacks - pays, left - pays
		kept = min(short, max(0.0, left))
		short, left = short - kept, left - kept
		for folio, owed in owes.items():
			pays = max(0.0, round(min(owed, left, owed if reach is None else reach), 2))
			lines.append(_settle_folio(folio, movement, amount=pays))
			owes[folio] -= pays
			left -= pays
			reach = None if reach is None else reach - pays
	return [line for line in lines if line]


def _paid_by_mates(res) -> float:
	"""Lo que el dinero de Caja Mayor de las otras habitaciones del grupo paga de lo de esta, la cifra de las pantallas."""
	from kamra.channel_payments import _OUTSIDE_COUNTS, _outside_in_groups

	rooms = {r.name: r for r in frappe.get_all("Reservation", filters={"group_booking": res.group_booking}, fields=[
		"name", "status", "ota_collect", "group_booking", "booked_check_out_date", "check_out_date"])}
	return flt(_outside_in_groups({}, rooms, paid_outside_of(list(rooms), ask=True), _OUTSIDE_COUNTS).get(res.name))


def _refund_due(res, position: dict) -> float:
	"""Lo que se le debe al huésped. Si se va antes, con las noches que publicará la salida ya en su cuenta (se prueba y se
	deshace): el dinero que las espera no sobra, ni en su cuenta ni en la del grupo (HR-511c). Si alguna del grupo se fue
	antes, sin lo que sobra en la cuenta del grupo: son las noches que Caja le pagó antes de acortarla (HR-511), y no quitan
	que lo de esta habitación también esté pagado."""
	from kamra.checkout import _NoTrace, settlement_position
	from kamra.folio import post_remaining_nights

	if flt(position["refund_due"]) > 0 and flt(position["owed"]) > CENT and _nights_to_come(res):
		with _NoTrace("caja_nights"):
			post_remaining_nights(frappe.get_doc("Reservation", res.name))
			position = settlement_position(res.name)
	due = flt(position["refund_due"])
	if due > 0 and _someone_left_early(res.get("group_booking")):
		due += sum(min(0.0, flt(f["balance"])) for f in position["folios"] if f["folio_type"] == "Group")
	return round(due, 2)


def _nights_to_come(res) -> bool:
	"""Alojada y con noches que su cuenta todavía no tiene: se va antes de lo previsto o la auditoría no ha cerrado la última."""
	from kamra.business_date import hotel_today

	return res.status == STAY and bool(
		res.get("booked_check_out_date") or getdate(hotel_today(res.property)) < getdate(res.check_out_date))


def _its_day(res) -> bool:
	"""Ya es el día de su salida, como lo mira la propia salida (`checkout.early_departure_plan`): el del calendario, aunque la
	auditoría no haya cerrado la noche. Quien se va de madrugada, antes del cierre, durmió su última noche y no se va antes (90A)."""
	from kamra.business_date import get_business_date

	return max(getdate(nowdate()), getdate(get_business_date(res.property))) >= getdate(res.check_out_date)


def _leaves_early(res) -> bool:
	"""Alojada y se va antes de lo previsto: las noches que falten las publica y las salda la salida (`before_check_out`)."""
	return res.status == STAY and bool(res.get("booked_check_out_date") or not _its_day(res))


def _someone_left_early(group: str | None) -> bool:
	return bool(group and frappe.db.exists("Reservation", {
		"group_booking": group, "booked_check_out_date": ("is", "set")}))


def _owes(res, position: dict) -> dict:
	"""{folio: lo que el huésped debe} de los folios de la propia habitación; nada si se le debe algo."""
	if _refund_due(res, position) > 0:
		return {}
	owes = {f["name"]: round(flt(f["balance"]) - flt(f["company_part"]), 2) for f in position["folios"]
	        if f["reservation"] == res.name and f["folio_type"] != "Group" and not f["city_ledger_company"]}
	return {folio: amount for folio, amount in owes.items() if amount > CENT}


def _group_lacks(group: str) -> tuple[str | None, float]:
	"""(la cuenta abierta del grupo, si la hay; lo que le falta al final)."""
	from kamra import group_money

	position = group_money.in_the_end(group)
	if not position:
		return None, 0.0
	return (position.bill.name if position.bill else None) or None, position.unpaid()


def _group_parts(group: str) -> dict:
	"""{habitación por llegar que paga la cuenta del grupo: su parte de lo que le falta} (`group_share` de `api._stay_balances`)."""
	from kamra import group_money

	position = group_money.in_the_end(group)
	return position._parts() if position else {}


def _lock_group(group: str) -> None:
	"""En fila con las demás salidas del grupo, en el orden de Kamra: la reserva y después las cuentas."""
	from kamra import group_money

	group_money._lock(group_money.Position(group))


def keep_rate(movement) -> None:
	"""El dinero del huésped en Caja Mayor de una reserva con tarjeta virtual («No», o efectivo, transferencia, Saldo MP)
	en otra moneda: la cotización del BCU de su día se pide y se guarda ya (`fx.quote`, como la salida), al guardarlo o al
	contestar «No». Sin ella, «Hoy», la ficha, «Pago de la reserva» y el enlace (`_worth` sin `ask`) no lo contaban y
	pedían lo suyo entero (135) mientras la salida, que sí la pide, pedía lo que le faltaba (35) (HR-553m). Si el BCU no
	contesta, nada: la pide luego la primera pantalla (`fx.fetch_later`), como antes; y si tarda, como mucho `fx.WITHIN_S`
	en total: el guardado tiene la fila bloqueada y el DNS no tenía tope (HR-553n). Pasado ese tope, se guarda igual."""
	from kamra_uy.fiscal import fx

	if not movement.get("reservation") or pays_the_card(movement) is not False or movement.payment_method == FROM_KAMRA \
			or frappe.db.get_value("Reservation", movement.reservation, "ota_collect") != VIRTUAL_CARD \
			or movement.currency == frappe.get_cached_value("Property", movement.property, "currency"):
		return
	try:
		fx.quote(movement.property, "USD", movement.collection_date or movement.movement_date, within=fx.WITHIN_S)
	except fx.FxPendingError:
		pass


@contextmanager
def only_own_rate(on: bool = True):
	"""Dentro, un cobro en pesos solo vale con la cotización de su día (`_worth`): el importe de una factura
	(`venta.collected`), que la espera (D-HR-74). Con `on` False, otra vez también con la última guardada, como las
	pantallas: para saber si hay que esperarla."""
	before = frappe.flags.get(OWN_RATE)
	frappe.flags[OWN_RATE] = on
	try:
		yield
	finally:
		frappe.flags[OWN_RATE] = before


def _worth(movements: list, ask: bool = True, later: bool = True) -> dict:
	"""{movimiento: (su importe en la moneda de la Property, margen del cambio)}. Sin `ask`, solo con la cotización ya
	guardada (`fx.stored_rate`), nunca la red: «Hoy» y la ficha no esperan al BCU; la que falta se pide al fondo
	(`fx.fetch_later`; sin `later`, ni eso: para lo que solo se enseña). Con `ask`, se espera al BCU como mucho
	`fx.WITHIN_S` en total (HR-553n). Mientras la de su día no está, con o sin `ask`, la última guardada anterior
	(`fx.last_known`), así que las pantallas y la salida dicen lo mismo; al llegar la buena, la diferencia cabe en el margen
	del cambio. Sin contarlo, se volvía a pedir lo ya pagado y no se decía lo que se devuelve (70D: reiniciado, y las
	mañanas tras un feriado). Sin ninguna, el movimiento falta. La factura solo cuenta con la suya (`only_own_rate`).
	Dicho cuánto pagó la plataforma (`_said`), el margen es el de la parte del huésped y no el del importe entero: lo de ella son
	otros pesos, y los 47,50 de margen de sus 38.000 tapaban los 40 de extras que él debía (D-HR-231). Quien compare solo la
	parte del huésped con una cifra usa el suyo entero (`_rate_margin`)."""
	from kamra_uy.fiscal import fx

	out, waiting, last = {}, set(), {}
	told = {m.reservation for m in movements if m.get("platform_said") and _rate_margin(m) != 1.0}
	groups = dict(frappe.get_all("Reservation", filters={"name": ("in", list(told))}, fields=["name", "group_booking"],
	                             as_list=True)) if told else {}
	for m in movements:
		home = frappe.get_cached_value("Property", m.property, "currency")
		if m.currency == home:
			out[m.name] = (flt(m.amount), 1.0)
			continue
		on = m.collection_date or m.movement_date
		if ask:
			try:
				rate = flt(fx.quote(m.property, "USD", on, within=fx.WITHIN_S)[0])
			except fx.FxPendingError:
				rate = 0.0
		else:
			rate = flt(fx.stored_rate(m.property, "USD", on))
			if not rate and later:
				waiting.add((m.property, str(getdate(on)) if on else None))
		if not rate and not frappe.flags.get(OWN_RATE):
			if (m.property, on) not in last:
				last[m.property, on] = flt(fx.last_known(m.property, "USD", on))
			rate = last[m.property, on]
		if not rate:
			continue
		amount, margin = round(flt(m.amount) / rate if home == "USD" else flt(m.amount) * rate, 2), FX_MARGIN
		if amount > CENT and (theirs := _said(m, groups.get(m.reservation), amount)):
			margin = 1 + (FX_MARGIN - 1) * max(0.0, amount - theirs) / amount
		out[m.name] = (amount, margin)
	for property, on in waiting:
		if on:
			fx.fetch_later(property, "USD", on)
	return out


def _rate_margin(movement) -> float:
	"""El margen del cambio de unos pesos de un movimiento que se comparan con una cifra en la moneda de la Property; 1 en ella."""
	return 1.0 if movement.currency == frappe.get_cached_value("Property", movement.property, "currency") else FX_MARGIN


def _posted(movement, room: str | None = None) -> float:
	"""Lo que este movimiento ya saldó, en cualquier cuenta o, con `room`, en las propias de esa habitación."""
	where = {"parent": ("in", frappe.get_all("Folio", filters={"reservation": room, "folio_type": ("!=", "Group")},
	                                          pluck="name") or [""])} if room else {}
	return sum(map(flt, frappe.get_all("Folio Payment", filters={"parenttype": "Folio", **where}, or_filters=[
		["idempotency_key", "like", f"{KEY}{movement.name}:%"],
		["idempotency_key", "like", f"{CARD_KEY}{movement.name}:%"]], pluck="amount")))


def _group_bill(group: str | None) -> tuple:
	"""(las cuentas del grupo; la suya, si paga algo de las habitaciones). Sin grupo, (None, None)."""
	from kamra import group_money

	position = group_money.position_now(group) if group else None  # una vez por lista, no por cada movimiento
	return position, position.bill.name if position and position.bill and position.pays() else None


def _included(movement, group: str | None, amount: float, margin: float, sale: bool = True) -> float:
	"""Lo cobrado en Kamra que el importe de un movimiento ya incluye, para restárselo una vez (HR-512): lo de antes de
	ponerle ese importe, si recepción dijo «Sí» (`includes_paid`; con el medio Saldo MP, siempre) o, sin respuesta, si lo
	parece (`seems_included`). Lo cobrado después es dinero aparte, menos, en un grupo, lo de la plataforma: su línea y su
	comisión llegan al alojarse o al saldar, y el importe es el de la venta entera, salvo que por su cifra sea dinero del
	huésped (`_guests_own`). Con `sale`, también lo que la plataforma cobró y aún no está en la cuenta porque no ha llegado, y lo
	de las otras habitaciones cuya venta va en ese mismo importe (`_sale_in`). Si recepción dijo cuánto del importe lo pagó la
	plataforma (`_said`), eso y lo del huésped que ya iba dentro, y nada se calcula (D-HR-231)."""
	if (theirs := _said(movement, group, amount)) is not None:
		return round(theirs + _guest_inside(movement, group, amount - theirs), 2)
	inside = _own_inside(movement, group, amount, margin)
	if not group or not sale:
		return inside
	inside = round(inside + _sale_in(group).get(movement.name, 0.0), 2)
	# apuntada neta de comisión, la venta de la plataforma no va dentro por más de lo que trae: las pantallas restaban los 200 de
	# comisión de lo que sobra (650) y la salida no (850) (95A)
	if inside > amount and frappe.db.get_value("Reservation", movement.reservation, "ota_collect") == PLATFORM:
		return max(0.0, round(amount, 2))
	return inside


def _said(movement, group: str | None, amount: float) -> float | None:
	"""De un movimiento de un grupo, lo que recepción dijo que pagó la plataforma (Airbnb, Despegar sin tarjeta), en la moneda de
	la Property (`amount`, su importe en ella): no es dinero del huésped, venga entera o sin la comisión, y pase lo que pase
	después con esa reserva (D-HR-231). None si no lo dijo, y entonces se calcula como siempre (`_read_sale_in`), o si no se
	pregunta: una suelta, el medio Saldo MP y la tarjeta virtual («Sí»)."""
	if not group or not movement.get("platform_said") or movement.payment_method == FROM_KAMRA or flt(movement.amount) <= CENT \
			or _card_money(movement):
		return None
	return round(amount * min(1.0, max(0.0, flt(movement.platform_part) / flt(movement.amount))), 2)


def platform_of(reservation: str | None) -> str | None:
	"""De una habitación de un grupo, quién cobra en él lo de alguna («Airbnb», «Despegar» o los dos): la hoja pregunta cuánto del
	importe pagó. None si nadie: no se pregunta (D-HR-231)."""
	group = frappe.db.get_value("Reservation", reservation, "group_booking") if reservation else None
	names = {r or "OTA" for r in frappe.get_all("Reservation", filters={"group_booking": group, "ota_collect": PLATFORM},
	                                            pluck="channel")} if group else ()
	return " y ".join(sorted(names)) or None


def all_said(group: str | None) -> bool:
	"""¿De todos los movimientos de un grupo se sabe cuánto pagó la plataforma? Sí también si no cobra lo de ninguna (D-HR-231)."""
	if not group or not frappe.db.exists("Reservation", {"group_booking": group, "ota_collect": PLATFORM}):
		return True
	return all(m.platform_said for m in _movements(frappe._dict(name=None, group_booking=group))
	           if m.payment_method != FROM_KAMRA and flt(m.amount) > CENT and not _card_money(m))


def platform_fees(group: str | None) -> None:
	"""El cargo de una que cobra la plataforma, cancelada o no presentada, en un grupo en el que se sabe de cada movimiento cuánto
	pagó ella: lo paga la plataforma. Se apunta en su cuenta, y así no se le pide al huésped en ningún sitio ni se lo lleva lo que
	le sobra: vuelve entero. Si deja de saberse, la línea se quita, y como siempre (D-HR-231)."""
	from kamra.channel_payments import platform_pays_fee

	ended = frappe.get_all("Reservation", filters={"group_booking": group, "ota_collect": PLATFORM, "status": ("in", ENDED)},
	                       pluck="name", order_by="name asc") if group else []
	if not ended:
		return
	movements = _movements(frappe._dict(name=None, group_booking=group))
	pays = any(m.platform_said for m in movements) and all_said(group)
	for room in ended:
		if platform_pays_fee(room, pays) <= CENT:
			continue
		for folio in frappe.get_all("Folio", filters={"folio_type": "Guest", "reservation": room}, fields=["name", "balance"], order_by="name asc"):
			over = -flt(folio.balance)
			for m in movements:  # lo que ya le había pagado el dinero del huésped, deshecho
				paid = sum(flt(x) for x in frappe.get_all("Folio Payment", filters={"parenttype": "Folio", "parent": folio.name,
					"idempotency_key": ("like", f"{KEY}{m.name}:%")}, pluck="amount"))
				if (cut := round(min(paid, over), 2)) > CENT and _settle_folio(folio.name, m, amount=-cut, back=True):
					over = round(over - cut, 2)


def _guest_inside(movement, group: str, own: float) -> float:
	"""Dicho lo que pagó la plataforma, lo cobrado antes en Kamra al huésped que va dentro de su parte (`own`): lo que contestó
	recepción o, sin respuesta, si lo parece. Lo de la plataforma que ya está en la cuenta no cuenta, y nunca pasa de su parte."""
	(position, bill), room, says = _group_bill(group), movement.reservation, movement.includes_paid
	here = bill if position and room == position.main_name else None
	if own <= CENT or says == NO or not flt(movement.paid_before) and not apart_rows(room, here):
		return 0.0
	at = _collected_at(movement)
	before = _guests_before(room, here, at, flt(movement.paid_before) if says == YES else 0.0)
	inside = says == YES if says else seems_included(room, own, _rate_margin(movement), position, bill, at, guests=True) is not False
	return min(own, before) if inside and before > CENT else 0.0


def _guests_before(room: str, bill: str | None, at, seen: float) -> float:
	"""Lo que el huésped de una habitación había pagado en Kamra en ese momento, sin lo de la plataforma. Vale antes la cifra que vio
	quien contestó (`seen`), no lo que entró entre medias; una contestada con lo de la plataforma dentro, no (D-HR-231)."""
	before, _platform, late = _paid_apart(room, bill, at, guests=True)
	return seen if CENT < seen <= before + late + CENT else before


def _own_inside(movement, group: str | None, amount: float, margin: float) -> float:
	"""`_included` de su propia habitación, con lo que ya está en las cuentas."""
	room, (position, bill) = movement.reservation, _group_bill(group)
	if not flt(movement.get("paid_before")) and not apart_rows(room, bill if position and room == position.main_name else None):
		return 0.0  # nada cobrado en Kamra: «Por cobrar» mira así muchos grupos (74A)
	at = None if movement.payment_method == FROM_KAMRA else _collected_at(movement)
	before, _platform, late = _paid_apart(room, bill if position and room == position.main_name else None, at)
	taken = flt(_sale_said(group).get(room)) if group else 0.0  # su venta ya la dijo el de otra: aquí queda lo demás (D-HR-231)
	late, taken = late - min(late, taken), taken - min(late, taken)
	if late and at:
		collector = frappe.db.get_value("Reservation", room, "ota_collect")
		if collector == VIRTUAL_CARD and pays_the_card(movement) is False:
			# dinero del huésped («No») de una con tarjeta virtual: la tarjeta cobrada después no va en él (HR-553m: en un grupo,
			# se restaba de su dinero y lo dejaba en negativo: ni pagaba lo suyo ni le sobraba nada al grupo)
			late = 0.0
		elif late > CENT and collector == PLATFORM and _guests_own(movement, amount, margin, late):
			late = 0.0
	says = YES if at is None else movement.includes_paid
	if says == YES and at:
		before = flt(movement.paid_before) or before  # la cifra que vio quien contestó, no lo que entró entre medias
	if taken > CENT and _platform:
		before = max(0.0, before - taken)
	if before > CENT and (says == YES if says else seems_included(room, amount, margin, position, bill, at) is not False):
		return round(before + late, 2) if group else before
	return late if group else 0.0


def _guests_own(movement, amount: float, margin: float, sold: float) -> bool:
	"""Si el importe de un movimiento de una que cobra la plataforma es dinero del huésped (su IVA, una persona más, un extra) y
	no la venta (`sold`): es lo que la habitación debía aquí al ponérselo (`stay_due`), o no llega a la mitad de la venta. Así se
	mira la cifra y no por qué dejó de deberlo: los 105 del IVA pagados y quitados se tomaban por parte de los 1.050 de Airbnb y no
	los decía nadie. Con 0 no se sabe. Lo apuntado de menos (900 por 1.050) sigue siendo la venta (D-HR-153)."""
	def is_(x: float) -> bool:
		return x > CENT and x / margin - ROUNDING <= amount <= x * margin + ROUNDING

	if amount <= CENT or is_(sold):
		return False
	return bool(movement.get("stay_due_set")) and is_(flt(movement.stay_due)) or amount * margin < sold / 2


def _sale_in(group: str) -> dict:
	"""{movimiento de un grupo: lo que lleva dentro de lo que cobró la plataforma (Airbnb, Despegar), además de lo de su
	habitación que ya está en la cuenta}. Recepción apunta de una vez los 2.100 que Airbnb pagó por dos habitaciones: contados
	solo los 1.050 de la suya, «Hoy», la lista y la última salida pedían devolver los otros 1.050; y antes de llegar, cuando la
	plataforma aún no está en ninguna cuenta, los 2.100. Lo de su habitación que está por llegar y, con lo que le quede después
	de lo que deben aquí ella (`stay_due`) y las demás, lo de cada una de las otras que cobra la plataforma y no lleva ya otro
	movimiento, según `_sale_part`. Cada venta va en un solo movimiento."""
	from kamra.reads import once

	return once(("caja sale", group), lambda: _read_sale_in(group), of=("group", group))


def _sale_said(group: str) -> dict:
	"""{habitación que cobra la plataforma: lo que de su venta va en movimientos en los que recepción lo dijo}: primero la suya y
	luego las otras, de mayor a menor. Si llega a lo que la plataforma manda sin la comisión, toda: lo que falta es comisión y no va
	en otro movimiento. {} si nadie lo dijo: todo se lee como siempre (D-HR-231)."""
	from kamra.reads import once

	return once(("caja said", group), lambda: _read_sale_said(group), of=("group", group))


def _read_sale_said(group: str) -> dict:
	from kamra.channel_payments import _platform_took
	from kamra.reads import stay_doc

	rooms = {r.name: r for r in frappe.get_all("Reservation", filters={"group_booking": group, "ota_collect": PLATFORM},
	                                            fields=["name", "commission_amount"], order_by="name asc")}
	if not rooms or not frappe.db.exists(DOCTYPE, {"reservation": ("in", frappe.get_all(
			"Reservation", filters={"group_booking": group}, pluck="name")), "platform_said": 1}):
		return {}
	movements = _movements(frappe._dict(name=None, group_booking=group))
	worth = _worth(movements, ask=False, later=False)
	left = {m.name: (m.reservation, x) for m in movements if m.name in worth
	        and flt(x := _said(m, group, worth[m.name][0])) > CENT}
	sold = {n: flt(_platform_took(stay_doc(n))) for n in rooms}
	net = {n: x - flt(rooms[n].commission_amount) if flt(rooms[n].commission_amount) > CENT else x * NET_OF_FEE for n, x in sold.items()}
	out: dict = {}
	for own in (True, False):
		for name, (room, has) in left.items():
			for n in sorted(sold, key=lambda n: (-sold[n], n)):
				if (n == room) == own and (x := round(min(has, sold[n] - out.get(n, 0.0)), 2)) > CENT:
					out[n], has = round(out.get(n, 0.0) + x, 2), has - x
			left[name] = (room, has)
	whole = sum(out.values()) >= sum(net[n] for n in out) - ROUNDING
	return {n: sold[n] if whole or x >= net[n] - ROUNDING else x for n, x in out.items()}


def _read_sale_in(group: str) -> dict:
	from kamra.channel_payments import _platform_line
	from kamra.reads import stay_doc

	rooms = {r.name: r for r in frappe.get_all("Reservation", filters={"group_booking": group}, order_by="name asc", fields=[
		"name", "status", "ota_collect", "amount_after_tax", "tax_amount", "commission_amount"])}
	if not any(r.ota_collect == PLATFORM for r in rooms.values()):
		return {}
	movements = [m for m in _movements(frappe._dict(name=None, group_booking=group))
	             if m.payment_method != FROM_KAMRA and flt(m.amount) > CENT and not _card_money(m)]
	worth = _worth(movements, ask=False, later=False) if movements else {}
	movements = [m for m in movements if m.name in worth]
	if not movements:
		return {}
	position, bill = _group_bill(group)
	main = position.main_name if position else None
	posted = {n: sum(flt(p.amount) for p in apart_rows(n, bill if n == main else None) if p.mode == "OTA Prepaid")
	          for n, r in rooms.items() if r.ota_collect == PLATFORM}
	to_come = {n: max(0.0, flt(_platform_line(stay_doc(n)))) for n, x in posted.items()
	           if abs(x) <= CENT and rooms[n].status not in (STAY, GONE, *ENDED)}
	sold = {n: round(x + to_come.get(n, 0.0), 2) for n, x in posted.items()}
	everyone = {m.reservation for m in movements}
	if said := _sale_said(group):  # lo que ya se dijo no se busca en los demás (D-HR-231)
		sold = {n: max(0.0, round(x - said.get(n, 0.0), 2)) for n, x in sold.items()}
		to_come = {n: min(x, sold[n]) for n, x in to_come.items()}
	movements = [m for m in movements if _said(m, group, worth[m.name][0]) is None]
	out, left, own, tax, gone, untaxed, brings = {}, {}, {}, {}, {}, {}, {}
	for m in movements:
		amount, margin = worth[m.name]
		room, inside = m.reservation, _own_inside(m, group, amount, margin)
		if rooms[room].ota_collect == VIRTUAL_CARD:
			continue  # el dinero del huésped se le devuelve después de la tarjeta (D-HR-170)
		if room in sold and not _guests_own(m, amount, margin, sold[room]):
			mine = own[m.name] = sold.pop(room)
			if m.includes_paid == NO and flt(posted[room]) > CENT and inside < mine - CENT:
				continue  # con lo de la plataforma ya en la cuenta, recepción dijo que es todo dinero nuevo
			out[m.name] = to_come.get(room, 0.0)
			inside = round(inside + out[m.name], 2)
		pays = _guest_pays(rooms[room], bill if room == main else None)
		# de una que cobra el hotel, lo que cuesta ahora si bajó desde entonces (se le quitó el IVA)
		now, pays = pays, pays if not m.stay_due_set else flt(m.stay_due) if room in posted else min(flt(m.stay_due), pays)
		left[m.name], brings[room] = amount - inside - pays, amount - inside
		tax[m.name] = min(flt(rooms[room].tax_amount), pays)
		# y lo que dejó de costar a una que cobra el hotel es del huésped
		gone[m.name] = max(0.0, flt(m.stay_due) - now) if m.stay_due_set and room not in posted else 0.0
	# la venta de su propia habitación, apuntada neta de la comisión que dijo la plataforma y con algo más (900 por 850, no por 1.050): eso
	# de más paga lo que falta a las que cobra el hotel, y nada más. A la otra se le cobraban otra vez esos 50 (97F)
	net = {m.name: x for m in movements if own.get(m.name) and m.name in left and max(CENT, worth[m.name][0] * (worth[m.name][1] - 1)) < (
		x := left[m.name] + flt(rooms[m.reservation].commission_amount)) < -left[m.name]}
	if net:
		short = max(0.0, sum(_guest_pays(r, bill if n == main else None) - brings.get(n, 0.0) for n, r in rooms.items()
		                     if r.ota_collect not in (PLATFORM, VIRTUAL_CARD)))
		for name, more in net.items():
			short -= (pays := min(more, max(0.0, short)))
			out[name] = round(out.get(name, 0.0) + (left[name] - pays if pays > CENT else 0.0), 2)
	if not any(x > CENT for x in left.values()):
		return out
	others = {n: _guest_pays(r, bill if n == main else None) for n, r in rooms.items()
	          if r.ota_collect != VIRTUAL_CARD and n not in everyone}
	over: dict = {}
	theirs, taxes = sum(others.values()), sum(min(flt(rooms[n].tax_amount), x) for n, x in others.items())
	for m in movements:
		if m.name not in left or left[m.name] <= CENT:
			continue
		margin = worth[m.name][1]
		kept = min(theirs, max(0.0, left[m.name]))  # antes, lo de las que paga el huésped
		theirs, has = theirs - kept, left[m.name] - kept
		taken, since, late, plain, alone, owed = own.get(m.name, 0.0), None, False, False, False, ()
		fees = flt(rooms[m.reservation].commission_amount) if taken else 0.0
		for n in sorted(sold, key=lambda n: (-sold[n], n)):
			if sold[n] <= CENT or has <= CENT:
				continue
			if since is None and (has < sold[n] - ROUNDING or flt(rooms[n].commission_amount) > CENT):
				at = _collected_at(m)
				since = [sum(x) for x in zip((gone[m.name], 0.0), *(_owed_since(x, at) for x in others), strict=True)]
				owed = sum((_owed_apart(rooms[x]) for x in (m.reservation, *others)), ())
			if not late and has < sold[n] - ROUNDING:
				late = True
				has += min(kept, since[1])  # lo que se les cargó después no iba en el importe
				if gone[m.name] > CENT:  # de eso, el IVA de su documento, que también pudo faltar en el importe
					untaxed[m.name] = min(gone[m.name], max(0.0, _was_then(m.reservation, at)[1] - flt(rooms[m.reservation].tax_amount)))
				# neta y sin el IVA a la vez solo se lee de un importe que paga entera su habitación y ventas sin extras: con una seña
				# de antes, o extras de la otra, al que ya había pagado de más se le pedía ese IVA (95E)
				extras = sum(max(0.0, x - flt(rooms[r].tax_amount)) for r, x in others.items() if rooms[r].ota_collect == PLATFORM)
				alone = _paid_apart(m.reservation, bill if m.reservation == main else None, at)[0] <= CENT
				plain = extras - since[1] <= ROUNDING and alone
			fee = fees + flt(rooms[n].commission_amount)
			part = _sale_part(sold[n], has, margin, taken, (tax[m.name], min(kept, taxes), untaxed.get(m.name, 0.0)),
			                  since[0] if since else 0.0, rooms[m.reservation].ota_collect == PLATFORM, plain, fee, owed, alone)
			if part:
				x = sold.pop(n)
				has, taken, fees = has - x, taken + x, fee
				out[m.name] = round(out.get(m.name, 0.0) + part, 2)
		over[m.name] = max(0.0, has)
	# y la de su propia habitación, neta, con lo de las que cobra el hotel en el mismo importe: 1.900 por las dos (1.050 y 850)
	# pedía al huésped los 200 de comisión si se apuntaban en la de Airbnb, y nada en la del hotel (95A)
	if any(rooms[n].ota_collect != PLATFORM and rooms[n].status not in ENDED and x > CENT for n, x in others.items()):
		net = [m for m in movements if own.get(m.name) and left.get(m.name, 0.0) > CENT]
		every, margin = sum(own[m.name] for m in net), max((worth[m.name][1] for m in net), default=1.0)
		since = [_owed_since(n, max(map(_collected_at, net))) for n in others] if net else []
		lacks = theirs - sum(x[1] for x in since)
		fee = _own_fee(every, lacks, margin, sum(tax[m.name] for m in net), taxes,
		               known=sum(flt(rooms[m.reservation].commission_amount) for m in net),
		               owed=sum((_owed_apart(rooms[n]) for n in (*others, *(m.reservation for m in net))), ()),
		               dropped=sum(x[0] for x in since) - sum(over.get(m.name, 0.0) for m in net))
		for m in net if fee > CENT else ():
			out[m.name] = round(out.get(m.name, 0.0) - fee * own[m.name] / every, 2)
	return out


def _tax_past_the_fee(lacks: float, known: float, near: float, taxes: tuple) -> float | None:
	"""Si a unas ventas les falta (`lacks`) justo la comisión que dijo la plataforma (`known`), sola o con algo de lo que el huésped debía
	aquí (`taxes`: su IVA, una persona, un cargo; `_owed_apart`): eso, 0 si nada. None si no la dijo o no casa: entonces deciden los
	tramos (`NET_OF_FEE`)."""
	if known <= CENT:
		return None
	return next((x for x in _sums(taxes) if abs(lacks - known - x) <= near), None)


def _sums(taxes: tuple) -> list[float]:
	"""Ninguno, uno o varios de estos IVA, de menos a más."""
	sums = {0.0}
	for x in taxes:
		sums |= {round(y + x, 2) for y in sums}
	return sorted(sums)


def _owed_apart(r) -> tuple:
	"""De una habitación, lo que su huésped debe aquí además de lo que se vendió, cada cosa con su IVA: el IVA de su documento, la
	persona de más y los cargos. Cualquiera puede faltar en un importe (96A2)."""
	from kamra.channel_payments import _owed_here, _platform_total_sold
	from kamra.folio import extras_on_bill
	from kamra.reads import stay_doc

	res, tax = stay_doc(r.name), flt(r.tax_amount)
	if r.ota_collect == PLATFORM:
		tax = min(tax, here := flt(_owed_here(res)))
		return tax, round(here - tax, 2)
	total, sent = flt(r.amount_after_tax), _platform_total_sold(res) or 0.0
	more = 1 - sent / (total - tax) if 0 < sent < total - tax else 0.0
	return round(tax * (1 - more), 2), round(total * more, 2), flt(extras_on_bill(r.name))


def _own_fee(every: float, lacks: float, margin: float, *taxes: float, known: float = 0.0, owed: tuple = (),
             dropped: float = 0.0) -> float:
	"""De las ventas de sus propias habitaciones (`every`) que llevan unos movimientos, lo que la plataforma se quedó de comisión, si a
	las que cobra el hotel les faltan `lacks` y no es solo el IVA que se debía aquí (`taxes`): la regla de `_sale_part`, vista desde
	la de la plataforma. 0 si ni así llega: entonces es dinero que falta, y se pide. Si es justo la que dijo la plataforma (`known`),
	es ella: 2.110 por las dos, con un IVA de 105, pedía esos 200 (96A); también si además falta algo de `owed`, y sin contar lo que se
	pagó y ya no se debe (`dropped`), que es del huésped (96A2)."""
	if (tax := _tax_past_the_fee(lacks + dropped, known, 2 * CENT + every * (margin - 1), owed)) is not None:
		return round(lacks + dropped - tax, 2)
	if lacks <= sum(taxes) + ROUNDING + every * (margin - 1):
		return 0.0
	tax = _tax_that_lacks(every - lacks, every, margin, taxes)
	return 0.0 if tax is None else round(lacks - tax, 2)


def _tax_that_lacks(has: float, every: float, margin: float, taxes: tuple) -> float | None:
	"""Con `has` por unas ventas que valen `every`, el IVA que no se apuntó, el menor con el que llegan a lo que deja la comisión más
	cara (`NET_OF_FEE`): ninguno, uno de `taxes` o varios. None si ni con todos."""
	return next((x for x in _sums(taxes) if (has + x) * margin >= every * NET_OF_FEE), None)


def _sale_part(x: float, has: float, margin: float, taken: float, taxes: tuple, dropped: float, by_platform: bool,
               plain: bool, known: float = 0.0, owed: tuple = (), alone: bool = False) -> float:
	"""De la venta `x` de otra habitación, lo que lleva dentro un movimiento al que le quedan `has` y que ya lleva las ventas
	`taken`; 0 si no es ella. Se miran juntas: apuntadas netas de comisión en un solo movimiento (2.555 por 3.150), lo que falta de
	todas cae sobre la última, y sus 455 parecían dinero del huésped. Son ellas si llegan a lo que deja la comisión más cara
	(`NET_OF_FEE`), y la comisión no se le pide a nadie. Si lo que falta no pasa del IVA que se debía aquí (`taxes`), o
	solo con él llegan (`bare`; desde la del hotel, `_tax_that_lacks`, y solo si `plain`), es ese IVA, que no iba en el importe, y se pide: 2.100 por una del hotel de 1.155
	y una de Airbnb de 1.050 decía que sobraban 945, y faltan 105. Lo que se debía entonces y ya no (`dropped`: su IVA, una persona) no es de la venta: es del
	huésped. Desde una que cobra la plataforma basta, como siempre, con la mitad de la suya. Antes que nada, si falta justo la comisión
	que dijo la plataforma (`known`), es ella: 500 de seña, 1.400 y 105 decía que sobraban 745, y faltan 105 (96A). O ella
	y algo de lo que se debía aquí (`owed`): con una persona de más, 1.900 decía que sobraban 650, y faltan 200 (96A2). Y con esa
	comisión dicha y sin seña (`alone`), lo que se debía de una persona no cambia si es la venta: 1.850 decía que sobraban 600, y
	faltan 250 (97F)."""
	half, tax = by_platform and has * margin >= x / 2, taxes[0] + taxes[1]
	free, every = has - dropped, taken + x
	lacks, near = every - taken - free, ROUNDING + every * (margin - 1)
	if free > CENT and (short := _tax_past_the_fee(lacks, known, near - ROUNDING + 2 * CENT, owed)) is not None:
		return min(x, free + short)
	if has >= x - ROUNDING:
		return x
	net = (taken + free) * margin >= every * NET_OF_FEE
	bare = by_platform and (free + tax) * margin >= x / 2 and (taken + free + tax) * margin >= every * NET_OF_FEE
	if free <= CENT or (half and dropped > CENT) or not (net or bare or abs(lacks - tax) <= near):
		if free > CENT and plain and not by_platform and (short := _tax_that_lacks(taken + free, every, margin, taxes)):
			return min(x, free + short)  # neta y sin su IVA a la vez: 1.900 y 105 decía que sobraban 745, y faltan 105 (95A)
		if free > CENT and alone and known > CENT and not by_platform and _tax_that_lacks(taken + free, every, margin, owed):
			return max(0.0, x - known)
		return x if half else 0.0
	return min(x, free + (0.0 if net and lacks > tax + near else tax))


def _owed_since(room: str, at) -> tuple[float, float]:
	"""Desde ese momento, lo que el huésped de una habitación dejó de deber aquí y lo que se le cargó: lo que bajó o subió su total (el
	IVA de su documento, unas noches) y los extras anulados o puestos (una persona más)."""
	from kamra.folio import IN_BOOKING_TOTAL

	now, was = flt(frappe.db.get_value("Reservation", room, "amount_after_tax")), _was_then(room, at)[0]
	voids = frappe.db.sql(f"""SELECT v.name, fc.total FROM `tabFolio Charge` v JOIN `tabFolio Charge` fc ON fc.name = v.reversal_of
		AND fc.parent = v.parent JOIN `tabFolio` f ON f.name = fc.parent
		WHERE f.reservation = %s AND f.folio_type = 'Guest' AND fc.charge_type != 'Early Departure' AND NOT {IN_BOOKING_TOTAL}""", room)
	late = _later([name for name, _total in voids], at)
	guests = "f.reservation = %s AND f.folio_type = 'Guest'"
	return (round(max(0.0, was - now) + sum(flt(total) for name, total in voids if name in late), 2),
	        round(max(0.0, now - was) + _extras_then(guests, room, now_datetime()) - _extras_then(guests, room, at), 2))


def _was_then(room: str, at) -> tuple[float, float]:
	"""(el total de una reserva, el IVA que lleva) en ese momento, según el registro de sus cambios."""
	from kamra_uy.caja.api import _plain

	was = dict(zip(("amount_after_tax", "tax_amount"), map(flt, frappe.db.get_value("Reservation", room, ["amount_after_tax", "tax_amount"])),
	               strict=True))
	left = set(was)
	for data in frappe.get_all("Version", filters={"ref_doctype": "Reservation", "docname": room, "creation": (">", at)},
	                           order_by="creation asc", pluck="data"):
		for field, old, _new in json.loads(data or "{}").get("changed") or []:
			if field in left:
				was[field] = flt(_plain("amount", old))
				left.discard(field)
		if not left:
			break
	return was["amount_after_tax"], was["tax_amount"]


def _guest_pays(r, bill: str | None) -> float:
	"""De una habitación de un grupo, lo que el huésped debe aquí (con una plataforma que cobra, solo lo que no es de ella: su IVA,
	los extras) menos lo que pagó aparte: lo que el movimiento de otra puede pagar de ella."""
	from kamra.channel_payments import _owed_here
	from kamra.folio import extras_on_bill
	from kamra.reads import stay_doc

	if r.ota_collect == PLATFORM:
		cost = flt(_owed_here(stay_doc(r.name)))
	elif r.status in ENDED:
		cost = sum(map(flt, frappe.get_all("Folio", filters={"reservation": r.name, "folio_type": "Guest"}, pluck="grand_total")))
	else:
		cost = flt(r.amount_after_tax) + flt(extras_on_bill(r.name))
	return max(0.0, round(cost - sum(flt(p.amount) for p in apart_rows(r.name, bill)
	                                 if r.ota_collect != PLATFORM or p.mode != "OTA Prepaid"), 2))


def asks_includes(res, values: dict) -> dict | None:
	"""Lo que la hoja pregunta en una habitación de un grupo (HR-512): cuánto se cobró en Kamra antes de ponerle ese importe al
	movimiento y la respuesta que se propone (None sin importe o sin moneda); sin nada cobrado, 0 y «No». Con el importe que ya
	tenía, lo que vio quien contestó o, sin respuesta, hasta que se le puso; con otro, hasta ahora, y lo que ya incluía (`earlier`)
	si es menos: si se contestó «Sí»; si no, se ofrece igual lo que enseñó la hoja con el importe de antes, por si se contestó mal
	(HR-521). Si el importe nuevo no cuadra con nada, se propone lo que se contestó para el de antes; sin respuesta anterior, nada
	(None): lo dice recepción (D-HR-167, 96C)."""
	if not res.group_booking:
		return None
	saved = next((m for m in _movements(res) if m.reservation == res.name), None)
	movement = frappe._dict(values, name=saved.name if saved else "", property=res.property, reservation=res.name)
	same = saved and flt(saved.amount, 2) == flt(movement.amount, 2) and saved.currency == movement.currency
	at, shown = _amount_set(saved) if same else (now_datetime(), flt(saved.paid_before) if saved else 0.0)
	position, bill = _group_bill(res.group_booking)
	here = bill if res.name == position.main_name else None
	# dicho lo que pagó la plataforma, se pregunta solo por el dinero del huésped (D-HR-231)
	guests = (theirs := _said(movement, res.group_booking, flt(movement.amount))) is not None
	if guests and saved and not saved.platform_said and frappe.db.get_value("Reservation", res.name, "ota_collect") == PLATFORM:
		saved.includes_paid, saved.paid_before, shown = None, 0.0, 0.0  # aquello contaba también lo de la plataforma
	paid, sold, _late = _paid_apart(res.name, here, at, guests=guests)
	if guests:
		paid = _guests_before(res.name, here, at, flt(saved.paid_before) if same else 0.0) if flt(movement.amount) - theirs > CENT else 0.0
	elif same:
		paid = flt(saved.paid_before) or paid
	if paid <= CENT:
		return {"paid": 0.0, "includes": NO}  # no pregunta, y lo que entre con la hoja abierta no va dentro (HR-515b)
	inside = bool(saved) and not same and saved.includes_paid == YES
	earlier = 0.0 if inside else shown
	if guests:
		earlier = _guests_before(res.name, here, _collected_at(saved), flt(saved.paid_before)) if inside else earlier
	elif inside or (shown and not same and not _guests_own(
			saved, (_worth([saved], ask=False, later=False).get(saved.name) or (0.0,))[0], _rate_margin(saved), paid)):
		earlier += _own_inside(saved, res.group_booking, 0, 1)  # con lo que la plataforma puso después, que siempre va dentro
	if not earlier or earlier >= paid - CENT:
		earlier = None
	if flt(movement.amount) <= 0 or not movement.currency:
		return {"paid": paid, "includes": None, "earlier": earlier}
	worth = _worth([movement]).get(movement.name)  # sin cotización no se compara: no se sabe
	if worth and guests:
		worth = (worth[0] * (1 - theirs / flt(movement.amount)), _rate_margin(movement))
	seems = seems_included(res.name, *worth, position, bill, at, guests=guests) if worth else None
	if saved and not same and saved.includes_paid == NO and not flt(saved.paid_before) and _was_worth(saved, flt(movement.amount)):
		# el monto vuelve a uno que ya tuvo cuando en Kamra no se había cobrado nada: lo de Kamra es dinero de después. Con «Sí»,
		# los 100 que faltaban y se cobraron allí sobraban y nadie lo decía (78C)
		says = NO
	elif seems is None:
		# lo cobrado en Kamra después de que ese dinero pagara por otras es lo que faltaba, no parte de él: propuesto «Sí», se
		# volvía a pedir (77B). Sin respuesta anterior no se adivina: la seña se pedía dos veces (96C). Menos en
		# una que cobra la plataforma, con su venta ya en la cuenta: el importe es esa venta, entera o neta, como siempre (D-HR-153)
		collector = frappe.db.get_value("Reservation", res.name, "ota_collect")
		new = saved and saved.includes_paid == NO and _on_others(saved, res.group_booking)
		says = "earlier" if earlier and inside else (saved and saved.paid_before and saved.includes_paid) or (
			NO if new else YES if saved and saved.includes_paid == YES or sold and collector == PLATFORM else None)
	else:
		says = YES if seems else NO
	return {"paid": paid, "includes": says, "earlier": earlier}


def platform_came_meanwhile(movement) -> None:
	"""Lo que la plataforma apuntó (al llegar el huésped) con la hoja abierta, que no iba en la cifra que enseñó (`paid_before`):
	va dentro del importe, como si hubiera llegado después de guardarlo (`_included`), y así queda en la respuesta (HR-521).
	Salvo si la cifra es la que la hoja ofrece ahora como «de antes»: ya la lleva, y lo que coincide al céntimo con lo de la
	plataforma es otra cosa, cobrada después en el mostrador (HR-521b)."""
	res = frappe.db.get_value("Reservation", movement.reservation, ["name", "property", "group_booking"], as_dict=True)
	position, bill = _group_bill(res.group_booking)
	if not position or _said(movement, res.group_booking, flt(movement.amount)) is not None:
		return  # dicho lo que pagó la plataforma, la cifra es solo del huésped (D-HR-231)
	room, bill = movement.reservation, bill if movement.reservation == position.main_name else None
	if not _paid_apart(room, bill)[1]:
		return
	shown, folios = flt(movement.paid_before), frappe.get_all("Folio", filters={"reservation": room}, pluck="name")
	earlier = asks_includes(res, {}).get("earlier")  # sin importe: solo las cifras, sin comparar nada
	if earlier and movement.includes_paid == YES and abs(earlier - shown) <= CENT:
		return
	moments = frappe.get_all("Folio Ledger Entry", filters={"folio": ("in", [*folios, bill or ""])}, pluck="creation",
	                         order_by="creation desc")
	for at in (*moments, get_datetime("2000-01-01")):  # el último en que lo cobrado era lo que enseñó
		paid, _platform, later = _paid_apart(room, bill, at)
		if abs(paid - shown) <= CENT:
			if later:
				movement.paid_before = round(later + (shown if movement.includes_paid == YES else 0.0), 2)
				movement.includes_paid = YES
			return


def apart_rows(room: str, bill: str | None) -> list:
	"""Los cobros y devoluciones de Kamra que cuenta `_paid_apart`, uno a uno: la factura los dice con su forma de pago. En una
	lista («Por cobrar») se leen una vez, no una por cada cifra que los usa (76B)."""
	from kamra.reads import once

	return once(("caja apart", room, bill), lambda: _apart_rows(room, bill), of=("stay", room))


def _apart_rows(room: str, bill: str | None) -> list:
	from kamra.deposit import REFUND_REASON
	from kamra.folio import ADVANCE_FROM, ADVANCE_TO

	folios = frappe.get_all("Folio", filters={"reservation": room, "folio_type": "Guest"}, pluck="name")
	rows = frappe.get_all("Folio Payment", filters={
		"parenttype": "Folio", "parent": ("in", [*folios, *([bill] if bill else [])] or [""])},
		fields=["name", "payment_kind", "mode", "amount", "reference", "refund_of", "idempotency_key"],
		order_by="creation asc, idx asc")
	out = {p.name for p in rows if p.payment_kind == "Security Deposit" or is_caja_line(p.idempotency_key)}
	return [p for p in rows if not (
		p.name in out or p.refund_of in out or p.mode == "Company Credit"
		or (p.reference or "").startswith((REFUND_REASON, ADVANCE_FROM, ADVANCE_TO)))]


def _paid_apart(room: str, bill: str | None, until=None, guests: bool = False) -> tuple[float, bool, float]:
	"""(lo que se pagó en Kamra por una habitación fuera de Caja, menos lo devuelto; si algo es de la plataforma; 0): una seña,
	un enlace, el mostrador, lo que la plataforma puso o se quedó de comisión (`OTA Prepaid`) y lo que recepción le cobró a
	su tarjeta virtual. En su cuenta y, la
	principal, también en la del grupo (`bill`). Sin la fianza, ni lo que paga una empresa, ni lo que Kamra pasa de una
	cuenta a otra, ni lo devuelto de una línea de Caja: ese dinero ya se gastó. Con `until`, lo que se había pagado entonces,
	y lo tercero es lo que la plataforma puso después. Con `guests`, sin lo que puso la plataforma en una cuyo dinero cobra ella, y
	lo tercero, lo que el huésped pagó después (D-HR-231)."""
	rows = apart_rows(room, bill)
	if guests and frappe.db.get_value("Reservation", room, "ota_collect") == PLATFORM:
		rows = [p for p in rows if p.mode != "OTA Prepaid"]
	platform = {p.name for p in rows if p.mode == "OTA Prepaid" or (p.idempotency_key or "").startswith(VIRTUAL_CARD_KEY)}
	later = _later([p.name for p in rows], until) if until else set()

	def total(names) -> float:
		return round(sum(flt(p.amount) for p in rows if p.name in names), 2)

	then = {p.name for p in rows} - later
	return total(then), bool(platform & then), total(later if guests else platform & later)


def close_links_over(reservation: str | None) -> None:
	"""Un movimiento de Caja Mayor de esta reserva se guardó, cambió o se borró (HR-553d, D-HR-172): un enlace de pago abierto
	de su cuenta, o de las de su grupo, que ya pediría lo pagado en Caja se cierra, y la reserva lo dice, como al quitar un
	cargo (`kamra.payments.charge_voided` → `close_links_over`, con el tope de lo que queda tras la Caja). Solo encola, y
	solo si hay un enlace abierto."""
	if not reservation:
		return
	from kamra.payments import charge_voided

	group = frappe.db.get_value("Reservation", reservation, "group_booking")
	stays = frappe.get_all("Reservation", filters={"group_booking": group}, pluck="name") if group else [reservation]
	for folio in frappe.get_all("Folio", filters={"reservation": ("in", stays or [reservation]), "folio_type": "Guest",
	                                              "status": ("!=", "Closed")}, pluck="name"):
		charge_voided(folio)


def on_reservation_update(doc, method=None) -> None:
	"""Gancho de Reservation: al salir una habitación de un grupo (en el diálogo o sola), lo que queda de su movimiento paga
	la cuenta del grupo. Con la estancia ya acortada y sus noches cargadas; cerrar el diálogo sin salir no apunta nada. Y al
	pasar a Cancelada o No Show (la penalidad ya está en su cuenta), lo que haría guardar su movimiento entonces
	(`settle_ended`, HR-548). Un fallo aquí no frena el cambio: queda en el registro y lo recoge la siguiente del grupo o el
	próximo guardado del movimiento."""
	before = doc.get_doc_before_save()
	if not before or before.status == doc.status:
		return
	if doc.get("group_booking") and before.status == STAY and doc.status == GONE:
		_after_change(doc, pay_late, "kamra_uy: la cuenta del grupo sin saldar por Caja Mayor")
	elif doc.get("group_booking") and before.status == GONE and doc.status == STAY:  # la salida, deshecha: se vuelve a calcular
		_after_change(doc, _fees_back, "kamra_uy: el cargo de la que no vino, sin deshacer con la salida")
	elif before.status in ENDED and doc.status not in ENDED and doc.get("ota_collect") == PLATFORM and doc.get("group_booking"):
		from kamra.channel_payments import platform_pays_fee

		_after_change(doc, lambda d: platform_pays_fee(d.name, False), FEES_TITLE)  # viene otra vez: sin cargo que pagar
	elif doc.status in ENDED and before.status not in ENDED:
		_after_change(doc, _fees_first, FEES_TITLE)
		_after_change(doc, settle_ended, "kamra_uy: la penalidad sin saldar por Caja Mayor")
		_after_change(doc, tell_left_over, LEFT_TITLE)


def after_no_show(reservation: str) -> None:
	"""Gancho `kamra_after_no_show` (HR-548): el No Show de la auditoría o del cierre del día se escribe sin los ganchos de
	la reserva, con su penalidad ya cargada; aquí, lo mismo que `on_reservation_update` al pasar a No Show."""
	doc = frappe.get_doc("Reservation", reservation)
	_after_change(doc, _fees_first, FEES_TITLE)
	_after_change(doc, settle_ended, "kamra_uy: la penalidad sin saldar por Caja Mayor")
	_after_change(doc, tell_left_over, LEFT_TITLE)


def _fees_first(res) -> None:
	platform_fees(res.get("group_booking"))


FEES_TITLE = "kamra_uy: el cargo de una que cobra la plataforma, sin apuntar a la plataforma"
LEFT_TITLE = "kamra_uy: el sobrante de Caja Mayor del grupo sin decir"
LEFT_BELL = "{grupo}: ya no queda nadie del grupo por llegar ni alojado y en {caja} sobran {importe}: se pagó más de lo " \
            "que cuestan sus estadías. No se devuelven de forma automática."


def tell_left_over(res) -> None:
	"""La última habitación viva de un grupo pasa a Cancelada o No Show cuando alguna ya salió: lo que sobra en Caja Mayor
	del grupo lo dice la campana de recepción, una vez. La salida de las otras no lo dijo porque no era la última, y
	después ninguna salida se abre: el dinero se quedaba en Caja sin que nadie lo dijera (revisión 67F). Lo que queda a
	favor en las cuentas de Kamra, no: eso lo dice Kamra (`bell_if_group_left`)."""
	from frappe import _

	from kamra.notifications import record

	group = res.get("group_booking")
	if not group or res.status not in ENDED or not frappe.db.exists("Reservation", {"group_booking": group, "status": GONE}):
		return
	movements = _movements(res)
	said = _left_over(res, movements, ended=True) if movements else []
	if not said:
		return
	row, name = said[0], frappe.db.get_value("Group Booking", group, "group_name") or group
	record(res.property, "front-desk", lambda: _(LEFT_BELL).format(grupo=name[:60], caja=row["by"], importe=row["left"]),
	       doctype=DOCTYPE, name=movements[0].name, route="/caja-mayor", to_author=True)


def _after_change(doc, apply, title: str) -> None:
	"""`apply(doc)` en su punto de guardado: si falla, se deshace solo eso y queda en el registro."""
	if not _caja_settles(doc.property):
		return
	frappe.db.savepoint("caja_after_change")
	try:
		apply(doc)
	except LOST:
		raise  # la transacción ya no está: se repite el cambio entero
	except Exception:
		from kamra.privacy import guest_traceback

		frappe.db.rollback(save_point="caja_after_change")
		frappe.log_error(title=title, message=guest_traceback(doc))


def settle_ended(res) -> list[str]:
	"""Una Cancelada o No Show con movimiento propio: su penalidad (y, en un grupo, lo que su movimiento paga por los demás),
	como al guardar el movimiento ya cancelada (`api._settle_saved`). Lo apuntado no se repite: cada línea salda solo lo
	que queda pendiente."""
	if not frappe.db.exists(DOCTYPE, {"reservation": res.name}):
		from kamra.group_money import LIVE

		# la última de un grupo que termina: su cargo lo paga lo que quede de las que terminaron antes (74A); si queda alguna, su
		# salida (`_pay_fees`)
		if not res.get("group_booking") or frappe.db.exists("Reservation", {
				"group_booking": res.group_booking, "status": ("in", LIVE)}):
			return []
		return [line for m in _movements(res) if m.status in ENDED for line in settle(m.reservation)] + _pay_the_ended(res)
	lines = settle(res.name)
	if res.get("group_booking"):
		lines += pay_late(res) + _pay_the_ended(res)
	return lines


def _pay_fees(res, movements: list) -> None:
	"""La última salida de un grupo en el que cada una paga lo suyo: el cargo sin pagar de las canceladas o no presentadas, en su
	cuenta, con lo que sobra en Caja. Hasta aquí solo se calcula (`group_money.fees_alone`): apuntado antes, si después bajaba el
	dinero de quien pagó, el cargo seguía pagado con dinero que ya no estaba (revisión 74, 76B)."""
	from kamra.group_money import fees_alone

	if not fees_alone(res.get("group_booking")) or not _left_over(res, movements, fees=False):
		return
	# los movimientos antes que las cuentas, como la nota: si una los cambia entre medias, la salida se repite con lo que quedó (1020);
	# si no, pagaba el cargo con lo que esa nota acababa de devolver (revisión 76B)
	frappe.db.sql(f"SELECT name FROM `tab{DOCTYPE}` WHERE name IN %s ORDER BY name FOR UPDATE", (tuple(m.name for m in movements),))
	_lock_group(res.group_booking)  # y otra vez, ya bloqueado: otra pestaña puede haber cobrado el cargo entre medias
	fees, said = fees_alone(res.group_booking), _left_over(res, movements, fees=False)
	if not said:
		return
	left = [[m, x] for m, x in _in_each(res.group_booking, movements, said[0]["amount"])]
	for _room, folio, owed in fees:
		for part in left:
			pays = round(min(owed, part[1]), 2)
			if _settle_folio(folio, part[0], amount=pays):
				owed, part[1] = round(owed - pays, 2), round(part[1] - pays, 2)


def _paid_of_the_gone(group: str) -> dict:
	"""{habitación que ya salió: lo que el dinero de Caja Mayor del grupo paga de lo que debe}, la cifra de las pantallas
	(`kamra.channel_payments._outside_in_groups`, `late`): nada si al grupo no le sobra o si ya no queda nadie."""
	from kamra.channel_payments import _OUTSIDE_COUNTS, _outside_in_groups

	rooms = {r.name: r for r in frappe.get_all("Reservation", filters={"group_booking": group}, fields=[
		"name", "status", "ota_collect", "group_booking", "booked_check_out_date", "check_out_date"])}
	late: dict = {}
	if any(r.status == GONE for r in rooms.values()):
		_outside_in_groups({}, rooms, paid_outside_of(list(rooms), ask=True), _OUTSIDE_COUNTS, late=late)
	return late


def _pay_the_gone(res, movements: list) -> None:
	"""La última salida de un grupo: lo que deben las que ya salieron (un minibar cargado después), en su cuenta, con lo que le sobra
	al grupo en Caja y hasta donde alcance (`_paid_of_the_gone`). Hasta aquí solo se calcula; sin apuntarlo, al no quedar nadie su ficha volvía a pedirlo entero y nadie decía lo que sobraba (110B)."""
	from kamra.group_money import LIVE

	group = res.get("group_booking")
	if not group or frappe.db.exists("Reservation", {"group_booking": group, "name": ("!=", res.name), "status": ("in", LIVE)}) \
			or not _paid_of_the_gone(group):
		return
	# los movimientos antes que las cuentas y otra vez ya bloqueado, como `_pay_fees`
	frappe.db.sql(f"SELECT name FROM `tab{DOCTYPE}` WHERE name IN %s ORDER BY name FOR UPDATE", (tuple(m.name for m in movements),))
	_lock_group(group)
	late = _paid_of_the_gone(group)
	left = [[m, x] for m, x in _in_each(group, movements, float("inf"))] if late else []
	for room, owed in late.items():
		folios = frappe.get_all("Folio", filters={"reservation": room, "folio_type": "Guest", "balance": (">", CENT)},
		                        fields=["name", "balance"], order_by="creation asc, name asc")
		for folio in folios:
			for part in sorted(left, key=lambda x: x[0].reservation != room):  # el suyo primero
				amount = round(min(owed, part[1], flt(folio.balance)), 2)
				if _settle_folio(folio.name, part[0], amount=amount):
					owed, part[1], folio.balance = round(owed - amount, 2), round(part[1] - amount, 2), round(flt(folio.balance) - amount, 2)


def _in_each(group: str, movements: list, left: float) -> list[tuple]:
	"""[(movimiento, lo que de `left` queda en él)]: lo que sobra en Caja de un grupo, por dónde está; primero en los de las que se
	cancelaron o no vinieron."""
	mine, out = [m for m in movements if m.payment_method != FROM_KAMRA and not _card_money(m)], []
	worth = _worth(mine)
	for m in sorted(mine, key=lambda m: m.status not in ENDED):
		amount, margin = worth[m.name]
		part = round(min(left, amount - _included(m, group, amount, margin) - _posted(m) - _given(m, amount)), 2)
		if part > CENT:
			left = round(left - part, 2)
			out.append((m, part))
	return out


def _fees_back(res, movement=None, left: float | None = None) -> None:
	"""El cargo de otra que no vino y pagó este movimiento en la última salida (`_pay_fees`) o al terminar la última
	(`_pay_the_ended`), con lo que le queda ahora a ese movimiento (`left`): si le falta, por una nota o un monto corregido después,
	se vuelve a deber; y si se corrige otra vez y ya no le falta, lo vuelve a pagar, nunca más de lo que había pagado. Sin
	movimiento, todo: una salida deshecha, que lo vuelve a calcular (76B)."""
	from itertools import accumulate

	from kamra.group_money import LIVE

	if _group_bill(res.group_booking)[0].pays():
		return  # con principal o empresa, los cargos van por la cuenta del grupo
	_lock_group(res.group_booking)
	rooms = {r.name: r.status for r in frappe.get_all("Reservation", filters={"group_booking": res.group_booking}, fields=["name", "status"])}
	for m in [movement] if movement else _movements(res):
		others = frappe.get_all("Folio", filters={"folio_type": "Guest", "reservation": ("in", [
			"", *(n for n, status in rooms.items() if status in ENDED and n != m.reservation)])}, fields=["name", "balance"], order_by="name asc")
		for folio in others:
			lines = frappe.get_all("Folio Payment", filters={"parenttype": "Folio", "parent": folio.name, "idempotency_key": (
				"like", f"{KEY}{m.name}:%")}, pluck="amount", order_by="idx asc")
			paid = round(sum(map(flt, lines)), 2)
			if left is None or left < 0:
				change = -(paid if left is None else min(paid, -left))
			elif any(status in LIVE for status in rooms.values()):
				continue  # mientras quede alguna, solo se calcula
			else:
				change = min(left, max(accumulate(map(flt, lines), initial=0.0)) - paid, flt(folio.balance))
			change = round(change, 2)
			if abs(change) > CENT and _settle_folio(folio.name, m, amount=change, back=change < 0) and left is not None:
				left = round(left - change, 2)


def _pay_the_ended(res) -> list[str]:
	"""Cuando del grupo ya no queda nadie, los cargos sin pagar de las canceladas o no presentadas, con lo que queda en Caja del
	grupo: lo que sobra es lo que entró menos lo que el hotel se queda. Sin una principal que los pague, se decían 330 a
	devolver y la otra seguía debiendo los 330 de su cargo (74A). Si alguna ya salió, no: lo que le sobró es suyo y se le
	dice, y el cargo se pide aparte (67F)."""
	from kamra.checkout import settlement_position

	lines = []
	if frappe.db.exists("Reservation", {"group_booking": res.group_booking, "status": GONE}) or not left_when_ended(res):
		return lines
	for room in frappe.get_all("Reservation", filters={"group_booking": res.group_booking, "status": ("in", ENDED)}, fields=[
			"name", "status", "property", "group_booking", "check_out_date", "booked_check_out_date", "ota_collect"], order_by="creation asc, name asc"):
		card = card_due(room.name) if room.ota_collect == VIRTUAL_CARD else 0.0  # lo de la tarjeta de la plataforma, a ella
		for folio, owed in _owes(room, settlement_position(room.name)).items():
			owed = round(owed - card, 2)
			for x in left_when_ended(res):
				movement = next(m for m in _movements(res) if m.name == x["movement"])
				line = _settle_folio(folio, movement, amount=min(owed, x["amount"]))
				if line:
					lines.append(line)
					owed -= min(owed, x["amount"])
	return lines


def paid_outside(reservation: str) -> str:
	"""Gancho `kamra_paid_outside_bills` (HR-548): el importe del movimiento de Caja Mayor de la reserva, si es positivo,
	escrito en su moneda. Con él, una reserva que espera su pago no se cancela al vencer el plazo y una llegada cuenta como
	garantizada: antes de llegar Caja no apunta nada en el folio."""
	row = frappe.db.get_value(DOCTYPE, {"reservation": reservation, "amount": (">", 0)},
	                          ["property", "amount", "currency"], as_dict=True)
	return _money(row.property, flt(row.amount), row.currency) if row else ""


def guest_paid_of(names) -> dict:
	"""{reserva: lo que el huésped pagó en sus cuentas («Guest») y no se le devolvió}: todo cobro salvo las líneas de Caja
	Mayor (`is_caja_line`), la tarjeta virtual de la plataforma y lo que mandó la plataforma. Con la tarjeta cobrada en Caja
	(«Sí»), eso paga primero lo tecleado (los extras), lo único que el movimiento no salda (HR-553k)."""
	from kamra.channel_payments import _guest_payments_of, _is_platform_key, is_virtual_card_payment

	out = {}
	for name, pays in _guest_payments_of(list(names)).items():
		others = {p.name for p in pays if is_caja_line(p.idempotency_key) or is_virtual_card_payment(p)
		          or _is_platform_key(p.idempotency_key, name)}
		out[name] = round(sum(flt(p.amount) for p in pays if p.name not in others and p.refund_of not in others), 2)
	return out


def _waits_answer(res, movement) -> bool:
	"""Si el movimiento de una reserva con tarjeta virtual espera que recepción conteste si fue esa tarjeta (HR-559): hasta
	entonces no salda nada, como la salida no sale (`kamra.channel_payments.outside_asks`); contestado, lo salda la
	siguiente apertura de la salida, o `api._settle_saved` si ya no pasa por ella (HR-553h)."""
	return res.get("ota_collect") == VIRTUAL_CARD and pays_the_card(movement) is None


def pays_the_card(movement) -> bool | None:
	"""Si el movimiento de una reserva con tarjeta virtual es la tarjeta de la plataforma: el efectivo, la transferencia y
	el Saldo MP son dinero del huésped (False); «Tarjeta», «MO-TO MP» u «Otro» pueden ser la tarjeta cobrada en el POS (HR-507b), y lo
	dice recepción (`virtual_card`, HR-559; D-HR-169: Kamra pregunta, no adivina): «Sí», la tarjeta; «No», la del huésped;
	sin respuesta, None: hasta que se conteste, nada la marca y la tarjeta se sigue pidiendo (D-HR-170)."""
	if movement.payment_method in GUESTS_OWN:
		return False
	return {YES: True, NO: False}.get(movement.get("virtual_card"))


def guests_card(reservation: str, known: float = 0.0) -> bool:
	"""Gancho `kamra_guest_card_outside` (D-HR-203): si el huésped pagó su reserva en Caja Mayor con otra tarjeta SUYA y no se
	le devolvió entero. Es una tarjeta (`rules.is_card`), salvo la virtual de la plataforma: en una reserva con tarjeta virtual, solo si
	recepción contestó «No»; en las demás, si no contestó «Sí». Apuntar en Caja, para facturarlo, lo que ya se cobró en Kamra
	no es otro cobro: si cabe en `known` (lo cobrado en Kamra con tarjetas de número conocido) o es todo de lo cobrado antes
	(`includes_paid` «Sí»), su tarjeta ya la dice la cuenta. Con «No» es dinero aparte, y sin respuesta también el que cabe en lo
	que la reserva debía al ponerle el monto (`stay_due`: un extra, el IVA, el resto), salvo que sea justo lo ya cobrado."""
	virtual = frappe.db.get_value("Reservation", reservation, "ota_collect") == VIRTUAL_CARD
	for m in frappe.get_all(DOCTYPE, filters={"reservation": reservation, "amount": (">", 0)},
	                        fields=["name", "property", "amount", "currency", "payment_method", "virtual_card", "given_back",
	                                "includes_paid", "paid_before", "stay_due", "stay_due_set", "movement_date",
	                                "collection_date"]):
		if not is_card(m.payment_method) or (pays_the_card(m) is not False if virtual else m.virtual_card == YES) \
				or flt(m.given_back) >= flt(m.amount) - CENT:
			continue
		before = 0.0 if m.includes_paid == NO else max(known, flt(m.paid_before) if m.includes_paid == YES else 0.0)
		if before > CENT:
			worth, margin = _worth([m], ask=False, later=False).get(m.name) or (None, 1.0)
			owed = flt(m.stay_due) if m.stay_due_set and m.includes_paid != YES else 0.0

			def is_(x: float) -> bool:
				return x / margin - ROUNDING <= worth <= x * margin + ROUNDING

			if worth is not None and worth <= before * margin + CENT and not (
					owed > CENT and (is_(owed) or (worth <= owed and not is_(before)))):
				continue
		return True
	return False


def _card_money(movement) -> bool:
	"""Si el movimiento ES la tarjeta virtual de la plataforma de su reserva («Sí»): ese dinero es de la plataforma y paga
	solo esa reserva, y la tarjeta ENTERA de otra del grupo que se cobró con ella (`_cards_in`, 95A). Lo que traiga de más que lo que saldó en ella vuelve a la tarjeta (`_card_left`): nunca paga otra
	habitación del grupo ni va a su bolsa. Pagaba la cuenta de otra y la tarjeta se quedaba sin lo suyo; y si el huésped
	había pagado aparte lo suyo, esa parte pagaba a la otra y luego se le devolvía: el mismo dinero dos veces (revisión 67C)."""
	return pays_the_card(movement) is True \
		and frappe.db.get_value("Reservation", movement.reservation, "ota_collect") == VIRTUAL_CARD


def _card_spent(movement, card: bool = False) -> float:
	"""Lo que el movimiento que ES la tarjeta («Sí») saldó en las cuentas, y lo de eso que ya se devolvió (en contra): todo
	salió de lo que trajo. Con `card`, de lo saldado solo lo cobrado a la tarjeta (sus líneas con la marca, `CARD_KEY`): lo
	demás que salda de la estancia, el IVA del residente de lo que vendió la plataforma, lo lleva dentro el cobro de la
	tarjeta (D-HR-181, pregunta 4) y no sale de su dinero (`_card_left`)."""
	rows = frappe.db.sql("""SELECT p.name, p.amount, p.idempotency_key, p.refund_of FROM `tabFolio Payment` p
	                        WHERE p.parenttype = 'Folio' AND (p.idempotency_key LIKE %s OR p.idempotency_key LIKE %s)""",
	                     (f"{KEY}{movement.name}:%", f"{CARD_KEY}{movement.name}:%"), as_dict=True)
	undone = {p.refund_of for p in rows if p.refund_of}  # un «Sí» por error, deshecho (`_card_undone`): ni salió ni volvió
	rows = [p for p in rows if not p.refund_of and p.name not in undone]
	lines = {p.name for p in rows}
	back = frappe.get_all("Folio Payment", filters={"parenttype": "Folio", "refund_of": ("in", list(lines))},
	                      pluck="amount") if lines else []
	return round(sum(abs(flt(p.amount)) for p in rows if not card or (p.idempotency_key or "").startswith(CARD_KEY))
	             + sum(abs(flt(a)) for a in back), 2)


def paid_outside_of(names: list, ask: bool = False) -> dict:
	"""Gancho `kamra_paid_outside_bills_of` (HR-553, D-HR-172): de una vez, para «Hoy» y la ficha, lo que dicen los
	movimientos de Caja Mayor de estas reservas (el contrato, en `kamra/hooks.py`). Suelta, salda todo lo pendiente sin
	mirar el importe (`whole`, D-HR-153), hasta lo que debía la reserva cuando se le puso el monto, menos lo ya saldado
	(`upto`, si se sabe: lo que la cuenta suba después se pide), y lo que su dinero aún cubre (`keeps`, `_keeps`: lo que
	sobra en Caja es `keeps` menos lo que se debe, dicho si pasa de `keeps_slack`, como la salida, `_loose_over`; 68J); en un grupo, su importe en la moneda de la Property sin lo que ya saldó ni lo
	cobrado en Kamra que incluye (`_included`), con lo que no se pide (`slack`, como `_left_over`); y con tarjeta virtual,
	si fue la tarjeta (`card`) y, si no, lo que le queda por saldar (lo que vuelve al huésped tras cobrarla); si fue ella,
	lo que el huésped ya pagó en sus cuentas (`guest_paid`: paga primero lo tecleado, HR-553k) y `lines`, el principio de las
	claves de sus líneas en las cuentas: lo que se le devuelve al huésped nunca sale de ellas (68N); y, con su importe en la
	moneda de la Property, lo que trajo menos lo que saldó cobrado a la tarjeta y lo devuelto de sus líneas (`card_unspent`,
	`_card_spent`) y lo que no se dice (`card_slack`): menos lo que la tarjeta aún paga, lo que vuelve a ella, la cifra de la
	salida (`_card_left`), que la ficha dice también con la salida abierta y de una suelta (68N-5). De todos, su importe
	como se escribió (`written`), en la moneda de la Property (`written_amount`, con la cotización guardada) y lo que ya saldó
	en las cuentas o de Kamra (`settled`): la ficha dice el importe y, aparte, lo que salda además de él (68N). La cotización
	solo para esos y una vez por movimiento (`_worth`), y la ya guardada: nunca la red, salvo `ask` (la salida, que ya la
	pide); sin ella, `amount` None, que no cuenta. Lo ya saldado, en una consulta; lo de otras cuentas del grupo, aparte
	(`elsewhere`): `amount` no lo resta, y las pantallas no lo cuentan otra vez para las demás (70B: una que pagó 150 y ya
	salió los tenía en la cuenta del grupo; la última decía 100 y su salida cobraba 250). `by`, dónde se apuntó («Caja Mayor
	CM-00177»), lo dicen la ficha y «Hoy» (HR-553c). De un «Sí» cobrado en otra moneda que la del hotel, esa y cuánto de
	ella es uno de la Property (`card_currency`, `card_symbol`, `card_per`: la ficha dice lo que vuelve a la tarjeta en ella,
	como la salida, `_card_paid_in`; revisión 68d)."""
	from kamra_uy.notifications.formato import PREFIJO

	rows = frappe.get_all(DOCTYPE, filters={"reservation": ("in", list(names) or [""]), "amount": (">", 0)}, fields=[
		"name", "property", "reservation", "amount", "currency", "payment_method", "virtual_card", "movement_date",
		"collection_date", "includes_paid", "paid_before", "platform_said", "platform_part", "given_back", "invoice_amount",
		"invoice_credited", "invoice_currency", "invoice_apart", "invoice_cfe", "stay_due", "stay_due_set"])
	with_another = _paid_with_another(set(names) - {m.reservation for m in rows}, ask)
	if not rows:
		return with_another
	stays = {r.name: r for r in frappe.get_all("Reservation", filters={"name": ("in", [m.reservation for m in rows])},
	                                          fields=["name", "status", "ota_collect", "group_booking", "cancelled_on", "check_in_date",
	                                                  "amount_after_tax"])}
	need = [m for m in rows if stays[m.reservation].group_booking or (
		stays[m.reservation].ota_collect == VIRTUAL_CARD and pays_the_card(m) is not True)]
	# suelta sin tarjeta, con lo que debía al poner el monto: salda eso y no más (`upto`, 68J; `_loose_left`)
	loose = [m for m in rows if m.stay_due_set and not stays[m.reservation].group_booking
	         and stays[m.reservation].ota_collect != VIRTUAL_CARD]
	# de una suelta que se canceló o no vino, lo que entró menos lo que el hotel se queda y lo ya devuelto (74A)
	ended = [m for m in rows if not stays[m.reservation].group_booking and stays[m.reservation].status in ENDED
	         and stays[m.reservation].ota_collect != VIRTUAL_CARD and m.payment_method != FROM_KAMRA]
	# con la tarjeta cobrada en Caja («Sí»)
	yes = [m for m in rows if stays[m.reservation].ota_collect == VIRTUAL_CARD and pays_the_card(m) is True]
	# «Hoy» y la ficha: solo lo guardado
	worth = _worth([m for m in need + loose + [m for m in ended if m not in loose] if m.payment_method != FROM_KAMRA], ask=ask)
	# su importe en la moneda de la Property, para lo que salda además de él (`written_amount`, 68N): solo lo guardado y
	# sin pedir nada, ni al fondo: solo se enseña
	shown = {**_worth([m for m in rows if m.name not in worth], ask=False, later=False), **worth}
	posted: dict = {}
	# de un «Sí», lo que saldó cobrado a la tarjeta y lo devuelto de sus líneas: lo que la salida resta de lo que trajo para
	# decir lo que vuelve a la tarjeta (`_card_spent`, `_card_left`); la ficha dice esa cifra (`card_unspent`, 68N-5)
	carded: dict = {}
	undone: set = set()
	# de uno de un grupo, lo que saldó en cuentas de otras habitaciones y en la del grupo, que cuelga de la principal
	elsewhere: dict = {}
	on_others: set = set()  # los que saldaron también cuentas de otras (`_on_others`)
	at_home: dict = {}  # y lo que saldó en las propias de su habitación (`upto`, `_own_left`)
	lines: dict = {}
	if need or loose or yes or ended:
		own = {m.reservation for m in need + loose + yes + ended}
		groups = {stays[n].group_booking for n in own if stays[n].group_booking}
		room_of = {m.name: m.reservation for m in rows}
		for line, key, amount, account, kind, undoes in frappe.db.sql(
				"""SELECT p.name, p.idempotency_key, p.amount, f.reservation, f.folio_type, p.refund_of FROM `tabFolio Payment` p
				   JOIN `tabFolio` f ON f.name = p.parent
				   WHERE p.parenttype = 'Folio' AND (f.reservation IN %s OR f.reservation IN (
				         SELECT r.name FROM `tabReservation` r WHERE r.group_booking IN %s))
				     AND (p.idempotency_key LIKE %s OR p.idempotency_key LIKE %s)""",
				(tuple(own), tuple(groups) or ("",), f"{KEY}%", f"{CARD_KEY}%")):
			name = key.removeprefix(CARD_KEY).removeprefix(KEY).split(":")[0]
			if kind != "Group":
				at_home[name, account] = at_home.get((name, account), 0.0) + flt(amount)
			if kind == "Group" or room_of.get(name, account) != account:
				on_others.add(name)
			if account not in own:
				elsewhere[name] = elsewhere.get(name, 0.0) + flt(amount)
				continue
			posted[name] = posted.get(name, 0.0) + flt(amount)
			if undoes:
				undone.add(undoes)  # un «Sí» por error, deshecho (`_card_undone`): ni salió ni volvió
				continue
			lines[line] = name
			if key.startswith(CARD_KEY):
				carded[line] = abs(flt(amount))
	lines = {line: name for line, name in lines.items() if line not in undone}
	of_line, carded = carded, {}
	for line, name in lines.items():
		carded[name] = carded.get(name, 0.0) + of_line.get(line, 0.0)
	said = {m.name for m in yes}  # una vez, no por cada línea: en «Hoy», líneas × «Sí» (revisión 68d)
	yes_lines = [line for line, name in lines.items() if name in said]
	for line, amount in frappe.get_all("Folio Payment", filters={"parenttype": "Folio", "refund_of": ("in", yes_lines)},
	                                   fields=["refund_of", "amount"], as_list=True) if yes_lines else ():
		carded[lines[line]] = carded.get(lines[line], 0.0) + abs(flt(amount))
	# lo que el huésped ya pagó de lo suyo: paga lo tecleado (HR-553k, `_settle_own`)
	cards = [m.reservation for m in yes]
	theirs = guest_paid_of(cards) if cards else {}
	out, over, alone = {}, {}, {}
	for m in rows:
		stay = stays[m.reservation]
		got = {"whole": not stay.group_booking, "amount": None, "slack": 0.0, "by": f"{_book()} {m.name}",
		       "card": pays_the_card(m) if stay.ota_collect == VIRTUAL_CARD else None,
		       **({"guest_paid": theirs[m.reservation], "lines": f"{KEY}{m.name}:"} if m.reservation in theirs else {}),
		       # su importe, como se escribió y en la moneda de la Property (None sin la cotización guardada), y lo que ya
		       # saldó en las cuentas: la línea de la ficha dice el importe y, aparte, lo que salda además de él (68N)
		       "written": _money(m.property, flt(m.amount), m.currency),
		       "written_amount": shown[m.name][0] if m.name in shown else None, "settled": round(posted.get(m.name, 0.0), 2),
		       **({"written_slack": round(ROUNDING + shown[m.name][0] * (shown[m.name][1] - 1), 2)}
		          if m.name in shown and shown[m.name][1] != 1.0 else {})}
		if m in yes and m.payment_method != FROM_KAMRA and m.name in shown:
			# lo que trajo menos lo que saldó cobrado a la tarjeta (y lo devuelto): con lo que aún paga la tarjeta, lo que
			# vuelve a ella, como lo dice la salida (`_card_left`), también con ella ya abierta y suelta (68N-5)
			money, margin = shown[m.name]
			# terminada, menos lo que ya se devolvió a la tarjeta, que se apunta con el mismo botón (`given_back`, 74A)
			# y menos la de otra de su grupo que va en ese importe (`_cards_in`), que aquí ni sobra ni vuelve
			others = sum(card_due(n) + _posted_to_card(x, n) * (n not in stays) for n, x in _cards_said(stay.group_booking).items() if x.name == m.name)
			got["card_unspent"] = round(money - carded.get(m.name, 0.0) - _given(m, money) - others, 2)
			if got["card_unspent"] > card_due(m.reservation) + CENT:  # algo vuelve: menos el IVA que va dentro del cobro
				got["card_unspent"] = round(got["card_unspent"] - _tax_inside(m, money), 2)
			got["movement"] = m.name
			got["card_slack"] = round(ROUNDING + money * (margin - 1), 2)
			got.update(_card_paid_in(m.property, [m], money))  # y en la moneda en que se cobró, como la salida (revisión 68d)
		if live_invoice(m) and (billed := _invoiced(m, shown.get(m.name))):
			got["invoiced"] = billed
		if m in loose:
			got["upto"] = max(0.0, round(flt(m.stay_due) - posted.get(m.name, 0.0) - _given_of_stay(m), 2))
			if m.payment_method != FROM_KAMRA and m.name in worth and m not in ended:  # sin la cotización guardada, la ficha no lo dice
				money, margin = worth[m.name]
				got["keeps"] = _keeps(m, money, posted.get(m.name, 0.0))
				got["keeps_slack"] = round(ROUNDING + money * (margin - 1), 2)
		if m in ended:
			got.setdefault("upto", 0.0)
			if m.name in worth:
				got["keeps"] = _ended_keeps(m, stay, worth[m.name][0], posted.get(m.name, 0.0))
				got["keeps_slack"] = round(ROUNDING + worth[m.name][0] * (worth[m.name][1] - 1), 2)
				got.update(movement=m.name, currency=m.currency, symbol=PREFIJO.get(m.currency, f"{m.currency} ").strip(),
				           per=flt(m.amount) / worth[m.name][0] if worth[m.name][0] else 1.0)
		elif m.stay_due_set and stay.group_booking and stay.ota_collect != VIRTUAL_CARD:  # y en un grupo, de lo suyo (`_own_left`)
			got["upto"] = max(0.0, round(flt(m.stay_due) - at_home.get((m.name, m.reservation), 0.0) - _given(m), 2))
		if m in need:
			amount, margin = (0.0, 1.0) if m.payment_method == FROM_KAMRA else worth.get(m.name, (None, 1.0))
			if got["card"] is None and stay.ota_collect == VIRTUAL_CARD:
				# se pregunta en la ficha, como un cobro con tarjeta sin la marca (HR-559, `kamra.channel_payments.card_asks`);
				# también sin la cotización guardada: la pregunta no necesita la cifra, y sin ella la salida no frenaba y se lo
				# pedía todo al huésped (HR-553i). Entonces, `amount` None y `text`, el importe en la moneda del movimiento
				got["ask"] = {"payment": m.name, "movement": m.name, "folio": "",
				              "amount": round(amount, 2) if amount is not None else None,
				              **({} if amount is not None else {"text": _money(m.property, flt(m.amount), m.currency)}),
				              "date": str(getdate(m.movement_date)) if m.movement_date else None, "mode": m.payment_method}
			if amount is not None:
				whole = amount  # el escrito: con él, no con lo que queda, compara la salida lo que incluye y mide el cambio (70F)
				if got["card"] is False:
					# lo ya devuelto al huésped (HR-553b), en la moneda de la Property, como el resto; `given`, en la del
					# movimiento: con lo que se leyó, lo que apunta «Ya se le devolvió» (`api.given_back`)
					got["given"] = given_back(m)
					given = got["given"] * amount / flt(m.amount) if flt(m.amount) else 0.0
					amount -= given
					got["paid"] = round(max(0.0, amount), 2)  # lo que pagó y no se le devolvió: carta y ventana
					got.update(movement=m.name, currency=m.currency,
					           symbol=PREFIJO.get(m.currency, f"{m.currency} ").strip(),
					           per=flt(m.amount) / (amount + given) if amount + given else 1.0)
				amount -= posted.get(m.name, 0.0)
				# el cobro de la tarjeta virtual («Sí») es dinero de la plataforma: nunca incluye lo que el huésped pagó en
				# Kamra, que es suyo (D-HR-170). Contado como incluido, en un grupo la línea de la ficha decía que salda
				# además 40 (u 84, con la limpieza) cuando eran 20, el IVA del residente (68N-3)
				if stay.group_booking and got["card"] is not True:
					included = _included(m, stay.group_booking, whole, margin)
					amount -= included
					got["settled"] = round(got["settled"] + (included if _said(m, stay.group_booking, whole) is not None
					                                         else _own_inside(m, stay.group_booking, whole, margin)), 2)  # lo de Kamra que incluye: su importe ya lo saldó
					if got["card"] is None:  # lo ya devuelto no paga lo de las demás, como en la salida (el de «No», arriba)
						amount -= min(_given(m, whole), max(0.0, whole - included))
				if stay.group_booking and got["card"] is not True:
					# lo que queda de él en Caja, en contra si saldó más de lo que trajo, y el margen de su cambio: con ello la ficha y
					# «Hoy» dicen lo que sobra al grupo como lo dirá la última salida (`_left_over`; 74A)
					got["left_there"], got["record"] = round(amount - elsewhere.get(m.name, 0.0), 2), m.name
					got["margin"] = round(whole * (margin - 1), 2)
					if m.payment_method != FROM_KAMRA and (m.name in on_others or m.stay_due_set
					                                       and at_home.get((m.name, m.reservation), 0.0) > flt(m.stay_due) + CENT):
						if stay.group_booking not in alone:
							alone[stay.group_booking] = _each_its_own(stay.group_booking)
						if alone[stay.group_booking] or m.name not in on_others and _own_by_answer(m, stay.group_booking):  # lo que pagó por otras: si su monto baja, alguien lo pide (`_short_for_others`, 77B)
							got["on_others"] = True
							got["given_there"] = min(_given(m, whole), max(0.0, whole - included))
					# lo que de eso ya está en la cuenta de quien lo pide, su salida abierta: no es «pagado» en negativo (78C)
					if asked := {room: round(-x, 2) for (name, room), x in at_home.items() if name == m.name and x < -CENT}:
						got["asked_at"] = asked
				if elsewhere.get(m.name):
					got["elsewhere"] = round(elsewhere[m.name], 2)
				# el margen del cambio, del importe entero como la salida (`_settle_rest`, `_left_over`), menos lo que ya se usó de él
				got.update(amount=round(amount, 2), slack=ROUNDING + max(0.0, whole * (margin - 1) + min(0.0, amount))
				           if stay.group_booking else 0.0)
		if stay.group_booking and stay.status in (GONE, *ENDED) and stay.group_booking not in over:  # una vez por grupo (74A)
			over[stay.group_booking] = left_when_ended(stay)
		out[m.reservation] = got  # uno por reserva: `reservation` es único en el movimiento
	for m in rows:  # en el movimiento que lo tiene, y en qué habitación se dice (`on`), aunque sea la de otra
		if said := [x for x in over.get(stays[m.reservation].group_booking) or () if x["movement"] == m.name]:
			out[m.reservation]["ended"] = said[0]
	return {**with_another, **out}


def _cards_said(group: str | None) -> dict:
	"""`_cards_in`, para las pantallas: una vez por lista."""
	from kamra.reads import once

	return once(("caja cards", group), lambda: _cards_in(group), of=("group", group)) if group else {}


def _paid_with_another(names: set, ask: bool = False) -> dict:
	"""De `paid_outside_of`, las que no tienen movimiento y cuya tarjeta virtual se cobró con la de otra de su grupo (`_cards_in`):
	lo que diría el suyo, un «Sí» por su tarjeta."""
	rooms = frappe.db.sql("""SELECT r.name, r.group_booking FROM `tabReservation` r WHERE r.name IN %s AND r.ota_collect = %s
		AND EXISTS (SELECT 1 FROM `tabUY Cash Movement` m JOIN `tabReservation` x ON x.name = m.reservation
		            WHERE x.group_booking = r.group_booking AND m.virtual_card = %s AND m.amount > 0)""",
		(tuple(names) or ("",), VIRTUAL_CARD, YES), as_dict=True)
	out = {}
	for r in rooms:
		m = _cards_said(r.group_booking).get(r.name)
		worth = _worth([m], ask=ask, later=False).get(m.name) if m else None
		if not worth:
			continue
		amount, margin = worth
		posted = sum(map(flt, frappe.db.sql_list("""SELECT p.amount FROM `tabFolio Payment` p JOIN `tabFolio` f ON f.name = p.parent
			WHERE p.parenttype = 'Folio' AND f.reservation = %s AND (p.idempotency_key LIKE %s OR p.idempotency_key LIKE %s)""",
			(r.name, f"{KEY}{m.name}:%", f"{CARD_KEY}{m.name}:%"))))
		charged = _posted_to_card(m, r.name)
		card = round(card_due(r.name) + charged, 2)
		slack = round(ROUNDING + card * (margin - 1), 2)
		out[r.name] = {"whole": False, "amount": round(card - posted, 2), "slack": slack, "by": f"{_book()} {m.name}", "card": True,
		               "guest_paid": guest_paid_of([r.name])[r.name], "lines": f"{KEY}{m.name}:",
		               "written": _money(m.property, flt(m.amount) * card / amount, m.currency), "written_amount": card,
		               "settled": round(posted, 2), **({"written_slack": slack} if margin != 1.0 else {}),
		               "card_unspent": round(card - charged, 2), "movement": m.name, "card_slack": slack,
		               **_card_paid_in(m.property, [m], amount)}
	return out


def _ended_at(stay):
	"""Cuándo dejó de venir una reserva: al cancelarla o, no presentada, cuando la marcó recepción; si la marcó el cierre del día,
	al acabar el día en que llegaba. Con esto siempre, marcada después de la última salida nadie decía lo que sobraba: parecía
	que esa salida ya lo había dicho (74B)."""
	if stay.status == "Cancelled" and stay.cancelled_on:
		return get_datetime(stay.cancelled_on)
	marked = stay.status == "No Show" and frappe.db.get_value("Agent Action Log", {
		"action_type": "no_show", "reference_doctype": "Reservation", "reference_name": stay.name}, "executed_at",
		order_by="executed_at desc")
	return get_datetime(marked) if marked else get_datetime(add_days(getdate(stay.check_in_date), 1))


def _ended_keeps(movement, stay, worth: float, posted: float) -> float:
	"""De una suelta cancelada o no presentada, lo que queda en Caja: lo que entró, menos lo que ya saldó (lo que el hotel se
	queda) y lo ya devuelto (74A). Sin lo cobrado antes en Kamra que su importe lleva dentro, que Kamra devuelve de la cuenta:
	lo que pasa de lo que la reserva debía al ponerle el monto (`stay_due`), hasta eso."""
	inside = 0.0
	if not movement.stay_due_set or worth > flt(movement.stay_due) + CENT:  # si no pasa, nada va dentro: sin preguntarlo
		before = _paid_apart(movement.reservation, None, _collected_at(movement))[0]
		due = flt(movement.stay_due) if movement.stay_due_set else flt(stay.amount_after_tax) - before
		inside = min(max(0.0, before), max(0.0, worth - due))
	return max(0.0, round(worth - inside - posted - _given(movement, worth), 2))


def _invoiced(m, worth: tuple | None) -> dict | None:
	"""De un movimiento con factura viva, por cuánto es, menos sus notas de crédito: en la moneda de la Property (`amount`, con
	`slack`, lo que pone el cambio) y como la dice la factura (`text`). El recuadro del precio avisa con ella si el precio baja
	de ahí (`kamra.api._invoiced_beyond`, 73C). None sin la cotización guardada."""
	live, currency = flt(m.invoice_amount) - flt(m.invoice_credited), m.invoice_currency or m.currency
	out = {"amount": round(live, 2), "slack": 0.0, "text": _money(m.property, live, currency)}
	if currency != frappe.get_cached_value("Property", m.property, "currency"):
		if not worth or currency != m.currency or not flt(m.amount):
			return None
		out["amount"] = round(live * worth[0] / flt(m.amount), 2)
		out["slack"] = round(ROUNDING + out["amount"] * (_rate_margin(m) - 1), 2)  # la factura es de todo el importe
	return out if live > CENT else None


def _card_paid_in(property: str, movements: list, total: float) -> dict:
	"""Del «Sí» de una reserva, la moneda en que la salida dice lo que vuelve a la tarjeta (`_money_there`): la del cobro,
	si no es la del hotel, con `card_per`, cuánto de ella es uno de la Property (lo que trajo, en las dos); si no, nada, y
	la ficha lo dice en la del hotel. La ficha lo decía siempre en la del
	hotel: un «Sí» en pesos de un hotel en dólares, la salida en pesos y la ficha en dólares (revisión 68d)."""
	from kamra_uy.notifications.formato import PREFIJO

	paid_in = {m.currency for m in movements}
	if len(paid_in) != 1 or not total or paid_in == {frappe.get_cached_value("Property", property, "currency")}:
		return {}
	currency = paid_in.pop()
	return {"card_currency": currency, "card_symbol": PREFIJO.get(currency, f"{currency} ").strip(),
	        "card_per": sum(flt(m.amount) for m in movements) / total}


def given_back(movement) -> float:
	"""Lo ya devuelto al huésped de un movimiento, en su moneda: lo que alguien dijo, nunca lo que se deduce de un importe. Lo
	apuntan «Ya se le devolvió» (`api.given_back`) y la respuesta de cada nota de crédito (`note_question`), siempre además de lo
	que ya había. Lo leen la salida, todas las pantallas y la factura siguiente (D-HR-199)."""
	return round(max(0.0, min(flt(movement.amount), flt(movement.get("given_back")))), 2)


def lowered_by_hand(movement, reservation: str | None, currency: str | None, amount: float) -> None:
	"""Al bajarle el monto a un movimiento (`reservation`, `currency` y `amount`, los de antes): lo devuelto que ese monto ya no
	lleva dentro deja de restarse aparte; si no, bajarlo tras la nota lo quitaba dos veces y la salida lo volvía a pedir (74B)."""
	if movement.reservation != reservation or not amount:
		movement.given_back = 0.0
	elif movement.currency != currency:
		movement.given_back = round(flt(movement.given_back) * flt(movement.amount) / amount, 2)
	else:
		movement.given_back = max(0.0, round(flt(movement.given_back) - max(0.0, amount - flt(movement.amount)), 2))


def beyond_amount(movement) -> tuple[float, float]:
	"""De la factura de un movimiento, en su moneda: (lo que lo vivo de ella es menos que el monto más lo que ella lleva además,
	`invoice_apart`; en contra, lo que es más; lo que de eso no explica lo devuelto desde que se facturó, en Kamra y en mano según
	sus notas, 0 si es justo eso). Lo segundo es la marca «La factura no coincide» (`rules.mismatch`, 69H). Sin nota, no mira Kamra."""
	apart = movement.get("invoice_apart")
	if apart is None:  # una fila que no lo trae
		apart = frappe.db.get_value(DOCTYPE, movement.name, "invoice_apart")
	credited = flt(movement.get("invoice_credited"))
	diff = round(flt(movement.amount) + flt(apart) - flt(movement.get("invoice_amount")) + credited, 2)
	if credited <= CENT or diff <= CENT:
		return diff, diff
	refunds, slack = _back_in_kamra(movement)
	left = round(diff - sum(refunds) - _said_since_invoiced(movement, "given_in_hand"), 2)
	return diff, 0.0 if abs(left) <= slack else left


def lowered(movement) -> float:
	"""Lo que la factura viva lleva de más que el monto, si se bajó: una nota por eso solo la pone al día, y no es dinero
	devuelto además (el monto ya no lo lleva)."""
	return max(0.0, -beyond_amount(movement)[0])


def note_question(movement, amount: float) -> dict | None:
	"""De una nota de crédito por `amount`, lo que se pregunta: cuánto de ella se le devolvió al huésped en mano. Puede ser dinero
	devuelto o solo papel para corregir la factura, y no se adivina (D-HR-199). {"guess": lo que se propone, "top": lo más que
	puede ser, "recorded": lo ya apuntado, si lo hay: entonces se pregunta cuánto además de eso}, en la moneda del movimiento,
	con su factura al día. Se propone lo que sobra en ese momento, sin lo que en la nota es de lo ya devuelto en Kamra; nada, si
	la nota anula la factura entera, que suele ser para rehacerla. None si no hay dinero del huésped en Caja que devolver: lo de
	Kamra y lo de la tarjeta virtual constan aparte."""
	if not movement.get("reservation") or movement.payment_method == FROM_KAMRA or _card_money(movement) \
			or (movement.get("invoice_currency") or movement.currency) != movement.currency:
		return None
	low, given = lowered(movement), given_back(movement)
	# lo de la plataforma no se le devuelve al huésped (D-HR-231)
	theirs = _said(movement, frappe.db.get_value("Reservation", movement.reservation, "group_booking"), flt(movement.amount))
	left = round(flt(movement.amount) - flt(theirs) - given, 2)
	if amount - low <= CENT or left <= CENT:
		return None
	whole = amount >= flt(movement.get("invoice_amount")) - flt(movement.get("invoice_credited")) - CENT / 2
	top = round(min(amount, left + low), 2)
	# lo devuelto en Kamra desde que se facturó y que aún no va en ninguna nota
	unnoted = max(0.0, sum(_back_in_kamra(movement)[0]) - _said_since_invoiced(movement, "given_in_kamra"))
	guess = 0.0 if whole else round(max(0.0, min(top, _left_now(movement) + low, amount - unnoted)), 2)
	out = {"guess": guess, "top": top}
	return {**out, "recorded": given} if given > CENT else out


def asked_again(movement) -> dict:
	"""De una reserva por llegar o alojada, o que ya salió de un grupo con principal en el que queda alguna (lo pide la salida de
	esa), desde cuánto devuelto con una nota la salida lo vuelve a pedir si no baja también
	su precio (`spare`, en la moneda del movimiento: lo que sobra ahora y lo que el monto ya bajó) y ese precio (`price`, en la
	del hotel, `price_currency`). Nada si no se puede saber (74D)."""
	from kamra import group_money
	from kamra.api import _stay_balance

	res = frappe.db.get_value("Reservation", movement.reservation, [
		"status", "property", "amount_after_tax", "group_booking", "ota_collect"], as_dict=True)
	loose = not res.group_booking and res.ota_collect != VIRTUAL_CARD
	asks = res.status not in (GONE, *ENDED) or bool(
		res.status == GONE and res.group_booking and group_money.in_the_end(res.group_booking) and frappe.db.exists(
			"Reservation", {"group_booking": res.group_booking, "status": ("in", group_money.LIVE)}))
	if not asks or flt(res.amount_after_tax) <= CENT or loose and not movement.stay_due_set \
			or _stay_balance(movement.reservation).get("unknown") \
			or not (worth := (_worth([movement]).get(movement.name) or (0.0,))[0]):
		return {}
	spare, currency = _left_now(movement) + lowered(movement), frappe.get_cached_value("Property", res.property, "currency")
	per = flt(movement.amount) / worth
	if loose:  # lo que trajo de más, que ninguna pantalla dice y al devolverlo no se pide (`_given_of_stay`)
		spare += max(0.0, worth - flt(movement.stay_due) - _given(movement, worth)) * per
	if movement.currency != currency:
		spare += ROUNDING * per  # lo que mueve el redondeo del cambio
	return {"spare": f"{spare:.2f}", "price": f"{flt(res.amount_after_tax):.2f}", "price_currency": currency}


def _said_since_invoiced(movement, field: str) -> float:
	"""Lo que dicen las notas de crédito vivas de la factura de ahora: devuelto en mano (`given_in_hand`) o el resto (`given_in_kamra`)."""
	invoice = movement.get("invoice_cfe") or frappe.db.get_value(DOCTYPE, movement.name, "invoice_cfe")
	made = frappe.db.get_value("UY CFE", invoice, "creation") if invoice else None
	return round(sum(map(flt, frappe.get_all("UY CFE", filters={"movement": movement.name, "kind": "Credit note", "creation": (
		">=", made), "status": ("in", ("Sent", "Pending"))}, pluck=field))), 2) if made else 0.0


def _left_now(movement) -> float:
	"""Lo que sobra ahora en Caja, en la moneda de un movimiento: lo que dicen la ficha y la salida (en un grupo, de todo él)."""
	from kamra_uy.caja.venta import left_now

	res = frappe.get_doc("Reservation", movement.reservation)
	if res.status in ENDED and (said := to_return(movement)):
		return sum(amount for _name, amount in said)
	worth = _worth([movement]).get(movement.name)
	return round(left_now(res, movement, *worth) * flt(movement.amount) / worth[0], 2) if worth and worth[0] else 0.0


def _back_in_kamra(movement, since=None) -> tuple[list[float], float]:
	"""(cada devolución hecha en Kamra desde que se facturó un movimiento (o desde `since`), en su moneda y con la cotización de su factura
	(`venta.collected`); lo que el redondeo de esa cotización puede moverlo). De lo mismo que lleva la factura
	(`apart_rows`; la principal de un grupo, también la cuenta del grupo): lo cobrado después de ella no va en ella, ni su
	devolución, la del mostrador (`refund_of`) o la de la pasarela, que dice su cobro en la referencia. Sin la
	cotización guardada, ninguna."""
	from kamra_uy.receipts.model import refunded_payment

	m = frappe.db.get_value(DOCTYPE, movement.name, ["reservation", "invoice_cfe"], as_dict=True) or frappe._dict()
	invoice = movement.get("invoice_cfe") or m.invoice_cfe
	since = since or (frappe.db.get_value("UY CFE", invoice, "creation") if invoice else None)
	worth = _worth([movement], ask=False, later=False).get(movement.name)
	if not m.reservation or not since or not worth or not worth[0]:
		return [], 0.0
	position, bill = _group_bill(frappe.db.get_value("Reservation", m.reservation, "group_booking"))
	rows = apart_rows(m.reservation, bill if position and position.main_name == m.reservation else None)
	# el momento de una línea es el de su primer asiento (el check-in apunta otro); sin ninguno, se está guardando ahora
	before = set(frappe.get_all("Folio Ledger Entry", filters={
		"source_name": ("in", [p.name for p in rows] or [""]), "creation": ("<=", since)}, pluck="source_name"))
	after = [p for p in rows if p.name not in before]
	late = {("row", p.name) for p in after} | {("reference", p.reference) for p in after if flt(p.amount) > 0 and p.reference}
	back = [-flt(p.amount) for p in after if flt(p.amount) < 0 and refunded_payment(p.refund_of, p.reference) not in late]
	own, margin = worth
	per = flt(movement.amount) / own
	return [round(x * per, 2) for x in back], 0.0 if margin == 1.0 else round(per * CENT * (1 + sum(back) / own), 2)


def on_folio_update(doc, method=None) -> None:
	"""Gancho de Folio: una devolución en Kamra cambia lo que explica la nota de crédito de una factura; la marca «La
	factura no coincide» se guarda, así que se vuelve a calcular: devolver antes o después de la nota da lo mismo (69H)."""
	if not any(flt(p.amount) < 0 for p in doc.get("payments") or []):
		return
	room = doc.get("reservation") or (doc.get("group_booking") and frappe.db.get_value(
		"Group Booking", doc.group_booking, "master_reservation"))
	names = frappe.get_all(DOCTYPE, filters={"reservation": room, "invoice_credited": (">", CENT)}, pluck="name") if room else []
	if names:
		_after_change(doc, lambda _folio: [_mark_again(n) for n in names], "kamra_uy: la marca de la factura sin recalcular")


def _mark_again(name: str) -> None:
	doc = frappe.get_doc(DOCTYPE, name)
	mark = int(mismatch(doc))
	if mark != int(doc.invoice_mismatch or 0):
		doc.db_set("invoice_mismatch", mark, update_modified=False)
		frappe.clear_document_cache(DOCTYPE, name)


def to_give_back(property: str) -> set:
	"""Gancho `kamra_paid_outside_to_give_back` (HR-553b): las reservas de la Property con tarjeta virtual cuyo movimiento
	es dinero del huésped (efectivo, transferencia, Saldo MP o «Tarjeta»/«Otro» con «No») y le queda algo por devolver,
	para que «Hoy» lo diga aunque la cuenta de Kamra esté en cero; y las sueltas a las que les puede sobrar dinero allí
	(`_loose_left_over`, 73C). Y, con todo un grupo fuera, las que pagan en el hotel al lado de una así: la ficha dice lo que les sobra
	(`left_when_ended`, 97F). Una consulta y `paid_outside_of` de esas solas, que «Hoy»
	no vuelve a pedir al trabajarlas (`kamra.reservation_state.paid_outside_bills_of`): lo devuelto entero o ya saldado no
	sale."""
	from kamra.group_money import LIVE

	names = frappe.db.sql_list(
		"""SELECT m.reservation FROM `tabUY Cash Movement` m JOIN `tabReservation` r ON r.name = m.reservation
		   WHERE m.property = %(p)s AND m.amount > 0 AND IFNULL(m.given_back, 0) < m.amount - %(cent)s
		     AND r.ota_collect = %(card)s AND (r.status IN %(status)s
		          OR r.status = %(gone)s AND IFNULL(r.group_booking, '') != '' AND m.amount - IFNULL(m.given_back, 0) - %(cent)s > (
		             SELECT IFNULL(SUM(p.amount), 0) FROM `tabReservation` x JOIN `tabFolio` f ON f.reservation = x.name
		             JOIN `tabFolio Payment` p ON p.parent = f.name
		             WHERE x.group_booking = r.group_booking AND p.idempotency_key LIKE CONCAT(%(caja)s, m.name, ':%%')))
		     AND (m.payment_method IN %(own)s OR m.virtual_card = %(no)s)
		   UNION SELECT m.reservation FROM `tabUY Cash Movement` m JOIN `tabReservation` r ON r.name = m.reservation
		   WHERE m.property = %(p)s AND m.payment_method != %(kamra)s AND r.status = %(gone)s AND IFNULL(r.ota_collect, '') != %(card)s
		     AND r.group_booking IN (SELECT v.group_booking FROM `tabUY Cash Movement` c JOIN `tabReservation` v ON v.name = c.reservation
		         WHERE c.property = %(p)s AND c.amount > 0 AND v.ota_collect = %(card)s AND v.status = %(gone)s AND v.group_booking != ''
		           AND (c.payment_method IN %(own)s OR c.virtual_card = %(no)s))
		     AND IFNULL(r.group_booking, '') != ''
		     AND NOT EXISTS (SELECT 1 FROM `tabReservation` x WHERE x.group_booking = r.group_booking AND x.status IN %(live)s)
		     AND m.amount - IFNULL(m.given_back, 0) - %(cent)s > (
		         SELECT IFNULL(SUM(p.amount), 0) FROM `tabReservation` x JOIN `tabFolio` f ON f.reservation = x.name
		         JOIN `tabFolio Payment` p ON p.parent = f.name
		         WHERE x.group_booking = r.group_booking AND p.idempotency_key LIKE CONCAT(%(caja)s, m.name, ':%%'))""",
		{"p": property, "cent": CENT, "card": VIRTUAL_CARD, "status": ("Confirmed", STAY, *ENDED), "live": LIVE,
		 "own": tuple(GUESTS_OWN), "no": NO, "gone": GONE, "caja": KEY, "kamra": FROM_KAMRA})
	left = _loose_left_over(property) | _groups_left_over(property)
	if not names:
		return left
	from kamra.reservation_state import paid_outside_bills_of  # por Kamra: «Hoy» lo guarda y no lo vuelve a leer

	return left | {n for n, got in paid_outside_bills_of(names).items() if flt(got.get("amount")) > CENT}


def _loose_left_over(property: str) -> set:
	"""Las reservas sueltas por venir o en casa, sin tarjeta virtual, cuyo movimiento puede dejar dinero en Caja: lo que
	debían al ponerle el monto (`stay_due`) pasa de lo que cuestan ahora menos lo cobrado en sus cuentas, o tienen una línea
	en contra; y las que cobra la plataforma cuyo huésped debía algo aquí, su IVA o una persona (96A). Solo las que hay que
	mirar, en una consulta: «Por cobrar» trabaja esas y dice las que sobran de verdad, como
	la ficha y la salida (`_loose_over`, 73C). Y las canceladas o no presentadas de las que queda dinero en Caja (`_ended_keeps`, 74A)."""
	ended = frappe.db.sql_list(
		"""SELECT m.reservation FROM `tabUY Cash Movement` m JOIN `tabReservation` r ON r.name = m.reservation
		   JOIN `tabProperty` h ON h.name = m.property
		   LEFT JOIN `tabFolio` f ON f.reservation = r.name AND f.folio_type = 'Guest'
		   LEFT JOIN `tabFolio Payment` p ON p.parent = f.name AND p.parenttype = 'Folio' AND p.idempotency_key LIKE CONCAT(%(caja)s, m.name, ':%%')
		   WHERE m.property = %(p)s AND IFNULL(m.given_back, 0) < m.amount - %(cent)s AND m.payment_method != %(kamra)s
		     AND r.status IN %(ended)s AND IFNULL(r.group_booking, '') = '' AND IFNULL(r.ota_collect, '') != %(card)s
		   GROUP BY m.reservation
		   HAVING MAX(m.currency != h.currency) = 1 OR MAX(m.amount) - IFNULL(SUM(p.amount), 0) > %(cent)s""",
		{"p": property, "kamra": FROM_KAMRA, "ended": ENDED, "card": VIRTUAL_CARD, "caja": KEY, "cent": CENT})
	# y las que cobraron la tarjeta virtual en Caja («Sí»), con lo que vuelve a ella (`card_unspent`)
	cards = frappe.db.sql_list(
		"""SELECT m.reservation FROM `tabUY Cash Movement` m JOIN `tabReservation` r ON r.name = m.reservation
		   WHERE m.property = %(p)s AND m.virtual_card = %(yes)s AND m.payment_method NOT IN %(own)s AND r.ota_collect = %(card)s
		     AND r.status IN %(ended)s AND IFNULL(m.given_back, 0) < m.amount - %(cent)s""",
		{"p": property, "yes": YES, "own": tuple(GUESTS_OWN), "card": VIRTUAL_CARD, "ended": ENDED, "cent": CENT})
	return set(ended) | set(cards) | set(frappe.db.sql_list(
		"""SELECT m.reservation FROM `tabUY Cash Movement` m JOIN `tabReservation` r ON r.name = m.reservation
		   LEFT JOIN `tabFolio` f ON f.reservation = r.name AND f.folio_type = 'Guest'
		   WHERE m.property = %(p)s AND m.amount > 0 AND m.stay_due_set = 1 AND m.payment_method != %(kamra)s
		     AND r.status IN %(status)s AND IFNULL(r.group_booking, '') = '' AND IFNULL(r.ota_collect, '') != %(card)s
		     AND (IFNULL(r.ota_collect, '') != %(platform)s OR m.stay_due > %(cent)s)
		   GROUP BY m.reservation, m.stay_due, r.amount_after_tax, r.advance_paid, r.ota_collect
		   HAVING r.ota_collect = %(platform)s
		      OR m.stay_due > IFNULL(r.amount_after_tax, 0) - IFNULL(SUM(f.payments_total), IFNULL(r.advance_paid, 0)) + %(cent)s
		      OR EXISTS (SELECT 1 FROM `tabFolio` b JOIN `tabFolio Charge` c ON c.parent = b.name
		                 WHERE b.reservation = m.reservation AND c.total < 0)""",
		{"p": property, "kamra": FROM_KAMRA, "cent": CENT, "card": VIRTUAL_CARD, "platform": PLATFORM,
		 "status": ("Confirmed", "Requested", "Pending Payment", STAY)}))


def _groups_left_over(property: str) -> set:
	"""De los grupos con dinero en Caja Mayor que puede sobrarles, las habitaciones que pueden decirlo: las últimas en salir
	(D-HR-184) o, si ya no queda ninguna, las canceladas o no presentadas (74A). Solo los que hay que mirar: lo que entró, en
	Caja y en Kamra, pasa de lo que cuestan; las cifras las da el resto, como a la ficha. Y las de los grupos en los que un
	movimiento saldó más de lo que tiene ahora: alguna lo puede estar pidiendo con su cuenta en cero (`_ask_short`, 77B)."""
	from kamra.group_money import LIVE

	rows = frappe.db.sql(
		"""SELECT m.name, m.property, m.amount, m.currency, m.movement_date, m.collection_date, m.given_back, r.group_booking,
		          m.payment_method, m.virtual_card, m.platform_said, m.platform_part, m.reservation, r.status
		   FROM `tabUY Cash Movement` m JOIN `tabReservation` r ON r.name = m.reservation
		   WHERE m.property = %(p)s AND m.amount > 0 AND m.payment_method != %(kamra)s AND IFNULL(r.group_booking, '') != ''
		     AND NOT (IFNULL(r.ota_collect, '') = %(card)s AND IFNULL(m.virtual_card, '') = %(yes)s)
		     AND EXISTS (SELECT 1 FROM `tabReservation` x WHERE x.group_booking = r.group_booking AND x.status IN %(status)s)""",
		{"p": property, "kamra": FROM_KAMRA, "card": VIRTUAL_CARD, "yes": YES, "status": (*LIVE, *ENDED)}, as_dict=True)
	worth, came = _worth(rows, ask=False, later=False), {}
	posted: dict = {}
	for key, amount in frappe.db.sql(
			"""SELECT p.idempotency_key, p.amount FROM `tabFolio Payment` p JOIN `tabFolio` f ON f.name = p.parent
			   JOIN `tabReservation` r ON r.name = f.reservation
			   WHERE p.parenttype = 'Folio' AND r.group_booking IN %s AND p.idempotency_key LIKE %s""",
			(tuple({m.group_booking for m in rows}) or ("",), f"{KEY}%")):
		name = key.split(":")[1]
		posted[name] = posted.get(name, 0.0) + flt(amount)
	for m in rows:
		if m.name in worth and (theirs := _said(m, m.group_booking, worth[m.name][0])):  # solo lo del huésped (D-HR-231)
			worth[m.name] = (round(worth[m.name][0] - theirs, 2), _rate_margin(m))
	short = [m for m in rows if m.name in worth and posted.get(m.name, 0.0) > CENT + worth[m.name][0] * (
		1 - flt(m.given_back) / flt(m.amount))]
	for m in rows:
		if m.name in worth:
			amount, margin = worth[m.name]
			came[m.group_booking] = came.get(m.group_booking, 0.0) + amount * margin * (1 - flt(m.given_back) / flt(m.amount))
	if not came:
		return set()
	rooms = frappe.db.sql(
		"""SELECT r.name, r.status, r.group_booking, r.check_out_date, r.ota_collect, r.amount_after_tax, r.advance_paid,
		          SUM(IF(f.folio_type = 'Guest', f.grand_total - GREATEST(f.balance, 0), 0)) AS charged,
		          SUM((SELECT SUM(p.amount) FROM `tabFolio Payment` p WHERE p.parent = f.name AND p.parenttype = 'Folio'
		               AND IFNULL(p.idempotency_key, '') NOT LIKE %(caja)s AND IFNULL(p.idempotency_key, '') NOT LIKE %(carded)s)) AS paid
		   FROM `tabReservation` r LEFT JOIN `tabFolio` f ON f.reservation = r.name
		   WHERE r.group_booking IN %(groups)s GROUP BY r.name""",
		{"groups": tuple(came), "caja": f"{KEY}%", "carded": f"{CARD_KEY}%"}, as_dict=True)
	out = {m.reservation for m in short if m.status in ENDED} | {
		r.name for r in rooms if r.status in LIVE and r.group_booking in {m.group_booking for m in short}}
	for group, brought in came.items():
		mine = [r for r in rooms if r.group_booking == group]
		live = [r for r in mine if r.status in LIVE]
		cost = sum(flt(r.amount_after_tax) if r.status in LIVE else flt(r.charged) for r in mine if r.ota_collect != VIRTUAL_CARD)
		# lo que cobra la plataforma está pagado aunque no haya llegado: antes, la lista callaba lo que la ficha y «Hoy» ya decían (92D)
		paid = sum(max(flt(r.paid), flt(r.advance_paid), flt(r.amount_after_tax) if r.ota_collect == PLATFORM and r.status in LIVE
		               else 0.0) for r in mine)
		if brought + paid > cost + ROUNDING:
			last = max((r.check_out_date for r in live), default=None)
			out |= {r.name for r in (live or mine) if (r.check_out_date == last if live else r.status in ENDED)}
	return out


def pay_late(res) -> list[str]:
	"""Lo que les queda a los movimientos de las habitaciones que ya salieron, a la cuenta de su grupo: también al de otra, que
	puede tener lo que se le acaba de quitar al de esta (HR-515b)."""
	return pay_group(res.group_booking, [m for m in _movements(res) if m.status == GONE])


# --- la línea -----------------------------------------------------------------------------------------------------

def _settle_folio(folio: str, movement, company_part: float = 0.0, card: float | None = None,
                  amount: float | None = None, back: bool = False, upto: float | None = None, of: str | None = None) -> str | None:
	"""Una línea por el saldo de este folio, menos lo que paga de él una empresa a crédito, escrita como la de
	`post_platform_payment`. Con `card`, la de la tarjeta virtual: no más que eso, y con su marca. Con `amount`, por ese
	importe, que puede pasar del saldo de hoy (las noches por venir de un grupo); con `back`, en contra (`of`, la línea que deshace). Con `upto`, no más
	que eso (lo que le queda a un movimiento suelto: `_loose_left`)."""
	from kamra.api import _paid_with_key
	from kamra.folio import _recalculate

	# en fila: un segundo clic (o el check-out en otra pestaña) ve la línea del primero
	frappe.db.get_value("Folio", folio, "name", for_update=True)
	doc = frappe.get_doc("Folio", folio)
	amount = round(flt(doc.balance) - company_part if amount is None else amount, 2)
	if card is not None:
		amount = min(amount, card)
	if upto is not None:
		amount = min(amount, upto)
	if (-amount if back else amount) <= CENT:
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
		**({"refund_of": of} if of else {}),
	})
	_recalculate(doc)
	doc.save(ignore_permissions=True)
	row = doc.payments[-1]
	try:
		from kamra.ledger import record_payment_ledger

		record_payment_ledger(doc, row.as_dict())
	except LOST:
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
@retry_lost_race(turn=stay_property)
def settle_for_checkout(reservation: str) -> list[str]:
	"""El diálogo de check-out de Kamra lo llama antes de cargar `checkout_context` (solo con `caja_settles`): salda lo
	pendiente de una reserva alojada que tiene movimiento. Sin movimiento, o sin nada pendiente, no apunta nada y el
	freno del check-out sigue como siempre. El día de la salida prevista (o después, en el calendario), publica antes
	las noches que falten con la misma función que el check-out (`post_remaining_nights`). El permiso es el del check-out
	(como R5); la cuenta del conserje, nunca."""
	from kamra_uy.caja.api import _deny_agent

	_deny_agent()
	res = frappe.get_doc("Reservation", reservation)
	assert_property_access(res.property)
	return _settle_stay(res)


def before_auto_check_out(reservation: str) -> list[str]:
	"""Gancho `kamra_before_auto_check_out`: en las salidas sin diálogo (`kamra.checkout.settle_and_check_out`: varias a la
	vez en «Hoy», el fin de día, un grupo entero y la automática de `kamra.auto_stay`), lo mismo que el diálogo de
	check-out antes de su `check_out`, con la misma condición (`caja_settles` en el `locale` del paquete de país), así
	que una estancia con movimiento sale saldada en lugar de quedarse «Checked In» para recepción (91B). Corre dentro del
	punto de guardado de esa estancia: si el check-out no se hace, sus líneas se deshacen con él. La cuenta del conserje,
	nunca: `check_out` le pide lo pendiente, como sin movimiento."""
	from kamra_uy.caja.api import AGENT

	res = frappe.get_doc("Reservation", reservation)
	if not _caja_settles(res.property) or (frappe.session.user != "Administrator" and AGENT in frappe.get_roles()):
		return []
	return _settle_stay(res)


def before_check_out(reservation: str) -> list[dict]:
	"""Gancho `kamra_before_check_out` (HR-511): en la salida antes del día previsto, publica las noches que va a publicar
	el check-out y las salda; lo que ya se debía antes, no (`keep`). El diálogo lo llama también y lo deshace. Devuelve lo
	que el diálogo dice: lo que salda y lo que sobra. Un fallo no frena la salida: Kamra pide lo pendiente, como sin
	movimiento. La cuenta del conserje, nunca."""
	from kamra_uy.caja.api import AGENT

	res = frappe.get_doc("Reservation", reservation)
	if res.status != STAY or not _caja_settles(res.property) \
			or (frappe.session.user != "Administrator" and AGENT in frappe.get_roles()):
		return []
	early = _leaves_early(res)
	card = res.get("ota_collect") == VIRTUAL_CARD
	movements = _movements(res)  # también suelta y el día previsto: lo que sobra si la cuenta bajó (`_loose_over`)
	if not movements:
		return []
	frappe.db.savepoint("caja_check_out")
	try:
		if early:
			said = _settle_early(res)
		else:  # con la hoja abierta, otra persona pudo quitar dinero que pagó esta estancia u otras: lo que ahora falta se pide (78C)
			said = []
			_ask_short(res, movements)
			if not res.group_booking and frappe.db.exists("Folio Payment", {
					"idempotency_key": ("like", f"{KEY}{movements[0].name}:%"), "amount": ("<", 0)}):
				settle(res)  # lo que una nota volvió a deber y el monto de ahora cubre: la hoja, ya abierta, no lo pide (78D)
		_pay_the_gone(res, movements)
		_pay_fees(res, movements)
		return said + _left_over(res, movements) + (_after_card(res, movements) if card else [])
	except LOST:
		raise  # la transacción ya no está: se repite la salida entera
	except Exception:
		from kamra.privacy import guest_traceback

		frappe.db.rollback(save_point="caja_check_out")
		frappe.log_error(title="kamra_uy: la salida anticipada sin saldar por Caja Mayor", message=guest_traceback(res))
		return []


def _settle_early(res) -> list[dict]:
	"""Las noches que publica esta salida, saldadas. Mientras falte acortar la estancia, el diálogo no dice que estén
	pagadas: todavía son las que no se va a quedar."""
	from kamra.checkout import early_departure_plan, settlement_position
	from kamra.folio import post_remaining_nights

	# lo que ya está en la cuenta, saldado como en la salida del día (`settle_for_checkout`): la misma regla, la de la ficha.
	# Sin esto, `keep` guardaba como del huésped lo que el movimiento salda (un extra de antes del movimiento; con «Sí»,
	# su IVA): el diálogo pedía 44 con la ficha en 0, o 135 con la ficha en 110 (68J, hallazgo de 68H)
	settle(res)
	keep = {f["name"]: flt(f["balance"]) - flt(f["company_part"]) for f in settlement_position(res.name)["folios"]
	        if flt(f["balance"]) > CENT}
	post_remaining_nights(res)
	lines = settle(res, keep)
	plan = early_departure_plan(res)
	if not lines or (plan and plan["policy"] != "All Nights"):
		return []
	paid = frappe.get_all("Folio Payment", filters={"name": ("in", lines)}, pluck="amount")
	return [{"by": _book(), "paid": round(sum(map(flt, paid)), 2)}]


def _book() -> str:
	"""El nombre de Caja Mayor en el panel, en el idioma de quien lo mira."""
	return "Caixa Geral" if (frappe.local.lang or "").startswith("pt") else "Caja Mayor"


def _left_over(res, movements: list, ended: bool = False, fees: bool = True) -> list[dict]:
	"""Lo que sobra, en la moneda de Caja, si la estancia se acortó y, en un grupo, siempre (HR-515): todo lo que pagó el huésped, en Caja y aparte, menos
	lo que cuesta con sus extras y lo que el diálogo ya pide devolver de sus cuentas. En un grupo, con la última en salir y
	de todo el grupo. Lo pagado aparte que el importe de un movimiento ya incluye (`_included`) cuenta una vez. Del que ES
	la tarjeta virtual («Sí»), solo lo que saldó (`_card_spent`): lo demás es de la tarjeta y lo dice `_card_left`. Una
	diferencia que cabe en el redondeo o en el cambio no se dice. `ended`: lo dice la última que queda del grupo al pasar a
	Cancelada o No Show (`tell_left_over`), sin salida que salde ni devuelva nada de sus cuentas. El cargo de una que no viene es
	parte de lo que cuesta un grupo en el que cada una paga lo suyo (`group_money.fees_alone`, 76B); sin `fees`, lo que hay para
	pagarlo."""
	from kamra import group_money
	from kamra.checkout import settlement_position

	group = res.get("group_booking")
	if not group:
		over = _loose_over(res, movements)  # con la cifra de cuando se puso el monto, la misma regla saliendo antes o no
		if over is not None:
			return over
	if not (group_money.settled_with(res) if group else res.get("booked_check_out_date")):
		return []
	if group and frappe.db.exists("Reservation", {"group_booking": group, "name": ("!=", res.name),
	                                              "status": ("in", group_money.LIVE)}):
		return []  # solo la última en salir: la principal que sale antes lo decía también, y se podía devolver dos veces
	position, bill = _group_bill(group)
	main = position.main_name if position else None
	every = movements
	movements = [m for m in movements if m.payment_method != FROM_KAMRA]
	worth = _worth(movements)
	if not movements or len(worth) < len(movements):
		return []  # falta una cotización
	rooms = frappe.get_all("Reservation", filters={"group_booking": group}, pluck="name") if group else [res.name]
	holds = main if main in rooms else rooms[0]  # sin principal, lo pagado en la cuenta del grupo cuenta también, una vez (96A)
	paid = sum(_paid_apart(room, bill if room == holds else None)[0] for room in rooms)
	# lo cobrado a una tarjeta virtual de más que lo que paga ahora vuelve a esa tarjeta (lo dice la salida de su reserva):
	# no sobra. Contado como pagado, la salida de otra habitación del grupo lo decía como sobrante de Caja (67E)
	backs = {room: _card_back(frappe.get_doc("Reservation", room)) for room in frappe.get_all(
		"Reservation", filters={"name": ("in", rooms), "ota_collect": VIRTUAL_CARD}, pluck="name")}
	paid -= sum(backs.values())
	# lo que aún tiene que pagar la tarjeta virtual de una habitación lo cobra su salida a la tarjeta, nunca el dinero de Caja;
	# y sin movimiento propio, tampoco lo de su huésped (`_settle_with_another` no la salda): contado como coste sin pagar, lo
	# que sobraba en Caja salía negativo y nadie lo decía (revisión 67DE). Suelta, lo de su huésped lo dice `_after_card`
	# De una que no vino y cuyo cargo no salda esta salida, tampoco: ese cargo ya no está en lo que cuesta, abajo (contado dos
	# veces, la salida decía que sobraban 220 que no había; 74A)
	ended_rooms = set(frappe.get_all("Reservation", filters={"name": ("in", rooms), "status": ("in", ENDED)}, pluck="name"))
	asked = {"folios": [], "refund_due": 0.0} if ended else settlement_position(res.name)
	mine = {f["name"] for f in asked["folios"]}
	if group:
		asks = {f["reservation"] for f in asked["folios"]}
		paid += sum(_not_from_caja(room, every) for room in backs if (room not in ended_rooms or room in asks)
		            and not _said_with_the_card(room, res))
	for m in movements:
		amount, margin = worth[m.name]
		if _card_money(m):  # la tarjeta («Sí»): lo que no saldó vuelve a ella y lo dice `_card_left`, no sobra aquí
			paid += min(amount, _card_spent(m))
			continue
		given = _given(m, amount) if group or res.get("ota_collect") != VIRTUAL_CARD else 0.0
		new = amount - _included(m, group, amount, margin) - given
		paid += max(0.0, new) if group else new
	folios = frappe.get_all("Folio", filters={"reservation": ("in", rooms), "folio_type": "Guest"},
	                        fields=["name", "grand_total", "balance", "reservation"])
	if bill:
		folios += frappe.get_all("Folio", filters={"name": bill}, fields=["name", "grand_total", "balance", "reservation"])
	cost = sum(flt(f.grand_total) for f in folios) - sum(
		flt(f["balance"]) if f["city_ledger_company"] else flt(f["company_part"])
		for f in asked["folios"] if f["name"] in {x.name for x in folios})  # sin la parte de una empresa
	# ni lo que falta del cargo de una que no vino que esta salida no salda: el dinero de Caja no lo paga (nadie se lo pide)
	# y, contado como coste, el sobrante salía negativo y callaba (revisión 67F)
	cost -= sum(max(0.0, flt(f.balance)) for f in folios if f.reservation in ended_rooms and f.name not in mine)
	if fees and group:  # salvo el que paga lo que sobra
		cost += sum(owed for _room, _folio, owed in group_money.fees_alone(group))
	if position:  # y lo que falta por cargar de las que siguen alojadas y pagan lo suyo
		cost += sum(position.to_bill[n] + position.theirs.get(n, 0.0) for n in rooms if n != res.name)
	lines = frappe.get_all("Folio Payment", filters={"parenttype": "Folio", "parent": ("in", [f.name for f in folios])},
	                       fields=["name", "amount", "refund_of", "idempotency_key"])
	settled = {p.name for p in lines if is_caja_line(p.idempotency_key)}
	paid += sum(flt(p.amount) for p in lines if p.refund_of in settled and p.name not in settled)  # lo de Caja que ya se devolvió
	refund = max(0.0, flt(asked["refund_due"]) - backs.get(res.name, 0.0))  # lo de su tarjeta ya no está en `paid`
	if not ended:  # ni lo que Kamra ya dice que se devuelve de la cuenta de una que no vino: se decía dos veces (74A)
		refund += sum(max(0.0, -flt(f.balance) - backs.get(f.reservation, 0.0)) for f in folios
		              if f.reservation in ended_rooms and f.name not in mine and f.name != bill)
	if ended:  # lo que queda a favor en la cuenta del grupo o en la de una que no vino: eso lo dice Kamra (`bell_if_group_left`)
		# (lo que vuelve a una tarjeta virtual ya no está en `paid`)
		refund = max(0.0, sum(max(0.0, -flt(f.balance)) for f in folios if f.name == bill or f.reservation in ended_rooms)
		             - sum(x for room, x in backs.items() if room in ended_rooms))
	left, total = round(paid - cost - refund, 2), sum(amount for amount, _margin in worth.values())
	if left <= ROUNDING + sum(amount * (margin - 1) for amount, margin in worth.values()):
		return []
	by = f"{_book()} {movements[0].name}" if len(movements) == 1 else _book()
	return [{"by": by, "left": _money_there(res.property, left, total, movements), "in_credit": _in_credit(rooms), "amount": left}]


def left_when_ended(res) -> list[dict]:
	"""De un grupo del que ya no queda nadie por llegar ni alojado y cuya última en terminar se canceló o no vino, lo que
	queda en Caja Mayor: lo que diría la última salida (`_left_over`), que ya no hay (74A). Por movimiento, en la habitación
	que lo tiene o, si salió, en la última que terminó: {"on", "movement", "amount", "text", "by", "currency", "per"}. Nada
	si después salió otra: su salida lo dijo."""
	from kamra import group_money
	from kamra_uy.notifications.formato import PREFIJO

	rooms = {r.name: r for r in frappe.get_all("Reservation", filters={"group_booking": res.group_booking}, fields=[
		"name", "status", "cancelled_on", "check_in_date", "actual_check_out", "property", "group_booking", "ota_collect"],
		order_by="creation asc, name asc")}
	if any(r.status in group_money.LIVE for r in rooms.values()):
		return []
	ended = sorted((r for r in rooms.values() if r.status in ENDED), key=_ended_at)
	gone = [r for r in rooms.values() if r.actual_check_out and (not ended or get_datetime(r.actual_check_out) > _ended_at(ended[-1]))]
	movements = _movements(res)
	if gone:  # su salida lo dijo; el dinero del huésped al lado de una tarjeta virtual se sigue diciendo hasta que se devuelva (97D)
		if not any(rooms[m.reservation].ota_collect == VIRTUAL_CARD and pays_the_card(m) is False for m in movements):
			return []
		ended = [max(gone, key=lambda r: get_datetime(r.actual_check_out))]
	said = _left_over(ended[-1], movements, ended=True) if ended and movements else []
	if not said:
		return []
	worth, out = _worth(movements), []
	for m, part in _in_each(res.group_booking, movements, said[0]["amount"]):
		amount = worth[m.name][0]
		out.append({"on": m.reservation if gone or m.status in ENDED else ended[-1].name, "movement": m.name, "amount": part,
		            "text": _money_there(m.property, part, amount, [m]), "by": f"{_book()} {m.name}", "currency": m.currency,
		            "symbol": PREFIJO.get(m.currency, f"{m.currency} ").strip(), "per": flt(m.amount) / amount})
	return out


def to_return(movement) -> list[tuple[str, float]]:
	"""Lo que la ficha dice que queda por devolver de una reserva cancelada o no presentada, con el movimiento que lo dice:
	[(movimiento, importe en su moneda)]. En un grupo, todos los que se dicen en la misma habitación (74A)."""
	from kamra.api import _stay_balance, _stay_balances
	from kamra.channel_payments import paid_outside_shown

	res = frappe.db.get_value("Reservation", movement.reservation, ["name", "status", "group_booking"], as_dict=True) \
		if movement.reservation else None
	if not res:
		return []
	if pays_the_card(movement) is True and frappe.db.get_value("Reservation", res.name, "ota_collect") == VIRTUAL_CARD:
		said = paid_outside_shown({res.name: _stay_balance(res.name)})[res.name].get("outside") or {} if res.status in ENDED else {}
		return [(movement.name, round(flt(said["card_back"]) * flt(movement.amount) / _worth([movement])[movement.name][0], 2))] \
			if said.get("card_movement") == movement.name else []
	if res.group_booking:
		mine = sorted(_movements(res), key=lambda m: m.name != movement.name)
		if flt(movement.given_back) > flt(mine[0].given_back) + CENT:
			return []  # otra pulsación lo apuntó entre medias
		left = left_when_ended(res)
		on = next((x["on"] for x in left if x["movement"] == movement.name), None)
		if left:
			return [(x["movement"], round(x["amount"] * x["per"], 2)) for x in left if x["on"] == on]
		# con alguna por llegar o en casa, lo que la ficha ofrece, en los movimientos que ella dice y nada más (97D, 97E)
		names = frappe.get_all("Reservation", filters={"group_booking": res.group_booking}, pluck="name")
		over = next((x for m in paid_outside_shown(_stay_balances(names)).values()
		             if (x := (m.get("outside") or {}).get("over") or {}).get("movement") == movement.name), {})
		worth = _worth(mine) if over else {}
		return [(m.name, round(over["each"][m.name] * flt(m.amount) / worth[m.name][0], 2)) for m in mine if m.name in over.get("each", {})]
	over = ((paid_outside_shown({res.name: _stay_balance(res.name)})[res.name].get("outside") or {}).get("over") or {}) \
		if res.status in ENDED else {}
	per = (paid_outside_of([res.name]).get(res.name) or {}).get("per") or 1.0
	return [(movement.name, round(flt(over["amount"]) * per, 2))] if over.get("movement") == movement.name else []


def _loose_over(res, movements: list) -> list[dict] | None:
	"""Suelta, con lo que debía la reserva cuando se le puso el monto (`stay_due`, 68J): lo que sobra en Caja, UNA regla
	saliendo antes o no (acortada antes de llegar o en casa, un cargo quitado), la misma que la ficha (`keeps` de
	`paid_outside_of`): lo menor entre esa cifra y su importe en la moneda del hotel, menos lo que ya saldó, con la cuenta
	ya saldada. Lo que salda no mira el importe (D-HR-153: `_loose_left`); lo que se dice que sobra nunca pasa del dinero
	que entró (HR-511: 110 por 330 y se queda una noche, nada). Una diferencia que cabe en el redondeo o en el cambio no se
	dice. None si no aplica (con tarjeta virtual, o algún movimiento suyo sin esa cifra, de antes): lo dice `_left_over`
	por el importe, solo saliendo antes, como antes."""
	from kamra.checkout import settlement_position

	own = [m for m in movements if m.reservation == res.name and m.payment_method != FROM_KAMRA]
	if not own or any(_loose_left(res, m) is None for m in own):
		return None
	if flt(settlement_position(res.name)["owed"]) > CENT:
		return []
	worth = _worth(own)
	if len(worth) < len(own):
		return []  # falta una cotización
	left = round(sum(_keeps(m, worth[m.name][0], _posted(m)) for m in own), 2)
	if left <= ROUNDING + sum(amount * (margin - 1) for amount, margin in worth.values()):
		return []
	by = f"{_book()} {own[0].name}" if len(own) == 1 else _book()
	return [{"by": by, "in_credit": _in_credit([res.name]),
	         "left": _money_there(res.property, left, sum(amount for amount, _margin in worth.values()), own)}]


def _keeps(movement, worth: float, posted: float) -> float:
	"""De un movimiento suelto con `stay_due`, lo que su dinero aún cubre de la estancia: lo menor entre lo que debía la
	reserva al ponerle el monto y su importe en la moneda del hotel, menos lo que ya saldó (68J). Lo que sobra en Caja es
	esto menos lo que la cuenta debe todavía (`_loose_over`, y la ficha con `keeps`). Sin lo ya devuelto (`_given`)."""
	return max(0.0, round(min(flt(movement.stay_due), worth) - posted - _given_of_stay(movement, worth), 2))


def _said_with_the_card(room: str, res) -> bool:
	"""De una que sale (`res`) o salió con su tarjeta virtual sin cobrar, pagada por el huésped (94A): lo suyo ya lo dice su salida,
	a devolver después de la tarjeta. Contado aquí también, la última salida del grupo lo decía otra vez como sobrante de Caja."""
	from kamra.channel_payments import card_declined, left_uncharged, leaves_uncharged

	doc = frappe.get_doc("Reservation", room)
	return not card_declined(doc) and (left_uncharged(doc) or (room == res.name and leaves_uncharged(doc) > CENT))


def _not_from_caja(room: str, movements: list) -> float:
	"""De una habitación con tarjeta virtual que aún se le debe cobrar, lo que su salida pide fuera del dinero de Caja Mayor:
	la tarjeta (`card_due`) y, sin movimiento propio, también lo que falta de su huésped, que el de otra no salda
	(`_settle_with_another`)."""
	from kamra.checkout import settlement_position

	card = card_due(room)
	if card <= CENT:
		return 0.0
	if any(m.reservation == room for m in movements):
		return card
	owed = sum(max(0.0, flt(f["balance"]) - flt(f["company_part"])) for f in settlement_position(room)["folios"]
	           if f["reservation"] == room and f["folio_type"] == "Guest" and not f["city_ledger_company"])
	return round(max(card, owed), 2)


def _after_card(res, movements: list) -> list[dict]:
	"""Con tarjeta virtual, lo que se le devuelve al huésped después de cobrarla, de su dinero en Caja Mayor (D-HR-170/172):
	lo que pagó menos lo suyo, que el movimiento ya saldó (`_settle_own`), en la moneda en que lo pagó. Es la cifra de la
	ficha (`paid_outside_of`, `kamra.channel_payments.collection`); sin cotización, nada. En un grupo, nada: lo que sobra
	después de lo suyo va a la cuenta del grupo (`_settle_rest`, `pay_group`; D-HR-165) y lo que sobre al grupo lo dice la
	última en salir (`_left_over`): se decía también aquí y se contaba dos veces (HR-553m). Lo que trajo de más el que ES
	la tarjeta («Sí») sí, también en un grupo: vuelve a la tarjeta (`_card_left`)."""
	said = _card_left(res, movements)
	if res.get("group_booking"):
		return said
	own = [m for m in movements if m.reservation == res.name and pays_the_card(m) is False]
	if not own:
		return said
	got = paid_outside_of([res.name], ask=True).get(res.name) or {}
	left = round(flt(got.get("amount")), 2) if got.get("card") is False and got.get("amount") is not None else 0.0
	if left <= CENT:
		return said
	worth = _worth([m for m in own if m.payment_method != FROM_KAMRA])
	total = sum(amount for amount, _margin in worth.values())
	by = f"{_book()} {own[0].name}" if len(own) == 1 else _book()
	return said + [{"by": by, "after_card": _money_there(res.property, left, total, own) if total else _money(
		res.property, left, frappe.get_cached_value("Property", res.property, "currency")),
		"card_charged": card_due(res.name) <= CENT}]  # ya cobrada: la salida lo dice así (HR-553b)


def _card_left(res, movements: list) -> list[dict]:
	"""El movimiento de la reserva que ES la tarjeta virtual de la plataforma («Sí»), por más de lo que la tarjeta paga
	ahora (la estancia se acortó, antes de llegar o al salir antes): lo que trajo de más que lo que saldó en sus cuentas
	(`_settle_own`, la tarjeta entera y lo de la estancia; `_card_spent`) vuelve a la tarjeta, no al huésped. No lo decía
	nadie y se quedaba en Caja Mayor. También en un grupo: ese dinero no paga a las demás (`_card_money`); y saliendo antes
	de tiempo, que `_left_over` lo decía como un sobrante cualquiera, junto a lo que se le devuelve al huésped (revisión
	67C). De lo saldado, solo lo cobrado a la tarjeta, su parte (`card_due`): el IVA del residente que el «Sí» salda lo lleva
	dentro su cobro (D-HR-181, pregunta 4). Restado, volvía a la tarjeta ese IVA de menos (126,66 de 133,33, acortada a una
	noche; 68N-4) y no lo que la ficha de un grupo dice antes de abrir la salida. Ni vuelve el IVA que el cobro trajo además de esa
	parte (`_tax_inside`, 96A). Sin cotización, nada."""
	own = [m for m in movements if m.reservation == res.name and m.payment_method != FROM_KAMRA and pays_the_card(m) is True]
	worth = _worth(own) if own else {}
	if not own or len(worth) < len(own):
		return []
	used = sum(_card_spent(m, card=True) for m in own)
	# y la de otra del grupo que va en ese importe y aún no se apuntó en su cuenta (`_cards_in`)
	used += sum(card_due(n) for n, m in _cards_in(res.get("group_booking"), movements).items() if m.reservation == res.name)
	total = sum(amount for amount, _margin in worth.values())
	left = round(total - used - sum(_tax_inside(m, worth[m.name][0]) for m in own), 2)
	if left <= ROUNDING + sum(amount * (margin - 1) for amount, margin in worth.values()):
		return []
	by = f"{_book()} {own[0].name}" if len(own) == 1 else _book()
	return [{"by": by, "card_back": _money_there(res.property, left, total, own)}]


def _tax_inside(movement, amount: float) -> float:
	"""Del cobro a la tarjeta virtual («Sí», `amount`), el IVA del residente que lleva dentro (D-HR-181, pregunta 4): lo que pasa de lo
	que cargó la plataforma por las habitaciones que paga, hasta ese IVA. 1.155 por una de 1.050 decía que 105 volvían a la tarjeta
	(96A). Contra lo que cargó entonces, no lo que la tarjeta paga hoy: de una que se acortó después volvía de menos (68N-4). Una
	cancelada o no presentada no lleva IVA dentro, y sin la cifra de la plataforma no se sabe: vuelve todo."""
	from kamra.channel_payments import _nets_commission, _platform_total_sold
	from kamra.reads import stay_doc

	group = frappe.db.get_value("Reservation", movement.reservation, "group_booking")
	charged = tax = 0.0
	for name in {movement.reservation, *(n for n, m in _cards_said(group).items() if m.name == movement.name)}:
		res = stay_doc(name)
		sent = _platform_total_sold(res)
		if not sent:
			return 0.0
		# si la plataforma la acortó después, su cifra de ahora no es la que cargó
		total, its_tax = _was_then(name, _collected_at(movement))
		share = 1 - (flt(res.commission_amount) / sent if _nets_commission(res) else 0.0)
		charged += max(sent, total - its_tax) * share
		tax += 0.0 if res.status in ENDED else flt(res.tax_amount)
	return round(max(0.0, min(amount - charged, tax)), 2)


def _in_credit(rooms: list) -> list[tuple[str, float]]:
	"""[(huésped, importe)] de las habitaciones que ya salieron y cuya cuenta sigue a favor: Kamra le devuelve a la principal
	su seña cuando la cuenta del grupo deja de necesitarla. Ya va en lo que sobra: si se devuelve desde allí, no otra vez."""
	gone = frappe.get_all("Reservation", filters={"name": ("in", rooms), "status": GONE}, fields=["name", "guest_name"],
	                      order_by="creation asc, name asc")
	credit = {room.name: -sum(flt(balance) for balance in frappe.get_all("Folio", filters={
		"reservation": room.name, "folio_type": "Guest", "balance": ("<", -CENT)}, pluck="balance")) for room in gone}
	return [(room.guest_name, round(credit[room.name], 2)) for room in gone if credit[room.name]]


def _money_there(property: str, left: float, total: float, movements: list) -> str:
	"""`left` en la moneda en que se cobró en Caja (si hubo dos, en la del hotel), escrito como los demás importes del
	diálogo."""
	currency = frappe.get_cached_value("Property", property, "currency")
	paid_in = {m.currency for m in movements}
	if len(paid_in) == 1 and paid_in != {currency}:
		currency, left = paid_in.pop(), left * sum(flt(m.amount) for m in movements) / total
	return _money(property, left, currency)


def _money(property: str, amount: float, currency: str) -> str:
	"""Un importe escrito como los demás del diálogo de salida («US$300,00»)."""
	from kamra.localization import Amount, money_locale
	from kamra_uy.notifications.formato import PREFIJO

	return f"{PREFIJO.get(currency, currency).strip()}{Amount(amount, money_locale(property)):,.2f}"


def _collected_at(movement):
	"""Cuándo se puso el importe que tiene el movimiento: al crearlo o en su último cambio de monto."""
	return _amount_set(movement)[0]


def _amount_set(movement) -> tuple:
	"""(cuándo se puso el importe que tiene el movimiento; la cifra que había enseñado la hoja con el de antes, si ahí cambió)."""
	from kamra_uy.caja.api import _plain  # el registro guarda los importes con formato

	for v in frappe.get_all("Version", filters={"ref_doctype": DOCTYPE, "docname": movement.name},
	                        fields=["creation", "data"], order_by="creation desc, name desc"):
		was = {field: old for field, old, _new in json.loads(v.data or "{}").get("changed") or []}
		if "amount" in was or "currency" in was:
			return get_datetime(v.creation), flt(_plain("paid_before", was.get("paid_before")))
	return get_datetime(frappe.db.get_value(DOCTYPE, movement.name, "creation")), 0.0


def _was_worth(movement, amount: float) -> bool:
	"""¿Un movimiento guardado tuvo antes ese monto, en la moneda que tiene ahora?"""
	from kamra_uy.caja.api import _plain

	for data in frappe.get_all("Version", filters={"ref_doctype": DOCTYPE, "docname": movement.name}, pluck="data",
	                           order_by="creation desc, name desc"):
		was = {field: old for field, old, _new in json.loads(data or "{}").get("changed") or []}
		if "currency" in was:
			return False
		if "amount" in was and abs(flt(_plain("amount", was["amount"])) - amount) < CENT:
			return True
	return False


def _later(rows: list, at) -> set:
	"""Las líneas de una cuenta que se apuntaron después de ese momento: lo dice su primer asiento en el libro (`first_booked`)."""
	return {name for name, booked in first_booked(rows).items() if booked > at}


def first_booked(rows: list) -> dict:
	"""{línea de una cuenta: cuándo se apuntó}, la hora de su primer asiento en el libro (la fecha de creación de la línea es
	la de la cuenta). El check-in apunta otro asiento al pasar un anticipo a la cuenta: con él, lo cobrado antes de llegar
	parecía cobrado después del importe del movimiento (70D)."""
	first: dict = {}
	for e in frappe.get_all("Folio Ledger Entry", filters={"source_name": ("in", rows or [""])},
	                        fields=["source_name", "creation"], order_by="creation asc"):
		first.setdefault(e.source_name, e.creation)
	return first


def _priced_then(room: str, at) -> float | None:
	"""De una habitación de un grupo, lo que costaba en ese momento si después recepción le puso otro precio (por noches, por el
	total o al cambiar de habitación) antes que otras fechas; None si no. Con el precio de ahora, un importe sin respuesta que
	era justo lo que faltaba dejaba de parecerlo, y se pedía otra vez el anticipo (73D)."""
	from kamra_uy.caja.api import _plain

	for log in frappe.get_all("Agent Action Log", filters={"reference_name": room, "creation": (">", at), "action_type": (
			"in", ("amend_stay", "set_night_prices", "set_stay_total", "room_move", "change_party"))}, order_by="creation asc",
			fields=["action_type", "creation", "rationale"]):
		if log.action_type == "amend_stay":
			return None  # lo dice su nota (`_booked_then`)
		if log.action_type == "room_move" and " · re-priced " not in (log.rationale or ""):
			continue
		for data in frappe.get_all("Version", filters=[
				["ref_doctype", "=", "Reservation"], ["docname", "=", room], ["creation", ">", at],
				["creation", "<=", log.creation]], order_by="creation desc", pluck="data"):
			was = {field: old for field, old, _new in json.loads(data or "{}").get("changed") or []}
			if "amount_after_tax" in was:
				return flt(_plain("amount", was["amount_after_tax"]))
	return None


def _booked_then(room: str, at, priced: bool = False) -> tuple[float, float]:
	"""(lo que costaba la estancia en ese momento, antes de los cambios de fechas que guarda el registro de Kamra; los
	extras que ya tenía cargados en su cuenta). De una que no vino, solo su cargo. Lo que cuesta es su total y lo que la
	cuenta cobra aparte de él (kamra.folio.beyond_total: el huésped de más de una venta de plataforma, la limpieza y las
	mascotas, y su IVA), como en la ficha (HR-504). Con `priced`, también antes de que recepción le pusiera otro precio."""
	from kamra.folio import _charged_apart, beyond_total

	changes = frappe.get_all("Agent Action Log", filters={
		"action_type": "amend_stay", "reference_name": room, "creation": (">", at)},
		order_by="creation asc", limit=1, pluck="rationale")
	total = re.search(r"total ([\d,]+\.\d\d) →", changes[0]) if changes else None
	extras = _extras_then("f.reservation = %s AND f.folio_type = 'Guest'", room, at)
	booking = frappe.db.get_value("Reservation", room, [
		"name", "status", "property", "amount_after_tax", "over_capacity_charge", "pets", "quote_snapshot"], as_dict=True)
	if booking.status in ENDED:
		return 0.0, extras
	if priced and at and (was := _priced_then(room, at)) is not None:
		return was + beyond_total(booking), extras
	if not total:
		return flt(booking.amount_after_tax) + beyond_total(booking), extras
	then = flt(total[1].replace(",", ""))
	return then + (_beyond_then(room, changes[0], then) if _charged_apart(booking) else 0.0), extras


def _beyond_then(room: str, change: str, total: float) -> float:
	"""Lo que la cuenta cobraba aparte del total con las fechas de antes de ese cambio (`change`, la nota del registro:
	«entrada→salida → entrada→salida; total …»), y ese total. La de precio entero guarda las noches que dejó; si falta
	alguna (la de precio de Kamra las vuelve a cotizar), lo de ahora: ahí lo aparte no va por noches (el IVA de la
	limpieza y las mascotas)."""
	from frappe.utils import date_diff

	from kamra.folio import beyond_total

	booking = frappe.get_doc("Reservation", room)
	now = beyond_total(booking)
	dates = re.match(r"(\d{4}-\d\d-\d\d)→(\d{4}-\d\d-\d\d) → ", change)
	if not dates:
		return now
	booking.check_in_date, booking.check_out_date = dates[1], dates[2]
	if len(booking.stay_night_rows()) != max(1, date_diff(dates[2], dates[1])):
		return now
	booking.amount_after_tax = total
	return beyond_total(booking)


def _extras_then(where: str, value: str, at) -> float:
	from kamra.folio import IN_BOOKING_TOTAL, NOT_VOIDED

	rows = frappe.db.sql(f"""SELECT fc.name, fc.total FROM `tabFolio Charge` fc JOIN `tabFolio` f ON f.name = fc.parent
		WHERE {where} AND fc.charge_type != 'Early Departure' AND NOT {IN_BOOKING_TOTAL} AND {NOT_VOIDED}""", value)
	later = _later([name for name, _total in rows], at)
	return sum(flt(total) for name, total in rows if name not in later)


def seems_included(room: str, amount: float, margin: float, position, bill: str | None, at, guests: bool = False) -> bool | None:
	"""Si un importe puesto en ese momento parece incluir lo cobrado antes en Kamra: lo que la hoja propone, y lo que vale
	para un movimiento sin respuesta. None si no cuadra con nada: va dentro, como siempre. Sí, salvo que sea justo lo que faltaba entonces (hasta 1 dólar; en pesos, además, el
	margen del cambio), con los extras o sin ellos: de esa habitación, de la cuenta del grupo o de todo el grupo; o solo sus
	extras, si sus noches van en la cuenta del grupo. Si algo lo cobró una plataforma, solo se mira su habitación: el
	movimiento puede ser solo para facturar. Con `guests`, el importe es solo lo del huésped, y se compara con lo suyo: lo que
	pagó él y lo que cuesta cada una sin la venta de la plataforma (D-HR-231)."""
	rooms = list(position.rooms) if position else [room]
	apart = {n: _paid_apart(n, bill if position and n == position.main_name else None, at, guests=guests) for n in rooms}
	then = {n: _booked_then(n, at, priced=bool(position)) for n in rooms}
	if guests:
		from kamra.channel_payments import _platform_took
		from kamra.reads import stay_doc

		then.update({n: (max(0.0, round(then[n][0] - flt(_platform_took(stay_doc(n))), 2)), then[n][1]) for n in rooms
		             if stay_doc(n).get("ota_collect") == PLATFORM})
	on_bill = set(position.covered) if position else set()
	if position and position.on_credit:  # las noches que debe una empresa a crédito no las paga el huésped
		then.update({n: (0.0, then[n][1]) for n in on_bill})
	mine, platform, _late = apart[room]

	def is_(x: float) -> bool:
		return x > CENT and x / margin - ROUNDING <= amount <= x * margin + ROUNDING

	everyone = sum(paid[0] for paid in apart.values())
	of_the_bill = _extras_then("f.name = %s", bill, at) if bill else 0.0
	for extras in (1, 0):
		costs = [(then[room][0] + then[room][1] * extras, mine)]
		if position and not platform:
			nights = sum(then[n][0] for n in on_bill) + of_the_bill * extras
			costs += [(nights, everyone), (sum(price + own * extras for price, own in then.values()) + of_the_bill * extras, everyone)]
			# lo de cada una paga antes sus extras
			costs.append((nights, sum(max(0.0, apart[n][0] - then[n][1]) for n in rooms)))
		if any(is_(cost) for cost, _paid in costs):
			return True
		if any(is_(cost - paid) for cost, paid in costs):
			return False
	if any(is_(x) for x in _guests_part_left(room, rooms, then, bill if position else None, position, at)):
		return False  # justo lo que le faltaba al huésped de lo suyo, con tarjeta virtual (94A)
	if platform and 0 < amount * margin < mine / 2 and frappe.db.get_value("Reservation", room, "ota_collect") == PLATFORM:
		return False  # mucho menos que la venta que cobró la plataforma: es dinero del huésped (`_guests_own`)
	return False if position and not platform and room in on_bill and not position.on_credit and is_(then[room][1]) else None


def _guests_part_left(room: str, rooms: list, then: dict, bill: str | None, position, at) -> list[float]:
	"""Con tarjeta virtual, lo que al huésped le faltaba de lo suyo en ese momento (el IVA de su documento, los extras; lo demás
	lo paga la tarjeta): de esa habitación y, si ninguna la cobra la plataforma, de todo el grupo; con los extras o sin ellos.
	Contado con la estancia entera, la mitad del IVA pagada en la cuenta y la otra en Caja no cuadraba con nada: la hoja
	proponía «Sí, lo incluye» y se le volvía a pedir (52,50). [] en una sin tarjeta virtual."""
	from kamra.channel_payments import _card_pays
	from kamra.reads import stay_doc

	stays = {n: stay_doc(n) for n in rooms}
	if stays[room].get("ota_collect") != VIRTUAL_CARD:
		return []

	def left(n: str, extras: int) -> float:
		card = stays[n].get("ota_collect") == VIRTUAL_CARD
		rows = [p for p in apart_rows(n, bill if position and n == position.main_name else None) if not card or not (
			p.mode == "OTA Prepaid" or (p.idempotency_key or "").startswith(VIRTUAL_CARD_KEY))]
		later = _later([p.name for p in rows], at) if at else set()
		cost = then[n][0] + then[n][1] * extras - (_card_pays(stays[n]) if card else 0.0)
		return round(cost - sum(flt(p.amount) for p in rows if p.name not in later), 2)

	whole = len(rooms) > 1 and not any(r.get("ota_collect") == PLATFORM for r in stays.values())
	return [x for extras in (1, 0) for x in (
		left(room, extras), *([sum(max(0.0, left(n, extras)) for n in rooms)] if whole else []))]


def _caja_settles(property: str) -> bool:
	"""Lo que el diálogo lee en `property_locale` para llamar a `settle_for_checkout`."""
	from kamra.localization import pack_for

	locale = getattr(pack_for(property), "locale", None)
	return bool(locale and (locale(frappe.get_cached_doc("Property", property)) or {}).get("caja_settles"))


def _settle_stay(res) -> list[str]:
	"""El saldo de una reserva alojada antes de su check-out, del diálogo o del automático."""
	if res.status != STAY:
		return []
	if _its_day(res):
		# lo que hará check_out un momento después (_assert_settled): la noche que la auditoría aún no publicó entra
		# en el folio antes de saldar, también de madrugada, antes del cierre (90A). Si sale antes de tiempo, la publica y la salda la propia salida: before_check_out
		from kamra.folio import post_remaining_nights

		post_remaining_nights(res)
		return settle(res, nights_in=True)
	return settle(res) + _tax_with_its_card(res)


def _tax_with_its_card(res) -> list[str]:
	"""Se va antes de su día y su movimiento ES la tarjeta virtual («Sí»): lo que ese movimiento salda además de la tarjeta,
	el IVA del documento de lo que vendió la plataforma (D-HR-181), junto con ella al abrir la salida, como el día previsto.
	Las noches que faltan las publica la propia salida, así que esperaba hasta entonces: al devolver, el grupo repartía el
	dinero del huésped con ese IVA todavía por pagar y, pagado luego, la hoja pedía devolver otra vez (70 y después 20, con
	70 en la ficha y el día previsto; 220 y después 10; 72A). El importe es el que saldaría la salida: se prueba, con las
	noches publicadas, y se deshace."""
	from kamra.checkout import _NoTrace, settlement_position
	from kamra.folio import post_remaining_nights

	if res.get("ota_collect") != VIRTUAL_CARD or not _leaves_early(res):
		return []
	movements = _movements(res)
	own = next((m for m in movements if m.reservation == res.name), None) or _card_of_another(res.name, res.get("group_booking"), movements)
	if not own or pays_the_card(own) is not True:
		return []
	keep = {f["name"]: flt(f["balance"]) - flt(f["company_part"]) for f in settlement_position(res.name)["folios"]
	        if flt(f["balance"]) > CENT}
	with _NoTrace("caja_tax"):
		post_remaining_nights(frappe.get_doc("Reservation", res.name))
		waits = [(p.parent, flt(p.amount)) for p in frappe.get_all("Folio Payment", filters={
			"name": ("in", _settle_own(res, own, keep) or [""])}, fields=["parent", "amount"], order_by="creation asc, idx asc")]
	return [line for folio, amount in waits if (line := _settle_folio(folio, own, amount=amount))]
