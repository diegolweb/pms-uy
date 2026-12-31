"""La factura, por correo y sola (101B; el fundador, 31-12): en PDF, a la dirección que recepción deja escrita al emitirla.

- **A quién** (`propuesto`, `destino`): se guarda SOLO en la factura (`UY CFE.mail_to`). Ni en la ficha del huésped, ni en la
  reserva, ni en la empresa: los demás correos no cambian. Nunca a la dirección de una plataforma.
- **Cuándo** (`toca`): emitida por Gsoft y aceptada por la DGI, o a los `ESPERA` minutos sin que la rechace: por los e-Ticket
  pequeños la DGI no contesta. Pendiente, en contingencia, rechazada, apuntada a mano o acreditada entera: nada.
- **Una sola vez** (`sweep`, cada 5 minutos: lo único que manda solo): `mail_sent_on` se pone con la fila bloqueada y en la
  misma transacción que encola. El aviso de core y el sondeo solo cambian el estado; ninguno manda.
- **Nunca toca la factura:** va después de guardada, en otra transacción. Si falla, lo repite la pasada siguiente y, a las
  `HORAS`, suena la campana de recepción. Lo que ya está en la cola lo cuida notifications/cola.py.
- **El PDF** (`pdf`): los mismos datos y la misma hoja que /factura (www/factura.py), sin salir a la red.
"""

from __future__ import annotations

import base64
import json
import re
from datetime import datetime, timedelta, timezone
from html import escape

import frappe
from frappe.utils import add_to_date, cint, cstr, get_datetime, now_datetime, validate_email_address
from kamra import guest_email

from kamra_uy.branding import correo, marca
from kamra_uy.fiscal import connector, hoja, model
from kamra_uy.savepoint import deshaz_hasta

DOCTYPE = connector.DOCTYPE
ESPERA = 15  # minutos sin respuesta de la DGI: sale igual
HORAS = 24  # desde que se emitió, sin poder mandarla: se deja y se avisa
ANTIDOBLE = 60  # segundos: un segundo clic a la misma dirección no manda otra
COLA_DIAS = 2  # lo que se mira la cola de correo: notifications/cola.py ya se rindió mucho antes
LETRAS = ((400, "lato-latin.woff2"), (700, "lato-latin-700.woff2"))
# WeasyPrint suma dos veces el relleno de un recuadro con `border-box` dentro de un flex: las mismas medidas de la página,
# contadas sin él, dejan los recuadros y la fecha donde los pone el navegador
MEDIDAS = (".recuadro { box-sizing: content-box; min-width: 39.4mm; min-height: 8.4mm; } "
           ".vence .recuadro { min-width: 45.4mm; } .fecha { margin-left: auto; }")
LOG_TITLE = "kamra_uy: factura por correo sin enviar"
_SAVEPOINT = "kamra_uy_factura_por_correo"

NO_VALIDO = "Ese correo no es válido: revíselo."
DE_PLATAFORMA = "Ese correo es el de la plataforma y la factura no puede ir ahí: pida el correo propio del huésped."
NO_SE_ENVIA = "Esta factura no se puede enviar por correo."
FALLO = "No se pudo enviar el correo: pruebe de nuevo en un momento."


class SinCola(Exception):
	"""Frappe no encoló el correo (y no dijo por qué)."""


# --- a quién ------------------------------------------------------------------------------------------------------

def propuesto(reservation: str | None, rut: str | None) -> dict:
	"""Lo que propone `_propuesto`; si falla, nada: la vista previa, y con ella la factura, no dependen del correo."""
	try:
		return _propuesto(reservation, rut)
	except Exception as e:
		_registra(None, e)
		return {"to": "", "platform": None}


