"""How a message to a guest writes its dates, amounts and links.

A date goes the way the guest reads it (01-01-2027 in Spanish and Portuguese,
1 Jan 2027 in English, where 06-01 reads as June 1), an amount with the
separators of the language ("US$ 1.210", in English "US$ 1,210"), and a link
alone on its line with a blank line above and below, so a phone can copy it.
"""

from frappe.utils import getdate

# the sign guests know each currency by; any other goes by its code
SIGNS = {"USD": "US$", "UYU": "$"}
EN_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def guest_language(res) -> str:
	"""Two letters: the booking's language, else the property's booking language,
	else the one these messages were always written in (the account's)."""
	import frappe

	from kamra.guest_contact import _language
	from kamra.panel_language import kept_lang

	return _language(res, frappe.db.get_value("Property", res.property, "booking_language")
	                 or kept_lang() or getattr(frappe.local, "lang", None))


def _site_language() -> str:
	from kamra.languages import site_language
	return site_language()


def guest_date(value, lang: str | None) -> str:
	"""01-01-2027 (es, pt), 1 Jan 2027 (en); ISO in a language without its own form."""
	if not value:
		return ""
	day, code = getdate(value), (lang or _site_language())[:2].lower()
	if code in ("es", "pt"):
		return f"{day.day:02d}-{day.month:02d}-{day.year}"
	return f"{day.day} {EN_MONTHS[day.month - 1]} {day.year}" if code == "en" else day.isoformat()


def guest_money(amount, currency: str | None, lang: str | None) -> str:
	"""«US$ 1.210» or «US$ 1.210,50»: the decimals only when there are any."""
	from kamra.localization import _with_separators, group_digits
	from kamra.pricing import advance_digits

	value, digits = float(amount or 0), advance_digits(currency)
	whole = round(value, digits) == round(value)
	text = _with_separators(group_digits(abs(value), currency == "INR", 0 if whole else digits), lang or _site_language())
	sign = SIGNS.get(currency or "", currency or "")
	return f"{sign} {'-' if value < 0 else ''}{text}".strip()


def blocks(*parts: str | None) -> str:
	"""The parts of a message one blank line apart: a link given as a part stands alone."""
	return "\n\n".join(p for p in parts if p)
