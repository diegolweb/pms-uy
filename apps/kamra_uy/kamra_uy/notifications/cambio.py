"""Las gestiones de la IA al titular de la reserva (HR-400; fase 3, kickoff §2.2 y §4.2; el fundador, 01-12, D-HR-102).

Kamra decide y aplica las gestiones que propone el asistente; kamra_uy le escribe al titular. Dos ganchos de Kamra,
que corren TRAS su commit (hooks.py):

- `kamra_on_change_link` {property, request, reservation, kind, url, channel, conversation, whatsapp}: el enlace de un
  solo uso para confirmar un cambio de fechas o una cancelación. Va al correo al que salió la confirmación de ESA
  reserva y a ningún otro: el que da `kamra.assistant_changes.holder_email` (el del huésped, solo si un correo de la
  reserva fue allí). Sin ese correo no sale nada, ni por WhatsApp, y suena la campana de recepción. Con C-1 = (b),
  además por WhatsApp a la conversación desde la que escribió el titular, solo si Kamra lo pide (`whatsapp`), solo
  para fechas (cancelar, solo por correo) y solo si ese número es EXACTAMENTE el teléfono del huésped de la reserva.
  El enlace lleva el idioma de la reserva (el segmento `/es/` que pone Kamra se cambia por el suyo).
- `kamra_on_change_applied` {property, request, reservation, kind}: el correo «Cambio aplicado» al mismo correo, con
  qué cambió, el importe y «si no fuiste tú, escríbenos».

El token del enlace nunca va al texto del correo (solo al botón), ni a un log, ni al Error Log: en el registro del
WhatsApp enviado (lo que leen recepción y la IA en la conversación) el enlace queda como «[enlace de un solo uso]».
HR-425: al titular de una reserva de plataforma el correo le sale en texto llano (le llega por la mensajería de la
plataforma), y ahí el botón es su rótulo con la URL: el enlace va una vez, a él y a nadie más.

Nunca rompen la gestión ni la reserva (ya están guardadas): cada envío va en su savepoint; si falla, se deshace solo
ese envío y su porqué va al Error Log de la reserva, sin datos personales ni traza. Si no salió nada, la campana.

Las escrituras (la cola de correo, el registro del WhatsApp, el Error Log, la campana) se confirman aquí con
`frappe.db.commit()`: tras el commit de Kamra no hay otro, y lo escrito se perdería. Encolar un trabajo, como hace el
conserje, dejaría el enlace en los argumentos del trabajo en Redis.

Los textos son `texts.CAMBIO` (borradores para la tanda del fundador; en producción no sale ninguno mientras las
gestiones sigan en «Off» en los ajustes del asistente).
"""

from __future__ import annotations

import json
import time
from html import escape

import frappe
from frappe.utils import flt
from kamra.lost_race import ATTEMPTS, LOST, no_way_back, several_goes, start, went_out

from kamra_uy.branding import correo, marca
from kamra_uy.notifications import confirmation, formato, texts
from kamra_uy.notifications.texts import CAMBIO, TEXTOS
from kamra_uy.savepoint import deshaz_hasta

LINK_KINDS = ("dates", "cancel")
LINK_LOG_TITLE = "kamra_uy: enlace para confirmar un cambio sin enviar por correo"
WHATSAPP_LOG_TITLE = "kamra_uy: enlace para confirmar un cambio sin enviar por WhatsApp"
APPLIED_LOG_TITLE = "kamra_uy: aviso de cambio aplicado sin enviar"
_SP_MAIL = "kamra_uy_change_link_mail"
_SP_WHATSAPP = "kamra_uy_change_link_whatsapp"
_SP_APPLIED = "kamra_uy_change_applied_mail"
_SP_HOOK = "kamra_uy_change_hook"  # todo lo de un gancho: un error imprevisto lo deshace entero
# lo que queda del enlace en el registro del WhatsApp enviado
OCULTO = "[enlace de un solo uso]"
# la campana de recepción (para el equipo, en español)
BELL_SIN_CORREO = ("El enlace para confirmar el cambio de {0} no salió: esa reserva no tiene el correo de su "
                   "confirmación. Atiéndelo desde recepción.")
BELL_NO_SALIO = "El enlace para confirmar el cambio de {0} no salió: mira el Error Log de la reserva."


