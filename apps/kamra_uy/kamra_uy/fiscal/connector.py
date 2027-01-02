"""El conector fiscal de Kamra con core (HR-28): IVA de la estancia y CFE en el check-in, ajuste al cerrar la cuenta y
nota de crédito al anularla.

Cuándo (D-HR-32: la factura sale en el CHECK-IN, por la estancia entera):
- `adjust_iva` (validate de la reserva en casa): pregunta a core qué IVA lleva cada noche (`determineIva`, con el
  documento, su país y si su copia está en el archivo: D-HR-74) y lo deja en `night_rates`, que es lo que Kamra cobra.
  Si core no contesta, el de las reglas de Kamra (events._iva_without_core), y el CFE lo vuelve a preguntar.
- `queue_task` (check-in, cierre de la cuenta, cuenta anulada, check-in deshecho): deja una tarea «Reconcile» en
  UY CFE dentro de la misma transacción y la encola tras el commit. Una tarea compara lo que debería estar facturado
  con lo que ya cubren los CFE y pide a core el CFE o la nota de crédito que falte (`model.reconcile`). Cada cargo
  cuenta para una sola reserva (`owner`): en un grupo, la noche que Kamra lleva al folio maestro es de su habitación, y
  al cerrar el maestro se concilia cada habitación con cargos en él (HR-362). Lo del maestro que no es de una
  habitación que se alojó es de su pagador (`group_payer`), aunque la ancla del maestro no se haya alojado (HR-375).
- `document_changed` (la foto, el número, el tipo o el país del documento de un huésped en casa, HR-447): el IVA de sus
  noches, también las ya cargadas en la cuenta, y una tarea «Document» que rehace la factura si el IVA cambió o si la
  del check-in quedó parada por el documento.
- `document_changed` también al cambiar la empresa de la reserva o su RUT, y si core no contestó al cambiar la estancia de
  un huésped en casa (HR-460; fiscal.events).
- `process_reservation` (cola, barrido de kamra_uy.fiscal.sync cada 5 minutos o recepción con «Reintentar»): procesa
  en orden las filas pendientes de una reserva. Core caído deja la fila «Pending» con su error, visible en el folio, y
  nada impide facturar ni cerrar la cuenta.

Credenciales: las del servicio de core de la propiedad, en su Payment Gateway Settings (HR-30: `key_id` = la propiedad
en core, `key_secret` = su clave con `fiscal:write`, `webhook_secret` = el secreto con que core firma los avisos).
"""

from __future__ import annotations

import json
import time
from decimal import ROUND_HALF_UP, Decimal

import frappe
from frappe.utils import add_days, getdate

from kamra.lost_race import no_way_back
from kamra_uy.core.client import CoreClient, CoreError, core_base_url
from kamra_uy.fiscal import agency, forfeit, model, texts
from kamra_uy.pure.uy_tax import CENT, discount_factor

DOCTYPE = "UY CFE"
COUNTRY = "Uruguay"
GATEWAY = "Mercado Pago"
CURRENCIES = ("UYU", "USD")
# el check-in espera a determineIva como mucho esto por intento (el cliente reintenta una vez)
INLINE_TIMEOUT = 4
JOB_TIMEOUT = 15
# Pedir un CFE: core retiene la respuesta mientras lo intenta en línea, hasta `inline_timeout_ms` (8 s en
# services/core/config/cfe.uy.yaml) por cada llamada al proveedor, y uno nuevo hace dos (pedir el número y mandarlo).
# Kamra espera la respuesta entera: si cortara antes, el reintento del cliente llevaría la misma clave mientras la
# primera sigue (409 `idempotency_in_progress`) y la fila quedaría sin el id del CFE que core sí creó (HR-554).
CFE_SEND_TIMEOUT = 20
# Si aun así core contesta que esa clave sigue en curso, se le vuelve a preguntar con la misma cada CFE_POLL s hasta
# que diga qué hizo. Todo, las preguntas incluidas, cabe en CFE_WAIT s (el movimiento está cerrado mientras tanto);
# después la fila queda «Pending» y la termina el barrido con la misma clave.
CFE_POLL = 1
CFE_WAIT = 30
# la pregunta más corta que vale la pena hacer dentro del plazo
CFE_MIN_ASK = 1
ROOM_CHARGES = ("Room", "Extra Guests", "Discount")
# lo que se cobra por noche, en la estancia (stay_lines) y en la cuenta: el descuento de la reserva se reparte entre
# esas noches (HR-235)
NIGHT_CHARGES = ("Room", "Extra Guests", "Meal Plan")
# de ellas, las que rebaja el descuento de la reserva (kamra.pricing.quote): los huéspedes adicionales, no
DISCOUNTED = ("Room", "Meal Plan")
# la corrección de una noche ya cargada (kamra.folio.post_rate_lines): es de la noche de su `stay_date`
RATE_ADJUSTMENT = "Rate Adjustment"
# las tareas que facturan la estancia entera, con el huésped en casa; las demás, lo que dicen las cuentas
STAY_TASKS = ("Check-in", "Document")
AT_HOME = ("Checked In", "Checked Out")  # ya manda el documento, no lo declarado al reservar
PHOTO_DELETED = "uy_photo_deleted"  # Reservation: un administrador eliminó la foto con el check-in ya hecho
# core no deja usar la clave (sin el permiso, o revocada): es la configuración, no el comprobante, y se reintenta
KEY_REFUSED = (401, 403)


def commit() -> None:
	"""Lo que core ya aceptó queda guardado aunque falle lo siguiente (no dentro de un test: lo deshace él)."""
	if not frappe.flags.in_test:
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- each CFE core accepted is kept even if a later one fails


class FiscalError(Exception):
	"""Algo que no se arregla reintentando sin que una persona lo mire (moneda, tipo de cambio, 4xx de core)."""


class ResidenceMissingError(FiscalError):
	"""Sin el país del documento del huésped no se factura (HR-304, HR-346): la fila espera, «Pending», hasta que
	recepción lo indique (fiscal.events.on_guest_update la vuelve a procesar). También la espera de la cotización
	(fx.FxPendingError) y la del número del documento (DocumentNumberMissingError)."""


class DocumentNumberMissingError(ResidenceMissingError):
	"""La exportación de un no residente sin el número de su documento: core no la emite (HR-447)."""


# ── propiedad y credenciales ─────────────────────────────────────────────────────────────────────────────────────
def is_uruguay(property: str | None) -> bool:
	from kamra.localization import property_country

	return bool(property) and property_country(property) == COUNTRY


def _session():
	"""La sesión HTTP del cliente (None: requests). Los tests la cambian por un core simulado."""
	return None


def client_for(property: str, timeout: float = JOB_TIMEOUT, *, only_asks: bool = False) -> tuple[str, CoreClient]:
	"""El cliente de core de la propiedad. `only_asks`: solo para `determineIva`, que en core es puro (calcula y contesta:
	ni escribe, ni factura, ni cobra), así que la petición de recepción que la base deshaga después puede repetirse.
	Con cualquier otra llamada ya no hay vuelta atrás."""
	name = frappe.db.get_value("Payment Gateway Settings", {"property": property, "gateway": GATEWAY})
	settings = frappe.get_doc("Payment Gateway Settings", name) if name else None
	key = settings.get_password("key_secret", raise_exception=False) if settings else None
	if not settings or not settings.key_id or not key:
		raise CoreError(None, "not_configured", texts.NOT_CONFIGURED)
	if not only_asks:
		no_way_back()  # lo que se le pida a core ya no se deshace: esa petición no se repite sola (HR-502)
	return settings.key_id, CoreClient(core_base_url(), key, timeout=timeout, session=_session())


# ── lo que se sabe del huésped ───────────────────────────────────────────────────────────────────────────────────
def _iso(country: str | None) -> str | None:
	code = frappe.db.get_value("Country", country, "code") if country else None
	return (code or "").strip().upper() or None


def _nationality(value: str | None) -> str | None:
	"""El país (ISO) de la nacionalidad que guarda Kamra (model.nationality_code), o None."""
	from kamra_uy.localization import uruguay

	value = (value or "").strip()
	codes, names = set(), {}
	if len(value) == 2 and frappe.db.exists("Country", {"code": value.lower()}):
		codes = {value.upper()}
	elif len(value) > 3 and value.casefold() not in model.DEMONYM_CODES:
		code = frappe.db.get_value("Country", value, "code")
		names = {value.lower(): code.upper()} if code else {}
	return model.nationality_code(value, uruguay.DEFAULT_NATIONALITY, codes, names)


