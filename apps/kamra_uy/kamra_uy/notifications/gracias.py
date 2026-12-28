"""El agradecimiento después de la salida (85B; el fundador, 28-12): una hora después del check-out, UN mensaje por estadía.

A quién y por dónde lo decide la RESERVA, nunca el dominio de su correo (`canal_de`):
- Directas (la web, a mano, teléfono, WhatsApp): un correo con la reseña de Google, el correo de sugerencias y, aparte y
  sin condición, el cupón.
- Booking.com, Expedia y Airbnb: por el chat de su plataforma (kamra.guest_contact.start_ota), pidiendo la reseña allí. Nunca
  llevan cupón, web, correo ni teléfono del hotel: sus normas lo prohíben, y no hay ajuste que lo cambie.
- Despegar y cualquier otra: nada. El contrato de Despegar lo prohíbe: `VIAS` manda sobre lo que diga su fila.

`sweep`, cada 5 minutos (hooks.py), mira las salidas de hace entre `ESPERA_MIN` minutos y `VENTANA_H` horas, y solo las de
después de encenderlo (`enabled_since`). Nace APAGADO («UY Thanks Settings», una por propiedad; la tarjeta está en «Ingresos →
Vales»). La reseña se pide a todos por igual: ningún filtro por saldo, quejas ni notas (lo prohíben Google y Booking.com).

Una sola vez por estadía: `uy_thanks_mail_on` se marca al encolar, en la misma transacción; el chat no se puede deshacer, así
que se marca y se confirma ANTES de llamar y, si falla, no se repite. Deshacer la salida no borra la marca. Tampoco se repite
al mismo huésped (el mismo perfil o el mismo correo) por otra habitación de su grupo ni por otra estadía que salió en los
`REPETIR_D` días de antes; si le queda una habitación en curso, o entra ese día en otra, se espera a la última. Cada paso
bloquea antes la fila de los ajustes: dos pasadas a la vez no mandan dos.

Con un mensaje del huésped sin contestar en el chat, se espera a que recepción lo conteste (el agradecimiento lo daría por
contestado). Tras mandarlo, la IA queda en pausa `IA_PAUSA_D` días en esa conversación: lo que conteste el huésped entra en
la bandeja como cualquier mensaje y no recibe un segundo agradecimiento automático.

Es un mensaje de su reserva, no un boletín: no lleva baja (el fundador, 28-12). Los textos: texts.GRACIAS y
texts.GRACIAS_CHAT.
"""

from __future__ import annotations

import re
from datetime import timedelta
from html import escape
from urllib.parse import quote, urlsplit

import frappe
from frappe import _
from frappe.utils import cint, flt, get_datetime, getdate, now_datetime, validate_email_address
from kamra import guest_email as correo_de_la_reserva
from kamra.authz import assert_property_access, require_roles
from kamra.channel_manager import canonical_channel

from kamra_uy.branding import correo
from kamra_uy.notifications import cambio, confirmation, texts

MODULE = confirmation.MODULE
AJUSTES = "UY Thanks Settings"
SENT_FIELD = "uy_thanks_mail_on"
SENT_TO_FIELD = "uy_thanks_mail_hash"
HOW_FIELD = "uy_thanks_mail_how"
LOG_TITLE = "kamra_uy: agradecimiento sin enviar"
PREFIX = "kamra-uy-gracias."  # el Message-Id: notifications/cola.py lo reconoce y no le suena la campana a nadie
_SAVEPOINT = "kamra_uy_gracias"

ESPERA_MIN = 60
VENTANA_H = 48
REPETIR_D = 3
IA_PAUSA_D = 7

DIRECTAS, BOOKING, EXPEDIA, AIRBNB, DESPEGAR = "Directas", "Booking.com", "Expedia", "Airbnb", "Despegar"
CORREO, CHAT, NO = "Correo", "Chat", "No enviar"
VIAS = {DIRECTAS: (CORREO, NO), BOOKING: (CHAT, NO), EXPEDIA: (CHAT, NO), AIRBNB: (CHAT, NO), DESPEGAR: (NO,)}
ENLACES = {BOOKING: "https://secure.booking.com/mytrips.html", EXPEDIA: "https://www.expedia.com/trips",
           AIRBNB: "https://www.airbnb.com/users/reviews"}