# ---------------------------------------------------------------------------
# Los ganchos (tras el commit de Kamra)
# ---------------------------------------------------------------------------


def on_change_link(body: dict) -> None:
	"""kamra_on_change_link: el enlace al titular. Nunca lanza."""
	if not _guarded(_link, body, LINK_LOG_TITLE):
		_bell_no_salio(body)
	frappe.db.commit()


def on_change_applied(body: dict) -> None:
	"""kamra_on_change_applied: el correo «Cambio aplicado». Nunca lanza."""
	_guarded(_applied, body, APPLIED_LOG_TITLE)
	frappe.db.commit()


def _guarded(fn, body: dict, title: str) -> bool:
	"""`_once`; si la base deshizo la transacción entera (dos peticiones a la vez), otra vez, hasta ATTEMPTS: el cambio
	ya está guardado y de este envío no quedó nada. Un WhatsApp que ya salió no sale dos veces: la vuelta siguiente lo da
	por enviado y lo anota en la conversación (kamra.lost_race.once; HR-522). Quien esperó demasiado por otra petición
	tiene una vuelta más. Lo demás que la petición dejó para después de su commit sigue esperando su turno (HR-514)."""
	body, waited = dict(body or {}), False
	waiting = len(frappe.db.after_commit)
	with several_goes() as goes:
		try:
			for attempt in range(1, ATTEMPTS + 1):
				start(goes)
				try:
					return _once(fn, body, title)
				except LOST as e:
					rest = frappe.db.after_commit.cut(0)[:waiting]
					frappe.db.rollback()
					for later in rest:
						frappe.db.after_commit.add(later)
					too_long = isinstance(e, frappe.QueryTimeoutError)
					if attempt == ATTEMPTS or (too_long and waited):
						_log_failure(title, e, body)
						return False
					waited = waited or too_long
					time.sleep(0.05 * attempt)
		finally:
			if went_out(goes):
				no_way_back()  # la petición que lo pidió tampoco se repite


def _once(fn, body: dict, title: str) -> bool:
	"""Corre `fn(body)` en su savepoint. Si falla, se deshace TODO lo que hizo (también un correo ya encolado: así la
	campana «no salió» que toca después `on_change_link` dice la verdad) y va al Error Log solo con su tipo (un mensaje
	podría llevar el enlace o un correo), sin mensajes de pantalla para quien hizo la petición; False entonces."""
	log = list(getattr(frappe.local, "message_log", None) or [])
	frappe.db.savepoint(_SP_HOOK)
	try:
		fn(dict(body))
	except Exception as e:
		deshaz_hasta(_SP_HOOK)
		frappe.local.message_log = log
		_log_failure(title, e, body)
		return False
	frappe.db.release_savepoint(_SP_HOOK)
	return True


def _log_failure(title: str, error: Exception, body: dict) -> None:
	try:
		frappe.log_error(title=title, message=type(error).__name__, reference_doctype="Reservation",
		                 reference_name=str(body.get("reservation") or "")[:140] or None)
	except Exception:
		pass


def _bell_no_salio(body: dict) -> None:
	"""Algo imprevisto antes de enviar: recepción se entera por la campana."""
	from kamra import assistant_changes as changes

	try:
		changes._bell(body.get("property"), BELL_NO_SALIO.format(body.get("reservation") or ""),
		              str(body.get("request") or ""))
	except Exception:
		pass


def _link(body: dict) -> None:
	from kamra import assistant_changes as changes

	res = _reservation(body)
	kind = body.get("kind")
	if kind not in LINK_KINDS:
		raise ValueError("kind")
	request = str(body.get("request") or "")
	prop = _property(res)
	idioma = _idioma(res, prop)
	url = _url(body.get("url"), idioma)
	if not url:
		raise ValueError("url")
	to = changes.holder_email(res.name)
	if not to:
		changes._bell(res.property, BELL_SIN_CORREO.format(res.name), request)
		return
	payload = _json(frappe.db.get_value(changes.DT, request, "payload"))
	subject, html = render_link(_datos(res, prop, idioma) | _nuevas(kind, payload), kind, url, idioma)
	mail = _queue(res, prop, to, subject, html, idioma, _SP_MAIL, LINK_LOG_TITLE)
	sent = False
	if _whatsapp_allowed(body, res):
		sent = _whatsapp(res, str(body["conversation"]).strip(), url, idioma)
	if not mail and not sent:
		changes._bell(res.property, BELL_NO_SALIO.format(res.name), request)


