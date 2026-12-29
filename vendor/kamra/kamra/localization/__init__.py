"""Localization seam. The core PMS never knows about GST, VAT or fiscal
printers - it asks the country pack. Packs are resolved through the
`kamra_localization` hook (ERPNext regional_overrides style), so a future
`kamra_uae` app claims its country just by declaring the hook. Countries
without a pack fall back to a plain flat-tax `generic` pack.

Interface every pack implements (see india/):
  calculate_room_tax(property, room_type_doc, nightly_rate) -> Decimal
  fnb_tax_rate(property) -> float
  tax_rate_options(property) -> list[float]
  invoice_context(prop_doc) -> dict   (labels, service code, place of supply)
  locale(prop_doc) -> dict            (currency_symbol, locale, tax_label...)

Optional, for invoice printing - a pack that doesn't implement these gets
a sensible default from the accessors at the bottom of this file, so an
existing pack keeps working untouched:
  service_code_for(prop_doc, charge_type) -> dict | None   (per-LINE SAC/HSN)
  tax_split(prop_doc, buyer_tax_id) -> list[(label, share)]
  amount_in_words(prop_doc, amount) -> str

Optional country integrations - absent means "not offered in this country",
and the accessors refuse rather than fall back to another country's:
  PAYMENT_GATEWAYS = [...]; payment_provider(gateway) -> module
    (the module may offer cancel_link(settings, link_id),
     extend_link(settings, link_id, expires_at) and
     link_status(settings, link_id) -> {status, expires_at, reference} | None)
  tax_return_rows(property, from_date, to_date) -> list[dict]
  verify_tax_id(property, tax_id, business_name) -> dict
  verify_guest_id(property, guest, id_type, consent) -> dict

Optional withholding taxes a company payer deducts from a bill (#521):
  WITHHOLDING_TAXES = [{"code", "label", "rates": [...]}]

Optional official FX source. Absent means the open market feed
(kamra.ledger.market_rates):
  market_rates(home) -> (rates, as_of)
  rates: {ISO code: home-currency units per 1 foreign unit}
"""

import importlib
import inspect
from datetime import date

import frappe

from kamra.lost_race import no_way_back


def default_country() -> str:
	"""The install's own country (System Settings, set by the setup wizard),
	or "" - never a guess."""
	return (frappe.db.get_single_value("System Settings", "country") or "").strip()


def property_country(property: str | None) -> str:
	"""The property's country, else the install's, else ""."""
	country = ""
	if property:
		country = (frappe.get_cached_value("Property", property, "country") or "").strip()
	return country or default_country()


def pack_for(property: str | None = None):
	"""The country pack for a property. A property with no country takes the
	install's; with neither, the plain generic pack - never India by guess."""
	return pack_for_country(property_country(property))


def pack_for_country(country: str):
	mapping = frappe.get_hooks("kamra_localization") or {}
	target = mapping.get(country)
	if target:
		path = target[-1] if isinstance(target, (list, tuple)) else target
		try:
			return importlib.import_module(path)
		except ModuleNotFoundError:
			pass
	from kamra.localization import generic
	return generic


# ── optional pack behaviour, with defaults ───────────────────────────────
#
#   services_tax_rate(property) -> float   (laundry & other guest services)
# A pack that predates these keeps working: each accessor falls back to
# something correct-but-plain, so adding a country never means editing the
# invoice printer.


def services_tax_rate(pack, property: str | None) -> float:
	"""The tax rate on a guest service such as laundry. A pack can say so
	(India: 18% GST on services); otherwise the pack's standard rate - the
	one its F&B rate already resolves to in every flat-VAT country."""
	fn = getattr(pack, "services_tax_rate", None)
	if fn:
		return float(fn(property))
	return float(pack.fnb_tax_rate(property))


def store_id_number(pack, id_type: str | None, value: str | None) -> str | None:
	"""How a guest's ID number is kept. Core treats every ID as a plain card
	and keeps what was typed; a pack can hold a national ID differently
	(India: Aadhaar keeps only its last 4 digits). None means no rule."""
	fn = getattr(pack, "store_id_number", None)
	return fn(id_type, value) if fn else None


def read_id_scan(pack, text: str) -> dict | None:
	"""Guest fields from a national ID's own code (India: the Aadhaar QR).
	Core reads passport MRZ itself; None means the pack has no reader or
	the scan is not one it knows."""
	fn = getattr(pack, "read_id_scan", None)
	return fn(text) if fn else None


def home_country_iso3(pack) -> str | None:
	"""The 3-letter code a passport MRZ uses for the pack's own country."""
	return getattr(pack, "HOME_COUNTRY_ISO3", None)


def default_nationality(pack) -> str:
	return getattr(pack, "DEFAULT_NATIONALITY", "") or ""


def likely_nationality(pack) -> str:
	"""What a new guest profile starts with: the property country's own
	nationality, except where the stay's tax asks about the guest's document or
	home (asks_residence). There the guest says it, and nobody assumes it."""
	return "" if asks_residence(pack) else default_nationality(pack)


def money_text(property: str | None, amount, *, short: bool = False) -> str:
	"""An amount in the property's currency for server-written text (the
	activity log, alerts) - never a hardcoded rupee sign. With the currency's
	decimals, always, as the desk's screens write it ("US$61,00"); `short` drops
	them from a round amount, for a text a guest or a company gets. For reading only: its
	separators are the reader's (_reader_locale), so never parse or compare it."""
	symbol, currency, locale = "", "", None
	try:
		if property:
			prop = frappe.get_cached_doc("Property", property)
			loc = pack_for(property).locale(prop)
			symbol, currency = loc.get("currency_symbol") or "", loc.get("currency") or ""
			locale = loc.get("locale")
	except Exception:
		symbol = ""
	try:
		value = float(amount or 0)
	except (TypeError, ValueError):
		return f"{symbol}{amount}"
	digits = _with_separators(
		group_digits(abs(value), currency == "INR", None if short else currency_digits(currency)),
		_reader_locale(locale))
	return f"{'-' if value < 0 else ''}{symbol}{digits}"


