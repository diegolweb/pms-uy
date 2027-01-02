"""Lo que recepción y Finanzas piden al conector fiscal (HR-28).

- `folio_cfe` (GET): el bloque CFE del folio (serie, número, código de seguridad, CAE, QR) o su contingencia.
- `preview` (GET): antes del check-in, qué IVA llevará cada noche y por qué, y qué falta (residencia, copia).
- `process_now` (POST): emite ya lo pendiente de una reserva (lo mismo que hace la cola).
- `retry` (POST, Finanzas): vuelve a intentar un CFE que quedó para revisar (el de una reserva o, desde HR-486, el de un
  movimiento de Caja Mayor).
- `record_manual` (POST, quien administra; corregir un número mal copiado, también recepción y Finanzas): registra el CFE emitido en papel o en el portal de la DGI
  (recordManualCfe), y corrige con su motivo el que se registró mal (HR-460).
- `invoice_currency` y `set_invoice_currency` (HR-316; kamra.localization, «the currency a stay is invoiced in»): la
  moneda de la factura, que recepción elige en la última pantalla del check-in (dólares o pesos; por defecto, dólares
  en la alta temporada y pesos el resto del año). Los precios siguen en dólares (D-HR-60).
"""

from __future__ import annotations

import hashlib
import json
from urllib.parse import quote

import frappe
from frappe.utils import cint, now_datetime

from kamra.authz import require_roles
from kamra_uy.core.client import CoreError
from kamra_uy.fiscal import connector, forfeit, model, texts

DESK = ("Front Desk", "Finance", "Hotel Admin")
FINANCE = ("Finance", "Hotel Admin")


def _documents(reservation: str | None, folio: str | None) -> list:
	filters = {"reservation": reservation} if reservation else {"folio": folio}
	return frappe.get_all(connector.DOCTYPE, filters={**filters, "kind": ["!=", "Reconcile"]}, fields=["*"],
	                      order_by="creation asc, name asc")


class Unverified(frappe.ValidationError):
	"""Gsoft no pudo decir si ya emitió la factura cuyo número se quiere apuntar."""

	http_status_code = 409


def _is_admin() -> bool:
	from kamra_uy.caja.api import is_admin

	return is_admin()


def _issuer_rut(property: str) -> str | None:
	return frappe.get_cached_value("Property", property, "gstin") or None


def invoice_print_block(source_doctype: str, source_name: str, number: str | None = None) -> dict | None:
	"""Lo que la factura de un folio enseña de sus CFE. La firma es la de `invoice_print_block` de los paquetes de
	Kamra (kamra.localization), para que el paquete de Uruguay la pueda exponer tal cual."""
	if source_doctype != "Folio":
		return None
	folio = frappe.db.get_value("Folio", source_name, ["name", "reservation", "property"], as_dict=True)
	if not folio:
		return None
	rows = _documents(folio.reservation, folio.name)
	tasks = frappe.get_all(connector.DOCTYPE, filters={"reservation": folio.reservation, "kind": "Reconcile",
	                                                   "status": ["in", ["Pending", "Needs attention"]]},
	                       fields=["name", "status", "error"]) if folio.reservation else []
	# HR-304: el que espera a la residencia del huésped lo dice, no «el servicio no respondió»
	residence = any((t.error or "") == texts.RESIDENCE_MISSING for t in tasks)
	if not rows and not tasks:
		return None
	rut = _issuer_rut(folio.property)
	documents = [{**model.print_block({**r, "core_status": r.core_status if r.status == "Sent" else None}, rut),
	              "name": r.name, "kamra_status": r.status, "error": r.error or ""} for r in rows]
	waiting = bool(tasks) or any(d["contingency"] for d in documents)
	attention = any(r.status == "Needs attention" for r in [*rows, *tasks])
	return {
		"kind": "uy_cfe",
		"documents": documents,
		"contingency": waiting,
		"needs_attention": attention,
		"residence_missing": residence,
		"status_text": texts.RESIDENCE_MISSING if residence else texts.NUMBER_MISSING if any(
			(t.error or "") == texts.NUMBER_MISSING for t in tasks) else model.NEEDS_ATTENTION if any(
			t.status == "Needs attention" for t in tasks) else model.STATUS_TEXTS["pending"] if tasks or not documents else (
			next((d["status_text"] for d in documents if d["status_text"]), "")),
	}


