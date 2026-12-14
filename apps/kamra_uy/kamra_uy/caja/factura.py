"""Caja Mayor: «Generar factura» y la nota de crédito de un movimiento (HR-485; D-HR-153, D-HR-154, D-HR-74, D-HR-46;
kickoff D-SC-4 a D-SC-7 y D-SC-12).

La factura sale cuando el dueño (o recepción, en la ficha de la reserva) pulsa «Generar factura», con el importe puesto a
mano en el movimiento, el IVA dentro. El contrato está pinado en el kickoff de Caja Mayor (§4 y su añadido del 13-12):

- `preview(name, buyer?)` (RES; manual, ADMIN): el tipo de comprobante, las líneas con su tasa, el comprador y lo que la
  ley pide de él y falta (`needs`), para el modal de confirmación.
- `generate(name, buyer?)` (RES; manual, ADMIN): pide el CFE a core. 409 si ya tiene factura viva; 422 con `needs` si falta
  un dato del comprador que la ley pide. Si core no contesta, la fila queda «Pending» y la manda el barrido
  (fiscal/sync.py).
- `record_manual(uy_cfe, serie, number, issued_at)` (RES la factura de un movimiento de reserva; ADMIN la de un manual y
  las notas): el puente sin Gsoft (D-HR-46), el número que dio el portal de Factura Express (fiscal.api.record_manual).
- `credit_note(name, amount, reason)` (ADMIN): la nota de crédito de core (102/112/122) por `amount` ≤ lo facturado vivo
  (`invoice.total − invoice.credited`), repartida entre las líneas de la factura en proporción, con el motivo.

Las filas UY CFE de un movimiento llevan `movement` y `purpose = "Movement"` y NO llevan `reservation`: el conector de la
reserva (`connector.covered`, la conciliación, /facturas por reserva) no las cuenta. `folio` en core = el movimiento
(`CM-00001`); `invoice_number` = `CM-00001-F1`, `-F2`… (una por original); la de la nota, `CM-00001-NC1`…; la
`Idempotency-Key`, `caja:CM-00001:F1` / `caja:CM-00001:NC1` (D-SC-5).

Después del aviso de core (`fiscal.webhook`, por `core_cfe_id`), la API del movimiento lee la factura EN VIVO de sus filas
UY CFE (`invoice_block`, `credit_notes_block`): el aviso escribe la fila con `frappe.db.set_value`, que no despierta a
ningún controlador. Los campos `invoice_*` guardados en el movimiento (el buscador y la exportación de Caja Mayor) los
pone al día `refresh_movement`: al emitir, al apuntar a mano, al pedir la nota y en cada barrido.
"""

from __future__ import annotations

import inspect
import json
import re
from decimal import Decimal

import frappe
from frappe.utils import cint, cstr, flt

from kamra.authz import ADMIN, act_as, assert_property_access
from kamra_uy.caja import rules
from kamra_uy.caja.api import RES, READ_METHODS, _money, _movement, _require_admin_for, caja_roles, is_admin
from kamra_uy.caja.rules import DOCTYPE
from kamra_uy.core.client import CoreError
from kamra_uy.fiscal import connector, forfeit, fx, model, texts

CFE = connector.DOCTYPE
CREDIT_CHILD = "UY Cash Movement Credit Note"
PURPOSE = "Movement"
BUYER_KEYS = ("name", "doc_type", "doc", "country", "rut")
DOC_TYPES = ("ci", "rut", "dni", "passport", "nife", "nie", "other")  # CfeBuyer.doc_type de core
YES, NO = rules.RESIDENT
# «No» sin el país del documento todavía: solo para la vista previa (determineIva decide la residencia por
# `document.country`, y cualquier país que no sea UY es no residente). `generate` pide el país antes (`needs`).
UNKNOWN_FOREIGN = "ZZ"
# El tope del e-Ticket sin identificar al receptor (Tabla E): 5.000 UI netas, con la UI al cierre del año anterior. Copia
# de services/core/config/cfe.uy.yaml (`eticket_identification`) para que el modal pida el documento ANTES de emitir;
# quien decide es core, y su 422 en /body/buyer/doc_number también vuelve como `needs`.
ETICKET_ID_UI = Decimal("5000")
UI_VALUE = Decimal("6.4234")
TOTAL_ROOM_KIND, FORFEIT_KIND = "room", "forfeit"
FULL_TOLERANCE = Decimal("0.005")

LINE_RESERVATION = "Alojamiento · Reserva {reservation}"  # D-SC-6 (sale en el CFE)
LINE_MANUAL = "Alojamiento"  # un manual sin descripción (sale en el CFE)
ALREADY_INVOICED = "El movimiento ya tiene factura: para corregirla, primero una nota de crédito."
NOT_POSITIVE = "Solo se factura un movimiento con monto mayor que 0."
NEEDS_RESIDENT = "Indique en el movimiento si es «Residente uruguayo» antes de facturar."
NEEDS_BUYER = "Faltan datos del comprador que la ley pide para esta factura."
SPLIT_REFUSED = ("El servicio de facturación pide partir esta factura en dos comprobantes; no se emitió. "
                 "Avise a Finanzas.")  # D-SC-6 (no se parte solo)
