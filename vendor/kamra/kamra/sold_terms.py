"""What a booking was sold on stays with it: how many days before arrival it
cancels free, what a late cancellation and a no-show cost, the tiers, and
whether its dates were non-refundable.

Reservation.sold_terms keeps them (JSON) from the day it is sold. Everything
that charges or promises something about that booking reads them here (the
cancellation and its preview, the no-show, the mails, the assistant), so
changing the hotel's policy or marking a season non-refundable reaches the new
bookings only. The days are counted to the arrival the booking has now: new
dates move the deadline and keep the days that were promised.

A booking with nothing kept (older than the field, and the patch could not tell
what it was sold on) follows today's policy, as all of them used to.
"""

from __future__ import annotations

import json

import frappe
from frappe.utils import cint, date_diff, flt, getdate, nowdate

FIELD = "sold_terms"
# the hotel can still word these differently: nothing is sold yet
NOT_SOLD = ("Inquiry", "Quoted", "Waitlist")
POLICY_FIELDS = ("free_cancel_days", "cancellation_fee", "no_show_charge")


def tiers_of(property: str) -> list[dict]:
	"""The property's cancellation tiers, the furthest from arrival first."""
	rows = frappe.get_all(
		"Cancellation Tier",
		# a child table is addressed by all three: parent alone would pick up
		# rows from any other doctype that grows a Cancellation Tier table,
		# and quietly change what a guest is charged
		filters={"parenttype": "Property", "parentfield": "cancellation_tiers",
		         "parent": property},
		fields=["days_before", "charge_pct", "label"],
		order_by="days_before desc")
	return [{"days_before": cint(t.days_before), "charge_pct": flt(t.charge_pct),
	         "label": t.label} for t in rows]


def build(policy: dict, tiers: list[dict], non_refundable=False, season: str | None = None,
          rate_plan: str | None = None) -> dict:
	return {
		"free_cancel_days": cint(policy.get("free_cancel_days")),
		"cancellation_fee": policy.get("cancellation_fee") or "None",
		"no_show_charge": policy.get("no_show_charge") or "None",
		"tiers": tiers,
		"non_refundable": bool(non_refundable),
		"season": season if non_refundable else None,
		# the non-refundable rate plan it was sold on (kamra.non_refundable),
		# when that and not its dates is what makes it non-refundable
		"rate_plan": rate_plan if non_refundable else None,
	}


def today(res) -> dict:
	"""What a booking with these dates and room type would be sold on now. A
	direct booking on a non-refundable rate plan is non-refundable whatever its
	dates; a platform booking never is by plan (the platform's policy rules it)."""
	from kamra.pricing import stay_season_rules
	policy = frappe.db.get_value("Property", res.property, POLICY_FIELDS, as_dict=True) or {}
	rules = stay_season_rules(res.property, res.check_in_date, res.check_out_date, res.room_type)
	by_plan = bool(res.get("rate_plan")) and res.get("source") != "OTA" and bool(
		cint(frappe.db.get_value("Rate Plan", res.rate_plan, "non_refundable")))
	return build(policy, tiers_of(res.property), rules["non_refundable"] or by_plan, rules["season"],
	             res.rate_plan if by_plan else None)


def kept(res) -> dict | None:
	"""The terms this booking keeps, or None when it has none."""
	try:
		terms = json.loads(res.get(FIELD) or "null")
	except ValueError:
		return None
	return terms if isinstance(terms, dict) else None


def of(res) -> dict:
	"""The terms that rule this booking (a Reservation document)."""
	return kept(res) or today(res)


def inside_window(terms: dict, days_before: int) -> bool:
	"""Whether a cancellation this many days before arrival is past the free
	days (the single-window policy: no tiers, refundable dates)."""
	return days_before < terms["free_cancel_days"]


def late_cancel_days(terms: dict, check_in, day=None) -> int:
	"""The free cancellation days a stay sold on these terms no longer has on
	`day` (today): fewer than this many are left to arrival, so cancelling costs
	the whole stay. 0 when that is not the case: it still cancels free, the
	charge is another one, tiers or non-refundable dates rule it, or the arrival
	day has passed."""
	if terms["non_refundable"] or terms["tiers"] or terms["cancellation_fee"] != "Full Stay":
		return 0
	days_before = date_diff(check_in, day or nowdate())
	return terms["free_cancel_days"] if days_before >= 0 and inside_window(terms, days_before) else 0


def counted_on(res, day=None):
	"""The day `late_cancel_days` counts the days to arrival from, for a booking:
	`day` (None, today), or its own arrival when it was made to arrive now
	(business_date.booked_to_arrive_now): the calendar was already past it, and
	from the hotel's day none were left."""
	from kamra.business_date import booked_to_arrive_now

	return res.check_in_date if booked_to_arrive_now(res) else day


def sold_on(res):
	"""The day this booking was sold, in the hotel's time: a quote, the day it
	stopped being one."""
	return getdate((kept(res) or {}).get("sold_on") or res.creation)


def stamp(doc) -> None:
	"""On every save of a Reservation: written while it is being sold, and
	from then on put back as it was, whoever saves it."""
	before = None if doc.is_new() else doc.get_doc_before_save()
	if before and before.status not in NOT_SOLD:
		doc.set(FIELD, before.get(FIELD))
	elif doc.check_in_date and doc.check_out_date:
		doc.set(FIELD, json.dumps({**today(doc), "sold_on": nowdate()}))