def _reader_locale(property_locale: str | None, lang: str | None = None) -> str | None:
	"""The locale of who reads what is being written: the language in use (the
	user's, or the desk's inside notifications.in_desk_language), in the
	property's own variant when it is the same language ("es-UY" for "es").
	`lang`: of a document written in a language of its own."""
	if not lang and getattr(frappe.local, "job", None):
		frappe._("Total")  # a background job sets its user's language on its first translation
	lang = (lang or getattr(frappe.local, "lang", None) or "").replace("_", "-")
	if not lang or lang.split("-")[0] == (property_locale or "").split("-")[0]:
		return property_locale
	return lang


def _with_separators(text: str, locale: str | None) -> str:
	"""group_digits' 1,234.56 with the separators of `locale`: 1.234,56 in "es-UY"."""
	try:
		from babel.numbers import get_decimal_symbol, get_group_symbol

		where = (locale or "en").replace("-", "_")
		return text.translate({ord(","): get_group_symbol(where), ord("."): get_decimal_symbol(where)})
	except Exception:
		return text


def percent_text(value) -> str:
	"""A percentage for a server-written sentence, with the reader's decimal
	mark and no empty decimals: 0, 10, 2,5 in Spanish."""
	return _with_separators(f"{float(value or 0):g}", _reader_locale(None))


def money_locale(property: str | None) -> str | None:
	"""The locale the property's money is written in ("es-UY"), as the desk's
	screens use it; None when its pack names none."""
	try:
		prop = frappe.get_cached_doc("Property", property)
		return pack_for(property).locale(prop).get("locale") or None
	except Exception:
		return None


def format_amount(value, locale: str | None = None) -> str:
	"""An amount with two decimals and the separators of `locale`, as the
	desk's screens write money: 1.234,56 in "es-UY", 1,234.56 in "en-IN" or
	with no locale."""
	value = float(value or 0)
	if locale:
		try:
			from babel.numbers import format_decimal

			return format_decimal(round(value, 2), format="#,##0.00", locale=locale.replace("-", "_"))
		except Exception:
			pass
	return f"{value:,.2f}"


class Amount(float):
	"""An amount a translated sentence writes with a number format
	("Collect {0}{1:,.2f} before departure."): it prints itself with
	format_amount in its locale, so the sentence and its translations stay as
	they are and read the money as the screen around them does."""

	def __new__(cls, value, locale: str | None = None):
		amount = super().__new__(cls, float(value or 0))
		amount.locale = locale
		return amount

	def __format__(self, spec: str) -> str:
		return format_amount(float(self), self.locale)


def currency_digits(currency: str | None) -> int:
	"""How many decimals a currency is written with: 2, and 0 for one without
	cents (JPY, UGX), as the desk's screens do (money.ts, moneyDigits)."""
	try:
		from babel.numbers import get_currency_precision

		return get_currency_precision(currency) if currency else 2
	except Exception:
		return 2


def group_digits(value: float, lakh: bool = False, digits: int | None = None) -> str:
	"""11025 -> 11,025 and 28360.4 -> 28,360.40; with lakh, 120000 -> 1,20,000
	as the desk shows rupees. `digits`: always that many decimals (11,025.00)."""
	text = f"{value:,.2f}".removesuffix(".00") if digits is None else f"{value:,.{digits}f}"
	if not lakh:
		return text
	whole, _, frac = text.replace(",", "").partition(".")
	head, tail = whole[:-3], whole[-3:]
	groups = [head[max(i - 2, 0):i] for i in range(len(head), 0, -2)][::-1]
	return ",".join([*groups, tail]) + (f".{frac}" if frac else "")


def service_code_for(pack, prop_doc, charge_type: str | None = None):
	"""The tax service code for ONE line. A bill that mixes a room night,
	a restaurant cover and a laundry bag carries three different codes -
	printing the accommodation code against all of them is wrong."""
	fn = getattr(pack, "service_code_for", None)
	if fn:
		return fn(prop_doc, charge_type)
	return pack.invoice_context(prop_doc).get("service_code")


def tax_split(pack, prop_doc, buyer_tax_id: str | None = None):
	"""How the tax on this bill is named and divided - [(label, share)].
	Passed the buyer's tax id because in some countries who they are (and
	where) changes the answer."""
	fn = getattr(pack, "tax_split", None)
	if fn:
		return fn(prop_doc, buyer_tax_id)
	return pack.invoice_context(prop_doc)["split"]


def invoice_tax_note(pack) -> str:
	"""A line under the invoice on how tax is shown (India: GST inclusive),
	or "" where the pack has none."""
	return getattr(pack, "INVOICE_TAX_NOTE", None) or ""


def invoice_language(prop_doc) -> str:
	"""The language a bill is written in: the property's booking_language,
	else the site's language, else "en". Base code only ("pt-BR" -> "pt")."""
	language = (prop_doc.get("booking_language") or "").strip()
	if not language:
		language = (frappe.db.get_single_value("System Settings", "language") or "").strip()
	return (language.replace("_", "-").split("-")[0] or "en").lower()


def desk_language(property: str) -> str:
	"""The language the front desk is written to from a background job, where
	no user's language applies: the pack's DESK_LANGUAGE, else the bills'."""
	return getattr(pack_for(property), "DESK_LANGUAGE", None) or invoice_language(
		frappe.get_cached_doc("Property", property))


def amount_in_words(pack, prop_doc, amount, language: str | None = None) -> str:
	"""The invoice's amount in words, in `language` or the bills' (invoice_language).
	The pack's own speller if it has one (told the language if it asks for it);
	else num2words; else Kamra's English speller."""
	fn = getattr(pack, "amount_in_words", None)
	if fn:
		return fn(prop_doc, amount, **({"language": language} if language and _takes(fn, "language") else {}))
	from kamra.localization.words import amount_in_words as spell
	from kamra.localization.words import amount_in_words_in

	currency = pack.locale(prop_doc).get("currency") or ""
	return (amount_in_words_in(amount, currency, language or invoice_language(prop_doc))
	        or spell(amount, currency, indian=False))


# ── front-desk vocabulary: IDs and ways to pay ───────────────────────────
# A pack declares ID_TYPES / PAYMENT_MODES / DEFAULT_* as module constants.
# The desk offers Cash, Card and Bank Transfer everywhere. A pack may add
# its own instant / wallet modes (INSTANT_PAYMENT_MODES, e.g. India's UPI,
# Indonesia's QRIS): each must also be an option on Folio Payment, Cashier
# Transaction, Banquet Receipt and POS Order, and the till keeps them in
# their own bucket (Cashier Session.system_upi).

