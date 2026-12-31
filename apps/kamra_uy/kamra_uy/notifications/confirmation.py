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

HR-454 (la auditoría del 08-12):
- La reserva de la web que se confirma sin cobrar (recepción pulsa «Confirmar sin pago», o un cupón del 100 %) también
  manda su correo y la copia al hotel, con la entrada de las de recepción. La que nace confirmada la manda
  kamra_uy.booking.residence.book al acabar (`tras_reservar`): Kamra guarda el correo del huésped después de crearla.
- A quién: `guest_email` es el de ESA reserva (kamra.guest_email): una de plataforma, al que mandó la plataforma con ella;
  una directa, nunca al correo de relevo de una reserva vieja de Booking.
- Con un correo que no vale («juan@gmail»), Frappe no encola nada y no lo dice: `encolar` no da el correo por enviado y
  suena la campana de recepción (`avisa_correo_no_valido`).
- La venta de una plataforma que entra retenida, sin habitación o en otra moneda, avisa al hotel al entrar («Nueva Reserva
  sin confirmar») y no al confirmarla.
- Un pago en la cuenta común de un grupo no dice «Total», «Pagado» ni «Pagaste el total»: es de varias habitaciones.

HR-524: la reserva web de varias habitaciones (Kamra, book_rooms; kamra_uy.booking.grupo) es una para el huésped: UN
correo y UNA copia al hotel, de la principal (donde está el pago de todas y su recibo), con una línea por tipo en
«Habitaciones» (texts.GRUPO: cuántas, el nombre y quiénes van), todos los huéspedes, el total de todas y lo pagado. Las demás
habitaciones, al confirmarse con ella, no mandan nada. Con una habitación, todo como antes.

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
from frappe.utils import (add_days, cint, date_diff, flt, get_datetime, get_system_timezone, getdate, now_datetime,
                          validate_email_address)
from kamra import guest_email as correo_de_la_reserva
from kamra.channel_payments import PENALTIES_FIELD

from kamra_uy.booking import grupo
from kamra_uy.branding import correo, marca
from kamra_uy.notifications import cancelacion, formato
from kamra_uy.notifications import texts
from kamra_uy.notifications.texts import TEXTOS
from kamra_uy.pure.payments import is_payer_email
from kamra_uy.pure.turismo import aviso_iva_residentes
from kamra_uy.savepoint import deshaz_hasta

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
		{"fieldname": correo_de_la_reserva.GUEST_EMAIL_FIELD, "label": "Correo del huésped en la plataforma",
		 "fieldtype": "Data", "read_only": 1, "hidden": 1, "no_copy": 1, "print_hide": 1, "insert_after": PENALTIES_FIELD,
		 "module": MODULE,
		 "description": "El correo que la plataforma mandó con esta reserva (HR-454; lo guarda kamra.channel_payments): los "
		                "correos de esta reserva van a él, no al de otra reserva del mismo huésped."},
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
		# con el idioma del panel puesto (kamra.panel_language), el que habría sin él
		codigo = _codigo(getattr(frappe.local, "kept_lang", None) or getattr(frappe.local, "lang", None))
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


def _web_confirmation(doc) -> bool:
	"""Una reserva web que pasa de retenida (o solicitada) a Confirmed: el aviso del pago de core o, HR-454, recepción que
	la confirma sin pago. La que nace confirmada, no: `tras_reservar`."""
	if doc.get("source") != SOURCE or de_plataforma(doc) or doc.get("status") != "Confirmed" or _loading():
		return False
	before = doc.get_doc_before_save()
	return bool(before) and not doc.flags.get("in_insert") and before.get("status") in (*HELD, "Requested")


def _confirmed_on_the_web(doc) -> bool:
	return not doc.get(SENT_FIELD) and not _quiet() and _web_confirmation(doc)


