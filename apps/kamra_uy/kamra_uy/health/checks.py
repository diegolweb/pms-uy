"""Las señales de salud de Kamra (HR-21), las que lee /api/method/kamra_uy.health.status y vigila el vigía.

Cada señal da {"status": "ok" | "fail" | "off", "detail": texto para el fundador}. «off» es «no aplica aquí» (sin
conexión de Channex, sin facturación electrónica, sin core): nunca avisa. Los umbrales salen de site_config.json
(`bench --site S set-config -p hr_health_… N`), con los valores de DEFAULTS:

- programador: el latido de kamra_uy/health/beat.py tiene más de 1,75 ticks del programador de Frappe (7 min con su
  tick de 4 min; nunca menos de 5; o hr_health_scheduler_minutes), o el programador está apagado (desactivado, en
  pausa o en mantenimiento). Con el vigía mirando cada minuto, parar el programador avisa en 4-9 min.
- revisiones: una revisión de Channex (Channel Booking Revision, HR-15) de una conexión activa lleva más de 15 min sin
  acusar (Received, Applied o Failed): una reserva que Kamra no tomó, o que tomó y Channex seguirá mandando. O Channex
  lleva más de 25 min seguidos sin contestar a la lectura de reservas (feed_down_since de la conexión, HR-445).
- ari: Channex rechazó un envío de disponibilidad o tarifas (HR-16), o un valor suelto (HR-451): filas de Channel ARI Outbox de las
  últimas 24 h (el barrido de cada noche lo vuelve a mandar; una sincronización completa enviada después las da por
  arregladas) o el último envío de la conexión en «FAILED». O hay cambios esperando a salir desde hace más de 25 min
  (filas «Pending» o «Sending»: Channex no contesta y Kamra reintenta, HR-445).
- cfe: en Kamra, filas de UY CFE «Pending» de más de 30 min (no llegaron a core) o «Needs attention» (Finanzas tiene
  que mirarlas); en core (listCfe, la clave de la propiedad con el alcance `read`), CFE en cola de más de 30 min o en
  contingencia. Mientras no haya proveedor, cada factura nace en contingencia y recepción copia después su número: esas
  solo cuentan fuera de plazo (HR-454). Core que no contesta también es rojo: no se puede facturar.
- correo: algún correo lleva más de 30 min sin salir (kamra_uy/notifications/cola.py, HR-454). «off» con el correo
  silenciado (dev).
- cobros: los 2 últimos intentos de cobrar por Mercado Pago, o más, no tuvieron respuesta (kamra_uy/payments/estado.py).
- trabajos: un trabajo diario de Kamra falló, se quedó a medias o lleva más de 26 h sin acabar bien (health/trabajos.py).
- errores: 5 o más Error Log en los últimos 60 min (con los títulos más repetidos, filtrados). No cuentan los rechazos
  del mantenimiento de un despliegue («Session Stopped», que Frappe apunta minutos después) ni los de la cola de correo,
  que tiene su señal.
- disco: la carpeta del sitio (el volumen `sites`) está al 90 % o más.
- core: /health de core (la red interna, hr_core_base_url) no contesta 200 con status ok.
- conserje: el asistente de los mensajes (HR-386, kamra_uy/conserje/health.py): no responde, le faltan los ajustes de
  una propiedad encendida, llegó al tope de gasto del mes o tiene envíos sin entregar (hr_health_conserje_timeout).
- vigia: el vigía de producción lleva más de 10 min sin mirar (health/beat.py, HR-462): es para el vigilante de fuera, que
  lee esta página sin token. «off» si nunca miró (dev, o un servidor donde aún no está instalado).

Ningún detalle lleva datos de huéspedes: lo que viene de un texto libre (títulos de errores, el último envío a
Channex) pasa por kamra_uy/health/scrub.py.
"""

from __future__ import annotations

import hmac
import math
import shutil
from collections import Counter
from datetime import UTC, datetime, timedelta, timezone

import frappe
from frappe.utils import add_to_date, cint, get_datetime, now_datetime

from kamra_uy.core.client import CoreError
from kamra_uy.fiscal import connector
from kamra_uy.health import beat, scrub

