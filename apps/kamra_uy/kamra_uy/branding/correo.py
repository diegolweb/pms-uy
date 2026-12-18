"""El correo al huésped con la marca del hotel (HR-32).

Quien escribe un correo al huésped (HR-227, la confirmación de la reserva en línea) pone el cuerpo y el rótulo de su
botón, con sus textos aprobados; aquí solo va la identidad:

    from kamra_uy.branding import correo
    html = correo.envolver(cuerpo_html + correo.boton(rotulo, url_de_pago), idioma_de_la_reserva)
    frappe.sendmail(recipients=[...], subject=..., message=html)

- `envolver(cuerpo, idioma)`: el fondo lavanda, la tarjeta blanca con el canto del llavero, el logo arriba (enlaza a
  la web en ese idioma), el cuerpo en la letra y la tinta de la identidad, y el pie morado de la web en ese idioma: el
  logo blanco, el contacto, la dirección, el enlace a la privacidad y, cuando estén aprobadas, a las condiciones, y
  los derechos. Sin marca aplicada (aplica.py), el cuerpo sale tal cual.
- `enlace(texto, url)`: un enlace del cuerpo, en el morado (sin él, Frappe lo pinta en su azul).
- `boton(rotulo, url)`: el CTA de la identidad, con el amarillo y el canto de la B. Un correo no tiene hover ni foco:
  el reposo, con el borde y el canto como `border` y `border-bottom` (final/README.md de HR-54).

Todo va en estilos en línea y tablas, que es lo que respetan los clientes de correo; Frappe además lo pasa por
premailer (frappe.email.email_body.inline_style_in_html). Los textos del paquete van escapados.

HR-374: la hoja de correo de Frappe le pone a cada celda su letra del sistema (-apple-system, Segoe UI…) y premailer la
mete en línea, así que las filas de un cuerpo salían en otra letra que los párrafos. Cada tabla y celda del cuerpo lleva
la pila de la identidad en línea (premailer no pisa lo que ya está en línea). Y en pt y en, el texto con que el enlace de
WhatsApp del pie abre el chat va en su idioma (texts.BORRADORES, el mismo que en la web: D-HR-130).
"""

from __future__ import annotations

import re
from html import escape
from html.parser import HTMLParser
from urllib.parse import quote

import frappe
from frappe.utils import get_url

from kamra_uy.branding import marca as marca_
from kamra_uy.notifications import texts

# El logo de la cabecera y el del pie, al alto del logo de la web en escritorio (tokens «pagina.logo-l», 36 px).
ALTO_LOGO = 36
ANCHO_TARJETA = 600


def _px(valor: str) -> float:
	return float(re.fullmatch(r"([0-9.]+)px", valor).group(1))


def _num(valor: float) -> str:
	return f"{valor:g}px"


def _img(url: str, meta: dict, alt: str) -> str:
	ancho = round(meta["ancho"] * ALTO_LOGO / meta["alto"])
	return (f'<img src="{escape(get_url(url))}" alt="{escape(alt)}" width="{ancho}" height="{ALTO_LOGO}" '
	        f'style="display:block;border:0;outline:none;width:{ancho}px;height:{ALTO_LOGO}px;">')


# standard.html de Frappe deja un <style> que premailer no puede poner en línea: `.email-body a:not(.btn)` con color,
# peso y subrayado !important. En el cliente de correo gana a un estilo en línea sin !important (el pie quedaba en negro
# sobre el morado), así que los enlaces de la marca llevan esas tres propiedades con !important.
def _a(color: str, subrayado: bool, peso: int) -> str:
	return (f"color:{color} !important;text-decoration:{'underline' if subrayado else 'none'} !important;"
	        f"font-weight:{peso} !important;")


def _enlace(href: str, texto: str, color: str, peso: int, entero: bool = False, baja: bool = False) -> str:
	"""`entero`: sin partirse en dos líneas (un correo o un teléfono). `baja`: si no cabe en lo que queda de la línea,
	baja entero a la siguiente y solo se parte por dentro si tampoco cabe en ella (HR-420; sin nowrap, que a 360 px no
	cabría). Es la regla `.marco-pie p a` de las páginas (HR-415b); Outlook de escritorio la ignora y queda como hoy."""
	estilo = (_a(color, True, peso) + ("white-space:nowrap;" if entero else "")
	          + ("display:inline-block;" if baja else ""))
	return f'<a href="{escape(href)}" style="{estilo}">{escape(texto)}</a>'