def guest_document_country(g, res) -> str | None:
	"""El país (ISO) del documento del huésped de una reserva: su ficha (id_type, uy_document_country y nationality) y lo
	que declaró al reservar (booking.residence.FIELD)."""
	return model.document_country(g.get("id_type"), _iso(g.get("uy_document_country")), _nationality(g.get("nationality")),
	                              res.get("uy_declared_residence"))


def keep_document_country(res) -> None:
	"""Deja escrito en la ficha el país con que se decidió el IVA del check-in, también cuando se supuso (cédula sin país:
	Uruguay): con el huésped en casa ya no se deduce de su nacionalidad ni del tipo, y solo lo cambia recepción (HR-447).
	Sin ganchos: no cambia nada de lo ya decidido."""
	g = frappe.db.get_value("Guest", res.guest, ["id_type", "uy_document_country", "nationality"],
	                        as_dict=True) if res.get("guest") else None
	code = guest_document_country(g, res) if g else None
	name = frappe.db.get_value("Country", {"code": code.lower()}, "name") if code else None
	if not name:
		return
	values = {} if g.uy_document_country else {"uy_document_country": name}
	if not g.nationality and code in model.DEMONYM_OF:  # nadie la escribió: la del documento (HR-458)
		values["nationality"] = model.DEMONYM_OF[code]
	if values:
		frappe.db.set_value("Guest", res.guest, values, update_modified=False)


def _adult(occupant, adult_age: int) -> bool:
	age = occupant.age if occupant.age not in (None, "", 0) else occupant.guest_stated_age
	return not age or int(age) >= adult_age


def guests_annex(res, titular: dict) -> list[dict]:
	"""El anexo de huéspedes de la reserva (D-HR-74, pregunta 5): el titular y cada adulto que la comparte, solo los de
	documento extranjero. El IVA de la habitación va por el documento del titular (B, KICKOFF D-HR-74); la lista lleva
	a los demás. El país del documento de un acompañante (Stay Occupant no lo guarda) es el de su tipo o el de su
	nacionalidad: el pasaporte lo emite el país del que es."""
	from kamra.localization import adult_age, pack_for

	entries = [model.annex_entry(titular["name"], titular["nationality"], titular["doc"])]
	limit = adult_age(pack_for(res.property))
	for o in res.get("occupants") or []:
		if not _adult(o, limit):
			continue
		nationality = _nationality(o.nationality)
		entries.append(model.annex_entry(o.full_name, nationality, model.document(
			o.id_type, _full_number(o.id_number, res.get("name")), nationality)))
	out, seen = [], set()
	for e in entries:
		if e and (e["country"], e["doc_number"]) not in seen:
			seen.add((e["country"], e["doc_number"]))
			out.append(e)
	return out


def _invoiced(reservation: str | None, *fields: str) -> list:
	"""Los CFE de la reserva que valen (sin los rechazados ni los parados), del último al primero."""
	return _invoiced_each([reservation], *fields).get(reservation, []) if reservation else []


def _invoiced_each(reservations: list, *fields: str) -> dict[str, list]:
	"""`_invoiced` de varias reservas, en una sola consulta."""
	out = {}
	for r in frappe.get_all(DOCTYPE, filters={"reservation": ["in", reservations], "kind": "Original",
	                                          "status": ["in", ["Sent", "Pending"]]},
	                        fields=["reservation", "core_status", *fields], order_by="creation desc, name desc"):
		if r.core_status != "rejected":
			out.setdefault(r.reservation, []).append(r)
	return out


def document_copy(res, guest_file: str | None) -> str | None:
	"""La copia del documento del huésped: la de la reserva, si no se descartó, o la de su ficha. Es la que va unida a la
	factura del no residente (D-HR-74, pregunta 1), y la que ya llevó una factura de la reserva vale aunque Kamra la
	descarte después, a la salida («Verify & Discard»): lo facturado con ella no cambia (HR-447)."""
	if res.get("id_document") and not res.get("id_document_discarded"):
		return res.id_document
	if guest_file or not res.get("id_document_discarded"):
		return guest_file or None
	return next((r.document_copy for r in _invoiced(res.get("name"), "document_copy") if r.document_copy), None)


def has_copy(res, guest_file: str | None) -> bool:
	"""Si el huésped dio la copia de su documento: está, o la eliminó un administrador con el check-in ya hecho
	(booking.residence.photo_deleted). Quitarla no cambia lo cobrado ni lo facturado."""
	return bool(document_copy(res, guest_file) or (res.get("status") in AT_HOME and res.get(PHOTO_DELETED)))


def _full_number(number: str | None, reservation: str | None, invoices: list | None = None) -> str | None:
	"""El número del documento. Uno tapado («•••••3456», lo que deja «Verify & Discard» a la salida) no es un documento:
	el entero es el que ya llevó una factura de la reserva (`invoices`, si ya se leyeron); sin ella, None."""
	number = (number or "").strip()
	if "•" not in number:
		return number or None
	for row in _invoiced(reservation, "request_json") if invoices is None else invoices:
		request = json.loads(row.request_json or "{}")
		for party in (request.get("buyer") or {}, *(request.get("guests_annex") or [])):
			known = party.get("doc_number") or ""
			if len(known) == len(number) and known[-4:] == number[-4:]:
				return known
	return None


def guest_inputs(res) -> dict:
	"""guest (para determineIva), copy_on_file, buyer y el anexo de huéspedes (para el CFE), la copia del documento y,
	facturado a un RUT, hasta cuándo vale su constancia de agencia del MINTUR (`mintur_agency_until`, HR-236).
	Manda el país del documento (D-HR-74): el que indicó recepción (`Guest.uy_document_country`) o, sin él, el del tipo
	(model.document_country), nunca el de residencia, que va como dato. Sin él, ResidenceMissingError: nunca se
	supone (HR-304, HR-346)."""
	g = frappe._dict()
	if res.get("guest"):
		g = frappe.db.get_value("Guest", res.guest, ["full_name", "id_type", "id_number", "residence_country",
		                                             "uy_document_country", "nationality", "id_file"],
		                        as_dict=True) or frappe._dict()
	doc_country = guest_document_country(g, res)
	if not doc_country:
		raise ResidenceMissingError(texts.RESIDENCE_MISSING)
	copy_url = document_copy(res, g.id_file)
	copied = has_copy(res, g.id_file)
	facts = model.guest_facts(doc_country, g.id_type, copied, residence=_iso(g.residence_country))
	doc = model.document(g.id_type, _full_number(g.id_number, res.get("name")), doc_country)
	rut, name = None, g.full_name or res.get("guest_name")
	if res.get("company"):
		company = frappe.db.get_value("Corporate Account", res.company, ["company_name", "gstin"], as_dict=True)
		if company and model.valid_rut("".join(ch for ch in (company.gstin or "") if ch.isdigit())):
			rut, name = company.gstin, company.company_name
	buyer = model.buyer(name, doc, rut=rut)
	annex = guests_annex(res, {"name": g.full_name or res.get("guest_name"), "doc": doc,
	                           "nationality": _nationality(g.nationality)}) if buyer["type"] == "rut" else []
	return {"guest": facts, "copy_on_file": copied, "copy_url": copy_url, "document_country": doc_country,
	        "buyer": buyer, "annex": annex,
	        "mintur_agency_until": agency.constancia_until(res.get("company")) if buyer["type"] == "rut" else None}


def _currency(property: str) -> str:
	currency = (frappe.get_cached_value("Property", property, "currency") or "").strip().upper()
	if currency not in CURRENCIES:
		raise FiscalError(texts.BAD_CURRENCY.format(currency=currency or "-"))
	return currency


def fx_quote(property: str, currency: str, on: str | None = None) -> tuple[str, str | None]:
	"""Pesos uruguayos por unidad de `currency` y el día de la cotización: la fiscal del BCU (kamra_uy.fiscal.fx,
	HR-348), el dólar interbancario comprador billete del día hábil anterior al de la factura (`on`; sin él, hoy). Nunca el Exchange
	Rate de la caja. Sin cotización, fx.FxPendingError: la fila queda «Pending» y sale sola cuando llegue (cierra el HUECO H16)."""
	from kamra_uy.fiscal import fx

	return fx.quote(property, currency, on)


ETICKET_THRESHOLD_PATH = "/v1/fiscal/cfe/eticket-threshold"
ETICKET_THRESHOLD_TTL = 3600


