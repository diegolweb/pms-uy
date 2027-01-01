"""La cola de envíos al conserje (HR-386, D-S386-2): una fila de `UY Conserje Delivery` por envío, con su clave.

- El aviso de un mensaje nuevo del huésped (`kamra_on_guest_message` de vendor/kamra, HR-384): `POST
  /v1/events/guest-message` con el cuerpo tal cual (sin texto) e `Idempotency-Key` = `event_id`. Clave = `event_id`.
- Los ajustes de la propiedad (al guardar `UY Conserje Settings` o cambiar `Property.message_retention_days`): `PUT
  /v1/properties/{p}/settings`, armado al enviar. Clave `settings:<property>`.
- La supresión de un huésped (`privacy.erase_guest` deja su `Agent Action Log`): `POST /v1/properties/{p}/erase` con
  sus reservas, las conversaciones que cuelgan de ellas y las del asistente con su `guest`, una fila por propiedad.
  Clave `erase:<log>:<property>`. La lista se junta en el before_insert del registro (después, Kamra ya borró sus
  WhatsApp).

Cada intento lleva la misma clave (el conserje deduplica: `200 {duplicate: true}` también es éxito). Sin respuesta, 5xx,
409 o 429: reintento a 1 min, 5 min, 30 min, 2 h y 6 h (los plazos de kamra.webhooks); agotados, el aviso y los ajustes
quedan `Failed`, y la supresión sigue cada 6 h hasta entregarse. 401, 404 o 422 (y los demás 4xx): `Failed` sin
reintento y un Error Log, salvo en la supresión: su 401 se reintenta como lo demás, y su 404 es «esa propiedad no está
en el conserje»: nada que borrar.

Sin `conserje_base_url` (client.conf), cada entrada vuelve sin hacer nada: ni filas ni red. Ningún log lleva textos,
números de teléfono ni el secreto: solo claves, códigos y tipos de error.
"""

from __future__ import annotations

import hashlib
import json
from urllib.parse import quote

import frappe
from frappe.utils import add_to_date, cint, now_datetime
from kamra.lost_race import job_goes_again

from kamra_uy.conserje import client

DT = "UY Conserje Delivery"
SETTINGS = "UY Conserje Settings"
BACKOFF = (60, 300, 1800, 7200, 21600)  # como kamra.webhooks.BACKOFF
MAX_KEY = 140  # last_code es Int (NOT NULL en Frappe): 0 = el conserje no respondió
MAX_ITEMS = 1000
DUE_BATCH = 50
KEEP_DAYS = 7
RETRY_CODES = (409, 429)
ERASE = "erase"
GUEST_MESSAGE = "guest_message"
SETTINGS_KIND = "settings"


def _session():
	"""La sesión HTTP del cliente (None: requests). Las pruebas la cambian por un conserje falso."""
	return None


def _client(conf: tuple[str, str]) -> client.ConserjeClient:
	return client.ConserjeClient(conf[0], conf[1], session=_session())


def key_for(raw: str) -> str:
	"""La clave de la fila: tal cual si cabe en 140; si no, su tipo y un sha256 corto (lo largo va en el cuerpo)."""
	if len(raw) <= MAX_KEY:
		return raw
	return f"{raw.split(':', 1)[0]}:sha256:{hashlib.sha256(raw.encode()).hexdigest()[:40]}"


def _path(property: str, tail: str) -> str:
	return f"/v1/properties/{quote(property, safe='')}/{tail}"


# ── las entradas ────────────────────────────────────────────────────────────────────────────────────────────────────
def on_guest_message(body: dict) -> None:
	"""El gancho kamra_on_guest_message: corre TRAS el commit de Kamra, donde una escritura no se guardaría. Solo encola
	(Redis): `accept` crea la fila y la entrega en el worker."""
	if not client.conf():
		return
	frappe.enqueue("kamra_uy.conserje.outbox.accept", queue="short", body=dict(body))


