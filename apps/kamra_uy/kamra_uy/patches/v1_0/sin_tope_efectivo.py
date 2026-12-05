"""HR-426 (D-426-3): el hotel sigue sin tope de devolución en efectivo por cajero.

Kamra 2.8.6 (#765) aplica por primera vez `Cashier.max_cash_refund` y el ajuste `max_cash_refund` de la propiedad: una
devolución en efectivo por encima pide un supervisor, y recepción no lo es (Folio approve: System Manager, Hotel Admin y
Finance). Hasta la 2.8.2 el campo se copiaba al crear el Cashier (5000, el valor por defecto) y nadie lo leía. El valor
por defecto del sitio pasa a 0 (= sin tope) con `kamra_setting_defaults` (hooks.py); aquí, lo que ya estaba guardado:
- `Cashier.max_cash_refund` de los cajeros que ya existen → 0 (dev: HR31-FD-HR-DEV con 5000; producción: ninguno);
- las filas `Property Setting` de `max_cash_refund` → 0.
No toca dinero ni movimientos: solo el tope. Idempotente. Va en [post_model_sync] de patches.txt.
"""

from __future__ import annotations

import json

import frappe

KEY = "max_cash_refund"


def execute() -> None:
	if frappe.db.has_column("Cashier", KEY):
		for name in frappe.get_all("Cashier", filters={KEY: ("!=", 0)}, pluck="name"):
			frappe.db.set_value("Cashier", name, KEY, 0, update_modified=False)
	if frappe.db.table_exists("Property Setting"):
		rows = frappe.get_all("Property Setting", filters={"setting_key": KEY}, fields=["name", "property", "value"])
		for row in rows:
			if row.value != json.dumps(0):
				frappe.db.set_value("Property Setting", row.name, "value", json.dumps(0), update_modified=False)
		from kamra.settings import clear_cache

		for prop in {row.property for row in rows}:
			clear_cache(prop)