def _propuesto(reservation: str | None, rut: str | None) -> dict:
	"""{"to", "platform"}: la dirección que se propone al emitir, y la plataforma de la reserva si la suya no vale. Con
	`rut`, la de contacto de la empresa de la reserva, solo si ese RUT es el suyo; nunca la del huésped."""
	res = frappe.get_doc("Reservation", reservation) if reservation else None
	if res is None:
		return {"to": "", "platform": None}
	if rut:
		company = frappe.db.get_value("Corporate Account", res.company, ["gstin", "contact_email"], as_dict=True) \
			if res.get("company") else None
		suyo = company and re.sub(r"\D", "", company.gstin or "") == rut
		to = cstr(company.contact_email).strip() if suyo else ""
		return {"to": "" if _de_plataforma(to) else to, "platform": None}
	to = guest_email.of_booking(res)
	if _de_plataforma(to):
		to = ""
	return {"to": to, "platform": (res.get("channel") or "OTA") if not to and guest_email.is_platform(res) else None}


def _de_plataforma(to: str) -> bool:
	"""De relevo, o la que mandó una plataforma con alguna de sus reservas."""
	campo = guest_email.GUEST_EMAIL_FIELD
	return bool(to) and (guest_email.is_relay(to) or (
		frappe.get_meta("Reservation").has_field(campo) and bool(frappe.db.exists("Reservation", {campo: to}))))


def destino(valor) -> str | None:
	"""La dirección escrita, comprobada; None si no se pide enviarla."""
	to = cstr(valor).strip()
	if not to:
		return None
	if re.search(r"[\s,;<>]", to) or len(to) > 140 or not validate_email_address(to):
		_no(NO_VALIDO)
	if guest_email.is_relay(to):
		_no(DE_PLATAFORMA)
	return to


def _no(mensaje: str) -> None:
	from kamra_uy.caja.factura import Unprocessable

	frappe.throw(mensaje, Unprocessable)


# --- cuándo -------------------------------------------------------------------------------------------------------

def _ahora() -> datetime:
	return datetime.now(timezone.utc)


def _emitida(row) -> datetime | None:
	"""El instante en que se emitió; sin zona, la de Montevideo."""
	if not row.get("issued_at"):
		return None
	at = model._montevideo(row["issued_at"])
	return at if at.tzinfo else at.replace(tzinfo=timezone(timedelta(hours=-3)))


def enviable(row) -> bool:
	"""Si es una factura que se puede mandar, ahora o cuando se emita: ni nota de crédito, ni a mano, ni muerta."""
	from kamra_uy.caja.factura import _dead

	return (row.kind == "Original" and row.status != "Not needed" and row.get("dgi_status") != "rejected"
	        and not model.by_hand(row) and not _dead(row))


def toca(row, ahora: datetime) -> bool:
	if not (row.kind == "Original" and row.status == "Sent" and row.core_status == "issued"
	        and row.issued_via == "provider") or row.dgi_status == "rejected":
		return False
	emitida = _emitida(row)
	return row.dgi_status == "accepted" or bool(emitida and ahora - emitida >= timedelta(minutes=ESPERA))


def _acreditada(row) -> bool:
	from kamra_uy.caja import factura

	return factura._credited(row, [r for r in factura._rows(row.movement) if r.kind == "Credit note"]) >= factura._row_total(row)


# --- la hoja, en PDF ----------------------------------------------------------------------------------------------

def _data(mime: str, contenido: bytes) -> str:
	return f"data:{mime};base64,{base64.b64encode(contenido).decode()}"


def _estilo() -> str:
	"""Lo que solo lleva el PDF: Lato dentro (el servidor no la tiene; la página de pantalla no la carga) y `MEDIDAS`."""
	reglas = []
	for peso, fichero in LETRAS:
		with open(frappe.get_app_path("kamra_uy", "public", "fonts", fichero), "rb") as f:
			reglas.append(f"@font-face {{ font-family: Lato; font-weight: {peso}; src: url({_data('font/woff2', f.read())}); }}")
	return "<style>" + "\n".join([*reglas, MEDIDAS]) + "</style>"


def _con_logo(m: dict | None) -> dict | None:
	"""La marca con su logo dentro, leído del fichero del sitio; si no está, el nombre del hotel, como en la página."""
	if not m:
		return None
	try:
		logo = _data("image/png", frappe.get_doc("File", {"file_url": m["urls"]["logo"]}).get_content())
	except (frappe.DoesNotExistError, OSError):
		logo = ""
	return {**m, "urls": {**m["urls"], "logo": logo}}