@job_goes_again
def accept(body: dict) -> None:
	"""El trabajo encolado del aviso: una fila por event_id (el mismo aviso dos veces, una fila y un envío). Hasta que su
	fila se guarda, ningún barrido lo conoce: si choca en la base, se repite entero. Lo que ya hubiera salido va otra vez
	con la misma clave, y el conserje lo descarta."""
	if not client.conf():
		return
	event_id = body.get("event_id") if isinstance(body, dict) else None
	if not isinstance(event_id, str) or not event_id or not body.get("property"):
		frappe.log_error(title="Conserje: aviso sin event_id o propiedad", message=f"event_id={event_id!r}"[:200])
		return
	name = key_for(event_id)
	if frappe.db.exists(DT, name):
		return
	try:
		_insert(name, GUEST_MESSAGE, body["property"], json.dumps(body, ensure_ascii=False, separators=(",", ":")))
	except frappe.DuplicateEntryError:
		return  # otro trabajo con el mismo aviso llegó antes
	deliver(name)


def on_settings_update(doc, method=None) -> None:
	"""UY Conserje Settings.on_update (también al crearlos): empujar los ajustes tras el commit."""
	if client.conf():
		_queue_settings(doc.property)


# lo de la Property que viaja en los ajustes: la retención (D-SIA-7) y los contactos del hotel (HR-397)
PROPERTY_FIELDS = ("message_retention_days", "website", "email", "phone", "privacy_contact", "uy_contact_email")


def on_property_update(doc, method=None) -> None:
	"""Property.on_update: la retención de mensajes y los contactos del hotel viajan en los ajustes."""
	if not client.conf() or not any(doc.has_value_changed(field) for field in PROPERTY_FIELDS):
		return
	if frappe.db.exists(SETTINGS, doc.name):
		_queue_settings(doc.name)


def before_action_log(doc, method=None) -> None:
	"""Agent Action Log.before_insert: privacy.erase_guest termina con su fila `erase_guest` sobre el Guest. La lista de
	lo que el conserje tiene que borrar se junta AQUÍ, antes del after_insert de Kamra (assistant_conversations.
	on_action_log, HR-384), que borra las conversaciones de WhatsApp del huésped: después ya no se encontrarían. Corre
	dentro del savepoint de kamra.savings.log_action: nunca lanza (si lanzara, el registro de la supresión se perdería)."""
	if doc.get("action_type") != "erase_guest" or doc.get("reference_doctype") != "Guest":
		return
	guest = doc.get("reference_name")
	if not guest or not client.conf():
		return
	try:
		doc.flags.conserje_erase = _erase_plan(guest)
	except Exception as exc:
		# ids y el tipo, sin traza ni datos: el huésped se está borrando
		frappe.log_error(title="Conserje: supresión sin encolar", message=f"{type(exc).__name__} guest={guest}")


def on_action_log(doc, method=None) -> None:
	"""Agent Action Log.after_insert: encola lo que juntó before_action_log, ya con el nombre del registro (el
	erase_id). Nunca lanza, por lo mismo."""
	plan = doc.flags.get("conserje_erase")
	if not plan:
		return
	try:
		_queue_erase(doc.name, plan)
	except Exception as exc:
		frappe.log_error(title="Conserje: supresión sin encolar",
		                 message=f"{type(exc).__name__} log={doc.name} guest={doc.get('reference_name')}")


def _insert(name: str, kind: str, property: str, body: str | None) -> None:
	frappe.get_doc({"doctype": DT, "key": name, "kind": kind, "property": property, "status": "Pending",
	                "attempts": 0, "next_attempt_at": now_datetime(), "body": body}).insert(ignore_permissions=True)


def _enqueue_deliver(name: str) -> None:
	frappe.enqueue("kamra_uy.conserje.outbox.deliver", queue="short", name=name, enqueue_after_commit=True)


def _queue_settings(property: str) -> None:
	name = key_for(f"settings:{property}")
	if frappe.db.exists(DT, name):
		frappe.db.set_value(DT, name, {"status": "Pending", "attempts": 0, "next_attempt_at": now_datetime(),
		                               "sent_at": None, "last_code": 0, "last_error": None, "body": None})
	else:
		_insert(name, SETTINGS_KIND, property, None)
	_enqueue_deliver(name)