# el chat de una plataforma solo puede llevar un enlace suyo: sus normas prohíben la web del hotel y la reseña de Google
DOMINIOS = {BOOKING: ("booking.com",), EXPEDIA: ("expedia.com", "expedia.com.br", "hotels.com"),
            AIRBNB: ("airbnb.com", "airbnb.com.br", "airbnb.com.uy")}
CUPON = "GRACIAS10"
IDIOMAS = ("es", "pt", "en")
# un correo de una plataforma en la ficha no es del huésped, aunque la reserva sea directa (además de los de relevo de Kamra)
DOMINIOS_AJENOS = ("booking.com", "airbnb.com", "expedia.com", "expediagroup.com", "expediapartnercentral.com", "hotels.com",
                   "despegar.com", "decolar.com")
# cómo quedó (HOW_FIELD): además de «correo», «correo+cupon» y «chat»
FALLO_CHAT = "chat-fallo"
REPETIDA = "repetida:"
_BORRADO = re.compile(r"Guest [0-9A-F]{6}")  # el nombre que deja kamra.privacy.erase_guest

FIELDS = {
	"Reservation": [
		{"fieldname": SENT_FIELD, "label": "Agradecimiento enviado", "fieldtype": "Datetime", "read_only": 1, "no_copy": 1,
		 "print_hide": 1, "insert_after": "uy_hotel_cancellation_mail_on", "module": MODULE,
		 "description": "Cuándo salió el agradecimiento tras la salida: una sola vez por estadía."},
		{"fieldname": SENT_TO_FIELD, "label": "Agradecimiento: huella de a quién", "fieldtype": "Data", "read_only": 1,
		 "no_copy": 1, "print_hide": 1, "hidden": 1, "insert_after": SENT_FIELD, "module": MODULE},
		{"fieldname": HOW_FIELD, "label": "Agradecimiento: cómo", "fieldtype": "Data", "read_only": 1, "no_copy": 1,
		 "print_hide": 1, "insert_after": SENT_TO_FIELD, "module": MODULE},
	],
}


def ensure_fields() -> None:
	"""Los campos de Reservation (after_install, after_migrate). Idempotente."""
	from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

	create_custom_fields(FIELDS, update=True)


# ---------------------------------------------------------------------------
# De qué canal es, por dónde va y a quién
# ---------------------------------------------------------------------------


def canal_de(res) -> str | None:
	"""La fila de los ajustes que le toca a `res`; None: una plataforma que no está en ellos (no se manda). La reserva que
	recepción cargó a mano a nombre de una plataforma (Travel Agent de tipo OTA) es de esa plataforma."""
	nombre = res.get("channel")
	agencia = frappe.db.get_value("Travel Agent", res.get("travel_agent"), ["agent_name", "agent_type"],
	                              as_dict=True) if res.get("travel_agent") else None
	de_agencia = bool(agencia) and (agencia.agent_type == "OTA" or canonical_channel(agencia.agent_name) in VIAS)
	if not confirmation.de_plataforma(res) and not de_agencia:
		return DIRECTAS
	canal = canonical_channel(nombre or (agencia.agent_name if de_agencia else None)) or ""
	if canal.lower().startswith(("hotels.com", "hoteles.com")):
		canal = EXPEDIA
	return canal if canal in VIAS and canal != DIRECTAS else None


def _filas(ajustes) -> dict[str, dict]:
	"""{canal: {"via", "review_url"}}: lo guardado y, en lo que falte, lo de fábrica. Una vía que el canal no admite es
	«No enviar», aunque esté escrita en la tabla."""
	guardadas = {f.channel: f for f in (ajustes.get("channels") or [])} if ajustes else {}
	salida = {}
	for canal, vias in VIAS.items():
		f = guardadas.get(canal)
		via = f.via if f else vias[0]
		salida[canal] = {"via": via if via in vias else NO,
		                 "review_url": (f.review_url or "").strip() if f else ENLACES.get(canal, "")}
	return salida


def _correo_de(res, prop, sugerencias: str) -> str:
	"""El correo del huésped de una directa; "" si no hay uno suyo (el de una plataforma o el del propio hotel no lo es)."""
	to = correo_de_la_reserva.of_booking(res).strip()
	dominio = to.lower().rpartition("@")[2]
	ajeno = any(dominio == d or dominio.endswith(f".{d}") or dominio.startswith(f"{d}.") for d in DOMINIOS_AJENOS)
	if not to or ajeno or to.lower() in {(prop.email or "").strip().lower(), (sugerencias or "").strip().lower()}:
		return ""
	return to