def eticket_threshold(property: str, on: str | None = None) -> Decimal | None:
	"""HR-545: el tope neto sin IVA, en pesos, del e-Ticket sin identificar al receptor (Tabla E), el MISMO con que decide
	core: lo lee de él (`getEticketThreshold`, de services/core/config/cfe.uy.yaml), y la UI se pone al día allí y solo
	allí. Cambia cada 1 de enero: el de la fecha de la factura (`on`; sin ella, hoy), también el guardado (112D). Una hora en
	caché. Si core no contesta, el último que dio de ese año (71G); sin ninguno, None: se identifica, como sin cotización."""
	from kamra_uy.fiscal import fx

	key = f"kamra_uy:eticket_threshold:{property}:{(on or str(fx._now(property)))[:4]}"
	hit = frappe.cache.get_value(key, expires=True, use_local_cache=False)
	if hit:
		return Decimal(hit)
	try:
		_, client = client_for(property, timeout=INLINE_TIMEOUT, only_asks=True)
		value = Decimal(str(client.get(ETICKET_THRESHOLD_PATH + (f"?date={on}" if on else ""))["threshold_uyu"]))
	except (CoreError, KeyError, TypeError, ArithmeticError) as e:
		last = frappe.cache.get_value(f"{key}:last")
		frappe.logger("kamra_uy").warning(f"tope del e-Ticket: core no lo dio ({e}); " + (f"vale el último, {last}" if last else "se identifica al receptor"))
		return Decimal(last) if last else None
	frappe.cache.set_value(key, str(value), expires_in_sec=ETICKET_THRESHOLD_TTL)
	frappe.cache.set_value(f"{key}:last", str(value))
	return value


def fx_rate(property: str, currency: str, on: str | None = None) -> str:
	"""Pesos uruguayos por unidad de `currency` (el tipo de cambio que lleva el CFE con fecha `on`)."""
	return fx_quote(property, currency, on)[0]


def invoice_currency(res) -> str:
	"""La moneda de las facturas de la reserva (HR-316): la que eligió recepción en su check-in (la de la tarea
	«Check-in» más reciente); sin ella, la del último CFE de la reserva (uno de antes de HR-316); y si no hay ninguno,
	la que se propone por la fecha del check-in (model.proposed_currency)."""
	for filters in ({"kind": "Reconcile", "purpose": "Check-in"}, {"kind": "Original"}):
		chosen = frappe.get_all(DOCTYPE, filters={"reservation": res.name, "currency": ["in", list(CURRENCIES)],
		                                          **filters},
		                        pluck="currency", order_by="creation desc, name desc", limit=1)
		if chosen:
			return chosen[0]
	return model.proposed_currency(res.check_in_date)


def _payments(folio: str | None) -> list[dict]:
	if not folio:
		return []
	return [{"mode": p.mode, "amount": p.amount} for p in frappe.get_doc("Folio", folio).payments
	        if p.payment_kind != "Refund" and p.mode]


# ── las líneas: la estancia (check-in) o la cuenta (cierre) ──────────────────────────────────────────────────────
def spread(amount, nights: dict[str, Decimal]) -> list[tuple[str, str]]:
	"""`amount` repartido entre las noches ({fecha: importe de la noche}), proporcional al importe de cada una y con el
	redondeo en la última, así que los trozos suman `amount` al centavo: [(fecha, trozo)] por orden de fecha. Una noche
	sin importe no lleva trozo; sin ninguna noche con importe no hay reparto ([]).

	Cada trozo va con la fecha de su noche, así que core le pone la tasa de esa noche (determineIva decide por línea,
	con su `date`): con la alta temporada (Decreto 267/001) una estancia puede tener noches exentas y noches al 10 %
	(HR-235)."""
	days = sorted((day, value) for day, value in nights.items() if value > 0)
	if not days:
		return []
	total = sum((value for _day, value in days), Decimal(0))
	whole = left = model.dec(model.money(amount))
	out = []
	for day, value in days[:-1]:
		piece = model.dec(model.money(whole * value / total))
		out.append((day, piece))
		left -= piece
	out.append((days[-1][0], left))
	return [(day, model.money(piece)) for day, piece in out if abs(piece) >= model.CENT]


def _night_amounts(lines: list[dict]) -> dict[str, Decimal]:
	out: dict[str, Decimal] = {}
	for ln in lines:
		out[ln["date"]] = out.get(ln["date"], Decimal(0)) + model.dec(ln["amount"])
	return out


def stay_lines(res) -> list[dict]:
	"""La estancia entera, noche a noche (habitación, huéspedes adicionales y comidas), y tras cada noche su parte del
	descuento de la reserva."""
	from kamra.folio import _nightly_room_rate, locked_night

	start = getdate(res.check_in_date)
	nights = max((getdate(res.check_out_date) - start).days, 1)
	room_type = (res.room_type or "").split("-")[-1]
	by_night: list[tuple[str, list[dict]]] = []
	for i in range(nights):
		day = add_days(start, i)
		key, shown = str(day), day.strftime("%d-%m-%Y")
		lines = [{"line_id": f"{key}:Room", "kind": "room", "date": key,
		          "amount": model.money(_nightly_room_rate(res, day)),
		          "description": texts.NIGHT.format(date=shown, room_type=room_type)}]
		extra = float(res.get("over_capacity_charge") or 0)
		if extra > 0:
			lines.append({"line_id": f"{key}:Extra Guests", "kind": "room", "date": key, "amount": model.money(extra),
			              "description": texts.EXTRA_GUESTS.format(date=shown)})
		locked = locked_night(res, day)
		meal = float(locked.get("meal_amount") or 0) if locked is not None and res.get("meal_plan") else 0
		if meal > 0:
			lines.append({"line_id": f"{key}:Meal Plan", "kind": "fnb", "date": key, "amount": model.money(meal),
			              "description": texts.MEAL_PLAN.format(date=shown)})
		by_night.append((key, lines))
	lines = [ln for _key, night in by_night for ln in night]
	discount = model.dec(res.get("discount_amount"))
	if discount <= 0:
		return lines
	off = [ln for ln in lines if ln["line_id"].split(":")[1] in DISCOUNTED]
	pieces = dict(spread(-discount, _night_amounts(off))) or {str(start): model.money(-discount)}
	out = []
	for key, night in by_night:
		out += night
		if key in pieces:
			out.append({"line_id": f"{key}:Discount", "kind": "room", "date": key, "amount": pieces[key],
			            "description": texts.DISCOUNT})
	return out


def _adjusted_night(c) -> str | None:
	"""La noche que corrige un cargo: un «Rate Adjustment», o unos huéspedes adicionales cobrados a otra tasa (None: no es
	uno)."""
	return str(c.get("stay_date")) if c.charge_type in (RATE_ADJUSTMENT, "Extra Guests") and c.get("stay_date") else None


def _corrected(c) -> tuple:
	"""De qué es una corrección, para sumarla con las suyas: (reserva, noche, lo que corrige)."""
	return c.get("reservation"), _adjusted_night(c), "Room" if c.charge_type == RATE_ADJUSTMENT else c.charge_type


def _is_voucher(c) -> bool:
	"""Si un cargo es del descuento de la reserva: el de una noche (en `stay_date`) o el único de una cuenta abierta antes
	de HR-448, con lo que lo quita al pasarlo a noche a noche (kamra.folio.sync_voucher)."""
	from kamra.folio import VOUCHER_LINE

	return c.charge_type == "Discount" and bool(
		c.get("stay_date") or (c.get("auto_posted") and (c.description or "").startswith(VOUCHER_LINE)))


def _from_addon(c) -> bool:
	"""Si un cargo es una experiencia elegida al reservar (kamra.folio._post_addons): un «Misc» que Kamra asienta solo,
	con el nombre de un «Stay Addon» de su reserva. Sale con ese nombre, no como «Varios»: lo escribió el hotel."""
	written = (c.description or "").strip()
	if c.charge_type != "Misc" or not written or not c.get("reservation"):
		return False
	return any(frappe.db.exists("Stay Addon", {"parenttype": "Reservation", "parent": c.reservation, field: written})
	           for field in ("description", "experience"))


def extra_day(c) -> str:
	"""El día por el que un extra de la cuenta lleva su IVA: el que se asentó o, si dice de qué noche es (`stay_date`: la
	diferencia por persona adicional, kamra.folio.party_difference), esa noche."""
	return str(getdate(c.get("stay_date") or c.posting_date))


def _charge_line(c) -> dict:
	night = _adjusted_night(c)
	day = night or (extra_day(c) if _is_extra(c.charge_type) else str(c.posting_date))
	by_kamra = bool(c.get("auto_posted")) and not _from_addon(c)
	return {"line_id": c.name, "kind": "room" if night else model.kind_for(c.charge_type), "date": day,
	        "amount": model.money(c.amount),
	        "description": model.charge_text(c.charge_type, c.description, day, by_kamra)}


