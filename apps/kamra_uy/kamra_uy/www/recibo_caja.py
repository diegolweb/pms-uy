"""/recibo-caja (HR-489, D-HR-153): el recibo de un movimiento de caja (`UY Cash Movement`, HR-484), para imprimir.

`?n=CM-00001`. Lo abre «Imprimir recibo» del formulario del movimiento y de Caja Mayor (HR-487). Solo con sesión: los
movimientos de una reserva, quien tiene acceso a Reservas (Front Desk, Night Auditor o un administrador); los manuales,
solo un administrador (D-SC-9, D-HR-154). `Kamra Agent`, nunca, salvo Administrator (en Frappe tiene todos los
papeles, también ese). Y solo de una propiedad que el usuario puede ver.

Dice: «Recibo N.º CM-…», la fecha del movimiento, el emisor (razón social y RUT de la Property; sin RUT guardado, la
fila no sale: nunca se inventa), el cliente si hay, el concepto (la descripción), el importe y la moneda, el medio, la
referencia, «Factura serie-número» si el movimiento tiene una con número (la fila `UY CFE` con `movement`, HR-485), y
«Este recibo no es una factura.». Una salida de caja (un manual en negativo) no lleva recibo. No es el `UY Receipt` de /recibo (D-SC-2). Con el marco de los correos
(kamra_uy/branding/pagina.py, como /recibo); sin JavaScript; al imprimir, sin fondos ni pie. HR-415b: los números
(el del movimiento, el de la reserva, la fecha, el RUT, el importe y la factura) van enteros, que partidos no se leen.

Frappe carga el módulo de una página con guion por su nombre con guion bajo: recibo-caja.html ↔ recibo_caja.py.
"""

from __future__ import annotations

import re
from html import escape

no_cache = 1
sitemap = 0

DOCTYPE = "UY Cash Movement"
# Los campos del contrato pinado (kickoff de caja, §4): los lee tal cual, sin la API de HR-484.
CAMPOS = ["name", "property", "reservation", "guest_name", "movement_date", "amount", "currency", "description",
          "payment_method", "reference"]
RECEPCION = ("Front Desk", "Night Auditor")  # RES = RECEPCION + kamra.authz.ADMIN (contrato pinado, D-SC-9)
AGENTE = "Kamra Agent"  # la cuenta del conserje de IA: fuera aunque se le dé otro papel


def puede(roles: set[str], de_reserva: bool, user: str) -> bool:
	"""Si `user`, con `roles`, ve el recibo de un movimiento de reserva (RES) o de uno manual (solo ADMIN)."""
	from kamra.authz import ADMIN

	# Administrator tiene todos los papeles en Frappe, también el del conserje: él sí entra (como api._deny_agent)
	if user != "Administrator" and AGENTE in roles:
		return False
	return bool(roles & (set(ADMIN) | (set(RECEPCION) if de_reserva else set())))


def entero(texto: str) -> str:
	"""`texto` escapado dentro de un <span class="entero">, que la hoja no deja partir (HR-415b)."""
	return f'<span class="entero">{escape(texto)}</span>'


def enteros(texto: str, ids: list[str]) -> str:
	"""`texto` escapado, con cada uno de `ids` (el número del movimiento, el de la reserva…) entero donde aparezca."""
	ids = [i for i in ids if i]
	if not ids:
		return escape(texto)
	patron = r"(?<![\w-])(?:" + "|".join(re.escape(i) for i in sorted(set(ids), key=len, reverse=True)) + r")(?![\w-])"
	partes, desde = [], 0
	for m in re.finditer(patron, texto):
		partes += [escape(texto[desde:m.start()]), entero(m.group(0))]
		desde = m.end()
	return "".join(partes) + escape(texto[desde:])


