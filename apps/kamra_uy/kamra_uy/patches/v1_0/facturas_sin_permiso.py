"""HR-447: lo que core rechazó por la clave (401 o 403) vuelve a «Pending».

La clave con que Kamra habla con core nació sin `fiscal:write`: core contestaba 403 a cada comprobante y la fila quedaba
«Needs attention», que nadie reintenta. Desde HR-447 ese rechazo espera (connector.KEY_REFUSED) y el despliegue amplía la
clave; aquí, las filas de antes: el barrido (cada 5 minutos) las saca cuando la clave ya puede. Idempotente."""

from __future__ import annotations

import frappe

DOCTYPE = "UY CFE"


def execute() -> None:
	if not frappe.db.table_exists(DOCTYPE):
		return
	for status in (401, 403):
		for name in frappe.get_all(DOCTYPE, pluck="name", filters={"status": "Needs attention",
		                                                           "error": ["like", f"%({status})%"]}):
			frappe.db.set_value(DOCTYPE, name, "status", "Pending", update_modified=False)
