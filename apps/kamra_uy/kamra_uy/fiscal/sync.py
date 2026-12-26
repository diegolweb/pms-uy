"""El barrido del conector fiscal (HR-28), cada 5 minutos: lo arranca el scheduler de Frappe desde hooks.py
(scheduler_events, cron «*/5 * * * *»).

1. Reintenta lo pendiente: las reservas con filas «Pending» en UY CFE (core caído, cola perdida, sin credenciales), solo
   con la factura automática encendida (`model.AUTO_CFE`, D-HR-153); y las facturas y notas de crédito de Caja Mayor
   (filas con `movement`, HR-485) que no salieron al pulsar «Generar factura».
2. Se pone al día: un CFE en cola o en contingencia que no cambió en 10 minutos se pregunta a core (getCfe), por si
   se perdió su aviso `cfe.updated` (Revisión G: un aviso agotado en el outbox de core no vuelve).
3. Caja Mayor: el movimiento copia de sus filas UY CFE lo que el aviso de core cambió (serie, número, estado…), para el
   buscador y la exportación de Caja Mayor; la API ya lo lee en vivo (kamra_uy.caja.factura).
"""

from __future__ import annotations

import frappe
from frappe.utils import add_to_date, now_datetime

from kamra_uy.fiscal import connector, model

BATCH = 50
STALE_MINUTES = 10
# los movimientos cuyas filas UY CFE cambiaron en el último día (un aviso de core, el barrido): basta con que el barrido
# corra una vez en ese tiempo
MOVEMENT_SYNC_HOURS = 24


def sweep() -> dict:
	from kamra_uy.caja import factura

	done = {"reservations": 0, "movements": 0, "refreshed": 0, "failed": 0}
	# el camino de la reserva, solo con la factura automática encendida (D-HR-153: model.AUTO_CFE)
	reservations = frappe.get_all(connector.DOCTYPE, filters={"status": "Pending", "reservation": ["is", "set"]},
	                              pluck="reservation", order_by="creation asc",
	                              limit=BATCH * 4) if model.AUTO_CFE else []
	for name in list(dict.fromkeys(r for r in reservations if r))[:BATCH]:
		try:
			connector.process_reservation(name)
			connector.commit()
			done["reservations"] += 1
		except Exception:
			frappe.db.rollback()
			frappe.log_error(title="kamra_uy fiscal: barrido")
			done["failed"] += 1
	# las facturas y notas de crédito de Caja Mayor que no salieron al pulsar (core caído, sin cotización): sus filas
	# llevan `movement` y no `reservation` (HR-485)
	movements = frappe.get_all(connector.DOCTYPE, filters={"status": "Pending", "movement": ["is", "set"]},
	                           pluck="movement", order_by="creation asc", limit=BATCH * 4)
	connector.commit()  # el cerrojo de cada movimiento, lo primero de su transacción: ve lo último que se guardó (72A)
	for name in list(dict.fromkeys(movements))[:BATCH]:
		try:
			factura.process_movement(name)
			connector.commit()
			done["movements"] += 1
		except Exception:
			frappe.db.rollback()
			frappe.log_error(title="kamra_uy fiscal: barrido de Caja Mayor")
			done["failed"] += 1
	stale = frappe.get_all(connector.DOCTYPE, filters={
		"status": "Sent", "core_status": ["in", ["queued", "contingency"]],
		"modified": ["<", add_to_date(now_datetime(), minutes=-STALE_MINUTES)]}, pluck="name", limit=BATCH * 2)
	for name in stale:
		try:
			connector.refresh(name)
			frappe.db.set_value(connector.DOCTYPE, name, "modified", now_datetime(), update_modified=False)
			connector.commit()
			done["refreshed"] += 1
		except Exception:
			frappe.db.rollback()
			frappe.log_error(title="kamra_uy fiscal: poner al día un CFE")
			done["failed"] += 1
	changed = frappe.get_all(connector.DOCTYPE, filters={
		"movement": ["is", "set"], "modified": [">=", add_to_date(now_datetime(), hours=-MOVEMENT_SYNC_HOURS)]},
		pluck="movement", order_by="modified asc", limit=BATCH * 4)
	connector.commit()
	for name in list(dict.fromkeys(changed)):
		try:
			# en fila con quien lo está facturando: sin el cerrojo, lo que se leyó cambiaba antes de escribirlo (1020, 72A)
			frappe.db.get_value(factura.DOCTYPE, name, "name", for_update=True)
			factura.refresh_movement(name)
			connector.commit()
		except Exception:
			frappe.db.rollback()
			frappe.log_error(title="kamra_uy fiscal: Caja Mayor al día")
			done["failed"] += 1
	return done