NO_LIVE_INVOICE = "El movimiento no tiene una factura viva que acreditar."
NOTE_NOT_YET = "La factura todavía no salió: la nota de crédito se pide cuando salga."
BAD_NOTE_AMOUNT = "El importe de la nota de crédito tiene que ser mayor que 0 y como mucho {live} {currency}."
NEEDS_REASON = "Escriba el motivo de la nota de crédito."
NOT_A_MOVEMENT_CFE = "Ese comprobante no es de un movimiento de Caja Mayor."
UNKNOWN_TYPE = "Todavía no se sabe el tipo de este comprobante: se podrá apuntar cuando el servicio lo decida."
WAITS_FOR_ORIGINAL = "La nota de crédito espera a que salga su factura."
NEVER_ISSUED = ("Esta factura no llegó a emitirse: no lleva nota de crédito. Corrija los datos y use «Generar "
                "factura».")
CORE_DOWN = ("El servicio de facturación no contesta: no se puede calcular el IVA ahora. La factura se puede emitir igual "
             "y sale sola cuando vuelva.")


class NeedsBuyer(frappe.ValidationError):
	"""Falta un dato del comprador que la ley pide (422; en la respuesta, `needs`)."""

	http_status_code = 422


class Unprocessable(frappe.ValidationError):
	http_status_code = 422


class CoreDown(frappe.ValidationError):
	"""La vista previa necesita a core (las tasas): sin él, 503; «Emitir factura» sí funciona y sale sola al volver."""

	http_status_code = 503


def _retryable(error: CoreError) -> bool:
	"""Lo que se arregla reintentando (como connector.process_reservation): core no contesta, la clave sin permiso."""
	return error.retryable or error.status is None or error.status in connector.KEY_REFUSED


class WaitingForOriginal(connector.ResidenceMissingError):
	"""La nota de crédito no sale hasta que su factura llegue a core: la fila espera «Pending», sin pasar a Finanzas."""


# --- la factura, leída de sus filas UY CFE ------------------------------------------------------------------------

def _state(row) -> str:
	if row.get("status") == "Needs attention" or row.get("core_status") == "rejected":
		return "needs_attention"
	if row.get("status") == "Sent" and row.get("core_status") == "issued":
		return "issued"
	return "pending"


def _dead(row) -> bool:
	"""Una factura que core nunca emitió y ya no va a salir sola: parada («Needs attention») sin CFE en core, o rechazada.
	No está viva (ni bloquea «Generar factura» ni lleva nota de crédito); la siguiente la retira y sale con el número
	siguiente."""
	return (row.kind == "Original" and _state(row) == "needs_attention"
	        and (not row.get("core_cfe_id") or row.get("core_status") == "rejected"))


def _issued_date(row) -> str | None:
	return model.issued_local(row.get("issued_at"))[:10] or None


def _lines(row) -> list | None:
	return json.loads(row.lines_json) if row.get("lines_json") else None


def _row_total(row) -> Decimal:
	"""Lo que factura (o acredita) la fila: lo que dijo core y, antes, lo pedido."""
	if row.get("total"):
		return model.dec(row.total)
	lines = _lines(row)
	if lines:
		if row.kind == "Original":
			return sum((model.dec(ln["unit_amount"]) * model.dec(ln.get("quantity") or 1) for ln in lines), Decimal(0))
		return sum((model.dec(ln["amount"]) for ln in lines), Decimal(0))
	snapshot = json.loads(row.get("request_json") or "{}").get("caja") or {}
	return model.dec(snapshot.get("amount") or 0)


def _counts(row) -> bool:
	"""Una nota de crédito que acredita (como connector.covered): pedida o enviada, y no rechazada."""
	return row.status in ("Sent", "Pending") and row.core_status != "rejected"


ROW_FIELDS = ("name", "kind", "status", "core_status", "references_cfe", "cfe_type", "serie", "number", "issued_at",
              "issued_via", "cae", "dgi_status", "pdf_url", "qr_url", "total", "currency", "lines_json", "request_json",
              "core_cfe_id", "reference_number", "creation")


def _rows(movement: str) -> list:
	return frappe.get_all(CFE, filters={"movement": movement, "status": ["!=", "Not needed"]}, fields=list(ROW_FIELDS),
	                      order_by="creation asc, name asc")


def _computed(doc, rows: list | None = None) -> tuple[dict, list[dict], object]:
	"""Los campos `invoice_*` del movimiento, sus notas de crédito y la última factura (la que enseña la API), según sus
	filas UY CFE. Una factura muerta (`_dead`) se enseña, pero `invoice_cfe` (lo que hace viva la factura en
	`rules.live_invoice`) queda vacío: no bloquea «Generar factura»."""
	rows = _rows(doc.name) if rows is None else rows
	originals = [r for r in rows if r.kind == "Original"]
	current = originals[-1] if originals else None
	notes = [r for r in rows if r.kind == "Credit note"]
	values = {"invoice_cfe": None, "invoice_state": None, "invoice_cfe_type": None, "invoice_serie": None,
	          "invoice_number": None, "invoice_date": None, "invoice_by_hand": 0, "invoice_amount": 0,
	          "invoice_currency": None, "invoice_credited": 0, "invoice_cae": None, "invoice_dgi_status": None,
	          "invoice_pdf_url": None, "invoice_qr_url": None}
	if current:
		credited = sum((_row_total(n) for n in notes if n.references_cfe == current.name and _counts(n)), Decimal(0))
		values.update({
			"invoice_cfe": None if _dead(current) else current.name, "invoice_state": _state(current), "invoice_cfe_type": current.cfe_type or None,
			"invoice_serie": current.serie or None, "invoice_number": current.number or None,
			"invoice_date": _issued_date(current), "invoice_by_hand": int(model.by_hand(current)),
			"invoice_amount": flt(_row_total(current), 2), "invoice_currency": current.currency or None,
			"invoice_credited": flt(credited, 2), "invoice_cae": current.cae or None,
			"invoice_dgi_status": current.dgi_status or None, "invoice_pdf_url": current.pdf_url or None,
			"invoice_qr_url": current.qr_url or None})
	credit_notes = [{"uy_cfe": n.name, "state": _state(n), "serie": n.serie or None, "number": n.number or None,
	                 "amount": flt(_row_total(n), 2), "date": _issued_date(n)} for n in notes]
	return values, credit_notes, current


