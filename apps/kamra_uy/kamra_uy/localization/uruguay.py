"""Uruguay: IVA, pesos uruguayos, vocabulario de recepción y tipo de cambio del BCU para Kamra.

Lo resuelve `kamra.localization.pack_for_country("Uruguay")` porque kamra_uy declara el hook `kamra_localization`
(hooks.py) y se instala después de kamra.

Qué cubre:
- IVA: habitación 10 % y comida, bebida y servicios 22 %, configurables por propiedad (`Property.uy_iva_room_pct` y
  `Property.uy_iva_standard_pct`). Un tipo de habitación con `tax_percent` distinto de 0 manda sobre la tasa de
  habitación. Las tasas de la India de Kamra (`gst_rate_low`/`gst_rate_high`) no se leen nunca: una propiedad nueva
  cotizaría al 5 % sin que nadie lo notara.
- La noche se cotiza SIN IVA para todos (`calculate_room_tax` = 0; D-HR-40 y su aviso A6, HR-239): la reserva web, la
  de recepción, su anticipo y el enlace de pago. El IVA de cada noche lo pone el check-in con lo que factura core
  (`fiscal.connector.adjust_iva`, HR-28). Con `Property.rates_include_tax` se sigue sacando la tasa de habitación del
  precio configurado, como hasta ahora; así el precio que Kamra manda al channel manager no cambia en ningún caso.
- Etiquetas de la cuenta («IVA», «RUT»), su título y su pie, y el importe en letras en español.
- Documentos (cédula como «National ID», DNI argentino, RG brasileño, pasaporte) y modos de pago «Tarjeta local» y
  «Tarjeta extranjera», que van en INSTANT_PAYMENT_MODES porque `localization.payment_modes` solo deja pasar los
  genéricos y los instantáneos; fixtures/property_setter.json los añade a los Select de Kamra que guardan el modo.
- `market_rates(home)`: las cotizaciones del BCU para la carga de cambio de Kamra (`ledger._fetch_rates`), con su
  margen, su respaldo manual y su caché de siempre. Qué código, qué lado (TCC/TCV) y qué día usa se configura en
  `site_config.json`, clave `kamra_uy_bcu` = {"codes": {...}, "side": "TCC", "day_offset": 1}, sin tocar código. Es el
  cambio de la caja, no el de la factura: el CFE lleva la cotización fija de D-HR-74 (kamra_uy.fiscal.fx, HR-348), que
  no lee esa clave ni el Exchange Rate.

- La residencia del huésped en recepción (HR-304; kamra.localization, «where the guest lives»): `guest_residence`,
  `declare_residence`, `residence_on_new_booking`, `quote_residence` y `save_residence_country`, de
  kamra_uy.booking.residence. Con ellas Kamra pregunta en la reserva por teléfono si el DOCUMENTO del huésped es de
  Uruguay (y cotiza el 10 % del residente como la reserva en línea), lo deja declarar en una reserva ya hecha (la de una
  plataforma) y pide en el check-in el país que emitió el documento, sin el cual el check-in no se hace. Lo que pregunta
  es el documento y no dónde vive (D-HR-74): `RESIDENCE_BASIS = "document"` le da a Kamra esas palabras (HR-361).
  `quote_stay` pone ese IVA en las noches cada vez que Kamra vuelve a poner precio a una reserva (fechas, habitación,
  precios por noche): la vista previa dice el total que queda guardado (HR-441).
- La moneda de la factura (HR-316; kamra.localization, «the currency a stay is invoiced in»): `invoice_currency` y
  `set_invoice_currency`, de kamra_uy.fiscal.api. Recepción elige en la última pantalla del check-in si la factura sale
  en dólares o en pesos (por defecto, dólares del 16 de noviembre al domingo de Turismo y pesos el resto del año); los
  importes se convierten con la cotización del BCU que carga Kamra y el CFE lleva su tipo de cambio. Los precios siguen
  en la moneda de la propiedad (D-HR-60).
- El CFE en el folio y /facturas desde el menú (HR-307; kamra.localization, «the folio's tax receipt»):
  `folio_fiscal_documents` da la tarjeta del CFE de la reserva (pendiente, en contingencia o emitido con su serie y
  número, y el aviso de la residencia), que el folio pinta aparte de la factura impresa, y `desk_pages` pone «Facturas
  pendientes» en el menú de recepción. De kamra_uy.fiscal.api.

Qué NO cubre (otras fichas): el IVA de cada noche, que decide el motor de IVA de core con el país de residencia del
huésped (`Guest.residence_country`), las fechas y el comprador; el CFE y su envío a DGI. Mercado Pago es la pasarela
de `PAYMENT_GATEWAYS` (kamra_uy/payments, HR-30).

"""

