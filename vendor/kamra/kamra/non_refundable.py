"""The optional non-refundable rate the hotel's own website sells.

A Rate Plan with `non_refundable` set is a plain nightly percentage off
(rate_plan.py keeps it so): the website offers it next to the flexible price
while it is active, and a direct booking sold on it is non-refundable whatever
its dates (sold_terms.today keeps that from the day it is sold, so switching it
off or changing the % never reaches a booking already made). It is never mapped
to a channel (channel_room_mapping.py), so no platform is sent its price and a
platform booking never carries it.

It is not offered a second time when the dates are already non-refundable (a
season or a holiday package) nor with nights a site app agreed for the booking.
The panel switches it on and off and sets its % (get_offer / set_offer); there
is one per property, created the first time it is saved.
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import cint, flt

from kamra.authz import require_perm

PLAN_CODE = "HR-NRF"
PLAN_NAME = "No reembolsable"
DEFAULT_DISCOUNT_PCT = 10.0
MAX_DISCOUNT_PCT = 90.0


class NonRefundableNotOffered(frappe.ValidationError):
	pass


def web_plan(property: str) -> str | None:
	"""The property's active non-refundable rate plan, or None."""
	if not property:
		return None
	return frappe.db.get_value("Rate Plan", {"property": property, "non_refundable": 1, "disabled": 0}, "name")


def _plan(property: str) -> str | None:
	"""The plan the panel looks after: the active one, else the one it created,
	else the latest switched-off non-refundable plan of the property."""
	rows = frappe.get_all("Rate Plan", filters={"property": property, "non_refundable": 1},
	                      fields=["name", "code", "disabled"], order_by="creation desc")
	if not rows:
		return None
	rows.sort(key=lambda r: (cint(r.disabled), r.code != PLAN_CODE))
	return rows[0].name


def _offer(plan: str | None) -> dict:
	if not plan:
		return {"offered": False, "discount_pct": DEFAULT_DISCOUNT_PCT, "plan": None}
	disabled, value = frappe.db.get_value("Rate Plan", plan, ["disabled", "modifier_value"])
	return {"offered": not cint(disabled), "discount_pct": abs(flt(value)), "plan": plan}


@frappe.whitelist()
@require_perm("Rate Plan", "read")
def get_offer(property: str) -> dict:
	"""Whether the website offers the non-refundable rate, at what % off, and its plan."""
	return _offer(_plan(property))


@frappe.whitelist(methods=["POST"])
@require_perm("Rate Plan", "write")
def set_offer(property: str, offered: int, discount_pct: float) -> dict:
	"""Switch the website's non-refundable rate on or off and set its % off. The
	plan is created the first time; bookings already sold keep what they were sold on."""
	pct = flt(discount_pct)
	if not (0 < pct <= MAX_DISCOUNT_PCT):
		frappe.throw(_("The non-refundable discount must be more than 0% and at most 90%."))
	name = _plan(property)
	doc = frappe.get_doc("Rate Plan", name) if name else frappe.get_doc({
		"doctype": "Rate Plan",
		"property": property,
		"rate_plan_name": PLAN_NAME,
		"code": PLAN_CODE,
		"modifier_type": "Percent",
		"non_refundable": 1,
		"is_default": 0,
		"billing_basis": "Nightly",
	})
	doc.disabled = 0 if cint(offered) else 1
	doc.modifier_value = -pct
	doc.save()
	return _offer(doc.name)


def offered(property: str, stay_rules: dict | None, agreed: bool = False) -> str | None:
	"""The plan to offer next to the flexible price for a stay with these
	stay rules (pricing.stay_season_rules / the quote's stay_rules), or None."""
	if agreed or (stay_rules or {}).get("non_refundable"):
		return None
	return web_plan(property)


def plan_to_book(property: str, room_types, check_in_date: str, check_out_date: str, agreed: bool) -> str:
	"""The plan a web booking asked non-refundable is made on: refused, before
	anything is booked, when it is no longer offered for this stay."""
	from kamra.pricing import stay_season_rules

	plan = None if agreed else web_plan(property)
	if plan and any(stay_season_rules(property, check_in_date, check_out_date, rt)["non_refundable"]
	                for rt in dict.fromkeys(room_types)):
		plan = None
	if not plan:
		frappe.throw(_("The non-refundable rate is no longer offered for these dates."), exc=NonRefundableNotOffered)
	return plan