def pdf(row, data: dict | None = None) -> bytes:
	"""La hoja de /factura en PDF. `data`: lo que dio core (`getCfePrint`), si ya se le preguntó."""
	from weasyprint import HTML
	from weasyprint.urls import URLFetcher

	from kamra_uy.www import factura as pagina

	contexto = pagina.hoja_de(row, data or pagina.datos(row), _con_logo(marca.guardada()))
	html = frappe.render_template("kamra_uy/www/factura.html", contexto).replace("</head>", f"{_estilo()}</head>", 1)
	return HTML(string=html, url_fetcher=URLFetcher(allowed_protocols=("data",))).write_pdf()


# --- el correo ----------------------------------------------------------------------------------------------------

def componer(row) -> dict:
	"""El correo de la factura `row` con su PDF, como lo quiere confirmation.encolar (sin `to`). Pregunta a core: antes de
	bloquear nada."""
	from kamra_uy.notifications import cambio, confirmation, formato, gracias, texts
	from kamra_uy.www import factura as pagina

	data = pagina.datos(row)
	reserva = frappe.db.get_value("UY Cash Movement", row.movement, "reservation") if row.movement else None
	res = frappe.get_doc("Reservation", reserva) if reserva else frappe._dict()
	prop = frappe.db.get_value("Property", row.property, confirmation.PROPERTY_FIELDS, as_dict=True)
	buyer = json.loads(row.request_json or "{}").get("buyer") or {}
	con_rut = buyer.get("type") == "rut"
	idioma = "es" if con_rut else cambio._idioma(res, prop)
	t = texts.FACTURA["empresa" if con_rut else idioma]
	hotel, numero = prop.property_name or row.property, f'{data["serie"]}-{data["number"]}'
	nombre = gracias._nombre(res) if not con_rut else ""
	filas = ((t["comprobante"], hoja.TIPOS[data["type_code"]]), (t["numero"], numero),
	         (t["fecha"], formato.fecha_corta(data["issue_date"][:10], idioma)),
	         (t["total"], formato.importe(data["totals"]["payable"], data["currency"], idioma)))
	html = "".join((
		f"<p>{escape(t['saludo'].format(nombre=nombre) if nombre else t['saludo_sin_nombre'])}</p>",
		f"<p>{escape(t['entrada'].format(empresa=(buyer.get('name') or '').rstrip(' .')))}</p>",  # «S.A.» ya trae su punto
		'<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" '
		'style="border-collapse:collapse;margin:16px 0;">', *(confirmation._fila(*f) for f in filas), "</table>",
		f"<p>{escape(t['duda'])}</p>",
		f'<p style="margin-top:28px;">{escape(t["firma"].format(hotel=hotel))}</p>'))
	return {"subject": t["asunto"].format(hotel=hotel, numero=numero), "message": correo.envolver(html, idioma),
	        "sender": confirmation.sender(prop), "reply_to": (prop.email or "").strip() or None, "idioma": idioma,
	        "llano": correo.texto(html, idioma),
	        "attachments": [{"fname": t["adjunto"].format(numero=numero), "fcontent": pdf(row, data)}]}


def _encola(name: str, mail: dict, to: str) -> None:
	"""Encola el correo y lo apunta en la factura, que ya está bloqueada: o las dos cosas, o ninguna."""
	from kamra_uy.notifications import confirmation

	cola = confirmation.encolar({**mail, "to": to}, None, ref=(DOCTYPE, name), attachments=mail["attachments"])
	if not cola:
		raise SinCola
	_apunta(name, mail_to=to, mail_sent_on=now_datetime(), mail_queue=cola.name, mail_failed=0)


def _apunta(name: str, **valores) -> None:
	frappe.db.set_value(DOCTYPE, name, valores, update_modified=False)


def _fila(name: str, bloquea: bool = False):
	return frappe.db.get_value(DOCTYPE, name, "*", as_dict=True, for_update=bloquea)


# --- solo, cada 5 minutos -------------------------------------------------------------------------------------------