def _applied(body: dict) -> None:
	from kamra import assistant_changes as changes

	res = _reservation(body)
	doc = frappe.get_doc(changes.DT, str(body.get("request") or ""))
	if doc.reservation != res.name or doc.state != "applied":
		raise ValueError("request")
	to = changes.holder_email(res.name)
	if not to:
		return  # sin el correo de la reserva no hay a quién: Kamra ya avisó a recepción con su campana
	prop = _property(res)
	idioma = _idioma(res, prop)
	subject, html = render_applied(_datos_aplicado(res, prop, idioma, doc), doc.kind, idioma)
	_queue(res, prop, to, subject, html, idioma, _SP_APPLIED, APPLIED_LOG_TITLE)


# ---------------------------------------------------------------------------
# A quién, por dónde y en qué idioma
# ---------------------------------------------------------------------------


def _reservation(body: dict):
	res = frappe.get_doc("Reservation", str(body.get("reservation") or ""))
	if res.property != body.get("property"):
		raise ValueError("property")
	return res


def _property(res):
	return frappe.db.get_value("Property", res.property, confirmation.PROPERTY_FIELDS, as_dict=True)


def _idioma(res, prop) -> str:
	"""El de la reserva (el de la página con que se reservó), o el de la propiedad, o español: como la confirmación."""
	return marca.idioma(res.get(confirmation.LANGUAGE_FIELD) or prop.booking_language)


def _url(url, idioma: str) -> str | None:
	"""El enlace de Kamra en el idioma del titular. Kamra lo arma siempre en es (kamra_change_page_url con {lang}); si es
	ese, se arma con el del titular; si no, va tal cual. None si no es un enlace con su token."""
	from kamra import assistant_changes as changes

	url = str(url or "")
	_cabeza, marca_, token = url.partition("#t=")
	if not marca_ or not token or not url.startswith(("https://", "http://")):
		return None
	if changes.page_url(token) == url:
		return changes.page_url(token, idioma) or url
	return url


def _whatsapp_allowed(body: dict, res) -> bool:
	"""C-1 = (b): solo si Kamra lo pide, solo para fechas, solo por WhatsApp y solo al número que es EXACTAMENTE el
	teléfono del huésped de la reserva (E.164, como lo compara Kamra al dar el nivel 1)."""
	if not body.get("whatsapp") or body.get("kind") != "dates" or body.get("channel") != "whatsapp":
		return False
	number = str(body.get("conversation") or "").strip()
	phone = str(frappe.db.get_value("Guest", res.guest, "phone") or "").strip() if res.get("guest") else ""
	return number.startswith("+") and number[1:].isdigit() and number == phone


def _queue(res, prop, to: str, subject: str, html: str, idioma: str, savepoint: str, title: str) -> bool:
	"""Encola un correo al titular, desde el correo de la propiedad y con las respuestas al mismo. False si no pudo: se
	deshace solo él y su porqué (el tipo, sin traza) va al Error Log de la reserva."""
	frappe.db.savepoint(savepoint)
	try:
		if not frappe.utils.validate_email_address(to):
			raise confirmation.CorreoNoValido
		cola = frappe.sendmail(recipients=[to], subject=subject, message=correo.envolver(html, idioma),
		                       sender=confirmation.sender(prop), reply_to=(prop.email or "").strip() or None,
		                       reference_doctype="Reservation", reference_name=res.name)
		# HR-425: el titular de una reserva de plataforma (le llega por la mensajería de la plataforma), en texto
		if texto := confirmation.texto_si_plataforma(res, html, idioma):
			correo.solo_texto(cola, texto)
	except Exception as e:
		deshaz_hasta(savepoint)
		frappe.log_error(title=title, message=type(e).__name__, reference_doctype="Reservation",
		                 reference_name=res.name)
		return False
	frappe.db.release_savepoint(savepoint)
	return True


