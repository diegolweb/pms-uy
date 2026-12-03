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
- `add_platform_links`: suma a «Más webs del hotel» las plataformas por las que vende el hotel (su valor inicial,
  HR-397b) en unos ajustes que ya existían. Una vez, con `bench execute`; no lo llama ningún despliegue, para no
  reponer lo que el hotel quitó a mano.
- `ensure_scopes`: los alcances de la cuenta de servicio «Conserje» (HR-403; el despliegue lo llama con `bench
  execute`): añade guest.messages y guest.changes si faltan, con sus roles, y nunca quita uno.
- `hotel_contacts`: las webs, emails y teléfonos del hotel que viajan en `hotel_links`, `hotel_emails` y `hotel_phones`
  (HR-397, S-16): en WhatsApp, el conserje no manda sola ninguna respuesta con otros, y la revisión de «Lo que sabe la
  IA» (kamra_uy.conserje.review) marca los que no están aquí. Salen de los datos del hotel: la Property (web, correo,
  teléfono, correo de las consultas de la web), el número de WhatsApp conectado y el dominio de los correos del hotel;
  lo que no esté en ningún sitio se añade en «Más webs / emails / teléfonos del hotel», una por línea.

El saludo en español es el literal del fundador (C-1, 30-11). Los de pt y en y los avisos de paso a recepción y de
emergencia quedan vacíos: sin ellos, el conserje no manda nada en ese idioma ni ese aviso.
"""

from __future__ import annotations

import re

import frappe
from frappe import _
from frappe.utils import cint, flt
from kamra.assistant_knowledge import approved_text

from kamra_uy.conserje import review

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

# las listas del hotel (contrato: Settings.hotel_links / hotel_emails / hotel_phones, 50 como mucho cada una)
MAX_CONTACTS = 50
EXTRA = {"links": "hotel_links_extra", "emails": "hotel_emails_extra", "phones": "hotel_phones_extra"}
VALID = {"links": review.valid_link, "emails": review.valid_email, "phones": review.valid_phone}
WHATSAPP = {"channel": "WhatsApp", "active": 1}
# un campo de la Property con varios teléfonos o correos: «4248 3344 / 099 123 456», «a@example.com; b@example.com»
SPLIT = re.compile(r"[/,;\n]|\s+(?:y|o|or|and|ou)\s+")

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
		**{f"hotel_{kind}": values for kind, values in hotel_contacts(property, doc).items()},
	}


def _lines(value) -> list[str]:
	return [line.strip() for line in str(value or "").splitlines() if line.strip()]


def hotel_contacts(property: str, doc=None) -> dict:
	"""{"links": [dominios], "emails": [...], "phones": [...]}: lo del hotel, sin repetir, solo lo que el contrato
	acepta y 50 como mucho de cada uno. `doc`: los UY Conserje Settings ya cargados (si no, se leen)."""
	if doc is None:
		doc = frappe.get_doc(DT, property) if frappe.db.exists(DT, property) else frappe._dict()
	fields = ["website", "email", "phone", "privacy_contact"]
	meta = frappe.get_meta("Property")
	if meta.has_field("uy_contact_email"):  # el correo de las consultas de la web (kamra_uy.contact.form, HR-314)
		fields.append("uy_contact_email")
	prop = frappe.db.get_value("Property", property, fields, as_dict=True) or frappe._dict()
	whatsapp = frappe.get_all("Channel Provider Connection", filters={"property": property, **WHATSAPP},
	                          pluck="phone_number", order_by="modified desc")

	def split(*values) -> list[str]:
		return [part.strip() for value in values for part in SPLIT.split(str(value or "")) if part.strip()]

	emails = [e.lower() for e in split(prop.email, prop.get("uy_contact_email"), prop.privacy_contact)
	          if review.valid_email(e)]
	emails += [e.lower() for e in _lines(doc.get(EXTRA["emails"]))]
	websites = [w for w in re.split(r"[\s,;]+", str(prop.website or "")) if w]
	links = [review.host_of(link) for link in websites + _lines(doc.get(EXTRA["links"]))]
	links += review.email_domains(emails)  # el dominio de los correos del hotel es su web, salvo uno público (gmail.com…)
	phones = split(prop.phone, *whatsapp) + _lines(doc.get(EXTRA["phones"]))
	out = {}
	for kind, values in (("links", links), ("emails", emails), ("phones", phones)):
		seen = []
		for value in values:
			if VALID[kind](value) and value not in seen:
				seen.append(value)
		out[kind] = seen[:MAX_CONTACTS]
	return out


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
	for kind, field in EXTRA.items():
		for line in _lines(doc.get(field)):
			if not VALID[kind](line):
				frappe.throw(_("«{0}» no vale en «{1}»: va uno por línea.").format(line[:80], _label(doc, field)))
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


def add_platform_links(property: str) -> dict:
	"""`bench execute`: suma a «Más webs del hotel» de la propiedad las plataformas que falten
	(`review.PLATFORM_LINKS`) y guarda, así se empujan al conserje. {"añadidas": [...]}"""
	doc = frappe.get_doc(DT, property)
	lines = _lines(doc.get(EXTRA["links"]))
	have = {review.host_of(line) for line in lines}
	added = [link for link in review.PLATFORM_LINKS if link not in have]
	if added:
		doc.set(EXTRA["links"], "\n".join(lines + added))
		doc.save(ignore_permissions=True)
	return {"añadidas": added}


CONSERJE_SCOPES = ("guest.messages", "guest.changes")


def ensure_scopes(account_name: str = "Conserje") -> str:
	"""HR-403: añade a la cuenta de servicio `account_name` los alcances del conserje que le falten (solo los que conoce
	este Kamra), con los roles que pidan, y lo apunta en el registro de acciones. Nunca quita uno. Contesta los añadidos,
	separados por comas, o «-» si ya los tenía."""
	import json

	import kamra.service_accounts as sa
	from kamra.savings import log_action

	sa_dt = "Kamra Service Account"
	rows = frappe.get_all(sa_dt, filters={"account_name": account_name}, fields=["name", "user", "scopes"])
	if len(rows) != 1:
		frappe.throw(f"hay {len(rows)} cuentas de servicio «{account_name}» y tiene que haber una")
	account = rows[0]
	try:
		have = json.loads(account.scopes or "[]")
	except ValueError:
		have = str(account.scopes).replace("\n", ",").split(",")
	have = {str(s).strip() for s in have if str(s).strip()}
	added = [s for s in CONSERJE_SCOPES if s in sa.SCOPES and s not in have]
	if not added:
		return "-"
	scopes = sorted(have | set(added))
	user = frappe.get_doc("User", account.user)
	roles = sa.scope_roles(scopes) - {r.role for r in user.get("roles")}
	if roles:
		for role in sorted(roles):
			user.append("roles", {"role": role})
		user.flags.ignore_permissions = True
		user.save()
	frappe.db.set_value(sa_dt, account.name, "scopes", json.dumps(scopes))
	log_action("service_account.scopes", sa_dt, account.name, rationale=f"{account_name}: + {', '.join(added)}",
	           channel="API")
	return ",".join(added)