def pending_url(property: str) -> str:
	"""/facturas de esa propiedad (www/facturas.py)."""
	return f"/facturas?property={quote(property)}"


def folio_fiscal_documents(folio: str) -> dict | None:
	"""La tarjeta del CFE en el folio de recepción (HR-307), con la firma de `folio_fiscal_documents` de los paquetes
	de Kamra (kamra.localization), que la pinta aparte de la factura impresa: estado, tipo, serie y número, y el aviso
	de la residencia (`model.desk_block`). Sin CFE ni tarea de la reserva, None."""
	row = frappe.db.get_value("Folio", folio, ["name", "reservation", "property"], as_dict=True)
	if not row:
		return None
	tasks = frappe.get_all(connector.DOCTYPE, filters={"reservation": row.reservation, "kind": "Reconcile",
	                                                   "status": ["in", ["Pending", "Needs attention"]]},
	                       fields=["status", "error"]) if row.reservation else []
	return model.desk_block(_documents(row.reservation, row.name), tasks, pending_url(row.property))


def desk_pages(property: str) -> list[dict]:
	"""Lo que recepción abre desde el menú de Kamra (`desk_pages` de kamra.localization): /facturas, con los roles
	que la página deja entrar (www/facturas.py)."""
	from kamra.authz import ADMIN

	roles = list(dict.fromkeys(DESK + tuple(ADMIN)))
	return [{"label": model.PENDING_PAGE, "url": pending_url(property), "roles": roles}]


@frappe.whitelist(methods=["GET"])
@require_roles(*DESK)
def folio_cfe(folio: str):
	frappe.get_doc("Folio", folio).check_permission("read")
	return invoice_print_block("Folio", folio) or {"kind": "uy_cfe", "documents": [], "contingency": False,
	                                              "needs_attention": False, "residence_missing": False,
	                                              "status_text": ""}


def invoice_currency(reservation: str) -> dict | None:
	"""La elección de la moneda de la factura para el check-in (HR-316): las dos monedas, la propuesta por la fecha
	del check-in y, en cada una, con qué cotización del BCU sale. Fuera de Uruguay, o con una propiedad en una moneda
	que no se factura con CFE, nada que elegir. Con la factura automática apagada (D-HR-153, `model.AUTO_CFE`) tampoco:
	la moneda de la factura es la del movimiento de Caja Mayor, y Kamra oculta el paso del check-in con `None`."""
	if not model.AUTO_CFE:
		return None
	res = frappe.get_doc("Reservation", reservation)
	if not connector.is_uruguay(res.property):
		return None
	try:
		home = connector._currency(res.property)
	except connector.FiscalError:
		return None
	try:
		fx, day = connector.fx_quote(res.property, "USD")
	except connector.FiscalError:
		fx, day = None, None
	return model.currency_choice(home, res.check_in_date, fx, day)


def set_invoice_currency(doc, currency: str) -> None:
	"""La moneda que eligió recepción, en la reserva que kamra.api.check_in va a guardar con el huésped en casa: la
	tarea del CFE del check-in la toma de ahí (connector.queue_task)."""
	if currency not in model.INVOICE_CURRENCIES:
		frappe.throw(texts.BAD_CURRENCY.format(currency=currency or "-"))
	doc.flags.invoice_currency = currency


