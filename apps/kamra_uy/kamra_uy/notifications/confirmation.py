"""El correo de confirmación de la reserva en línea (HR-227).

La página de confirmada de la web promete «Te enviamos la confirmación por email» y Kamra no lo manda: `book`
(kamra.public_api) no avisa a nadie. Lo manda kamra_uy, con dos ganchos de Reservation (hooks.py):

- `remember_language` (before_insert): la reserva web guarda el idioma de la página con que se hizo, el `_lang` que la
  web manda en cada llamada a Kamra (es, pt o en; con otro, nada). Sin `_lang`, el de la petición (Accept-Language).
  Kamra no lo guarda en ningún sitio, y el pago llega después por el aviso de core, sin la petición del huésped.
- `on_reservation_update` (on_update): cuando una reserva Website pasa de retenida (Pending Payment o Held) a Confirmed
  con dinero cobrado (`advance_paid` > 0) —el aviso `payment.approved` de core, kamra_uy.payments.webhook, que asienta
  el pago y confirma con kamra.api._confirm_status—, encola UN correo al correo del huésped, en el idioma guardado (sin
  él, el de la propiedad, `booking_language`; sin ese, español). Lleva la referencia, las fechas, las noches, la
  habitación, los huéspedes, el total pagado, el horario de check-in y check-out, la cancelación (HR-291:
  kamra_uy.notifications.cancelacion, con los campos de la Property, y sus tramos si los tiene: HR-301), la dirección y el contacto de la propiedad y, si alguna noche cae en la alta temporada (kamra_uy.pure.turismo, D-HR-40), el aviso del IVA a residentes.
  La identidad (logo, letra, colores, pie) se la pone HR-32 (kamra_uy.branding.correo.envolver).

Un solo correo por reserva: lo marca `uy_confirmation_mail_on` al encolarlo; otro aviso del mismo pago, otro pago, otro
guardado o una vuelta a retenida y otra confirmación no lo repiten. Nunca lleva un dato del pago (ni el modo, ni la
referencia, ni la tarjeta): solo importes de la reserva y el enlace al recibo del hotel de ese pago (HR-349,
kamra_uy.receipts). Y nunca frena la confirmación: si no se puede montar o
encolar (sin cuenta de correo saliente, sendmail LANZA), se deshace solo el correo y su porqué (el tipo del error, sin
datos personales) va al Error Log de la reserva (HR-224).

HR-374 (el fundador, 26-11): la confirmación también para las reservas que carga recepción (`RECEPCION`: Manual, Phone
y Walk-in) cuando el huésped tiene correo, al pasar a Confirmed (al crearla así o al confirmarla), una vez, con la misma
plantilla y su entrada propia (no dice «Recibimos tu pago»); nunca a una de plataforma (OTA, o con canal o referencia de
la OTA: les escribe la plataforma). Sus textos nuevos van tras texts.BORRADORES_OK: apagado, no sale. Los
correos al huésped salen del correo de la Property («Hotel Roosevelt» <reservas@…>: deploy/prod/lib/cuentas.py, la
cuenta «Hotel Roosevelt Reservas»), y las respuestas, al mismo. Su aviso de cancelación: kamra_uy.notifications.cancelada.

HR-408 (el fundador, 02-12): en ese mismo momento, y para esas mismas reservas, el hotel recibe una copia en el correo
de la Property (reservas@ en producción: deploy/prod/propiedad.json), con el asunto «Nueva Reserva: <nombre> - <tipo de
habitación> - dd/mm/aaaa-dd/mm/aaaa - Origen: <Web, Recepción o el nombre de la plataforma>» (HR-416, el fundador, 04-12:
«Lo de "Origen: Booking.com" debía estar en el asunto, no arriba del mensaje del email. Arriba del email teniamos que
poner si habian requerimientos especificos del usuario, no el origen»): arriba del todo, las solicitudes especiales del
huésped si escribió alguna (con el rótulo de ese campo en la web), y después el mismo cuerpo que el del huésped,
siempre en español. Y, el mismo día, también cada
reserva nueva de una plataforma conectada (Booking, Airbnb, Expedia… por Channex), al entrar en Kamra confirmada, una
vez, o cuando recepción confirma una que entró retenida («Requested»): nunca por sus modificaciones o cancelaciones
(al huésped de una plataforma, nada, como hasta ahora). Es independiente del correo del
huésped: sale aunque el huésped no tenga correo o el suyo no pueda encolarse, y al revés; la marca su propio campo
(`uy_hotel_mail_on`), una vez por reserva, y nunca frena la confirmación ni el correo del huésped (su propio savepoint;
su porqué, sin datos personales, al Error Log de la reserva). `kamra_uy_sin_correo_al_huesped` calla solo el del
huésped; la carga de la planilla, que no es una reserva nueva, calla también la copia (`kamra_uy_sin_copia_al_hotel`).
Una reserva cuyo huésped ya recibió su confirmación antes de HR-408 no la genera si vuelve a confirmarse.

HR-398b: a qué correo salió la confirmación queda guardado para siempre en `uy_confirmation_mail_hash`, su huella
(sha256 del correo en minúsculas, no el correo): con ella Kamra sabe, por su gancho `kamra_holder_email` (`went_to`),
que el correo del huésped es el de la confirmación y le manda el enlace de una gestión de la IA (cambio de fechas o
cancelación). Antes lo buscaba en la cola de correo, que Frappe borra a los 30 días. Al ser una huella, la supresión del
huésped no tiene nada que borrar aquí: sin su correo, ya no casa con nada. Las reservas de antes las rellena el parche
`kamra_uy.patches.v1_0.huella_correo_confirmacion`.

HR-413 (el fundador, 03-12): un pago registrado antes de la llegada (a mano, por el enlace o la web) manda UN correo al
huésped con lo pagado, lo que falta y el recibo de ese pago; lo decide kamra_uy.notifications.pago (`send_pago`).

HR-417 (el fundador, 04-12): y cada cancelación de una reserva confirmada, de cualquier origen, manda al mismo correo su
«Reserva Cancelada» (kamra_uy.notifications.cancelada, `send_to_the_hotel`), con este mismo cuerpo (`compose_for_the_hotel`
con `cancelada`).

HR-427 (el fundador, 05-12, «Arregla eso»): la página «Pagar tu reserva» de una reserva sin correo le pide el suyo a
quien paga (HR-424) y le promete el recibo por correo. Mientras se asienta ese pago (el aviso de core,
kamra_uy.payments.webhook), `al_pagador` deja ese correo como destinatario del correo de ese pago (`destinatario`): la
confirmación con su recibo, o el «pago», con la regla de siempre (HR-425 incluida: de plataforma, en texto llano). Nunca
se guarda en el huésped (quien paga puede ser otro: una empresa, un familiar) y la confirmación que va a él no deja
huella (HR-398b): quien paga no es el titular y no recibe el enlace de una gestión de la IA.

HR-423 (el fundador, 04-12): en la copia al hotel de una reserva de plataforma, «Cancelación» es la de ESA reserva como
la mandó la plataforma (`_cancelacion_de_la_plataforma`, de las penalidades que kamra.channel_payments guarda en
PENALTIES_FIELD al ingerirla), no la del hotel; si la plataforma no mandó ninguna, la sección no sale.

Los campos `uy_booking_language`, `uy_confirmation_mail_on`, `uy_confirmation_mail_hash`, `uy_hotel_mail_on` y
`uy_ota_cancel_penalties` (HR-423) los crea `ensure_fields` (after_install y after_migrate).
"""

