"""Front-office business date.

Opera advances the business date only after night audit, so a 01:00 charge
still posts to yesterday until the audit rolls the day. Every money and
revenue posting should use get_business_date(property), not nowdate().

Past dates (before the open business date) need an explicit backdate
permission — Finance / Hotel Admin / System Manager — or
frappe.flags.allow_past_transaction for night audit, go-live, and seeds."""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import add_days, date_diff, getdate, nowdate

# Who may post / save a transaction dated before the open business date.
BACKDATE_ROLES = (
	"Finance",
	"Hotel Admin",
	"System Manager",
	"Administrator",
)


def get_business_date(property: str) -> str:
	"""Current business date for a property; falls back to calendar today."""
	if not property:
		return nowdate()
	bd = frappe.db.get_value("Property", property, "business_date")
	return str(bd) if bd else nowdate()


def hotel_today(property: str | None, today: str | None = None) -> str:
	"""The day the front desk is in: after midnight it is still yesterday
	until the night audit closes it, or is due (night_audit_time), whichever
	comes first. Any other time, the calendar date `today`.

	Arrivals, departures and what can be sold tonight are counted on it. Money
	is dated with get_business_date, which waits for the close however late."""
	today = str(today or nowdate())
	if not property or get_business_date(property) != str(add_days(today, -1)):
		return today
	from kamra.folio import audit_clock, audit_due_at
	now = audit_clock(property)
	night = str(now.date()) == today and now < audit_due_at(property, today)
	return str(add_days(today, -1)) if night else today


def arrives_now(property: str, check_in) -> bool:
	"""Whether an arrival on `check_in` is somebody walking in right now, past
	midnight, for the night in course: the hotel's day, while it is still the one
	before the calendar's. The server says so from its own clock; no caller may ask."""
	return getdate(check_in) == getdate(hotel_today(property)) < getdate(nowdate())


def arrive_now(property: str) -> dict | None:
	"""What a booking page needs to sell the night in course past midnight: the
	`night` to book, `today` in the calendar, `until` when the hotel's day turns
	(night_audit_time and its grace) and the usual hours. None the rest of the day."""
	night, today = hotel_today(property), nowdate()
	if getdate(night) >= getdate(today):
		return None
	from kamra.folio import audit_due_at

	def hhmm(value) -> str:
		hours, minutes = str(value or "0:00").split(":")[:2]
		return f"{int(hours):02d}:{int(minutes):02d}"

	hours = frappe.db.get_value("Property", property, ["checkin_time", "checkout_time"], as_dict=True)
	return {"night": str(night), "today": str(today), "until": f"{audit_due_at(property, today):%H:%M}",
	        "checkin_time": hhmm(hours.checkin_time), "checkout_time": hhmm(hours.checkout_time)}


def booked_to_arrive_now(res) -> bool:
	"""Whether this booking was made on the web past midnight for the night in
	course (arrives_now): the only web ones made the day after their arrival."""
	return bool(res.get("source") == "Website" and res.get("creation") and res.get("check_in_date")
	            and date_diff(res.creation, res.check_in_date) == 1)


def ensure_business_date(property: str) -> str:
	"""Seed business_date if blank, then return it."""
	bd = frappe.db.get_value("Property", property, "business_date")
	if not bd:
		bd = nowdate()
		frappe.db.set_value("Property", property, "business_date", bd,
		                    update_modified=False)
	return str(bd)


def advance_business_date(property: str, from_date: str | None = None) -> str:
	"""Roll the business date forward by one day after a successful night audit."""
	current = from_date or get_business_date(property)
	nxt = add_days(current, 1)
	frappe.db.set_value("Property", property, "business_date", nxt,
	                    update_modified=False)
	return str(nxt)


def can_backdate(user: str | None = None) -> bool:
	"""True when this user (or a system flag) may use a past business date."""
	if frappe.flags.get("allow_past_transaction"):
		return True
	roles = set(frappe.get_roles(user or frappe.session.user))
	return bool(roles & set(BACKDATE_ROLES))


def assert_transaction_date(
	property: str,
	date: str | None = None,
	*,
	label: str | None = None,
) -> str:
	"""Resolve a transaction date; refuse past business dates without permission.

	Returns the date to use (caller date, or the open business date when omitted).
	"""
	bd = get_business_date(property)
	resolved = str(getdate(date)) if date else bd
	if getdate(resolved) < getdate(bd) and not can_backdate():
		frappe.throw(
			_("{0} {1} is before the business date ({2}). "
			  "Only Finance or Hotel Admin can use a past date.")
			.format(_(label or "Date"), resolved, bd),
			title=_("Past date not allowed"),
		)
	return resolved


MAX_REPORT_DAYS = 92


def report_range_end(start, end=None) -> str:
	"""The last day of a report's date range: `end`, or `start` for a
	one-day report. Refuses a backwards or longer-than-92-day range."""
	from frappe.utils import date_diff

	end = str(end or start)
	span = date_diff(end, start)
	if span < 0:
		frappe.throw(_("The end date is before the start date."))
	if span >= MAX_REPORT_DAYS:
		frappe.throw(_("Pick a range of {0} days or less.").format(MAX_REPORT_DAYS))
	return end
