"""HR-465 (P-13 de D-HR-129): sin los menús de restaurante y de banquetes en el hotel.

Una propiedad de Uruguay sin módulos elegidos ya los tiene apagados (`uruguay.MODULES_OFF`). Aquí, una sola vez, la que
tenía su lista guardada: se le quitan esos dos y los demás quedan como estaban. No borra nada. Si un día se encienden en
«Configuración → Módulos», así se quedan. Va en [post_model_sync] de patches.txt.
"""

from __future__ import annotations

import frappe

from kamra_uy.localization.uruguay import MODULES_OFF


def execute() -> None:
	for row in frappe.get_all("Property", filters={"country": "Uruguay", "enabled_modules": ("is", "set")},
	                          fields=["name", "enabled_modules"]):
		picked = [m.strip() for m in row.enabled_modules.split(",") if m.strip()]
		kept = [m for m in picked if m not in MODULES_OFF]
		if kept != picked:
			frappe.db.set_value("Property", row.name, "enabled_modules", ",".join(kept))
