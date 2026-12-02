"""/whatsapp_connect: connect the hotel's number that already lives in the
WhatsApp Business app (coexistence) with Meta's Embedded Signup. The page
only opens Meta's popup and hands its one-use code and the account id to
kamra.whatsapp_onboarding.complete; the Meta app's secret never reaches it."""

from __future__ import annotations

import frappe
from frappe import _

from kamra import whatsapp

no_cache = 1
sitemap = 0


def get_context(context):
	if frappe.session.user == "Guest":
		frappe.local.flags.redirect_location = "/login?redirect-to=/whatsapp_connect"
		raise frappe.Redirect
	context.no_cache = 1
	context.title = _("Connect WhatsApp Business app")
	property = frappe.form_dict.get("property")
	if not property:
		names = frappe.get_all("Property", pluck="name", limit=2)
		if len(names) != 1:
			frappe.throw(_("Choose the property: add ?property= and its name to the address."))
		property = names[0]
	context.property = property
	context.app_id = frappe.conf.get("kamra_whatsapp_app_id") or ""
	context.config_id = frappe.conf.get("kamra_whatsapp_es_config_id") or ""
	context.graph_version = whatsapp.GRAPH_VERSION
	context.csrf_token = frappe.sessions.get_csrf_token()
	# the secret and the verify token stay in the site config: only checked here
	context.configured = bool(context.app_id and context.config_id
	                          and frappe.conf.get("kamra_whatsapp_app_secret")
	                          and frappe.conf.get("kamra_whatsapp_verify_token"))
	return context