def _ref(fila) -> str:
	"""La reserva de la plataforma: Kamra numera sus habitaciones («B-1», «B-2»: channels/channex.py)."""
	return re.sub(r"-\d+$", "", fila.get("ota_ref") or "")


def _hermana_avisada(res, huella: str) -> str | None:
	"""La reserva por la que este huésped ya recibió el suyo: del mismo grupo o de la misma reserva de plataforma, o que
	salió en los días de antes."""
	desde = get_datetime(res.actual_check_out) - timedelta(days=REPETIR_D)
	filas = frappe.get_all("Reservation", filters={"property": res.property, "name": ["!=", res.name],
	                                               SENT_FIELD: ["is", "set"]},
	                       or_filters=[[SENT_TO_FIELD, "=", huella], *([["guest", "=", res.guest]] if res.get("guest") else [])],
	                       fields=["name", "group_booking", "ota_ref", SENT_FIELD], order_by=f"{SENT_FIELD} desc")
	for f in filas:
		mismo = (res.get("group_booking") and res.group_booking == f.group_booking) or (_ref(res) and _ref(res) == _ref(f))
		if mismo or get_datetime(f.get(SENT_FIELD)) >= desde:
			return f.name
	return None


def _sigue_alojado(res, to: str) -> str | None:
	"""Otra reserva del mismo huésped (su perfil, su correo o su reserva de plataforma) en curso, o que entra el día de esta salida."""
	salio = getdate(res.actual_check_out)
	campos = ["name", "guest", "source", "channel", "ota_ref", "status"]
	if frappe.get_meta("Reservation").has_field(correo_de_la_reserva.GUEST_EMAIL_FIELD):
		campos.append(correo_de_la_reserva.GUEST_EMAIL_FIELD)
	base = {"property": res.property, "name": ["!=", res.name]}
	otras = frappe.get_all("Reservation", filters={**base, "status": "Checked In"}, fields=campos)
	otras += frappe.get_all("Reservation", filters={**base, "status": "Confirmed", "check_in_date": salio}, fields=campos)
	for o in otras:
		if (res.get("guest") and o.guest == res.guest) or (_ref(res) and _ref(o) == _ref(res)) or (
				to and correo_de_la_reserva.of_booking(o).strip().lower() == to.lower()):
			return o.name
	return None


def _espera_respuesta(res) -> bool:
	"""El huésped espera respuesta en el chat de su plataforma (lo que ya sabe la bandeja, sin llamar a Channex)."""
	from kamra import channel_messages as cmsg

	hilos = frappe.get_all(cmsg.DT, filters={"property": res.property, "reservation": res.name}, fields=[
		"name", "no_reply_needed", "answered_guest_at", "last_sender", "notified_guest_at"])
	return any(cmsg._unanswered(h) for h in hilos)


def _decide(res, ajustes, booking_id: str | None = None) -> dict:
	"""Qué se hace con una salida sin marca: {"hace": «Correo» o «Chat», "to", "huella"}, o {"hace": None, "motivo", "ref"}.
	`booking_id`: la reserva en Channex, si ya se buscó."""
	canal = canal_de(res)
	fila = _filas(ajustes).get(canal) if canal else None
	if not fila or fila["via"] == NO:
		return {"hace": None, "motivo": "no_enviar"}
	via, to = fila["via"], ""
	if via == CORREO:
		prop = confirmation._property(res)
		to = _correo_de(res, prop, ajustes.get("suggestions_email"))
		if not to:
			return {"hace": None, "motivo": "sin_correo"}
		if not validate_email_address(to):
			return {"hace": None, "motivo": "correo_no_valido"}
		huella = confirmation.huella(to)
	else:
		if _BORRADO.fullmatch(res.get("guest_name") or ""):
			return {"hace": None, "motivo": "sin_chat"}
		huella = confirmation.huella(f"chat:{booking_id or res.get('ota_ref') or res.name}")
	if ref := _hermana_avisada(res, huella):
		return {"hace": None, "motivo": "repetida", "ref": ref}
	if ref := _sigue_alojado(res, to):
		return {"hace": None, "motivo": "alojado", "ref": ref}
	if via == CHAT and _espera_respuesta(res):
		return {"hace": None, "motivo": "sin_contestar"}
	return {"hace": via, "to": to, "huella": huella, "canal": canal, "review_url": fila["review_url"]}