from __future__ import annotations

import hashlib
import json
import re
from contextlib import contextmanager
from datetime import timedelta
from email.utils import formataddr
from html import escape
from zoneinfo import ZoneInfo

import frappe
from frappe.utils import cint, date_diff, flt, get_datetime, get_system_timezone, getdate, now_datetime
from kamra.channel_payments import PENALTIES_FIELD

from kamra_uy.branding import correo, marca
from kamra_uy.notifications import cancelacion, formato
from kamra_uy.notifications import texts
from kamra_uy.notifications.texts import TEXTOS
from kamra_uy.pure.payments import is_payer_email
from kamra_uy.pure.turismo import aviso_iva_residentes

MODULE = "Kamra UY"
LANGUAGE_FIELD = "uy_booking_language"
SENT_FIELD = "uy_confirmation_mail_on"
SENT_TO_FIELD = "uy_confirmation_mail_hash"  # HR-398b: la huella del correo al que salió
HOTEL_FIELD = "uy_hotel_mail_on"  # HR-408: la copia del hotel, encolada
# HR-427: frappe.flags[PAGADOR_FLAG]: {reserva: el correo que escribió quien paga su enlace}, mientras se asienta el pago
PAGADOR_FLAG = "kamra_uy_correo_de_quien_paga"
HOTEL_QUIET = "kamra_uy_sin_copia_al_hotel"  # HR-408: la carga de la planilla (no son reservas nuevas)
SOURCE = "Website"
RECEPCION = ("Manual", "Phone", "Walk-in")  # las que carga recepción (HR-374); OTA, AI Agent y PMS, no
HELD = ("Pending Payment", "Held")
# HR-408b: los estados de antes de la confirmación (kamra.reservation_state.TRANSITIONS): la copia del hotel sale al
# pasar a Confirmed desde uno de ellos, nunca de vuelta (un check-in deshecho, una reserva repuesta)
BEFORE_CONFIRMED = ("Inquiry", "Quoted", "Requested", "Held", "Pending Payment", "Waitlist")
LOG_TITLE = "kamra_uy: correo de confirmación de la reserva en línea sin enviar"
_SAVEPOINT = "kamra_uy_confirmation_mail"
HOTEL_LOG_TITLE = "kamra_uy: copia al hotel de la reserva nueva sin enviar"
_HOTEL_SAVEPOINT = "kamra_uy_hotel_mail"
# HR-408: el rótulo del campo «solicitudes» del paso de datos de la web, `datos.solicitudes` de web/content/es/reservar.md
# (aprobado con todos los textos de la reserva, D-HR-48); la guarda es kamra_uy/tests/test_confirmation_mail.py
SOLICITUDES = "Solicitudes especiales"

FIELDS = {
	"Reservation": [
		{"fieldname": LANGUAGE_FIELD, "label": "Idioma de la reserva en línea", "fieldtype": "Data", "read_only": 1,
		 "no_copy": 1, "print_hide": 1, "insert_after": "source", "module": MODULE,
		 "description": "El idioma de la página con que el huésped reservó en la web (es, pt o en): el del correo de "
		                "confirmación."},
		{"fieldname": SENT_FIELD, "label": "Correo de confirmación encolado", "fieldtype": "Datetime", "read_only": 1,
		 "no_copy": 1, "print_hide": 1, "insert_after": LANGUAGE_FIELD, "module": MODULE,
		 "description": "Cuándo se encoló el correo de confirmación de la reserva en línea: sale una sola vez."},
		{"fieldname": HOTEL_FIELD, "label": "Copia al hotel encolada", "fieldtype": "Datetime", "read_only": 1,
		 "no_copy": 1, "print_hide": 1, "insert_after": SENT_FIELD, "module": MODULE,
		 "description": "Cuándo se encoló la copia de la reserva nueva al correo del hotel (HR-408): sale una sola vez."},
		{"fieldname": SENT_TO_FIELD, "label": "Huella del correo de la confirmación", "fieldtype": "Data",
		 "read_only": 1, "hidden": 1, "no_copy": 1, "print_hide": 1, "insert_after": HOTEL_FIELD, "module": MODULE,
		 "description": "La huella (sha256) del correo al que salió la confirmación (HR-398b): el enlace de una gestión "
		                "de la IA solo va a ese correo."},
		{"fieldname": PENALTIES_FIELD, "label": "Penalidades de cancelación de la plataforma", "fieldtype": "Code",
		 "options": "JSON", "read_only": 1, "hidden": 1, "no_copy": 1, "print_hide": 1, "insert_after": SENT_TO_FIELD,
		 "module": MODULE,
		 "description": "Las penalidades de cancelación de esta reserva como las manda la plataforma (HR-423; las guarda "
		                "kamra.channel_payments al ingerirla): la «Cancelación» de la copia al hotel."},
	],
}


