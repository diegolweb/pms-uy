"""HR-454 (G-6): el sitio del hotel habla español.

Frappe contesta a cada usuario en su idioma; si no tiene, en el del sitio (System Settings); y si tampoco, en inglés. El
sitio nació sin idioma, así que cada usuario nuevo de recepción leía los rechazos en inglés, y los trabajos de fondo
escribían en inglés sus avisos. Solo en un sitio con una propiedad de Uruguay y sin otro idioma elegido a mano. A quien ya
tiene el suyo no le cambia nada; los usuarios nuevos nacen con él (kamra.staff).
"""

from __future__ import annotations

import frappe

from kamra_uy.localization import uruguay


def execute() -> None:
	if not frappe.db.exists("Property", {"country": "Uruguay"}):
		return
	if (frappe.db.get_single_value("System Settings", "language") or "en") != "en":
		return
	# lo que hace System Settings al guardarse, sin validar sus demás ajustes
	frappe.db.set_single_value("System Settings", "language", uruguay.DESK_LANGUAGE)
	frappe.db.set_default("lang", uruguay.DESK_LANGUAGE)
	frappe.clear_cache()