# ---------------------------------------------------------------------------
# El barrido
# ---------------------------------------------------------------------------


def sweep() -> None:
	"""Cada 5 minutos: el agradecimiento de las salidas a las que ya les toca, en las propiedades que lo tienen encendido."""
	for propiedad in frappe.get_all(AJUSTES, filters={"enabled": 1}, pluck="name"):
		ajustes = frappe.get_doc(AJUSTES, propiedad)
		for name in _candidatas(propiedad, ajustes.enabled_since):
			try:
				_una(propiedad, name)
			except Exception as e:
				frappe.db.rollback()
				_apunta(name, e)
			frappe.db.commit()  # nosemgrep: frappe-manual-commit -- una por una: lo que sale por la red no se deshace


def _candidatas(propiedad: str, desde) -> list[str]:
	if not desde:
		return []
	ahora = now_datetime()
	return frappe.get_all("Reservation", filters=[
		["property", "=", propiedad], ["status", "=", "Checked Out"], [SENT_FIELD, "is", "not set"],
		[HOW_FIELD, "is", "not set"], ["actual_check_out", ">", max(get_datetime(desde), ahora - timedelta(hours=VENTANA_H))],
		["actual_check_out", "<=", ahora - timedelta(minutes=ESPERA_MIN)]], pluck="name", order_by="actual_check_out asc")


def _apunta(name: str, e: Exception) -> None:
	"""El porqué (solo el tipo: HR-21), una vez cada 12 horas por reserva: el barrido vuelve a los 5 minutos."""
	clave = f"kamra_uy:gracias:{name}"
	if frappe.cache.get_value(clave):
		return
	frappe.cache.set_value(clave, 1, expires_in_sec=12 * 3600)
	frappe.log_error(title=LOG_TITLE, message=type(e).__name__, reference_doctype="Reservation", reference_name=name)


def _una(propiedad: str, name: str) -> str | None:
	"""Manda el de `name` si sigue tocando. Devuelve cómo quedó (HOW_FIELD), o None si nada."""
	booking_id = None
	res = frappe.get_doc("Reservation", name)
	canal = canal_de(res)
	if canal in (BOOKING, EXPEDIA, AIRBNB):
		chat = _chat(res)  # puede preguntar a Channex: antes de bloquear nada
		if not chat["available"]:
			return None
		booking_id = chat["_booking"]
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- lo que se lea tras el bloqueo es lo último
	# desde aquí, de una en una: quien llegue detrás espera a que esta quede marcada
	if not frappe.db.get_value(AJUSTES, propiedad, "enabled", for_update=True):
		return None
	frappe.db.get_value("Reservation", name, "name", for_update=True)
	if name not in _candidatas(propiedad, frappe.db.get_value(AJUSTES, propiedad, "enabled_since")):
		return None  # se deshizo la salida, o ya se le mandó
	res = frappe.get_doc("Reservation", name)
	ajustes = frappe.get_doc(AJUSTES, propiedad)
	d = _decide(res, ajustes, booking_id)
	if d.get("motivo") == "repetida":
		return _marca(name, None, None, REPETIDA + d["ref"])
	if d["hace"] == CORREO:
		mail = compose(res, ajustes, d)
		confirmation.encolar(mail, res)
		return _marca(name, now_datetime(), d["huella"], "correo+cupon" if mail["cupon"] else "correo")
	if d["hace"] == CHAT:
		texto = compose_chat(res, d)
		_marca(name, now_datetime(), d["huella"], "chat")
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- marcado antes de salir: un fallo no lo repite
		return _por_chat(res, texto)
	return None


def _marca(name: str, cuando, huella: str | None, como: str) -> str:
	frappe.db.set_value("Reservation", name, {SENT_FIELD: cuando, SENT_TO_FIELD: huella, HOW_FIELD: como},
	                    update_modified=False)
	return como


def _chat(res) -> dict:
	"""El canal de la plataforma de `res` (guest_contact._ota): si se puede escribir y con qué reserva de Channex."""
	from kamra import guest_contact

	return guest_contact._ota(guest_contact._context(res.property, res.name))


