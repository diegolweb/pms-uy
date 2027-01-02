"""Each live booking keeps the cancellation and no-show terms it was sold on
(kamra.sold_terms). For the ones already sold, those are the property's policy
on the day they were made, read from its own history (Version): the value the
first later change replaced, or today's when nothing changed since. A season or
a package counts as non-refundable only if it was marked before the sale.

Nothing is guessed: when the tiers have changed since the sale the booking is
left with no terms of its own (it follows today's policy, as until now) and the
patch names it. `modified` is not touched. Safe to rerun."""

import json

import frappe
from frappe.utils import get_datetime, getdate

from kamra import sold_terms
from kamra.change_log import real_value

LIVE = ("Requested", "Held", "Pending Payment", "Confirmed", "Checked In")
TIERS = "cancellation_tiers"


def _history(doctype: str, name: str) -> list[tuple]:
	"""[(when, data)] of the document's versions, oldest first."""
	out = []
	for v in frappe.get_all("Version", filters={"ref_doctype": doctype, "docname": name},
	                        fields=["creation", "data"], order_by="creation asc", limit_page_length=0):
		try:
			data = json.loads(v.data or "{}")
		except ValueError:
			continue
		if isinstance(data, dict):
			out.append((get_datetime(v.creation), data))
	return out


def policy_on(today: dict, history: list[tuple], when) -> dict | None:
	"""The property's policy at `when`, from today's and its history; None when
	its tiers are not the ones it had."""
	policy = dict(today)
	found = set()
	for changed_on, data in history:
		if changed_on <= when:
			continue
		if any(row and row[0] == TIERS for key in ("added", "removed", "row_changed")
		       for row in data.get(key) or []):
			return None
		for field, old, *_new in data.get("changed") or []:
			if field in policy and field not in found:
				found.add(field)
				policy[field] = real_value("Property", field, old)
				if old and policy[field] is None:
					return None
	return policy


def _marked(property: str) -> list[dict]:
	"""The seasons and packages that are non-refundable today, and since when."""
	out = []
	for doctype in ("Season", "Holiday Package"):
		for s in frappe.get_all(doctype, filters={"property": property, "non_refundable": 1},
		                        fields=["name", "creation", "start_date", "end_date"], limit_page_length=0):
			since = get_datetime(s.creation)
			for changed_on, data in _history(doctype, s.name):
				if any(row and row[0] == "non_refundable" for row in data.get("changed") or []):
					since = changed_on
			out.append({"from": getdate(s.start_date), "to": getdate(s.end_date), "since": since})
	return out


def execute():
	frappe.reload_doc("kamra", "doctype", "reservation")
	unknown = []
	for property in frappe.get_all("Property", pluck="name", limit_page_length=0):
		today = dict(frappe.db.get_value("Property", property, sold_terms.POLICY_FIELDS, as_dict=True))
		history = _history("Property", property)
		tiers = sold_terms.tiers_of(property)
		marked = _marked(property)
		for res in frappe.get_all(
				"Reservation",
				filters={"property": property, "status": ("in", LIVE), sold_terms.FIELD: ("is", "not set")},
				fields=["name", "property", "room_type", "check_in_date", "check_out_date", "creation"],
				limit_page_length=0):
			sold_on = get_datetime(res.creation)
			policy = policy_on(today, history, sold_on)
			if policy is None:
				unknown.append(res.name)
				continue
			now = sold_terms.today(res)
			told = now["non_refundable"] and any(
				m["since"] <= sold_on and m["from"] < getdate(res.check_out_date)
				and m["to"] >= getdate(res.check_in_date) for m in marked)
			terms = sold_terms.build(policy, tiers, told, now["season"])
			frappe.db.set_value("Reservation", res.name, sold_terms.FIELD, json.dumps(terms),
			                    update_modified=False)
	if unknown:
		print("keep_the_terms_each_booking_was_sold_on: the cancellation tiers changed after these were sold; "
		      f"they follow today's policy: {', '.join(unknown)}")