def invoice_block(doc) -> dict | None:
	"""`Movement.invoice` (contrato, añadido del 13-12, punto 4), en vivo desde su UY CFE."""
	if not doc.get("invoice_cfe") and not cint(doc.get("had_invoice")):
		return None
	values, _notes, current = _computed(doc)
	if current is None:
		return None
	return {"state": values["invoice_state"], "uy_cfe": current.name, "cfe_type": values["invoice_cfe_type"],
	        "serie": values["invoice_serie"], "number": values["invoice_number"],
	        "invoice_date": values["invoice_date"], "pdf_url": values["invoice_pdf_url"],
	        "qr_url": values["invoice_qr_url"], "total": _money(values["invoice_amount"]),
	        "currency": values["invoice_currency"], "credited": _money(values["invoice_credited"]),
	        "cae": values["invoice_cae"], "dgi_status": values["invoice_dgi_status"],
	        "by_hand": bool(values["invoice_by_hand"])}


def credit_notes_block(doc) -> list[dict]:
	"""`Movement.credit_notes`, en vivo desde sus filas UY CFE."""
	if not doc.get("invoice_cfe") and not cint(doc.get("had_invoice")):
		return []
	_values, notes, _current = _computed(doc)
	return [{**n, "amount": _money(n["amount"])} for n in notes]


def refresh_movement(name: str, resident: str | None = None) -> bool:
	"""Copia al movimiento lo que dicen sus filas UY CFE (sin Version ni `modified`: no es un cambio de una persona) y
	recalcula «La factura no coincide». `resident`: la residencia con que se emitió una factura nueva. True si cambió."""
	doc = frappe.get_doc(DOCTYPE, name)
	values, notes, current = _computed(doc)
	if values["invoice_cfe"] and values["invoice_cfe"] != doc.invoice_cfe:
		values["invoice_resident"] = resident or doc.resident
	if current is not None:
		values["had_invoice"] = 1
	before = {k: doc.get(k) for k in values}
	before["invoice_mismatch"] = cint(doc.invoice_mismatch)
	doc.update(values)
	values["invoice_mismatch"] = int(rules.mismatch(doc))
	had_notes = [(c.uy_cfe, c.state, c.serie, c.number, flt(c.amount, 2), str(c.date) if c.date else None)
	             for c in doc.get("credit_notes") or []]
	now_notes = [(n["uy_cfe"], n["state"], n["serie"], n["number"], n["amount"], n["date"]) for n in notes]
	changed = any(_differs(before.get(k), v) for k, v in values.items()) or had_notes != now_notes
	if not changed:
		return False
	doc.db_set(values, update_modified=False)
	if had_notes != now_notes:
		frappe.db.delete(CREDIT_CHILD, {"parent": name, "parenttype": DOCTYPE, "parentfield": "credit_notes"})
		for i, note in enumerate(notes, 1):
			frappe.get_doc({"doctype": CREDIT_CHILD, "name": frappe.generate_hash(length=10), "parent": name,
			                "parenttype": DOCTYPE, "parentfield": "credit_notes", "idx": i, **note}).db_insert()
	frappe.clear_document_cache(DOCTYPE, name)
	return True


def _differs(old, new) -> bool:
	if isinstance(new, (int, float)) and not isinstance(new, bool):
		return flt(old, 2) != flt(new, 2)
	return cstr(old if old is not None else "") != cstr(new if new is not None else "")


# --- el comprador ---------------------------------------------------------------------------------------------------

def _empty_buyer() -> dict:
	return dict.fromkeys(BUYER_KEYS)


def _from_model(b: dict) -> dict:
	"""El receptor de model.buyer con la forma del contrato ({name, doc_type, doc, country, rut})."""
	out = _empty_buyer()
	name = (b.get("name") or "").strip()
	out["name"] = name if name and name != model.CONSUMER_NAME else None
	if b.get("type") == "rut":
		out["rut"] = b.get("rut")
		return out
	out.update(doc_type=b.get("doc_type"), doc=b.get("doc_number"), country=b.get("country"))
	return out


def _reservation_buyer(res) -> tuple[dict, dict]:
	"""D-SC-7: el huésped (nombre, documento, país) o la empresa con RUT de la reserva, como connector.guest_inputs; y lo
	que acompaña a la factura (la copia del documento, el anexo de huéspedes, la constancia del MINTUR)."""
	try:
		inputs = connector.guest_inputs(res)
	except connector.ResidenceMissingError:  # sin el país del documento: el nombre (y la empresa); el modal pide el resto
		name = rules.guest_name(res)
		rut = None
		if res.get("company"):
			company = frappe.db.get_value("Corporate Account", res.company, ["company_name", "gstin"], as_dict=True)
			if company and model.valid_rut(re.sub(r"\D", "", company.gstin or "")):
				rut, name = company.gstin, company.company_name
		return _from_model(model.buyer(name, None, rut=rut)), {}
	extra = {"copy_url": inputs["copy_url"], "annex": inputs["annex"],
	         "mintur_agency_until": inputs["mintur_agency_until"],
	         "rut": inputs["buyer"].get("rut") if inputs["buyer"]["type"] == "rut" else None}
	return _from_model(inputs["buyer"]), extra