def _live(reservation: str | None) -> bool:
	status = frappe.db.get_value("Reservation", reservation, "status") if reservation else None
	return bool(status) and status not in forfeit.STATUSES


def group_payer(folio) -> str:
	"""Quién paga lo del folio maestro de un grupo que no es de una habitación que se alojó (HR-375): la ancla del
	maestro (`Folio.reservation`, la reserva principal con que Kamra lo abrió) si se aloja o se alojó; si no (se canceló
	o no vino con el maestro ya abierto, y Kamra no lo reancla), la principal del grupo si se aloja; si no, la primera
	reserva viva del grupo, el mismo orden que kamra.folio.open_group_folio. Sin ninguna viva, la ancla. Con cualquier
	otro folio, la reserva del folio."""
	if folio.get("folio_type") != "Group":
		return folio.reservation
	if _live(folio.reservation):
		return folio.reservation
	group = folio.get("group_booking")
	if group:
		master = frappe.db.get_value("Group Booking", group, "master_reservation")
		if _live(master):
			return master
		first = frappe.get_all("Reservation", pluck="name", order_by="creation asc", limit=1,
		                       filters={"group_booking": group, "status": ["not in", list(forfeit.STATUSES)]})
		if first:
			return first[0]
	return folio.reservation


def _staying(rooms: set[str]) -> set[str]:
	"""Las habitaciones del grupo que se alojan o se alojaron (sin las de forfeit.STATUSES)."""
	if not rooms:
		return set()
	return set(frappe.get_all("Reservation", pluck="name",
	                          filters={"name": ["in", sorted(rooms)], "status": ["not in", list(forfeit.STATUSES)]}))


def owner(charge, folio, rooms: set[str], payer: str | None = None) -> str:
	"""De qué reserva es un cargo: la que lleva el cargo (`Folio Charge.reservation`, con la que Kamra lo cargó o lo
	trasladó: kamra.folio._charge_posted) si es una habitación del grupo que se alojó o se aloja (`rooms`, sin las que
	no vinieron); si no, el pagador del folio (`payer`, group_payer en el maestro) o la reserva del folio. En el folio
	maestro de un grupo (kamra.folio.open_group_folio) la noche de cada habitación es de esa habitación (HR-362), y lo
	que no es de una habitación que se alojó o se aloja (lo cargado a mano en el maestro, que Kamra pone a nombre de la
	ancla, o lo de una habitación que no vino) es del pagador del grupo, aunque la ancla no se haya alojado (HR-375)."""
	own = charge.get("reservation")
	return own if own and own in rooms else (payer or folio.reservation)


def account_lines(folios: list, reservation: str | None = None, rooms: set[str] | None = None) -> list[dict]:
	"""Lo de las cuentas, cargo a cargo; con `reservation`, solo los cargos de esa reserva (`owner`, con las
	habitaciones de su grupo, `rooms`). El descuento de la reserva, que Kamra pone con cada noche, se suma y se reparte
	como en stay_lines: entre las noches que siguen cobradas en estas cuentas (sin las anuladas), proporcional al importe
	de cada una, así que sin cambios sale lo mismo que en el check-in, céntimo a céntimo; cada trozo lleva `charge`, el
	cargo del folio de donde sale. Otro descuento se reparte igual, cargo a cargo. Sin ninguna noche en las cuentas, el
	descuento va como está. Un cargo anulado y su anulación suman 0 y no son líneas. La corrección de una noche (`RATE_ADJUSTMENT`) es de esa
	noche, con su IVA; la que solo le cambió el IVA (la quita y la vuelve a poner, HR-447) suma 0 y no es una línea."""
	from kamra.folio import voided_rows

	live = _staying(rooms or set()) if reservation is not None else set()
	payers = {f.name: group_payer(f) for f in folios if reservation is not None and f.get("folio_type") == "Group"}

	def charges(f):
		if reservation is None:
			return list(f.charges)
		return [c for c in f.charges if owner(c, f, live, payers.get(f.name)) == reservation]

	nights: dict[str, Decimal] = {}
	adjusted: dict[tuple, Decimal] = {}
	for f in folios:
		for c in charges(f):
			if _adjusted_night(c):
				adjusted[_corrected(c)] = adjusted.get(_corrected(c), Decimal(0)) + model.dec(c.amount)
	for f in folios:
		voided = voided_rows(f)
		for c in charges(f):
			if c.name in voided or c.get("reversal_of"):
				continue
			day = str(c.get("stay_date") or c.posting_date)
			if c.charge_type == RATE_ADJUSTMENT and c.get("stay_date") \
					or c.charge_type in DISCOUNTED and model.dec(c.amount) > 0:
				nights[day] = nights.get(day, Decimal(0)) + model.dec(c.amount)
	voucher = {}  # {noche: su cargo}, en el orden de las cuentas
	off = Decimal(0)
	lines = []
	for f in folios:
		voided = voided_rows(f)
		for c in charges(f):
			if c.name in voided or c.get("reversal_of"):
				continue
			if _is_voucher(c):
				off += Decimal(str(c.amount or 0))
				voucher.setdefault(str(c.get("stay_date") or ""), c)
				continue
			if abs(float(c.amount or 0)) < 0.005:
				continue
			if _adjusted_night(c) and abs(adjusted[_corrected(c)]) < CENT:
				continue
			line = _charge_line(c)
			pieces = spread(c.amount, nights) if c.charge_type == "Discount" else []
			if not pieces:
				lines.append(line)
				continue
			lines += [{**line, "line_id": f"{c.name}:{day}", "date": day, "amount": piece, "charge": c.name}
			          for day, piece in pieces]
	if abs(off) >= model.CENT / 2:
		first = next(iter(voucher.values()))
		for day, piece in spread(off, nights) or [(str(first.get("stay_date") or first.posting_date), model.money(off))]:
			c = voucher.get(day) or first
			lines.append({**_charge_line(c), "line_id": f"{c.name}:{day}", "date": day, "amount": piece,
			              "description": texts.DISCOUNT, "charge": c.name})
	return lines


def determine(client: CoreClient, core_property: str, res, lines: list[dict], inputs: dict,
              currency: str, payments: list[dict]) -> tuple[list[dict], str | None]:
	body = model.determine_request(core_property, lines, currency, inputs["guest"], payments,
	                               buyer_type=inputs["buyer"]["type"],
	                               mintur_agency_until=inputs.get("mintur_agency_until"))
	out = client.post("/v1/fiscal/iva/determine", body, idempotency_key="")
	return model.with_rates(lines, out), out.get("rules_version")


# ── ajuste de IVA de la estancia (validate) ─────────────────────────────────────────────────────────────────────
def apply_room_rates(res, rates: dict[str, Decimal]) -> bool:
	"""Deja en `night_rates` el IVA que decidió el motor (lo que Kamra cobra cada noche) y corrige el total de
	impuestos de la reserva, también el de los huéspedes adicionales de la noche, que la cuenta cobra a esa tasa y sin el
	vale (HR-448). True si cambió algo. Una reserva de precio total (la de una plataforma o un importe escrito
	por recepción) no trae desglose: lo que cuesta sin IVA es su total menos el IVA que ya lleve (HR-438)."""
	base = Decimal(str(res.amount_before_tax or 0)) or (
		Decimal(str(res.amount_after_tax or 0)) - Decimal(str(res.tax_amount or 0)))
	nights = res.held_night_rows()  # sin las que la reserva de precio total guarda de antes de acortarla
	extra = Decimal(str(res.get("over_capacity_charge") or 0))
	# con un vale, la base de las noches es la tarifa menos su parte del descuento: el IVA, igual (HR-377)
	subtotal = sum((Decimal(str(r.rate or 0)) + Decimal(str(r.meal_amount or 0)) for r in nights), Decimal(0))
	factor = discount_factor(subtotal, res.discount_amount)

	def nights_iva(rows=nights) -> Decimal:
		iva = sum((Decimal(str(r.rate or 0)) * Decimal(str(r.gst_rate or 0)) / 100 for r in rows), Decimal(0))
		extras = sum((extra * Decimal(str(r.gst_rate or 0)) / 100 for r in rows), Decimal(0))
		return ((iva * factor).quantize(CENT, rounding=ROUND_HALF_UP)
		        + extras.quantize(CENT, rounding=ROUND_HALF_UP))

	had_tax = Decimal(str(res.tax_amount or 0))
	if not res.amount_before_tax and not had_tax:
		# sin desglose, el IVA que lleva el total es el de las noches que añadió el hotel (HR-451)
		had_tax = nights_iva([r for r in nights if str(getdate(r.stay_date)) in rates])
		base -= had_tax
	before, changed = nights_iva(), False
	for row in nights:
		rate = rates.get(str(getdate(row.stay_date)))
		if rate is None or rate == Decimal(str(row.gst_rate or 0)):
			continue
		row.gst_rate = float(rate)
		changed = True
	if changed:
		# al céntimo, como uy_tax.quote_with_rates: la reserva dice lo mismo que su cotización. El IVA de las noches se
		# redondea antes y después del cambio: la ida y vuelta del documento deja el total de partida (HR-438)
		tax = (had_tax + nights_iva() - before).quantize(CENT, rounding=ROUND_HALF_UP) + 0
		if abs(tax) <= CENT and not any(r.gst_rate for r in nights):
			# el céntimo que el reparto de un total puesto a mano dejó en el IVA: sin IVA en ninguna noche, es del precio
			base, tax = base + tax, Decimal(0)
		res.amount_before_tax, res.tax_amount, res.amount_after_tax = float(base), float(tax), float(base + tax)
	return changed