_CELDA = re.compile(r"<(table|td|th)\b([^>]*)>")
_WHATSAPP = re.compile(r"^(https://wa\.me/[0-9]+)\?text=")


def _con_letra(html: str, pila: str) -> str:
	"""Cada <table>, <td> y <th> de `html` con la pila en línea, salvo si ya lleva una letra (HR-374)."""
	def pon(m: re.Match) -> str:
		etiqueta, attrs = m.group(1), m.group(2)
		if "font-family:" in attrs:
			return m.group(0)
		if ' style="' in attrs:
			attrs = attrs.replace(' style="', ' style="font-family:' + pila + ';', 1)
			return f"<{etiqueta}{attrs}>"
		return f'<{etiqueta}{attrs} style="font-family:{pila};">'
	return _CELDA.sub(pon, html)


def _contacto_href(href: str, idioma: str) -> str:
	"""El enlace de WhatsApp del pie, con el texto del chat en `idioma` (HR-374); los demás, tal cual."""
	m = _WHATSAPP.match(href)
	if not m or idioma == "es" or not texts.BORRADORES_OK:
		return href
	return f"{m.group(1)}?text={quote(texts.BORRADORES[idioma]['whatsapp'], safe='!:')}"


def _pie(m: dict, datos: dict, idioma: str = "es") -> str:
	c, pila = m["color"], m["fuente"]["pila"]
	peso = m["fuente"]["texto"]
	contacto = " · ".join(_enlace(_contacto_href(d["href"], idioma), d["texto"], c["blanco"], peso, entero=True)
	                      for d in m["contacto"])
	legales = [_enlace(datos["privacidad"]["url"], datos["privacidad"]["texto"], c["blanco"], peso, baja=True)]
	if datos["condiciones"]["aprobado"]:
		legales.append(_enlace(datos["condiciones"]["url"], datos["condiciones"]["texto"], c["blanco"], peso, baja=True))
	suave = f"margin:0 0 8px 0;color:{c['lavanda-media']};"
	return (
		f'<td data-marca="pie" style="background-color:{c["morado-hondo"]};padding:32px;font-family:{pila};'
		f'font-size:14px;line-height:20px;color:{c["blanco"]};">'
		f'<a data-marca="enlace-logo-pie" href="{escape(datos["inicio"])}" style="{_a(c["blanco"], False, peso)}">'
		f'{_img(m["urls"]["logo-blanco"], m["activos"]["logo-blanco"], m["nombre"])}</a>'
		f'<p style="margin:24px 0 8px 0;color:{c["blanco"]};">{contacto}</p>'
		f'<p style="{suave}">{escape(datos["direccion"])}</p>'
		f'<p style="margin:16px 0 8px 0;color:{c["blanco"]};">{" · ".join(legales)}</p>'
		f'<p style="{suave}margin-bottom:0;">{escape(datos["derechos"])}</p>'
		"</td>"
	)


def _logo(m: dict, datos: dict) -> str:
	"""El logo de la cabecera, enlazado a la web en el idioma de `datos` (también lo pone la página: branding/pagina.py)."""
	return (f'<a data-marca="enlace-logo" href="{escape(datos["inicio"])}" '
	        f'style="{_a(m["color"]["morado"], False, m["fuente"]["texto"])}">'
	        f'{_img(m["urls"]["logo"], m["activos"]["logo"], m["nombre"])}</a>')


def envolver(cuerpo_html: str, idioma: str | None = None) -> str:
	"""El cuerpo (HTML de confianza: lo escribe el código que manda el correo) con la marca en ese idioma."""
	m = marca_.guardada()
	if not m:
		return cuerpo_html
	idioma = marca_.idioma(idioma)
	datos = m["idiomas"][idioma]
	c, pila = m["color"], m["fuente"]["pila"]
	cuerpo_html = _con_letra(cuerpo_html, pila)
	tabla = 'role="presentation" cellpadding="0" cellspacing="0" border="0"'
	return (
		f'<table {tabla} width="100%" data-marca="fondo" style="background-color:{c["lavanda"]};'
		'border-collapse:collapse;">'
		'<tr><td align="center" style="padding:32px 16px;">'
		f'<table {tabla} width="100%" data-marca="tarjeta" style="max-width:{ANCHO_TARJETA}px;'
		f'background-color:{c["blanco"]};border-radius:{m["radio"]["llavero"]};border-collapse:separate;'
		'overflow:hidden;">'
		f'<tr><td data-marca="cabecera" style="padding:32px 32px 8px 32px;">{_logo(m, datos)}</td></tr>'
		f'<tr><td data-marca="cuerpo" style="padding:24px 32px 32px 32px;font-family:{pila};font-size:16px;'
		f'line-height:24px;font-weight:{m["fuente"]["texto"]};color:{c["tinta"]};">{cuerpo_html}</td></tr>'
		f"<tr>{_pie(m, datos, idioma)}</tr>"
		"</table></td></tr></table>"
	)


