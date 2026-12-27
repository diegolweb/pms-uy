"""74A: en un grupo, lo que a unos movimientos de Caja Mayor les sobra paga lo que les faltó a otros, para que lo que suba
después se pida (`kamra_uy.caja.saldo.cover_short`). A los grupos por llegar o alojados con dos movimientos o más, desde
ahora. Hoy nadie paga más ni menos. Repetirlo no hace nada."""

from __future__ import annotations

import frappe


def execute() -> list[str]:
	"""Los movimientos que cambian."""
	from kamra.group_money import LIVE
	from kamra_uy.caja.saldo import cover_short

	groups = frappe.db.sql_list(
		"""SELECT r.group_booking FROM `tabUY Cash Movement` m JOIN `tabReservation` r ON r.name = m.reservation
		   WHERE m.amount > 0 AND IFNULL(r.group_booking, '') != '' AND r.status IN %(live)s
		   GROUP BY r.group_booking HAVING COUNT(*) > 1""", {"live": LIVE})
	done = []
	for group in groups:
		frappe.db.savepoint("caja_74a")
		try:
			done += cover_short(group)
		except Exception:
			frappe.db.rollback(save_point="caja_74a")
			frappe.log_error(title="kamra_uy: el reparto de Caja Mayor de un grupo, sin mirar (74A)")
	print(f"74A: {len(done)} movimientos de {len(groups)} grupos con lo que les faltó ya cubierto por los demás")
	return done