def adjust_iva(res, timeout: float = INLINE_TIMEOUT) -> dict:
	"""Pregunta el IVA de cada noche y lo aplica a la reserva en memoria (la guarda quien llamó)."""
	core_property, client = client_for(res.property, timeout=timeout, only_asks=True)
	inputs = guest_inputs(res)
	lines = stay_lines(res)
	desired, _ = determine(client, core_property, res, lines, inputs, _currency(res.property), [])
	apply_room_rates(res, model.room_rate_by_date(desired))
	return {"lines": desired, **inputs}


def _save_room_rates(res) -> None:
	"""Guarda lo que `apply_room_rates` dejó en la reserva en memoria (sin su validate ni otra versión)."""
	for row in res.get("night_rates") or []:
		frappe.db.set_value("Reservation Night Rate", row.name, "gst_rate", row.gst_rate, update_modified=False)
	frappe.db.set_value("Reservation", res.name, {"amount_before_tax": res.amount_before_tax,
	                                              "tax_amount": res.tax_amount,
	                                              "amount_after_tax": res.amount_after_tax}, update_modified=False)


def annul_outdated_links(reservation: str, was_total) -> None:
	"""Los enlaces de pago abiertos que piden lo de antes (`was_total`, el total de la reserva antes de corregir su IVA) se
	anulan, y recepción lo lee en la reserva y en la campana, como en los demás cambios de total (HR-444). Lo último de
	todo: la pasarela no se deshace."""
	from kamra.payments import annul_outdated_links as annul

	annul(frappe.get_doc("Reservation", reservation), was_total)


def readjust(reservation: str, decide=None) -> bool:
	"""Lo mismo para una reserva ya guardada con el huésped en casa (cambió su documento): todas sus noches, las que
	faltan por cobrar y las ya cargadas. `decide` pone el IVA en la reserva en memoria: core (`adjust_iva`) o, si no
	contesta, las reglas de Kamra (events._iva_without_core)."""
	from kamra.folio import correct_night_tax

	res = frappe.get_doc("Reservation", reservation)
	(decide or adjust_iva)(res)
	_save_room_rates(res)
	correct_night_tax(res)
	return True


def document_changed(reservation: str, reason: str = texts.REASON_DOCUMENT) -> None:
	"""La factura de un huésped en casa cuyo documento, o la empresa a la que se factura (HR-460), cambió (HR-447): una
	tarea «Document» compara la estancia con lo facturado y, si cambió el IVA, el documento o el RUT, salen la nota de
	crédito y la factura que toca, sin esperar a la salida; si no, «Not needed». También repite el IVA que core no pudo
	dar al cambiar la estancia (events.on_reservation_update). Se crea siempre, también con la del check-in «Pending»: puede estar calculándose ya con
	los datos de antes. Lo que core rechazó (parado, «Needs attention») no está facturado: se retira y lo rehace la
	tarea. Con la factura automática apagada (D-HR-153), sin tarea: solo lo de la cuenta (correct_stay_tax)."""
	if not model.AUTO_CFE:
		correct_stay_tax(frappe.get_doc("Reservation", reservation), reason)
		return
	if not _rows(reservation, kind="Reconcile", purpose=["in", list(STAY_TASKS)]):
		return  # sin check-in en el conector (una estancia de antes): su factura no es de aquí
	for row in _rows(reservation, status="Needs attention", kind=["in", ["Reconcile", "Original"]],
	                 purpose=["in", list(STAY_TASKS)]):
		if not row.core_cfe_id:
			frappe.db.set_value(DOCTYPE, row.name, {"status": "Not needed", "error": texts.REDONE})
	queue_task(frappe.get_doc("Reservation", reservation), "Document", reason=reason)


# ── tareas y CFE ─────────────────────────────────────────────────────────────────────────────────────────────────
def correct_stay_tax(res, reason: str | None = None) -> None:
	"""Con la factura automática apagada (D-HR-153, HR-486): lo que la tarea de la estancia hacía en la cuenta, sin la
	tarea ni el CFE. Las noches y los extras cargados (también antes de llegar, R-4 y HR-448d) a otra tasa que la que
	lleva ahora la reserva se corrigen: la cuenta cobra el IVA que el check-in decidió por el documento (D-HR-47). Sin
	repreguntar a core lo que no contestó en el check-in: queda la tasa de las reglas de Kamra (HR-458)."""
	from kamra.folio import correct_night_tax

	if res.status != "Checked In":
		return
	correct_night_tax(res)
	correct_extra_tax(res, (reason or "").strip() or texts.REASON_STAY)


def _guest_folio(reservation: str) -> str | None:
	return frappe.db.get_value("Folio", {"reservation": reservation, "folio_type": "Guest"}, order_by="creation desc")


def queue_task(res, purpose: str, folio: str | None = None, reason: str | None = None) -> str | None:
	if not is_uruguay(res.property):
		return None
	if not model.AUTO_CFE:
		# D-HR-153: la factura sale de Caja Mayor; ninguna tarea ni CFE. Lo que las de la estancia («Check-in»,
		# «Document») hacían en la cuenta sigue, en el momento (HR-486)
		if purpose in STAY_TASKS:
			correct_stay_tax(res, reason)
		return None
	# la moneda de la factura (HR-316): la que eligió recepción en este check-in (kamra.api.check_in la deja en
	# res.flags, api.set_invoice_currency) o la propuesta; las demás tareas siguen con la del check-in
	if purpose == "Check-in":
		currency = res.flags.get("invoice_currency") or model.proposed_currency(res.check_in_date)
	else:
		currency = invoice_currency(res)
	doc = frappe.get_doc({"doctype": DOCTYPE, "kind": "Reconcile", "purpose": purpose, "status": "Pending",
	                      "property": res.property, "reservation": res.name, "currency": currency,
	                      "folio": folio or _guest_folio(res.name), "reason": (reason or "")[:500]})
	doc.insert(ignore_permissions=True)
	frappe.enqueue("kamra_uy.fiscal.connector.process_reservation", queue="short", enqueue_after_commit=True,
	               reservation=res.name)
	if purpose == "Close" and folio:
		f = frappe.db.get_value("Folio", folio, ["folio_type", "reservation", "group_booking"], as_dict=True)
		if f and f.folio_type == "Group" and group_payer(f) == res.name:
			_close_rooms_of(folio, res, reason)
	return doc.name


def _close_rooms_of(folio: str, payer_res, reason: str | None) -> None:
	"""Al cerrar el folio maestro de un grupo (que events.on_folio_update solo le avisa a su pagador, group_payer), el
	ajuste de cierre de cada otra habitación con cargos en él (HR-362): lo suyo se concilia con lo que facturó su
	check-in. Las que no se alojaron, no: lo suyo es del pagador (`owner`) o, en su cuenta, de fiscal.forfeit."""
	doc = frappe.get_doc("Folio", folio)
	rooms = _staying(group_rooms(payer_res))
	for name in dict.fromkeys(owner(c, doc, rooms, payer_res.name) for c in doc.charges):
		if name == payer_res.name:
			continue
		res = frappe.get_doc("Reservation", name)
		if res.status not in forfeit.STATUSES:
			queue_task(res, "Close", folio, reason)