def _por_chat(res, texto: str) -> str:
	from kamra import guest_contact

	try:
		hilo = guest_contact.start_ota(res.property, res.name, texto).get("thread")
	except Exception as e:
		frappe.db.rollback()
		_apunta(res.name, e)
		frappe.db.set_value("Reservation", res.name, HOW_FIELD, FALLO_CHAT, update_modified=False)
		return FALLO_CHAT
	if hilo:
		_ia_en_pausa(res.property, hilo)
	return "chat"


def _ia_en_pausa(propiedad: str, hilo: str) -> None:
	"""start_ota ya la aparta 24 horas; el huésped contesta cuando quiere. Lo que recepción puso a mano no se toca."""
	from kamra import assistant_conversations as ac

	fila = ac.row_name(propiedad, "ota", hilo)
	row = frappe.db.get_value(ac.DT, fila, ["state", "state_until"], as_dict=True)
	hasta = now_datetime() + timedelta(days=IA_PAUSA_D)
	if row and row.state == "paused" and row.state_until and get_datetime(row.state_until) < hasta:
		frappe.db.set_value(ac.DT, fila, "state_until", hasta)


# ---------------------------------------------------------------------------
# Lo que dice
# ---------------------------------------------------------------------------


def _nombre(res) -> str:
	g = frappe.db.get_value("Guest", res.guest, ["first_name", "full_name"], as_dict=True) if res.get("guest") else None
	entero = (res.get("guest_name") or (g.full_name if g else "") or "").strip()
	return ((g.first_name if g else "") or entero.split(" ")[0]).strip()


def _enlace_google(url: str, idioma: str) -> str:
	"""El de escribir la reseña admite el idioma (`hl`); cualquier otro, tal cual."""
	partes = urlsplit(url)
	if partes.hostname != "search.google.com" or "hl=" in partes.query:
		return url
	return f"{url}{'&' if partes.query else '?'}hl={idioma}"


def cupon(propiedad: str, codigo: str | None, idioma: str) -> dict | None:
	"""{"codigo", "descuento", "url"} si el vale existe, es de porcentaje y hoy se puede usar; si no, None: el correo va sin él."""
	from kamra import pricing

	from kamra_uy.booking import enlace as reservas
	from kamra_uy.pure import enlace

	codigo = (codigo or "").strip().upper()
	v = frappe.db.get_value("Discount Voucher", {"property": propiedad, "voucher_code": codigo}, "*",
	                        as_dict=True) if codigo else None
	if not v or v.discount_type != "Percent" or not 0 < flt(v.value) <= 100 or pricing.voucher_refusal(v):
		return None
	pagina = (enlace.paginas(reservas._origenes()) or {}).get(idioma)
	numero = f"{flt(v.value):g}".replace(".", "." if idioma == "en" else ",")
	return {"codigo": v.voucher_code, "descuento": texts.GRACIAS[idioma]["porcentaje"].format(n=numero),
	        "url": f"{pagina}?cupon={quote(v.voucher_code)}" if pagina else None}


def _datos(prop, propiedad: str, nombre: str) -> dict:
	return {"hotel": prop.property_name or propiedad, "ciudad": (prop.city or "").strip(), "nombre": nombre}


def compose(res, ajustes, d: dict) -> dict:
	"""El correo de una directa, como lo quiere confirmation.encolar, y si lleva cupón."""
	prop = confirmation._property(res)
	mail = _correo(prop, ajustes, _nombre(res), cambio._idioma(res, prop))
	registro = f"{PREFIX}{res.name}.{frappe.generate_hash(length=10)}@{frappe.local.site}"
	return {**mail, "to": d["to"], "message_id": registro}


def _correo(prop, ajustes, nombre: str, idioma: str) -> dict:
	propiedad = ajustes.property
	sugerencias = (ajustes.get("suggestions_email") or prop.email or "").strip()
	vale = cupon(propiedad, ajustes.get("voucher_code"), idioma)
	google = (frappe.db.get_value("Property", propiedad, "google_reviews_url") or "").strip()
	asunto, html = render({**_datos(prop, propiedad, nombre), "sugerencias": sugerencias, "cupon": vale,
	                       "resena": _enlace_google(google, idioma) if _web(google) else None}, idioma)
	return {"subject": asunto, "message": correo.envolver(html, idioma), "sender": confirmation.sender(prop),
	        "reply_to": sugerencias or None, "idioma": idioma, "llano": correo.texto(html, idioma), "cupon": bool(vale)}


