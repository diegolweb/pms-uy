"""Los ajustes del conserje de cada propiedad (HR-386, D-S386-4): `UY Conserje Settings`, editados en el escritorio por
Hotel Admin y empujados al conserje (`PUT /v1/properties/{p}/settings`, esquema `Settings` de
services/conserje/openapi.yaml) por la cola de kamra_uy.conserje.outbox al guardarlos y al cambiar la retención de
mensajes de la propiedad.

- `build`: el cuerpo del PUT, armado en el momento de enviarlo. Su `knowledge` es lo APROBADO de la lista de la app de
  Kamra (`Assistant Knowledge Entry`, Ajustes → Lo que sabe la IA; HR-393): «## pregunta\nrespuesta» unidas por una
  línea en blanco (`kamra.assistant_knowledge.approved_text`). Lo pendiente o descartado no sale nunca.
- `validate`: lo que el contrato rechazaría (así un guardado nunca acaba en 422) y el candado de Booking.
- `guard_booking_auto`: el candado de Booking en los ajustes del asistente de Kamra (R-SIA-7, D-S386-5): Booking.com no
  pasa a Automático hasta verificar cómo llegan por Channex sus solicitudes de autoservicio. Solo actúa si la propiedad
  tiene `UY Conserje Settings`: sin ellos el conserje no contesta esa propiedad.
- `ensure`: los ajustes por defecto de una propiedad (HR-389 lo llama con `bench execute` al desplegar).

El saludo en español es el literal del fundador (C-1, 30-11). Los de pt y en y los avisos de paso a recepción y de
emergencia quedan vacíos: sin ellos, el conserje no manda nada en ese idioma ni ese aviso.
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import cint, flt
from kamra.assistant_knowledge import approved_text

DT = "UY Conserje Settings"
ASSISTANT = "Messaging Assistant Settings"
LANGS = ("es", "pt", "en")
MODELS = ("claude-sonnet-5-5", "claude-opus-5-5")
DEFAULT_MODEL = "claude-sonnet-5-5"
DEFAULT_RETENTION_DAYS = 90
NAME_PLACEHOLDER = "{nombre}"
GREETING_ES_WITH_NAME = "Hola {nombre}, soy el asistente virtual del Hotel Roosevelt"
GREETING_ES_WITHOUT_NAME = "Hola, soy el asistente virtual del Hotel Roosevelt"

# los topes del contrato (openapi.yaml, Settings / LocalizedGreeting / LocalizedText)
MAX_GREETING = 300
MAX_NOTICE = 1000
MAX_TEXT = {"knowledge": 60000, "instructions": 4000, "reception_hours": 200}
CAP_RANGE = (0, 10000)
REPLIES_RANGE = (0, 60)
MAX_RETENTION_DAYS = 3650

BOOKING_GUARD = ("Booking.com no puede pasar a Automático hasta verificar cómo llegan sus solicitudes de autoservicio. "
                 "Déjalo en {0} o marca la verificación en los ajustes del conserje.")


def _text(doc, field: str) -> str:
	return (doc.get(field) or "").strip()


def _localized(doc, prefix: str) -> dict:
	return {lang: text for lang in LANGS if (text := _text(doc, f"{prefix}_{lang}"))}


def build(property: str) -> dict:
	"""El cuerpo de PUT /v1/properties/{property}/settings (esquema Settings del contrato)."""
	doc = frappe.get_doc(DT, property)
	greeting = {}
	for lang in LANGS:
		with_name, without_name = _text(doc, f"greeting_{lang}_with_name"), _text(doc, f"greeting_{lang}_without_name")
		if with_name and without_name:
			greeting[lang] = {"with_name": with_name, "without_name": without_name}
	retention = cint(frappe.db.get_value("Property", property, "message_retention_days")) or DEFAULT_RETENTION_DAYS
	retention = min(retention, MAX_RETENTION_DAYS)
	knowledge = approved_text(property)
	if len(knowledge) > MAX_TEXT["knowledge"]:
		# no debería pasar (el controlador de Assistant Knowledge Entry no aprueba más): mejor nada que un 422
		frappe.throw(_("Lo aprobado de «Lo que sabe la IA» pasa de {0} caracteres.").format(MAX_TEXT["knowledge"]))
	return {
		"greeting": greeting,
		"knowledge": knowledge,
		"instructions": _text(doc, "instructions"),
		"reception_hours": _text(doc, "reception_hours"),
		"handoff_notice": _localized(doc, "handoff_notice"),
		"emergency_notice": _localized(doc, "emergency_notice"),
		"model": doc.model or DEFAULT_MODEL,
		"monthly_cap_usd": flt(doc.monthly_cap_usd),
		"max_auto_replies_per_hour": cint(doc.max_auto_replies_per_hour),
		"retention_days": retention,
	}


def _label(doc, field: str) -> str:
	return _(doc.meta.get_label(field))


def _too_long(doc, field: str, limit: int) -> None:
	if len(_text(doc, field)) > limit:
		frappe.throw(_("«{0}» admite como mucho {1} caracteres.").format(_label(doc, field), limit))


def validate(doc, method=None) -> None:
	"""UY Conserje Settings.validate: lo que el conserje rechazaría con un 422, y el candado de Booking."""
	for lang in LANGS:
		with_name, without_name = f"greeting_{lang}_with_name", f"greeting_{lang}_without_name"
		if bool(_text(doc, with_name)) != bool(_text(doc, without_name)):
			frappe.throw(_("El saludo en «{0}» lleva sus dos versiones, con nombre y sin nombre, o ninguna.").format(lang))
		if _text(doc, with_name) and NAME_PLACEHOLDER not in _text(doc, with_name):
			frappe.throw(_("El saludo con nombre en «{0}» tiene que llevar {1}.").format(lang, NAME_PLACEHOLDER))
		_too_long(doc, with_name, MAX_GREETING)
		_too_long(doc, without_name, MAX_GREETING)
		_too_long(doc, f"handoff_notice_{lang}", MAX_NOTICE)
		_too_long(doc, f"emergency_notice_{lang}", MAX_NOTICE)
	for field, limit in MAX_TEXT.items():
		if field != "knowledge":  # el conocimiento ya no se escribe aquí (HR-393): lo topa su lista
			_too_long(doc, field, limit)
	if not doc.model:
		doc.model = DEFAULT_MODEL
	if doc.model not in MODELS:
		frappe.throw(_("Modelo desconocido: {0}.").format(doc.model))
	for field, (low, high) in (("monthly_cap_usd", CAP_RANGE), ("max_auto_replies_per_hour", REPLIES_RANGE)):
		value = flt(doc.get(field))
		if not low <= value <= high:
			frappe.throw(_("«{0}» va de {1} a {2}.").format(_label(doc, field), low, high))
	mode = frappe.db.get_value(ASSISTANT, {"property": doc.property}, "mode_booking")
	if mode == "Auto" and not cint(doc.booking_self_service_verified):
		frappe.throw(_booking_guard_text())


def _booking_guard_text() -> str:
	# el nombre del modo, el que enseña el selector de los ajustes del asistente (Off / Draft / Auto)
	return _(BOOKING_GUARD).format(_("Draft"))


def guard_booking_auto(doc, method=None) -> None:
	"""Messaging Assistant Settings.validate (D-S386-5): con UY Conserje Settings en la propiedad, Booking.com en
	Automático exige la marca de la verificación. Sin ellos no actúa."""
	if doc.get("mode_booking") != "Auto" or not doc.get("property"):
		return
	verified = frappe.db.get_value(DT, doc.property, "booking_self_service_verified")
	if verified is None:  # la propiedad no tiene ajustes del conserje
		return
	if not cint(verified):
		frappe.throw(_booking_guard_text())


def ensure(property: str) -> str:
	"""Crea los ajustes por defecto de la propiedad si no los hay: «creado» | «igual». Guardarlos los empuja."""
	if frappe.db.exists(DT, property):
		return "igual"
	frappe.get_doc({"doctype": DT, "property": property}).insert(ignore_permissions=True)
	return "creado"
