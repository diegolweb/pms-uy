"""La señal «conserje» del vigía (HR-386; kamra_uy/health/checks.py la publica en /api/method/kamra_uy.health.status).

- Sin `conserje_base_url`: rojo si algún asistente de mensajes de Kamra está encendido (le faltaría a quién avisar); si
  no, «off».
- Rojo si el conserje no contesta `200 {ok: true, db: "up"}` en /v1/health, si falta el secreto, si una propiedad con el
  asistente encendido no tiene ajustes en el conserje o llegó al tope de gasto del mes (D-SIA-15), o si la cola tiene
  envíos sin entregar (Failed de las últimas 24 h, o Pending con 3 intentos o más).
- Rojo también (HR-397, S-50, S-53 y S-82; del estado del conserje, HR-396) si una propiedad lleva 5 turnos seguidos
  con error (solo si su último turno es de las últimas 24 h: arreglada la causa, no sigue rojo para siempre) o el 20 %
  de los turnos de la última hora acabó en error, con 2 errores como mínimo (un fallo suelto en una hora tranquila no
  avisa; HR-397b) (Claude caído, sin saldo o con la clave revocada; Channex caído), si llegó al tope de turnos por hora
  del hotel, o si la guarda frenó 10 respuestas o más en la última hora (un ataque o una IA que se desvía). Un
  conserje viejo que no da esos campos no pone rojo.
- Si no, verde con el gasto del mes.

Ningún detalle lleva textos, números de teléfono ni el secreto.
"""

from __future__ import annotations

from datetime import datetime
from urllib.parse import quote
from zoneinfo import ZoneInfo

import frappe
from frappe.utils import add_to_date, cint, flt, get_system_timezone

from kamra_uy.conserje import client, outbox

ASSISTANT = "Messaging Assistant Settings"
STUCK_ATTEMPTS = 3
FAILED_HOURS = 24
ERRORS_IN_A_ROW = 5
IN_A_ROW_HOURS = 24
ERROR_SHARE = 0.20
MIN_ERRORS = 2
GUARD_TRIPS_PER_HOUR = 10


def _result(status: str, detail: str) -> dict:
	return {"status": status, "detail": detail}


def _timeout() -> int:
	from kamra_uy.health.checks import setting

	return setting("hr_health_conserje_timeout")


def _hours_since(iso, now) -> float | None:
	"""Las horas entre `iso` (ISO del conserje, en UTC) y `now` (la hora del sitio); None si no se sabe."""
	try:
		at = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
	except ValueError:
		return None
	if at.tzinfo is None or now is None:
		return None
	local = at.astimezone(ZoneInfo(get_system_timezone())).replace(tzinfo=None)
	return (now - local).total_seconds() / 3600


def activity_problems(status: dict, now=None) -> list[str]:
	"""Lo que falla en la actividad de la última hora de una propiedad (el estado del conserje, HR-396). La racha de
	errores no cuenta si el último turno tiene más de 24 h (`last_turn_at`; sin él, cuenta)."""
	out = []
	in_a_row = cint(status.get("errors_in_a_row"))
	since = _hours_since(status.get("last_turn_at"), now) if status.get("last_turn_at") else None
	if since is not None and since > IN_A_ROW_HOURS:
		in_a_row = 0
	errors, turns = cint(status.get("errors_last_hour")), cint(status.get("turns_last_hour"))
	if in_a_row >= ERRORS_IN_A_ROW:
		out.append(f"{in_a_row} turnos seguidos con error")
	elif errors >= MIN_ERRORS and turns and errors / turns >= ERROR_SHARE:
		out.append(f"{errors} de {turns} turnos con error en la última hora")
	if status.get("property_cap_reached"):
		out.append(f"tope de turnos por hora del hotel alcanzado ({cint(status.get('model_turns_last_hour'))} de "
		           f"{cint(status.get('max_turns_per_hour_property'))})")
	if (trips := cint(status.get("guard_trips_last_hour"))) >= GUARD_TRIPS_PER_HOUR:
		out.append(f"la guarda frenó {trips} respuestas en la última hora")
	return out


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
		problems += [f"{property}: {p}" for p in activity_problems(status, now)]

	failed = frappe.db.count(outbox.DT, {"status": "Failed", "modified": (">=", add_to_date(now, hours=-FAILED_HOURS))})
	stuck = frappe.db.count(outbox.DT, {"status": "Pending", "attempts": (">=", STUCK_ATTEMPTS)})
	if failed + stuck:
		problems.append(f"{failed + stuck} envíos al conserje sin entregar")
	if problems:
		return _result("fail", "; ".join(problems))
	return _result("ok", f"responde; gasto del mes {spend:.2f} USD")
