# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

"""What the desk has to know about its payment links, every 15 minutes.

A booking waiting for a payment whose link nobody has sent (or whose link was
annulled and not replaced) is never released on its own: the guest could not
have paid. The desk's bell rings FIRST_REMINDER_HOURS after it and then once a
day, until a link is sent, someone confirms or cancels the booking, or its
departure date passes. Past the arrival date the bell says so.

A platform's booking the hotel collects is never released either: when the link
sent to its guest expires unpaid the bell rings, once per link, if the booking
still owes something."""

from __future__ import annotations

import frappe
from frappe.utils import add_to_date, get_datetime, getdate, now_datetime

FIRST_REMINDER_HOURS = 2
NEXT_REMINDER_HOURS = 24


def first_reminder():
	return add_to_date(now_datetime(), hours=FIRST_REMINDER_HOURS)


def run() -> None:
	for job in (remind_unsent, tell_lapsed_platform_links):
		savepoint = "kamra_link_watch"
		frappe.db.savepoint(savepoint)
		try:
			job()
		except Exception as error:
			frappe.db.rollback(save_point=savepoint)
			frappe.log_error(title=f"Payment links: {job.__name__} failed", message=type(error).__name__)


def _bell(property: str, reservation: str, text: str) -> None:
	from kamra.notifications import record
	record(property, "front-desk", f"{reservation}: {text}", doctype="Reservation", name=reservation,
	       route=f"/reservations?open={reservation}")


def remind_unsent() -> int:
	"""Ring for every booking that waits for a link nobody has sent."""
	now = now_datetime()
	rows = frappe.get_all("Reservation", filters=[
		["status", "in", ["Pending Payment", "Held"]],
		["hold_expires_on", "is", "not set"],
		["link_reminder_on", "is", "set"],
		["link_reminder_on", "<=", now],
		["check_out_date", ">=", getdate(now)],
	], fields=["name", "property", "check_in_date"], order_by="link_reminder_on asc", limit=200)
	for row in rows:
		if getdate(row.check_in_date) < getdate(now):
			text = frappe._(
				"The arrival date has passed and the booking is still unpaid, with no payment link: it is holding "
				"the room. Confirm it or cancel it: it is not cancelled on its own.")
		else:
			text = frappe._(
				"The guest has no payment link to pay with. Send it, or confirm or cancel the booking: "
				"it is not cancelled on its own.")
		_bell(row.property, row.name, text)
		frappe.db.set_value("Reservation", row.name, "link_reminder_on",
		                    add_to_date(now, hours=NEXT_REMINDER_HOURS), update_modified=False)
	return len(rows)


def tell_lapsed_platform_links() -> int:
	"""Ring once for each link a platform's guest was sent and did not pay in
	time. The gateway has the last word: one paid, or with a payment in review,
	is not told, and one that does not answer is asked again next time. A booking
	paid some other way (at the desk) owes nothing, and is not told either."""
	from kamra.api import stay_due
	from kamra.payments import RECORD

	now = now_datetime()
	rows = frappe.db.sql(
		f"""SELECT l.name, l.link_id, l.property, l.expires_at, r.name AS reservation, r.channel
		    FROM `tab{RECORD}` l JOIN `tabReservation` r ON r.name = l.reservation
		    WHERE l.state = 'Open' AND l.lapse_told = 0 AND l.sent_at IS NOT NULL
		      AND (l.expires_at IS NULL OR l.expires_at <= %s)
		      AND r.status = 'Confirmed' AND r.ota_collect IN ('Hotel', 'Virtual card')
		    ORDER BY l.creation LIMIT 100""", (now,), as_dict=True)
	told = 0
	for row in rows:
		if not _expired_unpaid(row, now):
			continue
		frappe.db.set_value(RECORD, row.name, "lapse_told", 1, update_modified=False)
		if stay_due(row.reservation) == 0:
			continue
		_bell(row.property, row.reservation, frappe._(
			"The payment link sent to this {0} guest expired unpaid. The booking stays as it is: send "
			"another link, or sort it out on the platform.").format(row.channel or "OTA"))
		told += 1
	return told


def _expired_unpaid(row, now) -> bool:
	from kamra import localization as loc
	from kamra.payments import RECORD, _settings, _site_time

	muted = frappe.flags.mute_messages
	frappe.flags.mute_messages = True
	try:
		settings = _settings(row.property)
		pack = loc.pack_for(row.property)
		if settings.test_mode or not loc.gateway_tells_link_status(pack, settings.gateway):
			return bool(row.expires_at)
		live = loc.gateway_link_status(pack, settings, row.link_id)
	except Exception:
		return False
	finally:
		frappe.flags.mute_messages = muted
	if not live or live.get("pending_since"):
		return False
	if live.get("status") == "expired":
		return True
	end = _site_time(live["expires_at"]) if live.get("expires_at") else None
	if live.get("status") == "pending" and end and end > now and (
			not row.expires_at or get_datetime(row.expires_at) != end):
		frappe.db.set_value(RECORD, row.name, "expires_at", end, update_modified=False)
	return False
