"""Caja Mayor: el movimiento salda en el folio de Kamra lo que quede pendiente (HR-490; D-HR-153; kickoff D-SC-2 B). En un
grupo, la cuenta de todos solo hasta donde alcance lo pagado (HR-508 y HR-510; D-HR-165).

Lo que recepción cobró fuera de Kamra está en el movimiento de caja de la reserva (HR-484). Para que el check-out de
Kamra no frene a una reserva que ya pagó, el movimiento salda el SALDO pendiente del folio (no su importe: lo que ya
cobró Mercado Pago no se repite), con el patrón de `kamra.channel_payments.post_platform_payment` (R5): una línea
`Payment` sin caja, sin PIN y sin asiento de caja, con su crédito en el libro Guest (`record_payment_ledger`), así
folio y libro cuadran.

- Cuándo: al abrir el diálogo de check-out (`settle_for_checkout`, que el diálogo llama antes de cargar
  `checkout_context` si `property_locale` trae `caja_settles`; desde el día de la salida prevista, con las noches que
  falten ya publicadas, como hace el check-out), antes del check-out automático (`before_auto_check_out`, gancho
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
from frappe.utils import flt, get_datetime, getdate, now_datetime

from kamra.authz import assert_property_access, require_perm
from kamra.channel_payments import VIRTUAL_CARD, VIRTUAL_CARD_KEY, card_due, follow_card
from kamra.lost_race import LOST, retry_lost_race, stay_property
from kamra_uy.caja.rules import DOCTYPE, FROM_KAMRA, GUESTS_OWN, NO, YES, live_invoice, mismatch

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


def settle(reservation, keep: dict | None = None) -> list[str]:
	"""Salda con el movimiento de la reserva lo que quede pendiente en sus folios del lado del huésped y, en un grupo, con
	los de las demás habitaciones y el suyo lo que alcancen. `keep`, {folio: lo que de sus propias cuentas se le sigue
	pidiendo}. Devuelve las líneas `Folio Payment` apuntadas (vacía si no había nada que saldar). No confirma: lo hace
	quien la llama."""
	from kamra import group_money

	res = reservation if not isinstance(reservation, str) else frappe.get_doc("Reservation", reservation)
	if res.status not in SETTLES:
		return []  # antes de la llegada (o ya salida): nada
	movements = _movements(res)
	own = next((m for m in movements if m.reservation == res.name), None)
	if not res.get("group_booking"):
		return _settle_own(res, own, keep) if own else []
	if not movements or not (own or res.status == STAY):
		return []
	for m in movements:
		if m.recheck_group:  # se corrigió y, sin cotización, lo que pagó de más sigue sin quitar (HR-517)
			give_back(frappe._dict(name=m.reservation, group_booking=res.group_booking))
	gone = [m for m in movements if m is not own and m.status == GONE]
	worth = _worth([own, *gone]) if own else {}  # antes de bloquear: puede preguntar al BCU
	lines = pay_group(res.group_booking, gone) if res.status == STAY else []
	if own:
		_lock_group(res.group_booking)
		if not _waits_answer(res, own):  # sin contestar si fue la tarjeta virtual, nada (HR-553h)
			lines += _settle_own(res, own, keep, worth)
			if _own_left(res, own, worth) is not None:  # lo que subió después y no cubre, con lo que les sobra a los de las demás
				lines += _settle_with_another(res, [m for m in movements if m is not own], own)
			lines += _settle_rest(res, own, gone, worth, nights_in=keep is not None)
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
		"collection_date", "includes_paid", "paid_before", "recheck_group", "stay_due", "stay_due_set",
		"given_back", "invoice_amount", "invoice_credited", "invoice_currency", "invoice_apart", "invoice_cfe"])
	for row in rows:
		row.status = rooms[row.reservation]
	return rows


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
		line = _settle_folio(folio["name"], movement, part, upto=_own_left(res, movement, worth))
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
	return max(0.0, round(flt(movement.stay_due) - _posted(movement), 2))


def _own_left(res, movement, worth: dict | None = None) -> float | None:
	"""Lo que el movimiento puede saldar todavía de las cuentas de su propia habitación. Suelta, `_loose_left`. En un grupo, si
	la habitación paga sus noches: lo que debía de lo suyo al ponerle el monto (`stay_due`), sin mirar el importe, o lo que le
	quede de su importe, si es más (D-HR-165). Lo que la cuenta suba después por encima de eso se pide (73D: 330 en Caja, el
	precio a 422,21 y salía debiendo 92,21). `worth`, el de `_worth`; sin la cotización, solo lo primero. None, todo."""
	if not res.get("group_booking"):
		return _loose_left(res, movement)
	if res.get("ota_collect") == VIRTUAL_CARD or not movement.get("stay_due_set"):
		return None
	left = flt(movement.stay_due) - _posted(movement, res.name)
	if movement.payment_method != FROM_KAMRA and movement.name in (worth or {}):
		amount, margin = worth[movement.name]
		left = max(left, amount - _posted(movement) - _included(movement, res.group_booking, amount, margin))
	return max(0.0, round(left, 2))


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
		"name", "status", "ota_collect", "group_booking", "booked_check_out_date"])}
	others = paid_outside_of([n for n in rooms if n != res.name])
	shared = max(0.0, flt(money.get("group_share"))) + max(0.0, flt(money.get("group_part")))
	theirs = _outside_in_groups({res.name: money}, rooms, others, _OUTSIDE_COUNTS).get(res.name) or 0.0
	return max(0.0, round(flt(money.get("due")) - shared - max(0.0, theirs - shared), 2))


def note_stay_due(movement) -> None:
	"""Al ponerle el monto (o la moneda, o la reserva) a un movimiento, ya confirmado: lo que su reserva debía de lo suyo
	entonces fuera de Caja Mayor (`_own_due`), más lo que este movimiento ya le había
	saldado. Se mira después de confirmar el guardado, porque la cuenta de una alojada prueba la salida y la deshace (como
	`api._read_saved`); si no se puede, queda sin ella y el movimiento salda todo lo pendiente, como antes. De una de un
	grupo que paga sus noches, con tarjeta virtual, ya salida, cancelada o no presentada, nada: su importe y sus reglas
	mandan."""

	res = frappe.db.get_value("Reservation", movement.reservation, [
		"name", "status", "group_booking", "ota_collect"], as_dict=True)
	if not res or res.ota_collect == VIRTUAL_CARD or res.status in (GONE, *ENDED):
		return
	try:
		due = _own_due(res)
		if due is None:
			return
		frappe.db.set_value(DOCTYPE, movement.name, {
			"stay_due": round(flt(due) + _posted(movement, res.name if res.group_booking else None), 2), "stay_due_set": 1}, update_modified=False)
		frappe.db.commit()
	except LOST:
		frappe.db.rollback()  # otra salida o un guardado a la vez: sin la cifra, como antes
	except Exception:
		from kamra.privacy import guest_traceback

		frappe.db.rollback()
		frappe.log_error(title="kamra_uy: lo que debía la reserva al poner el monto, sin guardar",
		                 message=guest_traceback(movement))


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
	waits = flt(position["refund_due"]) > 0 and not nights_in and _leaves_early(res)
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
	lines = []
	for movement in movements:
		bill, lacks = _group_lacks(group)
		if not bill or lacks <= CENT:
			break
		if movement.name not in worth:
			continue
		amount, margin = worth[movement.name]
		left = _left(movement, group, amount, margin)
		line = _settle_folio(bill, movement, amount=lacks if left * margin >= lacks else left)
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


def _given(movement, amount: float) -> float:
	"""De un movimiento con dinero del huésped («No») de una con tarjeta virtual, lo que ya se le devolvió (`given_back`), en la
	moneda de la Property (`amount`, su importe en ella): ya no paga nada del grupo, como lo cuentan las pantallas
	(`paid_outside_of`). Sin quitarlo, la salida pagaba la cuenta del grupo con dinero que ya no estaba (73D)."""
	if not flt(movement.amount) or pays_the_card(movement) is not False \
			or frappe.db.get_value("Reservation", movement.reservation, "ota_collect") != VIRTUAL_CARD:
		return 0.0
	return round(given_back(movement) * amount / flt(movement.amount), 2)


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


def give_back(res) -> None:
	"""Lo que el movimiento de esta habitación pagó por el grupo y, con el importe o la respuesta que tiene ahora, no le
	alcanzaba: a la cuenta del grupo o, en la suya, a otra habitación (HR-521). Todo se quita de la del grupo, que es la que se le
	pide a la última en salir; si hay una empresa, solo lo que pagó en ella. Lo que saldó de cuentas propias no, que esas se saldan
	sin mirar el importe. Una vez mirado, quita la marca de corregido (`recheck_group`); sin cotización no se puede mirar, y la
	deja para la próxima."""
	movement = next(m for m in _movements(res) if m.reservation == res.name)
	worth = _worth([movement]).get(movement.name)  # antes de bloquear: puede preguntar al BCU
	if not worth:
		return
	position, bill = _group_bill(res.group_booking)
	if bill:
		_lock_group(res.group_booking)
	if movement.recheck_group:
		frappe.db.set_value(DOCTYPE, movement.name, "recheck_group", 0, update_modified=False)
	if not bill:
		return
	own = frappe.get_all("Folio", filters={"reservation": res.name, "folio_type": ("!=", "Group")}, pluck="name")
	paid = sum(flt(p.amount) for p in frappe.get_all("Folio Payment", filters={
		"idempotency_key": ("like", f"{KEY}{movement.name}:%")}, fields=["parent", "amount"])
		if p.parent == bill or not (position.company or p.parent in own))
	amount, margin = worth
	over = -_left(movement, res.group_booking, amount, margin)
	if paid > CENT and over > amount * (margin - 1) + ROUNDING:
		_settle_folio(bill, movement, amount=-min(paid, over), back=True)


def _settle_with_another(res, movements: list, own=None) -> list[str]:
	"""Una habitación sin movimiento, con el de otra del grupo que está alojada o ya salió: hasta donde le alcance a ese, sin lo
	que debe su habitación, lo que falta de la cuenta del grupo y lo pagado aparte que ya incluye. Lo demás se le pide (HR-515b).
	Aquí sin el margen del cambio: un extra pequeño cabría en él y quedaría perdonado sin que nadie lo pagara. El que ES la
	tarjeta virtual de otra («Sí», `_card_money`), nunca: es dinero de la plataforma. Y con `own`, el suyo, lo que subió
	después y él no cubre (`_own_left`). Lo que así les falta a otras con el suyo va antes, como en las pantallas (73D)."""
	from kamra.api import stay_account
	from kamra.checkout import settlement_position

	if res.get("ota_collect") == VIRTUAL_CARD and card_due(res.name) > CENT:
		return []  # esa parte es de la tarjeta de la plataforma
	waiting = [m for m in movements if m.stay_due_set and m.status not in (GONE, *ENDED) and (not own or m.reservation < res.name)]
	movements = [m for m in movements if m.status in (STAY, GONE) and not _card_money(m)]
	worth = _worth(movements) if _owes(res, settlement_position(res.name)) else {}
	if not worth:
		return []
	short = 0.0
	for m, got in ((m, _worth([m])) for m in waiting):
		reach = _own_left(frappe._dict(name=m.reservation, group_booking=res.group_booking), m, got)
		short += max(0.0, flt((stay_account(m.reservation, with_group=False) or {}).get("due")) - reach)
	_lock_group(res.group_booking)
	owes = _owes(res, settlement_position(res.name))
	_bill, lacks = _group_lacks(res.group_booking)
	lines = []
	for movement in movements:
		account = stay_account(movement.reservation, with_group=False) if movement.name in worth else None
		if not account:
			continue
		amount, margin = worth[movement.name]
		left = amount - _posted(movement) - _owes_of_its_money(movement, account) - lacks \
			- _included(movement, res.group_booking, amount, margin) - _given(movement, amount)
		kept = min(short, max(0.0, left))
		short, left = short - kept, left - kept
		for folio, owed in owes.items():
			pays = max(0.0, round(min(owed, left), 2))
			lines.append(_settle_folio(folio, movement, amount=pays))
			owes[folio] -= pays
			left -= pays
	return [line for line in lines if line]


def _refund_due(res, position: dict) -> float:
	"""Lo que se le debe al huésped. Si se va antes, con las noches que publicará la salida ya en su cuenta (se prueba y se
	deshace): el dinero que las espera no sobra, ni en su cuenta ni en la del grupo (HR-511c). Si alguna del grupo se fue
	antes, sin lo que sobra en la cuenta del grupo: son las noches que Caja le pagó antes de acortarla (HR-511), y no quitan
	que lo de esta habitación también esté pagado."""
	from kamra.checkout import _NoTrace, settlement_position
	from kamra.folio import post_remaining_nights

	if flt(position["refund_due"]) > 0 and flt(position["owed"]) > CENT and _leaves_early(res):
		with _NoTrace("caja_nights"):
			post_remaining_nights(frappe.get_doc("Reservation", res.name))
			position = settlement_position(res.name)
	due = flt(position["refund_due"])
	if due > 0 and _someone_left_early(res.get("group_booking")):
		due += sum(min(0.0, flt(f["balance"])) for f in position["folios"] if f["folio_type"] == "Group")
	return round(due, 2)


def _leaves_early(res) -> bool:
	"""Alojada y se va antes de lo previsto: las noches que falten las publica y las salda la salida (`before_check_out`)."""
	from kamra.business_date import hotel_today

	return res.status == STAY and bool(
		res.get("booked_check_out_date") or getdate(hotel_today(res.property)) < getdate(res.check_out_date))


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
	mañanas tras un feriado). Sin ninguna, el movimiento falta. La factura solo cuenta con la suya (`only_own_rate`)."""
	from kamra_uy.fiscal import fx

	out, waiting, last = {}, set(), {}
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
		out[m.name] = (round(flt(m.amount) / rate if home == "USD" else flt(m.amount) * rate, 2), FX_MARGIN)
	for property, on in waiting:
		if on:
			fx.fetch_later(property, "USD", on)
	return out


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