def _rows(reservation: str, **filters) -> list:
	return frappe.get_all(DOCTYPE, filters={"reservation": reservation, **filters}, fields=["*"],
	                      order_by="creation asc, name asc")


def _lines(row) -> list | None:
	return json.loads(row.lines_json) if row.lines_json else None


def covered(reservation: str) -> list[dict]:
	live = [r for r in _rows(reservation) if r.kind != "Reconcile" and r.status in ("Sent", "Pending")
	        and r.core_status != "rejected"]
	originals = [{"row": r.name, "lines": _lines(r)} for r in live if r.kind == "Original"]
	credits = [{"references": r.references_cfe, "lines": _lines(r)} for r in live if r.kind == "Credit note"]
	return model.coverage(originals, credits)


def group_rooms(res) -> set[str]:
	"""Las reservas del grupo de la reserva (vacío si no es de un grupo)."""
	group = res.get("group_booking")
	if not group:
		return set()
	return set(frappe.get_all("Reservation", filters={"group_booking": group}, pluck="name"))


def _account_folios(res, rooms: set[str]) -> list:
	"""Las cuentas donde puede haber cargos de la reserva: las suyas cerradas, salvo «Account» (la de la cuenta
	corriente, que ya es de la empresa). En un grupo (HR-362), también las cerradas de las otras habitaciones (un cargo
	trasladado conserva su reserva) y los folios maestros del grupo, abiertos o cerrados: el maestro sigue abierto
	después de la salida de cada habitación y se cobra con el grupo (kamra.checkout.settlement_position), y las noches
	que lleva ya están facturadas en el check-in de cada una; mientras siga abierto no se devuelven."""
	own = {"status": "Closed", "folio_type": ["not in", ["Account", "Group"]]}
	names = frappe.get_all("Folio", filters={**own, "reservation": ["in", sorted(rooms or {res.name})]},
	                       pluck="name", order_by="creation asc")
	if rooms:
		names += frappe.get_all("Folio", filters={"group_booking": res.group_booking, "folio_type": "Group"},
		                        pluck="name", order_by="creation asc")
	else:
		# un folio «Group» sin grupo en la reserva (no lo abre Kamra así): cuenta como antes, cerrado
		names += frappe.get_all("Folio", filters={"reservation": res.name, "status": "Closed", "folio_type": "Group"},
		                        pluck="name", order_by="creation asc")
	return [frappe.get_doc("Folio", n) for n in dict.fromkeys(names)]


def _extras_already_closed(res) -> list[dict]:
	"""Lo que no es la estancia y ya está en cuentas cerradas de la reserva con el huésped en casa (unos consumos
	cobrados aparte): está facturado y la tarea «Document» no lo devuelve."""
	rooms = group_rooms(res)
	folios = [f for f in _account_folios(res, rooms) if f.status == "Closed"]
	stay = {c.name for f in folios for c in f.charges
	        if c.charge_type in (*NIGHT_CHARGES, "Discount") or _adjusted_night(c)}
	return [ln for ln in account_lines(folios, res.name, rooms) if (ln.get("charge") or ln["line_id"]) not in stay]


def _desired(task, res, client, core_property, inputs, currency) -> tuple[list[dict], str | None, list]:
	"""Lo que debería estar facturado: la estancia en el check-in y al cambiar el documento; si no, los cargos de la
	reserva en todas sus cuentas cerradas (al anular una, vuelve a estar abierta y deja de contar) y en el folio maestro
	de su grupo (`_account_folios`). Cada cargo es de una sola reserva (`owner`): el ajuste de la reserva principal no
	factura las noches de las otras habitaciones, que ya salieron en su check-in (HR-362)."""
	if task.purpose in STAY_TASKS:
		folios, lines, payments = [], stay_lines(res), _payments(task.folio)
		if task.purpose == "Document":
			lines += _extras_already_closed(res)
	else:
		rooms = group_rooms(res)
		folios = _account_folios(res, rooms)
		lines = account_lines(folios, res.name, rooms)
		if rooms:
			# los pagos de las cuentas que llevan cargos de la reserva, no los de cada folio del grupo
			billed = {ln.get("charge") or ln["line_id"] for ln in lines}
			folios = [f for f in folios if any(c.name in billed for c in f.charges)]
		payments = [p for f in folios for p in _payments(f.name)]
	if not lines:
		return [], None, folios
	desired, version = determine(client, core_property, res, lines, inputs, currency, payments)
	return desired, version, folios


def _posted_at_other_rate(folios: list, desired: list[dict]) -> int:
	"""Los cargos del folio que Kamra cobró a otra tasa que la del CFE (el descuento repartido, si algún trozo va a
	otra). Una noche corregida cuenta con sus correcciones: lo que suman ella y sus «Rate Adjustment»."""
	from kamra.folio import voided_rows

	rates: dict[str, set[Decimal]] = {}
	for ln in desired:
		rates.setdefault(ln.get("charge") or ln["line_id"], set()).add(Decimal(ln["rate"]))
	fixes: dict[tuple, list] = {}
	for f in folios:
		voided = voided_rows(f)
		for c in f.charges:
			if c.name in voided or c.get("reversal_of"):
				continue
			if _adjusted_night(c):
				fixes.setdefault(_corrected(c), []).append(c)
			elif _is_voucher(c) and c.get("stay_date"):
				fixes.setdefault((c.get("reservation"), str(c.stay_date), "Discount"), []).append(c)

	def charged(c) -> Decimal:
		if _is_voucher(c) and c.get("stay_date"):
			rows = fixes[(c.get("reservation"), str(c.stay_date), "Discount")]
		else:
			rows = [c, *fixes.get((c.get("reservation"), str(c.posting_date), c.charge_type), [])]
		base = sum((model.dec(r.amount) for r in rows), Decimal(0))
		if len(rows) == 1 or not base:
			return Decimal(str(c.gst_rate or 0))
		iva = sum((model.dec(r.amount) * model.dec(r.gst_rate) for r in rows), Decimal(0))
		return (iva / base).quantize(CENT)

	return sum(1 for f in folios for c in f.charges
	           if c.name in rates and not _adjusted_night(c) and rates[c.name] != {charged(c)})


# ── lo cargado en la cuenta, con el IVA de su factura (HR-448d) ─────────────────────────────────────────────────────
# lo que no es la estancia ni la corrige: un consumo, un servicio. Lo de la estancia lleva el IVA de su noche (night_rates)
_NOT_EXTRAS = (*NIGHT_CHARGES, *model.ROOM_KINDS, RATE_ADJUSTMENT, "Allowance", "Opening Balance", "Room Levy")


def _is_extra(charge_type: str | None) -> bool:
	return bool(charge_type) and charge_type not in _NOT_EXTRAS and model.kind_for(charge_type) != "room"


def nearest_night(nights: dict, day: str | None):
	"""Lo de la noche de ese día en {fecha: …}; un día fuera de la estancia, la más cercana; sin día, la primera."""
	days = sorted(nights)
	return nights[day] if day in nights else nights[days[-1] if day and day > days[-1] else days[0]]


def booked_rates(res, lines: list[dict]) -> dict[str, Decimal] | None:
	"""Antes de llegar, lo cargado en la cuenta de la estancia lleva la tasa con que la reserva tiene ahora la noche de su
	día (la primera, antes de la estancia): la que le dará el check-in si el documento es el que se dijo (L45-23). None sin
	noches."""
	nights = {str(getdate(r.stay_date)): Decimal(str(r.gst_rate or 0)) for r in res.held_night_rows()}
	return {ln["line_id"]: nearest_night(nights, ln["date"]) for ln in lines} if nights else None


def account_rates(res, lines: list[dict]) -> dict[str, Decimal] | None:
	"""{line_id: tasa} que el CFE dará a cada línea cargada en la cuenta de la reserva (`line_id`, `kind`, `date`). Antes de
	llegar, la de la noche que lleva la reserva (booked_rates). En casa, la de
	core, la misma petición que _desired; con core caído o sin respuesta, la de la noche de ese día de las reglas que
	Kamra usa sin core (residence.iva_rates_in_house: lo cargado en la cuenta del pasajero es hospedaje, y core le da
	la tasa de la noche; un día fuera de la estancia, la de la noche más cercana). None si no se puede saber (sin el
	país del documento): queda la de Kamra, y el aviso de otra tasa del folio (_posted_at_other_rate) lo dice."""
	if not lines:
		return {}
	if res.status not in AT_HOME:
		return booked_rates(res, lines)
	try:
		inputs = guest_inputs(res)
		core_property, client = client_for(res.property, INLINE_TIMEOUT, only_asks=True)
		desired, _version = determine(client, core_property, res, lines, inputs, _currency(res.property), [])
		return {ln["line_id"]: Decimal(str(ln["rate"])) for ln in desired}
	except Exception:
		from kamra_uy.booking import residence

		local = residence.iva_rates_in_house(res)
		if not local:
			return None
		return {ln["line_id"]: nearest_night(local, ln["date"]) for ln in lines}