def ensure_fields() -> None:
	"""Crea o pone al día los campos de la Reservation (after_install, after_migrate). Idempotente."""
	from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

	create_custom_fields(FIELDS, update=True)


def _codigo(valor) -> str | None:
	"""«pt-BR», «PT_br» o «pt» → pt; uno que la web no tiene, o ninguno → None."""
	base = re.split(r"[-_]", str(valor or "").strip().lower(), maxsplit=1)[0]
	return base if base in marca.IDIOMAS else None


def _in_request() -> bool:
	return bool(getattr(frappe.local, "request", None))


def _page_language() -> str | None:
	"""El idioma de la página que llama. Dentro de `book` el `_lang` ya no está en form_dict: kamra.authz.act_as llama a
	frappe.set_user, que lo vacía. Pero Frappe lo dejó en frappe.local.lang al empezar la petición
	(frappe.auth.HTTPRequest.set_lang → frappe.translate.get_language: `_lang`, cookie, Accept-Language), y set_user no
	lo toca. Fuera de una petición (consola, trabajos), frappe.local.lang es el del sistema: no dice nada del huésped."""
	codigo = _codigo((frappe.local.form_dict or {}).get("_lang"))
	if not codigo and _in_request():
		codigo = _codigo(getattr(frappe.local, "lang", None))
	return codigo


def remember_language(doc, method=None) -> None:
	"""before_insert de Reservation: el idioma de la página de la reserva web."""
	if doc.get("source") != SOURCE or doc.get(LANGUAGE_FIELD):
		return
	codigo = _page_language()
	if codigo:
		doc.set(LANGUAGE_FIELD, codigo)


def _loading() -> bool:
	return any(frappe.flags.get(f) for f in ("in_import", "in_install", "in_migrate", "in_patch"))


def _paid_confirmation(doc) -> bool:
	"""Una reserva web que pasa de retenida a Confirmed con dinero cobrado: el aviso del pago de core."""
	if doc.get("source") != SOURCE or doc.get("status") != "Confirmed" or flt(doc.get("advance_paid")) <= 0:
		return False
	if _loading():
		return False
	before = doc.get_doc_before_save()
	return bool(before) and before.get("status") in HELD


def _confirmed_by_payment(doc) -> bool:
	return not doc.get(SENT_FIELD) and _paid_confirmation(doc)


def de_plataforma(doc) -> bool:
	"""Una reserva de Booking, Expedia u otra plataforma: les escribe la plataforma, nunca kamra_uy."""
	return doc.get("source") == "OTA" or bool(doc.get("channel") or doc.get("ota_ref"))


def _quiet() -> bool:
	return _loading() or bool(frappe.flags.get("kamra_uy_sin_correo_al_huesped"))


def _desk_confirmation(doc) -> bool:
	"""HR-374: una reserva de recepción que pasa a Confirmed (al crearla así o al confirmarla)."""
	if not texts.BORRADORES_OK or doc.get("source") not in RECEPCION or de_plataforma(doc):
		return False
	if doc.get("status") != "Confirmed" or _loading():
		return False
	# creada ya confirmada: en el insert la «copia de antes» no es de antes. El after_insert de Kamra hace un db_set
	# (precheckin_token) y Frappe, al no haber copia, carga la fila recién insertada, ya Confirmed
	if doc.flags.get("in_insert"):
		return True
	before = doc.get_doc_before_save()
	return before is None or before.get("status") != "Confirmed"


def _confirmed_by_the_desk(doc) -> bool:
	"""HR-374: la de recepción que se confirma, sin correo al huésped todavía ni la carga de la planilla."""
	return not doc.get(SENT_FIELD) and not _quiet() and _desk_confirmation(doc)


def _ota_arrival(doc) -> bool:
	"""HR-408 (el fundador, 02-12): una reserva de una plataforma conectada (Booking, Airbnb, Expedia… por Channex:
	kamra.channel_manager._apply_event) que entra nueva en Kamra, confirmada. Solo al crearse: una modificación o una
	cancelación suya guarda la que ya existe, y una que ya existía y vuelve a llegar no se crea otra vez
	(«duplicate_ignored»). Una retenida para revisar («Requested»: otra moneda, kamra) avisa cuando recepción la
	confirma: la primera vez que queda Confirmed (la marca de la copia hace el resto)."""
	if doc.get("source") != "OTA" or doc.get("status") != "Confirmed" or _loading():
		return False
	if doc.flags.get("in_insert"):
		return True
	before = doc.get_doc_before_save()
	return bool(before) and before.get("status") == "Requested"


def _hotel_copy_due(doc) -> bool:
	"""HR-408: la copia del hotel, en el mismo momento que el correo del huésped y sin depender de él, y la de cada
	reserva nueva de una plataforma, que no lleva correo al huésped. No la lleva una reserva que ya la tiene, una cuyo
	huésped ya recibió su confirmación (de antes de HR-408), una que vuelve a Confirmed desde un estado posterior
	(HR-408b: un check-in deshecho) ni la carga de la planilla."""
	if doc.get(HOTEL_FIELD) or doc.get(SENT_FIELD) or frappe.flags.get(HOTEL_QUIET):
		return False
	if not doc.flags.get("in_insert") and (doc.get_doc_before_save() or {}).get("status") not in (None, *BEFORE_CONFIRMED):
		return False  # HR-408b: de vuelta a Confirmed (un check-in deshecho), no es una reserva nueva
	if _ota_arrival(doc):
		return True
	return not de_plataforma(doc) and (_paid_confirmation(doc) or _desk_confirmation(doc))


