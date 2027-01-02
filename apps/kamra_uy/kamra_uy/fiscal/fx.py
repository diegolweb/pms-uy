"""La cotización de la factura (HR-348; D-HR-74, respuesta 7 del estudio contable).

El CFE en dólares lleva el dólar interbancario comprador billete del BCU (serie 2225, TCC) del último día hábil ANTERIOR
al día de la operación: el que toma Gsoft. Se pide al BCU (`kamra_uy.pure.bcu.fiscal_quote`) y nunca sale del Exchange
Rate de Kamra: esa es la cotización de la caja, por fecha de negocio y tecleable a mano (sin margen desde HR-466: la misma).

Sin cotización (el BCU no contesta y no hay una tomada para ese día, o la del día anterior todavía no está publicada y no
son las 04:00: desde esa hora es feriado y vale la última, `bcu.SETTLED_HOUR`), `fiscal_rate` da None y `quote` lanza
FxPendingError: la fila del CFE queda «Pending» y el barrido de kamra_uy.fiscal.sync la reintenta cada 5 minutos. Nadie
la teclea.

Lo consume `connector.fx_quote` (lo cablea HR-346): `from kamra_uy.fiscal import fx` dentro de la función y
`return fx.quote(property, currency, on)`. El import va dentro porque este módulo importa el conector.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal

import frappe

from kamra_uy.fiscal import model
from kamra_uy.fiscal.connector import ResidenceMissingError
from kamra_uy.pure import bcu

HOME = "UYU"
# aprobado con D-HR-48 (22-11): lo ve recepción en la fila del CFE y en el check-in
FX_PENDING = ("Todavía no está la cotización del dólar del BCU del día anterior. No hace falta cargarla: el comprobante "
              "fiscal sale solo en cuanto llegue.")
# una cotización del BCU ya publicada no cambia; la que falta se vuelve a pedir como mucho cada 5 minutos (lo que
# tarda el barrido), para que un BCU caído no frene cada pantalla del check-in con su tope de tiempo. Por la que se toma
# saltando un día de semana sin cotización (feriado desde las 04:00, bcu.SETTLED_HOUR) también se vuelve a preguntar cada
# MISS_TTL: si el BCU publica tarde la que faltaba, la factura pasa a esa en el siguiente barrido y no se queda una semana
# con la de antes (HR-355). Pero sigue guardada mientras tanto: si el BCU no contesta (todas las tardes de 17:00 a 18:30
# para para actualizar sus datos), vale la ya tomada y la factura no vuelve a esperar (77A)
HIT_TTL = 7 * 86400
MISS_TTL = 300
# lo más que se espera al BCU, todo junto, quien pregunta con `within` (HR-553n): el guardado de un movimiento de Caja, con
# su fila bloqueada, y la salida, el enlace y «Pago». `requests` topa la conexión y cada lectura (FX_TIMEOUT_S), no el
# DNS ni el total. Pasado, es como un BCU que no contesta: el fallo se guarda MISS_TTL y nadie espera otra vez
WITHIN_S = 10
_KEY = "kamra_uy:fx_fiscal"


@dataclass(frozen=True)
class FiscalRate:
	rate: Decimal  # pesos uruguayos por 1 unidad de la moneda
	day: date | None  # el día de la cotización del BCU (None en pesos)


class FxPendingError(ResidenceMissingError):
	"""Sin la cotización del BCU no se factura en dólares: la fila espera «Pending» y el barrido la reintenta.
	Hereda de ResidenceMissingError porque es la espera que `connector.process_reservation` ya sabe tratar (sin pasar a
	Finanzas); el texto que guarda la fila es FX_PENDING, no el de la residencia."""


def _now(property: str) -> datetime:
	"""La hora de la propiedad (Montevideo), que es la que decide qué día es el de la operación."""
	from kamra.no_show import property_now

	return property_now(property)


def _code(currency: str) -> int:
	code = bcu.FISCAL_CODES.get(currency)
	if code is None:
		raise ValueError(f"la moneda {currency!r} no se factura con CFE (solo UYU o USD)")
	return code


def _key(code: int, on: date) -> str:
	"""La clave de Redis de la cotización de una operación del día `on`. Con «:miss», por qué no está la del día hábil
	anterior según la última vez que se preguntó: mientras dura (MISS_TTL), no se vuelve a preguntar."""
	return f"{_KEY}:{code}:{bcu.FISCAL_SIDE}:{on.isoformat()}"


def _stored(code: int, on: date) -> bcu.BcuQuote | None:
	"""La cotización ya guardada para una operación del día `on`, sin preguntar a nadie."""
	# las dos claves caducan en Redis, pero set_value también las deja en frappe.local, que no caduca: se leen solo de Redis
	hit = frappe.cache.get_value(_key(code, on), expires=True, use_local_cache=False)
	return bcu.BcuQuote(date.fromisoformat(hit[1]), code, Decimal(hit[0]), Decimal(hit[0])) if hit else None


def _ask_bcu(code: int, on: date, within: float | None) -> list[bcu.BcuQuote]:
	"""Las cotizaciones que pide la de `on`, al BCU. Con `within`, en un hilo aparte que se espera como mucho esos
	segundos (TimeoutError): lo que no cubre el tope de `requests`, el DNS sobre todo. El hilo que se pasa sigue solo
	hasta que termine y su respuesta no se usa; no toca frappe (no tiene su contexto)."""
	import threading

	from kamra_uy.localization import uruguay

	if within is None:
		return uruguay.bcu_quotes([code], *bcu.fiscal_window(on))
	import kamra.ledger  # noqa: F401 -- lo importa bcu_quotes: aquí, con el contexto de frappe, no en el hilo
	import requests  # noqa: F401

	got: dict = {}

	def ask() -> None:
		try:
			got["quotes"] = uruguay.bcu_quotes([code], *bcu.fiscal_window(on))
		except BaseException as e:  # se relanza en quien espera
			got["error"] = e

	worker = threading.Thread(target=ask, name="kamra_uy.fx", daemon=True)
	worker.start()
	worker.join(within)
	if worker.is_alive():
		raise TimeoutError(f"más de {within:g} s")
	if "error" in got:
		raise got["error"]
	return got["quotes"]


def _lookup(code: int, on: date, now: datetime, within: float | None = None,
            again: bool = False) -> tuple[bcu.BcuQuote | None, str]:
	"""(la cotización de una operación del día `on`, por qué no es la del día hábil anterior). La guardada, si es la de ese
	día; si salta un día de semana o no hay, se pregunta al BCU como mucho cada MISS_TTL, y si no contesta vale la guardada.
	Con `again`, se pregunta siempre."""
	key = _key(code, on)
	# «:miss» antes que la cotización: quien la guarda escribe primero la cotización, así nadie lee «feriado» sin ella
	miss = frappe.cache.get_value(f"{key}:miss", expires=True, use_local_cache=False)
	hit = _stored(code, on)
	if not again:
		if hit and not bcu.skips_weekday(hit.day, on):
			return hit, ""
		if miss:
			return hit, miss
	try:
		quote = bcu.fiscal_quote(_ask_bcu(code, on, within), code, on, now)
		reason = "" if quote else "el BCU todavía no publicó la cotización del día anterior"
	except Exception as e:
		reason = f"el BCU no contestó ({type(e).__name__}: {e})"[:300]
		hit = _stored(code, on) or hit  # otra petición pudo guardarla, o una posterior, mientras esta esperaba
		if hit:
			frappe.logger("kamra_uy.fx").warning(f"cotización fiscal del {on}: sigue la del {hit.day}, {reason}")
			frappe.cache.set_value(f"{key}:miss", reason, expires_in_sec=MISS_TTL)
			return hit, reason
		quote = None
	if quote is None:
		if hit:
			frappe.cache.delete_value(key)
		frappe.logger("kamra_uy.fx").warning(f"sin cotización fiscal del {on}: {reason}")
		frappe.cache.set_value(f"{key}:miss", reason, expires_in_sec=MISS_TTL)
		return None, reason
	held = _stored(code, on) or hit
	if held and held.day > quote.day:
		quote = held  # nunca una más vieja que la ya tomada: una respuesta corta, o la de quien preguntó antes y acabó después
	rate = getattr(quote, bcu.FISCAL_SIDE.lower())
	frappe.cache.set_value(key, [str(rate), quote.day.isoformat()], expires_in_sec=HIT_TTL)
	if bcu.skips_weekday(quote.day, on):
		frappe.cache.set_value(f"{key}:miss", f"feriado: vale la última publicada, la del {quote.day}",
		                       expires_in_sec=MISS_TTL)
	return quote, ""


def fiscal_rate(property: str, currency: str, on: date | str | None = None,
                within: float | None = None) -> FiscalRate | None:
	"""Pesos uruguayos por 1 `currency` para facturar una operación del día `on` (por defecto, hoy en la propiedad), con
	el día de la cotización. En pesos, 1. None si todavía no hay cotización del BCU (nunca una fila manual ni con margen).
	`within`: lo más que se espera al BCU, todo junto (WITHIN_S)."""
	currency = (currency or "").strip().upper()
	if currency == HOME:
		return FiscalRate(Decimal(1), None)
	code = _code(currency)
	now = _now(property)
	day = now.date() if on is None else on if isinstance(on, date) else date.fromisoformat(str(on))
	quote, _ = _lookup(code, day, now, **({"within": within} if within is not None else {}))
	return FiscalRate(getattr(quote, bcu.FISCAL_SIDE.lower()), quote.day) if quote else None


def stored_rate(property: str, currency: str, on: date | str | None = None) -> Decimal | None:
	"""`fiscal_rate` sin preguntar a nadie: la cotización ya guardada (`_stored`), o None. Para las listas y la ficha
	(«Hoy», `kamra_uy.caja.saldo.paid_outside_of`), que no esperan al BCU; la que falta la pide `fetch_later` al fondo."""
	currency = (currency or "").strip().upper()
	if currency == HOME:
		return Decimal(1)
	day = _now(property).date() if on is None else on if isinstance(on, date) else date.fromisoformat(str(on))
	found = _stored(_code(currency), day)
	return getattr(found, bcu.FISCAL_SIDE.lower()) if found else None


def last_known(property: str, currency: str, on: date | str | None = None) -> Decimal | None:
	"""Mientras no está la cotización de una operación del día `on` (Redis reiniciado, un feriado hasta las 04:00, el BCU
	caído), la última guardada anterior a ella, o None: la de otro día (`_stored`) o la que la caja trajo del BCU
	(Exchange Rate «Online», sin su margen; está en la base, así que sobrevive a un reinicio), la más cercana. La de la
	caja de ese mismo día es la misma cotización del BCU. Nunca una tecleada, y nunca la red. SOLO para los saldos de Caja
	Mayor (`caja.saldo._worth`), que la cambian por la buena en cuanto llega: la factura espera a la suya (D-HR-74)."""
	currency = (currency or "").strip().upper()
	if currency == HOME:
		return Decimal(1)
	code = _code(currency)
	day = _now(property).date() if on is None else on if isinstance(on, date) else date.fromisoformat(str(on))
	at_home = frappe.get_cached_value("Property", property, "currency") == currency
	rows = frappe.get_all("Exchange Rate", filters={
		"property": property, "currency": HOME if at_home else currency, "source": "Online", "disabled": 0,
		"rate_date": ("<=", day), "market_rate": (">", 0)}, fields=["rate_date", "market_rate"],
		order_by="rate_date desc", limit=1)
	since = rows[0].rate_date if rows else day - timedelta(days=bcu.FISCAL_LOOKBACK_DAYS)
	for back in range(1, min((day - since).days, bcu.FISCAL_LOOKBACK_DAYS) + 1):
		if found := _stored(code, day - timedelta(days=back)):
			return getattr(found, bcu.FISCAL_SIDE.lower())
	if not rows:
		return None
	# la caja guarda unidades de la casa por 1 de la otra, a 9 decimales: a 4, los pesos que publicó el BCU
	rate = Decimal(str(rows[0].market_rate))
	return round(1 / rate if at_home else rate, 4)


def fetch_later(property: str, currency: str, on: date | str) -> None:
	"""Pide al fondo, una vez a la vez por día y moneda, la cotización que una lista no encontró guardada (`stored_rate`):
	la siguiente mirada ya la tiene. La lista no la espera."""
	day = on.isoformat() if isinstance(on, date) else str(on)
	frappe.enqueue("kamra_uy.fiscal.fx.fiscal_rate", queue="short", job_id=f"{_KEY}:{currency}:{day}",
	               deduplicate=True, property=property, currency=currency, on=day)


def quote(property: str, currency: str, on: date | str | None = None,
          within: float | None = None) -> tuple[str, str | None]:
	"""Lo que da `connector.fx_quote`: el tipo de cambio del CFE como texto y el día de su cotización, o FxPendingError
	si todavía no está (también si el BCU tarda más de `within` segundos)."""
	# `within` solo si se da: la forma de la llamada de siempre, la que sustituyen las pruebas fiscales (FiscalCase)
	found = fiscal_rate(property, currency, on, **({"within": within} if within is not None else {}))
	if found is None:
		raise FxPendingError(FX_PENDING)
	return model.fx_text(found.rate), found.day.isoformat() if found.day else None


def rate(property: str, currency: str, on: date | str | None = None) -> str:
	"""Pesos uruguayos por unidad de `currency`, el tipo de cambio que lleva el CFE."""
	return quote(property, currency, on)[0]


def diagnose(property: str, on: str | None = None) -> dict:
	"""Para el despliegue (`bench execute kamra_uy.fiscal.fx.diagnose --kwargs '{"property": "…"}'`): qué cotización del
	dólar toma hoy la factura y, si no hay, por qué. Pregunta al BCU aunque haya una guardada; si no contesta, dice por qué
	y la guardada sigue."""
	now = _now(property)
	day = date.fromisoformat(on) if on else now.date()
	code = _code("USD")
	found, reason = _lookup(code, day, now, again=True)
	return {"operation_day": day.isoformat(), "series": code, "side": bcu.FISCAL_SIDE,
	        "rate": str(getattr(found, bcu.FISCAL_SIDE.lower())) if found else None,
	        "bcu_day": found.day.isoformat() if found else None, "reason": reason}


def rate_origin(property: str, row: dict) -> dict | None:
	"""Gancho `kamra_rate_origin` (HR-558): de qué día del BCU es la cotización que recepción ve en sus convertidores (la
	barra, «Mostrar en» de la reserva y la cuenta). Es la de la caja de la fecha de negocio, que Kamra carga del BCU con la
	regla de la factura (D-HR-105, D-HR-127): la del último día del BCU anterior al de la operación; un sábado, la del
	viernes, y tras un feriado, la del último día que publicó. El día sale del dato (la cotización de `fiscal_rate`), nunca
	del calendario. Solo si el valor de la fila es esa misma cotización; si no (otra fuente, un margen) None, y Kamra
	enseña la fecha de negocio. Una fila tecleada a mano en Monedas no llega aquí (kamra.ledger.rate_origin).
	Lee SOLO lo guardado, nunca la red: el convertidor no espera al BCU. Sin la cotización guardada, None (la etiqueta de
	hoy); la guarda antes `warm`, cada 5 minutos, y la factura del día."""
	from kamra.ledger import home_currency

	currency = str(row.get("currency") or "").strip().upper()
	home = (home_currency(property) or "").strip().upper()
	foreign = {currency, home} - {HOME}
	if HOME not in (currency, home) or len(foreign) != 1 or next(iter(foreign)) not in bcu.FISCAL_CODES:
		return None
	day = row.get("rate_date")
	found = _stored(_code(next(iter(foreign))), day if isinstance(day, date) else date.fromisoformat(str(day)))
	pesos = getattr(found, bcu.FISCAL_SIDE.lower()) if found else None
	if not pesos:
		return None
	# la caja guarda unidades de la casa por 1 de la otra, a 9 decimales (kamra.ledger._fetch_rates)
	expected = float(pesos) if home == HOME else 1 / float(pesos)
	if abs(round(expected, 9) - float(row.get("rate") or 0)) > 5.01e-10:
		return None
	return {"source": "BCU", "date": found.day.isoformat()}


def warm() -> None:
	"""Programada cada 5 minutos (hooks.py, HR-558): pide la cotización de la factura del día de negocio de cada propiedad, para
	que `rate_origin` la encuentre guardada desde la primera mirada del día sin que el convertidor espere al BCU. Con la
	del día hábil anterior ya guardada no pregunta nada (7 días); tras un feriado pregunta cada vez, por si el BCU publica
	tarde la que faltaba; si el BCU no contesta, el fallo queda guardado MISS_TTL, lo dice el registro de `_lookup` y la
	etiqueta sigue con la que haya."""
	from kamra.business_date import get_business_date

	for property in frappe.get_all("Property", pluck="name"):
		for currency in bcu.FISCAL_CODES:
			fiscal_rate(property, currency, get_business_date(property))