def _whatsapp(res, number: str, url: str, idioma: str) -> bool:
	"""El enlace por WhatsApp a la conversación del titular. Kamra guarda lo enviado en el registro de la conversación:
	ahí el enlace queda oculto. False si no salió (su porqué, la frase de Kamra sin el mensaje, al Error Log)."""
	from kamra import whatsapp

	t = CAMBIO[idioma]["whatsapp_dates"]
	token = url.partition("#t=")[2]
	frappe.db.savepoint(_SP_WHATSAPP)
	try:
		out = whatsapp.send_text(res.property, number.lstrip("+"), t.format(referencia=res.name, enlace=url),
		                         guest=res.get("guest"), reservation=res.name)
		_hide(res.property, token, t.format(referencia=res.name, enlace=OCULTO))
	except Exception as e:
		deshaz_hasta(_SP_WHATSAPP)
		frappe.log_error(title=WHATSAPP_LOG_TITLE, message=type(e).__name__, reference_doctype="Reservation",
		                 reference_name=res.name)
		return False
	frappe.db.release_savepoint(_SP_WHATSAPP)
	if not out.get("sent"):
		frappe.log_error(title=WHATSAPP_LOG_TITLE, reference_doctype="Reservation", reference_name=res.name,
		                 message=str(out.get("detail") or out.get("reason") or "not sent")[:300])
		return False
	return True


def _hide(property: str, token: str, oculto: str) -> None:
	"""El registro del WhatsApp que lleva el enlace (enviado o fallido) se queda sin él."""
	if not token:
		return
	for name in frappe.get_all("WhatsApp Message", filters={"property": property, "direction": "Outbound",
	                                                        "content": ("like", f"%#t={token}%")}, pluck="name"):
		frappe.db.set_value("WhatsApp Message", name, "content", oculto, update_modified=False)


# ---------------------------------------------------------------------------
# Lo que dicen
# ---------------------------------------------------------------------------


def _json(valor) -> dict:
	try:
		out = json.loads(valor or "{}")
	except (TypeError, ValueError):
		return {}
	return out if isinstance(out, dict) else {}


def _datos(res, prop, idioma: str) -> dict:
	return {
		"hotel": prop.property_name or res.property,
		"nombre": (res.get("guest_name") or "").strip(),
		"referencia": res.name,
		"llegada": res.check_in_date,
		"salida": res.check_out_date,
		"moneda": (prop.currency or "").upper(),
		"telefono": (prop.phone or "").strip(),
		"correo": (prop.email or "").strip(),
	}


def _nuevas(kind: str, payload: dict) -> dict:
	if kind != "dates":
		return {}
	return {"nueva_llegada": payload.get("check_in"), "nueva_salida": payload.get("check_out")}


def _datos_aplicado(res, prop, idioma: str, doc) -> dict:
	"""Qué cambió y cuánto: lo de antes sale de la foto que Kamra guardó al aplicar; lo de ahora, de la reserva."""
	datos = _datos(res, prop, idioma)
	antes = _json(doc.snapshot)
	payload = _json(doc.payload)
	if doc.kind == "dates":
		datos.update(antes_llegada=antes.get("check_in"), antes_salida=antes.get("check_out"),
		             total=flt(res.amount_after_tax), pagado=flt(doc.amount_due), devuelto=flt(doc.refund_due))
	elif doc.kind == "cancel":
		datos.update(llegada=antes.get("check_in") or res.check_in_date,
		             salida=antes.get("check_out") or res.check_out_date)
		cargo = flt(res.get("cancellation_fee"))
		datos.update(cargo=cargo, devuelto=max(0.0, round(flt(res.get("advance_paid")) - cargo, 2)))
	elif doc.kind == "arrival":
		datos["hora"] = formato.hora(res.get("eta") or payload.get("eta"))
	else:
		datos["pedido"] = str(payload.get("text") or "").strip()
	return datos


def _tramo(desde, hasta, idioma: str) -> str:
	return f"{formato.fecha_corta(desde, idioma)} → {formato.fecha_corta(hasta, idioma)}"


def _tabla(filas: list[tuple[str, str]]) -> str:
	return ('<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" '
	        'style="border-collapse:collapse;margin:16px 0 24px 0;">'
	        + "".join(confirmation._fila(*f) for f in filas) + "</table>")


def _titulo(texto: str) -> str:
	return f'<h1 style="margin:0 0 16px 0;font-size:24px;line-height:32px;">{escape(texto)}</h1>'


