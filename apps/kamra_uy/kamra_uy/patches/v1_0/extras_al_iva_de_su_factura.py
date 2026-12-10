"""HR-448e: lo cargado en la cuenta de un alojado antes de subir el LOTE 33, con el IVA con que lo facturará su CFE.

Desde HR-448d la cuenta carga un extra (un traslado, el minibar) con la tasa que le dará el CFE (`connector.charge_rate`)
y el check-in corrige lo cargado antes de llegar (`connector.correct_extra_tax`, en las tareas «Check-in» y
«Document»). Un huésped que ya hizo el check-in con el código anterior no vuelve a pasar por ahí: su extra sigue a la
tasa vieja (p. ej. 0 %) y el cierre lo factura a la nueva (10 %): factura 264 y cobró 260 (C9b de la segunda vuelta).
Aquí, una vez, lo mismo que hace el check-in para cada alojado de un hotel de Uruguay: lo cargado en sus cuentas
abiertas a otra tasa que la de su CFE se anula y se vuelve a cargar igual, con esa tasa. Idempotente: lo que ya va a su
tasa no se toca. Va en [post_model_sync] de patches.txt.
"""

from __future__ import annotations

import frappe


def execute() -> None:
	from kamra_uy.fiscal import connector, texts

	for row in frappe.get_all("Reservation", filters={"status": "Checked In"}, fields=["name", "property"]):
		if connector.is_uruguay(row.property):
			connector.correct_extra_tax(frappe.get_doc("Reservation", row.name), texts.REASON_STAY)
