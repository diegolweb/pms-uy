"""La copia del documento del no residente se guarda con su factura (D-HR-74, pregunta 1): en Uruguay, `id_retention` de
la propiedad es «Store». Kamra trae de fábrica «Verify & Discard», que a la salida borra la foto y tapa el número
(HR-447). Lo pone cada despliegue (after_migrate, en producción y en dev) en las propiedades de Uruguay que no lo tengan,
y las siembras (deploy/prod/propiedad.json y deploy/dev/propiedad-dev.json) en la que nace."""

from __future__ import annotations

import frappe

from kamra_uy.fiscal.connector import is_uruguay

FIELD = "id_retention"
KEEP = "Store"


def keep_documents() -> list[str]:
	"""Las propiedades de Uruguay a las que se lo puso. Idempotente."""
	if not frappe.db.has_column("Property", FIELD):
		return []
	from kamra.settings import clear_cache

	changed = [name for name in frappe.get_all("Property", filters={FIELD: ["!=", KEEP]}, pluck="name")
	           if is_uruguay(name)]
	for name in changed:
		frappe.db.set_value("Property", name, FIELD, KEEP, update_modified=False)
		clear_cache(name)
	return changed