def enlace(texto: str, url: str) -> str:
	"""Un enlace del cuerpo en el morado de la identidad (sin color propio, la hoja de correo de Frappe lo pinta en su
	azul). Solo a una web o a un correo."""
	if not isinstance(url, str) or not re.match(r"^(https?://|mailto:)", url):
		frappe.throw("marca: un enlace del correo solo va a una web o a un correo", frappe.ValidationError)
	m = marca_.guardada()
	if not m:
		return f'<a href="{escape(url)}">{escape(texto)}</a>'
	return _enlace(url, texto, m["color"]["morado"], m["fuente"]["texto"])


def boton(rotulo: str, url: str) -> str:
	"""El botón de acción del correo (rótulo aprobado, de quien llama). Solo enlaza a una web (http o https)."""
	if not isinstance(url, str) or not re.match(r"^https?://", url):
		frappe.throw("marca: el botón del correo solo enlaza a una web (http o https)", frappe.ValidationError)
	m = marca_.guardada()
	if not m:
		return f'<p><a href="{escape(url)}">{escape(rotulo)}</a></p>'
	c, cta, pila = m["color"], m["cta"], m["fuente"]["pila"]
	radio = m["radio"]["boton"]
	# El alto del CTA (52 px) con un rótulo de 20 px de línea: lo que falta, repartido arriba y abajo; el borde de
	# arriba es el fino y el de abajo, el canto.
	linea = 20
	libre = _px(cta["alto"]) - linea - _px(cta["borde"]) - _px(cta["canto"])
	arriba = round(libre / 2 + 0.25)
	abajo = libre - arriba
	estilo = (
		f"display:inline-block;background-color:{c['amarillo']};{_a(c['sobre-amarillo'], False, cta['peso'])}"
		f"border:{cta['borde']} solid {c['amarillo-canto']};border-bottom:{cta['canto']} solid {c['amarillo-canto']};"
		f"border-radius:{radio};padding:{_num(arriba)} {cta['relleno-x']} {_num(abajo)} {cta['relleno-x']};"
		f"font-family:{pila};font-size:{cta['tamano']};line-height:{linea}px;"
		f"text-transform:{cta['mayusculas']};letter-spacing:{cta['espaciado']};"
	)
	return (
		'<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin:24px 0;">'
		f'<tr><td style="border-radius:{radio};background-color:{c["amarillo"]};">'
		f'<a data-marca="cta" href="{escape(url)}" style="{estilo}">{escape(rotulo)}</a></td></tr></table>'
	)


# --- HR-425: el mismo correo, en texto ---------------------------------------------------------------------------
# El fundador, 04-12: a un huésped de Booking el correo le llegó como mensaje interno de la plataforma, que convierte el
# HTML en texto y lo descoloca todo. «Si el cliente es de OTA debemos enviar un mensaje en formato de texto»; los de
# las reservas propias y las copias al hotel, en HTML como ahora. `texto` da el MISMO correo (los mismos textos, en el
# mismo orden: cuerpo y pie) en texto llano, y `solo_texto` deja el correo encolado en una sola parte text/plain.

_ENLACE = "\x00{}\x00"
_MARCA_ENLACE = re.compile(r"\x00(\d+)\x00")
_SEPARADOR = " · "


