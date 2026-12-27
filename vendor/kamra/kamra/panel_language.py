"""The panel's language in the server's answers.

Frappe answers a signed-in user in their account's language, which is often not
the one the panel is shown in. The panel names its own in a header of every call
(frontend/src/lib/api.ts), and what a person reads on the screen comes in it. A
header and not `_lang`: that one would reach every method as an argument.

What is kept on a booking or sent to a guest does not follow the panel of whoever
pressed the button: it is written as before, in the account's language, inside
`kept_language()` or with `_(..., lang=kept_lang())`.

A page opened with no session (Frappe's sign-in, a "not found", an error) comes in
the site's language, not in the browser's, unless one was picked.
"""

from contextlib import contextmanager

import frappe
from frappe import _

HEADER = "X-Kamra-Language"


def _panel_code() -> str | None:
	"""The language the panel names, when Kamra offers it."""
	code = frappe.get_request_header(HEADER)
	# a page that names the guest's own language (`_lang`) keeps it
	if not code or frappe.form_dict.get("_lang"):
		return None
	from kamra.languages import known_codes
	# the server knows Simplified Chinese as "zh" (serverLang in the panel)
	return code if code in {"zh" if c == "zh-CN" else c for c in known_codes()} else None


def _picked_language() -> str | None:
	"""The language asked for by hand on a page: `?_lang=` or Frappe's language picker."""
	from frappe.translate import get_all_languages, get_lang_code, get_preferred_language_cookie

	asked = frappe.form_dict.get("_lang")
	if code := asked and get_lang_code(asked):
		return code
	cookie = get_preferred_language_cookie()
	return cookie if cookie in get_all_languages() else None


def use_site_language() -> None:
	"""before_request: a page with no session is in the site's language. Frappe takes the
	browser's. What the website and the guest pages ask (/api) keeps the guest's, and so do
	the pages that read the browser's language themselves."""
	request = getattr(frappe.local, "request", None)
	if not request or frappe.session.user != "Guest" or request.path.startswith("/api/"):
		return
	from kamra.languages import site_language
	frappe.local.lang = _picked_language() or site_language()


def sign_in_title(context) -> None:
	"""update_website_context: Frappe leaves the tab of its sign-in page as "Login", and offers there a link by email for
	a forgotten password, which staff don't have (kamra.staff)."""
	if context.get("path") != "login":
		return
	if context.get("title") == "Login":
		context.title = _("Login")
	context.colocated_css = (context.get("colocated_css") or "") + '\na[href="#forgot"] { display: none; }\n'


def at_sign_in(login_manager=None) -> None:
	"""before_login: Frappe signs in before it sets a language, so its refusals and the email
	of the second step came in English. The panel's, else the site's. Not when the code of
	that step comes back: the panel compares Frappe's own words (signInError in api.ts)."""
	if not getattr(frappe.local, "request", None) or frappe.form_dict.get("tmp_id"):
		return
	from kamra.languages import site_language
	frappe.local.lang = _panel_code() or _picked_language() or site_language()


def maintenance_in_site_language(response=None, request=None) -> None:
	"""after_request: Frappe stops a request during maintenance before it sets a language, so
	its page came in English."""
	if (getattr(response, "status_code", None) != 503 or not frappe.local.conf.maintenance_mode
			or "text/html" not in (response.content_type or "")):
		return
	from kamra.languages import site_language
	lang = site_language()
	if lang == frappe.local.lang:
		return
	from frappe.utils.response import handle_session_stopped
	frappe.local.lang = lang
	response.set_data(handle_session_stopped().get_data())


def use_panel_language() -> None:
	"""before_request: answer in the language the panel names, when Kamra offers it."""
	code = _panel_code()
	if not code:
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