def on_reservation_update(doc, method=None) -> None:
	"""on_update de Reservation: la reserva web que confirma un pago se lleva su correo, una vez; y la de recepción que
	se confirma, también (HR-374). Y el hotel, su copia (HR-408), con su propia marca."""
	from kamra_uy.notifications import pago

	hotel = _hotel_copy_due(doc)  # antes de `send`, que marca la reserva
	if pago.a_mano(doc.name):
		return  # HR-413: durante un pago a mano, el correo y la copia los decide pago.tras_pago, con el pago asentado
	if _confirmed_by_payment(doc) or _confirmed_by_the_desk(doc):
		send(doc)
	if hotel:
		send_to_the_hotel(doc)


def send(res, por_pago: str | None = None) -> bool:
	"""Encola el correo de confirmación de `res` y lo marca. False si no hay a quién o no pudo encolarse (Error Log).
	`por_pago`: la línea del pago que la confirma (HR-413): su entrada dice «Recibimos tu pago» y lleva su recibo."""
	frappe.db.savepoint(_SAVEPOINT)
	try:
		if frappe.db.get_value("Reservation", res.name, SENT_FIELD, for_update=True):
			mail = None
		else:
			mail = compose(res, por_pago=por_pago)
		if mail:
			encolar(mail, res)
			# HR-427: la que va a quien pagó el enlace no deja huella: no es el titular (sin autoservicio de la IA)
			sent, huella_ = now_datetime(), None if mail.get("pagador") else huella(mail["to"])
			frappe.db.set_value("Reservation", res.name, {SENT_FIELD: sent, SENT_TO_FIELD: huella_},
			                    update_modified=False)
	except Exception as e:
		frappe.db.rollback(save_point=_SAVEPOINT)
		# sin traza: ni el destinatario ni las variables locales (HR-21)
		frappe.log_error(title=LOG_TITLE, message=type(e).__name__, reference_doctype="Reservation",
		                 reference_name=res.name)
		return False
	frappe.db.release_savepoint(_SAVEPOINT)
	if not mail:
		return False
	res.set(SENT_FIELD, sent)  # que otro save de esta misma copia no lo borre
	res.set(SENT_TO_FIELD, huella_)
	return True


def huella(correo_: str) -> str:
	"""La huella de un correo (sha256 del correo sin espacios y en minúsculas): lo que se guarda de a quién salió."""
	return hashlib.sha256(str(correo_ or "").strip().lower().encode()).hexdigest()


def went_to(reservation: str, email: str) -> bool:
	"""El gancho `kamra_holder_email` de Kamra: si la confirmación de `reservation` salió a `email`."""
	email = str(email or "").strip()
	guardada = frappe.db.get_value("Reservation", reservation, SENT_TO_FIELD) if email and reservation else None
	return bool(guardada) and guardada == huella(email)


class PropertySinCorreo(Exception):
	"""La Property no tiene correo: la copia del hotel no tiene a quién ir (HR-408)."""


def send_to_the_hotel(res) -> bool:
	"""Encola la copia de la reserva nueva al correo de la Property y la marca (HR-408). False si no pudo (Error Log;
	si la Property no tiene correo, solo un aviso en el log del proceso: HR-408c).
	Como `send`: si no se puede montar o encolar, se deshace solo ella, nunca la confirmación ni el correo del
	huésped."""
	frappe.db.savepoint(_HOTEL_SAVEPOINT)
	try:
		if frappe.db.get_value("Reservation", res.name, HOTEL_FIELD, for_update=True):
			mail = None
		else:
			mail = compose_for_the_hotel(res)
			frappe.sendmail(recipients=[mail["to"]], subject=mail["subject"], message=mail["message"],
			                sender=mail["sender"])
			sent = now_datetime()
			frappe.db.set_value("Reservation", res.name, HOTEL_FIELD, sent, update_modified=False)
	except PropertySinCorreo:
		frappe.db.rollback(save_point=_HOTEL_SAVEPOINT)
		# HR-408c: una Property sin correo es un ajuste, no un error: sin copia y sin Error Log (las pruebas de Kamra
		# exigen que su guardado no deje ninguno); un aviso en el log del proceso, solo con el nombre de la reserva
		frappe.logger("kamra_uy").warning(f"copia al hotel sin enviar: la Property no tiene correo ({res.name})")
		return False
	except Exception as e:
		frappe.db.rollback(save_point=_HOTEL_SAVEPOINT)
		# sin traza: ni el destinatario ni las variables locales (HR-21)
		frappe.log_error(title=HOTEL_LOG_TITLE, message=type(e).__name__, reference_doctype="Reservation",
		                 reference_name=res.name)
		return False
	frappe.db.release_savepoint(_HOTEL_SAVEPOINT)
	if not mail:
		return False
	res.set(HOTEL_FIELD, sent)  # que otro save de esta misma copia no lo borre
	return True


def _una_linea(texto) -> str:
	"""Sin saltos de línea ni espacios repetidos: va en una cabecera."""
	return " ".join(str(texto or "").split())


