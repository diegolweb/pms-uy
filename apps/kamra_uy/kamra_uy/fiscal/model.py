"""La lógica del conector fiscal de Uruguay (HR-28), sin frappe: se prueba sola (tests/unit/fiscal).

- El documento: lo que el motor de IVA de core (`determineIva`) y el CFE necesitan del huésped, a partir de lo que
  guarda Kamra (`id_type`, `id_number`, el país del documento `Guest.uy_document_country` y la copia del documento).
  Manda el país del documento, no dónde vive (D-HR-74, preguntas 1 y 2; HR-346).
- Conciliación: Kamra pide a core lo que FALTA facturar. Las líneas deseadas (la estancia al check-in, o lo que dice
  la cuenta al cerrarla) se comparan, tasa a tasa, con lo que cubren los CFE ya pedidos menos sus notas de crédito.
  Lo que sobra sale en un CFE nuevo y lo que falta en una nota de crédito. El check-in (nada cubierto), la prolongación,
  la salida anticipada, el IVA corregido y la cuenta anulada (nada deseado) son el mismo cálculo.
- El bloque CFE de la factura impresa y la lectura del aviso `cfe.updated`.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from urllib.parse import quote

from kamra_uy.fiscal import texts
from kamra_uy.fiscal.nationalities import DEMONYMS
from kamra_uy.pure import turismo

CENT = Decimal("0.01")
TOLERANCE = Decimal("0.005")
HOME_COUNTRY = "UY"
# el DNI solo vale como documento del receptor para estos países (formato de la DGI, tipo de documento 6)
DNI_COUNTRIES = {"AR", "BR", "CL", "PY"}
CFE_STATUSES = {"queued", "issued", "rejected", "contingency"}
# D-HR-153 (13-12): ningún CFE sale solo. La factura sale de Caja Mayor cuando el dueño pulsa «Generar factura»
# (kamra_uy.caja.factura). El camino de la reserva (check-in, cierre de la cuenta, anulación, seña perdida) queda
# entero tras este interruptor: volver atrás es ponerlo a True. Lo leen, en el momento de llamarlas, la rama de reservas
# del barrido (fiscal/sync.py, HR-485) y las entradas del conector y de la seña (HR-486).
AUTO_CFE = False

ROOM_KINDS = {"Room", "Extra Guests", "Discount", "Early Check-in", "Late Check-out"}
FNB_KINDS = {"Meal Plan", "F&B", "Restaurant"}

# textos que salen en el CFE o en la factura (aprobados con D-HR-48, ver README.md)
CONSUMER_NAME = "Consumidor final"
ADJUSTMENT_TEXT = "Ajuste de la estancia"
VERIFY_TEXT = "Puede verificar el comprobante en www.dgi.gub.uy"
TYPE_TITLES = {
	"e-ticket": "e-Ticket",
	"e-factura": "e-Factura",
	"nc-e-ticket": "Nota de crédito de e-Ticket",
	"nc-e-factura": "Nota de crédito de e-Factura",
	"e-factura-exportacion": "e-Factura de Exportación",
	"nc-e-factura-exportacion": "Nota de crédito de e-Factura de Exportación",
}
STATUS_TEXTS = {
	"pending": "Comprobante fiscal pendiente: el servicio de facturación no respondió y se reintenta solo.",
	"queued": "Comprobante fiscal en emisión.",
	"issued": "",
	"rejected": "El comprobante fiscal fue rechazado: llame al Gerente.",
	"contingency": "Comprobante fiscal en contingencia: se emitirá en cuanto sea posible.",
}


# ── importes ─────────────────────────────────────────────────────────────────────────────────────────────────────
def dec(value) -> Decimal:
	return Decimal(str(value if value not in (None, "") else 0))


def money(value) -> str:
	return str(dec(value).quantize(CENT, rounding=ROUND_HALF_UP))


def fx_text(value) -> str:
	rate = dec(value).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
	if rate <= 0:
		raise ValueError("el tipo de cambio tiene que ser mayor que cero")
	return format(rate.normalize(), "f")


def _rate_key(rate) -> str:
	return format(dec(rate).normalize(), "f")


# ── el documento (D-HR-74: manda el país del documento) ─────────────────────────────────────────────────────────────
# El país del documento lo dice recepción (HR-447): «cédula» también se llama la de Paraguay, Chile o Bolivia. Solo si no
# escribió ninguno, la «National ID» (la cédula en el paquete de Uruguay) es uruguaya y el RG, brasileño; los demás tipos no
# dicen de dónde son.
DEFAULT_DOCUMENT_COUNTRY = {"National ID": HOME_COUNTRY, "RG": "BR"}


def document_country(id_type: str | None, country: str | None, nationality: str | None = None,
                     declared: str | None = None) -> str | None:
	"""El país (ISO) que emitió el documento del huésped: el que indicó recepción (`Guest.uy_document_country`) y, sin
	él, el del tipo si el tipo lo dice y nada lo contradice: con otra nacionalidad (ISO), o si al reservar declaró que su
	documento es extranjero, una «cédula» puede ser la suya o la uruguaya, y se pregunta. Nunca el de residencia. None si
	no se sabe: el check-in lo pide."""
	written = (country or "").strip().upper()
	if written:
		return written
	usual = DEFAULT_DOCUMENT_COUNTRY.get(id_type or "")
	if usual and nationality and nationality != usual:
		return None
	foreign = bool((declared or "").strip()) and declared.strip() != DECLARED_RESIDENT
	return None if usual == HOME_COUNTRY and foreign else usual


def document(id_type: str | None, id_number: str | None, country: str | None) -> dict | None:
	"""El documento del huésped en el formato del CFE, o None sin número o sin país. `country`: el país del documento
	que indicó recepción (`document_country`)."""
	number = (id_number or "").strip()[:40]
	country = document_country(id_type, country)
	if not number or not country:
		return None
	return {"doc_type": doc_type(id_type, country), "country": country, "doc_number": number}


def doc_type(id_type: str | None, country: str) -> str:
	"""El tipo de documento de la DGI, por el tipo y por el país que lo emitió: la cédula («ci») solo si es de Uruguay, el
	DNI solo si es de AR, BR, CL o PY (tipo 6; también la cédula o el RG de esos países), el pasaporte, u otro."""
	if id_type == "Passport":
		return "passport"
	if id_type in ("National ID", "DNI") and country == HOME_COUNTRY:
		return "ci"
	return "dni" if id_type in ("National ID", "DNI", "RG") and country in DNI_COUNTRIES else "other"


class ResidenceMissing(ValueError):
	"""Sin el país del documento del huésped no se factura (HR-304, HR-346): nunca se supone."""


# lo que el huésped declaró al reservar (kamra_uy.pure.uy_tax.RESIDENT; el valor del campo uy_declared_residence). El
# valor guardado no cambió con D-HR-74: «Reside en Uruguay» quiere decir «documento uruguayo» (HR-350, HR-346)
DECLARED_RESIDENT = "Reside en Uruguay"


def invoice_residence(country: str | None, declared: str | None) -> str | None:
	"""El país de residencia (ISO) del huésped o, sin él, Uruguay si declaró al reservar que reside allí. Ya no decide
	el IVA (D-HR-74: manda `document_country`); se manda a determineIva como dato."""
	country = (country or "").strip().upper()
	if country:
		return country
	return HOME_COUNTRY if (declared or "").strip() == DECLARED_RESIDENT else None


def guest_facts(doc_country: str | None, id_type: str | None, copy_on_file: bool,
                residence: str | None = None) -> dict:
	"""`guest` de determineIva: el documento (su tipo, su país y si su copia está en el archivo) y, como dato, la
	residencia. Sin el país del documento, ResidenceMissing: nunca se supone (HR-304)."""
	country = document_country(id_type, doc_country)
	if not country:
		raise ResidenceMissing("sin país del documento")
	doc = {"country": country, "copy_on_file": bool(copy_on_file)}
	if id_type:
		doc = {"type": doc_type(id_type, country), **doc}
	guest = {"document": doc}
	residence = (residence or "").strip().upper()
	if residence:
		guest["residence_country"] = residence
	return guest


# lo que el huésped declaró al reservar frente al documento del check-in (D-HR-47: se cobra o se devuelve la diferencia)
def declared_mismatch(declared: str | None, doc_country: str | None) -> str | None:
	"""«collect» si declaró documento extranjero y el del check-in es uruguayo (paga el IVA que no pagó), «refund» si
	declaró documento uruguayo y es extranjero, None si coinciden o no hay declaración."""
	if not declared or not doc_country:
		return None
	said_home = declared.strip() == DECLARED_RESIDENT
	is_home = doc_country.strip().upper() == HOME_COUNTRY
	if said_home == is_home:
		return None
	return "collect" if is_home else "refund"


# ── el anexo de huéspedes (D-HR-74, pregunta 5; Decreto 220/998, art. 34, num. 14, lit. c) ─────────────────────────
# la categoría que da determineIva a la exportación (`tax_category`; iva-rules.uy.yaml): Kamra la guarda en sus líneas y
# no la manda en las del CFE, que core deduce de la regla
EXPORT_CATEGORY = "export_and_assimilated"
# lo que Kamra guarda de cada línea y no va en la petición del CFE (CfeLine no lo admite)
KAMRA_ONLY = ("source_amount", "tax_category")


def annex_entry(name: str | None, nationality: str | None, doc: dict | None) -> dict | None:
	"""Un huésped del anexo (`guests_annex`): nombre, nacionalidad y documento. Solo los de documento extranjero; sin
	nombre o sin documento, None. Sin nacionalidad reconocible, la del país del documento (que es quien lo emitió)."""
	name = (name or "").strip()[:150]
	if not name or not doc or doc["country"] == HOME_COUNTRY:
		return None
	return {"name": name, "nationality": (nationality or "").strip().upper() or doc["country"],
	        "country": doc["country"], "doc_type": doc["doc_type"], "doc_number": doc["doc_number"]}


# la nacionalidad que guarda Kamra es un texto: el gentilicio de su lista («Argentine», «Uruguayan»: nationalities.py,
# HR-433), el nombre de un país o el código de 3 letras que lee el escaneo del pasaporte (kamra.id_scan, ICAO 9303).
# Los de 3 letras del mercado del hotel; uno que no está aquí toma el país del documento (annex_entry)
ISO3 = {"URY": "UY", "ARG": "AR", "BRA": "BR", "CHL": "CL", "PRY": "PY", "BOL": "BO", "PER": "PE", "COL": "CO",
        "VEN": "VE", "ECU": "EC", "MEX": "MX", "CRI": "CR", "PAN": "PA", "CUB": "CU", "DOM": "DO", "USA": "US",
        "CAN": "CA", "ESP": "ES", "PRT": "PT", "ITA": "IT", "FRA": "FR", "D": "DE", "DEU": "DE", "GBR": "GB",
        "IRL": "IE", "CHE": "CH", "AUT": "AT", "NLD": "NL", "BEL": "BE", "LUX": "LU", "DNK": "DK", "SWE": "SE",
        "NOR": "NO", "FIN": "FI", "POL": "PL", "CZE": "CZ", "HUN": "HU", "GRC": "GR", "RUS": "RU", "UKR": "UA",
        "ISR": "IL", "TUR": "TR", "CHN": "CN", "JPN": "JP", "KOR": "KR", "IND": "IN", "AUS": "AU", "NZL": "NZ",
        "ZAF": "ZA"}


# el gentilicio, sin mirar mayúsculas: lo tecleado fuera de la lista lo guarda Kamra tal cual
DEMONYM_CODES = {demonym.casefold(): code for demonym, code in DEMONYMS.items()}
DEMONYM_OF = {code: demonym for demonym, code in DEMONYMS.items()}  # al revés: la nacionalidad del país del documento


def nationality_code(value: str | None, home_demonym: str, codes: set[str], names: dict[str, str]) -> str | None:
	"""El país (ISO) de una nacionalidad de Kamra, o None: el gentilicio de casa, un ISO de 2 o de 3 letras, un
	gentilicio de la lista de Kamra o el nombre de un país. `codes`: los ISO de 2 letras que existen; `names`: {nombre
	del país en minúsculas: ISO}."""
	value = (value or "").strip()
	if not value:
		return None
	if value == home_demonym:
		return HOME_COUNTRY
	if len(value) == 2 and value.upper() in codes:
		return value.upper()
	return ISO3.get(value.upper()) or DEMONYM_CODES.get(value.casefold()) or names.get(value.lower())


def needs_annex(buyer_block: dict, lines: list[dict]) -> bool:
	"""El anexo va en la factura a una empresa (RUT) que lleva noches de exportación."""
	return buyer_block.get("type") == "rut" and any(ln.get("tax_category") == EXPORT_CATEGORY for ln in lines)


def kind_for(charge_type: str | None) -> str:
	if charge_type in ROOM_KINDS:
		return "room"
	if charge_type in FNB_KINDS:
		return "fnb"
	return "service"


def _positive_payments(payments: list[dict]) -> list[dict]:
	return [p for p in payments or [] if dec(p.get("amount")) > 0]


def determine_request(property_code: str, lines: list[dict], currency: str, guest: dict, payments: list[dict],
                      buyer_type: str = "consumer", mintur_agency_until: str | None = None) -> dict:
	"""El cuerpo de /v1/fiscal/iva/determine. `mintur_agency_until` (AAAA-MM-DD, kamra_uy.fiscal.agency) solo con un
	comprador con RUT: la agencia de viajes con su constancia del MINTUR vigente hasta esa fecha (HR-236)."""
	body = {
		"property": property_code,
		"lines": [{"line_id": ln["line_id"], "kind": ln["kind"], "amount": money(ln["amount"]), "currency": currency,
		           "date": ln["date"]} for ln in lines],
		"guest": guest,
		"billed_to": "guest_account",
		"buyer": {"type": buyer_type},
	}
	if buyer_type == "rut" and mintur_agency_until:
		body["buyer"]["mintur_agency"] = {"constancia_valid_until": mintur_agency_until}
	paid = _positive_payments(payments)
	if paid:
		body["payments"] = [{"mode": p["mode"], "amount": money(p["amount"]), "currency": currency} for p in paid]
	return body


def with_rates(lines: list[dict], determined: dict) -> list[dict]:
	"""Las líneas con la tasa, el motivo y la regla que decidió el motor."""
	by_id = {d["line_id"]: d for d in determined.get("lines") or []}
	out = []
	for ln in lines:
		d = by_id.get(ln["line_id"])
		if d is None:
			raise ValueError(f"el motor de IVA no contestó la línea {ln['line_id']}")
		row = {**ln, "rate": str(d["rate"]), "reason_code": d["reason_code"], "rule_id": d.get("rule_id"),
		       "pending_accountant": bool(d.get("pending_accountant"))}
		if d.get("tax_category"):
			row["tax_category"] = d["tax_category"]
		if d.get("rebate"):
			row["rebate"] = d["rebate"]
		out.append(row)
	return out


def room_rate_by_date(lines: list[dict]) -> dict[str, Decimal]:
	return {ln["date"]: dec(ln["rate"]) for ln in lines if ln.get("kind") == "room"}


# ── conciliación ─────────────────────────────────────────────────────────────────────────────────────────────────
def _source(line: dict, invoiced: Decimal) -> Decimal:
	"""Lo que la línea es en la moneda de la reserva: `source_amount` si la factura va en otra moneda (HR-316); si no,
	lo mismo que en la factura."""
	return dec(line["source_amount"]) if line.get("source_amount") not in (None, "") else invoiced


def coverage(originals: list[dict], credits: list[dict]) -> list[dict]:
	"""Lo que sigue cubierto de cada línea de los CFE originales, descontadas sus notas de crédito (una sin líneas es
	total). Cada entrada: {row, line_id, rate, amount}, con `amount` en la moneda de la reserva (la que se concilia);
	si el CFE va en otra moneda (HR-316), también `invoice_amount`, lo que queda en la del CFE. Las líneas de un
	descuento van en negativo: lo cubierto es el neto (HR-448), y de un CFE del que ya se devolvió el neto de una tasa no
	queda nada de esa tasa."""
	left: dict[tuple[str, str], list[Decimal]] = {}
	meta: dict[tuple[str, str], str] = {}
	for o in originals:
		for ln in o.get("lines") or []:
			key = (o["row"], ln["line_id"])
			invoiced = dec(ln.get("unit_amount")) * dec(ln.get("quantity") or 1)
			left[key] = [_source(ln, invoiced), invoiced]
			meta[key] = str(ln["rate"])
	for c in credits:
		if c.get("lines") is None:
			for key in left:
				if key[0] == c["references"]:
					left[key] = [Decimal(0), Decimal(0)]
			continue
		for ln in c["lines"]:
			key = (c["references"], ln["line_id"])
			if key in left:
				given = dec(ln.get("amount"))
				left[key][0] -= _source(ln, given)
				left[key][1] -= given
	net: dict[tuple[str, str], Decimal] = {}
	for k, (source, _invoiced) in left.items():
		of = (k[0], _rate_key(meta[k]))
		net[of] = net.get(of, Decimal(0)) + source
	out = []
	for k, (source, invoiced) in left.items():
		if abs(source) <= TOLERANCE or net[(k[0], _rate_key(meta[k]))] <= TOLERANCE:
			continue
		entry = {"row": k[0], "line_id": k[1], "rate": meta[k], "amount": money(source)}
		if money(invoiced) != money(source):
			entry["invoice_amount"] = money(invoiced)
		out.append(entry)
	return out


def _credit_line(covered_line: dict, take: Decimal) -> dict:
	"""Lo que se devuelve de una línea cubierta: `take` en la moneda de la reserva y, si el CFE va en otra, en la suya,
	a la misma proporción con que se convirtió esa línea (y lo que queda entero si se devuelve entera)."""
	source = dec(covered_line["amount"])
	if covered_line.get("invoice_amount") in (None, ""):
		return {"line_id": covered_line["line_id"], "amount": money(take)}
	invoiced = dec(covered_line["invoice_amount"])
	given = invoiced if source - take <= TOLERANCE else min(invoiced, dec(money(take * invoiced / source)))
	return {"line_id": covered_line["line_id"], "amount": money(given), "source_amount": money(take)}


def _cfe_line(line_id: str, description: str, amount, src: dict) -> dict:
	out = {"line_id": line_id, "description": (description or ADJUSTMENT_TEXT)[:250], "quantity": "1",
	       "unit_amount": money(amount), "rate": src["rate"], "reason_code": src["reason_code"],
	       "rule_id": src.get("rule_id")}
	if out["rule_id"] is None:
		del out["rule_id"]
	if src.get("rebate"):
		out["rebate"] = src["rebate"]
	if src.get("tax_category"):
		out["tax_category"] = src["tax_category"]
	return out


def _gross(net: Decimal, rate: str) -> Decimal:
	"""El neto con su IVA redondeado al céntimo, como core lo pone en un CFE (computeTotals: el IVA de cada tasa, una
	vez por comprobante)."""
	return net + dec(money(net * dec(rate) / 100))


def _credit_keeps_the_cent(want_total: Decimal, have: list[dict], credited: dict[str, Decimal], rate: str) -> bool:
	"""Si lo que queda facturado a una tasa tras devolver `credited` ({fila: neto}) es, con su IVA, lo que la cuenta
	cobra por `want_total`. El IVA se redondea en cada comprobante: el de la factura menos el de la nota de crédito puede
	dar un céntimo menos o más que el del neto que queda (290,00 − 193,34 = 96,66, y la cuenta cobra 96,67)."""
	net: dict[str, Decimal] = {}
	for ln in have:
		net[ln["row"]] = net.get(ln["row"], Decimal(0)) + dec(ln["amount"])
	left = sum((_gross(n, rate) for n in net.values()), Decimal(0)) - sum(
		(_gross(c, rate) for c in credited.values()), Decimal(0))
	return abs(left - _gross(want_total, rate)) < TOLERANCE


def reconcile(desired: list[dict], covered: list[dict], reissue: bool = False) -> dict:
	"""{"supplement": líneas para un CFE nuevo, "credits": [{row, lines: [{line_id, amount}]}] para notas de crédito}.

	Tasa a tasa: sin nada cubierto, la estancia va línea a línea; con algo cubierto, lo que no es de la estancia y
	ningún CFE cubre (un consumo cargado en la cuenta, HR-448d) va con su texto, y el resto de la diferencia, en una línea
	de ajuste o se devuelve desde las últimas líneas cubiertas hacia atrás, nunca de una línea de descuento ni más que el
	neto de su CFE. Menos de medio centavo no cuenta.

	`reissue` (las notas de crédito se emiten, HR-448e): si lo devuelto dejaría facturado un céntimo más o menos que lo
	que la cuenta cobra (el IVA redondeado en cada CFE), se devuelve entero lo cubierto a esa tasa y lo que debe quedar
	sale otra vez línea a línea, con su IVA redondeado una sola vez, como la cuenta. No con un descuento ni en otra
	moneda: ahí, como antes."""
	billed = {ln["line_id"] for ln in covered}
	rates: list[str] = []
	for ln in [*desired, *covered]:
		key = _rate_key(ln["rate"])
		if key not in rates:
			rates.append(key)
	supplement: list[dict] = []
	credit_lines: dict[str, list[dict]] = {}
	for key in rates:
		want = [ln for ln in desired if _rate_key(ln["rate"]) == key]
		have = [ln for ln in covered if _rate_key(ln["rate"]) == key]
		want_total = sum((dec(ln["amount"]) for ln in want), Decimal(0))
		have_total = sum((dec(ln["amount"]) for ln in have), Decimal(0))
		diff = want_total - have_total
		if abs(have_total) <= TOLERANCE:
			supplement += [_cfe_line(ln["line_id"], ln.get("description"), ln["amount"], ln) for ln in want]
			continue
		extras = [ln for ln in want if ln.get("kind") not in (None, "room") and ln["line_id"] not in billed
		          and dec(ln["amount"]) > TOLERANCE]
		supplement += [_cfe_line(ln["line_id"], ln.get("description"), ln["amount"], ln) for ln in extras]
		diff -= sum((dec(ln["amount"]) for ln in extras), Decimal(0))
		if diff > TOLERANCE:
			supplement.append(_cfe_line(f"adj-{key}-{len(supplement) + 1}", ADJUSTMENT_TEXT, diff, want[0]))
		elif diff < -TOLERANCE:
			owed = -diff
			net: dict[str, Decimal] = {}
			invoiced: dict[str, Decimal] = {}
			for ln in have:
				net[ln["row"]] = net.get(ln["row"], Decimal(0)) + dec(ln["amount"])
				invoiced[ln["row"]] = invoiced.get(ln["row"], Decimal(0)) + dec(ln.get("invoice_amount") or ln["amount"])
			discounted = {ln["row"] for ln in have if dec(ln["amount"]) < 0}
			mine: dict[str, list[dict]] = {}
			credited: dict[str, Decimal] = {}
			for ln in reversed(have):
				row = ln["row"]
				take = min(owed, dec(ln["amount"]), net[row])
				if take <= TOLERANCE:
					continue
				line = _credit_line(ln, take)
				owed, net[row] = owed - take, net[row] - take
				credited[row] = credited.get(row, Decimal(0)) + take
				if row in discounted and "source_amount" in line and net[row] <= TOLERANCE:
					# en otra moneda, el neto entero: lo que quedaba en la del CFE, sin el céntimo de la conversión
					line["amount"] = money(min(invoiced[row], dec(ln["invoice_amount"])))
				invoiced[row] -= dec(line["amount"])
				mine.setdefault(row, []).append(line)
			if reissue and not discounted and not any(ln.get("invoice_amount") for ln in have) \
					and not _credit_keeps_the_cent(want_total, have, credited, want[0]["rate"] if want else key):
				mine = {}
				for ln in have:
					mine.setdefault(ln["row"], []).append({"line_id": ln["line_id"], "amount": ln["amount"]})
				supplement += [_cfe_line(ln["line_id"], ln.get("description"), ln["amount"], ln)
				               for ln in want if ln not in extras]
			for row, lines in mine.items():
				credit_lines.setdefault(row, []).extend(lines)
	return {"supplement": supplement, "credits": [{"row": row, "lines": lines} for row, lines in credit_lines.items()]}


def charge_text(charge_type: str | None, description: str | None, day: str, posted_by_kamra: bool) -> str:
	"""Cómo se llama en el comprobante un cargo de la cuenta: en español y con su fecha, igual que la estancia del
	check-in (HR-460). Kamra describe en inglés lo que carga él («Room 129 · TRIPLE»); lo que escribió recepción va como lo
	escribió."""
	shown, written = _day_text(day), (description or "").strip()
	if charge_type == "Rate Adjustment" and (posted_by_kamra or not written):
		return texts.ADJUSTED_NIGHT.format(date=shown)
	if charge_type == "Room" and (posted_by_kamra or not written or re.match(r"Room \S* · ", written)):
		parts = written.split(" · ")
		return texts.NIGHT.format(date=shown, room_type=parts[1] if len(parts) > 1 else "").rstrip(" ·")
	if charge_type in ("Extra Guests", "Meal Plan"):
		return (texts.EXTRA_GUESTS if charge_type == "Extra Guests" else texts.MEAL_PLAN).format(date=shown)
	if posted_by_kamra or not written or written == charge_type:
		written = texts.CHARGES.get(charge_type or "", written or ADJUSTMENT_TEXT)
	return texts.WITH_DATE.format(what=written, date=shown)


# ── petición de CFE ──────────────────────────────────────────────────────────────────────────────────────────────
RUT_WEIGHTS = (4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2)


def valid_rut(digits: str) -> bool:
	if not re.fullmatch(r"\d{12}", digits or ""):
		return False
	check = 11 - sum(int(d) * w for d, w in zip(digits[:11], RUT_WEIGHTS, strict=True)) % 11
	check = 0 if check == 11 else check
	return check != 10 and check == int(digits[11])


def buyer(name: str | None, doc: dict | None, rut: str | None = None) -> dict:
	"""El receptor: e-Factura para una empresa con RUT válido; si no, consumidor final, con su documento si lo hay."""
	name = (name or "").strip()[:150] or CONSUMER_NAME
	digits = re.sub(r"\D", "", rut or "")
	if valid_rut(digits):
		return {"type": "rut", "name": name, "rut": digits}
	out = {"type": "consumer", "name": name}
	if doc:
		out.update(country=doc["country"], doc_type=doc["doc_type"], doc_number=doc["doc_number"])
	return out


def other_buyer(was: dict, now: dict) -> bool:
	"""Si un comprobante que salió a `was` no vale para `now`: entre el huésped y una empresa con RUT, entre dos RUT, o con
	otro documento del huésped (HR-447, HR-460). Al huésped sin documento, en cualquiera de los dos, vale."""
	if "rut" in (was.get("type"), now.get("type")):
		return bool(was) and (was.get("type"), was.get("rut")) != (now.get("type"), now.get("rut"))
	if not was.get("doc_number") or not now.get("doc_number"):
		return False
	return any(was.get(k) != now.get(k) for k in ("doc_type", "country", "doc_number"))


def cfe_request(property_code: str, folio: str, reference_number: str, buyer_block: dict, currency: str, fx: str,
                lines: list[dict], payments: list[dict], rules_version: str | None,
                annex: list[dict] | None = None) -> dict:
	body = {
		"property": property_code,
		"folio": folio,
		"invoice_number": reference_number,
		"buyer": buyer_block,
		"currency": currency,
		"fx_rate": fx,
		"lines": [{k: v for k, v in ln.items() if k not in KAMRA_ONLY} for ln in lines],
		"payments": [{"mode": p["mode"], "amount": money(p["amount"])} for p in _positive_payments(payments)],
		"prices_include_iva": False,
	}
	if rules_version:
		body["rules_version"] = rules_version
	if annex and needs_annex(buyer_block, lines):
		body["guests_annex"] = annex[:200]
	return body


# ── lo que core no emite en un solo comprobante (HR-345: 422 `split_required` en /body/lines) ──────────────────────────
SPLIT_REASON = "split_required"


def split_parts(errors: list | None) -> list[dict] | None:
	"""Las partes de un 422 `split_required` de createCfe ([{type, line_ids}], dos o más), o None si el error es otro."""
	for e in errors or []:
		if isinstance(e, dict) and e.get("reason") == SPLIT_REASON and len(e.get("parts") or []) >= 2:
			return [{"type": p.get("type"), "line_ids": list(p.get("line_ids") or [])} for p in e["parts"]]
	return None


def _share(payments: list[dict], weight: Decimal, total: Decimal, last: bool, given: dict[int, Decimal]) -> list[dict]:
	"""Lo de cada medio de pago que le toca a una parte, cuadrado en las dos direcciones. Una parte que no es la última
	se lleva lo cobrado por `weight` (su total con IVA) sobre `total` (el de todas), al centavo: cada medio, su
	proporción, y el último medio, lo que falta para ese importe exacto. La última se lleva, medio a medio, lo que
	queda de cada uno. Así cada CFE suma justo lo suyo (cobrado el total, su total: `formaPago` contado sin tolerancia
	en Gsoft) y cada medio suma lo cobrado con él. Un importe negativo (un medio de unos centavos) → ValueError."""
	amounts: list[Decimal] = []
	if last:
		amounts = [dec(p["amount"]) - given.get(i, Decimal(0)) for i, p in enumerate(payments)]
	elif payments:
		ratio = weight / total if total else Decimal(0)
		target = dec(money(sum((dec(p["amount"]) for p in payments), Decimal(0)) * ratio))
		amounts = [dec(money(dec(p["amount"]) * ratio)) for p in payments[:-1]]
		amounts.append(target - sum(amounts, Decimal(0)))
	if any(a < 0 for a in amounts):
		raise ValueError("el reparto de los pagos entre las partes del CFE deja un importe negativo")
	out = []
	for i, (p, amount) in enumerate(zip(payments, amounts, strict=True)):
		given[i] = given.get(i, Decimal(0)) + amount
		if amount > 0:
			out.append({**p, "amount": money(amount)})
	return out


def split_request(body: dict, lines: list[dict], parts: list[dict]) -> list[dict]:
	"""Cada parte de un CFE que core pide partir: {"lines": las líneas guardadas (con `source_amount`), "body": la
	petición sin `invoice_number`}. Cada línea va en una sola parte y todas en alguna (si no, ValueError: core contestó
	con otras líneas); los pagos se reparten en proporción al total CON IVA de cada parte (el que core pone en su CFE),
	con el redondeo en la última: cobrado el total, cada CFE lleva pagado justo su total."""
	by_id = {ln["line_id"]: ln for ln in lines}
	wanted = [lid for p in parts for lid in p["line_ids"]]
	if sorted(wanted) != sorted(by_id):
		raise ValueError("core pidió partir el CFE con otras líneas que las que se le mandaron")
	sent = {ln["line_id"]: ln for ln in body["lines"]}

	def gross(part_lines: list[dict]) -> Decimal:
		# Como core (fiscal/cfe/compute.ts, computeTotals): el neto de cada línea al centavo y el IVA de cada tasa
		# sobre la suma de sus netos, al centavo, con el medio centavo hacia arriba. Con `prices_include_iva` el
		# importe ya lo lleva dentro.
		nets = [dec(money(dec(ln["unit_amount"]) * dec(ln.get("quantity") or 1))) for ln in part_lines]
		if body.get("prices_include_iva"):
			return sum(nets, Decimal(0))
		by_rate: dict[str, Decimal] = {}
		for ln, net in zip(part_lines, nets, strict=True):
			by_rate[_rate_key(ln["rate"])] = by_rate.get(_rate_key(ln["rate"]), Decimal(0)) + net
		return sum((net + dec(money(net * dec(rate) / 100)) for rate, net in by_rate.items()), Decimal(0))

	weights = [gross([sent[lid] for lid in part["line_ids"]]) for part in parts]
	total = sum(weights, Decimal(0))
	given: dict[int, Decimal] = {}
	out = []
	for n, part in enumerate(parts):
		part_lines = [sent[lid] for lid in part["line_ids"]]
		piece = {**body, "lines": part_lines,
		         "payments": _share(body.get("payments") or [], weights[n], total, n == len(parts) - 1, given)}
		piece.pop("invoice_number", None)
		if "guests_annex" in body and not needs_annex(body["buyer"], [by_id[lid] for lid in part["line_ids"]]):
			piece.pop("guests_annex")
		out.append({"lines": [by_id[lid] for lid in part["line_ids"]], "body": piece})
	return out


# ── la moneda de la factura (HR-316, D-HR-57 y D-HR-60) ─────────────────────────────────────────────────────────
# Los precios van siempre en la moneda de la reserva (dólares: la tarifa, la web, la reserva y lo que cotiza
# recepción); solo la factura puede ir en la otra. Recepción la elige antes del check-in, que es cuando sale el CFE
# (D-HR-32). La conversión usa la cotización fiscal del BCU (kamra_uy.fiscal.fx, HR-348): el dólar interbancario
# comprador billete del día hábil anterior, el que toma Gsoft (D-HR-74, pregunta 7). Nunca el Exchange Rate de la caja.
INVOICE_CURRENCIES = ("USD", "UYU")
CURRENCY_TITLE = "Moneda de la factura"
CURRENCY_LABELS = {"USD": "Dólares (USD)", "UYU": "Pesos uruguayos (UYU)"}
PROPOSED_USD = "Se propone en dólares: el check-in cae en la alta temporada (del 16 de noviembre al domingo de Turismo)."
PROPOSED_UYU = "Se propone en pesos: el check-in cae fuera de la alta temporada."
FX_NOTE = "El CFE lleva la cotización del BCU del {day}: 1 {currency} = {rate} UYU."
CONVERTED_NOTE = "Los importes se convierten de {source} con la cotización del BCU del {day}: 1 USD = {rate} UYU."
FX_LINE = "Tipo de cambio: 1 {currency} = {rate} UYU"
CONVERTED_LINE = "Convertido de {source}: 1 USD = {rate} UYU"


def _day(value) -> date:
	return value if isinstance(value, date) else date.fromisoformat(str(value)[:10])


def proposed_currency(check_in) -> str:
	"""Lo que se le propone a recepción: dólares si el check-in cae en la alta temporada (del 16 de noviembre al
	domingo de Turismo, los dos inclusive: kamra_uy.pure.turismo), pesos el resto del año."""
	return "USD" if turismo.en_alta_temporada(_day(check_in)) else "UYU"


def conversion(fx_source, fx_invoice) -> Decimal:
	"""Unidades de la moneda de la factura por unidad de la de la reserva, con los tipos de cambio a pesos de las dos
	(los mismos, a 6 decimales, que lleva el CFE): 40,123 de dólares a pesos; 1/40,123 de pesos a dólares."""
	return dec(fx_source) / dec(fx_invoice)


def convert_lines(lines: list[dict], rate: Decimal) -> list[dict]:
	"""Las líneas del CFE en la moneda de la factura, línea a línea al centavo. Cada una guarda en `source_amount` lo
	que era en la de la reserva (con eso se concilia). En la misma moneda, las líneas tal cual."""
	if rate == 1:
		return lines
	out = []
	for ln in lines:
		source = dec(ln["unit_amount"]) * dec(ln.get("quantity") or 1)
		out.append({**ln, "unit_amount": money(dec(ln["unit_amount"]) * rate), "source_amount": money(source)})
	return out


def convert_payments(payments: list[dict], rate: Decimal) -> list[dict]:
	if rate == 1:
		return payments
	return [{**p, "amount": money(dec(p.get("amount")) * rate)} for p in payments or []]


def credit_note_lines(lines: list[dict] | None) -> list[dict] | None:
	"""Lo que core recibe de cada línea de la nota de crédito: la línea y el importe en la moneda de su CFE."""
	if lines is None:
		return None
	return [{"line_id": ln["line_id"], "amount": ln["amount"]} for ln in lines]


def _rate_text(fx) -> str:
	return format(dec(fx).normalize(), "f").replace(".", ",")


def _day_text(value) -> str:
	return _day(value).strftime("%d-%m-%Y")


def currency_choice(home: str, check_in, fx, fx_day) -> dict:
	"""Lo que recepción ve en el check-in (kamra.localization, «the currency a stay is invoiced in»): las dos monedas,
	la propuesta y, en cada una, con qué cotización sale. `home`: la moneda de la reserva; `fx`: pesos por dólar (la
	cotización fiscal del BCU, fiscal.fx) y `fx_day`, su día; sin ella, que todavía no está y sale sola (nadie la teclea)."""
	proposed = proposed_currency(check_in)
	options = []
	for code in INVOICE_CURRENCIES:
		if not fx:
			note = texts.FX_PENDING
		elif code == home:
			note = FX_NOTE.format(currency=code, rate=_rate_text(fx), day=_day_text(fx_day)) if code != "UYU" else ""
		else:
			note = CONVERTED_NOTE.format(source=home, rate=_rate_text(fx), day=_day_text(fx_day))
		options.append({"code": code, "label": CURRENCY_LABELS[code], "note": note})
	return {"title": CURRENCY_TITLE, "text": PROPOSED_USD if proposed == "USD" else PROPOSED_UYU,
	        "options": options, "currency": proposed}


def fx_note(currency: str, source_currency: str | None, fx_rate, source_fx_rate) -> str:
	"""El tipo de cambio de un CFE, como lo escribe recepción en el portal: el del CFE si va en dólares; si va en pesos
	convertido de dólares, la cotización con que se convirtió (el CFE en pesos no lleva tipo de cambio)."""
	if currency and currency != "UYU" and fx_rate:
		return FX_LINE.format(currency=currency, rate=_rate_text(fx_rate))
	if source_currency and source_currency != currency and source_fx_rate:
		return CONVERTED_LINE.format(source=source_currency, rate=_rate_text(source_fx_rate))
	return ""


def reference(reservation: str, n: int) -> str:
	return f"{reservation}/{n}"


def idempotency_key(site: str, row: str) -> str:
	return f"kamra-uy-cfe:{site}:{row}"


# ── aviso cfe.updated ────────────────────────────────────────────────────────────────────────────────────────────
def parse_cfe_event(raw: bytes) -> dict:
	try:
		event = json.loads(raw)
	except (UnicodeDecodeError, ValueError):
		raise ValueError("el aviso no es JSON") from None
	if not isinstance(event, dict) or event.get("type") != "cfe.updated":
		raise ValueError("no es un aviso cfe.updated")
	for field in ("event_id", "property"):
		if not isinstance(event.get(field), str) or not event[field]:
			raise ValueError(f"al aviso le falta {field}")
	cfe = event.get("cfe")
	if not isinstance(cfe, dict) or not isinstance(cfe.get("cfe_id"), str) or cfe.get("status") not in CFE_STATUSES:
		raise ValueError("el aviso no trae un CFE válido")
	return event


def cfe_fields(cfe: dict) -> dict:
	"""Lo que Kamra guarda de un CFE de core (UY CFE)."""
	rng = cfe.get("cae_range") or {}
	err = cfe.get("error") or {}
	return {
		"core_cfe_id": cfe.get("cfe_id"),
		"core_status": cfe.get("status"),
		"cfe_type": cfe.get("type"),
		"serie": cfe.get("serie"),
		"number": cfe.get("number"),
		"cae": cfe.get("cae"),
		"cae_from": rng.get("from"),
		"cae_to": rng.get("to"),
		"cae_expires_on": cfe.get("cae_expires_on"),
		"security_code": cfe.get("security_code"),
		"qr_url": cfe.get("qr_url"),
		"dgi_status": cfe.get("dgi_status"),
		"issued_via": cfe.get("issued_via"),
		"issued_at": cfe.get("issued_at"),
		"contingency_since": cfe.get("contingency_since"),
		"overdue": bool(cfe.get("overdue")),
		"pending_accountant": bool(cfe.get("pending_accountant")),
		"total": cfe.get("total"),
		"currency": cfe.get("currency"),
		"error": f"{err.get('code')}: {err.get('message')}" if err else "",
		"core_updated_at": cfe.get("updated_at"),
	}


def _instant(value: str) -> datetime:
	return datetime.fromisoformat(value.replace("Z", "+00:00"))


def is_newer(new: str | None, old: str | None) -> bool:
	if not old:
		return True
	if not new:
		return False
	return _instant(new) > _instant(old)


def print_url(row: dict) -> str | None:
	"""La hoja impresa de un CFE (/factura, 72C), si lo emitió Gsoft. El apuntado a mano no la tiene: no tenemos sus datos."""
	if row.get("core_status") != "issued" or row.get("issued_via") != "provider" or not row.get("name"):
		return None
	return f"/factura?n={quote(row['name'], safe='')}"


# ── bloque impreso ───────────────────────────────────────────────────────────────────────────────────────────────
def print_block(fields: dict, issuer_rut: str | None) -> dict:
	"""Lo que la factura enseña del CFE: tipo, serie y número, código de seguridad, CAE, QR y la leyenda de la DGI.
	Sin CFE emitido todavía, el estado (pendiente, en cola o en contingencia) en lugar del número."""
	status = fields.get("core_status") or "pending"
	issued = status == "issued"
	cae = None
	if issued and fields.get("cae"):
		cae = {"number": fields["cae"], "from": fields.get("cae_from"), "to": fields.get("cae_to"),
		       "expires_on": fields.get("cae_expires_on")}
	return {
		"kind": "uy_cfe",
		"title": TYPE_TITLES.get(fields.get("cfe_type") or "", "CFE"),
		"status": status,
		"status_text": STATUS_TEXTS.get(status, ""),
		"contingency": status in ("pending", "contingency"),
		"serie": fields.get("serie") if issued else None,
		"number": fields.get("number") if issued else None,
		"security_code": fields.get("security_code") if issued else None,
		"qr_url": fields.get("qr_url") if issued else None,
		"pdf_url": print_url(fields),
		"cae": cae,
		"issuer_rut": issuer_rut,
		"verify_text": VERIFY_TEXT if issued else "",
	}


# ── el CFE en el folio de recepción (HR-307) ──────────────────────────────────────────────────────────────────────
# lo que el paquete de Uruguay da a kamra.localization.folio_fiscal_documents: la tarjeta del folio, abierto o
# cerrado (el CFE sale en el check-in), con los estados de Kamra: pending, contingency, issued y attention
DESK_TITLE = "Comprobante fiscal (CFE)"
PENDING_PAGE = "Facturas pendientes"
SERIE_NUMBER = "Serie {serie}, número {number}"
NEEDS_ATTENTION = "El comprobante fiscal quedó para revisar: llame al Gerente."
# en contingencia, recepción lee lo que se hace (respuesta del fundador, 23-11): esperar al proveedor
DESK_CONTINGENCY = "Comprobante fiscal pendiente: se emite cuando vuelva el proveedor de facturas."


def desk_state(row: dict) -> str:
	"""El estado de un CFE (UY CFE, sin las tareas) para recepción. Lo que no se conoce es «pending»: nunca «issued»."""
	if row.get("status") == "Needs attention":
		return "attention"
	if row.get("status") == "Sent":
		return {"issued": "issued", "contingency": "contingency", "rejected": "attention"}.get(
			row.get("core_status") or "", "pending")
	return "pending"


def stopped_text(row: dict) -> str:
	"""Lo que se lee de un CFE parado, que no sale sin que alguien lo mire."""
	return STATUS_TEXTS["rejected"] if row.get("core_status") == "rejected" else NEEDS_ATTENTION


def _desk_text(row: dict, state: str) -> str:
	if state == "attention":
		return stopped_text(row)
	if state == "pending":
		return STATUS_TEXTS["queued"] if row.get("status") == "Sent" else STATUS_TEXTS["pending"]
	if state == "contingency":
		way = pending_way(row)
		return DESK_CONTINGENCY if way == RETRY else way_text(way, admin=False)
	return STATUS_TEXTS.get(state, "")


def desk_block(rows: list[dict], tasks: list[dict], pending_url: str) -> dict | None:
	"""La tarjeta del CFE en el folio. `rows`: los UY CFE de la reserva (sin las tareas); `tasks`: sus tareas
	(Reconcile) que siguen «Pending» o «Needs attention». Sin nada de eso, None (no hay tarjeta). Mientras algo no esté
	emitido, el enlace a /facturas (`pending_url`), donde recepción lo registra o ve qué espera."""
	if not rows and not tasks:
		return None
	documents = []
	for row in rows:
		state = desk_state(row)
		issued = state == "issued"
		number = SERIE_NUMBER.format(serie=row["serie"], number=row["number"]) if (
			issued and row.get("serie") and row.get("number")) else None
		documents.append({
			"label": TYPE_TITLES.get(row.get("cfe_type") or "", texts.TYPE_PENDING),
			"state": state,
			"number": number,
			"text": "" if issued else _desk_text(row, state),
			"url": print_url(row) if issued else None,
			"date": invoice_date(row) if issued else None,
		})
	residence = next((t["error"] for t in tasks if t.get("error") in texts.WAITING_FOR_THE_DESK), "")
	states = {d["state"] for d in documents}
	if residence:
		state = "pending"
	elif "attention" in states or any(t.get("status") == "Needs attention" for t in tasks):
		state = "attention"
	elif "contingency" in states:
		state = "contingency"
	elif "pending" in states or tasks:
		state = "pending"
	else:
		state = "issued"
	# una tarea parada no se reintenta sola (HR-460)
	stopped = any(t.get("status") == "Needs attention" for t in tasks)
	return {
		"title": DESK_TITLE,
		"state": state,
		"text": "" if residence else NEEDS_ATTENTION if stopped else STATUS_TEXTS["pending"] if not documents else "",
		"notice": residence,
		"documents": documents,
		"link": None if state == "issued" else {"label": PENDING_PAGE, "url": pending_url},
	}


# ── las facturas pendientes que recepción registra a mano (HR-304) ─────────────────────────────────────────────────
# el código de cada tipo (Tabla A; services/core/config/cfe.uy.yaml: cfe_types y contingency_types): el electrónico y
# el de contingencia, los dos que admite manual-issue
TYPE_CODES = {"e-ticket": (101, 201), "nc-e-ticket": (102, 202), "e-factura": (111, 211), "nc-e-factura": (112, 212),
              "e-factura-exportacion": (121, 221), "nc-e-factura-exportacion": (122, 222)}
MANUAL_VIAS = ("portal", "paper")
# Uruguay no tiene horario de verano desde 2015: lo que recepción escribe es hora de Montevideo
MONTEVIDEO_OFFSET = "-03:00"


def invoice_of(row: dict) -> str:
	"""De qué es un CFE en el título de /facturas: el movimiento de Caja Mayor, la reserva, o los dos (72B)."""
	parts = ((row.get("movement"), "Caja Mayor {}"), (row.get("reservation"), "reserva {}"))
	return " · ".join(text.format(name) for name, text in parts if name)


def is_pending(row: dict) -> bool:
	"""Si un CFE (UY CFE, sin las tareas) sigue sin emitir: aún no llegó a core o core lo tiene en cola o en
	contingencia (sin Gsoft conectado, todos). Lo emitido, por el proveedor o a mano, y lo rechazado no."""
	if row.get("kind") == "Reconcile":
		return False
	if row.get("status") in ("Pending", "Needs attention"):
		return True
	return row.get("status") == "Sent" and row.get("core_status") in ("queued", "contingency")


# lo que recepción hace con un CFE sin emitir (71G)
RETRY, CALL, PORTAL, SEARCH = "retry", "call", "portal", "search"
# lo que lleva más de esto sin salir, aunque se siga reintentando, ya no se espera: se llama al Gerente (manual, hoja 18)
CALL_AFTER = timedelta(minutes=30)
# por qué espera, según el `error.code` de core (services/core/src/fiscal/cfe/texts.ts), que la fila guarda delante del
# mensaje (`cfe_fields`): sin proveedor, o con las reglas del contador sin confirmar, core no lo emite; si no supo si salió,
# solo vuelve a preguntar, y nunca lo emite otra vez; si el proveedor contestó un error que no es de los pasajeros (la
# cuenta, el CAE agotado, un código que no conocemos), lo sigue intentando, pero puede no arreglarse solo
WAITS_FOR = {"provider_not_configured": PORTAL, "rules_pending_accountant": PORTAL, "provider_ambiguous": SEARCH,
             "provider_error": CALL}


def pending_way(row: dict, now: datetime | None = None) -> str | None:
	"""Qué se hace con un CFE sin emitir: «retry», sale solo (core lo reintenta, o Kamra se lo vuelve a mandar), y hacerlo en
	el portal sería emitirlo dos veces; «call», igual, pero puede no arreglarse solo (lo contestó así el proveedor o, con
	`now`, se pidió hace más de `CALL_AFTER`): lo mira quien administra; «portal», no sale solo: se hace allí y se apunta su número; «search», no se sabe si
	salió: se busca en el portal. None si no espera (emitido, rechazado o parado)."""
	if not is_pending(row) or row.get("status") == "Needs attention":
		return None
	why = (row.get("error") or "").partition(":")[0] if row.get("status") == "Sent" else ""
	way = WAITS_FOR.get(why, RETRY)
	return CALL if way == RETRY and now and row.get("creation") and now - row["creation"] > CALL_AFTER else way


def way_text(way: str | None, admin: bool) -> str:
	"""Lo que se lee de un CFE sin emitir. Al portal va solo quien administra; recepción llama al Gerente."""
	return (texts.WAITING_ADMIN if admin else texts.WAITING_DESK).get(way or "", "")


def recordable(row: dict) -> bool:
	"""Si se le puede apuntar un número a mano: sigue sin emitir y core lo tiene (lo rechazado y lo que aún no llegó, no)."""
	return is_pending(row) and bool(row.get("core_cfe_id"))


def by_hand(row: dict) -> bool:
	"""Si el número de un CFE lo registró una persona (portal o papel): es el que se puede corregir (HR-460)."""
	return row.get("status") == "Sent" and row.get("core_status") == "issued" and row.get("issued_via") in MANUAL_VIAS


def credited_lines(note_lines: list[dict] | None, original_lines: list[dict]) -> list[dict]:
	"""Lo que hay que escribir en la nota de crédito, línea a línea: el concepto y la tasa, los de su factura, y lo que se
	devuelve (HR-460). Sin líneas, la nota es por la factura entera."""
	by_id = {ln["line_id"]: ln for ln in original_lines}
	if note_lines is None:
		note_lines = [{"line_id": ln["line_id"], "amount": money(dec(ln.get("unit_amount")) * dec(ln.get("quantity") or 1))}
		              for ln in original_lines]
	return [{"description": by_id.get(ln["line_id"], {}).get("description") or ADJUSTMENT_TEXT, "amount": ln.get("amount"),
	         "rate": by_id.get(ln["line_id"], {}).get("rate")} for ln in note_lines]


def corrects(original: dict) -> str:
	"""Qué factura corrige una nota de crédito, como se escribe en el portal: su tipo, serie, número y fecha; si aún no se
	registró, que hay que hacerla antes."""
	title = TYPE_TITLES.get(original.get("cfe_type") or "", texts.TYPE_PENDING)
	if not (original.get("core_status") == "issued" and original.get("number")):
		return texts.CORRECTS_PENDING.format(title=title, reference=original.get("reference_number") or "")
	number = f"{original.get('serie') or ''}-{original['number']}"
	dated = invoice_date(original)
	if not dated:
		return texts.CORRECTS.format(title=title, number=number)
	return texts.CORRECTS_OF.format(title=title, number=number, date=date.fromisoformat(dated).strftime("%d/%m/%Y"))


def _montevideo(value) -> datetime:
	"""La hora de Montevideo de un instante de core."""
	at = _instant(str(value))
	return at if at.tzinfo is None else at.astimezone(timezone(timedelta(hours=-3)))


def issued_local(value) -> str:
	"""Un instante de core como lo escribe recepción en /facturas (hora de Montevideo, `datetime-local`)."""
	return _montevideo(value).strftime("%Y-%m-%dT%H:%M") if value else ""


def invoice_date(row: dict) -> str | None:
	"""La fecha del comprobante (`AAAA-MM-DD`): la que se eligió al generarlo (112D), también mientras espera; sin elegir, o
	con el número del portal, el día en que se emitió."""
	if row.get("issue_date") and not by_hand(row):
		return str(row["issue_date"])
	return issued_local(row.get("issued_at"))[:10] or None


def type_codes(cfe_type: str | None) -> list[int]:
	"""Los códigos con que se puede registrar a mano un CFE de ese tipo; sin tipo (aún no lo eligió core), todos."""
	if cfe_type in TYPE_CODES:
		return list(TYPE_CODES[cfe_type])
	return [code for pair in TYPE_CODES.values() for code in pair]


def manual_issue(cfe_type: str | None, via: str, type_code, serie: str, number: str, issued_at: str,
                 note: str | None = None, correction_reason: str | None = None) -> dict:
	"""El cuerpo de manual-issue (recordManualCfe) con lo que recepción copia del portal o del papel, comprobado antes
	de mandarlo: ValueError con el motivo, en el español de recepción."""
	if via not in MANUAL_VIAS:
		raise ValueError("Indique si la factura se hizo en el portal o papel.")
	allowed = type_codes(cfe_type)
	try:
		code = int(str(type_code).strip())
	except ValueError:
		code = None
	if code not in allowed:
		raise ValueError(f"El tipo de comprobante tiene que ser {' o '.join(str(c) for c in allowed)}.")
	serie = (serie or "").strip().upper()
	if not re.fullmatch(r"[A-Z]{1,2}", serie):
		raise ValueError("La serie son una o dos letras, como la da el portal.")
	number = (number or "").strip()
	if not re.fullmatch(r"\d{1,7}", number):
		raise ValueError("El número son hasta 7 cifras, como lo da el portal.")
	issued = (issued_at or "").strip()
	if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", issued):
		issued += ":00" + MONTEVIDEO_OFFSET
	try:
		if "T" not in issued:
			raise ValueError(issued)
		_instant(issued)
	except ValueError:
		raise ValueError("Indique la fecha y la hora en que se emitió la factura.") from None
	body = {"via": via, "type_code": code, "serie": serie, "number": str(int(number)), "issued_at": issued}
	if (note or "").strip():
		body["note"] = note.strip()[:500]
	if (correction_reason or "").strip():
		body["correction_reason"] = correction_reason.strip()[:500]
	return body