def render(datos: dict, idioma: str) -> tuple[str, str]:
	"""(asunto, cuerpo HTML) del correo de una directa. Todo lo que viene de fuera va escapado."""
	t = texts.GRACIAS[idioma]
	en_ciudad = t["en_ciudad"].format(ciudad=datos["ciudad"]) if datos["ciudad"] else ""
	saludo = t["saludo"].format(nombre=datos["nombre"]) if datos["nombre"] else t["saludo_sin_nombre"]
	titulo = '<h2 style="margin:28px 0 4px 0;font-size:18px;line-height:24px;">{}</h2>'
	partes = [
		f"<p>{escape(saludo)}</p>",
		f"<p>{escape(t['gracias'].format(hotel=datos['hotel'], en_ciudad=en_ciudad))}</p>",
		titulo.format(escape(t["resena_titulo"])),
	]
	if datos["resena"]:
		partes += [f'<p style="margin:0;">{escape(t["resena"])}</p>', correo.boton(t["resena_boton"], datos["resena"])]
	else:
		partes.append(f'<p style="margin:0 0 16px 0;">{escape(t["resena"])} {escape(t["resena_sin_enlace"])}</p>')
	if datos["sugerencias"]:
		enlace = correo.enlace(datos["sugerencias"], f"mailto:{datos['sugerencias']}")
		partes.append(f"<p>{escape(t['sugerencias']).replace('{correo}', enlace)}</p>")
	if vale := datos["cupon"]:
		codigo = f"<strong>{escape(vale['codigo'])}</strong>"
		frase = escape(t["cupon"].format(descuento=vale["descuento"], codigo="{codigo}")).replace("{codigo}", codigo)
		partes += [
			titulo.format(escape(t["cupon_titulo"].format(descuento=vale["descuento"]))),
			f'<p style="margin:0;">{frase}</p>',
			correo.boton(t["cupon_boton"], vale["url"]) if vale["url"] else "",
		]
	partes += [
		f'<p style="margin-top:28px;">{escape(t["despedida"].format(en_ciudad=en_ciudad))}<br>'
		f"{escape(t['firma'].format(hotel=datos['hotel']))}</p>",
	]
	return t["asunto"].format(hotel=datos["hotel"]), "".join(partes)


def compose_chat(res, d: dict) -> str:
	prop = confirmation._property(res)
	return render_chat({**_datos(prop, res.property, _nombre(res)), "plataforma": d["canal"],
	                    "resena": d["review_url"]}, cambio._idioma(res, prop))


def render_chat(datos: dict, idioma: str) -> str:
	"""El mensaje por el chat de una plataforma, en texto: sin cupón, web, correo ni teléfono del hotel."""
	t = texts.GRACIAS_CHAT[idioma]
	en_ciudad = texts.GRACIAS[idioma]["en_ciudad"].format(ciudad=datos["ciudad"]) if datos["ciudad"] else ""
	saludo = t["saludo"].format(nombre=datos["nombre"]) if datos["nombre"] else t["saludo_sin_nombre"]
	plataforma, url = datos["plataforma"], datos["resena"]
	con_enlace = t["con_enlace_viajes" if plataforma == EXPEDIA else "con_enlace"]
	donde = con_enlace.format(enlace=url) if _web(url) else t["sin_enlace"].format(plataforma=plataforma)
	return "\n\n".join([
		t["gracias"].format(saludo=saludo, hotel=datos["hotel"], en_ciudad=en_ciudad),
		f"{t['pide'].format(plataforma=plataforma)} {donde}",
		*([t["notas"][plataforma]] if plataforma in t["notas"] else []),
		t["sugerencias"],
		t["despedida"].format(hotel=datos["hotel"]),
	])


# ---------------------------------------------------------------------------
# Los ajustes: la tarjeta de «Ingresos → Vales»
# ---------------------------------------------------------------------------


def _web(url: str | None) -> bool:
	return bool(re.fullmatch(r"https://[^\s<>\"']+", str(url or "").strip()))


def _suyo(canal: str, url: str) -> bool:
	host = urlsplit(url.strip()).hostname or ""
	return canal not in DOMINIOS or any(host == d or host.endswith(f".{d}") for d in DOMINIOS[canal])