GENERIC_ID_TYPES = ["Passport", "National ID", "Driving License", "Other"]
# country-neutral visa kinds for a foreign guest; India adds OCI Card
GENERIC_VISA_TYPES = ["Visa", "e-Visa"]
GENERIC_PAYMENT_MODES = ["Cash", "Card", "Bank Transfer"]
# modes that are not a country's: any property may record them
CORE_PAYMENT_MODES = ("Cash", "Foreign Cash", "Card", "Bank Transfer", "OTA Prepaid",
                      "Company Credit", "Payment Link", "Cheque", "Other")


# Tax a company payer withholds from a bill and certifies later (#521):
# WITHHOLDING_TAXES = [{"code", "label", "rates": [percent, ...]}]. A pack
# without one still lets Finance record a plain withholding.
GENERIC_WITHHOLDING_TAXES = [{"code": "WHT", "label": "Tax withheld", "rates": []}]


def withholding_taxes(pack) -> list[dict]:
	return [dict(t) for t in getattr(pack, "WITHHOLDING_TAXES", None)
	        or GENERIC_WITHHOLDING_TAXES]


def id_types(pack) -> list[str]:
	return list(getattr(pack, "ID_TYPES", None) or GENERIC_ID_TYPES)


def visa_types(pack) -> list[str]:
	"""Visa / entry-document kinds a foreign guest may present here.
	India lists OCI Card; every other pack stays on Visa / e-Visa."""
	return list(getattr(pack, "VISA_TYPES", None) or GENERIC_VISA_TYPES)


def visa_labels(pack) -> dict:
	"""Section copy for the foreign-guest visa fields. A pack may name its
	own (India: Visa / OCI); otherwise the wording stays country-neutral."""
	types = visa_types(pack)
	return {
		"types": types,
		"section": getattr(pack, "VISA_SECTION", None) or "Visa",
		"hint": getattr(pack, "VISA_HINT", None)
		        or "A foreign guest: record the visa they entered on.",
		"number": getattr(pack, "VISA_NUMBER_LABEL", None) or "Visa number",
		"photo": getattr(pack, "VISA_PHOTO_LABEL", None) or "Photograph the visa",
	}


def instant_payment_modes(pack) -> list[str]:
	return list(getattr(pack, "INSTANT_PAYMENT_MODES", None) or [])


def card_payment_modes(pack) -> list[str]:
	"""The ways to pay that are a card: Card, and those a pack names for its
	own cards (CARD_PAYMENT_MODES, e.g. a local and a foreign card). A
	platform's virtual card is charged by one of them."""
	return ["Card", *(getattr(pack, "CARD_PAYMENT_MODES", None) or [])]


def payment_modes(pack) -> list[str]:
	modes = getattr(pack, "PAYMENT_MODES", None) or GENERIC_PAYMENT_MODES
	allowed = (*GENERIC_PAYMENT_MODES, *instant_payment_modes(pack))
	return [m for m in modes if m in allowed]


def virtual_card_payment_mode(pack) -> str | None:
	"""The way to pay a platform's virtual card is proposed with: the card a
	pack names for it (VIRTUAL_CARD_PAYMENT_MODE) where the property offers it,
	else its first card."""
	modes = payment_modes(pack)
	named = getattr(pack, "VIRTUAL_CARD_PAYMENT_MODE", None)
	return next((m for m in (named, *card_payment_modes(pack)) if m in modes), None)


def cash_denominations(pack) -> list[float]:
	"""The notes and coins a till counts at close (CASH_DENOMINATIONS),
	largest first. Empty where the pack names none: any value is counted."""
	return [float(v) for v in getattr(pack, "CASH_DENOMINATIONS", None) or ()]


def outlet_payment_modes(pack) -> list[str]:
	"""What a bill is settled with at an outlet (POS): cash, card, bank
	transfer and the pack's instant modes. A restaurant takes a transfer as
	the front desk does. Whatever a pack adds here must also be an option on
	POS Order's Payment Mode."""
	instant = instant_payment_modes(pack)
	return [m for m in payment_modes(pack)
	        if m in ("Cash", "Card", "Bank Transfer") or m in instant]


def assert_payment_mode(property: str, mode: str | None) -> None:
	"""Refuse a country's own mode (UPI and alike) where the property's
	pack does not offer it. The shared money writers call this."""
	if not mode or mode in CORE_PAYMENT_MODES:
		return
	modes = payment_modes(pack_for(property))
	if mode not in modes:
		frappe.throw(frappe._("{0} is not a payment mode here. Pick one of: {1}.")
		             .format(mode, ", ".join(modes)))


def default_currency(pack) -> str:
	"""The pack's home currency, for a property that has none set."""
	return getattr(pack, "DEFAULT_CURRENCY", None) or "USD"


def front_desk_vocabulary(pack) -> dict:
	visa = visa_labels(pack)
	return {
		"id_types": id_types(pack),
		# a help line per ID type, e.g. which copy of a national ID is fine
		"id_type_hints": dict(getattr(pack, "ID_TYPE_HINTS", None) or {}),
		"visa_types": visa["types"],
		"visa_section": visa["section"],
		"visa_hint": visa["hint"],
		"visa_number_label": visa["number"],
		"visa_photo_label": visa["photo"],
		"payment_modes": payment_modes(pack),
		"instant_payment_modes": instant_payment_modes(pack),
		"outlet_payment_modes": outlet_payment_modes(pack),
		"card_payment_modes": card_payment_modes(pack),
		"virtual_card_payment_mode": virtual_card_payment_mode(pack),
		"default_nationality": getattr(pack, "DEFAULT_NATIONALITY", "") or "",
		"adult_age": adult_age(pack),
		"minor_ids": minor_ids(pack),
		"asks_residence": asks_residence(pack),
		"residence_basis": residence_basis(pack),
	}


