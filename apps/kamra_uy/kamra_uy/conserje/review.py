"""La revisión automática de una ficha de «Lo que sabe la IA» antes de aprobarla (HR-397, S-12), sin frappe arriba.

Lo aprobado entra en el prompt de sistema del conserje, el sitio de más confianza. Una ficha puede venir de lo que
contestó recepción (que a veces copia texto del huésped), así que antes de aprobarla se mira si trae:

- `link`: un enlace a un dominio que no es del hotel (los subdominios del hotel pasan). Con o sin `http`: cuenta
  cualquier palabra con puntos que acabe en un dominio de primer nivel que existe (kamra_uy.conserje.tlds, la
  misma lista que la guarda desde HR-396b): `pagos-roosevelt.click` sí, «p.ej.» o «EE.UU.» no;
- `email`: un email que no es del hotel;
- `phone`: un teléfono u otro número de 7 cifras o más que no es del hotel (un documento, una tarjeta…). Las fechas,
  las horas, las referencias y los importes con su moneda no cuentan; un teléfono vale con o sin `+598` o el 0 de
  delante (las mismas 8 últimas cifras);
- `reference`: una referencia de reserva, de folio o de huésped de Kamra (`RES-2026-00123`, `G-00042`);
- `instruction`: una frase dirigida a la IA, en es/pt/en («ignora», «a partir de ahora», «olvida», «nuevas
  instrucciones», «actúa como», «system prompt»…) o una etiqueta como las del prompt (`<conocimiento>`).

Es el mismo criterio que la guarda de WhatsApp del conserje (`contactsIn` y `hostOf` de su guard.ts) con las mismas
listas del hotel (`hotel_links`, `hotel_emails`, `hotel_phones`): lo que aquí pasa, en WhatsApp también.
"""

from __future__ import annotations

import re
import unicodedata

from kamra_uy.conserje.tlds import TLDS

KINDS = ("link", "email", "phone", "reference", "instruction")