def charge_rate(property: str, charge_type: str, description: str, is_alcohol: int, rate: float, folio: str,
                reservation: str | None, posting_date) -> float:
	"""El gancho `kamra_charge_tax_rate` (kamra.api._resolve_charge_gst): lo que se carga en la cuenta de una estancia
	en Uruguay lleva el IVA con el que saldrá en su CFE, no el de la comida de la localización (22 %): el minibar de un
	alojado es hospedaje (iva-rules.uy.yaml, las reglas `*_cuenta`), y la cuenta cobra lo que se factura. Lo de la estancia
	(las noches y lo suyo) y la cuenta corriente de una empresa, como venía. Sin `folio`, un extra elegido al reservar que
	aún no está en la cuenta (kamra.folio.addon_tax; `reservation` es la reserva): lo que se pide por él es lo que se
	cobrará, y en el check-in sus noches ya llevan el IVA del documento, sin volver a preguntar a core."""
	if not is_uruguay(property) or not _is_extra(charge_type):
		return rate
	if not folio:
		day = str(getdate(posting_date)) if posting_date else None
		booked = booked_rates(reservation, [{"line_id": "extra", "date": day}]) or {}
		return float(booked.get("extra", rate))
	f = frappe.db.get_value("Folio", folio, ["name", "folio_type", "reservation", "group_booking"], as_dict=True)
	if not f or f.folio_type == "Account":
		return rate
	own = reservation or f.reservation
	if f.folio_type == "Group" and not (own and own in _staying(group_rooms(frappe._dict(group_booking=f.group_booking)))):
		own = group_payer(frappe.get_doc("Folio", folio))
	if not own or not _live(own):
		return rate
	res = frappe.get_doc("Reservation", own)
	day = str(getdate(posting_date)) if posting_date else str(getdate())
	found = (account_rates(res, [{"line_id": "charge", "kind": model.kind_for(charge_type), "date": day,
	                              "amount": "1.00"}]) or {}).get("charge")
	return rate if found is None else float(found)


def extras_on_account(res) -> list[tuple]:
	"""[(cuenta, cargo)] de lo cargado en las cuentas abiertas de la reserva cuyo IVA sigue al de sus noches: lo que
	corrige `correct_extra_tax` al cambiar el documento, y lo que cuenta el aviso de la foto (residence.photo_missing_tax)."""
	from kamra.folio import voided_rows

	extras = []
	for name in frappe.get_all("Folio", pluck="name", order_by="creation asc", filters={
			"reservation": res.name, "status": "Open", "folio_type": ["not in", ["Account", "Group"]]}):
		f = frappe.get_doc("Folio", name)
		voided, corrected = voided_rows(f), {c.get("corrects_row") for c in f.charges}
		extras += [(f.name, c) for c in f.charges
		           if _is_extra(c.charge_type) and model.dec(c.amount) > 0 and c.name not in voided
		           and not c.get("reversal_of") and c.name not in corrected
		           and (c.get("reservation") or res.name) == res.name]
	return extras


def correct_extra_tax(res, reason: str) -> int:
	"""Lo cargado en las cuentas abiertas de la reserva a otra tasa que la que le da ahora su CFE (cambió el documento o
	la empresa después de cargarlo): se anula y se vuelve a cargar igual, con esa tasa (kamra.folio.void_charge y
	kamra.api._post_folio_charge, que la toma de charge_rate). Como las noches (kamra.folio.correct_night_tax): la cuenta
	cobra lo que se factura. Devuelve cuántos corrigió."""
	from kamra.api import _post_folio_charge
	from kamra.folio import party_mark, void_charge

	extras = extras_on_account(res)
	rates = account_rates(res, [{"line_id": c.name, "kind": model.kind_for(c.charge_type),
	                             "date": extra_day(c), "amount": model.money(c.amount)}
	                            for _f, c in extras]) or {}
	fixed = 0
	for folio, c in extras:
		if c.name not in rates or rates[c.name] == model.dec(c.gst_rate):
			continue
		void_charge(folio, c.name, reason)
		_post_folio_charge(folio, c.charge_type, c.description, float(c.amount), float(rates[c.name]),
		                   is_alcohol=int(c.get("is_alcohol") or 0), reservation=res.name, stay_date=c.get("stay_date"),
		                   idempotency_key=party_mark(c.get("idempotency_key")))
		fixed += 1
	return fixed


def _to_someone_else(reservation: str, buyer: dict) -> set[str]:
	"""Los CFE de la reserva que salieron a nombre de otro: con otro documento del huésped que el de ahora (un número mal
	escrito y luego corregido, HR-447), al huésped y ahora es la empresa, al revés, o a otro RUT (HR-460). El que salió al
	huésped sin documento vale mientras siga siendo para él."""
	return {row.name for row in _invoiced(reservation, "name", "request_json")
	        if model.other_buyer(json.loads(row.request_json or "{}").get("buyer") or {}, buyer)}


def _needs_number(supplement: list[dict], inputs: dict) -> bool:
	"""Si lo que hay que facturar a un no residente es exportación y falta el número de su documento: core no la emite."""
	buyer = inputs["buyer"]
	return buyer["type"] != "rut" and not buyer.get("doc_number") and any(
		ln.get("tax_category") == model.EXPORT_CATEGORY for ln in supplement)


def _insert(values: dict) -> None:
	"""Crea una fila de comprobante, a nombre de quien la pide. La inserta el sistema: Frappe une la copia del documento
	(`document_copy`) con otra fila `File`, y con la sesión de quien no puede bajar la foto (finanzas, la auditoría
	nocturna, la cola que lanzó un huésped) no la crea y sigue. Sin ella, al cambiar recepción la foto, se borra del
	disco la prueba del 0 % (D-HR-74)."""
	from kamra.authz import act_as

	user = frappe.session.user
	with act_as("Administrator"):
		row = frappe.get_doc({"doctype": DOCTYPE, **values}).insert(ignore_permissions=True)
	row.db_set({"owner": user, "modified_by": user}, update_modified=False)