from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

import frappe
from frappe.utils import getdate, nowdate

from kamra_uy.pure import bcu, uy_tax, words_es

DEFAULT_CURRENCY = "UYU"
# HR-465: los impuestos por tramos de la India, que aquí no se leen nunca: no salen en «Configuración → Finanzas»
UNUSED_SETTINGS = ("gst_mode", "gst_slab_threshold", "gst_rate_low", "gst_rate_high")
# HR-465 (P-13 de D-HR-129): el hotel no tiene restaurante ni banquetes; nacen apagados. Los grupos van en Recepción. Lo
# que una propiedad elija en «Configuración → Módulos» manda; lo ya guardado lo apaga el parche sin_restaurante_ni_banquetes
MODULES_OFF = ("fnb", "events")
# HR-477: el panel de Kamra del hotel (qué ve recepción y qué ve administración). La lista vive y se edita en
# kamra_uy/panel.py; Kamra la lee de aquí (kamra.localization.desk_panel) y la sirve en property_locale
from kamra_uy.panel import DESK_PANEL  # noqa: E402, F401
# las monedas que más traen los huéspedes; Settings, Finance, Exchange rates las cambia. El peso va también: en una
# propiedad en dólares es la moneda extranjera que más se cobra, y sin él la carga diaria no traía nunca su cambio
# (HR-348; Kamra quita de la lista la moneda de la propiedad)
FX_CURRENCIES = ["UYU", "USD", "ARS", "BRL", "EUR"]
DEFAULT_TIMEZONE = "America/Montevideo"
DEFAULT_NATIONALITY = "Uruguayan"
# el idioma de los avisos a recepción que salen de un trabajo, sin usuario (kamra.localization.desk_language)
DESK_LANGUAGE = "es"
# HR-479b (D-HR-32: solo alojamiento): servicios que no son módulos de Kamra y aquí están apagados; recreación cuelga
# de Recepción, no de ALL_MODULES. Sin altas por la API (kamra.module_gate)
SERVICES_OFF = ("recreation",)
# el código de país que usa la MRZ de un pasaporte o una cédula uruguaya (con él, el escaneo del documento marca en el
# check-in si lo emitió Uruguay)
HOME_COUNTRY_ISO3 = "URY"
# recepción pregunta por el país del DOCUMENTO del huésped, no por dónde vive (D-HR-74; kamra.localization
# residence_basis): «¿El documento del huésped es de Uruguay?», «Documento extranjero» y «País del documento» (HR-361)
RESIDENCE_BASIS = "document"
# HR-460: el país del documento también se escribe en la ficha del huésped (la seña de quien canceló no pasa por el check-in)
DOCUMENT_COUNTRY_FIELD = "uy_document_country"
# «National ID» es la cédula de identidad uruguaya; DNI argentino y RG brasileño; Passport lo usa id_scan
ID_TYPES = ["National ID", "DNI", "RG", "Passport", "Other"]
# el documento de un menor uruguayo se guarda si lo dan, y el check-in no lo exige: el registro del Ministerio del Interior
# (decreto 390/013) es de todos los huéspedes, también los niños (86C)
MINOR_IDS = "optional"
PAYMENT_MODES = ["Cash", "Tarjeta local", "Tarjeta extranjera", "Bank Transfer"]
# el origen de la tarjeta lo lee el motor de IVA al facturar; la caja las suma en su cajón de instantáneos
INSTANT_PAYMENT_MODES = ["Tarjeta local", "Tarjeta extranjera"]
# y son las tarjetas: con una de ellas se cobra la tarjeta virtual de una plataforma, y lo cobrado ahí no se le devuelve al
# huésped (HR-448e: la noche que añadió el hotel vuelve por el medio con que la pagó él)
CARD_PAYMENT_MODES = ["Tarjeta local", "Tarjeta extranjera"]
# D-HR-203: quien pagó con SU tarjeta lo declara en la hoja del check-in que firma, con sus últimos 4 números, en
# el idioma de la hoja (kamra.guest_card)
CARD_DECLARATION = True
# la virtual la emite la plataforma, fuera del país: su cobro se propone con la extranjera (HR-509b)
VIRTUAL_CARD_PAYMENT_MODE = "Tarjeta extranjera"