# ── where the guest lives, for tax ───────────────────────────────────────
#
# Some countries tax a stay by where the guest LIVES, not by nationality:
# in Uruguay a non-resident's room nights carry no VAT, a resident's do in
# high season. A pack like that asks the desk, and keeps the answer itself
# (its own fields). It implements all five:
#
#   guest_residence(reservation) -> dict | None   what the desk sees:
#       {"home_country": "Uruguay",
#        "declared": "resident" | "non_resident" | None,   said at booking
#        "country": "<Country>" | None,    the guest's country of residence
#        "can_declare": bool,              still before check-in
#        "missing": bool,                  check-in cannot go on without it
#        "photo_missing_tax": float | None}    the tax the stay carries only
#                                          because the photo of the document
#                                          is not on file (optional)
#   declare_residence(reservation, resident: bool)    an existing booking
#   residence_on_new_booking(doc, resident: bool)     a booking being made
#   quote_residence(quote, resident: bool, inputs) -> quote    (get_quote)
#       for a guest checking in right after (inputs["arriving"], with their
#       profile in inputs["guest"]) it may add `photo_missing_tax`, as above,
#       and `photo_missing_rates`, the tax % of each night without the photo
#   save_residence_country(guest, country)            at check-in
#
# A pack without them never asks: the desk screens show nothing.
#
# A pack that changes the tax of a booking's nights when it is saved also
# implements
#
#   quote_stay(quote, res) -> quote    a booking being priced again
#
# with that tax already on each night (`nightly`) and in the amounts, so the
# total the desk is shown before a change is the one the save leaves. `res`
# is the Reservation with its new dates or room on it and its old nights. It
# runs while the desk types: nothing is written and no service is asked.
#
# What the question is about is the pack's RESIDENCE_BASIS: "residence"
# (the default: where the guest lives) or "document" (the country that
# issued the guest's ID: Uruguay taxes by it, not by where the guest
# lives). The flow is the same, only the words change: "is the guest's
# document from Uruguay?" and the country that issued it. The desk gets it
# as `residence_basis` (vocabulary) and as `basis` (guest_residence).

RESIDENCE_BASES = ("residence", "document")


def asks_residence(pack) -> bool:
	return callable(getattr(pack, "guest_residence", None))


def residence_basis(pack) -> str:
	basis = getattr(pack, "RESIDENCE_BASIS", None)
	return basis if basis in RESIDENCE_BASES else RESIDENCE_BASES[0]


def guest_residence(pack, reservation: str):
	if not asks_residence(pack):
		return None
	out = pack.guest_residence(reservation)
	return {**out, "basis": residence_basis(pack)} if isinstance(out, dict) else out


def _resident(value) -> bool | None:
	""""1" / "0" (or a bool) from the desk; anything else is no answer."""
	if isinstance(value, bool):
		return value
	value = str(value if value is not None else "").strip()
	return {"1": True, "0": False}.get(value)


def declare_residence(pack, reservation: str, tax_resident) -> None:
	resident = _resident(tax_resident)
	if not asks_residence(pack) or resident is None:
		frappe.throw(frappe._("This property does not ask where the guest lives."))
	pack.declare_residence(reservation, resident)


def residence_on_new_booking(pack, doc, tax_resident) -> None:
	resident = _resident(tax_resident)
	if asks_residence(pack) and resident is not None:
		pack.residence_on_new_booking(doc, resident)


def quote_residence(pack, quote, tax_resident, inputs: dict):
	resident = _resident(tax_resident)
	if not asks_residence(pack) or resident is None:
		return quote
	return pack.quote_residence(quote, resident, inputs)


def quote_stay(pack, quote: dict, res) -> dict:
	taxed = getattr(pack, "quote_stay", None)
	return taxed(quote, res) if callable(taxed) else quote


def save_residence_country(pack, guest: str, country: str) -> None:
	if asks_residence(pack) and (country or "").strip():
		pack.save_residence_country(guest, country)


def price_by_document(pack, reservation: str) -> None:
	"""The desk has the document of a guest about to arrive: a pack whose tax
	goes by it implements price_by_document(reservation) and puts the booking's
	price right, whatever was said when booking, so that it is collected before
	the guest goes in and not at check-out."""
	price = getattr(pack, "price_by_document", None)
	if callable(price):
		price(reservation)


def guest_document_changed(guest: str | None = None, reservation: str | None = None) -> None:
	"""The guest's ID, or the photo of it, was just written (a plain write: no
	document event runs). Tell the pack of each stay in house it belongs to:
	the stay's, or every stay of that guest. A pack whose tax or invoice goes
	by the document implements guest_document_changed(reservation) and puts
	both right; it must not raise. One still to arrive (its check-in may have
	been undone) is told by arriving_document_changed(reservation)."""
	filters = {"name": reservation} if reservation else {"guest": guest}
	if not (reservation or guest):
		return
	for stay in frappe.get_all("Reservation", filters={**filters, "status": ("in", ("Checked In", "Confirmed"))},
	                           fields=["name", "property", "status"]):
		hook = "guest_document_changed" if stay.status == "Checked In" else "arriving_document_changed"
		tell = getattr(pack_for(stay.property), hook, None)
		if callable(tell):
			tell(stay.name)


def guest_document_deleted(guest: str | None = None, reservation: str | None = None) -> None:
	"""An admin is about to delete the photo of the guest's ID, still in its place: the stay's, or the profile's. Tell
	the pack of each stay that already checked in. A pack whose tax went by that photo implements
	guest_document_deleted(reservation) and remembers it was there, so that nothing already charged or invoiced
	changes, now or on the next save. If it raises, nothing is deleted."""
	if not (reservation or guest):
		return
	filters = {"name": reservation} if reservation else {"guest": guest}
	for stay in frappe.get_all("Reservation", filters={**filters, "status": ("in", ("Checked In", "Checked Out"))},
	                           fields=["name", "property"]):
		tell = getattr(pack_for(stay.property), "guest_document_deleted", None)
		if callable(tell):
			tell(stay.name)


def stay_company_changed(reservation: str) -> None:
	"""The company a stay bills to was just changed (api.change_stay_company, a
	plain write: no document event runs). A pack that has already invoiced the
	guest in house implements stay_company_changed(reservation) and issues the
	invoice again to the right buyer; it must not raise."""
	stay = frappe.db.get_value("Reservation", reservation, ["status", "property"], as_dict=True)
	tell = getattr(pack_for(stay.property), "stay_company_changed", None) \
		if stay and stay.status == "Checked In" else None
	if callable(tell):
		tell(reservation)


def document_country_field(pack) -> str | None:
	"""The Guest field where a pack that taxes or invoices by the document
	(RESIDENCE_BASIS "document") keeps the country that issued it: its
	DOCUMENT_COUNTRY_FIELD, a Link to Country. The guest profile shows and edits
	it, for a stay that never reaches check-in. None where nothing asks for it."""
	field = getattr(pack, "DOCUMENT_COUNTRY_FIELD", None)
	return field if field and frappe.get_meta("Guest").has_field(field) else None