def _parse(buyer) -> dict:
	if buyer in (None, ""):
		return {}
	value = json.loads(buyer) if isinstance(buyer, str) else buyer
	if not isinstance(value, dict):
		frappe.throw(rules.BAD_FIELD.format(field="buyer", value=cstr(buyer)[:40]), Unprocessable)
	return value


def _merged(default: dict, given: dict) -> dict:
	"""Lo que viene del modal manda sobre lo de la reserva (también para borrar un dato, con null)."""
	out = dict(default)
	for key in BUYER_KEYS:
		if key in given:
			value = cstr(given.get(key)).strip() if given.get(key) is not None else ""
			out[key] = value or None
	if out["doc_type"]:
		out["doc_type"] = out["doc_type"].lower()
	if out["country"]:
		out["country"] = out["country"].upper()
	if out["rut"]:
		out["rut"] = re.sub(r"\D", "", out["rut"]) or None
	if out["name"]:
		out["name"] = out["name"][:150]
	if out["doc"]:
		out["doc"] = out["doc"][:40]
	return out


def _model_buyer(b: dict) -> dict:
	doc = ({"doc_type": b["doc_type"], "country": b["country"], "doc_number": b["doc"]}
	       if b["doc"] and b["doc_type"] and b["country"] else None)
	return model.buyer(b["name"], doc, rut=b["rut"] if b["rut"] and model.valid_rut(b["rut"]) else None)


def _over_threshold(lines: list[dict], currency: str, fx_rate: str | None) -> bool:
	"""Si el neto en pesos pasa el tope del e-Ticket sin identificar (Tabla E). Sin cotización no se sabe: se identifica,
	como hace core (compute.needsReceiverId)."""
	if currency != "UYU" and not fx_rate:
		return True
	net = sum((model.dec(ln["unit_amount"]) * 100 / (100 + model.dec(ln["rate"])) for ln in lines), Decimal(0))
	return net * model.dec(fx_rate or 1) > ETICKET_ID_UI * UI_VALUE


def _needs(b: dict, resident: str, lines: list[dict], currency: str, fx_rate: str | None) -> list[str]:
	"""D-SC-7: lo que la ley pide del comprador y falta. La e-Factura, el RUT con su dígito verificador y el nombre; la
	exportación (no residente) y el e-Ticket por encima del tope, nombre, tipo y número de documento y país."""
	needs: list[str] = []
	if b["rut"]:
		if not model.valid_rut(b["rut"]):
			needs.append("rut")
		if not b["name"]:
			needs.append("name")
		return needs
	given = any(b[k] for k in ("doc_type", "doc", "country"))
	identify = resident == NO or given or _over_threshold(lines, currency, fx_rate)
	if not identify:
		return needs
	if not b["name"]:
		needs.append("name")
	if not b["doc_type"] or b["doc_type"] not in DOC_TYPES or (
			b["doc_type"] == "dni" and b["country"] and b["country"] not in model.DNI_COUNTRIES):
		needs.append("doc_type")
	if not b["doc"]:
		needs.append("doc")
	if (not b["country"] or not re.fullmatch(r"[A-Z]{2}", b["country"])
	        or (resident == NO and b["country"] == model.HOME_COUNTRY)):
		needs.append("country")
	return needs


# --- las líneas y el cuerpo del CFE ---------------------------------------------------------------------------------

def _snapshot(doc, b: dict) -> dict:
	"""Lo que se confirmó en el modal: la factura sale con esto aunque el movimiento cambie después (D-SC-8)."""
	return {"amount": _money(doc.amount), "currency": doc.currency, "resident": doc.resident,
	        "payment_method": doc.payment_method, "movement_date": str(doc.movement_date),
	        "description": cstr(doc.description).strip(), "reservation": doc.reservation or None, "buyer": b}


def _kind(res) -> str:
	return FORFEIT_KIND if res is not None and res.status in forfeit.STATUSES else TOTAL_ROOM_KIND


def _night_lines(snap: dict, res, kind: str) -> list[dict]:
	"""D-SC-6: con estancia, el monto repartido entre sus noches en proporción a lo que vale cada una (connector.spread
	sobre connector.stay_lines), cada trozo con la fecha de su noche (core le pone la tasa de esa noche); sin estancia (un
	manual, la seña de una cancelada o un no-show), una línea con la fecha del movimiento."""
	pieces = []
	if res is not None and kind == TOTAL_ROOM_KIND:
		pieces = connector.spread(snap["amount"], connector._night_amounts(connector.stay_lines(res)))
	if not pieces:
		pieces = [(snap["movement_date"], model.money(snap["amount"]))]
	return [{"line_id": day, "kind": kind, "amount": piece, "date": day} for day, piece in pieces]


def _description(snap: dict, res) -> str:
	if res is None:
		return snap["description"] or LINE_MANUAL
	if res.status in forfeit.STATUSES:
		return forfeit._line_text(res)
	return LINE_RESERVATION.format(reservation=res.name)


