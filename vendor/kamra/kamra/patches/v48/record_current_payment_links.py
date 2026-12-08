"""HR-429: each folio's current payment link (Folio.payment_link_id, from
before Payment Link Record existed) gets its record, so the desk sees it in
the list, can annul it, and a new link replaces it. A link its gateway
already reports as paid is recorded Paid - otherwise every later link on
that folio would be refused as «already paid». Links replaced before this
patch get no record (they expire on their own; a payment on one is posted
as it always was). Safe to rerun."""

import frappe


def execute():
	frappe.reload_doc("kamra", "doctype", "payment_link_record")
	from kamra import localization as loc
	from kamra.payments import RECORD

	folios = frappe.get_all("Folio", filters={"payment_link_id": ("is", "set")}, fields=[
		"name", "reservation", "property", "payment_link_id", "payment_link_url", "payment_link_amount"])
	for f in folios:
		if frappe.db.exists(RECORD, {"link_id": f.payment_link_id}):
			continue
		currency = frappe.get_cached_value("Property", f.property, "currency") \
			or loc.default_currency(loc.pack_for(f.property))
		frappe.get_doc({
			"doctype": RECORD, "link_id": f.payment_link_id, "folio": f.name,
			"reservation": f.reservation, "property": f.property,
			"amount": f.payment_link_amount or 0, "currency": currency,
			"url": f.payment_link_url, "state": _state(f.property, f.payment_link_id),
		}).insert(ignore_permissions=True)


def _state(property: str, link_id: str) -> str:
	"""Paid if the gateway says so now; Open otherwise, also when it cannot
	be asked (no gateway, test mode, unreachable)."""
	from kamra import localization as loc

	try:
		name = frappe.db.get_value("Payment Gateway Settings", {"property": property, "enabled": 1})
		settings = frappe.get_doc("Payment Gateway Settings", name) if name else None
		if not settings or settings.test_mode:
			return "Open"
		live = loc.gateway_link_status(loc.pack_for(property), settings, link_id) or {}
	except Exception:
		frappe.clear_last_message()
		return "Open"
	return "Paid" if live.get("status") == "paid" else "Open"