def financial_year_start(pack, d) -> date:
	"""The first day of the financial year d falls in, from the pack's
	FINANCIAL_YEAR_START (month, day): 1 April 2026 for 10 Feb 2027 where
	the year runs from 1 April (India); 1 January where it has none."""
	from frappe.utils import getdate
	month, day = getattr(pack, "FINANCIAL_YEAR_START", (1, 1))
	d = getdate(d)
	start = date(d.year, month, day)
	return start if start <= d else date(d.year - 1, month, day)


def financial_year(pack, d) -> int:
	"""The year a date's financial year started in: 2026 for 10 Feb 2027
	where the year runs from 1 April (India), 2027 where it is the
	calendar year. Numbering that resets each year uses it."""
	return financial_year_start(pack, d).year


# ── children on the stay register (India DPDP s.9 and alike) ─────────────
# A minor is recorded with name and age only. ID details are kept only where
# registration law asks for them: by default for foreign nationals (Form C,
# TM30 and the like); a pack whose register covers every guest sets
# MINOR_IDS = "all", or "optional" where the desk keeps the ID of a child who
# has one and the check-in does not wait for it.

def adult_age(pack) -> int:
	return int(getattr(pack, "ADULT_AGE", 18))


def minor_ids(pack) -> str:
	return getattr(pack, "MINOR_IDS", "foreign")


def is_minor(pack, age) -> bool:
	try:
		return age not in (None, "") and int(age) < adult_age(pack)
	except (TypeError, ValueError):
		return False


def is_foreign_national(pack, nationality: str | None) -> bool:
	"""A guest whose stated nationality is not the property country's own
	("Indian" or a passport's "IND" in India). Blank is not foreign: the
	desk has not said. A pack with no home nationality (the generic pack,
	or a property whose country is empty) cannot tell locals from
	foreigners, so nobody is treated as foreign."""
	nat = (nationality or "").strip().casefold()
	if not nat:
		return False
	home = {(getattr(pack, "DEFAULT_NATIONALITY", "") or "").strip().casefold(),
	        (home_country_iso3(pack) or "").strip().casefold()} - {""}
	if not home:
		return False
	return nat not in home


def minor_id_kept(pack, nationality: str | None) -> bool:
	"""May ID details be recorded for a minor of this nationality?"""
	if minor_ids(pack) in ("all", "optional"):
		return True
	return _of_elsewhere(pack, nationality)


def minor_id_needed(pack, nationality: str | None) -> bool:
	"""Does the check-in wait for the ID of a minor of this nationality?"""
	return minor_ids(pack) == "all" or _of_elsewhere(pack, nationality)


def _of_elsewhere(pack, nationality: str | None) -> bool:
	home = (getattr(pack, "DEFAULT_NATIONALITY", "") or "").strip().casefold()
	nat = (nationality or "").strip().casefold()
	return bool(nat) and nat != home


def registration_card_required(pack) -> bool:
	"""Does registration law here expect a signed registration card (GRC)
	for every stay? The default for the guided check-in's GRC step."""
	return bool(getattr(pack, "REGISTRATION_CARD_REQUIRED", False))


def card_declaration(pack) -> bool:
	"""Does the guest who paid with a card of their own declare it on the registration card they sign
	(kamra.guest_card)? Only where the pack asks for it (CARD_DECLARATION)."""
	return bool(getattr(pack, "CARD_DECLARATION", False))


def fiscal_doctypes(pack) -> tuple[str, ...]:
	"""The pack's own tax and cash documents (an e-invoice, a receipt, a cash
	movement) - records the law keeps, so a booking one of them names is never
	deleted (api.delete_reservation). Kamra's own invoices live on the folio's
	ledger, which already blocks it."""
	return tuple(getattr(pack, "FISCAL_DOCTYPES", None) or ())


def privacy_terms(pack) -> dict:
	"""Who a guest complains to, and the statutory guest report (if any)
	the hotel files - for the privacy notice where data is collected."""
	return {
		"privacy_authority": getattr(pack, "PRIVACY_AUTHORITY", None)
		                     or "your local data protection authority",
		"guest_report": getattr(pack, "GUEST_REPORT", None),
		"adult_age": adult_age(pack),
		# languages a guest may read the notice in besides the page's own
		"notice_languages": list(getattr(pack, "NOTICE_LANGUAGES", None) or []),
	}


def validate_id_type(property: str | None, id_type: str | None):
	"""An ID type must be one this property's country recognises. Values
	already on file are never re-checked - only new writes."""
	if not id_type:
		return
	allowed = id_types(pack_for(property))
	if id_type not in allowed:
		frappe.throw(
			frappe._("Unknown ID type {0}. Use one of: {1}.").format(
				id_type, ", ".join(allowed)))


def validate_visa_type(property: str | None, visa_type: str | None):
	"""A visa / entry-document type must be one this property's country
	pack lists. Empty clears the field; India alone accepts OCI Card."""
	if not visa_type:
		return
	allowed = visa_types(pack_for(property))
	if visa_type not in allowed:
		frappe.throw(
			frappe._("Pick a visa type: {0}.").format(
				", ".join(frappe._(v) for v in allowed)))


# ── country integrations: payment gateways, tax returns, verification ────
# The core keeps the entry points (create a link, settle it, export a
# return, check an ID); the pack decides whether the country has the
# integration at all and which provider runs it.


def _not_offered(what: str):
	frappe.throw(frappe._("{0} is not available for this property's country.")
	             .format(what))


def payment_gateways(pack) -> list[str]:
	"""Online gateways the desk may configure in this country."""
	if not getattr(pack, "payment_provider", None):
		return []
	return list(getattr(pack, "PAYMENT_GATEWAYS", None) or [])


def _provider(pack, gateway: str | None):
	if not gateway or gateway not in payment_gateways(pack):
		_not_offered(frappe._("The {0} payment gateway").format(gateway or "online"))
	return pack.payment_provider(gateway)