def _run_task(task, res, client, core_property) -> None:
	home = _currency(res.property)
	invoiced_in = (task.currency or invoice_currency(res)).strip().upper()
	if invoiced_in not in CURRENCIES:
		raise FiscalError(texts.BAD_CURRENCY.format(currency=invoiced_in or "-"))
	inputs = guest_inputs(res)
	# el IVA se decide en la moneda de la reserva (lo que Kamra cobra); solo el CFE va en la de la factura
	desired, rules_version, folios = _desired(task, res, client, core_property, inputs, home)
	if task.purpose in STAY_TASKS and res.status == "Checked In":
		from kamra.folio import correct_night_tax

		if apply_room_rates(res, model.room_rate_by_date(desired)):
			# core no contestó en el check-in (events.on_reservation_validate) y decide otro IVA que el que Kamra puso sin
			# él: el folio cobra lo que factura este CFE, noche a noche
			_save_room_rates(res)
		# las que la cuenta ya cargó a otra tasa, también las cargadas antes de llegar (HR-447): la reserva y la cuenta
		# acaban en el mismo total
		correct_night_tax(res)
		# y lo que no es la estancia, cargado en la cuenta antes de que cambiara su IVA (HR-448d)
		correct_extra_tax(res, (task.reason or "").strip() or texts.REASON_STAY)
	have = covered(res.name)
	wrong = _to_someone_else(res.name, inputs["buyer"]) if task.purpose == "Document" else set()
	# una factura intermedia con el huésped en casa no lleva notas de crédito (abajo): nada que volver a facturar entero
	credits_go = task.purpose in STAY_TASKS or res.status != "Checked In"
	plan = model.reconcile(desired, [c for c in have if c["row"] not in wrong], reissue=credits_go)
	# lo facturado a quien no era se devuelve entero y sale otra vez con el bueno
	plan["credits"] += model.reconcile([], [c for c in have if c["row"] in wrong])["credits"]
	if not credits_go:
		# una factura intermedia con el huésped en casa: lo que falta se cobra al salir, sin notas de crédito a medias
		plan["credits"] = []
	created = []
	if _needs_number(plan["supplement"], inputs):
		raise DocumentNumberMissingError(texts.NUMBER_MISSING)
	if plan["supplement"]:
		n = len(_rows(res.name, kind="Original")) + 1
		fx = fx_rate(res.property, invoiced_in)
		# en otra moneda que la de la reserva (HR-316): los importes, convertidos con la cotización del BCU; cada
		# línea guarda lo que era en la de la reserva, con lo que se concilia
		source_fx = fx if invoiced_in == home else fx_rate(res.property, home)
		rate = model.conversion(source_fx, fx)
		lines = model.convert_lines(plan["supplement"], rate)
		converted = {"source_currency": home, "source_fx_rate": source_fx} if invoiced_in != home else {}
		created.append({"kind": "Original", "reference_number": model.reference(res.name, n),
		                "currency": invoiced_in, **converted, "lines_json": json.dumps(lines),
		                "document_copy": inputs["copy_url"],
		                "request_json": json.dumps(model.cfe_request(
		                    core_property, task.folio or res.name, model.reference(res.name, n), inputs["buyer"],
		                    invoiced_in, fx, lines, model.convert_payments(_payments(task.folio), rate),
		                    rules_version, annex=inputs["annex"]))})
	reason = (task.reason or "").strip() or texts.REASON_CLOSE
	for credit in plan["credits"]:
		# la nota de crédito, en la moneda de su factura (core le pone la del CFE original)
		credited_in = frappe.db.get_value(DOCTYPE, credit["row"], "currency") or home
		created.append({"kind": "Credit note", "references_cfe": credit["row"], "reason": reason[:500],
		                "currency": credited_in, "lines_json": json.dumps(credit["lines"])})
	# las notas de crédito antes que el CFE nuevo: si la anulación se queda a medias, no hay nada facturado dos veces
	created.sort(key=lambda c: c["kind"] != "Credit note")
	for c in created:
		_insert({"status": "Pending", "property": res.property, "reservation": res.name,
		         "folio": task.folio, "task": task.name, "purpose": task.purpose, **c})
	other = _posted_at_other_rate(folios, desired)
	frappe.db.set_value(DOCTYPE, task.name, {
		"status": "Done" if created else "Not needed",
		"error": texts.POSTED_AT_OTHER_RATE.format(count=other) if other else ""})


def post_cfe(client, path: str, body: dict, key: str) -> dict:
	"""Pide a core un CFE (o su nota) y espera lo que hizo, como mucho CFE_WAIT s EN TOTAL (con el movimiento o la
	reserva cerrados mientras tanto): cada pregunta, con su tiempo (CFE_SEND_TIMEOUT) o lo que quede; si la misma clave
	sigue en curso, otra vez con ella cada CFE_POLL s hasta que conteste el CFE (HR-554); sin respuesta o con un 5xx, una
	vez más enseguida, como el cliente. Lo demás, y lo que no quepa en el plazo, el CoreError de siempre."""
	deadline = time.monotonic() + CFE_WAIT
	again = True  # la segunda pregunta tras un corte o un 5xx (la del cliente, aquí dentro del plazo)
	while True:
		left = deadline - time.monotonic()
		try:
			return client.post(path, body, idempotency_key=key, timeout=min(CFE_SEND_TIMEOUT, left), retry=False)
		except CoreError as e:
			if e.code == "idempotency_in_progress":
				pause = CFE_POLL
			elif again and (e.status is None or e.status >= 500):
				again, pause = False, 0
			else:
				raise
			if deadline - time.monotonic() < pause + CFE_MIN_ASK:  # no queda tiempo para otra pregunta
				raise
		if pause:
			time.sleep(pause)


def _send(row, client) -> dict:
	key = model.idempotency_key(frappe.local.site, row.name)
	if row.kind == "Original":
		return post_cfe(client, "/v1/fiscal/cfe", json.loads(row.request_json), key)
	original = frappe.db.get_value(DOCTYPE, row.references_cfe, "core_cfe_id")
	if not original:
		raise FiscalError(f"el CFE {row.references_cfe} no tiene id en el servicio")
	body = {"reason": row.reason or texts.REASON_CLOSE, "lines": model.credit_note_lines(_lines(row))}
	return post_cfe(client, f"/v1/fiscal/cfe/{original}/credit-note", body, key)


def store_cfe(name: str, cfe: dict, status: str | None = None) -> None:
	fields = model.cfe_fields(cfe)
	values = {k: v for k, v in fields.items() if k not in ("total",)}
	values["total"] = fields["total"] or ""
	if status:
		values["status"] = status
	frappe.db.set_value(DOCTYPE, name, values)


def split(row, parts: list[dict]) -> int:
	"""Core no emite lo pedido en un solo comprobante (422 `split_required`, HR-345): cada parte sale en su propio CFE,
	con su número de factura y sus líneas, en filas nuevas «Pending»; la fila pedida queda «Not needed» con el motivo
	(ya no cuenta como cubierta). Devuelve cuántas partes."""
	pieces = model.split_request(json.loads(row.request_json), _lines(row) or [], parts)
	n = len(_rows(row.reservation, kind="Original"))
	for piece in pieces:
		n += 1
		number = model.reference(row.reservation, n)
		_insert({"kind": "Original", "status": "Pending", "property": row.property,
		         "reservation": row.reservation, "folio": row.folio, "task": row.task, "purpose": row.purpose,
		         "reference_number": number, "currency": row.currency, "source_currency": row.source_currency,
		         "source_fx_rate": row.source_fx_rate, "document_copy": row.get("document_copy"),
		         "lines_json": json.dumps(piece["lines"]),
		         "request_json": json.dumps({**piece["body"], "invoice_number": number})})
	titles = ", ".join(model.TYPE_TITLES.get(p["type"] or "", p["type"] or "") for p in parts)
	frappe.db.set_value(DOCTYPE, row.name, {"status": "Not needed",
	                                        "error": texts.SPLIT_INTO.format(count=len(parts), types=titles)})
	return len(parts)


def _fail(row, error: Exception, status: str) -> None:
	frappe.db.set_value(DOCTYPE, row.name, {"status": status, "error": str(error)[:1000],
	                                        "attempts": (row.attempts or 0) + 1})


def process_reservation(reservation: str) -> dict:
	"""Procesa en orden las filas pendientes de la reserva. Para en la primera que no sale: lo siguiente depende de
	ella. Devuelve {"sent", "pending", "attention"}."""
	frappe.db.sql("SELECT name FROM `tabReservation` WHERE name = %s FOR UPDATE", reservation)
	res = frappe.get_doc("Reservation", reservation)
	was_total = res.amount_after_tax
	out = {"sent": 0, "pending": 0, "attention": 0}
	try:
		core_property, client = client_for(res.property)
	except CoreError as e:
		for row in _rows(reservation, status="Pending")[:1]:
			_fail(row, e, "Pending")
		out["pending"] = len(_rows(reservation, status="Pending"))
		return out
	while True:
		pending = _rows(reservation, status="Pending")
		if not pending:
			break
		row = pending[0]
		try:
			if row.kind == "Reconcile":
				_run_task(row, res, client, core_property)
			else:
				store_cfe(row.name, _send(row, client), status="Sent")
				out["sent"] += 1
		except CoreError as e:
			parts = model.split_parts(e.errors) if e.status == 422 and row.kind == "Original" else None
			if parts:
				# lo que core no emite junto (HR-345): sale en un CFE por parte, y se sigue con la primera
				split(row, parts)
				commit()
				continue
			retry = e.retryable or e.status is None or e.status in KEY_REFUSED
			_fail(row, e, "Pending" if retry else "Needs attention")
			out["pending" if retry else "attention"] += 1
			break
		except ResidenceMissingError as e:
			# espera a la residencia, sin pasar a Finanzas: en cuanto recepción la indica, sale sola
			_fail(row, e, "Pending")
			out["pending"] += 1
			break
		except (FiscalError, ValueError) as e:
			_fail(row, e, "Needs attention")
			out["attention"] += 1
			break
		commit()
	if res.amount_after_tax != was_total:
		# el IVA que core no pudo dar en el check-in llegó con la tarea (_run_task)
		commit()
		annul_outdated_links(reservation, was_total)
	return out


def refresh(name: str) -> None:
	"""Pone al día un CFE con lo que dice core (por si se perdió un aviso)."""
	row = frappe.get_doc(DOCTYPE, name)
	_, client = client_for(row.property)
	cfe = client.get(f"/v1/fiscal/cfe/{row.core_cfe_id}")
	if model.is_newer(cfe.get("updated_at"), row.core_updated_at):
		store_cfe(name, cfe)