CACHE_KEY = "kamra_uy:health:report"
CACHE_SECONDS = 30
TOKEN_HEADER = "X-HR-Health-Token"
TOKEN_CONF = "hr_health_token"
DEFAULTS = {
	"hr_health_revision_minutes": 15,
	"hr_health_channex_minutes": 25,
	"hr_health_ari_hours": 24,
	"hr_health_cfe_minutes": 30,
	"hr_health_mail_minutes": 30,
	"hr_health_payments_max": 2,
	"hr_health_jobs_hours": 26,
	"hr_health_errors_minutes": 60,
	"hr_health_errors_max": 5,
	"hr_health_disk_percent": 90,
	"hr_health_core_timeout": 5,
	"hr_health_conserje_timeout": 5,
	"hr_health_vigia_minutes": 10,
}
CHANNEX = "Channex"
# HR-454: con qué error nace en contingencia un CFE que core no puede emitir solo (services/core fiscal/cfe/texts.ts)
NO_PROVIDER = ("provider_not_configured", "rules_pending_accountant")
SESSION_STOPPED = "Session Stopped"


def setting(key: str) -> int:
	value = frappe.conf.get(key)
	return DEFAULTS[key] if value in (None, "") else cint(value)


def _ok(detail: str) -> dict:
	return {"status": "ok", "detail": detail}


def _fail(detail: str) -> dict:
	return {"status": "fail", "detail": detail}


def _off(detail: str) -> dict:
	return {"status": "off", "detail": detail}


def _n(count: int, one: str, many: str) -> str:
	return f"{count} {one if count == 1 else many}"