def _unique(items) -> list:
	return list(dict.fromkeys(items))[:MAX_ITEMS]


def _erase_plan(guest: str) -> dict[str, dict]:
	"""Lo que el conserje tiene del huésped, por propiedad (D-S386-6): sus reservas, los hilos de OTA y las conversaciones
	del asistente que cuelgan de ellas, y las conversaciones del asistente que llevan su `guest` (un WhatsApp sin
	reserva, HR-384 A1). Solo las propiedades con ajustes del conserje: las demás no las contesta."""
	plan: dict[str, dict] = {}

	def entry(property: str | None) -> dict | None:
		if not property:
			return None
		if property not in plan:
			if not frappe.db.exists(SETTINGS, property):
				plan[property] = None
			else:
				plan[property] = {"reservations": [], "conversations": []}
		return plan[property]

	reservations = frappe.get_all("Reservation", filters={"guest": guest, "name": ("like", "RES-%")},
	                              fields=["name", "property"], order_by="name asc")
	for r in reservations:
		if (e := entry(r.property)) is not None:
			e["reservations"].append(r.name)
	names = [r.name for r in reservations]
	if names:
		for t in frappe.get_all("Channel Message Thread", filters={"reservation": ("in", names)},
		                        fields=["name", "property"], order_by="name asc"):
			if (e := entry(t.property)) is not None:
				e["conversations"].append(("ota", t.name))
	or_filters = {"guest": guest, **({"reservation": ("in", names)} if names else {})}
	for c in frappe.get_all("Assistant Conversation", or_filters=or_filters,
	                        fields=["property", "channel", "conversation"], order_by="name asc"):
		if c.channel and c.conversation and (e := entry(c.property)) is not None:
			e["conversations"].append((c.channel, c.conversation))
	return {p: e for p, e in plan.items() if e and (e["reservations"] or e["conversations"])}


def _queue_erase(log: str, plan: dict[str, dict]) -> None:
	"""Una fila por propiedad, clave `erase:<log>:<property>`."""
	for property, e in plan.items():
		erase_id = f"{log}:{property}"
		body = {"erase_id": erase_id, "reservations": _unique(e["reservations"]),
		        "conversations": [{"channel": ch, "conversation": conv} for ch, conv in _unique(e["conversations"])]}
		name = key_for(f"erase:{erase_id}")
		if frappe.db.exists(DT, name):
			continue
		_insert(name, ERASE, property, json.dumps(body, ensure_ascii=False, separators=(",", ":")))
		_enqueue_deliver(name)


# ── la entrega ──────────────────────────────────────────────────────────────────────────────────────────────────────
def _request(row, conf) -> tuple[int | None, dict]:
	c = _client(conf)
	if row.kind == GUEST_MESSAGE:
		body = json.loads(row.body or "{}")
		return c.request("POST", "/v1/events/guest-message", body, idempotency_key=body.get("event_id"))
	if row.kind == SETTINGS_KIND:
		from kamra_uy.conserje import settings

		return c.request("PUT", _path(row.property, "settings"), settings.build(row.property))
	return c.request("POST", _path(row.property, "erase"), json.loads(row.body or "{}"))


def deliver(name: str) -> int | None:
	"""Un intento de una fila, con su fila bloqueada (un barrido y un trabajo a la vez no mandan dos veces). Devuelve
	el código del conserje (None si no respondió o no se intentó)."""
	conf = client.conf()
	if not conf:
		return None
	row = frappe.db.get_value(DT, name, ["name", "kind", "property", "status", "attempts", "next_attempt_at", "body"],
	                          as_dict=True, for_update=True)
	if not row or row.status != "Pending":
		return None
	now = now_datetime()
	if row.next_attempt_at and row.next_attempt_at > now:
		return None  # otro intento acaba de pasar por aquí
	if not client.secret_ok(conf[1]):
		_retry(row, now, None, "falta conserje_signing_secret")
		return None
	if row.kind == SETTINGS_KIND and not frappe.db.exists(SETTINGS, row.property):
		_finish(row, now, "Failed", None, "sin ajustes")
		return None
	code, _body = _request(row, conf)
	if code is not None and 200 <= code < 300:
		_finish(row, now, "Sent", code, None)
	elif code == 404 and row.kind == ERASE:
		_finish(row, now, "Sent", code, None)  # la propiedad no está en el conserje: nada que borrar
	elif code is not None and 400 <= code < 500 and code not in RETRY_CODES and not (code == 401 and row.kind == ERASE):
		# un 401 de la supresión (secreto rotado a medias) se reintenta como lo demás de ella: nunca se rinde
		_finish(row, now, "Failed", code, f"HTTP {code}")
		frappe.log_error(title=f"Conserje: {row.kind} rechazado ({code})", message=f"key={row.name}")
	else:
		_retry(row, now, code, f"HTTP {code}" if code is not None else (_body.get("error") or "sin respuesta"))
	return code


