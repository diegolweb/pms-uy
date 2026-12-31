"""/factura (72C): la hoja impresa de una factura o de una nota de crédito que emitió Gsoft, hecha por nosotros.

`?n=<UY CFE>`. La abren «Imprimir Factura» e «Imprimir nota de crédito» (el enlace sale de `fiscal.model.print_url`). Los
datos los da core (`getCfePrint`), que son los del comprobante emitido; la pinta fiscal/hoja.py. No depende de Gsoft: core
le pide una sola vez lo que le falte y, si no contesta, usa lo que ya sabe.

Solo con sesión: recepción, Finanzas y administración (los papeles de fiscal/api.py), y solo de una propiedad que el
usuario puede ver. `Kamra Agent`, nunca, salvo Administrator. Las apuntadas a mano no tienen hoja: no tenemos sus datos.
"""

from __future__ import annotations

from html import escape

import frappe

from kamra_uy.branding import marca as marca_
from kamra_uy.core.client import CoreError
from kamra_uy.fiscal import api, connector, hoja, model, texts
from kamra_uy.www.recibo_caja import AGENTE

no_cache = 1
sitemap = 0

ESPERA = 10  # s: lo que core espera a Gsoft (4 s) y su respuesta


def _puede() -> bool:
	from kamra.authz import ADMIN

	user, roles = frappe.session.user, set(frappe.get_roles())
	return user == "Administrator" or (user != "Guest" and AGENTE not in roles and bool(roles & set(api.DESK + tuple(ADMIN))))


def _logo(m: dict | None) -> str:
	if not m:
		return ""
	return f'<img class="logo" src="{escape(m["urls"]["logo"])}" alt="{escape(m["nombre"])}">'


def datos(row) -> dict:
	"""Los del comprobante emitido, que da core (`getCfePrint`). CoreError si no contesta."""
	_, client = connector.client_for(row.property, timeout=ESPERA)
	return client.get(f"/v1/fiscal/cfe/{row.core_cfe_id}/print")


def hoja_de(row, data: dict, m: dict | None) -> dict:
	"""Lo que pinta factura.html, aquí y en el PDF que va por correo (fiscal/envio.py)."""
	domicilio = frappe.db.get_value("Property", row.property, "address_line") or ""
	return {"found": True, "title": f'{hoja.TIPOS[data["type_code"]]} {data["serie"]}-{data["number"]}',
	        "body": hoja.hojas(data, _logo(m), domicilio), "pila": m["fuente"]["pila"] if m else "sans-serif"}


def get_context(context):
	from kamra.authz import assert_property_access

	context.no_cache = 1
	if not _puede():
		raise frappe.PermissionError(texts.PRINT_ONLY_STAFF)
	m = marca_.guardada()
	context.update({"title": texts.PRINT_TITLE, "found": False, "pila": m["fuente"]["pila"] if m else "sans-serif"})

	def aviso(mensaje: str, estado: int):
		context.update({"message": mensaje, "http_status_code": estado})
		return context

	n = (frappe.form_dict.get("n") or "").strip()
	row = frappe.db.get_value(connector.DOCTYPE, n, ["name", "property", "core_cfe_id", "core_status", "issued_via"],
	                          as_dict=True) if n else None
	if not row:
		return aviso(texts.PRINT_NOT_FOUND, 404)
	assert_property_access(row.property)
	if not model.print_url(row):
		return aviso(texts.PRINT_NOT_OURS, 404)
	try:
		data = datos(row)
	except CoreError as e:
		frappe.logger("kamra_uy").warning(f"la hoja de {row.name} no salió: {e.code} ({e.status})")
		return aviso(texts.PRINT_LATER, 503)
	context.update(hoja_de(row, data, m))
	return context