def cuerpo(v: dict) -> str:
	"""El recibo en HTML (la página lo envuelve), sin frappe. `v`: numero, fecha (date o «YYYY-MM-DD»), emisor, rut,
	cliente, concepto, importe, moneda, medio, referencia, factura y reserva (las vacías no salen). Todo va escapado."""
	from kamra_uy.caja.texts import TEXTOS as t
	from kamra_uy.notifications.formato import importe
	from kamra_uy.receipts.model import fecha

	ids = [v["numero"], v.get("reserva") or ""]
	filas = [(t["fecha"], entero(fecha(v["fecha"]))), (t["emisor"], escape(v.get("emisor") or ""))]
	if v.get("rut"):
		filas.append((t["rut"], entero(v["rut"])))
	if v.get("cliente"):
		filas.append((t["cliente"], escape(v["cliente"])))
	moneda = (v.get("moneda") or "").upper()
	filas += [
		(t["concepto"], enteros(v.get("concepto") or "", ids)),
		(t["importe"], entero(importe(v["importe"], moneda, "es"))),
		(t["moneda"], entero(moneda)),
	]
	if v.get("medio"):
		filas.append((t["medio"], escape(v["medio"])))
	if v.get("referencia"):
		filas.append((t["referencia"], enteros(v["referencia"], ids)))
	if v.get("factura"):
		filas.append((t["factura"], entero(v["factura"])))
	tabla = "".join(f'<tr><th scope="row">{escape(rotulo)}</th><td>{valor}</td></tr>' for rotulo, valor in filas)
	titulo = escape(t["titulo"]).replace("{numero}", entero(v["numero"]))
	return (f"<h1>{titulo}</h1>"
	        f'<table class="recibo">{tabla}</table>'
	        f'<p class="aviso" data-aviso="factura">{escape(t["aviso"])}</p>')


def _factura(name: str) -> str | None:
	"""«A-123»: la serie y el número de la factura del movimiento (la última `UY CFE` original con `movement`), o
	None si no la tiene, si aún no tiene número (pendiente o a la espera de Gsoft) o si `UY CFE` no lleva el enlace."""
	import frappe

	if not frappe.get_meta("UY CFE").has_field("movement"):
		return None
	cfe = frappe.get_all("UY CFE", filters={"movement": name, "kind": "Original"}, fields=["serie", "number", "task"],
	                     order_by="creation desc", limit=1)
	if cfe and cfe[0].task:  # la estancia que cruza el cambio de IVA (HR-500): sus dos facturas, cuando tienen número
		from kamra_uy.caja import factura

		numbers = [factura._number(r) if r.serie and r.number else "" for r in factura._invoice(
			[r for r in factura._rows(name) if r.kind == "Original"])]
		return factura.AND.join(numbers) if numbers and all(numbers) else None
	if cfe and (cfe[0].serie or "").strip() and (cfe[0].number or "").strip():
		return f"{cfe[0].serie.strip()}-{cfe[0].number.strip()}"
	return None


def _aviso(context, mensaje: str, estado: int):
	context.update({"found": False, "message": mensaje, "http_status_code": estado})
	return context


def get_context(context):
	import frappe
	from kamra.authz import assert_property_access

	from kamra_uy.branding import pagina
	from kamra_uy.caja.texts import TEXTOS as t

	context.no_cache = 1
	context.update({"lang": "es", "title": t["titulo"].format(numero="").strip(), "marco": pagina.marco("es")})
	roles = set(frappe.get_roles())
	if frappe.session.user == "Guest" or not puede(roles, de_reserva=True, user=frappe.session.user):
		raise frappe.PermissionError(t["sin_permiso"])
	if not frappe.db.table_exists(DOCTYPE):  # antes de HR-484 (o sin migrar): un aviso, nunca un 500
		return _aviso(context, t["sin_caja"], 404)
	n = (frappe.form_dict.get("n") or "").strip()
	row = frappe.db.get_value(DOCTYPE, n, CAMPOS, as_dict=True) if n else None
	if not row:
		return _aviso(context, t["no_encontrado"], 404)
	if not puede(roles, de_reserva=bool(row.reservation), user=frappe.session.user):
		raise frappe.PermissionError(t["sin_permiso_manual"])
	assert_property_access(row.property)
	if row.amount < 0:  # una salida de caja (112B): el recibo diría que el hotel cobró
		return _aviso(context, t["salida"], 404)

	prop = frappe.db.get_value("Property", row.property, ["property_name", "legal_name", "gstin"], as_dict=True) \
		or frappe._dict()
	cliente = row.guest_name
	if not cliente and row.reservation:
		cliente = frappe.db.get_value("Reservation", row.reservation, "guest_name")
	emisor = (prop.legal_name or prop.property_name or row.property or "").strip()
	v = {
		"numero": row.name, "fecha": row.movement_date, "emisor": emisor, "rut": (prop.gstin or "").strip(),
		"cliente": (cliente or "").strip(), "concepto": row.description or "", "importe": row.amount,
		"moneda": row.currency, "medio": row.payment_method, "referencia": (row.reference or "").strip(),
		"factura": _factura(row.name), "reserva": row.reservation,
	}
	context.update({"found": True, "title": f"{t['titulo'].format(numero=row.name)} · {emisor}", "body": cuerpo(v)})
	return context