def _guest(resident: str, b: dict) -> dict:
	"""El `guest` de determineIva desde «Residente uruguayo» (D-SC-6): Sí → documento uruguayo (o ninguno) → residente;
	No → documento extranjero con su copia → no residente (exportación)."""
	if resident == YES:
		return {"document": {"country": model.HOME_COUNTRY, "copy_on_file": False}}
	return {"document": {"country": b["country"] if b["country"] and b["country"] != model.HOME_COUNTRY
	                     else UNKNOWN_FOREIGN, "copy_on_file": True}}


def _grouped(determined: list[dict], description: str) -> list[dict]:
	"""Las noches agrupadas por tasa y motivo: casi siempre una línea; dos si la estancia cruza la alta temporada."""
	groups: dict[tuple, dict] = {}
	for ln in determined:
		key = (ln["rate"], ln["reason_code"], json.dumps(ln.get("rebate"), sort_keys=True))
		group = groups.setdefault(key, {"src": ln, "amount": Decimal(0), "rules": set()})
		group["amount"] += model.dec(ln["amount"])
		group["rules"].add(ln.get("rule_id"))
	out = []
	for i, group in enumerate(groups.values(), 1):
		src = dict(group["src"])
		if len(group["rules"]) > 1:
			src["rule_id"] = None
		out.append(model._cfe_line(f"caja-{i}", description, group["amount"], src))
	return out


def _plan(property: str, snap: dict, client=None, core_property: str | None = None) -> dict:
	"""Las líneas con su tasa (determineIva), el comprador, lo que falta de él y el cuerpo del CFE. CoreError si core no
	contesta."""
	res = frappe.get_doc("Reservation", snap["reservation"]) if snap.get("reservation") else None
	default, extra = _reservation_buyer(res) if res is not None else (_empty_buyer(), {})
	b = _merged(default, snap.get("buyer") or {})
	if core_property is None:
		core_property, client = connector.client_for(property, timeout=connector.INLINE_TIMEOUT)
	kind = _kind(res)
	buyer_block = _model_buyer(b)
	pays = [{"mode": snap["payment_method"], "amount": snap["amount"]}]
	mintur = extra.get("mintur_agency_until") if buyer_block["type"] == "rut" and b["rut"] == extra.get("rut") else None
	determined, version = connector.determine(
		client, core_property, res, _night_lines(snap, res, kind),
		{"guest": _guest(snap["resident"], b), "buyer": buyer_block, "mintur_agency_until": mintur},
		snap["currency"], pays)
	lines = _grouped(determined, _description(snap, res))
	try:
		fx_rate = connector.fx_rate(property, snap["currency"])
	except fx.FxPendingError:
		fx_rate = None
	if buyer_block["type"] == "rut":
		cfe_type = "e-factura"
	elif any(ln.get("tax_category") == model.EXPORT_CATEGORY for ln in lines):
		cfe_type = "e-factura-exportacion"
	else:
		cfe_type = "e-ticket"
	return {"buyer": b, "buyer_block": buyer_block, "lines": lines, "rules_version": version, "fx": fx_rate,
	        "needs": _needs(b, snap["resident"], lines, snap["currency"], fx_rate), "cfe_type": cfe_type,
	        "copy_url": extra.get("copy_url") if snap["resident"] == NO else None,
	        "annex": extra.get("annex") or [], "payments": pays, "core_property": core_property}


def _body(movement: str, reference_number: str, snap: dict, plan: dict) -> dict:
	"""El CFE de core: el monto es lo cobrado, con el IVA dentro (`prices_include_iva`), en la moneda del movimiento.

	`fx_rate` va (la cotización fiscal del BCU, fiscal.fx, como todo CFE de Kamra, HR-348): con
	`fx_from_provider: false` en services/core/config/cfe.uy.yaml, core responde 422 en /body/fx_rate a un CFE en dólares
	sin ella; cuando Gsoft la ponga (`true`), core no la manda al proveedor y no estorba."""
	if plan["fx"] is None:
		raise fx.FxPendingError(fx.FX_PENDING)
	body = model.cfe_request(plan["core_property"], movement, reference_number, plan["buyer_block"], snap["currency"],
	                         plan["fx"], plan["lines"], plan["payments"], plan["rules_version"], annex=plan["annex"])
	body["prices_include_iva"] = True
	return body


# --- el envío -------------------------------------------------------------------------------------------------------

def _key(row) -> str:
	"""`caja:CM-00001:F1` / `caja:CM-00001:NC1` (D-SC-5): el doble clic, o el reintento, reusa la clave → el mismo CFE."""
	return f"caja:{row.movement}:{row.reference_number.rsplit('-', 1)[1]}"


def _send(row, client) -> dict:
	"""Como connector._send, con la clave de Caja Mayor."""
	if row.kind == "Original":
		return client.post("/v1/fiscal/cfe", json.loads(row.request_json), idempotency_key=_key(row))
	original = frappe.db.get_value(CFE, row.references_cfe, "core_cfe_id")
	if not original:
		raise WaitingForOriginal(WAITS_FOR_ORIGINAL)
	body = {"reason": row.reason, "lines": model.credit_note_lines(_lines(row))}
	return client.post(f"/v1/fiscal/cfe/{original}/credit-note", body, idempotency_key=_key(row))


def _built(row) -> bool:
	return row.kind != "Original" or "lines" in json.loads(row.request_json or "{}")