# la pasarela de cobro en línea: Kamra pide el enlace y recibe los avisos a través del servicio de cobros (HR-30)
PAYMENT_GATEWAYS = ["Mercado Pago"]
# lo fiscal y la caja: una reserva que nombra uno de estos no se elimina nunca (kamra.api.delete_reservation, HR-491)
FISCAL_DOCTYPES = ("UY CFE", "UY Receipt", "UY Cash Movement")


def payment_provider(gateway: str):
	"""El módulo de la pasarela (lo importa aquí dentro: el paquete se carga también donde no hace falta)."""
	if gateway == "Mercado Pago":
		from kamra_uy.payments import mercadopago

		return mercadopago
	frappe.throw(f"La pasarela {gateway} no se ofrece en Uruguay.")
NOTICE_LANGUAGES = ["es", "pt", "en"]
# aprobado con D-HR-48 (22-11): hasta el CFE, este papel no debe parecer una factura fiscal
INVOICE_TITLE = "Detalle de cuenta"
INVOICE_FOOTER = ("Este documento no es un comprobante fiscal. El comprobante fiscal electrónico (CFE) se emite por "
                  "separado.")
# el título y el pie, en los otros idiomas del huésped: translations/*.csv; el total en letras, aquí
_WORDS = {
	"pt": ("menos ", "com", "pt_BR", {"UYU": "pesos uruguaios", "USD": "dólares americanos"}),
	"en": ("minus ", "and", "en", {"UYU": "Uruguayan pesos", "USD": "US dollars"}),
}
CURRENCY_SYMBOLS = {"UYU": "$", "USD": "US$"}
BCU_LOOKBACK_DAYS = 10
FX_FALLBACK = "Today's rates are unchanged; type them in on the Currency Desk."


def _property_rates(property) -> dict:
	if not property:
		return {}
	from kamra.reads import once  # una vez por lista («Hoy», «Por cobrar»), no por cada noche de cada estancia

	return once(("uy rates", property), lambda: frappe.db.get_value(
		"Property", property, ["uy_iva_room_pct", "uy_iva_standard_pct", "rates_include_tax"], as_dict=True)) or {}


def _number(value: Decimal):
	return int(value) if value == value.to_integral_value() else float(value)


def calculate_room_tax(property, room_type_doc, nightly_rate) -> Decimal:
	"""El IVA con que Kamra cotiza una noche (`kamra.pricing.room_gst_rate`): 0, salvo con precios con IVA incluido
	(`uy_tax.quoted_room_rate`, HR-239)."""
	rates = _property_rates(property)
	room_type_pct = room_type_doc.get("tax_percent") if room_type_doc else None
	return uy_tax.quoted_room_rate(bool(rates.get("rates_include_tax")), room_type_pct, rates.get("uy_iva_room_pct"))


def fnb_tax_rate(property) -> float:
	return float(uy_tax.standard_rate(_property_rates(property).get("uy_iva_standard_pct")))


def services_tax_rate(property) -> float:
	return fnb_tax_rate(property)


def tax_rate_options(property) -> list:
	rates = _property_rates(property)
	room = uy_tax.room_rate(None, rates.get("uy_iva_room_pct"))
	standard = uy_tax.standard_rate(rates.get("uy_iva_standard_pct"))
	return [_number(r) for r in sorted({Decimal(0), room, standard})]


def invoice_context(prop_doc) -> dict:
	return {
		"tax_label": "IVA",
		"tax_id_label": "RUT",
		"service_code": None,
		"sac": None,
		"place_of_supply": None,
		"split": [("iva", Decimal("1"))],
		"footer": INVOICE_FOOTER,
	}


def _currency(prop_doc) -> str:
	return (prop_doc.get("currency") or DEFAULT_CURRENCY).strip().upper()