def compose_for_the_hotel(res, cancelada: str | None = None) -> dict:
	"""{to, subject, message, sender} de la copia del hotel (HR-408): al correo de la Property, con el asunto que pidió
	el fundador, que termina en «- Origen: …» (HR-416), y el cuerpo del correo del huésped en español, con sus solicitudes
	especiales arriba del todo si escribió alguna (HR-416: arriba va eso, no el origen). La de
	una plataforma, con la entrada de las de recepción (no dice «Recibimos tu pago») y sin nada del pago; sus
	solicitudes son lo que Kamra guarda de la plataforma en `special_requests` (los comentarios del huésped y el
	contacto que la ficha del huésped no admite).
	`cancelada` (HR-417, kamra_uy.notifications.cancelada): la frase de cuándo se canceló; el asunto empieza por
	«Reserva Cancelada» y el cuerpo dice arriba del todo que lo está y cuándo."""
	prop = _property(res)
	to = (prop.email or "").strip()
	if not to:
		raise PropertySinCorreo
	datos = _datos(res, prop, "es")
	datos["solicitudes"] = (res.get("special_requests") or "").strip()
	if de_plataforma(res):  # la de una plataforma: nada del pago (lo cobra la plataforma o el hotel, después)
		datos.update(pagado=0, recibo=None, sin_pago=True)
		# HR-423: y la cancelación de ESA reserva como la manda la plataforma; si no la manda, ninguna
		datos["cancelacion"] = _cancelacion_de_la_plataforma(res, datos["moneda"])
	if cancelada:
		datos["cancelada"] = cancelada
	fechas = "-".join(getdate(x).strftime("%d/%m/%Y") for x in (res.check_in_date, res.check_out_date))
	titulo = "Reserva Cancelada" if cancelada else "Nueva Reserva"
	subject = (f"{titulo}: {_una_linea(datos['nombre'])} - {_una_linea(datos['habitacion'])} - {fechas}"
	           f" - Origen: {_origen(res)}")
	_, html = render(datos, "es")
	return {"to": to, "subject": subject, "message": correo.envolver(html, "es"), "sender": sender(prop)}


def _cancelacion_de_la_plataforma(res, moneda: str) -> dict | None:
	"""HR-423: {titulo, parrafos} de la cancelación de `res` con las penalidades que mandó la plataforma (PENALTIES_FIELD,
	kamra.channels.channex._penalties_of), o None si no mandó ninguna. Nunca `ota_free_cancel_until`: sin penalidad de
	la plataforma, Kamra pone ahí la regla del hotel. Una penalidad que corre desde antes de que la reserva entrara en
	Kamra es una no reembolsable; si no, la cancelación es gratuita hasta el minuto antes de la primera."""
	from kamra.channel_payments import _utc_instant

	from kamra_uy.notifications.cancelada import URUGUAY

	try:
		crudas = json.loads(res.get(PENALTIES_FIELD) or "null") or []
	except ValueError:
		return None
	filas = []
	for p in crudas if isinstance(crudas, list) else []:
		desde = _utc_instant(p.get("from")) if isinstance(p, dict) and p.get("from") else None
		if desde:
			filas.append((desde, flt(p.get("amount")), (p.get("currency") or moneda).upper()))
	if not filas:
		return None
	filas.sort(key=lambda f: f[0])
	t, zona = texts.CANCELACION_PLATAFORMA, ZoneInfo(URUGUAY)

	def cuando(instante) -> dict:
		local = instante.astimezone(zona)
		return {"fecha": local.strftime("%d/%m/%Y"), "hora": local.strftime("%H:%M")}

	def importe(fila) -> str:
		return formato.importe(fila[1], fila[2], "es")

	cobra = next((i for i, f in enumerate(filas) if f[1] > 0), None)
	if cobra is None:
		parrafos = [t["sin_penalidad"]]
	else:
		entro = get_datetime(res.get("creation") or now_datetime())
		if entro.tzinfo is None:
			entro = entro.replace(tzinfo=ZoneInfo(get_system_timezone() or "UTC"))
		primera = filas[cobra]
		if primera[0] <= entro:
			parrafos, siguientes = [t["no_reembolsable"].format(importe=importe(primera))], filas[cobra + 1:]
		else:
			parrafos = [t["gratis_hasta"].format(**cuando(primera[0] - timedelta(minutes=1)))]
			siguientes = filas[cobra:]
		parrafos += [t["desde"].format(importe=importe(f), **cuando(f[0])) if f[1] > 0
		             else t["desde_sin_penalidad"].format(**cuando(f[0])) for f in siguientes]
	parrafos.append(t["canal"].format(canal=_origen(res)))
	return {"titulo": texts.CANCELACION["es"]["titulo"], "parrafos": parrafos}


def _origen(res) -> str:
	"""HR-408 (el fundador, 02-12: «Origen: Booking.com», «Airbnb», «Web» o «Recepción»; en el asunto desde HR-416): de dónde vino la reserva. De una
	plataforma, su nombre como lo tiene Kamra (el canal de la reserva); si no se sabe cuál, «OTA»."""
	if res.get("source") == SOURCE:
		return "Web"
	if res.get("source") in RECEPCION and not de_plataforma(res):
		return "Recepción"
	return _una_linea(res.get("channel")) or "OTA"


def guest_email(res) -> str:
	return (frappe.db.get_value("Guest", res.guest, "email") or "").strip() if res.get("guest") else ""


def destinatario(res) -> tuple[str, bool]:
	"""A quién va el correo de un pago de `res` y si es quien pagó (HR-427): el del huésped si vale para cobrar (el
	`has_email` de la página del enlace, pure.payments.is_payer_email: con él la página no pidió otro); si no, el que
	escribió quien paga mientras se asienta su pago (`al_pagador`); si tampoco, el del huésped tal cual ("": a nadie)."""
	propio = guest_email(res)
	pagador = (frappe.flags.get(PAGADOR_FLAG) or {}).get(res.get("name"))
	if pagador and not is_payer_email(propio):
		return pagador, True
	return propio, False


@contextmanager
def al_pagador(reservation: str | None, email: str | None):
	"""HR-427: mientras dura, el correo de un pago de `reservation` sin correo del huésped va a `email`, el que escribió
	quien paga en la página del enlace. Sin los dos, nada cambia."""
	if not reservation or not email:
		yield
		return
	pagadores = frappe.flags.get(PAGADOR_FLAG)
	if pagadores is None:
		pagadores = frappe.flags[PAGADOR_FLAG] = {}
	antes = pagadores.get(reservation)
	pagadores[reservation] = email
	try:
		yield
	finally:
		if antes is None:
			pagadores.pop(reservation, None)
		else:
			pagadores[reservation] = antes


