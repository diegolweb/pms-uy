"""HR-507d (D-HR-163, el fundador, 16-12): Despegar se queda con el 16 % si el huésped paga en el hotel, y con el 20 % si
manda su tarjeta virtual.

El 20 ya está en «Comisión %» de la agencia y no se toca; aquí se pone el 16 en el campo nuevo
(`commission_pct_at_hotel`) de la agencia OTA «Despegar», si está vacío. De ese porcentaje saca Kamra el precio de venta
de lo que manda la plataforma. Y se marca `commission_taken_first`: hoy Despegar le cobra su comisión al huésped al
reservar y manda el precio sin ella; cuando el hotel lo quite en Despegar, se desmarca a mano. Idempotente. Va en [post_model_sync]: el campo nace en el migrate de Kamra.
"""

from __future__ import annotations

import frappe
from frappe.utils import flt

PORCENTAJE = 16


def execute() -> list[str]:
	"""Las agencias a las que se lo puso."""
	from kamra.channel_manager import canonical_channel

	puestas = [a.name for a in frappe.get_all("Travel Agent", filters={"agent_type": "OTA"}, fields=[
		"name", "agent_name", "commission_pct_at_hotel"])
		if canonical_channel(a.agent_name) == "Despegar" and not flt(a.commission_pct_at_hotel)]
	for nombre in puestas:
		frappe.db.set_value("Travel Agent", nombre, {
			"commission_pct_at_hotel": PORCENTAJE, "commission_taken_first": 1})
	print(f"HR-507d: {PORCENTAJE} % de comisión si el huésped paga en el hotel: {', '.join(puestas) or 'ninguna agencia'}")
	return puestas
