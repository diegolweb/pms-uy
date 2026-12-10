"""HR-457 (D-HR-121, el fundador, 08-12): un niño que necesita cama es una persona más, tenga la edad que tenga; un bebé
que no la necesita no cuenta, ni para el precio ni para la capacidad.

Kamra separa a los bebés por la edad de cada tipo de habitación (`free_child_age`: gratis hasta esa edad, 5 de fábrica). Se
deja en 1 en los tipos ya cargados (los de producción y `HR-DEV`); los nuevos nacen así por fixtures/property_setter.json.
Las reservas ya vendidas no cambian de precio: corre después del parche de Kamra que guarda sus bebés
(kamra.patches.v48.keep_infants_already_sold), porque Frappe pasa los de Kamra antes. Va en [post_model_sync].
"""

from __future__ import annotations

import frappe

BEBE_HASTA = 1


def execute() -> None:
	for tipo in frappe.get_all("Room Type", filters={"free_child_age": ("!=", BEBE_HASTA)}, pluck="name"):
		frappe.db.set_value("Room Type", tipo, "free_child_age", BEBE_HASTA)
		# la cotización lee el tipo con get_cached_doc
		frappe.clear_document_cache("Room Type", tipo)
