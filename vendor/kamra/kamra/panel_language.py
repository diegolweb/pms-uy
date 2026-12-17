"""The panel's language in the server's answers.

Frappe answers a signed-in user in their account's language, which is often not
the one the panel is shown in. The panel names its own in a header of every call
(frontend/src/lib/api.ts), and what a person reads on the screen comes in it. A
header and not `_lang`: that one would reach every method as an argument.

What is kept on a booking or sent to a guest does not follow the panel of whoever
pressed the button: it is written as before, in the account's language, inside
`kept_language()` or with `_(..., lang=kept_lang())`.
"""

from contextlib import contextmanager

import frappe

HEADER = "X-Kamra-Language"


def use_panel_language() -> None:
	"""before_request: answer in the language the panel names, when Kamra offers it."""
	code = frappe.get_request_header(HEADER)
	# a page that names the guest's own language (`_lang`) keeps it
	if not code or frappe.form_dict.get("_lang"):
		return
	from kamra.languages import known_codes
	# the server knows Simplified Chinese as "zh" (serverLang in the panel)
	if code not in {"zh" if c == "zh-CN" else c for c in known_codes()}:
		return
	frappe.local.kept_lang = frappe.local.lang
	frappe.local.lang = code


def kept_lang() -> str | None:
	"""The account's language while the panel's is in use; None when the one in use is
	already right (no panel, a background job, the desk's language)."""
	return getattr(frappe.local, "kept_lang", None)


@contextmanager
def speaking(lang: str):
	"""Everything written inside is in `lang`, what is kept too."""
	before = getattr(frappe.local, "lang", None), kept_lang()
	frappe.local.lang, frappe.local.kept_lang = lang, None
	try:
		yield
	finally:
		frappe.local.lang, frappe.local.kept_lang = before


@contextmanager
def kept_language():
	"""What is written inside is kept or sent: in the account's language, not the panel's.
	Also a decorator."""
	lang = kept_lang()
	if not lang:
		yield
		return
	with speaking(lang):
		yield
