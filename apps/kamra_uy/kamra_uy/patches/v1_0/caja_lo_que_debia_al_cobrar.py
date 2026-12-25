"""68J (INV-67a, 5 y 6): un movimiento suelto de Caja Mayor salda lo que la reserva debía cuando se le puso el monto, no
todo lo pendiente (`kamra_uy.caja.saldo.note_stay_due`). Los movimientos de antes no tienen esa cifra: a los de una reserva
suelta, sin tarjeta virtual, que aún no ha llegado, se les pone la de su ficha de ahora, que es la del cobro mientras la
cuenta no cambie (el IVA de la foto que falta entra al llegar). Los de una alojada, salida, cancelada o no presentada siguen
como antes: saldan todo lo pendiente. Idempotente: solo los que no la tienen. Va en [post_model_sync]: el campo nace en el
migrate."""

from __future__ import annotations

import frappe


def execute() -> list[str]:
	"""Los movimientos a los que se la puso."""
	from kamra.channel_payments import VIRTUAL_CARD
	from kamra_uy.caja.rules import DOCTYPE
	from kamra_uy.caja.saldo import ENDED, GONE, STAY, note_stay_due

	names = frappe.db.sql_list(
		"""SELECT m.name FROM `tabUY Cash Movement` m JOIN `tabReservation` r ON r.name = m.reservation
		   WHERE IFNULL(m.stay_due_set, 0) = 0 AND m.amount > 0 AND IFNULL(r.group_booking, '') = ''
		     AND IFNULL(r.ota_collect, '') != %(card)s AND r.status NOT IN %(out)s""",
		{"card": VIRTUAL_CARD, "out": (STAY, GONE, *ENDED)})
	for name in names:
		note_stay_due(frappe.get_doc(DOCTYPE, name))
	done = frappe.get_all(DOCTYPE, filters={"name": ("in", names or [""]), "stay_due_set": 1}, pluck="name")
	print(f"68J: lo que debía la reserva al poner el monto, en {len(done)} de {len(names)} movimientos")
	return done