def _included(movement, group: str | None, amount: float, margin: float) -> float:
	"""Lo cobrado en Kamra que el importe de un movimiento ya incluye, para restárselo una vez (HR-512): lo de antes de
	ponerle ese importe, si recepción dijo «Sí» (`includes_paid`; con el medio Saldo MP, siempre) o, sin respuesta, si lo
	parece (`seems_included`). Lo cobrado después es dinero aparte, menos, en un grupo, lo de la plataforma: su línea y su
	comisión llegan al alojarse o al saldar, y el importe es el de la venta entera."""
	room, (position, bill) = movement.reservation, _group_bill(group)
	at = None if movement.payment_method == FROM_KAMRA else _collected_at(movement)
	before, _platform, late = _paid_apart(room, bill if position and room == position.main_name else None, at)
	if late and pays_the_card(movement) is False \
			and frappe.db.get_value("Reservation", room, "ota_collect") == VIRTUAL_CARD:
		# dinero del huésped («No») de una con tarjeta virtual: la tarjeta cobrada después no va en él (HR-553m: en un grupo,
		# se restaba de su dinero y lo dejaba en negativo: ni pagaba lo suyo ni le sobraba nada al grupo)
		late = 0.0
	says = YES if at is None else movement.includes_paid
	if says == YES and at:
		before = flt(movement.paid_before) or before  # la cifra que vio quien contestó, no lo que entró entre medias
	if before > CENT and (says == YES if says else seems_included(room, amount, margin, position, bill, at) is not False):
		return round(before + late, 2) if group else before
	return late if group else 0.0