def _finish(row, now, status: str, code: int | None, error: str | None) -> None:
	values = {"status": status, "last_code": code or 0, "last_error": (error or None) and error[:140], "body": None}
	if status == "Sent":
		values["sent_at"] = now
	frappe.db.set_value(DT, row.name, values)
	if row.kind == SETTINGS_KIND:
		_push_status(row.property, now, status, code, error)


def _push_status(property: str, now, status: str, code: int | None, error: str | None) -> None:
	if status == "Sent":
		text = "ok"
	elif code is None:
		text = error or "sin respuesta"
	elif 400 <= code < 500 and code not in RETRY_CODES:
		text = f"rechazado ({code})"
	else:
		text = f"error ({code})"
	# sin volver a disparar on_update (sería otro envío)
	frappe.db.set_value(SETTINGS, property, {"pushed_at": now, "push_status": text[:140]}, update_modified=False)


def _retry(row, now, code: int | None, error: str) -> None:
	attempts = cint(row.attempts) + 1
	if attempts > len(BACKOFF) and row.kind != ERASE:
		frappe.db.set_value(DT, row.name, {"attempts": attempts, "last_code": code or 0})
		_finish(row, now, "Failed", code, error if code is None else f"{error}; sin más intentos")
		return
	# la supresión no se rinde: pasado BACKOFF, cada 6 h hasta entregarse (el vigía la ve)
	wait = BACKOFF[min(attempts, len(BACKOFF)) - 1]
	frappe.db.set_value(DT, row.name, {"attempts": attempts, "last_code": code or 0, "last_error": error[:140],
	                                   "next_attempt_at": add_to_date(now, seconds=wait)})


# ── los barridos ────────────────────────────────────────────────────────────────────────────────────────────────────
def retry_due() -> None:
	"""Cron de cada minuto (Frappe 16 lo corre en el siguiente tick, ~4 min): las Pending que tocan, 50 como mucho.
	Si el conserje no responde, las demás esperan al siguiente tick (cada una costaría el TIMEOUT)."""
	if not client.conf():
		return
	names = frappe.get_all(DT, filters={"status": "Pending", "next_attempt_at": ("<=", now_datetime())},
	                       pluck="name", order_by="next_attempt_at asc", limit=DUE_BATCH)
	for name in names:
		try:
			code = deliver(name)
			frappe.db.commit()  # nosemgrep: frappe-manual-commit -- scheduler: suelta el bloqueo de cada fila
		except Exception as exc:
			frappe.db.rollback()
			frappe.log_error(title="Conserje: reintento fallido", message=f"{type(exc).__name__} key={name}")
			continue
		if code is None and frappe.db.get_value(DT, name, "status") == "Pending":
			break


def prune() -> None:
	"""Diario: fuera las filas Sent y Failed de más de 7 días (su cuerpo ya está vacío) y las revisiones de fichas que
	ya no están (HR-397)."""
	from kamra_uy.conserje.knowledge import prune_reviews

	frappe.db.delete(DT, {"status": ("in", ("Sent", "Failed")),
	                      "modified": ("<", add_to_date(now_datetime(), days=-KEEP_DAYS))})
	prune_reviews()
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- scheduler: persist the daily clean-up