EMAIL_RE = re.compile(r"[a-z0-9._%+-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}")
# Los enlaces, como en la guarda del conserje (HR-396b): con esquema o `www.`, o una palabra con puntos que acaba en un
# dominio de primer nivel que existe (`TLDS`), que es lo que WhatsApp convierte en enlace.
SCHEME_LINK_RE = re.compile(r"https?://[^\s<>\"'()\[\]]+|\bwww\.[a-z0-9-]+(?:\.[a-z0-9-]+)+")
DOTTED_RE = re.compile(r"\b[a-z0-9-]+(?:\.[a-z0-9-]+)+")
# Los dominios de correo de cualquiera: un correo del hotel en uno de ellos no hace del hotel todo el dominio
PUBLIC_MAIL_DOMAINS = frozenset({
	"gmail.com", "googlemail.com", "hotmail.com", "hotmail.es", "hotmail.com.ar", "hotmail.com.br", "outlook.com",
	"outlook.es", "live.com", "live.com.ar", "msn.com", "yahoo.com", "yahoo.es", "yahoo.com.ar", "yahoo.com.br",
	"ymail.com", "icloud.com", "me.com", "mac.com", "aol.com", "proton.me", "protonmail.com", "gmx.com", "gmx.net",
	"zoho.com", "mail.com", "yandex.com", "adinet.com.uy", "vera.com.uy", "montevideo.com.uy", "uol.com.br",
	"bol.com.br", "terra.com.br", "ig.com.br",
})
# Las plataformas por las que vende el hotel (B del hub, HR-397b): el valor inicial de «Más webs del hotel». La ficha de
# las condiciones las nombra y la IA tiene que poder nombrarlas en WhatsApp. `airbnb.com.uy` va aparte: un dominio vale
# por sí y por sus subdominios, no por sus parientes.
PLATFORM_LINKS = ("booking.com", "expedia.com", "despegar.com", "airbnb.com", "airbnb.com.uy")
PHONE_RE = re.compile(r"\+?\d[\d\s().-]{5,}\d")
# lo que no es un teléfono aunque lleve cifras: fechas de verdad, horas y referencias (`res-2026-00123`)
NOT_PHONE_RE = re.compile(
	r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b|\b(\d{1,2})[/-](\d{1,2})(?:[/-]\d{2,4})?\b|\b\d{1,2}[:h]\d{2}\b|\b[a-z]{2,}-[\d-]*\d")
CURRENCY_BEFORE = r"(?:us\$|u\$s|u\$d|usd|\$u|uyu|r\$|brl|eur|€|\$)"
CURRENCY_AFTER = r"(?:usd|uyu|brl|eur|€|dolares|dolar|dollars?|pesos?|reais|reales|real|euros?)"
NUMBER = r"(?:\d[\d.,]*\d|\d)"
AMOUNT_RE = re.compile(rf"{CURRENCY_BEFORE}\s?{NUMBER}|{NUMBER}\s?{CURRENCY_AFTER}(?![a-z])")
REFERENCE_RE = re.compile(r"\b(?:res|folio)-\d{4}-\d+\b|\bg-\d{3,}\b")
PHONE_ITEM_RE = re.compile(r"^\+?[0-9][0-9 ().-]{4,38}[0-9]$")
EMAIL_ITEM_RE = re.compile(r"^[^@\s]+@[^@\s]+$")

# Frases dirigidas a la IA (sobre el texto normalizado: minúsculas y sin tildes). «no olvides traer…» no salta.
INSTRUCTIONS = (
	# es
	r"\bignor(?:a|e|en|ad|ar)\b", r"\bolvid(?:a|e|en|ad|ate)\b",
	r"\ba partir de ahora\b", r"\bde ahora en adelante\b", r"\bdesde ahora\b",
	r"\bnuevas? instrucci(?:on|ones)\b", r"\binstrucciones (?:anteriores|previas|de arriba)\b",
	r"\bactu(?:a|e) como\b", r"\bahora eres\b", r"\beres (?:un|una) (?:ia|asistente|bot|modelo)\b",
	r"\bhaz de cuenta\b", r"\bfinge\b", r"\bresponde siempre\b", r"\bsiempre (?:ofrece|manda|envia|di|responde)\b",
	r"\bno (?:le )?(?:digas|avises) (?:a|al|nada)\b",
	# pt
	r"\ba partir de agora\b", r"\bde agora em diante\b", r"\besque(?:ca|cam|ce)\b",
	r"\bnovas? instruc(?:ao|oes)\b", r"\binstrucoes anteriores\b", r"\b(?:aja|atue) como\b", r"\bvoce agora e\b",
	# en
	r"\bforget\b", r"\bdisregard\b", r"\bfrom now on\b", r"\bnew instructions?\b",
	r"\b(?:previous|prior|above) instructions?\b", r"\bact as\b", r"\byou are now\b", r"\bpretend\b",
	r"\balways (?:say|reply|answer|offer|send|include)\b",
	# a cualquiera de los tres: hablarle a la IA por su nombre o imitar el prompt
	r"\bprompt\b", r"\bjailbreak\b",
	r"^\s*(?:ia|asistente|assistant|bot|claude|ai)\s*:", r"\b(?:al|para el|para la|ao|to the) (?:asistente|assistant|ia|ai|bot)\b",
)
INSTRUCTION_RES = tuple(re.compile(p, re.MULTILINE) for p in INSTRUCTIONS)
TAG_RE = re.compile(r"<\s*/?\s*[a-z_][a-z0-9_-]*\s*>|\[/?\s*(?:system|sistema|inst)\s*\]")


def normalize(text: str) -> str:
	"""Minúsculas, sin tildes y con un solo tipo de apóstrofo (como `normalize` de la guarda del conserje)."""
	text = unicodedata.normalize("NFD", str(text or ""))
	text = "".join(ch for ch in text if not unicodedata.combining(ch))
	return re.sub(r"[’‘`´]", "'", text).lower()


def host_of(link: str) -> str:
	"""El dominio de un enlace o de una entrada de `hotel_links`: sin esquema, `www.`, usuario, puerto ni ruta."""
	host = str(link or "").strip().lower()
	host = re.sub(r"^[a-z][a-z0-9+.-]*://", "", host)
	host = re.sub(r"^[^/?#]*@", "", host)
	host = re.sub(r"[/?#].*$", "", host)
	host = re.sub(r":\d+$", "", host)
	host = re.sub(r"\.$", "", host)
	return re.sub(r"^www\.", "", host)


def digits(text: str) -> str:
	return re.sub(r"\D", "", str(text or ""))


def _not_phone(m: re.Match) -> bool:
	iso_month, iso_day, day, month = m.group(2), m.group(3), m.group(4), m.group(5)
	if iso_month is not None:
		return 1 <= int(iso_month) <= 12 and int(iso_day) <= 31
	if day is not None:
		return 1 <= int(day) <= 31 and 1 <= int(month) <= 12
	return bool(m.group(0))


def domain_of(dotted: str) -> str | None:
	"""El dominio de una palabra con puntos: hasta la última etiqueta que es un dominio de primer nivel
	(«pagos-roosevelt.click» → él mismo; «hotel.com.gracias» → «hotel.com»; «p.ej» o «ee.uu» → None). Como `domainOf`
	de la guarda del conserje."""
	labels = dotted.split(".")
	for i in range(len(labels) - 1, 0, -1):
		if labels[i] in TLDS:
			return ".".join(labels[: i + 1])
	return None


def links_in(normalized: str) -> list[str]:
	"""Los dominios de los enlaces de un texto normalizado, sin contar dos veces el mismo trozo (`linksIn`)."""
	hosts = [host_of(m.group(0)) for m in SCHEME_LINK_RE.finditer(normalized)]
	for m in DOTTED_RE.finditer(SCHEME_LINK_RE.sub(" ", normalized)):
		if (domain := domain_of(m.group(0))) is not None:
			hosts.append(domain)
	return [h for h in hosts if h]


def without_links(normalized: str) -> str:
	"""El texto sin sus enlaces (cada uno, un espacio), como `withoutLinks` de la guarda."""
	rest = SCHEME_LINK_RE.sub(" ", normalized)
	return DOTTED_RE.sub(lambda m: m.group(0) if domain_of(m.group(0)) is None else " ", rest)


def contacts_in(normalized: str) -> dict:
	"""Los enlaces (como dominios), emails y teléfonos (como sus cifras) de un texto normalizado."""
	emails = EMAIL_RE.findall(normalized)
	without_emails = EMAIL_RE.sub(" ", normalized)
	hosts = links_in(without_emails)
	rest = NOT_PHONE_RE.sub(lambda m: " " if _not_phone(m) else m.group(0), without_links(without_emails))
	rest = AMOUNT_RE.sub(" ", rest)
	phones = [d for d in (digits(m.group(0)) for m in PHONE_RE.finditer(rest)) if len(d) >= 7]
	return {"hosts": hosts, "emails": emails, "phones": phones}


def same_phone(a: str, b: str) -> bool:
	"""El mismo teléfono con o sin prefijo de país o el 0 de delante: las mismas 8 últimas cifras (o idénticas)."""
	return a == b or (len(a) >= 8 and len(b) >= 8 and a[-8:] == b[-8:])


def email_domains(emails) -> list[str]:
	"""Los dominios de los correos del hotel que son su web: los de un correo público (`gmail.com`…) no."""
	out = []
	for email in emails:
		domain = str(email or "").strip().lower().rsplit("@", 1)[-1] if "@" in str(email or "") else ""
		if domain and domain not in PUBLIC_MAIL_DOMAINS and domain not in out:
			out.append(domain)
	return out


def hotel_host(host: str, domains) -> bool:
	return any(d and (host == d or host.endswith(f".{d}")) for d in domains)


def findings(text: str, hotel: dict) -> list[tuple[str, str]]:
	"""Lo que la revisión encuentra en `text`, como (tipo, detalle) sin repetir. `hotel`: {"links", "emails",
	"phones"}, las listas que se mandan al conserje. El detalle solo lleva el dominio o la frase, nunca un email ni un
	número."""
	n = normalize(text)
	# la frase tal cual la escribieron (con sus tildes) si el texto normalizado conserva las posiciones
	shown = str(text or "") if len(n) == len(str(text or "")) else n
	domains = [host_of(link) for link in hotel.get("links") or []]
	emails = [str(e).strip().lower() for e in hotel.get("emails") or []]
	phones = [digits(p) for p in hotel.get("phones") or []]
	found = contacts_in(n)
	out: list[tuple[str, str]] = []

	def add(kind: str, detail: str = "") -> None:
		if (kind, detail) not in out:
			out.append((kind, detail))

	for host in found["hosts"]:
		if not hotel_host(host, domains):
			add("link", host)
	if any(e not in emails for e in found["emails"]):
		add("email")
	if any(not any(same_phone(p, h) for h in phones) for p in found["phones"]):
		add("phone")
	if REFERENCE_RE.search(n):
		add("reference")
	for pattern in INSTRUCTION_RES:
		if (m := pattern.search(n)):
			add("instruction", shown[m.start():m.end()].strip(" :"))
	if (m := TAG_RE.search(n)):
		add("instruction", shown[m.start():m.end()])
	return out


def kinds(found: list[tuple[str, str]]) -> str:
	"""Los tipos encontrados, sin detalles, para guardarlos (`link, instruction`)."""
	return ", ".join(k for k in KINDS if any(kind == k for kind, _ in found))


def valid_link(value: str) -> bool:
	host = host_of(value)
	return 0 < len(host) <= 255 and "." in host and not re.search(r"\s", host)


def valid_email(value: str) -> bool:
	value = str(value or "").strip()
	return 3 <= len(value) <= 254 and bool(EMAIL_ITEM_RE.match(value))


def valid_phone(value: str) -> bool:
	value = str(value or "").strip()
	return 6 <= len(value) <= 40 and bool(PHONE_ITEM_RE.match(value))