def valida_ajustes(doc) -> None:
	"""validate de «UY Thanks Settings»: cada canal con una vía que admite, y desde cuándo está encendido (las salidas de
	antes no lo reciben nunca)."""
	for f in doc.get("channels") or []:
		if f.channel not in VIAS:
			frappe.throw(_("Unknown channel: {0}").format(f.channel))
		if f.via not in VIAS[f.channel]:
			frappe.throw(_("{0} does not allow sending it that way.").format(f.channel))
		if (f.review_url or "").strip() and not _web(f.review_url):
			frappe.throw(_("The review link must start with https://"))
		if (f.review_url or "").strip() and not _suyo(f.channel, f.review_url):
			frappe.throw(_("The review link for {0} must be a page of its own site.").format(f.channel))
	if (doc.suggestions_email or "").strip() and not validate_email_address(doc.suggestions_email):
		frappe.throw(_("Enter a valid email address."))
	doc.voucher_code = (doc.voucher_code or "").strip().upper()
	antes = doc.get_doc_before_save()
	if doc.enabled and (not antes or not antes.enabled or not doc.enabled_since):
		doc.enabled_since = now_datetime()


def _ajustes(propiedad: str):
	"""Los guardados o, sin guardar todavía, los de fábrica (apagado). Las sugerencias, a admin@ en el dominio del hotel."""
	if frappe.db.exists(AJUSTES, propiedad):
		return frappe.get_doc(AJUSTES, propiedad)
	dominio = (frappe.db.get_value("Property", propiedad, "email") or "").strip().rpartition("@")[2]
	return frappe.get_doc({"doctype": AJUSTES, "property": propiedad, "enabled": 0, "voucher_code": CUPON,
	                       "suggestions_email": f"admin@{dominio}" if dominio else ""})


@frappe.whitelist(methods=["POST"])
@require_roles("Hotel Admin")
def ajustes(property: str) -> dict:
	"""Lo que enseña la tarjeta: los ajustes, las vías que admite cada canal, los vales que valen y los avisos."""
	assert_property_access(property)
	doc = _ajustes(property)
	filas = _filas(doc)
	filas[DIRECTAS]["review_url"] = (frappe.db.get_value("Property", property, "google_reviews_url") or "").strip()
	vales = frappe.get_all("Discount Voucher", filters={"property": property, "discount_type": "Percent", "disabled": 0},
	                       pluck="voucher_code", order_by="voucher_code asc")
	vale = cupon(property, doc.voucher_code, "es")
	limites = frappe.db.get_value("Discount Voucher", {"property": property, "voucher_code": doc.voucher_code},
	                              ["min_nights", "valid_to", "max_uses"], as_dict=True) if vale else None
	return {
		"enabled": cint(doc.enabled), "enabled_since": str(doc.enabled_since) if doc.enabled_since else None,
		"voucher_code": doc.voucher_code or "", "vouchers": vales, "voucher_ok": bool(vale),
		"voucher_limits": bool(limites and (cint(limites.min_nights) > 1 or limites.valid_to or cint(limites.max_uses))),
		"suggestions_email": doc.suggestions_email or "",
		"channels": [{"channel": c, "vias": list(VIAS[c]), **f} for c, f in filas.items()],
	}


@frappe.whitelist(methods=["POST"])
@require_roles("Hotel Admin")
def guarda_ajustes(property: str, enabled: int, voucher_code: str, suggestions_email: str, channels) -> dict:
	"""Guarda la tarjeta. El enlace de las directas es el de la propiedad (`Property.google_reviews_url`), sin copia."""
	assert_property_access(property)
	filas = frappe.parse_json(channels) or []
	doc = _ajustes(property)
	doc.update({"enabled": cint(enabled), "voucher_code": voucher_code, "suggestions_email": (suggestions_email or "").strip()})
	doc.set("channels", [])
	google = None
	for f in filas:
		url = str(f.get("review_url") or "").strip()
		if f.get("channel") == DIRECTAS:
			google = url
			url = ""
		doc.append("channels", {"channel": f.get("channel"), "via": f.get("via"), "review_url": url})
	if google and not _web(google):
		frappe.throw(_("The review link must start with https://"))
	doc.save(ignore_permissions=True)
	if google is not None and google != (frappe.db.get_value("Property", property, "google_reviews_url") or ""):
		frappe.db.set_value("Property", property, "google_reviews_url", google)
	return ajustes(property)


