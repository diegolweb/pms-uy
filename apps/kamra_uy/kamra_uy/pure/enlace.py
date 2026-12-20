"""«Enlaces de reserva» de Kamra hacia la web del hotel (HR-474), sin frappe.

El generador de la pantalla «Motor de reservas → Enlaces» arma un enlace a la página de reserva de la WEB del hotel
(no a la /book de Kamra) con fechas, personas, habitación, cupón y etiqueta de origen. Necesita dos cosas del servidor:

- `paginas`: dónde está esa página en cada idioma. La dirección de la web sale del primer origen de la site config
  `booking_return_origins` (la misma que deja volver del pago a la web) + la ruta fija de cada idioma (`RUTAS`, el
  campo `ruta` de `web/content/{es,pt,en}/reservar.md`).
- `vigentes`: los cupones (Discount Voucher) que se pueden ofrecer hoy. Las reglas son las de `pure.voucher.motivo`
  (no se copian): fuera los desactivados, vencidos y agotados; dentro los que empiezan más adelante. El descuento lo
  valida y calcula siempre Kamra al buscar y al reservar; aquí solo se elige qué cupón poner en el enlace.

Y para el importe que pagará el huésped (HR-529): `fuera_de_la_web` y `sin_sitio`, por qué no lo hay. Para el precio a
medida (HR-561): `centimos`, `reparte` (entre las habitaciones) y `por_noches` (entre las noches), sumas exactas.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from kamra_uy.pure.voucher import _day, motivo

RUTAS: dict[str, str] = {"es": "/reservar", "pt": "/pt/reservar", "en": "/en/book"}

# `https://host[:puerto]`: sin usuario, ruta, consulta ni fragmento
_ORIGEN = re.compile(r"https://[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?(?::\d{1,5})?")

# un número de estadía que ninguna reserva alcanza: así `motivo` no descarta un cupón por sus noches mínimas
_SIN_TOPE_NOCHES = 10**6
MAX_ANTELACION = 730  # días: el tope del buscador de la web (web/src/booking/reglas.ts)


def paginas(origenes) -> dict[str, str] | None:
	"""La reserva de la web en cada idioma: el PRIMER origen de `booking_return_origins` (`https://host[:puerto]`,
	sin ruta, consulta ni fragmento; una «/» final se quita, como hace Kamra al leerla) + RUTAS. Cualquier otra forma
	(None, lista vacía, http, con ruta, no str) → None."""
	if not isinstance(origenes, (list, tuple)) or not origenes:
		return None
	primero = origenes[0]
	if not isinstance(primero, str):
		return None
	origen = primero.strip()
	if origen.endswith("/"):
		origen = origen[:-1]
	if not _ORIGEN.fullmatch(origen):
		return None
	return {idioma: origen + ruta for idioma, ruta in RUTAS.items()}


def _fecha(valor) -> str | None:
	dia = _day(valor)
	return dia.isoformat() if dia else None


def vigentes(vales: list[dict], hoy: date) -> list[dict]:
	"""Los cupones que se pueden ofrecer hoy, ordenados por `voucher_code`: los que `voucher.motivo(v, hoy, 10**6)`
	da por buenos (None) o como «aun-no». Fuera «inactivo», «vencido» y «agotado». Cada uno como
	{"code", "discount_type", "value", "valid_from", "valid_to", "min_nights", "max_uses", "times_used"} con las
	fechas en AAAA-MM-DD o None y los números como int/float."""
	salida = []
	for v in vales:
		m = motivo(v, hoy, _SIN_TOPE_NOCHES)
		if m is not None and m["reason"] != "aun-no":
			continue
		salida.append({
			"code": v["voucher_code"],
			"discount_type": v["discount_type"],
			"value": float(v.get("value") or 0),
			"valid_from": _fecha(v.get("valid_from")),
			"valid_to": _fecha(v.get("valid_to")),
			"min_nights": int(v.get("min_nights") or 1),
			"max_uses": int(v.get("max_uses") or 0),
			"times_used": int(v.get("times_used") or 0),
		})
	return sorted(salida, key=lambda c: c["code"])


def fuera_de_la_web(llegada: date, hoy: date) -> dict | None:
	"""HR-529: las llegadas que la web no busca (web/src/booking/reglas.ts, motivosDe): pasadas o a más de MAX_ANTELACION
	días. {"code": "past" | "far"} o None."""
	if llegada < hoy:
		return {"code": "past"}
	return {"code": "far"} if (llegada - hoy).days > MAX_ANTELACION else None


def sin_sitio(filas: list[dict], capacidad: dict[str, int], personas: int, una: bool) -> dict:
	"""HR-529: por qué no se puede reservar, como lo dice la web (reglas.ts, impedimentoDe y nadaLibre): no caben, la estadía
	mínima, el motivo de Kamra (una fecha cerrada) o que no quedan. `filas`, las de search_stay; `una`, la habitación del
	enlace ya elegida. {"code": "capacity" | "party" | "nights" | "closed" | "full", "n"?, "text"?}."""
	caben = [f for f in filas if personas <= capacidad.get(f["room_type"], 0)]
	if filas and not caben:
		return {"code": "capacity" if una else "party", "n": max(capacidad.get(f["room_type"], 0) for f in filas)}
	minimos = [int(f["minimum_nights"]) for f in caben if f.get("minimum_nights")]
	if minimos:
		return {"code": "nights", "n": min(minimos)}
	motivo_ = next((f["reason"].strip() for f in caben if f.get("rooms_left") and (f.get("reason") or "").strip()), None)
	return {"code": "closed", "text": motivo_} if motivo_ else {"code": "full"}


# ---- HR-561: el precio a medida de un enlace ---------------------------------------------------------------------------
CENTIMO = Decimal("0.01")


def centimos(valor) -> Decimal | None:
	"""El precio escrito como Decimal de 2 decimales, o None si no es un número finito mayor que 0 con 2 decimales como
	mucho."""
	try:
		d = Decimal(str(valor).strip())
	except (InvalidOperation, ValueError):
		return None
	if not d.is_finite() or d <= 0 or d != d.quantize(CENTIMO):
		return None
	return d.quantize(CENTIMO)


def reparte(total: Decimal, habituales: list) -> list[Decimal]:
	"""`total` repartido entre las habitaciones en proporción a su precio habitual, al céntimo; la última se lleva lo que
	deja el redondeo, así que suman `total` exacto. Sin precios habituales (todos 0), a partes iguales."""
	pesos = [Decimal(str(h)) for h in habituales]
	suma = sum(pesos)
	if suma <= 0:
		pesos, suma = [Decimal(1)] * len(pesos), Decimal(len(pesos))
	partes = [(total * p / suma).quantize(CENTIMO, rounding=ROUND_HALF_UP) for p in pesos[:-1]]
	return [*partes, total - sum(partes)]


def por_noches(precio: Decimal, noches: list[date]) -> list[dict]:
	"""El precio de una habitación entre sus noches por igual, al céntimo; la última noche se lleva el redondeo.
	[{"date": "AAAA-MM-DD", "price": "123.45"}], la forma de `night_prices` de Kamra."""
	cada = (precio / len(noches)).quantize(CENTIMO, rounding=ROUND_HALF_UP)
	precios = [cada] * (len(noches) - 1) + [precio - cada * (len(noches) - 1)]
	return [{"date": d.isoformat(), "price": str(p)} for d, p in zip(noches, precios, strict=True)]
