"""La señal «conserje» del vigía (HR-386; kamra_uy/health/checks.py la publica en /api/method/kamra_uy.health.status).

- Sin `conserje_base_url`: rojo si algún asistente de mensajes de Kamra está encendido (le faltaría a quién avisar); si
  no, «off».
- Rojo si el conserje no contesta `200 {ok: true, db: "up"}` en /v1/health, si falta el secreto, si una propiedad con el
  asistente encendido no tiene ajustes en el conserje o llegó al tope de gasto del mes (D-SIA-15), o si la cola tiene
  envíos sin entregar (Failed de las últimas 24 h, o Pending con 3 intentos o más).
- Si no, verde con el gasto del mes.

Ningún detalle lleva textos, números de teléfono ni el secreto.
"""

from __future__ import annotations

from urllib.parse import quote

import frappe
from frappe.utils import add_to_date, flt

from kamra_uy.conserje import client, outbox

ASSISTANT = "Messaging Assistant Settings"
STUCK_ATTEMPTS = 3
FAILED_HOURS = 24


def _result(status: str, detail: str) -> dict:
	return {"status": status, "detail": detail}


def _timeout() -> int:
	from kamra_uy.health.checks import setting

	return setting("hr_health_conserje_timeout")


def check(now) -> dict:
	"""{"status": "ok" | "fail" | "off", "detail": …}"""
	enabled = frappe.get_all(ASSISTANT, filters={"enabled": 1}, pluck="property", order_by="property asc")
	conf = client.conf()
	if not conf:
		if enabled:
			return _result("fail", "el asistente está encendido y falta conserje_base_url")
		return _result("off", "sin conserje")
	if not client.secret_ok(conf[1]):
		return _result("fail", "falta conserje_signing_secret o tiene menos de 32 caracteres")
	c = client.ConserjeClient(conf[0], conf[1], timeout=_timeout(), session=outbox._session())
	code, body = c.health()
	if code is None:
		return _result("fail", f"el conserje no responde ({body.get('error') or 'sin respuesta'})")
	if code != 200 or body.get("ok") is not True or body.get("db") != "up":
		return _result("fail", f"el conserje contesta {code}")

	problems, spend = [], 0.0
	for property in enabled:
		code, status = c.request("GET", f"/v1/properties/{quote(property, safe='')}/status")
		if code != 200:
			problems.append(f"{property}: el estado contesta {code if code is not None else 'nada'}")
			continue
		spend += flt(status.get("spend_month_usd"))
		if not status.get("settings_updated_at"):
			problems.append(f"{property}: sin ajustes en el conserje")
		if status.get("over_cap"):
			problems.append(f"{property}: tope de gasto del mes alcanzado ({flt(status.get('spend_month_usd')):.2f} de "
			                f"{flt(status.get('cap_usd')):.2f} USD)")

	failed = frappe.db.count(outbox.DT, {"status": "Failed", "modified": (">=", add_to_date(now, hours=-FAILED_HOURS))})
	stuck = frappe.db.count(outbox.DT, {"status": "Pending", "attempts": (">=", STUCK_ATTEMPTS)})
	if failed + stuck:
		problems.append(f"{failed + stuck} envíos al conserje sin entregar")
	if problems:
		return _result("fail", "; ".join(problems))
	return _result("ok", f"responde; gasto del mes {spend:.2f} USD")