def sweep() -> None:
	"""Las facturas a las que ya les toca, una por una."""
	for name in frappe.get_all(DOCTYPE, filters={
		"mail_to": ["is", "set"], "mail_sent_on": ["is", "not set"], "mail_failed": 0, "kind": "Original", "status": "Sent",
		"core_status": "issued", "issued_via": "provider"}, pluck="name", order_by="creation asc"):
		try:
			_manda(name)
		except Exception as e:
			try:
				_no_salio(name, e)
			except Exception as otro:  # una no para a las demás
				_registra(name, otro)
		connector.commit()
	_los_que_no_llegaron()
	connector.commit()


def _manda(name: str) -> None:
	row = _fila(name)
	if not row or not toca(row, _ahora()) or _acreditada(row):
		return
	mail = componer(row)
	connector.commit()  # lo que se lea tras el bloqueo es lo último
	frappe.db.savepoint(_SAVEPOINT)
	try:
		ahora = _fila(name, bloquea=True)
		if not ahora or ahora.mail_sent_on or ahora.mail_to != row.mail_to or not toca(ahora, _ahora()) or _acreditada(ahora):
			return
		_encola(name, mail, ahora.mail_to)
	except Exception:
		deshaz_hasta(_SAVEPOINT)
		raise


def _no_salio(name: str, e: Exception) -> None:
	"""El porqué, una vez cada 12 horas por factura (la pasada vuelve a los 5 minutos); a las `HORAS`, la campana."""
	if isinstance(e, frappe.QueryDeadlockError):
		return  # la base ya lo deshizo: la pasada siguiente
	clave = f"kamra_uy:factura_por_correo:{name}"
	if not frappe.cache.get_value(clave):
		frappe.cache.set_value(clave, 1, expires_in_sec=12 * 3600)
		_registra(name, e)
	row = _fila(name)
	if _ahora() - (_emitida(row) or _ahora()) < timedelta(hours=HORAS):
		return
	from kamra.notifications import record

	from kamra_uy.notifications import cola, texts

	_apunta(name, mail_failed=1)
	hotel = frappe.db.get_value("Property", row.property, "property_name") or row.property
	asunto = texts.FACTURA["empresa"]["asunto"].format(hotel=hotel, numero=f"{row.serie}-{row.number}")
	reserva = frappe.db.get_value("UY Cash Movement", row.movement, "reservation") if row.movement else None
	record(row.property, "front-desk", cola.BELL_HOTEL.format(asunto=asunto[:120], para=row.mail_to), doctype=DOCTYPE,
	       name=name, route=f"/reservations?open={reserva}" if reserva else None)


def _registra(name: str | None, e: Exception) -> None:
	# sin traza: ni el destinatario ni las variables locales (HR-21)
	frappe.log_error(title=LOG_TITLE, message=type(e).__name__, reference_doctype=DOCTYPE, reference_name=name)


def _los_que_no_llegaron() -> None:
	"""Los que la cola dejó de intentar (cola.py, que ya hizo sonar la campana): queda apuntado en la factura, porque la cola
	se vacía y entonces parecería enviada."""
	from kamra_uy.notifications import cola

	for row in frappe.get_all(DOCTYPE, filters={"mail_sent_on": [">", add_to_date(now_datetime(), days=-COLA_DIAS)],
	                                            "mail_failed": 0}, fields=["name", "mail_queue"]):
		en_cola = frappe.db.get_value("Email Queue", row.mail_queue, ["status", "retry"], as_dict=True)
		if en_cola and en_cola.status == "Error" and cint(en_cola.retry) == cola.RENDIDO:
			_apunta(row.name, mail_failed=1)


# --- desde «Ver factura» ------------------------------------------------------------------------------------------

def estado(row, acreditada: bool) -> dict | None:
	"""{"to", "state", "at"} de una factura, o None si no se puede enviar. `state`: «none» (no se pidió), «waiting»,
	«sending», «sent» (salió de nuestro servidor de correo) o «failed». Si se borraron los datos del huésped, sin `to`: si
	salió, con su fecha, y si no llegó a salir, «none»."""
	if not enviable(row):
		return None
	at = str(get_datetime(row.mail_sent_on).replace(microsecond=0)) if row.mail_sent_on else None
	if not at and (acreditada or not row.mail_to):
		como = "none"
	elif cint(row.mail_failed):
		como = "failed"
	else:
		como = _en_la_cola(row) if at else "waiting"
	if como == "failed" and not row.mail_to:
		como = "none"
	return {"to": row.mail_to or None, "state": como, "at": at}


