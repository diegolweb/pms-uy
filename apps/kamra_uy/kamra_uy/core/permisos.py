"""Los permisos de la clave con que Kamra habla con core (HR-447).

Kamra usa UNA clave por propiedad (Payment Gateway Settings «Mercado Pago») para todo: los cobros (`payments:write`), el IVA
del check-in y los comprobantes (`fiscal:write`) y las consultas (`read`). El despliegue la creaba sin `fiscal:write`, y
core contestaba 403 a cada factura. Ahora cada despliegue pregunta aquí (deploy/prod/lib/prod.sh y deploy/dev/lib/comun.sh)
y amplía en core la que no los tenga, sin cambiar la clave ni verla."""

from __future__ import annotations

SCOPES = ("fiscal:write", "payments:write", "read")


def describe(who: dict) -> str:
	"""«ok», o «falta <id del cliente en core> <permisos que faltan>», de lo que contesta whoAmI."""
	missing = [s for s in SCOPES if s not in (who.get("scopes") or [])]
	return f"falta {who.get('client_id')} {','.join(missing)}" if missing else "ok"


def state(property: str) -> str:
	"""Lo que puede la clave que usa esta propiedad, preguntado a core con ella misma. Nunca la devuelve."""
	from kamra_uy.fiscal.connector import client_for

	return describe(client_for(property)[1].get("/v1/whoami"))