@frappe.whitelist(methods=["POST"])
@require_roles("Hotel Admin")
def prueba(property: str, channel: str, language: str, email: str) -> dict:
	"""«Mandarme una prueba»: el texto de ese canal, con un huésped de ejemplo, a la dirección escrita. Va también apagado, no
	toca ninguna reserva, y el del chat llega por correo con el mismo texto."""
	assert_property_access(property)
	email = (email or "").strip()
	if not validate_email_address(email):
		frappe.throw(_("Enter a valid email address."))
	if channel not in VIAS or VIAS[channel] == (NO,) or language not in IDIOMAS:
		frappe.throw(_("Unknown channel: {0}").format(channel))
	doc = _ajustes(property)
	prop = frappe.db.get_value("Property", property, confirmation.PROPERTY_FIELDS, as_dict=True)
	if channel == DIRECTAS:
		mail = _correo(prop, doc, "Lucía", language)
	else:
		texto = render_chat({**_datos(prop, property, "Lucía"), "plataforma": channel,
		                     "resena": _filas(doc)[channel]["review_url"]}, language)
		mail = {"subject": channel, "message": "", "sender": confirmation.sender(prop), "reply_to": None, "texto": texto}
	try:
		cola = frappe.sendmail(recipients=[email], subject=f"[Prueba] {mail['subject']}", message=mail["message"] or "-",
		                       sender=mail["sender"], reply_to=mail["reply_to"])
		if mail.get("texto"):
			correo.solo_texto(cola, mail["texto"])
		else:
			correo.con_texto(cola, mail["llano"])
	except Exception as e:
		frappe.log_error(title=LOG_TITLE, message=type(e).__name__)  # sin traza: ni el destinatario ni el texto
		frappe.throw(_("The email could not be sent: try again in a moment."))
	return {"sent_to": email}


# ---------------------------------------------------------------------------
# Lo que se ve en la reserva
# ---------------------------------------------------------------------------


@frappe.whitelist(methods=["POST"])
def estado(reservation: str) -> dict | None:
	"""La línea de la reserva con la salida hecha: {"state": "sent" | "due" | "waiting" | "no", …}; None si no hay nada que
	decir (apagado, o una salida de antes de encenderlo)."""
	frappe.has_permission("Reservation", "read", reservation, throw=True)
	res = frappe.get_doc("Reservation", reservation)
	assert_property_access(res.property)
	como = res.get(HOW_FIELD) or ""
	if como.startswith(REPETIDA):
		return {"state": "no", "reason": "repetida", "ref": como.removeprefix(REPETIDA)}
	if como == FALLO_CHAT:
		return {"state": "no", "reason": "fallo_chat"}
	if res.get(SENT_FIELD):
		if como != "chat" and _correo_caido(res.name):
			return {"state": "no", "reason": "fallo_correo"}
		return {"state": "sent", "at": str(res.get(SENT_FIELD)), "via": "chat" if como == "chat" else "correo",
		        "voucher": como == "correo+cupon"}
	if res.status != "Checked Out" or not res.actual_check_out or not frappe.db.exists(AJUSTES, res.property):
		return None
	doc = frappe.get_doc(AJUSTES, res.property)
	salio, ahora = get_datetime(res.actual_check_out), now_datetime()
	if not doc.enabled or not doc.enabled_since or salio <= get_datetime(doc.enabled_since):
		return None
	d = _decide(res, doc)
	vencida = salio <= ahora - timedelta(hours=VENTANA_H)
	if not d["hace"]:
		espera = d["motivo"] in ("alojado", "sin_contestar") and not vencida
		return {"state": "waiting" if espera else "no", "reason": d["motivo"], "ref": d.get("ref")}
	if vencida:
		return {"state": "no", "reason": "vencida"}
	toca = salio + timedelta(minutes=ESPERA_MIN)
	if toca <= ahora - timedelta(minutes=20) and d["hace"] == CHAT:
		return {"state": "waiting", "reason": "sin_chat"}  # la plataforma no deja escribir en esta reserva: se sigue probando
	return {"state": "due", "at": str(max(toca, ahora))}


def _correo_caido(name: str) -> bool:
	from kamra_uy.notifications import cola

	filas = frappe.get_all("Email Queue", filters={"reference_doctype": "Reservation", "reference_name": name,
	                                               "message_id": ["like", f"%{PREFIX}{name}.%"]}, fields=["status", "retry"])
	return bool(filas) and all(f.status == "Error" and cint(f.retry) >= cola.RENDIDO for f in filas)