def sender(prop) -> str | None:
	"""«Hotel Roosevelt» <reservas@…>: el correo de la Property, con su nombre (HR-374). Frappe manda por la cuenta
	saliente de ese correo; si no hay ninguna, por la de por defecto, con su dirección."""
	correo_ = (prop.email or "").strip()
	return formataddr((prop.property_name or "", correo_)) if correo_ else None


def direccion(prop) -> str:
	"""La calle y la ciudad, sin repetirla si la calle ya la lleva (la del hotel termina en «Punta del Este, Maldonado»):
	como el pie."""
	calle, ciudad = (prop.address_line or "").strip(), (prop.city or "").strip()
	if ciudad and ciudad.casefold() in calle.casefold():
		return calle
	return ", ".join(x for x in (calle, ciudad) if x)


def room_name(res, idioma: str) -> str:
	if not res.get("room_type"):
		return ""
	rt = frappe.db.get_value("Room Type", res.room_type, ["room_type_name", "room_type_code"], as_dict=True) or {}
	nombre = rt.get("room_type_name") or res.get("room_type") or ""
	return texts.habitacion(nombre, rt.get("room_type_code"), idioma)


PROPERTY_FIELDS = ["property_name", "address_line", "city", "phone", "email", "currency", "checkin_time",
                   "checkout_time", "booking_language", "free_cancel_days", "cancellation_fee", "no_show_charge"]


def compose(res, por_pago: str | None = None) -> dict | None:
	"""{to, subject, message, sender, reply_to, idioma} del correo de `res`, o None si no hay a quién (`destinatario`).
	Con `por_pago` (HR-413, D-S413-5/6), la entrada «Recibimos tu pago…» también en las de recepción y el recibo de esa
	línea (sin él, sin línea de recibo)."""
	to, pagador = destinatario(res)
	if not to:
		return None
	prop = _property(res)
	idioma = marca.idioma(res.get(LANGUAGE_FIELD) or prop.booking_language)
	datos = _datos(res, prop, idioma)
	if por_pago:
		datos.update(recepcion=False, recibo=_recibo_del_pago(por_pago))
	subject, html = render(datos, idioma)
	return {"to": to, "subject": subject, "message": correo.envolver(html, idioma), "sender": sender(prop),
	        "reply_to": datos["correo"] or None, "idioma": idioma, "texto": texto_si_plataforma(res, html, idioma),
	        "pagador": pagador}


PAGO_LOG_TITLE = "kamra_uy: correo del pago sin enviar"
_PAGO_SAVEPOINT = "kamra_uy_payment_mail"


def send_pago(res, fila: str) -> bool:
	"""HR-413: encola el correo «pago» de la línea `fila` de `res` (una reserva que ya tenía su confirmación, o una de
	plataforma que cobra el hotel). No toca la marca ni la huella de la confirmación (D-S413-9). False si no hay a quién
	o no pudo encolarse (Error Log sin datos, como `send`): nunca frena el pago."""
	frappe.db.savepoint(_PAGO_SAVEPOINT)
	try:
		mail = compose_pago(res, fila)
		if mail:
			encolar(mail, res)
	except Exception as e:
		frappe.db.rollback(save_point=_PAGO_SAVEPOINT)
		# sin traza: ni el destinatario ni las variables locales (HR-21)
		frappe.log_error(title=PAGO_LOG_TITLE, message=type(e).__name__, reference_doctype="Reservation",
		                 reference_name=res.name)
		return False
	frappe.db.release_savepoint(_PAGO_SAVEPOINT)
	return bool(mail)


def compose_pago(res, fila: str) -> dict | None:
	"""{to, subject, message, sender, reply_to, idioma} del correo «pago» (HR-413): el de la confirmación con su asunto y
	su entrada («Recibimos tu pago de {importe}…»), lo pagado hasta hoy y el recibo de esa línea. La de una plataforma,
	sin la política de cancelación (manda la de la plataforma), y la del huésped alojado también (HR-427). None si no
	hay a quién (`destinatario`)."""
	to, pagador = destinatario(res)
	if not to:
		return None
	prop = _property(res)
	idioma = marca.idioma(res.get(LANGUAGE_FIELD) or prop.booking_language)
	datos = _datos(res, prop, idioma)
	p = texts.PAGO[idioma]
	alojado = res.get("status") == "Checked In"
	intro = texts.ALOJADO[idioma]["intro_alojado"] if alojado else p["intro_pago"]
	datos.update(recibo=_recibo_del_pago(fila), alojado=alojado,
	             intro_pago=intro.format(importe=_importe_del_pago(fila, datos["moneda"], idioma)))
	if de_plataforma(res) or alojado:
		datos["cancelacion"] = None  # HR-427: al huésped ya alojado, la política de cancelación ya no le dice nada
	_, html = render(datos, idioma)
	return {"to": to, "subject": p["asunto_pago"].format(hotel=datos["hotel"]), "message": correo.envolver(html, idioma),
	        "sender": sender(prop), "reply_to": datos["correo"] or None, "idioma": idioma,
	        "texto": texto_si_plataforma(res, html, idioma), "pagador": pagador}


def texto_si_plataforma(res, html: str, idioma: str) -> str | None:
	"""HR-425 (el fundador, 04-12): al huésped de una reserva de plataforma (Booking, Expedia, Despegar…: su origen,
	`de_plataforma`, no el dominio del correo) el correo le llega como mensaje interno de la plataforma, que convierte el
	HTML en texto y lo descoloca: el suyo va en texto llano, con los mismos textos (correo.texto). None: en HTML, como
	ahora (las reservas propias; las copias al hotel no pasan por aquí)."""
	return correo.texto(html, idioma) if de_plataforma(res) else None


def encolar(mail: dict, res):
	"""Encola el correo `mail` (de compose, compose_pago o enlace.compose) al huésped de `res`, desde el correo de la
	Property y con las respuestas a él; con su «texto» (HR-425), en una sola parte text/plain."""
	cola = frappe.sendmail(recipients=[mail["to"]], subject=mail["subject"], message=mail["message"],
	                       sender=mail["sender"], reply_to=mail["reply_to"], reference_doctype="Reservation",
	                       reference_name=res.name)
	if mail.get("texto"):
		correo.solo_texto(cola, mail["texto"])
	return cola