def render_link(datos: dict, kind: str, url: str, idioma: str) -> tuple[str, str]:
	"""(asunto, cuerpo HTML) del correo con el enlace. El enlace va solo en el botón: nunca en el texto."""
	t, c = TEXTOS[idioma], CAMBIO[idioma]
	filas = [(t["referencia"], datos["referencia"])]
	if kind == "dates":
		filas += [(c["fechas_ahora"], _tramo(datos["llegada"], datos["salida"], idioma)),
		          (c["fechas_nuevas"], _tramo(datos["nueva_llegada"], datos["nueva_salida"], idioma))]
	else:
		filas += [(t["llegada"], formato.fecha_corta(datos["llegada"], idioma)),
		          (t["salida"], formato.fecha_corta(datos["salida"], idioma))]
	partes = [
		_titulo(c[f"titulo_enlace_{kind}"]),
		f"<p>{escape(t['saludo'].format(nombre=datos['nombre']))}</p>" if datos["nombre"] else "",
		f"<p>{escape(c[f'intro_enlace_{kind}'])}</p>",
		_tabla(filas),
		correo.boton(c["boton_enlace"], url),
		f"<p>{escape(c['vigencia'])}</p>",
		f"<p>{escape(c['no_lo_pediste'])}</p>",
	]
	return c[f"asunto_enlace_{kind}"].format(hotel=datos["hotel"]), "".join(p for p in partes if p)


def render_applied(datos: dict, kind: str, idioma: str) -> tuple[str, str]:
	"""(asunto, cuerpo HTML) del correo «Cambio aplicado»: qué cambió, el importe y «si no fuiste tú, escríbenos»."""
	t, c, b = TEXTOS[idioma], CAMBIO[idioma], texts.BORRADORES[idioma]
	moneda = datos["moneda"]
	filas = [(t["referencia"], datos["referencia"])]
	devolucion = False
	if kind == "dates":
		filas += [(c["antes"], _tramo(datos["antes_llegada"], datos["antes_salida"], idioma)),
		          (c["ahora"], _tramo(datos["llegada"], datos["salida"], idioma)),
		          (c["total_nuevo"], formato.importe(datos["total"], moneda, idioma))]
		if datos["pagado"] > 0.005:
			filas.append((c["pagaste_diferencia"], formato.importe(datos["pagado"], moneda, idioma)))
		if datos["devuelto"] > 0.005:
			filas.append((c["te_devolvemos"], formato.importe(datos["devuelto"], moneda, idioma)))
			devolucion = True
	elif kind == "cancel":
		filas += [(t["llegada"], formato.fecha_corta(datos["llegada"], idioma)),
		          (t["salida"], formato.fecha_corta(datos["salida"], idioma)),
		          (b["cargo_cancelacion"], formato.importe(datos["cargo"], moneda, idioma)
		           if datos["cargo"] > 0.005 else c["sin_cargo"])]
		if datos["devuelto"] > 0.005:
			filas.append((c["te_devolvemos"], formato.importe(datos["devuelto"], moneda, idioma)))
			devolucion = True
	elif kind == "arrival":
		filas.append((c["hora_llegada"], datos["hora"]))
	else:
		filas.append((c["tu_pedido"], datos["pedido"]))
	partes = [
		_titulo(c["titulo_aplicado"]),
		f"<p>{escape(t['saludo'].format(nombre=datos['nombre']))}</p>" if datos["nombre"] else "",
		f"<p>{escape(c[f'intro_aplicado_{kind}'])}</p>",
		_tabla(filas),
		f"<p>{escape(c['devolucion_medio'])}</p>" if devolucion else "",
		f'<p style="margin-top:24px;"><strong>{escape(c["no_fuiste_tu"])}</strong></p>',
	]
	contacto = [escape(datos["telefono"])] if datos["telefono"] else []
	if datos["correo"]:
		contacto.append(correo.enlace(datos["correo"], f"mailto:{datos['correo']}"))
	if contacto:
		partes.append(f'<p style="margin:0;">{" · ".join(contacto)}</p>')
	despedida = b["despedida_cancelada"] if kind == "cancel" else t["despedida"]
	partes.append(f'<p style="margin-top:24px;">{escape(despedida.format(hotel=datos["hotel"]))}</p>')
	return c["asunto_aplicado"].format(hotel=datos["hotel"]), "".join(p for p in partes if p)
