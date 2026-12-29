"""La línea del archivo CSV del Registro Informático de Huéspedes y Pasajeros (RIHP, Ministerio del Interior),
por el manual del portal, §7 (2014), y el formulario del portal (28-12-2026). Funciones puras (86C).

- UTF-8 sin BOM, columnas separadas por «;», sin cabecera, una línea por persona, sin línea vacía al final, en el orden
  de `COLUMNS`. Si una sola línea está mal, el portal no carga ninguna.
- `COUNTRIES` es la tabla de códigos del manual (242). Kamra conoce 9 países que el portal no tiene (Curazao, Kosovo…):
  esa persona no puede ir en el archivo.
- La fecha de nacimiento es obligatoria: el manual lo dice y el portal la exige (29-12-2026), aunque su formulario no le
  ponga asterisco. Solo va vacía si el hotel apaga `Property.uy_register_birth_required` (`need_birth`).
"""

from __future__ import annotations

import re
import unicodedata

COLUMNS = ("document", "document_country", "document_type", "last_name_1", "last_name_2", "first_name_1", "first_name_2",
           "sex", "nationality", "residence", "birth", "check_in", "check_out", "room")
COUNTRIES = frozenset((
	"AD AE AF AG AI AL AM AN AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL BM BN BO BR BS BT BV BW BY "
	"BZ CA CC CF CG CH CI CK CL CM CN CO CR CU CV CX CY CZ DE DJ DK DM DO DZ EC EE EG EH ER ES ET FI FJ FK FM FO "
	"FR GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM HN HR HT HU ID IE IL IM IN IO IQ IR IS IT "
	"JE JM JO JP KE KG KH KI KM KN KP KR KW KY KZ LA LB LC LI LK LR LS LT LU LV LY MA MC MD ME MG MH MK ML MM MN "
	"MO MQ MR MS MT MU MV MW MX MY MZ NA NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM PN PR PS PT "
	"PW PY QA RE RO RS RU RW SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR ST SV SY SZ TC TD TF TG TH TJ TK TL TM "
	"TN TO TR TT TV TW TZ UA UG US UY UZ VA VC VE VG VI VN VU WF WS YE YT ZA ZM ZW"
).split())
# los tipos de Kamra en Uruguay (localization.uruguay.ID_TYPES) y los del portal. «CC», la credencial cívica, no la usa
# recepción: Kamra no tiene ese tipo
TYPES = {"National ID": "CI", "DNI": "CI", "RG": "CI", "Passport": "PA", "Other": "OTR"}
SEXES = {"Male": "M", "Female": "F"}

# lo que falta, en el orden en que se dice
MISSING = ("last_name", "first_name", "names", "document", "document_type", "document_country", "sex", "nationality",
           "residence", "birth", "country")

_PARTICLES = frozenset("de del la las los da das do dos di du van von der den ter y e san santa mac mc al el".split())
_TWO_WORDS = frozenset("san santa".split())
# segundos nombres frecuentes: con tres palabras dicen si la del medio es nombre o apellido. Solo es la propuesta: la
# confirma recepción con el documento a la vista
_SECOND_NAMES = frozenset("""
agustin agustina alberto alejandra alejandro alfredo alicia amelia ana andre andrea andres angel angeles angelica antonia
antonio armando arturo augusto aurora beatriz belen benjamin bernardo camila candela carina carla carlos carmen carolina
catalina cecilia celeste cesar clara claudia claudio cristina cristobal daniel daniela david delia diego domingo eduarda
eduardo elena elisa elizabeth emilia emilio enrique ernesto esteban esther eugenia eugenio eva fabian fabiana facundo
federico felipe fernanda fernando florencia francisca francisco gabriel gabriela gerardo gisela gloria gonzalo graciela
guadalupe guillermo gustavo hector helena henrique horacio hugo humberto ignacio ines irene isabel isabela javier jesus
joaquin jorge jose josefina juan juana julia julian juliana julieta julio karina laura leandro leonardo leonor leticia lia
lorena lorenzo lourdes lucas lucia luciana luciano luis luisa luiz luiza luz magdalena manuel manuela marcela marcelo
marcia marco marcos margarita maria mariana mariano mario martin martina mateo matias mauricio mauro maximiliano mercedes
micaela miguel milagros monica natalia nicolas noelia nora norma octavio oscar pablo paola patricia patricio paula paulo
pedro pia pilar rafael ramiro ramon raquel raul regina renata ricardo rita roberto rocio rodolfo rodrigo rosa rosario
ruben salvador santiago sara sebastian sergio silvia silvina sofia soledad stella susana teresa tomas valentin valentina
valeria vanesa veronica vicente victor victoria virginia viviana ximena yolanda
""".split())