def asks_includes(res, values: dict) -> dict | None:
	"""Lo que la hoja pregunta en una habitación de un grupo (HR-512): cuánto se cobró en Kamra antes de ponerle ese importe al
	movimiento y la respuesta que se propone (None sin importe o sin moneda); sin nada cobrado, 0 y «No». Con el importe que ya
	tenía, lo que vio quien contestó o, sin respuesta, hasta que se le puso; con otro, hasta ahora, y lo que ya incluía (`earlier`)
	si es menos: si se contestó «Sí»; si no, se ofrece igual lo que enseñó la hoja con el importe de antes, por si se contestó mal
	(HR-521). Si el importe nuevo no cuadra con nada, se propone lo que se contestó para el de antes."""
	if not res.group_booking:
		return None
	saved = next((m for m in _movements(res) if m.reservation == res.name), None)
	movement = frappe._dict(values, name=saved.name if saved else "", property=res.property, reservation=res.name)
	same = saved and flt(saved.amount, 2) == flt(movement.amount, 2) and saved.currency == movement.currency
	at, shown = _amount_set(saved) if same else (now_datetime(), flt(saved.paid_before) if saved else 0.0)
	position, bill = _group_bill(res.group_booking)
	paid = _paid_apart(res.name, bill if res.name == position.main_name else None, at)[0]
	if same:
		paid = flt(saved.paid_before) or paid
	if paid <= CENT:
		return {"paid": 0.0, "includes": NO}  # no pregunta, y lo que entre con la hoja abierta no va dentro (HR-515b)
	inside = bool(saved) and not same and saved.includes_paid == YES
	earlier = 0.0 if inside else shown
	if inside or (shown and not same):  # con lo que la plataforma puso después, que siempre va dentro
		earlier += _included(saved, res.group_booking, 0, 1)
	if not earlier or earlier >= paid - CENT:
		earlier = None
	if flt(movement.amount) <= 0 or not movement.currency:
		return {"paid": paid, "includes": None, "earlier": earlier}
	worth = _worth([movement]).get(movement.name)  # sin cotización no se compara: lo de siempre, que va dentro
	seems = seems_included(res.name, *worth, position, bill, at) if worth else None
	if seems is None:
		says = "earlier" if earlier and inside else (saved and saved.paid_before and saved.includes_paid) or YES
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
	if not position:
		return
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
	"""Los cobros y devoluciones de Kamra que cuenta `_paid_apart`, uno a uno: la factura los dice con su forma de pago."""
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


def _paid_apart(room: str, bill: str | None, until=None) -> tuple[float, bool, float]:
	"""(lo que se pagó en Kamra por una habitación fuera de Caja, menos lo devuelto; si algo es de la plataforma; 0): una seña,
	un enlace, el mostrador, lo que la plataforma puso o se quedó de comisión (`OTA Prepaid`) y lo que recepción le cobró a
	su tarjeta virtual. En su cuenta y, la
	principal, también en la del grupo (`bill`). Sin la fianza, ni lo que paga una empresa, ni lo que Kamra pasa de una
	cuenta a otra, ni lo devuelto de una línea de Caja: ese dinero ya se gastó. Con `until`, lo que se había pagado entonces,
	y lo tercero es lo que la plataforma puso después."""
	rows = apart_rows(room, bill)
	platform = {p.name for p in rows if p.mode == "OTA Prepaid" or (p.idempotency_key or "").startswith(VIRTUAL_CARD_KEY)}
	later = _later([p.name for p in rows], until) if until else set()

	def total(names) -> float:
		return round(sum(flt(p.amount) for p in rows if p.name in names), 2)

	then = {p.name for p in rows} - later
	return total(then), bool(platform & then), total(platform & later)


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
	elif doc.status in ENDED and before.status not in ENDED:
		_after_change(doc, settle_ended, "kamra_uy: la penalidad sin saldar por Caja Mayor")
		_after_change(doc, tell_left_over, LEFT_TITLE)