@frappe.whitelist(methods=["GET"])
@require_roles(*DESK)
def preview(reservation: str):
	"""Qué IVA llevaría cada noche si el check-in fuera ahora (no guarda nada). Sin la residencia del huésped no hay
	noches que enseñar: `residence_missing` y el aviso (HR-304: nunca se supone)."""
	res = frappe.get_doc("Reservation", reservation)
	res.check_permission("read")
	try:
		out = connector.adjust_iva(res)
	except connector.ResidenceMissingError:
		return {"nights": [], "residence_country": None, "document_country": None, "residence_missing": True,
		        "copy_on_file": None,
		        "buyer_type": None, "warnings": [texts.RESIDENCE_MISSING]}
	warnings = [] if out["copy_on_file"] else [texts.COPY_MISSING]
	return {"nights": [{"date": ln["date"], "kind": ln["kind"], "amount": ln["amount"], "rate": ln["rate"],
	                    "reason_code": ln["reason_code"], "pending_accountant": ln["pending_accountant"]}
	                   for ln in out["lines"]],
	        "residence_country": out["guest"].get("residence_country"), "document_country": out["document_country"],
	        "residence_missing": False,
	        "copy_on_file": out["copy_on_file"], "buyer_type": out["buyer"]["type"], "warnings": warnings}


@frappe.whitelist(methods=["POST"])
@require_roles(*DESK)
def process_now(reservation: str):
	frappe.get_doc("Reservation", reservation).check_permission("read")
	result = connector.process_reservation(reservation)
	connector.commit()
	folio = connector._guest_folio(reservation)
	return {**result, "cfe": invoice_print_block("Folio", folio) if folio else None}


def _row(name: str):
	row = frappe.get_doc(connector.DOCTYPE, name)
	frappe.get_doc("Property", row.property).check_permission("read")
	return row


@frappe.whitelist(methods=["POST"])
@require_roles(*FINANCE, scope={"name": "UY CFE"})
def retry(name: str):
	row = _row(name)
	if row.status != "Needs attention":
		frappe.throw("Solo se reintenta un CFE que quedó para revisar.")
	caja = row.movement and not row.reservation  # una factura o nota de crédito de Caja Mayor (HR-485)
	if caja:
		from kamra_uy.caja import factura

		if row.kind == "Original":
			factura.check_retry(row.movement)
	frappe.db.set_value(connector.DOCTYPE, name, {"status": "Pending", "error": ""})
	if caja:
		# sale por su movimiento, no por una reserva (HR-486)
		result = factura.process_movement(row.movement)
		connector.commit()
		return {**result, "cfe": None, "movement": row.movement}
	return process_now(row.reservation)