def _importe_del_pago(fila: str, moneda: str, idioma: str) -> str:
	"""Lo que se recibió en la línea `fila` (D-S413-8): «US$ 500»; en otra moneda, la recibida y, entre paréntesis, la de
	la reserva («$ 20.000 (US$ 490)»). Nunca el modo, la referencia ni la tarjeta."""
	linea = frappe.db.get_value("Folio Payment", fila, ["amount", "currency", "fx_amount"], as_dict=True)
	casa = formato.importe(linea.amount, moneda, idioma)
	otra = (linea.currency or "").upper()
	if flt(linea.fx_amount) and otra and otra != moneda:
		return f"{formato.importe(linea.fx_amount, otra, idioma)} ({casa})"
	return casa


def _recibo_del_pago(fila: str) -> dict | None:
	from kamra_uy.receipts import issue

	return issue.for_payment(fila)


def _property(res):
	return frappe.db.get_value("Property", res.property, PROPERTY_FIELDS, as_dict=True)


def _datos(res, prop, idioma: str) -> dict:
	"""Lo que el cuerpo del correo cuenta de `res`, con la habitación en `idioma`."""
	return {
		"hotel": prop.property_name or res.property,
		"nombre": (res.get("guest_name") or "").strip(),
		"referencia": res.name,
		"llegada": res.check_in_date,
		"salida": res.check_out_date,
		"noches": cint(res.get("nights")) or date_diff(res.check_out_date, res.check_in_date),
		"habitacion": room_name(res, idioma),
		"huespedes": cint(res.get("adults")) + cint(res.get("children")),
		"total": flt(res.get("amount_after_tax")),
		"pagado": _pagado(res.name),
		"moneda": (prop.currency or "").upper(),
		"entrada": formato.hora(prop.checkin_time),
		"salida_hora": formato.hora(prop.checkout_time),
		"direccion": direccion(prop),
		"telefono": (prop.phone or "").strip(),
		"correo": (prop.email or "").strip(),
		"cancelacion": _cancelacion(res, prop),
		"recibo": _recibo(res.name),
		# HR-374: la de recepción no se confirma por un pago de la web: su entrada no dice «Recibimos tu pago»
		"recepcion": res.get("source") != SOURCE,
	}


def _pagado(reservation: str) -> float:
	"""HR-413 (D-S413-3): las líneas Payment y Advance de sus folios, menos sus devoluciones; no `advance_paid`, que no
	cuenta lo que entra por el folio."""
	from kamra_uy.notifications import pago

	return pago.pagado(reservation)


def _recibo(reservation: str) -> dict | None:
	"""El recibo del hotel del pago que confirmó la reserva (HR-349: lo emite el mismo guardado del folio que asienta el
	pago, antes de confirmar): {numero, url}, o None si no hay."""
	from kamra_uy.receipts import issue

	return issue.for_reservation(reservation)


def _cancelacion(res, prop) -> dict:
	"""La política de cancelación de `res` con los campos de su Property, como la cobra Kamra
	(kamra.api._cancellation_terms): los tramos de la Property mandan sobre `free_cancel_days`, y una noche en una
	temporada o un paquete `non_refundable` (kamra.pricing.stay_season_rules, la misma llamada) manda sobre los dos."""
	from kamra.pricing import stay_season_rules

	# la misma consulta que kamra.api.cancellation_tier_for (los tres filtros y su orden): cancelacion.rangos la recorre
	tramos = frappe.get_all(
		"Cancellation Tier",
		filters={"parenttype": "Property", "parentfield": "cancellation_tiers", "parent": res.property},
		fields=["days_before", "charge_pct"], order_by="days_before desc")
	reglas = stay_season_rules(res.property, res.check_in_date, res.check_out_date, res.room_type)
	return {"dias": prop.free_cancel_days, "cargo": prop.cancellation_fee, "no_show": prop.no_show_charge,
	        "tramos": [{"days_before": t.days_before, "charge_pct": t.charge_pct} for t in tramos],
	        "no_reembolsable": bool(reglas["non_refundable"])}


def _entrada(datos: dict, idioma: str) -> str:
	"""La frase de entrada: la del correo «pago» (HR-413), la de las de recepción (HR-374) o «Recibimos tu pago…»."""
	if datos.get("intro_pago"):
		return datos["intro_pago"]
	return texts.BORRADORES[idioma]["intro_recepcion"] if datos.get("recepcion") else TEXTOS[idioma]["intro"]


# --- el cuerpo ---------------------------------------------------------------------------------------------------

_TD = "padding:8px 0;border-bottom:1px solid #E4E1EC;vertical-align:top;"


def _fila(rotulo: str, valor: str) -> str:
	return (f'<tr><td style="{_TD}padding-right:16px;">{escape(rotulo)}</td>'
	        f'<td style="{_TD}text-align:right;"><strong>{escape(valor)}</strong></td></tr>')