def after_no_show(reservation: str) -> None:
	"""Gancho `kamra_after_no_show` (HR-548): el No Show de la auditoría o del cierre del día se escribe sin los ganchos de
	la reserva, con su penalidad ya cargada; aquí, lo mismo que `on_reservation_update` al pasar a No Show."""
	doc = frappe.get_doc("Reservation", reservation)
	_after_change(doc, settle_ended, "kamra_uy: la penalidad sin saldar por Caja Mayor")
	_after_change(doc, tell_left_over, LEFT_TITLE)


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
		return []
	lines = settle(res.name)
	if res.get("group_booking"):
		lines += pay_late(res)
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
	el Saldo MP son dinero del huésped (False); «Tarjeta» u «Otro» pueden ser la tarjeta cobrada en el POS (HR-507b), y lo
	dice recepción (`virtual_card`, HR-559; D-HR-169: Kamra pregunta, no adivina): «Sí», la tarjeta; «No», la del huésped;
	sin respuesta, None: hasta que se conteste, nada la marca y la tarjeta se sigue pidiendo (D-HR-170)."""
	if movement.payment_method in GUESTS_OWN:
		return False
	return {YES: True, NO: False}.get(movement.get("virtual_card"))


def _card_money(movement) -> bool:
	"""Si el movimiento ES la tarjeta virtual de la plataforma de su reserva («Sí»): ese dinero es de la plataforma y paga
	solo esa reserva. Lo que traiga de más que lo que saldó en ella vuelve a la tarjeta (`_card_left`): nunca paga otra
	habitación del grupo ni va a su bolsa. Pagaba la cuenta de otra y la tarjeta se quedaba sin lo suyo; y si el huésped
	había pagado aparte lo suyo, esa parte pagaba a la otra y luego se le devolvía: el mismo dinero dos veces (revisión 67C)."""
	return pays_the_card(movement) is True \
		and frappe.db.get_value("Reservation", movement.reservation, "ota_collect") == VIRTUAL_CARD


def _card_spent(movement, card: bool = False) -> float:
	"""Lo que el movimiento que ES la tarjeta («Sí») saldó en las cuentas, y lo de eso que ya se devolvió (en contra): todo
	salió de lo que trajo. Con `card`, de lo saldado solo lo cobrado a la tarjeta (sus líneas con la marca, `CARD_KEY`): lo
	demás que salda de la estancia, el IVA del residente de lo que vendió la plataforma, lo lleva dentro el cobro de la
	tarjeta (D-HR-181, pregunta 4) y no sale de su dinero (`_card_left`)."""
	rows = frappe.db.sql("""SELECT p.name, p.amount, p.idempotency_key FROM `tabFolio Payment` p
	                        WHERE p.parenttype = 'Folio' AND (p.idempotency_key LIKE %s OR p.idempotency_key LIKE %s)""",
	                     (f"{KEY}{movement.name}:%", f"{CARD_KEY}{movement.name}:%"), as_dict=True)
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
	from kamra_uy.caja.rules import fully_credited
	from kamra_uy.notifications.formato import PREFIJO

	rows = frappe.get_all(DOCTYPE, filters={"reservation": ("in", list(names) or [""]), "amount": (">", 0)}, fields=[
		"name", "property", "reservation", "amount", "currency", "payment_method", "virtual_card", "movement_date",
		"collection_date", "includes_paid", "paid_before", "given_back", "invoice_amount", "invoice_credited",
		"invoice_currency", "invoice_apart", "invoice_cfe", "stay_due", "stay_due_set"])
	if not rows:
		return {}
	stays = {r.name: r for r in frappe.get_all("Reservation", filters={"name": ("in", [m.reservation for m in rows])},
	                                          fields=["name", "status", "ota_collect", "group_booking"])}
	need = [m for m in rows if stays[m.reservation].group_booking or (
		stays[m.reservation].ota_collect == VIRTUAL_CARD and pays_the_card(m) is not True)]
	# suelta sin tarjeta, con lo que debía al poner el monto: salda eso y no más (`upto`, 68J; `_loose_left`)
	loose = [m for m in rows if m.stay_due_set and not stays[m.reservation].group_booking
	         and stays[m.reservation].ota_collect != VIRTUAL_CARD]
	# de una suelta que se canceló o no vino, lo que sobra se dice si antes ya sobraba: el precio bajó después de pagarla (73D);
	# con la factura anulada entera por su nota, ese dinero ya se devolvió
	over = _paid_over(ended) if (ended := [
		m.reservation for m in loose if stays[m.reservation].status in ENDED and not fully_credited(m)]) else set()
	quiet = {m.reservation for m in loose if stays[m.reservation].status in ENDED} - over
	# con la tarjeta cobrada en Caja («Sí»)
	yes = [m for m in rows if stays[m.reservation].ota_collect == VIRTUAL_CARD and pays_the_card(m) is True]
	# «Hoy» y la ficha: solo lo guardado
	worth = _worth([m for m in need + loose if m.payment_method != FROM_KAMRA], ask=ask)
	# su importe en la moneda de la Property, para lo que salda además de él (`written_amount`, 68N): solo lo guardado y
	# sin pedir nada, ni al fondo: solo se enseña
	shown = {**_worth([m for m in rows if m.name not in worth], ask=False, later=False), **worth}
	posted: dict = {}
	# de un «Sí», lo que saldó cobrado a la tarjeta y lo devuelto de sus líneas: lo que la salida resta de lo que trajo para
	# decir lo que vuelve a la tarjeta (`_card_spent`, `_card_left`); la ficha dice esa cifra (`card_unspent`, 68N-5)
	carded: dict = {}
	# de uno de un grupo, lo que saldó en cuentas de otras habitaciones y en la del grupo, que cuelga de la principal
	elsewhere: dict = {}
	at_home: dict = {}  # y lo que saldó en las propias de su habitación (`upto`, `_own_left`)
	lines: dict = {}
	if need or loose or yes:
		own = {m.reservation for m in need + loose + yes}
		groups = {stays[n].group_booking for n in own if stays[n].group_booking}
		for line, key, amount, account, kind in frappe.db.sql(
				"""SELECT p.name, p.idempotency_key, p.amount, f.reservation, f.folio_type FROM `tabFolio Payment` p
				   JOIN `tabFolio` f ON f.name = p.parent
				   WHERE p.parenttype = 'Folio' AND (f.reservation IN %s OR f.reservation IN (
				         SELECT r.name FROM `tabReservation` r WHERE r.group_booking IN %s))
				     AND (p.idempotency_key LIKE %s OR p.idempotency_key LIKE %s)""",
				(tuple(own), tuple(groups) or ("",), f"{KEY}%", f"{CARD_KEY}%")):
			name = key.removeprefix(CARD_KEY).removeprefix(KEY).split(":")[0]
			if kind != "Group":
				at_home[name, account] = at_home.get((name, account), 0.0) + flt(amount)
			if account not in own:
				elsewhere[name] = elsewhere.get(name, 0.0) + flt(amount)
				continue
			posted[name] = posted.get(name, 0.0) + flt(amount)
			lines[line] = name
			if key.startswith(CARD_KEY):
				carded[name] = carded.get(name, 0.0) + abs(flt(amount))
	said = {m.name for m in yes}  # una vez, no por cada línea: en «Hoy», líneas × «Sí» (revisión 68d)
	yes_lines = [line for line, name in lines.items() if name in said]
	for line, amount in frappe.get_all("Folio Payment", filters={"parenttype": "Folio", "refund_of": ("in", yes_lines)},
	                                   fields=["refund_of", "amount"], as_list=True) if yes_lines else ():
		carded[lines[line]] = carded.get(lines[line], 0.0) + abs(flt(amount))
	# lo que el huésped ya pagó de lo suyo: paga lo tecleado (HR-553k, `_settle_own`)
	cards = [m.reservation for m in yes]
	theirs = guest_paid_of(cards) if cards else {}
	out = {}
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
			got["card_unspent"] = round(money - carded.get(m.name, 0.0), 2)
			got["card_slack"] = round(ROUNDING + money * (margin - 1), 2)
			got.update(_card_paid_in(m.property, [m], money))  # y en la moneda en que se cobró, como la salida (revisión 68d)
		if live_invoice(m) and (billed := _invoiced(m, shown.get(m.name))):
			got["invoiced"] = billed
		if m in loose:
			got["upto"] = max(0.0, round(flt(m.stay_due) - posted.get(m.name, 0.0), 2))
			if m.payment_method != FROM_KAMRA and m.name in worth and m.reservation not in quiet:  # sin la cotización guardada, la ficha no lo dice
				money, margin = worth[m.name]
				got["keeps"] = _keeps(m, money, posted.get(m.name, 0.0))
				got["keeps_slack"] = round(ROUNDING + money * (margin - 1), 2)
		elif m.stay_due_set and stay.group_booking and stay.ota_collect != VIRTUAL_CARD:  # y en un grupo, de lo suyo (`_own_left`)
			got["upto"] = max(0.0, round(flt(m.stay_due) - at_home.get((m.name, m.reservation), 0.0), 2))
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
					got["settled"] = round(got["settled"] + included, 2)  # lo de Kamra que incluye: su importe ya lo saldó
				if elsewhere.get(m.name):
					got["elsewhere"] = round(elsewhere[m.name], 2)
				# el margen del cambio, del importe entero como la salida (`_settle_rest`, `_left_over`), menos lo que ya se usó de él
				got.update(amount=round(amount, 2), slack=ROUNDING + max(0.0, whole * (margin - 1) + min(0.0, amount))
				           if stay.group_booking else 0.0)
		out[m.reservation] = got  # uno por reserva: `reservation` es único en el movimiento
	return out


def _paid_over(names: list) -> set:
	"""De estas reservas sueltas con movimiento, canceladas o no presentadas, las que ya habían pagado de más: lo que debían al
	ponerle el monto (`stay_due`) pasa de lo que cuestan ahora menos lo cobrado en Kamra. Al cancelarse, lo que el hotel no se
	queda se sigue debiendo devolver, y nadie lo decía (73D)."""
	return set(frappe.db.sql_list(
		"""SELECT m.reservation FROM `tabUY Cash Movement` m JOIN `tabReservation` r ON r.name = m.reservation
		   LEFT JOIN `tabFolio` f ON f.reservation = r.name AND f.folio_type = 'Guest'
		   LEFT JOIN `tabFolio Payment` p ON p.parent = f.name AND p.parenttype = 'Folio' AND p.amount > 0
		     AND p.payment_kind != 'Security Deposit' AND IFNULL(p.idempotency_key, '') NOT LIKE %(caja)s
		   WHERE m.reservation IN %(names)s
		   GROUP BY m.reservation, m.stay_due, r.amount_after_tax, r.advance_paid
		   HAVING m.stay_due > IFNULL(r.amount_after_tax, 0) - IF(COUNT(f.name), IFNULL(SUM(p.amount), 0),
		     IFNULL(r.advance_paid, 0)) + %(cent)s""",
		{"names": tuple(names) or ("",), "caja": f"{KEY}%", "cent": CENT}))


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
		out["slack"] = round(ROUNDING + out["amount"] * (worth[1] - 1), 2)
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
	"""Lo ya devuelto al huésped de un movimiento, en su moneda: lo que apuntó recepción («Ya se le devolvió», HR-553b) o lo
	que acreditó la nota de crédito del administrador: si dicen la misma devolución, una vez; si no, las dos (`_together`).
	De la nota cuenta solo lo que el monto no bajó ya (la nota por la diferencia que deja el monto en lo vivo de la factura,
	`rules.mismatch`, ya no está en él) ni es de lo devuelto en Kamra (`beyond_amount`), y solo en la moneda del
	movimiento. Anulada la factura, lo apuntado al anularla (`given_at_the_end`)."""
	return round(min(flt(movement.amount), _together(movement, _noted(movement))), 2)


def _together(movement, noted: float) -> float:
	"""Lo devuelto al huésped entre lo apuntado con «Ya se le devolvió» y lo que dicen las notas de crédito (`noted`), en la
	moneda del movimiento. Lo apuntado ya cuenta las notas de antes. Las de después: si la factura se hizo con lo apuntado
	ya descontado, son otra devolución; si no, son su nota cuando llegan a eso (o a eso y más), y otra devolución cuando no
	llegan. Era siempre lo mayor de los dos: con 44 apuntados y otros 13,37 con su nota decía 44, y la salida dejaba de
	cobrar esos 13,37 (72A). Sin la hora en que se apuntó, lo mayor."""
	recorded = flt(movement.get("given_back"))
	if recorded <= CENT or noted <= CENT:
		return max(recorded, noted)
	on = movement.get("given_back_on") or frappe.db.get_value(DOCTYPE, movement.name, "given_back_on")  # una fila que no lo trae
	if not on:
		return max(recorded, noted)
	if _invoiced_after(movement, on):
		return recorded + noted
	before = min(noted, recorded, sum(n.hand if n.asked else n.amount for n in _live_notes(movement)
	                                  if get_datetime(n.creation) <= get_datetime(on)))
	new, left = noted - before, recorded - before - _parts_noted(movement)
	if new <= CENT:
		return max(recorded, noted)
	return recorded + (max(0.0, new - left) if _its_note(movement, new, left, recorded) else new)


def _parts_noted(movement) -> float:
	"""De lo apuntado con «Ya se le devolvió», lo que ya tiene su nota por partes (`note_question`, `recorded`): sin contarlo,
	otra devolución por el importe de lo apuntado se leía como su nota (73A)."""
	return round(sum(n.part for n in _live_notes(movement)), 2)


def _its_note(movement, noted: float, left: float, recorded: float) -> bool:
	"""Si una nota por `noted` es la de lo apuntado (`left`, lo que aún no la tiene; `recorded`, todo) o la de la última vez que
	se apuntó, aunque quede un poco corta (el cambio, el redondeo), y no otra devolución."""
	return noted >= left * 0.98 > 0 or any(abs(noted - (recorded - was)) <= noted * 0.02 for was in _recorded_before(movement))


def _recorded_before(movement) -> list[float]:
	"""Lo que decía «Ya se le devolvió» de un movimiento antes de cada vez que se apuntó más."""
	from kamra_uy.caja.api import _plain  # el registro guarda los importes con formato

	out = []
	for data in frappe.get_all("Version", filters={"ref_doctype": DOCTYPE, "docname": movement.name}, pluck="data"):
		out += [flt(_plain("amount", old)) for field, old, _new in json.loads(data or "{}").get("changed") or []
		        if field == "given_back"]
	return [was for was in out if was > CENT]


def _invoiced_after(movement, on) -> bool:
	"""Si la factura de ahora se hizo después de ese momento: va ya sin lo que se había apuntado como devuelto."""
	invoice = movement.get("invoice_cfe") or frappe.db.get_value(DOCTYPE, movement.name, "invoice_cfe")
	made = frappe.db.get_value("UY CFE", invoice, "creation") if invoice and on else None
	return bool(made) and get_datetime(made) > get_datetime(on)


def _noted(movement) -> float:
	"""Lo devuelto al huésped que dicen las notas de crédito de la factura viva, en la moneda del movimiento (`given_back`)."""
	from kamra_uy.caja.rules import fully_credited

	credited = flt(movement.get("invoice_credited"))
	if credited <= CENT or fully_credited(movement) \
			or (movement.get("invoice_currency") or movement.currency) != movement.currency:
		return 0.0
	diff, in_kamra, _left = beyond_amount(movement)
	return max(0.0, min(credited, diff) - in_kamra)


def given_at_the_end(movement, in_hand: float) -> float:
	"""Lo devuelto al huésped de un movimiento al anular su factura con una nota, `in_hand` de ella en mano: lo que ya
	decían las notas de antes más lo contestado, o lo que apuntó recepción, lo mayor. Se guarda en «Ya se le devolvió»: con
	la factura siguiente esas notas dejan de leerse, y la salida pedía devolverlo otra vez."""
	if not movement.get("reservation") or pays_the_card(movement) is not False:
		return flt(movement.get("given_back"))
	return round(min(flt(movement.amount), _together(movement, _noted(movement) + in_hand)), 2)


def beyond_amount(movement) -> tuple[float, float, float]:
	"""De la nota de crédito de una factura, en la moneda del movimiento: (lo que lo vivo de la factura es menos que el monto
	más lo que ella lleva además, `invoice_apart`; de eso, lo que es de lo devuelto en Kamra; lo que la nota no explica con
	todo lo devuelto en Kamra desde que se facturó, 0 si es justo eso). Lo de Kamra (la tarjeta virtual, la pasarela, el
	mostrador) no es dinero del movimiento devuelto al huésped, y lo que se le debe sigue diciéndose. La nota cubre
	devoluciones enteras: las que más suman de las que caben en ella; el resto, o toda si no cabe ninguna, es dinero del
	huésped (con 50 devueltos a la tarjeta, la nota de 44 es suya y la salida cobra lo que él debe). Eso se deduce de las
	notas que no preguntaron; de las demás vale lo contestado (`note_question`, 71C). Lo segundo lo lee
	`given_back`; lo tercero, la marca «La factura no coincide» (`rules.mismatch`) (69H). Sin nota, no mira Kamra."""
	apart = movement.get("invoice_apart")
	if apart is None:  # una fila que no lo trae
		apart = frappe.db.get_value(DOCTYPE, movement.name, "invoice_apart")
	credited = flt(movement.get("invoice_credited"))
	diff = round(flt(movement.amount) + flt(apart) - flt(movement.get("invoice_amount")) + credited, 2)
	if credited <= CENT or diff <= CENT:
		return diff, 0.0, diff
	refunds, slack = _back_in_kamra(movement)
	left = round(diff - sum(refunds), 2)
	noted = min(credited, diff)
	hand, kamra = _said_on_notes(movement)
	part = _parts_noted(movement)
	# lo que contestó quien hizo la nota (71C) manda; de las notas sin pregunta se deduce, como siempre
	free = max(0.0, min(credited - hand - kamra - part, noted - kamra - part))
	in_kamra = _of_kamra(movement, refunds, kamra, free, slack)
	in_kamra = kamra + part + (free if abs(free - in_kamra) <= slack else in_kamra)
	return diff, round(min(noted, in_kamra), 2), 0.0 if abs(left) <= slack else left


def _said_on_notes(movement) -> tuple[float, float]:
	"""(lo devuelto al huésped en mano, lo que ya volvió en Kamra o no se devolvió) que dicen las notas de crédito vivas de la
	factura de ahora de un movimiento, las que lo preguntaron (`note_question`); (0, 0) si ninguna."""
	invoice = movement.get("invoice_cfe") or frappe.db.get_value(DOCTYPE, movement.name, "invoice_cfe")
	if not invoice:
		return 0.0, 0.0
	rows = [n for n in _live_notes(movement, invoice) if n.asked]
	return round(sum(n.hand for n in rows), 2), round(sum(n.kamra for n in rows), 2)


def _live_notes(movement, invoice: str | None = None) -> list:
	"""Las notas de crédito vivas de la factura de ahora, de la más antigua a la más nueva: cuándo se hizo, su importe, si
	preguntó (`note_question`), lo que se contestó y lo que es una parte de lo ya apuntado."""
	from kamra_uy.caja.factura import _row_total

	invoice = invoice or movement.get("invoice_cfe") or frappe.db.get_value(DOCTYPE, movement.name, "invoice_cfe")
	rows = frappe.db.sql(
		"""SELECT n.* FROM `tabUY CFE` n JOIN `tabUY CFE` o ON o.name = n.references_cfe
		   WHERE n.movement = %(m)s AND n.kind = 'Credit note'
		     AND n.status IN ('Sent', 'Pending') AND IFNULL(n.core_status, '') != 'rejected'
		     AND (o.name = %(o)s OR o.task = %(o)s) ORDER BY n.creation, n.name""", {"m": movement.name, "o": invoice},
		as_dict=True) if invoice else []
	return [frappe._dict(creation=n.creation, amount=flt(_row_total(n)), asked=bool(n.given_in_hand),
	                     hand=flt(n.given_in_hand), kamra=flt(n.given_in_kamra),
	                     # sin lo de Kamra: una nota por parte de lo apuntado (`factura._with_in_hand`)
	                     part=max(0.0, round(flt(_row_total(n)) - flt(n.given_in_hand), 2)) if n.given_in_hand and not n.given_in_kamra else 0.0)
	        for n in rows]


def _of_kamra(movement, refunds: list[float], said: float, free: float, slack: float) -> float:
	"""De lo que acreditaron las notas que no preguntaron (`free`), lo que es de lo devuelto en Kamra (`refunds`; `said`, lo
	que ya explican las que preguntaron). De lo devuelto antes de la nota, los importes enteros que caben en ella. De lo
	devuelto después, solo si es justo eso, porque quien la hizo no podía contarlo: la nota de 44 devueltos en mano y, luego,
	30 a la tarjeta se leía como 30 de la tarjeta y 14 en mano, y la salida cobraba 30 de menos (72A)."""
	notes = [n for n in _live_notes(movement) if not n.asked] if refunds and free > CENT else []
	if not notes:
		return _whole_within(_without(refunds, said), free + slack)
	# las notas entre las que no se devolvió nada en Kamra cuentan juntas (una venta en dos facturas da dos)
	steps: list = []
	for n in notes:
		late = _back_in_kamra(movement, n.creation)[0]
		if steps and len(steps[-1].late) == len(late):
			steps[-1].each.append(n.amount)
		else:
			steps.append(frappe._dict(late=late, each=[n.amount]))
	left, out = _without(refunds, said), 0.0

	def take(amount: float, among: list[float], exact: bool = True) -> bool:
		nonlocal left, out
		took = _whole_within(among, min(amount, round(free - out, 2)) + slack)
		if took <= CENT or (exact and abs(took - amount) > slack + CENT / 2):
			return False
		out, left = round(out + took, 2), _less(left, among, took)
		return True

	if take(free, left):
		return min(out, round(free + slack, 2))
	open_ = []
	for step in steps:  # primero las que son justo una o varias devoluciones, juntas o cada una
		if not take(sum(step.each), left) and (rest := [x for x in step.each if not (len(step.each) > 1 and take(x, left))]):
			open_.append((sum(rest), step.late))
	for amount, late in open_:  # y de las demás, lo devuelto antes de ellas que quepa entero
		early = list(left)
		for x in late:
			if x in early:
				early.remove(x)
		take(amount, early, exact=False)
	return min(out, round(free + slack, 2))


def _less(left: list[float], among: list[float], taken: float) -> list[float]:
	"""`left` sin los importes de `among` que suman `taken`."""
	out = list(left)
	for x in among:
		out.remove(x)
	return out + _without(among, taken)


def _without(amounts: list[float], taken: float) -> list[float]:
	"""Los importes sin `taken`: primero los que caben enteros, de mayor a menor, y lo que falte, de los que quedan."""
	left, out = round(taken, 2), []
	for x in sorted(amounts, reverse=True):
		if x <= left + CENT / 2:
			left = round(left - x, 2)
		else:
			out.append(x)
	for i, x in enumerate(out):
		cut = min(x, max(0.0, left))
		out[i], left = round(x - cut, 2), round(left - cut, 2)
	return [x for x in out if x > 0]


def handed(movement) -> float:
	"""Lo devuelto al huésped en mano que dicen las notas de la factura de ahora (`_said_on_notes`) y sigue en el monto, en la
	moneda del movimiento. Al facturar otra vez esas notas dejan de contar: pasa a «Ya se le devolvió»."""
	credited = flt(movement.get("invoice_credited"))
	if credited <= CENT or (movement.get("invoice_currency") or movement.currency) != movement.currency:
		return 0.0
	hand, _kamra = _said_on_notes(movement)
	if not hand:
		return 0.0
	lowered = max(0.0, credited - beyond_amount(movement)[0])  # el monto ya bajó eso
	return round(min(flt(movement.amount), max(0.0, hand - lowered)), 2)


def note_question(movement, amount: float) -> dict | None:
	"""Si de una nota de crédito por `amount` hay que preguntar cuánto se le devolvió al huésped en mano, {"guess": lo que se
	propone, "top": lo más que puede ser}, en la moneda del movimiento; None si no hay duda (71C). `movement`, con su factura
	al día. Solo con tarjeta virtual y dinero del huésped en Caja: es donde lo devuelto cambia lo que se le pide o se le
	debe. Hay duda si algo se devolvió en Kamra desde que se facturó y la nota no es justo una o varias de esas devoluciones,
	ni justo lo apuntado con «Ya se le devolvió», ni las dos cosas; y si la nota anula la factura, que puede ser solo para
	rehacerla. Se propone lo que se deduciría sin preguntar; al anularla, solo lo apuntado. También la hay si la nota es por
	menos de lo apuntado (`recorded`): puede ser una parte de eso o dinero devuelto además. Se pregunta cuánto se le devolvió
	además, y se propone nada; se sumaba siempre, y con 44 apuntados la nota de 22 hacía cobrar 22 de más a la salida (73A)."""
	res = movement.get("reservation")
	if not res or pays_the_card(movement) is not False \
			or frappe.db.get_value("Reservation", res, "ota_collect") != VIRTUAL_CARD \
			or (movement.get("invoice_currency") or movement.currency) != movement.currency:
		return None
	credited = flt(movement.get("invoice_credited"))
	diff, in_kamra, _left = beyond_amount(movement)
	guest = max(0.0, min(credited, diff) - in_kamra) if credited > CENT else 0.0  # lo que ya dicen las notas de antes
	lowered = max(0.0, -diff)  # la diferencia que deja el monto, si bajó: esa parte de la nota ya no está en él
	x = round(amount - lowered, 2)
	top = round(min(amount, flt(movement.amount) - guest + lowered), 2)
	# lo apuntado que aún no tiene su nota: nada, si la factura ya se hizo sin ello (72A)
	recorded = 0.0 if _invoiced_after(movement, movement.get("given_back_on")) else max(0.0, flt(movement.get("given_back")) - guest)
	recorded = recorded and max(0.0, recorded - _parts_noted(movement))
	if x <= CENT or flt(movement.amount) - given_back(movement) <= CENT:
		return None  # la nota solo ajusta el monto, o ya se le devolvió todo
	refunds, slack = _back_in_kamra(movement)
	refunds = _without(refunds, in_kamra)
	# lo que tiene que volver a la tarjeta y no ha vuelto (la estancia se acortó): la nota puede ser de eso, y hecha antes de
	# devolverlo no se sabía de quién era (72A)
	if (waits := _card_waits(movement)) > CENT:
		refunds.append(waits)
	whole = amount >= flt(movement.get("invoice_amount")) - credited - CENT / 2
	part = not whole and recorded > CENT and not _its_note(movement, x, recorded, flt(movement.get("given_back")))
	if not refunds and not whole and not part:
		return None
	sure = [_whole_within(refunds, x + slack)] if refunds else []
	if recorded > CENT:
		sure += [recorded, recorded + sum(refunds)]
	if any(abs(x - y) <= slack + CENT / 2 for y in (sure if waits <= CENT else [recorded] if recorded > CENT else [])):
		return None
	if part:
		return {"guess": 0.0, "top": round(min(top, flt(movement.amount) - given_back(movement)), 2), "recorded": round(recorded, 2),
		        # si en la nota cabe algo devuelto en Kamra, lo que no se devolvió además puede ser de eso
		        "part": _whole_within(refunds, x + slack) <= CENT}
	after = frappe._dict(movement.as_dict())
	after.invoice_credited = round(credited + amount, 2)
	guess = recorded if whole else amount - (_whole_within(refunds, x + slack) if waits > CENT else beyond_amount(after)[1] - in_kamra)
	return {"guess": round(min(top, max(0.0, guess)), 2), "top": top}


def _whole_within(amounts: list[float], top: float) -> float:
	"""La mayor suma de importes enteros que no pasa de `top`; con más de 12, de mayor a menor."""
	if len(amounts) > 12:
		total = 0.0
		for x in sorted(amounts, reverse=True):
			total = round(total + x, 2) if round(total + x, 2) <= round(top, 2) else total
		return total
	sums = {0.0}
	for x in amounts:
		sums |= {round(t + x, 2) for t in sums if round(t + x, 2) <= round(top, 2)}
	return max(sums)


def _card_waits(movement) -> float:
	"""Lo que hay que devolver a la tarjeta virtual de la plataforma y aún no volvió (`_card_back`), en la moneda del
	movimiento con dinero del huésped."""
	back = _card_back(frappe.get_doc("Reservation", movement.reservation), movement)
	worth = _worth([movement], ask=False, later=False).get(movement.name) if back > CENT else None
	return round(back * flt(movement.amount) / worth[0], 2) if worth and worth[0] else 0.0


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
	(`_loose_left_over`, 73C). Una consulta y `paid_outside_of` de esas solas, que «Hoy»
	no vuelve a pedir al trabajarlas (`kamra.reservation_state.paid_outside_bills_of`): lo devuelto entero o ya saldado no
	sale."""
	names = frappe.db.sql_list(
		"""SELECT m.reservation FROM `tabUY Cash Movement` m JOIN `tabReservation` r ON r.name = m.reservation
		   WHERE m.property = %(p)s AND m.amount > 0 AND IFNULL(m.given_back, 0) < m.amount - %(cent)s
		     AND r.ota_collect = %(card)s AND r.status IN %(status)s
		     AND (m.payment_method IN %(own)s OR m.virtual_card = %(no)s)""",
		{"p": property, "cent": CENT, "card": VIRTUAL_CARD, "status": ("Confirmed", STAY, *ENDED),
		 "own": tuple(GUESTS_OWN), "no": NO})
	left = _loose_left_over(property)
	if not names:
		return left
	from kamra.reservation_state import paid_outside_bills_of  # por Kamra: «Hoy» lo guarda y no lo vuelve a leer

	return left | {n for n, got in paid_outside_bills_of(names).items() if flt(got.get("amount")) > CENT}


