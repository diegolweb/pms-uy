"""HR-483 (D-HR-151, el fundador, 12-12): la Triple a 1 o 2 personas cobra su precio de 3 mientras quede libre una
habitación más pequeña (la Doble); solo baja al precio de 2 cuando no queda ninguna.

Marca la casilla de Kamra `full_price_while_smaller_free` en los tipos ya cargados con la forma de D-HR-81 (precio base
para 2, hasta 3 personas, cada persona de más paga la diferencia, los niños cuentan en la ocupación base). Los que nacen
de la planilla con «Precio para 2» ya la llevan (setup/plan.py). Idempotente: solo toca los que no la tienen. Va en
[post_model_sync]: el campo nace en el migrate de Kamra.

`frappe.db.set_value` no dispara los doc_events: por cada propiedad donde marcó algún tipo, encola el cambio de todo el
horizonte a sus canales (`enqueue_ari_change`, disponibilidad y precios; sale tras el commit), para que Booking reciba
el precio de la Triple ya, no en el barrido nocturno (revisión de HR-483, C1). Si no marcó nada, no encola nada.
"""

from __future__ import annotations

import frappe


def execute() -> int:
	"""Marca los tipos con la forma de D-HR-81 y avisa a sus canales; devuelve cuántos marcó."""
	from kamra.channel_ari import enqueue_ari_change

	filas = frappe.get_all(
		"Room Type",
		filters={
			"base_occupancy": 2,
			"max_total_occupants": 3,
			"extra_adult_price": (">", 0),
			"children_within_base_occupancy": 1,
			"full_price_while_smaller_free": 0,
		},
		fields=["name", "property"],
	)
	for fila in filas:
		frappe.db.set_value("Room Type", fila.name, "full_price_while_smaller_free", 1)
		# la cotización lee el tipo con get_cached_doc
		frappe.clear_document_cache("Room Type", fila.name)
	propiedades = sorted({fila.property for fila in filas if fila.property})
	for propiedad in propiedades:
		enqueue_ari_change(propiedad, reason="HR-483")
	print(f"HR-483: {len(filas)} tipo(s) con el precio completo mientras quede libre una habitación más pequeña; "
	      f"avisados los canales de {len(propiedades)} propiedad(es)")
	return len(filas)
