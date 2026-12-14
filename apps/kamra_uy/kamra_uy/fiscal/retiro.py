"""La retirada de lo que el camino viejo dejó preparado y nunca se emitió (HR-486, D-HR-153, C1 del fundador: retirar).

Desde D-HR-153 ningún CFE sale solo: la factura sale de Caja Mayor (kamra_uy.caja.factura). Lo que la factura
automática del check-in, el cierre de la cuenta, la anulación o la seña perdida dejaron a medias se retira, sin emitir:

- `listar()`: las filas UY CFE del camino viejo (de una reserva, no de un movimiento de Caja Mayor) que no se emitieron:
  «Pending» (nunca salieron, o core no contestó), o «Sent» con core en `queued` o `contingency` (core las tiene pero no
  las emitió; con Gsoft sin conectar, todas). Por cada una: reserva, huésped, tipo, total, creada y si core la tiene.
- `retirar(names, reason)`: las que core tiene, con `POST /v1/fiscal/cfe/{id}/discard` (HR-488); la fila pasa a «Not
  needed» con el motivo en `error`. Core no avisa a Kamra al retirar: el resultado sale de la respuesta (Z1 del hub).
  Las que core no tiene (nunca se intentó mandarlas), solo en Kamra. Las notas de crédito, antes que sus facturas.

Nunca toca una emitida (`issued`, también las registradas a mano), una rechazada ni una de Caja Mayor: si `names` lleva
alguna, o una que no sale en `listar()`, no hace nada y lo dice. Tampoco una «Pending» que ya se intentó mandar sin
respuesta de core («quizá» en `listar()`): pudo llegar a core, y retirarla solo en Kamra la dejaría salir allí.

No se llama desde ninguna pantalla: lo corre el hub en el despliegue del lote, con `bench --site <sitio> execute
kamra_uy.fiscal.retiro.listar`; el fundador ve la lista, y luego `bench --site <sitio> execute
kamra_uy.fiscal.retiro.retirar --kwargs '{"names": [...], "reason": "D-HR-153: la factura sale de Caja Mayor"}'`.
"""

from __future__ import annotations

import frappe

from kamra_uy.core.client import CoreError
from kamra_uy.fiscal import connector, model

KINDS = ("Original", "Credit note")
OLD_PURPOSES = ("Check-in", "Document", "Close", "Void", "Forfeit")
UNISSUED_CORE = ("queued", "contingency")
FIELDS = ["name", "kind", "purpose", "status", "core_status", "core_cfe_id", "issued_via", "reservation", "movement",
          "property", "cfe_type", "currency", "total", "attempts", "creation"]

IN_CORE_YES, IN_CORE_NO, IN_CORE_MAYBE = "sí", "no", "quizá"


def _in_core(row) -> str:
	if row.core_cfe_id:
		return IN_CORE_YES
	return IN_CORE_MAYBE if row.attempts else IN_CORE_NO


def _old_unissued(row) -> bool:
	"""Una fila del camino viejo que no se emitió (y no es de Caja Mayor ni está registrada a mano)."""
	if row.kind not in KINDS or row.movement or not row.reservation or row.purpose not in OLD_PURPOSES:
		return False
	if model.by_hand(row):
		return False
	if row.status == "Pending":
		return True
	return row.status == "Sent" and row.core_status in UNISSUED_CORE


def _candidates() -> list:
	rows = frappe.get_all(connector.DOCTYPE, fields=FIELDS, order_by="creation asc, name asc", filters={
		"kind": ["in", list(KINDS)], "status": ["in", ["Pending", "Sent"]], "reservation": ["is", "set"],
		"purpose": ["in", list(OLD_PURPOSES)]})
	return [r for r in rows if _old_unissued(r)]


def listar() -> list[dict]:
	"""Lo preparado por el camino viejo y nunca emitido, de lo más viejo a lo más nuevo."""
	rows = _candidates()
	guests = dict(frappe.get_all("Reservation", filters={"name": ["in", [r.reservation for r in rows] or [""]]},
	                             fields=["name", "guest_name"], as_list=True))
	return [{"name": r.name, "reservation": r.reservation, "guest_name": guests.get(r.reservation) or "",
	         "kind": r.kind, "purpose": r.purpose, "cfe_type": r.cfe_type or "", "total": r.total or "",
	         "currency": r.currency or "", "status": r.status, "core_status": r.core_status or "",
	         "in_core": _in_core(r), "created": str(r.creation)} for r in rows]


def retirar(names, reason: str) -> dict:
	"""Retira las filas `names` (todas de `listar()`) con el motivo `reason`. Devuelve {"retired": [...], "failed":
	[{"name", "error"}]}: lo que core no deja retirar (un intento en vuelo, o el proveedor no sabe si lo emitió) queda
	como estaba, con el porqué de core."""
	if isinstance(names, str):
		names = frappe.parse_json(names) if names.strip().startswith("[") else [names]
	names = list(dict.fromkeys(n for n in names or [] if n))
	reason = (reason or "").strip()
	if not names:
		frappe.throw("Sin filas que retirar.")  # (solo lo lee el hub, en bench)
	if not reason:
		frappe.throw("Falta el motivo de la retirada.")  # (solo lo lee el hub, en bench)
	rows = {r.name: r for r in frappe.get_all(connector.DOCTYPE, fields=FIELDS, filters={"name": ["in", names]})}
	refused = [n for n in names if n not in rows or not _old_unissued(rows[n])]
	maybe = [n for n in names if n in rows and n not in refused and _in_core(rows[n]) == IN_CORE_MAYBE]
	if refused or maybe:
		# nada a medias: con una sola fila que no toca, no se retira ninguna
		parts = []
		if refused:
			parts.append(f"no son lo preparado y nunca emitido del camino viejo: {', '.join(refused)}")
		if maybe:
			parts.append(f"se intentó mandarlas y core no contestó (pudieron llegar): {', '.join(maybe)}")
		frappe.throw("No se retira nada; " + "; ".join(parts) + ".")  # (solo lo lee el hub, en bench)
	order = sorted(names, key=lambda n: (rows[n].kind != "Credit note", str(rows[n].creation), n))
	out = {"retired": [], "failed": []}
	for name in order:
		row = rows[name]
		if row.core_cfe_id:
			try:
				_, client = connector.client_for(row.property)
				cfe = client.post(f"/v1/fiscal/cfe/{row.core_cfe_id}/discard", {"reason": reason[:250]},
				                  idempotency_key=f"{model.idempotency_key(frappe.local.site, name)}:discard")
			except CoreError as e:
				out["failed"].append({"name": name, "error": str(e)[:500]})
				continue
			if cfe.get("status") != "discarded":
				out["failed"].append({"name": name, "error": f"core contestó «{cfe.get('status')}»"})
				continue
			connector.store_cfe(name, cfe, status="Not needed")
		frappe.db.set_value(connector.DOCTYPE, name, {"status": "Not needed", "error": reason[:1000]})
		connector.commit()
		out["retired"].append(name)
	return out