@frappe.whitelist(methods=["POST"])
@require_roles(*DESK, scope={"name": "UY CFE"})
def record_manual(name: str, via: str, type_code: int, serie: str, number: str, issued_at: str,
                  cae_id: str | None = None, security_code: str | None = None, note: str | None = None,
                  correction_reason: str | None = None, unverified_ok: int | str = 0):
	"""El CFE se hizo a mano (portal de Factura Express o papel): core deja de intentarlo y Kamra guarda su serie y
	número. Lo hace recepción desde /facturas (HR-304), para que al conectar Gsoft no salga dos veces. Uno ya registrado
	a mano se corrige igual, con su motivo, y el mismo tipo, serie y número no vale para dos: lo rechaza core (HR-460). El
	número lo apunta solo quien administra (71G): al portal no va recepción, que podría hacerla dos veces.

	Si el CFE pudo llegar a Gsoft, core le pregunta antes: si ya lo emitió, vuelve ESE (`already_issued`) y no se apunta nada;
	si no lo puede saber, 409 con `unverified` en la respuesta, y solo sigue con `unverified_ok`."""
	row = _row(name)
	if row.kind == "Reconcile" or not row.core_cfe_id:
		frappe.throw(texts.NOT_IN_CORE_YET)
	correcting = model.by_hand(row)
	if not correcting and not model.is_pending(row):
		frappe.throw(texts.NOT_BY_HAND)
	if correcting and not (correction_reason or "").strip():
		frappe.throw(texts.CORRECTION_REASON)
	if not correcting and not _is_admin():
		frappe.throw(texts.BY_ADMIN, frappe.PermissionError)
	try:
		body = model.manual_issue(row.cfe_type, via, type_code, serie, number, issued_at, note,
		                          correction_reason if correcting else None)
	except ValueError as e:
		frappe.throw(str(e))
	body.update({k: v for k, v in {"cae_id": cae_id, "security_code": security_code}.items() if v})
	if cint(unverified_ok):
		body["unverified_ok"] = True
	_, client = connector.client_for(row.property)
	# una clave por pulsación: la misma con otro número sería un conflicto, y core guarda sus 4xx: «no se pudo comprobar» no
	# puede quedarse contestado al volver a probar. Apuntarla dos veces no puede: core pide el motivo a la segunda
	attempt = hashlib.sha256(json.dumps([str(now_datetime()), body], sort_keys=True).encode()).hexdigest()[:16]
	try:
		cfe = client.post(f"/v1/fiscal/cfe/{row.core_cfe_id}/manual-issue", body,
		                  idempotency_key=model.idempotency_key(frappe.local.site, f"{name}:manual:{attempt}"))
	except CoreError as e:
		if e.code == "cfe_unverified":
			frappe.local.response["unverified"] = True
			frappe.throw(e.detail, Unverified)
		if e.status != 422 or not e.errors:
			raise
		frappe.throw("; ".join(str(x.get("message")) for x in e.errors))
	connector.store_cfe(name, cfe, status="Sent")
	if not correcting and cfe.get("issued_via") == "provider":  # Gsoft ya la había emitido: es esa
		return {**model.cfe_fields(cfe), "already_issued": True}
	# lo que se registró y cada corrección, con quién la hizo
	request = json.loads(row.request_json or "{}")
	history = [*(request.get("manual_history") or []), {**body, "by": frappe.session.user, "at": str(now_datetime())}]
	frappe.db.set_value(connector.DOCTYPE, name, "request_json",
	                    json.dumps({**request, "manual": body, "manual_history": history}))
	return model.cfe_fields(cfe)