def _loose_left_over(property: str) -> set:
	"""Las reservas sueltas por venir o en casa, sin tarjeta virtual, cuyo movimiento puede dejar dinero en Caja: lo que
	debían al ponerle el monto (`stay_due`) pasa de lo que cuestan ahora menos lo cobrado en sus cuentas, o tienen una línea
	en contra. Solo las que hay que mirar, en una consulta: «Por cobrar» trabaja esas y dice las que sobran de verdad, como
	la ficha y la salida (`_loose_over`, 73C). Y las canceladas o no presentadas que ya habían pagado de más (`_paid_over`)."""
	ended = frappe.db.sql_list(
		"""SELECT m.reservation FROM `tabUY Cash Movement` m JOIN `tabReservation` r ON r.name = m.reservation
		   WHERE m.property = %(p)s AND m.amount > 0 AND m.stay_due_set = 1 AND m.payment_method != %(kamra)s
		     AND r.status IN %(ended)s AND IFNULL(r.group_booking, '') = '' AND IFNULL(r.ota_collect, '') NOT IN %(not)s""",
		{"p": property, "kamra": FROM_KAMRA, "ended": ENDED, "not": (VIRTUAL_CARD, "OTA")})
	return (_paid_over(ended) if ended else set()) | set(frappe.db.sql_list(
		"""SELECT m.reservation FROM `tabUY Cash Movement` m JOIN `tabReservation` r ON r.name = m.reservation
		   LEFT JOIN `tabFolio` f ON f.reservation = r.name AND f.folio_type = 'Guest'
		   WHERE m.property = %(p)s AND m.amount > 0 AND m.stay_due_set = 1 AND m.payment_method != %(kamra)s
		     AND r.status IN %(status)s AND IFNULL(r.group_booking, '') = '' AND IFNULL(r.ota_collect, '') NOT IN %(not)s
		   GROUP BY m.reservation, m.stay_due, r.amount_after_tax, r.advance_paid
		   HAVING m.stay_due > IFNULL(r.amount_after_tax, 0) - IFNULL(SUM(f.payments_total), IFNULL(r.advance_paid, 0)) + %(cent)s
		      OR EXISTS (SELECT 1 FROM `tabFolio` b JOIN `tabFolio Charge` c ON c.parent = b.name
		                 WHERE b.reservation = m.reservation AND c.total < 0)""",
		{"p": property, "kamra": FROM_KAMRA, "cent": CENT, "not": (VIRTUAL_CARD, "OTA"),
		 "status": ("Confirmed", "Requested", "Pending Payment", STAY)}))