class _ATexto(HTMLParser):
	"""El HTML de un cuerpo de kamra_uy (h1, h2, p, br, a, strong y las tablas de filas «rótulo | valor» o de un botón)
	en bloques de líneas. Un h2 va pegado a lo que le sigue; el resto, un bloque cada uno."""

	def __init__(self):
		super().__init__(convert_charrefs=True)
		self.bloques: list[list[str]] = []
		self.enlaces: list[tuple[str, str]] = []
		self._bloque: list[str] | None = None
		self._linea: list[str] = []
		self._celdas: list[str] | None = None
		self._href: str | None = None
		self._texto_enlace: list[str] = []
		self._tablas = 0
		self._pegar = False

	# los bloques y las líneas
	def _abre_bloque(self):
		self._cierra_linea()
		if self._pegar and self._bloque is not None:
			self._pegar = False
			return
		self._cierra_bloque()
		self._bloque = []

	def _cierra_bloque(self):
		self._cierra_linea()
		if self._bloque:
			self.bloques.append(self._bloque)
		self._bloque = None
		self._pegar = False

	def _cierra_linea(self):
		linea = re.sub(r"\s+", " ", "".join(self._linea)).strip()
		self._linea = []
		if linea:
			if self._bloque is None:
				self._bloque = []
			self._bloque.append(linea)

	def handle_starttag(self, tag, attrs):
		if tag in ("h1", "h2", "p"):
			self._abre_bloque()
		elif tag == "table":
			if not self._tablas:
				self._abre_bloque()
			self._tablas += 1
		elif tag == "tr" and self._tablas:
			self._cierra_linea()
			self._celdas = []
		elif tag in ("td", "th") and self._celdas is not None:
			self._linea = []
		elif tag == "br":
			self._cierra_linea()
		elif tag == "a":
			self._href = dict(attrs).get("href") or ""
			self._texto_enlace = []

	def handle_endtag(self, tag):
		if tag == "a" and self._href is not None:
			texto = re.sub(r"\s+", " ", "".join(self._texto_enlace)).strip()
			if texto:  # el logo es un enlace sin texto: no va
				self.enlaces.append((texto, self._href))
				self._linea.append(_ENLACE.format(len(self.enlaces) - 1))
			self._href = None
		elif tag in ("td", "th") and self._celdas is not None:
			celda = re.sub(r"\s+", " ", "".join(self._linea)).strip()
			self._linea = []
			if celda:
				self._celdas.append(celda)
		elif tag == "tr" and self._celdas is not None:
			self._linea = [": ".join(self._celdas)]  # «Etiqueta: valor», sin alinear
			self._celdas = None
			self._cierra_linea()
		elif tag == "table" and self._tablas:
			self._tablas -= 1
			if not self._tablas:
				self._cierra_bloque()
		elif tag == "h2":
			self._cierra_linea()
			self._pegar = True
		elif tag in ("h1", "p"):
			self._cierra_bloque()

	def handle_data(self, data):
		(self._texto_enlace if self._href is not None else self._linea).append(data)

	def texto(self) -> str:
		self._cierra_bloque()
		return re.sub(r"\n{3,}", "\n\n", "\n\n".join("\n".join(self._lineas(b)) for b in self.bloques)).strip()

	def _lineas(self, bloque: list[str]) -> list[str]:
		out = []
		for linea in bloque:
			# una línea con enlaces y « · » (el contacto, los legales del pie): un dato por línea
			trozos = linea.split(_SEPARADOR) if _MARCA_ENLACE.search(linea) else [linea]
			out += [self._con_enlaces(t.strip()) for t in trozos if t.strip()]
		return out

	def _con_enlaces(self, linea: str) -> str:
		"""HR-528: cada URL, entera y sola en su línea, con una en blanco arriba y otra abajo, para poder copiarla: «Pagar:»
		y debajo la URL; una frase con un enlace dentro, la frase entera y debajo la URL."""
		solo = _MARCA_ENLACE.fullmatch(linea)
		urls: list[str] = []
		def pon(m: re.Match) -> str:
			texto, href = self.enlaces[int(m.group(1))]
			if href.startswith(("mailto:", "tel:")):
				return texto  # el correo o el teléfono ya son el dato
			urls.append(href)
			if href == texto:
				return ""  # una URL escrita: baja a su línea
			return f"{texto}:" if solo else texto
		frase = _MARCA_ENLACE.sub(pon, linea).strip()
		return "\n\n".join([frase, *urls, ""]) if urls else frase


def a_texto(html: str) -> str:
	"""Un HTML de kamra_uy (un cuerpo, o el pie) en texto llano: sin etiquetas ni entidades."""
	p = _ATexto()
	p.feed(html or "")
	p.close()
	return p.texto().replace("\xa0", " ")