def _minutes(now: datetime, then) -> int:
	return int((now - get_datetime(then)).total_seconds() // 60)


# ── programador ─────────────────────────────────────────────────────────────────────────────────────────────────
def _scheduler_inactive() -> bool:
	from frappe.utils.scheduler import is_scheduler_inactive

	return is_scheduler_inactive(verbose=False)


def _scheduler_tick() -> int:
	"""Cada cuántos segundos encola Frappe los trabajos programados (scheduler_tick_interval; 240 por defecto en
	Frappe 16): un cron «* * * * *» corre una vez por tick, no cada minuto."""
	from frappe.utils.scheduler import get_scheduler_tick

	return get_scheduler_tick()


def scheduler_limit_minutes() -> int:
	"""hr_health_scheduler_minutes, o 1,75 ticks (7 min con el tick de 4 min), nunca menos de 5: un latido que llega
	un tick tarde no es una alarma, y parar el programador sigue avisando en menos de 10 min."""
	explicit = frappe.conf.get("hr_health_scheduler_minutes")
	if explicit not in (None, ""):
		return cint(explicit)
	return max(5, math.ceil(_scheduler_tick() * 1.75 / 60))


def programador(now: datetime) -> dict:
	if _scheduler_inactive():
		return _fail("el programador está apagado (desactivado, en pausa o en mantenimiento)")
	last = beat.last()
	if last is None:
		return _fail("el programador todavía no dio ningún latido")
	age = (now - last).total_seconds()
	limit = scheduler_limit_minutes()
	if age > limit * 60:
		return _fail(f"el último latido fue hace {int(age // 60)} min (más de {limit} min): el programador o los "
		             "trabajadores están parados")
	return _ok(f"último latido hace {max(0, int(age))} s")


# ── Channex ─────────────────────────────────────────────────────────────────────────────────────────────────────
def _channex_connections(fields=("name",)) -> list:
	return frappe.get_all("Channel Manager Connection", filters={"provider": CHANNEX, "active": 1},
	                      fields=list(fields), order_by="name asc")


def revisiones(now: datetime) -> dict:
	found = _channex_connections(("name", "feed_down_since"))
	conns = [c.name for c in found]
	if not conns:
		return _off("sin conexión de Channex activa")
	limit = setting("hr_health_revision_minutes")
	problems = []
	down = [_minutes(now, c.feed_down_since) for c in found if c.feed_down_since]
	if down and max(down) >= setting("hr_health_channex_minutes"):
		problems.append(f"Channex no contesta desde hace {max(down)} min: las reservas nuevas, los cambios y las "
		                "cancelaciones de las plataformas no están entrando en Kamra")
	rows = frappe.get_all("Channel Booking Revision", filters={
		"connection": ["in", conns], "status": ["!=", "Acked"],
		"creation": ["<", add_to_date(now, minutes=-limit)]}, fields=["creation"], order_by="creation asc", limit=500)
	if rows:
		problems.append(f"{_n(len(rows), 'revisión', 'revisiones')} de Channex sin acusar desde hace más de {limit} min "
		                f"(la más antigua, hace {_minutes(now, rows[0].creation)} min)")
	if problems:
		return _fail("; ".join(problems))
	return _ok(f"ninguna revisión de Channex lleva más de {limit} min sin acusar")


def ari(now: datetime) -> dict:
	conns = _channex_connections(("name", "last_push_status"))
	if not conns:
		return _off("sin conexión de Channex activa")
	names = [c.name for c in conns]
	hours = setting("hr_health_ari_hours")
	since = add_to_date(now, hours=-hours)
	failed = frappe.get_all("Channel ARI Outbox", filters={"connection": ["in", names], "status": "Failed",
	                                                       "modified": [">=", since]},
	                        fields=["connection", "modified"], limit=500)
	# Channex contesta bien y aun así rechaza un valor (HR-451): la fila sale como enviada y lo dice en su detalle
	failed += frappe.get_all("Channel ARI Outbox", filters={"connection": ["in", names], "status": "Sent",
	                                                        "detail": ["like", "Rejected:%"], "modified": [">=", since]},
	                         fields=["connection", "modified"], limit=500)
	# una sincronización completa (o la pasada de cada noche, que repasa todas las fechas) enviada después de la fila
	# rechazada, y sin rechazos, la deja arreglada
	full = {}
	for row in frappe.get_all("Channel ARI Outbox", filters={"connection": ["in", names], "status": "Sent",
	                                                         "sent_at": [">=", since]},
	                          fields=["connection", "sent_at", "full", "reason", "detail"]):
		if (row.full or row.reason == "Nightly sweep") and not (row.detail or "").startswith("Rejected:"):
			full[row.connection] = max(full.get(row.connection, row.sent_at), row.sent_at)
	failed = [r for r in failed if not (r.connection in full and get_datetime(full[r.connection]) > get_datetime(r.modified))]
	problems = []
	if failed:
		problems.append(f"Channex rechazó {_n(len(failed), 'envío', 'envíos')} de disponibilidad o tarifas en las "
		                f"últimas {hours} h")
	waiting = frappe.get_all("Channel ARI Outbox", filters={
		"connection": ["in", names], "status": ["in", ["Pending", "Sending"]],
		"creation": ["<=", add_to_date(now, minutes=-setting("hr_health_channex_minutes"))]},
		fields=["creation"], order_by="creation asc", limit=500)
	if waiting:
		problems.append(f"{_n(len(waiting), 'cambio', 'cambios')} de disponibilidad o tarifas sin llegar a Channex (el más "
		                f"antiguo, hace {_minutes(now, waiting[0].creation)} min): las plataformas pueden vender lo que ya "
		                "no hay")
	for c in conns:
		status = c.last_push_status or ""
		if status.startswith("FAILED"):
			problems.append(f"el último envío de {c.name} falló ({scrub.text(status[len('FAILED: '):])[:140]})")
	if problems:
		return _fail("; ".join(problems))
	return _ok("Channex aceptó los últimos envíos")


# ── CFE ─────────────────────────────────────────────────────────────────────────────────────────────────────────
def _fiscal_properties() -> list[str]:
	props = frappe.get_all("Payment Gateway Settings", filters={"gateway": connector.GATEWAY}, pluck="property")
	return [p for p in dict.fromkeys(props) if p and connector.is_uruguay(p)]


def _core_instant(value) -> datetime | None:
	try:
		return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
	except ValueError:
		return None


def _core_cfes(prop: str, limit_minutes: int) -> tuple[int, int, int]:
	"""(en cola de más de N min, en contingencia, fuera de plazo) de la propiedad, según core (listCfe). Sin proveedor de
	factura, las de contingencia que están en plazo no cuentan: es lo normal hasta que recepción copia su número."""
	_code, client = connector.client_for(prop, timeout=setting("hr_health_core_timeout"))
	now = datetime.now(UTC)
	queued = contingency = overdue = 0
	for status in ("queued", "contingency"):
		for cfe in client.get(f"/v1/fiscal/cfe?status={status}&limit=200").get("items") or []:
			created = _core_instant(cfe.get("created_at"))
			if status == "contingency":
				by_hand = (cfe.get("error") or {}).get("code") in NO_PROVIDER
				overdue += bool(cfe.get("overdue"))
				contingency += bool(cfe.get("overdue")) or not by_hand
			elif created is None or now - created > timedelta(minutes=limit_minutes):
				queued += 1
	return queued, contingency, overdue


def cfe(now: datetime) -> dict:
	props = _fiscal_properties()
	if not props and not frappe.db.count("UY CFE"):
		return _off("sin facturación electrónica configurada")
	limit = setting("hr_health_cfe_minutes")
	cutoff = add_to_date(now, minutes=-limit)
	pending = frappe.db.count("UY CFE", {"status": "Pending", "creation": ["<", cutoff]})
	attention = frappe.db.count("UY CFE", {"status": "Needs attention"})
	problems = []
	if pending:
		problems.append(f"Kamra: {pending} sin mandar a core desde hace más de {limit} min")
	if attention:
		problems.append(f"Kamra: {attention} a revisar por Finanzas (UY CFE «Needs attention»)")
	for prop in props:
		try:
			queued, contingency, overdue = _core_cfes(prop, limit)
		except CoreError as exc:
			if exc.code == "not_configured":
				continue
			problems.append(f"no pude preguntar a core por los CFE de {prop}: {exc.code} ({exc.status or 'sin respuesta'})")
			continue
		if queued:
			problems.append(f"core ({prop}): {queued} en cola desde hace más de {limit} min")
		if contingency:
			late = f", {overdue} fuera de plazo" if overdue else ""
			problems.append(f"core ({prop}): {contingency} en contingencia{late}")
	if problems:
		return _fail("; ".join(problems))
	return _ok(f"ningún CFE pendiente de más de {limit} min")


# ── correo, cobros y trabajos (HR-454) ──────────────────────────────────────────────────────────────────────────
def correo(now: datetime) -> dict:
	from kamra_uy.notifications import cola

	if frappe.are_emails_muted():
		return _off("el correo está silenciado aquí")
	limit = setting("hr_health_mail_minutes")
	stuck = cola.atascados(now, limit)
	if stuck["n"]:
		return _fail(f"{_n(stuck['n'], 'correo', 'correos')} sin salir (el más antiguo, hace "
		             f"{_minutes(now, stuck['desde'])} min): Kamra lo sigue intentando {cola.HORAS} h y, si no sale, avisa a "
		             "recepción en la campana")
	return _ok(f"ningún correo lleva más de {limit} min sin salir")


def cobros(now: datetime) -> dict:
	from kamra_uy.payments import estado, mercadopago

	if not frappe.db.exists("Payment Gateway Settings", {"gateway": mercadopago.GATEWAY, "enabled": 1}):
		return _off("sin cobros por Mercado Pago")
	seen = estado.fallos()
	if seen["n"] >= setting("hr_health_payments_max"):
		return _fail(f"Mercado Pago no responde: {seen['n']} intentos de cobro seguidos sin salir desde hace "
		             f"{_minutes(now, seen['desde'])} min; la web y los enlaces no pueden cobrar")
	return _ok("los cobros por Mercado Pago responden")


def trabajos(now: datetime) -> dict:
	from kamra_uy.health import trabajos as jobs

	hours = setting("hr_health_jobs_hours")
	bad = jobs.problemas(now, hours)
	if bad:
		return _fail(f"{_n(len(bad), 'trabajo diario que falló', 'trabajos diarios que fallaron')} o sin acabar bien en "
		             f"{hours} h: {', '.join(bad[:3])} (Scheduled Job Log)")
	return _ok("los trabajos diarios acabaron bien")


# ── errores, disco y core ───────────────────────────────────────────────────────────────────────────────────────
def errores(now: datetime) -> dict:
	minutes, maximum = setting("hr_health_errors_minutes"), setting("hr_health_errors_max")
	rows = frappe.get_all("Error Log", filters={"creation": [">=", add_to_date(now, minutes=-minutes)]},
	                      fields=["method", "reference_doctype"], limit=1000)
	titles = [r.method or "" for r in rows
	          if r.reference_doctype != "Email Queue" and SESSION_STOPPED not in (r.method or "")]
	count = len(titles)
	text = f"{_n(count, 'error', 'errores')} en los últimos {minutes} min"
	if count < maximum:
		return _ok(text)
	top = Counter(scrub.text(t)[:80] for t in titles).most_common(3)
	return _fail(f"{text} (los más repetidos: {', '.join(f'«{t}» {n} veces' for t, n in top)})")


def _disk_usage(path: str):
	return shutil.disk_usage(path)


def disco(now: datetime) -> dict:
	total, used, free = _disk_usage(frappe.get_site_path())
	pct = round(used * 100 / total) if total else 100
	text = f"usado {pct} % ({free / 2**30:.1f} GB libres)"
	return _fail(text) if pct >= setting("hr_health_disk_percent") else _ok(text)


def core(now: datetime) -> dict:
	base = (frappe.conf.get("hr_core_base_url") or "").strip().rstrip("/")
	if not base:
		return _off("sin hr_core_base_url")
	session = connector._session()
	if session is None:
		import requests

		session = requests.Session()
	try:
		resp = session.request("GET", f"{base}/health", timeout=setting("hr_health_core_timeout"))
		body = resp.json()
	except Exception as exc:  # red, tiempo o una respuesta que no es JSON
		return _fail(f"core no responde ({type(exc).__name__})")
	if resp.status_code == 200 and body.get("status") == "ok":
		return _ok(f"core responde (versión {body.get('version') or '?'})")
	return _fail(f"core contesta {resp.status_code}: base de datos {body.get('db', '?')}, cola {body.get('queue', '?')}")


def conserje(now: datetime) -> dict:
	from kamra_uy.conserje import health as conserje_health

	return conserje_health.check(now)


# ── vigia ───────────────────────────────────────────────────────────────────────────────────────────────────────
def vigia(now: datetime) -> dict:
	last = beat.vigia_last() if frappe.conf.get(TOKEN_CONF) else None
	if last is None:
		return _off("el vigía todavía no miró nunca")
	age = _minutes(now, last)
	if age > setting("hr_health_vigia_minutes"):
		return _fail(f"el vigía no mira desde hace {age} min")
	return _ok(f"el vigía miró hace {max(age, 0)} min")


CHECKS = {"programador": programador, "revisiones": revisiones, "ari": ari, "cfe": cfe, "correo": correo,
          "cobros": cobros, "trabajos": trabajos, "errores": errores,
          "disco": disco, "core": core, "conserje": conserje, "vigia": vigia}


# ── el informe ──────────────────────────────────────────────────────────────────────────────────────────────────
def report(now: datetime | None = None) -> dict:
	"""Todas las señales. Una comprobación que se rompe es una señal roja (con el tipo del error), nunca un 500."""
	now = now or now_datetime()
	signals = {}
	for name, check in CHECKS.items():
		try:
			signals[name] = check(now)
		except Exception as exc:
			frappe.logger("kamra_uy.health").exception(f"health check {name}")
			signals[name] = _fail(f"no pude comprobarlo ({type(exc).__name__})")
	failing = any(s["status"] == "fail" for s in signals.values())
	return {"status": "fail" if failing else "ok", "checked_at": now.isoformat(timespec="seconds"), "signals": signals}


def cached_report() -> dict:
	"""El informe de los últimos CACHE_SECONDS: el endpoint lo pide cualquiera y cada informe pregunta a core."""
	cached = frappe.cache.get_value(CACHE_KEY)
	if cached:
		return cached
	fresh = report()
	frappe.cache.set_value(CACHE_KEY, fresh, expires_in_sec=CACHE_SECONDS)
	return fresh


def has_token() -> bool:
	"""La petición trae el token de site_config (cabecera X-HR-Health-Token): es el vigía de producción."""
	token = str(frappe.conf.get(TOKEN_CONF) or "")
	given = str(frappe.get_request_header(TOKEN_HEADER) or "")
	return bool(token and given and hmac.compare_digest(given.encode(), token.encode()))


def may_see_details() -> bool:
	"""El detalle, solo con el token o con sesión de System Manager."""
	if has_token():
		return True
	return frappe.session.user != "Guest" and "System Manager" in frappe.get_roles()


def public_view(full: dict) -> dict:
	"""Lo que ve cualquiera (un monitor externo, p. ej.): el estado de cada señal, sin detalle."""
	return {"status": full["status"], "checked_at": full["checked_at"],
	        "signals": {k: {"status": v["status"]} for k, v in full["signals"].items()}}