def _build(row, client, core_property) -> list[str]:
	"""El cuerpo de una factura que se pidió con core caído: se calcula ahora con lo que se confirmó. Devuelve `needs`."""
	snap = json.loads(row.request_json)["caja"]
	plan = _plan(row.property, snap, client, core_property)
	if plan["needs"]:
		return plan["needs"]
	body = _body(row.movement, row.reference_number, snap, plan)
	frappe.db.set_value(CFE, row.name, {"request_json": json.dumps(body), "lines_json": json.dumps(plan["lines"]),
	                                    "document_copy": plan["copy_url"]})
	row.request_json, row.lines_json = json.dumps(body), json.dumps(plan["lines"])
	return []


def _deliver(row, client, core_property) -> str:
	"""Manda una fila a core: «sent», «pending» (core no contesta, la clave sin permiso, sin cotización, la nota que espera
	a su factura: lo reintenta el barrido) o «attention» (lo que no se arregla reintentando)."""
	try:
		if not _built(row):
			needs = _build(row, client, core_property)
			if needs:
				connector._fail(row, NeedsBuyer(f"{NEEDS_BUYER} ({', '.join(needs)})"), "Needs attention")
				return "attention"
		connector.store_cfe(row.name, _send(row, client), status="Sent")
		return "sent"
	except CoreError as e:
		retry = _retryable(e)
		connector._fail(row, e, "Pending" if retry else "Needs attention")
		return "pending" if retry else "attention"
	except connector.ResidenceMissingError as e:
		connector._fail(row, e, "Pending")
		return "pending"
	except (connector.FiscalError, ValueError) as e:
		connector._fail(row, e, "Needs attention")
		return "attention"


def process_movement(name: str) -> dict:
	"""El barrido (fiscal/sync.py): manda en orden las filas «Pending» del movimiento (la factura antes que su nota) y
	para en la primera que no sale. Devuelve {"sent", "pending", "attention"}."""
	frappe.get_doc(DOCTYPE, name, for_update=True)
	rows = frappe.get_all(CFE, filters={"movement": name, "status": "Pending"}, fields=["*"],
	                      order_by="creation asc, name asc")
	out = {"sent": 0, "pending": 0, "attention": 0}
	if rows:
		try:
			core_property, client = connector.client_for(rows[0].property)
		except CoreError as e:
			connector._fail(rows[0], e, "Pending")
			out["pending"] = len(rows)
			rows = []
		for row in rows:
			outcome = _deliver(row, client, core_property)
			out[outcome] += 1
			if outcome != "sent":
				break
			connector.commit()
	refresh_movement(name)
	return out


def _insert(values: dict) -> str:
	"""La fila UY CFE, a nombre de quien la pide (como connector._insert: la copia del documento la une el sistema)."""
	user = frappe.session.user
	with act_as("Administrator"):
		row = frappe.get_doc({"doctype": CFE, **values}).insert(ignore_permissions=True)
	row.db_set({"owner": user, "modified_by": user}, update_modified=False)
	return row.name


def _inline(name: str, client, core_property) -> None:
	"""Manda la fila recién creada en el momento; lo que no contesta queda «Pending» para el barrido. Lo que core rechaza
	por los datos (4xx) se le dice a quien pulsó, que puede corregir y volver a pulsar. Core guarda también el 4xx bajo
	la `Idempotency-Key` (solo libera los 5xx): la fila no se deshace, queda «Not needed» con el error y se guarda antes
	del error, así el número no vuelve atrás y el siguiente intento lleva la clave siguiente (`F<n+1>`, `NC<k+1>`); con
	la misma clave y otro cuerpo, core respondería 409 idempotency_conflict para siempre."""
	row = frappe.get_doc(CFE, name)
	try:
		connector.store_cfe(name, _send(row, client), status="Sent")
	except CoreError as e:
		if _retryable(e):
			connector._fail(row, e, "Pending")
			return
		connector._fail(row, e, "Not needed")
		refresh_movement(row.movement)
		connector.commit()  # el error de abajo deshace la petición: lo de core ya consumió el número
		if e.status == 422 and model.split_parts(e.errors):
			frappe.throw(SPLIT_REFUSED, Unprocessable)
		needs = _core_needs(e)
		if needs:
			_throw_needs(needs)
		frappe.throw(str(e)[:1000], Unprocessable)
	except connector.ResidenceMissingError as e:  # la nota que espera a su factura
		connector._fail(row, e, "Pending")


def _core_needs(error: CoreError) -> list[str]:
	"""El 422 de core por el comprador (compute.checkBuyer), como `needs`."""
	paths = {e.get("path") for e in error.errors if isinstance(e, dict)}
	needs = []
	if "/body/buyer/rut" in paths:
		needs.append("rut")
	if "/body/buyer/doc_number" in paths:
		needs += ["doc_type", "doc", "country"]
	if "/body/buyer/doc_type" in paths and "doc_type" not in needs:
		needs.append("doc_type")
	return needs if error.status == 422 else []


def _throw_needs(needs: list[str]) -> None:
	"""422 con `needs` en la respuesta (como `code` e `invoice` en el 409 de save_movement)."""
	frappe.local.response["needs"] = needs
	try:
		frappe.throw(NEEDS_BUYER, NeedsBuyer)
	except NeedsBuyer as e:
		e.needs = needs
		raise


# --- la API -----------------------------------------------------------------------------------------------------------

def _movement_for(name: str, *, lock: bool = False):
	doc = frappe.get_doc(DOCTYPE, name, for_update=lock)
	assert_property_access(doc.property)
	_require_admin_for(doc)  # un manual es de Caja Mayor: solo ADMIN (D-SC-4, D-SC-9)
	return doc