def create_gateway_link(pack, settings, return_url: str | None = None,
                        expires_at=None, guest_page: bool = False,
                        **link) -> tuple[str, str]:
	"""A live payment link on the property's own gateway account.
	Returns (link id, url). `return_url`, where the gateway sends the guest
	after paying, and `expires_at`, when the link stops charging, reach
	providers whose create_link takes them; the others keep their own page
	and their own expiry. `guest_page` asks for the hotel's own payment page
	instead of the gateway's, for providers that offer one."""
	provider = _provider(pack, settings.gateway)
	if return_url and _takes(provider.create_link, "return_url"):
		link["return_url"] = return_url
	if expires_at and _takes(provider.create_link, "expires_at"):
		link["expires_at"] = expires_at
	if guest_page and _takes(provider.create_link, "guest_page"):
		link["guest_page"] = True
	no_way_back()
	return provider.create_link(settings, **link)


def _takes(fn, name: str) -> bool:
	"""Whether `fn` accepts the keyword `name` (by name or through **kwargs)."""
	try:
		params = inspect.signature(fn).parameters
	except (TypeError, ValueError):
		return False
	return name in params or any(
		p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def cancel_gateway_link(pack, settings, link_id: str) -> dict:
	"""Annul a live link on the property's gateway, so it no longer charges.
	Providers that cannot annul a link refuse; the provider's own refusal
	(an unreachable gateway, a link already paid) raises as well."""
	provider = _provider(pack, settings.gateway)
	if not getattr(provider, "cancel_link", None):
		frappe.throw(frappe._("This gateway cannot annul payment links."))
	# no no_way_back: annulled twice, put off twice or asked twice, a link stands as after the first time
	return provider.cancel_link(settings, link_id)


def extend_gateway_link(pack, settings, link_id: str, expires_at) -> bool:
	"""Keep a live link charging until `expires_at` (a naive datetime in the
	system time zone). False when its provider cannot; its own refusal raises."""
	provider = _provider(pack, settings.gateway)
	if not getattr(provider, "extend_link", None):
		return False
	provider.extend_link(settings, link_id, expires_at)
	return True


def gateway_cancels_links(pack, gateway: str | None) -> bool:
	"""Whether the gateway's provider can annul a live link (cancel_link)."""
	return bool(getattr(_provider(pack, gateway), "cancel_link", None))


def gateway_link_status(pack, settings, link_id: str) -> dict | None:
	"""What the gateway says of a link now ({status, expires_at, reference,
	pending_since}), or None when its provider cannot say or does not answer.
	`reference` is the payment it was paid with, named as verify_webhook names
	it; empty when there is none or the provider does not know.
	`pending_since` (ISO 8601) is when the guest made a payment the gateway
	has not settled yet (a card in review); empty when there is none."""
	provider = _provider(pack, settings.gateway)
	if not getattr(provider, "link_status", None):
		return None
	return provider.link_status(settings, link_id)


def gateway_tells_link_status(pack, gateway: str | None) -> bool:
	"""Whether the gateway's provider can say how a link stands (link_status)."""
	return bool(getattr(_provider(pack, gateway), "link_status", None))


def test_gateway_link(pack, gateway: str | None, link_id: str) -> str:
	"""Where a test-mode link points - nothing is charged."""
	return _provider(pack, gateway).test_link(link_id)


def gateway_info(pack, gateway: str | None) -> dict:
	"""What Settings shows beside the keys: webhook URL, signup link."""
	return _provider(pack, gateway).info()


def _gateway_provider_any(gateway: str):
	"""The provider for a gateway name, from whichever pack offers it. A
	webhook names its gateway before it names a property."""
	mapping = frappe.get_hooks("kamra_localization") or {}
	for target in mapping.values():
		path = target[-1] if isinstance(target, (list, tuple)) else target
		try:
			pack = importlib.import_module(path)
		except ModuleNotFoundError:
			continue
		if gateway in payment_gateways(pack):
			return pack.payment_provider(gateway)
	return None


def parse_payment_webhook(gateway: str, payload: bytes, headers: dict,
                          settings_for) -> dict | None:
	"""A gateway's "paid" callback, verified against the property's own
	keys. Returns {folio, property, link_id, amount}, or None when the
	event is not a payment we act on. A bad signature raises."""
	provider = _gateway_provider_any(gateway)
	if not provider:
		return None
	folio = provider.webhook_folio(payload)
	# a banquet milestone link carries "VB:<function>:<term>" (kamra.banquet_ops)
	banquet = (folio or "").startswith("VB:")
	if banquet:
		function = folio[3:].partition(":")[0]
		property = frappe.db.get_value("Venue Booking", function, "property")
		if not property:
			return None
	elif not folio or not frappe.db.exists("Folio", folio):
		return None
	else:
		property = frappe.db.get_value("Folio", folio, "property")
	if gateway not in payment_gateways(pack_for(property)):
		return None
	settings = settings_for(property)
	if settings.gateway != gateway:
		frappe.throw(frappe._("This property does not take payments through {0}.")
		             .format(gateway), frappe.PermissionError)
	paid = provider.verify_webhook(settings, payload, headers)
	if not paid:
		return None
	return {"folio": folio, "property": property, **paid}


def tax_return_rows(pack, property: str | None, from_date: str, to_date: str):
	fn = getattr(pack, "tax_return_rows", None)
	if not fn:
		_not_offered(frappe._("The tax return export"))
	return fn(property, from_date, to_date)


def verify_tax_id(pack, property: str, tax_id: str, business_name: str = ""):
	if not verify_released():
		frappe.throw(frappe._("Kamra Verify isn't available yet."))
	fn = getattr(pack, "verify_tax_id", None)
	if not fn:
		_not_offered(frappe._("Tax ID verification"))
	return fn(property, tax_id, business_name)


def verify_guest_id(pack, property: str, guest: str, id_type: str,
                    consent: int = 0):
	if not verify_released():
		frappe.throw(frappe._("Kamra Verify isn't available yet."))
	fn = getattr(pack, "verify_guest_id", None)
	if not fn:
		_not_offered(frappe._("Guest ID verification"))
	return fn(property, guest, id_type, consent)


def verify_released() -> bool:
	"""Kamra Verify isn't released yet: its hub service isn't live. Until it
	is, every Verify button, the Settings page and the endpoints stay off
	unless a site opts in with `kamra_verify_enabled: 1` in site config."""
	return bool(frappe.conf.get("kamra_verify_enabled"))


def integrations(pack) -> dict:
	"""Which country integrations this property has - so the desk shows a
	Verify button or a gateway picker only where they exist."""
	verify = verify_released()
	return {
		"payment_gateways": payment_gateways(pack),
		"tax_return": bool(getattr(pack, "tax_return_rows", None)),
		"verify_tax_id": verify and bool(getattr(pack, "verify_tax_id", None)),
		"verify_guest_id": verify and bool(getattr(pack, "verify_guest_id", None)),
	}


def supported_countries() -> list[dict]:
	"""Countries with a dedicated pack, and what picking one sets up - the
	setup wizard and Settings offer these. Anything else runs on the
	generic pack with the currency the operator chooses."""
	mapping = frappe.get_hooks("kamra_localization") or {}
	out = []
	for country, target in mapping.items():
		path = target[-1] if isinstance(target, (list, tuple)) else target
		try:
			pack = importlib.import_module(path)
		except ModuleNotFoundError:
			continue
		ctx = pack.invoice_context(frappe._dict(name=None))
		out.append({
			"country": country,
			"currency": getattr(pack, "DEFAULT_CURRENCY", None),
			"timezone": getattr(pack, "DEFAULT_TIMEZONE", None),
			"tax_label": ctx.get("tax_label"),
			"tax_id_label": ctx.get("tax_id_label"),
		})
	return sorted(out, key=lambda c: c["country"])


# ── statutory e-invoicing hooks ──────────────────────────────────────────
# A pack that must report invoices to its tax authority (Saudi ZATCA, and
# tomorrow others) implements on_invoice_issued / on_invoice_cancelled /
# on_pos_bill_paid. The core calls these after the bill is final; a
# failure is logged loudly but never stops the desk closing a bill - the
# record can be regenerated, a guest kept waiting at checkout cannot.


def _hook_record(name: str, args: tuple):
	"""The record an e-invoicing hook works on - whose buyer its error may
	quote: the bill (a folio), a POS order, or the printed source."""
	if name == "invoice_print_block" and len(args) >= 2:
		return (args[0], args[1])
	if not args:
		return None
	return ("POS Order" if name == "on_pos_bill_paid" else "Folio", args[0])


def _hook(pack, name, *args):
	fn = getattr(pack, name, None)
	if not fn:
		return None
	# all-or-nothing: a half-written record would fork the invoice chain
	sp = f"einv_{name}"
	frappe.db.savepoint(sp)
	try:
		return fn(*args)
	except Exception:
		frappe.db.rollback(save_point=sp)
		from kamra.privacy import guest_traceback
		frappe.log_error(title=f"e-invoicing: {name} failed",
		                 message=guest_traceback(_hook_record(name, args)))
		return None


def on_invoice_issued(pack, folio_name: str):
	return _hook(pack, "on_invoice_issued", folio_name)


def on_invoice_cancelled(pack, folio_name: str, invoice_number: str,
                         reason: str):
	return _hook(pack, "on_invoice_cancelled", folio_name, invoice_number,
	             reason)


def on_pos_bill_paid(pack, order_name: str, tax_rate: float):
	return _hook(pack, "on_pos_bill_paid", order_name, tax_rate)


def on_pos_refund(pack, refund_name: str):
	"""Money went back on a paid outlet bill (kamra.pos_refunds)."""
	return _hook(pack, "on_pos_refund", refund_name)


def invoice_title(pack) -> str:
	"""What a settled bill is called. "Tax Invoice" only where the law asks
	for those words (a pack sets INVOICE_TITLE); everywhere else "Invoice"."""
	return getattr(pack, "INVOICE_TITLE", "Invoice")


def invoice_print_block(pack, source_doctype: str, source_name: str,
                        number: str | None = None):
	"""Whatever the authority requires ON the printed bill (ZATCA's QR and
	bilingual title) - None where nothing is required."""
	return _hook(pack, "invoice_print_block", source_doctype, source_name,
	             number)


# ── the folio's tax receipt, where someone else issues it ────────────────
#
# In some countries the receipt the tax office counts is not the hotel's
# bill: Uruguay's CFE is issued by an e-invoicing provider at check-in, and
# it can wait (no answer yet, contingency, the guest's residence missing).
# A pack like that implements
#
#   folio_fiscal_documents(folio) -> dict | None
#       {"title": "<what the receipt is called>",
#        "state": "pending" | "contingency" | "issued" | "attention",
#        "text": "<the state in words>", "notice": "<what the desk must do>",
#        "documents": [{"label": "<its type>", "state": <as above>,
#                       "number": "<series and number>" | None,
#                       "text": str, "url": "<its PDF>" | None, "date": str | None}],
#        "link": {"label": str, "url": str} | None}   the pack's own page for it
#
# and the folio shows it in a card of its own, open or settled, on screen.
# It is never the printed block of invoice_print_block (ZATCA's QR), which
# stays where it is. A state the desk does not know reads as "pending" -
# never as issued. A pack may also give the desk pages of its own, for the
# menu:
#
#   desk_pages(property) -> [{"label": str, "url": str, "roles": [str]}]
#
# Links go to this site ("/...") or over https; anything else is dropped.

FISCAL_STATES = ("pending", "contingency", "issued", "attention")


def _fiscal_state(value) -> str:
	return value if value in FISCAL_STATES else "pending"


def _safe_url(value) -> str | None:
	url = str(value or "").strip()
	if (url.startswith("/") and not url.startswith("//")) or url.startswith("https://"):
		return url
	return None


def _text(value) -> str:
	return str(value or "").strip()


def folio_fiscal_documents(pack, folio: str):
	raw = _hook(pack, "folio_fiscal_documents", folio)
	if not raw:
		return None
	link = raw.get("link") or {}
	link_url = _safe_url(link.get("url"))
	return {
		"title": _text(raw.get("title")),
		"state": _fiscal_state(raw.get("state")),
		"text": _text(raw.get("text")),
		"notice": _text(raw.get("notice")),
		"documents": [{
			"label": _text(doc.get("label")),
			"state": _fiscal_state(doc.get("state")),
			"number": _text(doc.get("number")) or None,
			"text": _text(doc.get("text")),
			"url": _safe_url(doc.get("url")),
			"date": _text(doc.get("date")) or None,
		} for doc in raw.get("documents") or []],
		"link": {"label": _text(link.get("label")), "url": link_url}
		if link_url and _text(link.get("label")) else None,
	}


def desk_pages(pack, property: str) -> list[dict]:
	fn = getattr(pack, "desk_pages", None)
	if not callable(fn):
		return []
	try:
		pages = fn(property) or []
	except Exception:
		frappe.log_error(title="localization: desk_pages failed",
		                 message=frappe.get_traceback())
		return []
	return [{"label": _text(p.get("label")), "url": _safe_url(p.get("url")),
	         "roles": [str(r) for r in p.get("roles") or []]}
	        for p in pages if _text(p.get("label")) and _safe_url(p.get("url"))]


# ── the desk menu a property actually uses ───────────────────────────────
#
# Kamra's apps cover every kind of property; one hotel uses a part of them.
# A pack may say which, by user profile, with a constant
#
#   DESK_PANEL = {
#     "profiles": [{                      first match wins
#       "id": str,
#       "roles": [str, ...],              the roles that pick it
#       "only": bool,                     and every Kamra role the user holds is one of them
#       "apps": [{"app": "<Kamra app id>",
#                 "groups": [{"title": "<sidebar group, English>" | "",
#                             "paths": ["/route", ...]}]}],
#       "also": ["/prefix", ...],         open by address, not in the menu
#       "home": {"top"|"left"|"right"|"hidden": [widget id]} | None,
#     }],
#     "charge_types": [str, ...] | None,  the folio's hand-posted charges, the first preset
#   }
#
# The desk only ever REMOVES with it: a page shows when Kamra already gives it
# to that user and the profile lists it. A user no profile matches keeps
# Kamra's menu less the pages no profile lists. No list, or a broken one: the
# desk as it ships. Paths not starting with "/" are dropped.

_HOME_KEYS = ("top", "left", "right", "hidden")


def _paths(value) -> list[str]:
	return [p for p in (str(x).strip() for x in value or []) if p.startswith("/")]


def _desk_profile(raw: dict) -> dict | None:
	pid = _text(raw.get("id"))
	roles = [_text(r) for r in raw.get("roles") or [] if _text(r)]
	if not pid or not roles:
		return None
	home = raw.get("home")
	return {
		"id": pid,
		"roles": roles,
		"only": bool(raw.get("only")),
		"apps": [{
			"app": _text(a.get("app")),
			"groups": [{"title": _text(g.get("title")), "paths": _paths(g.get("paths"))}
			           for g in a.get("groups") or []],
		} for a in raw.get("apps") or [] if _text(a.get("app"))],
		"also": _paths(raw.get("also")),
		"home": {k: [_text(w) for w in home.get(k) or [] if _text(w)] for k in _HOME_KEYS}
		if isinstance(home, dict) else None,
	}


def desk_panel(pack) -> dict | None:
	raw = getattr(pack, "DESK_PANEL", None)
	if raw is None:
		return None
	try:
		if not isinstance(raw, dict):
			raise TypeError(f"DESK_PANEL is a {type(raw).__name__}, not a dict")
		profiles = [p for p in (_desk_profile(r) for r in raw.get("profiles") or []) if p]
		charges = [_text(c) for c in raw.get("charge_types") or [] if _text(c)]
		return {"profiles": profiles, "charge_types": charges or None}
	except Exception:
		frappe.log_error(title="localization: desk_panel failed", message=frappe.get_traceback())
		return None


# ── the pack's own fields on a company ───────────────────────────────────
#
# A country may need more about a company than its tax ID (Uruguay: a travel
# agency's certificate and until when it is valid). A pack like that adds its
# custom fields to Corporate Account and implements
#
#   company_fields(property) -> list[dict]
#
# each with `field`, `type` ("file", "date" or "data") and, by language code, `labels`
# and optionally `hints`. The company form shows them after the tax ID.


def company_fields(pack, property: str) -> list[dict]:
	fn = getattr(pack, "company_fields", None)
	if not callable(fn):
		return []
	meta = frappe.get_meta("Corporate Account")
	return [{"field": f["field"], "type": f["type"], "labels": f["labels"], "hints": f.get("hints") or {}}
	        for f in fn(property) or [] if f["type"] in ("file", "date", "data") and meta.has_field(f["field"])]


# ── the currency a stay is invoiced in ───────────────────────────────────
#
# Prices, the folio and every payment stay in the property's currency. In
# some countries the tax invoice may still go out in another one: Uruguay
# invoices in dollars or in pesos, and its CFE goes out at check-in, so the
# desk picks it before the guest is checked in. A pack like that implements
#
#   invoice_currency(reservation) -> dict | None
#       {"title": "<what the choice is called>", "text": "<why the proposal>",
#        "options": [{"code": "USD", "label": str, "note": "<the rate used>"},
#                    ...],
#        "currency": "<the code proposed>"}
#   set_invoice_currency(reservation_doc, code) -> None
#       kamra.api.check_in calls it with the desk's pick before it saves the
#       reservation as checked in, so the pack's own hooks see the pick.
#
# The guided check-in shows the choice on its last screen when there are two
# or more currencies to pick from. A pick the pack did not offer is refused;
# with nothing offered at all (no choice, or none any more) a pick is ignored.

def _currency_code(value) -> str:
	code = str(value or "").strip().upper()
	return code if len(code) == 3 and code.isalpha() else ""


def invoice_currency(pack, reservation: str):
	fn = getattr(pack, "invoice_currency", None)
	if not callable(fn):
		return None
	try:
		raw = fn(reservation)
	except Exception:
		frappe.log_error(title="localization: invoice_currency failed",
		                 message=frappe.get_traceback())
		return None
	if not raw:
		return None
	options, codes = [], []
	for option in raw.get("options") or []:
		code = _currency_code(option.get("code"))
		if code and code not in codes:
			codes.append(code)
			options.append({"code": code, "label": _text(option.get("label")) or code,
			                "note": _text(option.get("note"))})
	if len(options) < 2:
		return None
	proposed = _currency_code(raw.get("currency"))
	return {"title": _text(raw.get("title")), "text": _text(raw.get("text")),
	        "options": options, "currency": proposed if proposed in codes else codes[0]}


def set_invoice_currency(pack, doc, currency) -> None:
	offer = invoice_currency(pack, doc.name)
	if not offer:
		# nothing to pick here (the pack offers no choice, or no longer does): a
		# pick from a desk screen opened before is ignored, not a reason to refuse
		# the check-in
		return
	code = _currency_code(currency)
	if code not in [o["code"] for o in offer["options"]]:
		frappe.throw(frappe._("This property does not invoice in {0}.").format(
			str(currency or "").strip() or "-"))
	pack.set_invoice_currency(doc, code)
