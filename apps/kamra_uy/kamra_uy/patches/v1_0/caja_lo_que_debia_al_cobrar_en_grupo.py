"""73D: en un grupo, el movimiento de Caja Mayor de una habitación que paga sus noches salda lo que ella debía de lo suyo
cuando se le puso el monto, o lo que quede de su importe, y lo que suba después se pide (`kamra_uy.caja.saldo._own_left`).
A los que ya están, por llegar o alojadas, se les pone lo que deben ahora: desde aquí, lo que suba se pide. Las demás siguen
como antes. Idempotente: solo los que no la tienen."""

from __future__ import annotations

import frappe


def execute() -> list[str]:
	"""Los movimientos a los que se la puso."""
	from kamra.channel_payments import VIRTUAL_CARD
	from kamra_uy.caja.rules import DOCTYPE
	from kamra_uy.caja.saldo import ENDED, GONE, note_stay_due

	names = frappe.db.sql_list(
		"""SELECT m.name FROM `tabUY Cash Movement` m JOIN `tabReservation` r ON r.name = m.reservation
		   WHERE IFNULL(m.stay_due_set, 0) = 0 AND m.amount > 0 AND IFNULL(r.group_booking, '') != ''
		     AND IFNULL(r.ota_collect, '') != %(card)s AND r.status NOT IN %(out)s""",
		{"card": VIRTUAL_CARD, "out": (GONE, *ENDED)})
	for name in names:
		note_stay_due(frappe.get_doc(DOCTYPE, name))
	done = frappe.get_all(DOCTYPE, filters={"name": ("in", names or [""]), "stay_due_set": 1}, pluck="name")
	print(f"73D: lo que debía la habitación al poner el monto, en {len(done)} de {len(names)} movimientos de grupos")
	return done
