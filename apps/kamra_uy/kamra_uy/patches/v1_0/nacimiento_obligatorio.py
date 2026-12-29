"""88F (el fundador, 29-12): el portal del Ministerio del Interior exige la fecha de nacimiento.

`Property.uy_register_birth_required` nace encendido en los hoteles nuevos (fixtures/custom_field.json); aquí, en los que ya
existen (dev; producción ya lo tenía). Corre una vez: si después se apaga, un migrate no lo vuelve a encender. En un sitio que
aún no tiene el campo no hay nada que hacer: nace con el fixture. Va en [post_model_sync].
"""

from __future__ import annotations

import frappe

FIELD = "uy_register_birth_required"


def execute() -> None:
	if not frappe.db.has_column("Property", FIELD):
		return
	for name in frappe.get_all("Property", filters={FIELD: 0}, pluck="name"):
		frappe.db.set_value("Property", name, FIELD, 1, update_modified=False)
		frappe.clear_document_cache("Property", name)