def locale(prop_doc) -> dict:
	currency = _currency(prop_doc)
	symbol = CURRENCY_SYMBOLS.get(currency)
	if not symbol:
		symbol = (frappe.db.get_value("Currency", currency, "symbol") or "").strip() or f"{currency} "
	return {
		"currency_symbol": symbol,
		"locale": "es-UY",
		"currency": currency,
		"tax_label": "IVA",
		"tax_id_label": "RUT",
		"tax_rates": tax_rate_options(prop_doc.get("name")),
		# HR-490: el diálogo de check-out de Kamra pide primero a Caja Mayor que salde el folio (kamra_uy.caja.saldo)
		"caja_settles": True,
		# 86C: «Descargar CSV para el Ministerio del Interior» en Alojados (kamra_uy.guest_register)
		"guest_register": True,
		# 88F: el portal no admite a nadie sin fecha de nacimiento; el check-in lo avisa, sin bloquear
		"guest_register_birth": bool(prop_doc.get("uy_register_birth_required")),
	}


def amount_in_words(prop_doc, amount, language: str = "es") -> str:
	"""El total de la cuenta en letras, en el idioma del huésped (HR-518b: en pt e inglés, con su mismo orden). Un total negativo es real y la cuenta lo dice tal cual, con «menos» delante:
	un folio con solo el descuento del cupón asentado al reservar y el depósito, antes de la llegada o tras cancelar,
	suma menos que cero (HR-405: la vista del folio se quedaba sin abrir). Nada se redondea a cero ni se inventa; un
	importe que no es un número sigue sin escribirse. Ningún comprobante fiscal (CFE) usa estas letras: solo el
	«Detalle de cuenta», que no es un comprobante fiscal."""
	value = Decimal(str(amount or 0))
	negative = value.is_finite() and value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) < 0
	currency = _currency(prop_doc)
	if language in _WORDS:
		minus, joined, cardinals, names = _WORDS[language]
		if currency in names:
			from num2words import num2words

			whole, cents = divmod(int((abs(value) * 100).to_integral_value(ROUND_HALF_UP)), 100)
			spelled = num2words(whole, lang=cardinals).replace(",", "")
			return f"{minus if negative else ''}{names[currency]} {spelled} {joined} {cents:02d}/100"
	words = words_es.amount_in_words(abs(value), currency)
	return f"menos {words}" if negative else words


def _bcu_config() -> tuple[dict[str, int], str, int]:
	conf = frappe.conf.get("kamra_uy_bcu") or {}
	codes = {str(k).upper(): int(v) for k, v in (conf.get("codes") or bcu.DEFAULT_CODES).items()}
	side = str(conf.get("side") or "TCC").upper()
	day_offset = int(conf.get("day_offset", 1))
	if day_offset < 0:
		raise ValueError("kamra_uy_bcu.day_offset no puede ser negativo")
	return codes, side, day_offset


def _bcu_session(intermediate: str = bcu.BCU_INTERMEDIATE_PEM):
	"""Una sesión de `requests` que además conoce el intermedio que el servidor del BCU no manda. La verificación es la de
	siempre (certificado, nombre y las raíces de certifi, que pone `requests`): el intermedio solo completa la cadena, que
	tiene que acabar en una de esas raíces. Si el BCU lo manda o cambia de emisor, sobra y no estorba."""
	import ssl

	import requests
	from requests.adapters import HTTPAdapter
	from urllib3.util.ssl_ import create_urllib3_context

	context = create_urllib3_context()
	context.load_verify_locations(cadata=intermediate)
	# sin esto (Python 3.13+), el intermedio valdría como raíz por sí solo
	context.verify_flags &= ~ssl.VERIFY_X509_PARTIAL_CHAIN

	class BcuAdapter(HTTPAdapter):
		def init_poolmanager(self, *args, **kwargs):
			super().init_poolmanager(*args, ssl_context=context, **kwargs)

	session = requests.Session()
	session.mount("https://", BcuAdapter())
	return session