def texto(cuerpo_html: str, idioma: str | None = None) -> str:
	"""HR-425: el correo de `envolver(cuerpo_html, idioma)` en texto llano, con los mismos textos en el mismo orden: el
	cuerpo y, con la marca aplicada, el pie (sin los logos). Un dato por línea («Etiqueta: valor»), una línea en blanco
	entre bloques y cada enlace con su URL entera, sola en su línea (HR-528; los dos legales del pie, seguidos)."""
	cuerpo = a_texto(cuerpo_html)
	m = marca_.guardada()
	pie = _pie_texto(m, marca_.idioma(idioma), cuerpo) if m else ""
	return "\n\n".join(p for p in (cuerpo, pie) if p) + "\n"


def _digitos(texto_: str) -> str:
	return re.sub(r"\D", "", texto_ or "")


def _pie_texto(m: dict, idioma: str, cuerpo: str) -> str:
	"""El pie de `_pie` en texto, sin repetir lo que el cuerpo ya dice (el hub, 04-12): fuera el correo, el teléfono y la
	dirección si ya están en el cuerpo; el WhatsApp como «WhatsApp: <número>», sin la URL de wa.me; y los dos enlaces
	legales y los derechos, siempre."""
	datos = m["idiomas"][idioma]
	lineas = cuerpo.splitlines()
	minusculas = cuerpo.lower()
	telefonos = {_digitos(x) for x in lineas if len(_digitos(x)) >= 6}

	def ya_esta(texto_: str) -> bool:
		d = _digitos(texto_)
		return texto_.strip().lower() in minusculas or (len(d) >= 6 and any(
			t.endswith(d) or d.endswith(t) for t in telefonos))

	contacto = []
	for dato in m["contacto"]:
		href, rotulo = dato["href"], dato["texto"]
		if _WHATSAPP.match(href) or href.startswith("https://wa.me/"):
			contacto.append(f"WhatsApp: {rotulo}")
		elif href.startswith(("mailto:", "tel:")):
			if not ya_esta(rotulo):
				contacto.append(rotulo)
		else:
			contacto.append(f"{rotulo}: {href}")
	# la dirección: fuera si el cuerpo la dice, o si lleva su sección «Dirección» (la de la Property)
	seccion = texts.TEXTOS.get(idioma, {}).get("direccion")
	direccion = "" if ya_esta(datos["direccion"]) or (seccion and seccion in lineas) else datos["direccion"]
	legales = [f'{datos["privacidad"]["texto"]}: {datos["privacidad"]["url"]}']
	if datos["condiciones"]["aprobado"]:
		legales.append(f'{datos["condiciones"]["texto"]}: {datos["condiciones"]["url"]}')
	bloques = ["\n".join(contacto), direccion, "\n".join(legales), datos["derechos"]]
	return "\n\n".join(b for b in bloques if b)


def solo_texto(cola, texto_: str) -> None:
	"""HR-425: el correo que `frappe.sendmail` acaba de encolar (`cola`, su Email Queue), en UNA sola parte text/plain
	con `texto_`: sin la parte HTML de Frappe ni nada incrustado, para que la plataforma que lo reenvía (Booking,
	Expedia…) no convierta nada. Las cabeceras (remitente, asunto, Reply-To, Message-Id…) quedan como las puso Frappe.
	Es lo que hace la propia cola al tachar un correo enviado (EmailQueue.redact_message); sendmail no tiene opción
	para mandar solo texto (siempre arma multipart/alternative con la parte HTML)."""
	from email.parser import Parser
	from email.policy import SMTP

	if not cola or not getattr(cola, "name", None) or not cola.get("message"):
		return
	msg = Parser(policy=SMTP).parsestr(cola.message)
	msg.clear_content()
	msg.set_content(texto_, subtype="plain", charset="utf-8", cte="quoted-printable")
	cola.message = msg.as_string()
	cola.update_db(message=cola.message)


def con_texto(cola, texto_: str) -> None:
	"""HR-454: el correo que `frappe.sendmail` acaba de encolar, con `texto_` en su parte text/plain: la que saca Frappe del
	HTML pierde los enlaces (el del recibo). La parte HTML no se toca."""
	from email.parser import Parser
	from email.policy import SMTP

	if not cola or not getattr(cola, "name", None) or not cola.get("message"):
		return
	msg = Parser(policy=SMTP).parsestr(cola.message)
	parte = next((p for p in msg.walk() if p.get_content_type() == "text/plain" and not p.get_filename()), None)
	if parte is None:
		return
	parte.set_content(texto_, subtype="plain", charset="utf-8", cte="quoted-printable")
	cola.message = msg.as_string()
	cola.update_db(message=cola.message)