def _locked(name: str):
	"""El movimiento con `SELECT … FOR UPDATE`. Con dos clics a la vez, el que espera al cerrojo puede no llegar a leer
	lo que el otro confirmó: su transacción ya tiene instantánea y MariaDB (`innodb_snapshot_isolation`) responde 1020
	«Record has changed since last read» (QueryDeadlockError), como midió HR-484 en `api._insert`. Hasta aquí la
	petición solo ha leído: se deshace la transacción y se relee en una nueva, que ya ve la factura del otro clic (→ 409
	«ya tiene factura», nunca una doble ni un error de base de datos)."""
	try:
		return _movement_for(name, lock=True)
	except frappe.QueryDeadlockError:
		frappe.db.rollback()
		return _movement_for(name, lock=True)


def _retire_dead(name: str) -> None:
	"""La factura muerta (`_dead`) y las notas que la esperaban pasan a «Not needed»: la siguiente la rehace con los datos
	corregidos y el número siguiente (también el barrido deja de pararse en esa nota)."""
	for row in frappe.get_all(CFE, filters={"movement": name, "kind": "Original", "status": ["!=", "Not needed"]},
	                          fields=["name", "kind", "status", "core_status", "core_cfe_id"]):
		if not _dead(row):
			continue
		frappe.db.set_value(CFE, row.name, {"status": "Not needed", "error": texts.REDONE})
		for note in frappe.get_all(CFE, filters={"references_cfe": row.name, "kind": "Credit note",
		                                         "status": ["in", ["Pending", "Needs attention"]]}, pluck="name"):
			frappe.db.set_value(CFE, note, {"status": "Not needed", "error": texts.REDONE})


def _check_invoiceable(doc) -> None:
	doc.update(_computed(doc)[0])  # en memoria: lo que dicen ahora sus filas (una rechazada por el aviso de core, muerta)
	if rules.live_invoice(doc):
		frappe.throw(ALREADY_INVOICED, rules.CajaConflict)
	if flt(doc.amount, 2) <= 0:
		frappe.throw(NOT_POSITIVE, Unprocessable)  # un manual negativo es una salida de caja (D-SC-8)
	if doc.resident not in rules.RESIDENT:
		frappe.throw(NEEDS_RESIDENT, Unprocessable)


@frappe.whitelist(methods=READ_METHODS)
@caja_roles(*RES, scope={"name": DOCTYPE})
def preview(name: str, buyer=None):
	"""Lo que enseña el modal de «Generar factura» (D-SC-4): tipo de comprobante, líneas con su tasa (el IVA va dentro),
	el comprador y lo que la ley pide de él y falta. `buyer` (opcional): lo que ya escribió en el modal."""
	doc = _movement_for(name)
	_check_invoiceable(doc)
	try:
		plan = _plan(doc.property, _snapshot(doc, _parse(buyer)))
	except CoreError as e:
		if not _retryable(e):
			frappe.throw(str(e)[:1000], Unprocessable)
		frappe.throw(CORE_DOWN, CoreDown)
	return {"cfe_type": plan["cfe_type"],
	        "lines": [{"rate": ln["rate"], "reason_code": ln["reason_code"], "amount": ln["unit_amount"]}
	                  for ln in plan["lines"]],
	        "buyer": plan["buyer"], "needs": plan["needs"]}


@frappe.whitelist(methods=["POST"])
@caja_roles(*RES, scope={"name": DOCTYPE})
def generate(name: str, buyer=None):
	"""Emite la factura del movimiento (D-SC-4..7). Toma el movimiento con `SELECT … FOR UPDATE` antes de crear la fila
	UY CFE: con una factura viva, 409; el doble clic reusa la `Idempotency-Key` y core devuelve el mismo CFE (D-SC-5)."""
	doc = _locked(name)
	_check_invoiceable(doc)
	_retire_dead(name)
	snap = _snapshot(doc, _parse(buyer))
	n = frappe.db.count(CFE, {"movement": name, "kind": "Original"}) + 1
	reference_number = f"{name}-F{n}"
	sp = f"caja_factura_{frappe.generate_hash(length=8)}"
	frappe.db.savepoint(sp)
	values = {"kind": "Original", "purpose": PURPOSE, "status": "Pending", "property": doc.property, "movement": name,
	          "reference_number": reference_number, "currency": doc.currency,
	          "request_json": json.dumps({"caja": snap})}
	try:
		core_property, client = connector.client_for(doc.property, timeout=connector.INLINE_TIMEOUT)
		plan = _plan(doc.property, snap, client, core_property)
	except CoreError as e:
		if not _retryable(e):
			frappe.throw(str(e)[:1000], Unprocessable)
		# core no contesta: la factura queda pedida y la calcula y la manda el barrido cuando vuelva
		row = _insert(values)
		connector._fail(frappe.get_doc(CFE, row), e, "Pending")
	else:
		if plan["needs"]:
			frappe.db.rollback(save_point=sp)
			_throw_needs(plan["needs"])
		try:
			body = _body(name, reference_number, snap, plan)
		except fx.FxPendingError as e:  # sin la cotización del BCU todavía: sale sola cuando llegue
			row = _insert(values)
			connector._fail(frappe.get_doc(CFE, row), e, "Pending")
		else:
			row = _insert({**values, "request_json": json.dumps(body), "lines_json": json.dumps(plan["lines"]),
			               "document_copy": plan["copy_url"]})
			_inline(row, client, core_property)
	refresh_movement(name, resident=doc.resident)
	connector.commit()
	return _movement(frappe.get_doc(DOCTYPE, name))