def bcu_quotes(codes, since, until) -> list[bcu.BcuQuote]:
	"""Las cotizaciones del BCU de `codes` entre dos fechas. La respuesta es ajena: con tope de tiempo y de tamaño, sin
	redirecciones. Cualquier fallo lanza (de red, HTTP o una respuesta que no es la esperada)."""
	from kamra.ledger import FX_MAX_BYTES, FX_TIMEOUT_S

	body = bcu.request_body(sorted({int(c) for c in codes}), since, until)
	with _bcu_session() as session:
		r = session.post(bcu.BCU_URL, data=body, timeout=FX_TIMEOUT_S, stream=True, allow_redirects=False,
		                 headers={"Content-Type": "text/xml; charset=utf-8", "SOAPAction": bcu.SOAP_ACTION})
		r.raise_for_status()
		reply = r.raw.read(FX_MAX_BYTES + 1, decode_content=True)
	if len(reply) > FX_MAX_BYTES:
		raise ValueError("reply too large")
	return bcu.parse_cotizaciones(reply)


def market_rates(home: str) -> tuple[dict, str | None]:
	"""Las cotizaciones del BCU como unidades de `home` por 1 unidad extranjera, y la fecha de la cotización usada.
	Lo llama `kamra.ledger` en vez de su proveedor abierto (la caja de recepción; la factura usa otra, la de
	kamra_uy.fiscal.fx). Ante cualquier fallo, el mismo aviso de respaldo manual de Kamra."""
	try:
		home = (home or "").strip().upper()
		if not (len(home) == 3 and home.isalpha()):
			raise ValueError(f"home currency {home!r} is not an ISO code")
		codes, side, day_offset = _bcu_config()
		today = getdate(nowdate())
		quotes = bcu_quotes(codes.values(), today - timedelta(days=BCU_LOOKBACK_DAYS), today)
		wanted = [*codes, bcu.HOME]
		rates = bcu.rates_for_home(quotes, home, wanted, codes, side, today, day_offset)
		if not rates:
			raise ValueError(f"el BCU no trae cotizaciones para {home}")
		as_of = bcu.as_of(quotes, today, day_offset)
	except Exception as e:
		frappe.throw(f"Could not fetch exchange rates ({type(e).__name__}: {e}). {FX_FALLBACK}")
	return {currency: float(rate) for currency, rate in rates.items()}, (as_of.isoformat() if as_of else None)



# ── la residencia del huésped en recepción (HR-304) ─────────────────────────────────────────────────────────────
def guest_residence(reservation: str):
	from kamra_uy.booking import residence

	return residence.desk_residence(reservation)


def declare_residence(reservation: str, resident: bool) -> None:
	from kamra_uy.booking import residence

	residence.declare(reservation, resident)


def residence_on_new_booking(doc, resident: bool) -> None:
	from kamra_uy.booking import residence

	residence.on_new_booking(doc, resident)


def quote_residence(quote: dict, resident: bool, inputs: dict) -> dict:
	from kamra_uy.booking import residence

	return residence.quote_for(quote, resident, inputs)


def quote_stay(quote: dict, res) -> dict:
	from kamra_uy.booking import residence

	return residence.quote_stay(quote, res)


def price_by_document(reservation: str) -> None:
	from kamra_uy.booking import residence

	residence.by_document(reservation)


def save_residence_country(guest: str, country: str) -> None:
	from kamra_uy.booking import residence

	residence.save_country(guest, country)


def guest_document_changed(reservation: str) -> None:
	from kamra_uy.fiscal import events

	events.on_document_changed(reservation)


def guest_document_deleted(reservation: str) -> None:
	from kamra_uy.booking import residence

	residence.photo_deleted(reservation)


def arriving_document_changed(reservation: str) -> None:
	from kamra_uy.fiscal import events

	events.on_arriving_document_changed(reservation)


def stay_company_changed(reservation: str) -> None:
	from kamra_uy.fiscal import events

	events.on_stay_company_changed(reservation)


# ── el CFE en el folio y /facturas desde el menú (HR-307) ──────────────────────────────────────────────────────────
def folio_fiscal_documents(folio: str):
	from kamra_uy.fiscal import api

	return api.folio_fiscal_documents(folio)


def desk_pages(property: str) -> list:
	from kamra_uy.fiscal import api

	return api.desk_pages(property)


def company_fields(property: str) -> list:
	from kamra_uy.fiscal import agency

	return agency.FORM


# ── la moneda de la factura (HR-316) ─────────────────────────────────────────────────────────────────────────────
def invoice_currency(reservation: str):
	from kamra_uy.fiscal import api

	return api.invoice_currency(reservation)


def set_invoice_currency(doc, currency: str) -> None:
	from kamra_uy.fiscal import api

	api.set_invoice_currency(doc, currency)
