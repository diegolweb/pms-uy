"""A module a property has turned off takes no new records through the API.

Hiding a module's screens is not enough: its methods and `/api/resource`
still create records (a front-desk user registering a recreation customer
in a hotel that runs rooms only). Every insert made inside a web request
passes here (`doc_events["*"]["before_insert"]`): a document of a module that
is off for ITS property is refused. Outside a request (migrations, patches,
background jobs, the console) nothing is checked, so a deploy never breaks;
reading and updating existing records is not touched.

Kamra modules are the ones in `api.ALL_MODULES` (`running_modules`). A
service that is not a Kamra module (recreation hangs off the front desk) is
off when the property's country pack lists it in `SERVICES_OFF`.
"""

from __future__ import annotations

import frappe
from frappe import _

# doctype name prefix -> module slug (the screens of the "fnb" and "events"
# apps and /recreation). Group Booking and Room Block stay out: the front
# desk books groups too. External POS Charge stays out: a third-party POS
# posting to rooms is not the hotel's own restaurant.
DOCTYPE_MODULE: tuple[tuple[str, str], ...] = (
	("Recreation ", "recreation"),
	("POS ", "fnb"),
	("Menu Item", "fnb"),
	("Menu Modifier", "fnb"),
	("Ingredient", "fnb"),
	("Kitchen Printer", "fnb"),
	("Banquet ", "events"),
	("Venue", "events"),
)


def _slug_for(doctype: str) -> str | None:
	for prefix, slug in DOCTYPE_MODULE:
		if doctype.startswith(prefix):
			return slug
	return None


def module_off(property: str, slug: str) -> bool:
	"""Whether this property has the module (or non-module service) off."""
	from kamra.api import ALL_MODULES, running_modules
	if slug in ALL_MODULES:
		return slug not in running_modules(property)
	from kamra.localization import pack_for
	return slug in getattr(pack_for(property), "SERVICES_OFF", ())


def refuse_when_off(doc, method=None) -> None:
	"""before_insert of every document: inside a web request, a document of a
	module that is off for its property is refused (403)."""
	if not getattr(frappe.local, "request", None):
		return
	slug = _slug_for(doc.doctype or "")
	if not slug:
		return
	property = doc.get("property")
	if not property:
		return
	if module_off(property, slug):
		frappe.throw(_("This is turned off for this property."), frappe.PermissionError)