def render(datos: dict, idioma: str) -> tuple[str, str]:
	"""(asunto, cuerpo HTML) en `idioma` (es, pt o en). Todo lo que viene de la reserva va escapado."""
	t = TEXTOS[idioma]
	total = formato.importe(datos["total"], datos["moneda"], idioma)
	filas = [
		(t["referencia"], datos["referencia"]),
		(t["llegada"], formato.fecha_corta(datos["llegada"], idioma)),
		(t["salida"], formato.fecha_corta(datos["salida"], idioma)),
		(t["noches"], str(datos["noches"])),
		(t["habitacion"], datos["habitacion"]),
		(t["huespedes"], str(datos["huespedes"])),
	]
	# como la página de confirmada: «Total US$ 390 · Pagado», o el total y lo pagado si no se pagó todo
	# HR-408: la copia de una de plataforma no dice nada del pago (ni con un total de 0)
	pagado_todo = not datos.get("sin_pago") and datos["pagado"] >= datos["total"] - 0.005
	if pagado_todo:
		filas.append((t["total"], f"{total} · {t['pagado']}"))
	elif datos["pagado"] > 0.005:
		filas += [(t["total"], total), (t["pagado"], formato.importe(datos["pagado"], datos["moneda"], idioma)),
		          # HR-413 (D-S413-7): y lo que falta
		          (texts.PAGO[idioma]["pendiente"],
		           formato.importe(datos["total"] - datos["pagado"], datos["moneda"], idioma))]
	else:  # HR-374: una de recepción sin cobrar todavía no dice «Pagado US$ 0»
		filas.append((t["total"], total))

	partes = []
	# HR-417: la copia al hotel de una cancelación dice arriba del todo, bien visible, que está cancelada y cuándo, en
	# lugar del «Reserva confirmada», el saludo, la entrada y la factura (que es del check-in) del correo del huésped
	if datos.get("cancelada"):
		partes.append(f'<h1 style="margin:0 0 8px 0;font-size:24px;line-height:32px;">'
		              f'{escape(texts.BORRADORES[idioma]["cancelada"])}</h1>'
		              f'<p data-cancelada style="margin:0 0 16px 0;"><strong>{escape(datos["cancelada"])}</strong></p>')
	# HR-408/HR-416: solo en la copia del hotel, y arriba del todo, lo que el huésped escribió en «Solicitudes
	# especiales» de la web (o lo que Kamra guarda de la plataforma); sin solicitudes, empieza como la del huésped
	if datos.get("solicitudes"):
		lineas = "<br>".join(escape(x) for x in datos["solicitudes"].splitlines())
		partes.append(f'<h2 style="margin:0 0 4px 0;font-size:18px;line-height:24px;">{escape(SOLICITUDES)}</h2>'
		              f'<p data-solicitudes style="margin:0 0 16px 0;">{lineas}</p>')
	# HR-427 (D-HR-112): al huésped ya alojado, su pago sin «Reserva confirmada», la factura (ya es la del check-in),
	# el IVA de la reserva ni la hora del check-in
	alojado = bool(datos.get("alojado"))
	if not datos.get("cancelada"):
		titulo = texts.ALOJADO[idioma]["titulo_alojado"] if alojado else t["confirmada"]
		partes += [
			f'<h1 style="margin:0 0 16px 0;font-size:24px;line-height:32px;">{escape(titulo)}</h1>',
			f"<p>{escape(t['saludo'].format(nombre=datos['nombre']))}</p>" if datos["nombre"] else "",
			f"<p>{escape(_entrada(datos, idioma))}</p>",
		]
	partes += [
		'<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" '
		'style="border-collapse:collapse;margin:16px 0 24px 0;">' + "".join(_fila(*f) for f in filas) + "</table>",
	]
	# el correo es el aviso del pago, no un comprobante fiscal (23-11, el fundador): la factura, siempre en el check-in;
	# que lo pagado es el total, solo si se pagó todo (la misma condición que la fila «Total · Pagado»)
	pago = [t["pagado_total"]] if pagado_todo else []
	if not datos.get("cancelada") and not alojado:
		partes.append(f"<p data-factura>{escape(' '.join([*pago, t['factura']]))}</p>")
	elif alojado and pago:
		partes.append(f"<p>{escape(pago[0])}</p>")
	# HR-349 (D-HR-74): el recibo del hotel de ese pago, con su enlace (la página /recibo, que se puede imprimir)
	if datos.get("recibo"):
		antes, _, despues = t["recibo"].partition("{numero}")
		enlace = correo.enlace(datos["recibo"]["numero"], datos["recibo"]["url"])
		partes.append(f"<p data-recibo>{escape(antes)}{enlace}{escape(despues)}</p>")
	if aviso_iva_residentes(datos["llegada"], datos["salida"]) and not alojado:
		partes.append(f'<p data-aviso="iva">{escape(t["iva"])}</p>')
	if datos["entrada"] and datos["salida_hora"]:
		horario = t["horario"].format(entrada=datos["entrada"], salida=datos["salida_hora"])
		partes.append(f"<p>{escape(horario.partition(' · ')[2] if alojado else horario)}</p>")  # el alojado: su check-out
	if datos.get("cancelacion"):
		c = datos["cancelacion"]
		if "parrafos" in c:  # HR-423: la de la plataforma, en la copia al hotel
			titulo, textos = c["titulo"], c["parrafos"]
		else:
			titulo, textos = cancelacion.parrafos(idioma, c["dias"], c["cargo"], c["no_show"], tramos=c["tramos"],
			                                      no_reembolsable=c["no_reembolsable"])
		partes.append(f'<h2 style="margin:24px 0 4px 0;font-size:18px;line-height:24px;">{escape(titulo)}</h2>'
		              + "".join(f'<p data-cancelacion style="margin:0 0 8px 0;">{escape(x)}</p>' for x in textos))
	if datos["direccion"]:
		partes.append(f'<h2 style="margin:24px 0 4px 0;font-size:18px;line-height:24px;">{escape(t["direccion"])}</h2>'
		              f'<p style="margin:0;">{escape(datos["direccion"])}</p>')
	contacto = [escape(datos["telefono"])] if datos["telefono"] else []
	if datos["correo"]:
		contacto.append(correo.enlace(datos["correo"], f"mailto:{datos['correo']}"))
	if contacto:
		partes.append(f'<h2 style="margin:24px 0 4px 0;font-size:18px;line-height:24px;">{escape(t["contacto"])}</h2>'
		              f'<p style="margin:0;">{" · ".join(contacto)}</p>')
	partes.append(f'<p style="margin-top:24px;">{escape(t["ayuda"])}</p>')
	partes.append(f"<p>{escape(t['despedida'].format(hotel=datos['hotel']))}</p>")
	return t["asunto"].format(hotel=datos["hotel"]), "".join(p for p in partes if p)