def clean(value) -> str:
	"""Un texto que cabe en una columna: sin «;», comillas ni saltos, y los espacios de uno en uno. El apóstrofo se queda
	(O'Brien, D'Angelo)."""
	text = unicodedata.normalize("NFC", str(value or "")).replace("’", "'").replace("‘", "'").replace("´", "'")  # noqa: RUF001 (los apóstrofos que se escriben)
	text = "".join(" " if c in ';"“”«»„`' or unicodedata.category(c)[0] in "CZ" else c for c in text)
	return " ".join(text.split())


def document_number(value) -> str:
	"""El número sin puntos, guiones ni espacios, con sus mayúsculas. Uno tapado («•••••3456») no es un documento."""
	text = unicodedata.normalize("NFC", str(value or ""))
	return "" if "•" in text else "".join(c for c in text if c.isalnum())


def date(value) -> str:
	"""«2026-12-28» (o una fecha) → «28-12-2026»; vacío si no hay."""
	match = re.match(r"(\d{4})-(\d{2})-(\d{2})", str(value or ""))
	return "-".join(reversed(match.groups())) if match else ""


def _plain(word: str) -> str:
	return "".join(c for c in unicodedata.normalize("NFD", word.casefold()) if not unicodedata.combining(c))


def units(text) -> list[str]:
	"""Las palabras de un nombre, con cada partícula pegada a la que sigue: «de los Santos Pérez» → [«de los Santos»,
	«Pérez»]."""
	out, held = [], []
	for word in clean(text).split():
		held.append(word)
		if _plain(word) not in _PARTICLES:
			out.append(" ".join(held))
			held = []
	if held:  # una partícula al final no es partícula: «Li Al»
		out += held
	return out


def words(text) -> int:
	return len(clean(text).split())


def propose(full_name) -> tuple[str, str]:
	"""Nombres y apellidos que se proponen para un nombre entero. Con tres palabras o más es una propuesta: hay que
	confirmarla (`doubtful`)."""
	parts = units(full_name)
	if len(parts) < 2:
		return (parts[0] if parts else ""), ""
	second = _plain(parts[1]) in _SECOND_NAMES
	names = 1 if len(parts) == 2 or not (second or len(parts) > 3) else 2
	return " ".join(parts[:names]), " ".join(parts[names:])


def latin(text) -> bool:
	"""Si está en letras latinas (con tildes, eñes, diéresis…): el portal es para el nombre como figura en la parte latina
	del documento, no en cirílico, árabe o chino."""
	return all(unicodedata.name(c, "").startswith("LATIN ") for c in clean(text)
	           if c.isalpha() and unicodedata.category(c) != "Lm" and c not in "ªº")


def doubtful(full_name) -> bool:
	return words(full_name) > 2


def _pair(text) -> tuple[str, str]:
	"""El primero y el resto: el segundo nombre, o el segundo apellido."""
	parts = units(text)
	return (parts[0], " ".join(parts[1:])) if parts else ("", "")


def missing(p: dict, need_birth: bool = False) -> list[str]:
	"""Lo que impide que una persona vaya en el archivo, de `MISSING`. `p`: first_names, last_names, names_ok, document,
	document_type (el de Kamra), document_country, nationality y residence (ISO), gender (el de Kamra) y birth."""
	out = []
	if not units(p.get("last_names")):
		out.append("last_name")
	if not units(p.get("first_names")):
		out.append("first_name")
	if not out and not (p.get("names_ok") and latin(p["first_names"]) and latin(p["last_names"])):
		out.append("names")
	if not document_number(p.get("document")):
		out.append("document")
	if p.get("document_type") not in TYPES:
		out.append("document_type")
	if not p.get("document_country"):
		out.append("document_country")
	if p.get("gender") not in SEXES:
		out.append("sex")
	out += [k for k in ("nationality", "residence") if not p.get(k)]
	born = date(p.get("birth")) and str(p["birth"])[:10]
	# «85» en la casilla del año es el año 0085: el portal rechazaría el archivo entero
	if (born and not "1900" <= born <= str(p.get("check_in") or "9999")) or (need_birth and not born):
		out.append("birth")
	if unknown_countries(p):
		out.append("country")
	return out


def unknown_countries(p: dict) -> list[str]:
	"""Los países de la persona que el portal no tiene en su tabla."""
	codes = [p.get(k) for k in ("document_country", "nationality", "residence")]
	return sorted({c for c in codes if c and c not in COUNTRIES})


def line(p: dict) -> str:
	"""La línea de una persona a la que no le falta nada (`missing`), con sus fechas `check_in` y `check_out` y su `room`."""
	last_1, last_2 = _pair(p.get("last_names"))
	first_1, first_2 = _pair(p.get("first_names"))
	values = (document_number(p.get("document")), p.get("document_country"), TYPES.get(p.get("document_type")), last_1, last_2,
	          first_1, first_2, SEXES.get(p.get("gender")), p.get("nationality"), p.get("residence"), date(p.get("birth")),
	          date(p.get("check_in")), date(p.get("check_out")), p.get("room"))
	return ";".join(clean(v) for v in values)


def content(people: list[dict]) -> str:
	return "\n".join(line(p) for p in people)