def _note_lines(original, amount: Decimal) -> list[dict]:
	"""`amount` repartido entre las líneas de la factura en proporción a lo que le queda a cada una (como la nota de
	«Void» del conector, con el IVA dentro igual que la factura)."""
	lines = _lines(original)
	if not lines:
		frappe.throw(NOTE_NOT_YET, rules.CajaConflict)
	credited: dict[str, Decimal] = {}
	for note in frappe.get_all(CFE, filters={"references_cfe": original.name, "kind": "Credit note"},
	                           fields=["status", "core_status", "lines_json"]):
		if _counts(note):
			for ln in _lines(note) or []:
				credited[ln["line_id"]] = credited.get(ln["line_id"], Decimal(0)) + model.dec(ln["amount"])
	left = {ln["line_id"]: model.dec(ln["unit_amount"]) * model.dec(ln.get("quantity") or 1)
	        - credited.get(ln["line_id"], Decimal(0)) for ln in lines}
	return [{"line_id": line_id, "amount": piece} for line_id, piece in connector.spread(amount, left)]


@frappe.whitelist(methods=["POST"])
@caja_roles(*ADMIN, scope={"name": DOCTYPE})
def credit_note(name: str, amount, reason: str):
	"""La nota de crédito de la factura viva del movimiento (D-SC-8, D-HR-153 punto 5), por `amount` ≤ lo facturado vivo
	(`invoice.total − invoice.credited`, nunca el monto del movimiento). La total devuelve «Generar factura»."""
	_locked(name)
	refresh_movement(name)
	doc = frappe.get_doc(DOCTYPE, name)
	current = _computed(doc)[2]
	if current is not None and _dead(current):
		frappe.throw(NEVER_ISSUED, Unprocessable)
	if not rules.live_invoice(doc):
		frappe.throw(NO_LIVE_INVOICE, rules.CajaConflict)
	reason = cstr(reason).strip()
	if not reason:
		frappe.throw(NEEDS_REASON, Unprocessable)
	live = model.dec(model.money(flt(doc.invoice_amount, 2) - flt(doc.invoice_credited, 2)))
	text = cstr(amount).strip().replace(",", ".")
	want = model.dec(text) if re.fullmatch(r"\d+(\.\d{1,2})?", text) else Decimal(0)
	if want <= 0 or want > live + FULL_TOLERANCE:
		frappe.throw(BAD_NOTE_AMOUNT.format(live=_money(live), currency=doc.invoice_currency or ""), Unprocessable)
	original = frappe.get_doc(CFE, doc.invoice_cfe)
	lines = _note_lines(original, min(want, live))
	k = frappe.db.count(CFE, {"movement": name, "kind": "Credit note"}) + 1
	row = _insert({"kind": "Credit note", "purpose": PURPOSE, "status": "Pending", "property": doc.property,
	               "movement": name, "references_cfe": original.name, "reference_number": f"{name}-NC{k}",
	               "reason": reason[:500], "currency": original.currency, "lines_json": json.dumps(lines)})
	try:
		_, client = connector.client_for(doc.property, timeout=connector.INLINE_TIMEOUT)
	except CoreError as e:
		connector._fail(frappe.get_doc(CFE, row), e, "Pending")
	else:
		_inline(row, client, None)
	refresh_movement(name)
	connector.commit()
	return _movement(frappe.get_doc(DOCTYPE, name))


def _portal_issued_at(value: str) -> str:
	"""La fecha del portal: con hora (`AAAA-MM-DDTHH:MM`, como /facturas) o solo el día (al mediodía de Montevideo, así
	la fecha de facturación es la que se apuntó)."""
	value = cstr(value).strip()
	return f"{value}T12:00" if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) else value


@frappe.whitelist(methods=["POST"])
@caja_roles(*RES)
def record_manual(uy_cfe: str, serie: str, number: str, issued_at: str):
	"""El puente sin Gsoft (D-HR-46, D-SC-4): la serie, el número y la fecha que dio el portal de Factura Express, para la
	factura o la nota de crédito de un movimiento (envuelve fiscal.api.record_manual; core acepta el código del tipo de la
	fila, original o nota). La factura de un movimiento de reserva, RES; la de un manual y las notas, ADMIN."""
	from kamra_uy.fiscal import api as fiscal_api

	row = frappe.db.get_value(CFE, uy_cfe, ["name", "movement", "kind", "cfe_type", "references_cfe", "property"],
	                          as_dict=True)
	if not row or not row.movement:
		frappe.throw(NOT_A_MOVEMENT_CFE, frappe.DoesNotExistError)
	doc = _locked(row.movement)
	if row.kind != "Original" and not is_admin():
		frappe.throw(rules.ONLY_ADMIN_MANUAL, frappe.PermissionError)
	cfe_type = row.cfe_type
	if not cfe_type and row.kind == "Credit note":
		original_type = frappe.db.get_value(CFE, row.references_cfe, "cfe_type")
		cfe_type = f"nc-{original_type}" if original_type else None
	if cfe_type not in model.TYPE_CODES:
		frappe.throw(UNKNOWN_TYPE, Unprocessable)
	# los papeles ya los comprobó Caja Mayor (Night Auditor no está en los de /facturas): la función, sin su guarda
	inspect.unwrap(fiscal_api.record_manual)(uy_cfe, "portal", model.TYPE_CODES[cfe_type][0], serie, number,
	                                         _portal_issued_at(issued_at))
	refresh_movement(doc.name)
	connector.commit()
	return _movement(frappe.get_doc(DOCTYPE, doc.name))