def tras_reservar(reservation: str | None, repetida: bool = False) -> None:
	"""HR-454: la reserva web que nace confirmada (un cupón del 100 %), con todo guardado: su correo y la copia al hotel.
	`repetida`: el mismo envío del formulario otra vez."""
	if repetida or not reservation or _loading():
		return
	res = frappe.get_doc("Reservation", reservation)
	if res.source != SOURCE or res.status != "Confirmed" or grupo.principal_de(res):
		return
	if not res.get(SENT_FIELD) and not _quiet():
		send(res)
	if not res.get(HOTEL_FIELD) and not frappe.flags.get(HOTEL_QUIET):
		send_to_the_hotel(res)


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
	(«duplicate_ignored»). Una retenida («Requested»: sin habitación, o en otra moneda) avisa también al entrar (HR-454:
	es la más urgente); la que entró antes de HR-454, cuando recepción la confirma (la marca de la copia hace el
	resto)."""
	if doc.get("source") != "OTA" or _loading():
		return False
	if doc.flags.get("in_insert"):
		return doc.get("status") in ("Confirmed", "Requested")
	if doc.get("status") != "Confirmed":
		return False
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
	return not de_plataforma(doc) and (_web_confirmation(doc) or _desk_confirmation(doc))


def on_reservation_update(doc, method=None) -> None:
	"""on_update de Reservation: la reserva web que confirma un pago se lleva su correo, una vez; y la de recepción que
	se confirma, también (HR-374). Y el hotel, su copia (HR-408), con su propia marca."""
	from kamra_uy.notifications import pago

	if doc.get("source") == SOURCE and grupo.principal_de(doc):
		return  # HR-524: otra habitación de una reserva de varias: el correo y la copia, uno, los de su principal
	hotel = _hotel_copy_due(doc)  # antes de `send`, que marca la reserva
	if pago.a_mano(doc.name) or (pago.en_el_mostrador() and not de_plataforma(doc)):
		return  # HR-413: durante un pago a mano, el correo y la copia los decide pago.tras_pago, con el pago asentado
	if _confirmed_on_the_web(doc) or _confirmed_by_the_desk(doc):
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
	except CorreoNoValido:
		frappe.db.rollback(save_point=_SAVEPOINT)
		avisa_correo_no_valido(res)
		return False
	except Exception as e:
		deshaz_hasta(_SAVEPOINT)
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


class CorreoNoValido(Exception):
	"""El correo del huésped no es una dirección («juan@gmail»): Frappe no lo encola (HR-454)."""


def avisa_correo_no_valido(res) -> None:
	"""La campana de recepción: el huésped no recibió su correo y hay que corregir la dirección."""
	from kamra.notifications import record

	record(res.property, "front-desk", texts.BELL_CORREO_NO_VALIDO.format(huesped=_una_linea(res.get("guest_name"))),
	       doctype="Reservation", name=res.name, route=f"/reservations?open={res.name}")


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
		deshaz_hasta(_HOTEL_SAVEPOINT)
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


def compose_for_the_hotel(res, cancelada: str | None = None, modificada: dict | None = None) -> dict:
	"""{to, subject, message, sender} de la copia del hotel (HR-408): al correo de la Property, con el asunto que pidió
	el fundador, que termina en «- Origen: …» (HR-416), y el cuerpo del correo del huésped en español, con sus solicitudes
	especiales arriba del todo si escribió alguna (HR-416: arriba va eso, no el origen). La de
	una plataforma, con la entrada de las de recepción (no dice «Recibimos tu pago») y sin nada del pago; sus
	solicitudes son lo que Kamra guarda de la plataforma en `special_requests` (los comentarios del huésped y el
	contacto que la ficha del huésped no admite).
	`cancelada` (HR-417, kamra_uy.notifications.cancelada): la frase de cuándo se canceló; el asunto empieza por
	«Reserva Cancelada» y el cuerpo dice arriba del todo que lo está y cuándo.
	`modificada` (HR-466, kamra_uy.notifications.modificada): {frase, filas}, lo que cambió la plataforma; el asunto
	empieza por «Reserva Modificada» y el cuerpo dice arriba del todo el antes y el después, sin nada dicho al huésped."""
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
		if datos.get("habitaciones"):
			# HR-524D: cada habitación cancelada de una reserva web de varias lleva su copia: la suya, no la lista
			datos.update(habitaciones=[], habitacion=room_name(res, "es"), total=flt(res.get("amount_after_tax")),
			             huespedes=cint(res.get("adults")) + cint(res.get("children")),
			             con_iva=flt(res.get("tax_amount")) > 0.005)
	elif res.get("status") == "Requested":  # HR-454: vendida y sin confirmar
		from kamra.channel_manager import OVERBOOKED

		sin_sitio = OVERBOOKED in datos["solicitudes"]
		datos["solicitudes"] = datos["solicitudes"].replace(OVERBOOKED, "").strip()
		datos["retenida"] = texts.RETENIDA["sin_habitacion" if sin_sitio else "por_revisar"]
	fechas = "-".join(getdate(x).strftime("%d/%m/%Y") for x in (res.check_in_date, res.check_out_date))
	if modificada:
		datos["modificada"] = modificada
	titulo = "Reserva Cancelada" if cancelada else texts.MODIFICADA["asunto"] if modificada else texts.RETENIDA["asunto"] if datos.get("retenida") else "Nueva Reserva"
	if datos["madrugada"] and titulo == "Nueva Reserva":  # 90A: que se vea en la bandeja, con la habitación que ya tiene
		titulo = f"{texts.LLEGA_AHORA}{_sus_habitaciones(res)} - {titulo}"
	subject = (f"{titulo}: {_una_linea(datos['nombre'])} - {_una_linea(datos['habitacion'])} - {fechas}"
	           f" - Origen: {_origen(res)}")
	_, html = render(datos, "es")
	return {"to": to, "subject": subject, "message": correo.envolver(html, "es"), "sender": sender(prop)}


def _sus_habitaciones(res) -> str:
	"""«, habitación 204» o «, habitaciones 204 y 301»: las que ya tiene la reserva (todas, si es de varias)."""
	numeros = [n for r in grupo.habitaciones(res) or [res]
	           if (n := frappe.db.get_value("Room", r.get("room"), "room_number") if r.get("room") else None)]
	if not numeros:
		return ""
	return f", habitación {numeros[0]}" if len(numeros) == 1 else f", habitaciones {', '.join(numeros[:-1])} y {numeros[-1]}"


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
	"""El correo de ESTA reserva (HR-454, kamra.guest_email): "" si no hay ninguno que sea suyo."""
	return correo_de_la_reserva.of_booking(res)


def destinatario(res) -> tuple[str, bool]:
	"""A quién va el correo de un pago de `res` y si es quien pagó (HR-427): el del huésped si vale para cobrar (el
	`has_email` de la página del enlace, pure.payments.is_payer_email: con él la página no pidió otro); si no, el que
	escribió quien paga mientras se asienta su pago (`al_pagador`); si tampoco, el del huésped tal cual ("": a nadie). El de
	relevo de una plataforma no vale si quien paga dio el suyo (HR-466)."""
	propio = guest_email(res)
	pagador = (frappe.flags.get(PAGADOR_FLAG) or {}).get(res.get("name"))
	if pagador and (not is_payer_email(propio) or correo_de_la_reserva.is_relay(propio)):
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
                   "checkout_time", "booking_language"]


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
		datos.update(recepcion=False, recibo=_recibo_del_pago(por_pago), de_grupo=_de_grupo(por_pago),
		             medio=_medio_del_pago(por_pago, idioma))
	subject, html = render(datos, idioma)
	return {"to": to, "subject": subject, "message": correo.envolver(html, idioma), "sender": sender(prop),
	        "reply_to": datos["correo"] or None, "idioma": idioma, "texto": texto_si_plataforma(res, html, idioma),
	        "llano": correo.texto(html, idioma), "pagador": pagador}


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
	except CorreoNoValido:
		frappe.db.rollback(save_point=_PAGO_SAVEPOINT)
		avisa_correo_no_valido(res)
		return False
	except Exception as e:
		deshaz_hasta(_PAGO_SAVEPOINT)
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
	# HR-466: la habitación la cobró la plataforma (o su tarjeta virtual): lo que pagó aquí no se compara con el total
	aparte = _de_grupo(fila) or (de_plataforma(res) and res.get("ota_collect") in ("OTA", "Virtual card"))
	if alojado and res.get("group_booking"):  # HR-501: ni con el de una si pagó también lo de su grupo
		from kamra.folio import paid_by_group

		aparte = aparte or paid_by_group(res) or datos["pagado"] > datos["total"] + 0.005
	datos.update(recibo=_recibo_del_pago(fila), alojado=alojado, de_grupo=aparte, medio=_medio_del_pago(fila, idioma),
	             intro_pago=intro.format(importe=_importe_del_pago(fila, datos["moneda"], idioma)))
	if de_plataforma(res) or alojado:
		datos["cancelacion"] = None  # HR-427: al huésped ya alojado, la política de cancelación ya no le dice nada
	_, html = render(datos, idioma)
	return {"to": to, "subject": p["asunto_pago"].format(hotel=datos["hotel"]), "message": correo.envolver(html, idioma),
	        "sender": sender(prop), "reply_to": datos["correo"] or None, "idioma": idioma,
	        "texto": texto_si_plataforma(res, html, idioma), "llano": correo.texto(html, idioma), "pagador": pagador}


def texto_si_plataforma(res, html: str, idioma: str) -> str | None:
	"""HR-425 (el fundador, 04-12): al huésped de una reserva de plataforma (Booking, Expedia, Despegar…: su origen,
	`de_plataforma`, no el dominio del correo) el correo le llega como mensaje interno de la plataforma, que convierte el
	HTML en texto y lo descoloca: el suyo va en texto llano, con los mismos textos (correo.texto). None: en HTML, como
	ahora (las reservas propias; las copias al hotel no pasan por aquí). El de Expedia, además, sin los signos que Expedia
	estropea (88G)."""
	from kamra_uy.notifications import expedia

	if not de_plataforma(res):
		return None
	texto = correo.texto(html, idioma)
	return expedia.sin_signos(texto, idioma, res.get("property")) if expedia.es_su_reserva(res) else texto


def encolar(mail: dict, res, ref: tuple[str, str] | None = None, attachments: list[dict] | None = None):
	"""Encola el correo `mail` (de compose, compose_pago o enlace.compose) al huésped de `res`, desde el correo de la
	Property y con las respuestas a él; con su «texto» (HR-425), en una sola parte text/plain; con su «llano» (HR-454), la
	parte de texto lleva los enlaces, que la de Frappe pierde. CorreoNoValido si la dirección no vale: Frappe no la
	encola, no lanza y deja la dirección en el Error Log. `ref`: el documento del que es el correo, si no es la reserva;
	`attachments`: sus adjuntos (la factura, fiscal/envio.py), que se pierden si va con «texto»."""
	doctype, nombre = ref or ("Reservation", res.name)
	if not validate_email_address(mail["to"]):
		raise CorreoNoValido
	cola = frappe.sendmail(recipients=[mail["to"]], subject=mail["subject"], message=mail["message"],
	                       sender=mail["sender"], reply_to=mail["reply_to"], reference_doctype=doctype,
	                       reference_name=nombre, message_id=mail.get("message_id"), attachments=attachments)
	if mail.get("texto"):
		correo.solo_texto(cola, mail["texto"])
	elif mail.get("llano"):
		correo.con_texto(cola, mail["llano"])
	return cola


def _de_grupo(fila: str) -> bool:
	"""HR-454: si la línea del pago está en la cuenta común de un grupo, que Kamra cuelga de la reserva principal: es de
	varias habitaciones y no se compara con el precio de una."""
	folio = frappe.db.get_value("Folio Payment", fila, "parent")
	return bool(folio) and frappe.db.get_value("Folio", folio, "folio_type") == "Group"


def _importe_del_pago(fila: str, moneda: str, idioma: str) -> str:
	"""Lo que se recibió en la línea `fila` (D-S413-8): «US$ 500»; en otra moneda, la recibida y, entre paréntesis, la de
	la reserva («$ 20.000 (US$ 490)»). Nunca la referencia ni la tarjeta; el medio, en su fila (`_medio_del_pago`)."""
	linea = frappe.db.get_value("Folio Payment", fila, ["amount", "currency", "fx_amount"], as_dict=True)
	casa = formato.importe(linea.amount, moneda, idioma)
	otra = (linea.currency or "").upper()
	if flt(linea.fx_amount) and otra and otra != moneda:
		return f"{formato.importe(linea.fx_amount, otra, idioma)} ({casa})"
	return casa


def _medio_del_pago(fila: str, idioma: str) -> tuple[str, str] | None:
	"""HR-466 (D-HR-126): con qué pagó en recepción, como lo dice su recibo. El enlace y la web, nada."""
	from kamra_uy.receipts import model

	return model.medio(frappe.db.get_value("Folio Payment", fila, "mode"), idioma)


def _recibo_del_pago(fila: str) -> dict | None:
	from kamra_uy.receipts import issue

	return issue.for_payment(fila)


def _property(res):
	return frappe.db.get_value("Property", res.property, PROPERTY_FIELDS, as_dict=True)


def _datos(res, prop, idioma: str) -> dict:
	"""Lo que el cuerpo del correo cuenta de `res`, con la habitación en `idioma`."""
	from kamra.business_date import booked_to_arrive_now
	from kamra.channel_payments import kept_off_the_bill

	# HR-507f: la comisión que el huésped ya le pagó a Despegar también es pagado suyo, aunque su línea nazca al entrar
	pagado = round(_pagado(res.name) + kept_off_the_bill(res), 2)
	return {
		"hotel": prop.property_name or res.property,
		"nombre": (res.get("guest_name") or "").strip(),
		"referencia": res.name,
		"llegada": res.check_in_date,
		"salida": res.check_out_date,
		# 90A: reservó de madrugada para entrar en ese momento: el día del calendario en que entra
		"madrugada": add_days(res.check_in_date, 1) if booked_to_arrive_now(res) else None,
		"noches": cint(res.get("nights")) or date_diff(res.check_out_date, res.check_in_date),
		"habitacion": room_name(res, idioma),
		"huespedes": cint(res.get("adults")) + cint(res.get("children")),
		"total": total_de(res),
		"pagado": pagado,
		"moneda": (prop.currency or "").upper(),
		"entrada": formato.hora(prop.checkin_time),
		"salida_hora": formato.hora(prop.checkout_time),
		"direccion": direccion(prop),
		"telefono": (prop.phone or "").strip(),
		"correo": (prop.email or "").strip(),
		"cancelacion": _cancelacion(res),
		"recibo": _recibo(res.name),
		# HR-374: la de recepción no se confirma por un pago de la web: su entrada no dice «Recibimos tu pago». HR-454: la
		# de la web confirmada sin cobrar, tampoco
		"recepcion": res.get("source") != SOURCE or pagado <= 0.005,
		# HR-454: a quien ya lleva el IVA en su total no se le dice que tendrá que pagarlo
		"con_iva": flt(res.get("tax_amount")) > 0.005,
		**_del_grupo(res, idioma),
	}


def _del_grupo(res, idioma: str) -> dict:
	"""HR-524: lo que cambia en el correo de la principal de una reserva web de varias habitaciones: una línea por tipo
	(`habitaciones`, y juntas en `habitacion`, la del asunto de la copia al hotel), todos los huéspedes, el total de
	todas y si alguna lleva IVA. Lo pagado ya es el de todas: el pago está en la cuenta de la principal. {} con otra."""
	rooms = grupo.habitaciones(res)
	if not rooms:
		return {}
	lineas = lineas_de(rooms, idioma)
	return {
		"habitaciones": lineas,
		"habitacion": " · ".join(lineas),
		"huespedes": sum(cint(r.get("adults")) + cint(r.get("children")) for r in rooms),
		"total": total_de_todas(rooms),
		"con_iva": any(flt(r.get("tax_amount")) > 0.005 for r in rooms),
	}


def lineas_de(rooms: list, idioma: str) -> list[str]:
	"""HR-524: una línea por tipo de las habitaciones `rooms` (reservas, o dicts con room_type, adults, children y
	amount_after_tax), en el orden de la web: «1 × Apartamento, 5 personas»."""
	from kamra import public_api

	g = texts.GRUPO[idioma]
	lineas = []
	for row in public_api._rooms_said(rooms):
		codigo = frappe.db.get_value("Room Type", row["room_type"], "room_type_code")
		nombre = texts.habitacion(row["room_type_name"] or row["room_type"], codigo, idioma)
		lineas.append(g["linea"].format(n=row["count"], habitacion=nombre, personas=texts.van(row["guests"], idioma)))
	return lineas


def total_de(res) -> float:
	"""El total que dice el correo: el guardado o, si la cuenta cobrará algo que ese no dice (kamra.folio.beyond_total),
	el de la ficha."""
	from kamra.api import _stay_balance
	from kamra.folio import beyond_total

	return flt(_stay_balance(res.name)["total"] if beyond_total(res) else res.get("amount_after_tax"))


def total_de_todas(rooms: list) -> float:
	"""El total de las habitaciones `rooms` (reservas o sus filas) que dice el correo de varias: el de cada una como
	total_de, el de su ficha (HR-504)."""
	return round(sum(total_de(frappe.get_doc("Reservation", r.get("name"))) for r in rooms), 2)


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


def _cancelacion(res) -> dict:
	"""La política de cancelación con la que se vendió `res` (HR-464: kamra.sold_terms, lo mismo que cobra Kamra): los
	tramos mandan sobre los días, y unas fechas no reembolsables, sobre los dos. Un correo reenviado dice lo del primero: si el
	plazo gratis ya había pasado (HR-468) lo decide el día de la venta, no el del envío."""
	from kamra import sold_terms

	c = sold_terms.of(res)
	return {"dias": c["free_cancel_days"], "cargo": c["cancellation_fee"], "no_show": c["no_show_charge"],
	        "tramos": [{"days_before": t["days_before"], "charge_pct": t["charge_pct"]} for t in c["tiers"]],
	        "no_reembolsable": c["non_refundable"],
	        "fuera_de_plazo": bool(sold_terms.late_cancel_days(
		        c, res.check_in_date, sold_terms.counted_on(res, sold_terms.sold_on(res))))}


def _entrada(datos: dict, idioma: str) -> str:
	"""La frase de entrada: la del correo «pago» (HR-413), la de las de recepción (HR-374) o «Recibimos tu pago…»."""
	if datos.get("intro"):  # HR-473: la del resumen
		return datos["intro"]
	if datos.get("intro_pago"):
		return datos["intro_pago"]
	return texts.BORRADORES[idioma]["intro_recepcion"] if datos.get("recepcion") else TEXTOS[idioma]["intro"]


# --- el cuerpo ---------------------------------------------------------------------------------------------------

_TD = "padding:8px 0;border-bottom:1px solid #E4E1EC;vertical-align:top;"
_ENTERO = 24  # HR-454: una referencia, una fecha o un importe no se parten en dos líneas en el móvil; se parte el rótulo


def _fila(rotulo: str, valor: str) -> str:
	entero = "white-space:nowrap;" if len(valor) <= _ENTERO else ""
	return (f'<tr><td style="{_TD}padding-right:16px;">{escape(rotulo)}</td>'
	        f'<td style="{_TD}text-align:right;{entero}"><strong>{escape(valor)}</strong></td></tr>')


def _con_importes(frase: str) -> str:
	"""La frase escapada, sin que el símbolo de un importe se quede solo al final de una línea."""
	return escape(frase).replace("$ ", "$&nbsp;")


def render(datos: dict, idioma: str) -> tuple[str, str]:
	"""(asunto, cuerpo HTML) en `idioma` (es, pt o en). Todo lo que viene de la reserva va escapado.

	HR-473: el resumen de la reserva (kamra_uy.notifications.resumen) pasa además `titulo`, `intro` (la frase de
	entrada), `estado` y `estadia` (filas antes y después de las de la estadía), `filas_dinero` (las cifras, ya
	escritas: sin ellas, el total y lo pagado de la confirmación), `nota` (frases bajo la tabla) y
	`sin_aviso_iva`. Sin esas claves, el cuerpo es el de siempre."""
	t = TEXTOS[idioma]
	llegada = (t["llegada"], formato.fecha_corta(datos["llegada"], idioma))
	salida = formato.fecha_corta(datos["salida"], idioma)
	if datos.get("madrugada"):  # 90A
		ahora, dia = texts.AHORA[idioma], formato.fecha_corta(datos["madrugada"], idioma)
		llegada = (ahora["entrada"], ahora["al_llegar"].format(fecha=dia if idioma == "en" else dia[0].lower() + dia[1:]))
		if datos["salida_hora"]:
			salida = ahora["salida"].format(fecha=salida, hora=datos["salida_hora"])
	filas = [
		*datos.get("estado", ()),
		(t["referencia"], datos["referencia"]),
		llegada,
		(t["salida"], salida),
		(t["noches"], str(datos["noches"])),
		# HR-524: con varias habitaciones, «Habitaciones» y una línea por tipo
		*([(texts.GRUPO[idioma]["habitaciones"] if i == 0 else "", linea)
		   for i, linea in enumerate(datos["habitaciones"])] if datos.get("habitaciones")
		  else [(t["habitacion"], datos["habitacion"])]),
		(t["huespedes"], str(datos["huespedes"])),
		*datos.get("estadia", ()),
	]
	# como la página de confirmada: «Total US$ 390 · Pagado», o el total y lo pagado si no se pagó todo
	# HR-408: la copia de una de plataforma no dice nada del pago (ni con un total de 0)
	# HR-454: la de un pago en la cuenta de un grupo, ni el total: lo pagado es de varias habitaciones
	resumen = "filas_dinero" in datos  # HR-473: las cifras vienen dadas, de la cuenta
	pagado_todo = (not resumen and not datos.get("sin_pago") and not datos.get("de_grupo")
	               and datos["pagado"] >= datos["total"] - 0.005)
	total = "" if resumen else formato.importe(datos["total"], datos["moneda"], idioma)
	if resumen:
		filas += datos["filas_dinero"]
	elif datos.get("de_grupo"):
		pass
	elif pagado_todo:
		filas.append((t["total"], f"{total} · {t['pagado']}"))
	elif datos["pagado"] > 0.005:
		filas += [(t["total"], total), (t["pagado"], formato.importe(datos["pagado"], datos["moneda"], idioma)),
		          # HR-413 (D-S413-7): y lo que falta
		          (texts.PAGO[idioma]["pendiente"],
		           formato.importe(datos["total"] - datos["pagado"], datos["moneda"], idioma))]
	else:  # HR-374: una de recepción sin cobrar todavía no dice «Pagado US$ 0»
		filas.append((t["total"], total))
	if datos.get("medio"):  # HR-466: solo el correo de un pago que registró recepción
		filas.append(datos["medio"])

	partes = []
	# HR-417: la copia al hotel de una cancelación dice arriba del todo, bien visible, que está cancelada y cuándo, en
	# lugar del «Reserva confirmada», el saludo, la entrada y la línea de la factura del correo del huésped
	if datos.get("cancelada"):
		partes.append(f'<h1 style="margin:0 0 8px 0;font-size:24px;line-height:32px;">'
		              f'{escape(texts.BORRADORES[idioma]["cancelada"])}</h1>'
		              f'<p data-cancelada style="margin:0 0 16px 0;"><strong>{escape(datos["cancelada"])}</strong></p>')
	cambio = datos.get("modificada")  # HR-466: la copia al hotel de lo que cambió la plataforma
	if cambio:
		partes.append(f'<h1 style="margin:0 0 8px 0;font-size:24px;line-height:32px;">'
		              f'{escape(texts.MODIFICADA["titulo"])}</h1>'
		              f'<p data-modificada style="margin:0 0 16px 0;"><strong>{escape(cambio["frase"])}</strong></p>')
	if datos.get("retenida"):  # HR-454: la copia al hotel de una venta sin confirmar
		partes.append(("" if cambio else f'<h1 style="margin:0 0 8px 0;font-size:24px;line-height:32px;">'
		               f'{escape(texts.RETENIDA["titulo"])}</h1>') +
		              f'<p data-retenida style="margin:0 0 16px 0;"><strong>{escape(datos["retenida"])}</strong></p>')
	if cambio:
		partes.append('<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" '
		              'style="border-collapse:collapse;margin:0 0 24px 0;"><tr>'
		              + "".join(f'<th style="{_TD}text-align:left;font-weight:normal;">{escape(x)}</th>'
		                        for x in ("", texts.MODIFICADA["antes"], texts.MODIFICADA["ahora"])) + "</tr>"
		              + "".join(f'<tr data-cambio><td style="{_TD}padding-right:12px;">{escape(rotulo)}</td>'
		                        f'<td style="{_TD}padding-right:12px;">{_con_importes(antes)}</td>'
		                        f'<td style="{_TD}"><strong>{_con_importes(ahora)}</strong></td></tr>'
		                        for rotulo, antes, ahora in cambio["filas"]) + "</table>"
		              f'<h2 style="margin:0 0 4px 0;font-size:18px;line-height:24px;">'
		              f'{escape(texts.MODIFICADA["queda"])}</h2>')
	# HR-408/HR-416: solo en la copia del hotel, y arriba del todo, lo que el huésped escribió en «Solicitudes
	# especiales» de la web (o lo que Kamra guarda de la plataforma); sin solicitudes, empieza como la del huésped
	if datos.get("solicitudes"):
		lineas = "<br>".join(escape(x) for x in datos["solicitudes"].splitlines())
		partes.append(f'<h2 style="margin:0 0 4px 0;font-size:18px;line-height:24px;">{escape(SOLICITUDES)}</h2>'
		              f'<p data-solicitudes style="margin:0 0 16px 0;">{lineas}</p>')
	# HR-427 (D-HR-112): al huésped ya alojado, su pago sin «Reserva confirmada», la línea de la factura,
	# el IVA de la reserva ni la hora del check-in
	alojado = bool(datos.get("alojado"))
	al_huesped = not datos.get("cancelada") and not datos.get("retenida") and not cambio
	if al_huesped:
		titulo = datos.get("titulo") or (texts.ALOJADO[idioma]["titulo_alojado"] if alojado else t["confirmada"])
		partes += [
			f'<h1 style="margin:0 0 16px 0;font-size:24px;line-height:32px;">{escape(titulo)}</h1>',
			f"<p>{escape(t['saludo'].format(nombre=datos['nombre']))}</p>" if datos["nombre"] else "",
			f"<p>{_con_importes(_entrada(datos, idioma))}</p>",
		]
	partes += [
		'<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" '
		'style="border-collapse:collapse;margin:16px 0 24px 0;">' + "".join(_fila(*f) for f in filas) + "</table>",
	]
	# el correo es el aviso del pago, no un comprobante fiscal (23-11, el fundador): la factura llega por correo (101B);
	# que lo pagado es el total, solo si se pagó todo (la misma condición que la fila «Total · Pagado»)
	pago = [t["pagado_total"]] if pagado_todo else []
	for frase in datos.get("nota") or ():  # HR-473: quién cobra, y que el enlace se pide
		partes.append(f"<p data-nota>{_con_importes(frase)}</p>")
	if resumen:  # el resumen no es el aviso de un pago: sin la línea de la factura
		pass
	elif al_huesped and not alojado:
		partes.append(f"<p data-factura>{escape(' '.join([*pago, t['factura']]))}</p>")
	elif alojado and pago:
		partes.append(f"<p>{escape(pago[0])}</p>")
	# HR-349 (D-HR-74): el recibo del hotel de ese pago, con su enlace (la página /recibo, que se puede imprimir)
	if datos.get("recibo"):
		antes, _, despues = t["recibo"].partition("{numero}")
		enlace = correo.enlace(datos["recibo"]["numero"], datos["recibo"]["url"])
		partes.append(f"<p data-recibo>{escape(antes)}{enlace}{escape(despues)}</p>")
	if aviso_iva_residentes(datos["llegada"], datos["salida"]) and not alojado and not datos.get("con_iva") and not cambio \
			and not datos.get("sin_aviso_iva"):
		partes.append(f'<p data-aviso="iva">{escape(t["iva"])}</p>')
	if datos["entrada"] and datos["salida_hora"]:
		horario = t["horario"].format(entrada=datos["entrada"], salida=datos["salida_hora"])
		solo_salida = alojado or datos.get("madrugada")  # el alojado, y el que entra al llegar (90A): su check-out
		partes.append(f"<p>{escape(horario.partition(' · ')[2] if solo_salida else horario)}</p>")
	if datos.get("cancelacion"):
		c = datos["cancelacion"]
		if "parrafos" in c:  # HR-423: la de la plataforma, en la copia al hotel
			titulo, textos = c["titulo"], c["parrafos"]
		else:
			titulo, textos = cancelacion.parrafos(idioma, c["dias"], c["cargo"], c["no_show"], tramos=c["tramos"],
			                                      no_reembolsable=c["no_reembolsable"], fuera_de_plazo=c["fuera_de_plazo"])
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
	if not cambio:  # HR-466: es solo para el hotel
		partes.append(f'<p style="margin-top:24px;">{escape(t["ayuda"])}</p>')
		partes.append(f"<p>{escape(t['despedida'].format(hotel=datos['hotel']))}</p>")
	return t["asunto"].format(hotel=datos["hotel"]), "".join(p for p in partes if p)