def _en_la_cola(row) -> str:
	if get_datetime(row.mail_sent_on) < add_to_date(now_datetime(), days=-COLA_DIAS):
		return "sent"
	como = frappe.db.get_value("Email Queue", row.mail_queue, "status") if row.mail_queue else None
	return {None: "sent", "Sent": "sent", "Error": "failed", "Expired": "failed"}.get(como, "sending")


def _clave(name: str, to: str):
	return frappe.cache.make_key(f"kamra_uy:factura_por_correo:{name}:{to.lower()}")


def _frena(row, to: str) -> str | None:
	"""El correo anterior de `row`, que aún no salió, ya no sale: ni dos a la misma, ni uno a la dirección que se corrigió.
	El que salió, o está saliendo en este instante, no se puede parar: devuelve su dirección, si no es `to`, para decirlo.
	Con la fila de la cola bloqueada, como la toma Frappe al enviarla (frappe.email.queue.flush)."""
	from kamra_uy.notifications import cola

	como = frappe.db.get_value("Email Queue", row.mail_queue, "status", for_update=True) if row.mail_queue else None
	otra = row.mail_to if (row.mail_to or "").lower() != to.lower() else None
	if como in ("Not Sent", "Error"):
		frappe.db.set_value("Email Queue", row.mail_queue, {"status": "Error", "retry": cola.CALLADO})
		if otra:
			frappe.cache.delete(_clave(row.name, otra))  # volver a la de antes no es un doble clic
		return None
	if como == "Sending":  # si este intento falla, Frappe lo devuelve a la cola: que no lo repita
		frappe.db.set_value("Email Queue", row.mail_queue, "send_after", add_to_date(now_datetime(), years=10),
		                    update_modified=False)
	return otra if como in ("Sending", "Sent") else None


def reenvia(name: str, to: str) -> str | None:
	"""Manda ya la factura a `to` o, si todavía no le toca, solo cambia a quién irá. Devuelve la otra dirección a la que ya
	había salido, si la hay (`_frena`)."""
	connector.commit()  # lo que se lea tras el bloqueo es lo último
	row = _fila(name, bloquea=True)
	if not enviable(row):
		_no(NO_SE_ENVIA)
	if not row.mail_sent_on and not toca(row, _ahora()):
		_apunta(name, mail_to=to, mail_failed=0)
		connector.commit()
		return None
	connector.commit()  # suelta la fila: hacer el PDF pregunta a core
	clave = _clave(name, to)
	if not frappe.cache.set(clave, 1, ex=ANTIDOBLE, nx=True):
		return None  # el doble clic: ya salió una hace menos de un minuto
	try:
		mail = componer(row)
		connector.commit()
		frappe.db.savepoint(_SAVEPOINT)
		try:
			row = _fila(name, bloquea=True)
			if not enviable(row):  # la DGI la rechazó mientras tanto
				_no(NO_SE_ENVIA)
			antes = _frena(row, to)
			_encola(name, mail, to)
		except Exception:
			deshaz_hasta(_SAVEPOINT)
			raise
		connector.commit()
		return antes
	except Exception as e:
		frappe.cache.delete(clave)
		_registra(name, e)
		connector.commit()  # el error de abajo deshace la petición, y con ella su porqué
		_no(FALLO)


# --- borrar los datos de un huésped -------------------------------------------------------------------------------

def on_guest_erased(guest: str, reservations: list[str]) -> None:
	"""kamra.privacy.erase_guest: la dirección de las facturas de sus reservas. La que aún no salió, ya no sale."""
	movements = frappe.get_all("UY Cash Movement", {"reservation": ["in", reservations]}, pluck="name") if reservations else []
	if movements:
		frappe.db.set_value(DOCTYPE, {"movement": ["in", movements]}, "mail_to", None, update_modified=False)