def pay_late(res) -> list[str]:
	"""Lo que les queda a los movimientos de las habitaciones que ya salieron, a la cuenta de su grupo: también al de otra, que
	puede tener lo que se le acaba de quitar al de esta (HR-515b)."""
	return pay_group(res.group_booking, [m for m in _movements(res) if m.status == GONE])


# --- la línea -----------------------------------------------------------------------------------------------------

def _settle_folio(folio: str, movement, company_part: float = 0.0, card: float | None = None,
                  amount: float | None = None, back: bool = False, upto: float | None = None) -> str | None:
	"""Una línea por el saldo de este folio, menos lo que paga de él una empresa a crédito, escrita como la de
	`post_platform_payment`. Con `card`, la de la tarjeta virtual: no más que eso, y con su marca. Con `amount`, por ese
	importe, que puede pasar del saldo de hoy (las noches por venir de un grupo); con `back`, en contra. Con `upto`, no más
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
		said = _settle_early(res) if early else []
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


def _left_over(res, movements: list, ended: bool = False) -> list[dict]:
	"""Lo que sobra, en la moneda de Caja, si la estancia se acortó y, en un grupo, siempre (HR-515): todo lo que pagó el huésped, en Caja y aparte, menos
	lo que cuesta con sus extras y lo que el diálogo ya pide devolver de sus cuentas. En un grupo, con la última en salir y
	de todo el grupo. Lo pagado aparte que el importe de un movimiento ya incluye (`_included`) cuenta una vez. Del que ES
	la tarjeta virtual («Sí»), solo lo que saldó (`_card_spent`): lo demás es de la tarjeta y lo dice `_card_left`. Una
	diferencia que cabe en el redondeo o en el cambio no se dice. `ended`: lo dice la última que queda del grupo al pasar a
	Cancelada o No Show (`tell_left_over`), sin salida que salde ni devuelva nada de sus cuentas."""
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
	paid = sum(_paid_apart(room, bill if room == main else None)[0] for room in rooms)
	# lo cobrado a una tarjeta virtual de más que lo que paga ahora vuelve a esa tarjeta (lo dice la salida de su reserva):
	# no sobra. Contado como pagado, la salida de otra habitación del grupo lo decía como sobrante de Caja (67E)
	backs = {room: _card_back(frappe.get_doc("Reservation", room)) for room in frappe.get_all(
		"Reservation", filters={"name": ("in", rooms), "ota_collect": VIRTUAL_CARD}, pluck="name")}
	paid -= sum(backs.values())
	# lo que aún tiene que pagar la tarjeta virtual de una habitación lo cobra su salida a la tarjeta, nunca el dinero de Caja;
	# y sin movimiento propio, tampoco lo de su huésped (`_settle_with_another` no la salda): contado como coste sin pagar, lo
	# que sobraba en Caja salía negativo y nadie lo decía (revisión 67DE). Suelta, lo de su huésped lo dice `_after_card`
	if group:
		paid += sum(_not_from_caja(room, every) for room in backs)
	for m in movements:
		amount, margin = worth[m.name]
		if _card_money(m):  # la tarjeta («Sí»): lo que no saldó vuelve a ella y lo dice `_card_left`, no sobra aquí
			paid += min(amount, _card_spent(m))
			continue
		new = amount - _included(m, group, amount, margin) - (_given(m, amount) if group else 0.0)
		paid += max(0.0, new) if group else new
	folios = frappe.get_all("Folio", filters={"reservation": ("in", rooms), "folio_type": "Guest"},
	                        fields=["name", "grand_total", "balance", "reservation"])
	if bill:
		folios += frappe.get_all("Folio", filters={"name": bill}, fields=["name", "grand_total", "balance", "reservation"])
	asked = {"folios": [], "refund_due": 0.0} if ended else settlement_position(res.name)
	cost = sum(flt(f.grand_total) for f in folios) - sum(
		flt(f["balance"]) if f["city_ledger_company"] else flt(f["company_part"])
		for f in asked["folios"] if f["name"] in {x.name for x in folios})  # sin la parte de una empresa
	# ni lo que falta del cargo de una que no vino que esta salida no salda: el dinero de Caja no lo paga (nadie se lo pide)
	# y, contado como coste, el sobrante salía negativo y callaba (revisión 67F)
	ended_rooms = set(frappe.get_all("Reservation", filters={"name": ("in", rooms), "status": ("in", ENDED)}, pluck="name"))
	mine = {f["name"] for f in asked["folios"]}
	cost -= sum(max(0.0, flt(f.balance)) for f in folios if f.reservation in ended_rooms and f.name not in mine)
	if position:  # y lo que falta por cargar de las que siguen alojadas y pagan lo suyo
		cost += sum(position.to_bill[n] + position.theirs.get(n, 0.0) for n in rooms if n != res.name)
	lines = frappe.get_all("Folio Payment", filters={"parenttype": "Folio", "parent": ("in", [f.name for f in folios])},
	                       fields=["name", "amount", "refund_of", "idempotency_key"])
	settled = {p.name for p in lines if is_caja_line(p.idempotency_key)}
	paid += sum(flt(p.amount) for p in lines if p.refund_of in settled)  # lo de Caja que ya se devolvió
	refund = max(0.0, flt(asked["refund_due"]) - backs.get(res.name, 0.0))  # lo de su tarjeta ya no está en `paid`
	if ended:  # lo que queda a favor en la cuenta del grupo o en la de una que no vino: eso lo dice Kamra (`bell_if_group_left`)
		refund = sum(max(0.0, -flt(f.balance)) for f in folios if f.name == bill or f.reservation in ended_rooms)
	left, total = round(paid - cost - refund, 2), sum(amount for amount, _margin in worth.values())
	if left <= ROUNDING + sum(amount * (margin - 1) for amount, margin in worth.values()):
		return []
	by = f"{_book()} {movements[0].name}" if len(movements) == 1 else _book()
	return [{"by": by, "left": _money_there(res.property, left, total, movements), "in_credit": _in_credit(rooms)}]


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
	esto menos lo que la cuenta debe todavía (`_loose_over`, y la ficha con `keeps`)."""
	return max(0.0, round(min(flt(movement.stay_due), worth) - posted, 2))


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
	noche; 68N-4) y no lo que la ficha de un grupo dice antes de abrir la salida. Sin cotización, nada."""
	own = [m for m in movements if m.reservation == res.name and m.payment_method != FROM_KAMRA and pays_the_card(m) is True]
	worth = _worth(own) if own else {}
	if not own or len(worth) < len(own):
		return []
	used = sum(_card_spent(m, card=True) for m in own)
	total = sum(amount for amount, _margin in worth.values())
	left = round(total - used, 2)
	if left <= ROUNDING + sum(amount * (margin - 1) for amount, margin in worth.values()):
		return []
	by = f"{_book()} {own[0].name}" if len(own) == 1 else _book()
	return [{"by": by, "card_back": _money_there(res.property, left, total, own)}]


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
			"in", ("amend_stay", "set_night_prices", "set_stay_total", "room_move"))}, order_by="creation asc",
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


def seems_included(room: str, amount: float, margin: float, position, bill: str | None, at) -> bool | None:
	"""Si un importe puesto en ese momento parece incluir lo cobrado antes en Kamra: lo que la hoja propone, y lo que vale
	para un movimiento sin respuesta. None si no cuadra con nada: va dentro, como siempre. Sí, salvo que sea justo lo que faltaba entonces (hasta 1 dólar; en pesos, además, el
	margen del cambio), con los extras o sin ellos: de esa habitación, de la cuenta del grupo o de todo el grupo; o solo sus
	extras, si sus noches van en la cuenta del grupo. Si algo lo cobró una plataforma, solo se mira su habitación: el
	movimiento puede ser solo para facturar."""
	rooms = list(position.rooms) if position else [room]
	apart = {n: _paid_apart(n, bill if position and n == position.main_name else None, at) for n in rooms}
	then = {n: _booked_then(n, at, priced=bool(position)) for n in rooms}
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
	return False if position and not platform and room in on_bill and not position.on_credit and is_(then[room][1]) else None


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
		# en el folio antes de saldar. Si sale antes de tiempo, la publica y la salda la propia salida: before_check_out
		from kamra.folio import post_remaining_nights

		post_remaining_nights(res)
		return settle(res)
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
	own = next((m for m in _movements(res) if m.reservation == res.name), None)
	if not own or pays_the_card(own) is not True:
		return []
	keep = {f["name"]: flt(f["balance"]) - flt(f["company_part"]) for f in settlement_position(res.name)["folios"]
	        if flt(f["balance"]) > CENT}
	with _NoTrace("caja_tax"):
		post_remaining_nights(frappe.get_doc("Reservation", res.name))
		waits = [(p.parent, flt(p.amount)) for p in frappe.get_all("Folio Payment", filters={
			"name": ("in", _settle_own(res, own, keep) or [""])}, fields=["parent", "amount"], order_by="creation asc, idx asc")]
	return [line for folio, amount in waits if (line := _settle_folio(folio, own, amount=amount))]
