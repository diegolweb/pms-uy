"""Where a booking's email goes.

A platform gives each booking its own relay address (abc.123@guest.booking.com)
and a guest profile holds one email: the first booking's. A later booking of
the same person wrote to that first relay, whether the platform had sent it
another one or the guest had booked direct.

- a platform booking writes to the address it came with (GUEST_EMAIL_FIELD, kept
  by kamra.channel_payments.apply_to), else to the profile's. The profile may
  belong to more bookings than this one; once the guest has checked in, an
  address of their own on it wins;
- any other booking never writes to a relay: it counts as having no email, and
  the desk is told to add one.
"""

from __future__ import annotations

import frappe

# the address the platform sent with this booking; a custom field of the country
# app (like channel_payments.PENALTIES_FIELD): without it, the profile's
GUEST_EMAIL_FIELD = "uy_ota_guest_email"
RELAY_DOMAINS = ("guest.booking.com", "guest.airbnb.com", "reply.airbnb.com", "expediapartnercentral.com",
                 "agoda-messaging.com")


def is_relay(email: str | None) -> bool:
	domain = str(email or "").strip().lower().rpartition("@")[2].rstrip(".")
	return any(domain == d or domain.endswith(f".{d}") for d in RELAY_DOMAINS)


def is_platform(res) -> bool:
	return res.get("source") == "OTA" or bool(res.get("channel") or res.get("ota_ref"))


def of_booking(res) -> str:
	"""The address a mail about the booking `res` (a doc or a row with guest,
	source, channel, ota_ref and, when it exists, GUEST_EMAIL_FIELD) goes to;
	"" when there is none."""
	profile = str(frappe.db.get_value("Guest", res.get("guest"), "email") or "").strip() if res.get("guest") else ""
	if not is_platform(res):
		return "" if is_relay(profile) else profile
	own = str(res.get(GUEST_EMAIL_FIELD) or "").strip()
	if own and res.get("status") in ("Checked In", "Checked Out") and profile and not is_relay(profile):
		return profile  # the desk had the guest in front and their profile has an address of their own
	return own or profile