def pending(property: str, day: str | None = None) -> dict:
	"""Lo que /facturas enseña de una propiedad (HR-304): los CFE sin emitir (`model.is_pending`; con
	`day`, solo los pedidos ese día, la lista del día para el portal) con lo que hay que copiar en el portal, y las
	reservas cuyo comprobante espera a la residencia del huésped."""
	rows = frappe.get_all(connector.DOCTYPE, filters={"property": property, "kind": ["!=", "Reconcile"]},
	                      fields=["name", "kind", "status", "core_status", "reservation", "movement", "cfe_type", "currency",
	                              "total", "lines_json", "core_cfe_id", "contingency_since", "overdue", "error",
	                              "creation", "issue_date", "reference_number", "request_json", "references_cfe",
	                              "source_currency", "source_fx_rate", "reason"],
	                      order_by="creation asc, name asc")
	rows = [r for r in rows if model.is_pending(r) and (not day or str(r.creation)[:10] == day)]
	guests = dict(frappe.get_all("Reservation", filters={"name": ["in", [r.reservation for r in rows] or [""]]},
	                             fields=["name", "guest_name"], as_list=True))
	admin = _is_admin()
	items = []
	for r in rows:
		request = json.loads(r.request_json or "{}")
		lines = json.loads(r.lines_json) if r.lines_json else None
		original = {}
		if r.kind == "Credit note" and r.references_cfe:
			# la nota de crédito va a nombre de quien va su factura, con sus conceptos, su moneda y su tipo de cambio: de
			# ella solo se guarda qué se devuelve (HR-316, HR-460)
			original = frappe.db.get_value(connector.DOCTYPE, r.references_cfe, [
				"request_json", "lines_json", "source_currency", "source_fx_rate", "cfe_type", "serie", "number", "issued_at",
				"issue_date", "issued_via", "status", "core_status", "reference_number"], as_dict=True) or {}
			request = json.loads(original.get("request_json") or "{}")
			lines = model.credited_lines(lines, json.loads(original.get("lines_json") or "[]"))
		source = original or r
		currency = r.currency or request.get("currency") or ""
		cfe_type = r.cfe_type or (f"nc-{original['cfe_type']}" if original.get("cfe_type") else None)
		way = model.pending_way(r, now_datetime())
		lacks_doc = r.error == forfeit.DOC_MISSING
		items.append({
			"name": r.name, "of": model.invoice_of(r), "reservation": r.reservation, "guest_name": guests.get(r.reservation) or "",
			"kind": r.kind, "title": model.TYPE_TITLES.get(cfe_type or "", texts.TYPE_PENDING),
			"currency": currency, "total": r.total or "",
			"fx": model.fx_note(currency, source.get("source_currency"), request.get("fx_rate"), source.get("source_fx_rate")),
			"created": str(r.creation)[:16], "date": str(r.issue_date) if r.issue_date else "", "buyer": request.get("buyer") or {},
			"corrects": model.corrects(original) if original else "", "reason": (r.reason or "") if original else "",
			"lines": [{"description": ln.get("description"), "amount": ln.get("unit_amount") or ln.get("amount"),
			           "rate": ln.get("rate")} for ln in lines or []],
			"way": way,
			# a quien administra le basta el motivo (`why`): «llame al Gerente» es él
			"way_text": "" if lacks_doc or (not way and admin and r.error) else model.way_text(way, admin) if way else model.stopped_text(r),
			"why": (r.error or "") if admin and way in (None, model.CALL) and not lacks_doc else "",
			"in_core": bool(r.core_cfe_id), "overdue": bool(r.overdue),
			"recordable": model.recordable(r) and admin,
			# un solo aviso por factura (72B): lo que se hace con ella (`way_text`) o, si es la seña sin el documento del
			# comprador (HR-347), qué falta. El estado de core al lado lo repetía o decía lo contrario
			"state": forfeit.DOC_MISSING if lacks_doc else "",
			"codes": model.type_codes(r.cfe_type),
		})
	def waiting(error: str) -> list[str]:
		return sorted(set(frappe.get_all(connector.DOCTYPE, pluck="reservation", filters={
			"property": property, "kind": "Reconcile", "status": "Pending", "error": error})))

	return {"items": items, "residence_missing": waiting(texts.RESIDENCE_MISSING),
	        "number_missing": waiting(texts.NUMBER_MISSING), "recorded": recorded(property, day)}


RECORDED_SHOWN = 50


def recorded(property: str, day: str | None = None) -> list[dict]:
	"""Los CFE cuyo número registró una persona, para corregirlo si se copió mal (HR-460): los últimos o, con `day`, los
	pedidos ese día."""
	asked = {"creation": ["between", [f"{day} 00:00:00", f"{day} 23:59:59.999999"]]} if day else {}
	rows = frappe.get_all(connector.DOCTYPE, filters={
		"property": property, "kind": ["!=", "Reconcile"], "status": "Sent", "core_status": "issued",
		"issued_via": ["in", list(model.MANUAL_VIAS)], **asked}, order_by="issued_at desc, name desc",
		fields=["name", "reservation", "movement", "cfe_type", "serie", "number", "issued_at", "issued_via", "currency", "total",
		        "request_json"], limit=None if day else RECORDED_SHOWN)
	guests = dict(frappe.get_all("Reservation", filters={"name": ["in", [r.reservation for r in rows] or [""]]},
	                             fields=["name", "guest_name"], as_list=True))
	out = []
	for r in rows:
		manual = json.loads(r.request_json or "{}").get("manual") or {}
		codes = model.type_codes(r.cfe_type)
		out.append({"name": r.name, "of": model.invoice_of(r), "reservation": r.reservation, "guest_name": guests.get(r.reservation) or "",
		            "title": model.TYPE_TITLES.get(r.cfe_type or "", texts.TYPE_PENDING), "serie": r.serie or "",
		            "number": r.number or "", "currency": r.currency or "", "total": r.total or "", "via": r.issued_via,
		            "issued_at": model.issued_local(r.issued_at), "codes": codes, "code": manual.get("type_code") or codes[0]})
	return out
