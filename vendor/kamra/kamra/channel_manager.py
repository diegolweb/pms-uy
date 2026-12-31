"""Channel-manager core: what gets synced and how OTA bookings land.

Providers (kamra/channels/*) translate protocol; everything with
consequences lives here so an OTA booking obeys exactly the rules a
front-desk booking does - capacity, double-booking guard, pricing on
our side of the ledger, the audit log.

Sync model: availability + rates per (room type, day) pushed to the
provider on demand, on a schedule (hourly cron), and after any booking
lands. Bookings arrive on one webhook per connection; modifications
and cancellations match on the OTA's own reference (Reservation.ota_ref).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
import time
import unicodedata
from decimal import Decimal

import frappe
from frappe import _
from frappe.utils import add_days, cint, date_diff, flt, formatdate, get_datetime, getdate, nowdate

from kamra.authz import require_perm
from kamra.channels import provider_for
from kamra.kamra.doctype.channel_manager_connection.channel_manager_connection import (
	missing_property_id,
	no_property_id_message,
)
from kamra.lost_race import LOST
from kamra.over_paid import bell_if_over
from kamra.panel_language import kept_lang, speaking
from kamra.privacy import _scrub_guest  # HR-76's scrubber, shared with every Error Log


# The sites a booking can arrive from. Channel managers spell them their own
# way ("BookingCom", "booking"); one name per site keeps reports and badges
# together whether the booking came in by API or was keyed from the email.
OTA_CHANNELS = ["Booking.com", "Agoda", "Airbnb", "Expedia", "MakeMyTrip",
                "Goibibo"]
_CHANNEL_ALIASES = {"booking": "Booking.com", "mmt": "MakeMyTrip"}


def canonical_channel(name: str | None) -> str | None:
	"""Booking.com for "BookingCom" / "booking.com" / "booking"; Despegar for
	any name that starts as its own or Decolar's ("Despegar.com.uy"); any
	other site is kept as typed."""
	name = (name or "").strip()
	if not name:
		return None
	key = re.sub(r"[^a-z0-9]", "", name.lower())
	if key.startswith(("despegar", "decolar")):
		return "Despegar"
	known = {re.sub(r"[^a-z0-9]", "", c.lower()): c for c in OTA_CHANNELS}
	return known.get(key) or _CHANNEL_ALIASES.get(key) or name


def channel_commission_pcts() -> dict[str, float]:
	"""Each OTA's default commission %: its Travel Agent record of type OTA
	(Settings > Travel Agents), keyed by the site's one name."""
	return {canonical_channel(a.agent_name): float(a.commission_pct or 0)
	        for a in frappe.get_all(
	            "Travel Agent", filters={"agent_type": "OTA", "disabled": 0},
	            fields=["agent_name", "commission_pct"])}


def _ota_agent(channel: str) -> dict:
	"""The OTA agent of a channel: its commissions, and when it takes the one of a
	booking its guest pays at the hotel. {} when there is none."""
	return next((agent for agent in frappe.get_all(
		"Travel Agent", filters={"agent_type": "OTA", "disabled": 0},
		fields=["agent_name", "commission_pct", "commission_pct_at_hotel", "commission_taken_first"])
		if canonical_channel(agent.agent_name) == channel), {})


def _commission_pct(channel: str, collector: str) -> float:
	"""The OTA's commission % for a booking `collector` collects: when the guest
	pays at the hotel, its own one (commission_pct_at_hotel), if it has one."""
	from kamra.channel_payments import HOTEL
	agent = _ota_agent(channel)
	return flt(collector == HOTEL and agent.get("commission_pct_at_hotel")) or flt(agent.get("commission_pct"))


def set_ota_commission(doc, pct) -> None:
	"""Record the OTA's commission on an inserted booking: `pct` of its
	pre-tax price (the base a travel agent's commission uses). A travel
	agent's own commission wins."""
	if doc.get("travel_agent") or not float(pct or 0):
		return
	base = (float(doc.amount_before_tax or 0)
	        or sum(float(n.rate or 0) for n in doc.night_rates))
	doc.db_set("commission_amount", round(base * float(pct) / 100, 2))


def _connections(property: str | None = None, only_active=True):
	filters = {}
	if property:
		filters["property"] = property
	if only_active:
		filters["active"] = 1
	return frappe.get_all("Channel Manager Connection", filters=filters,
	                      pluck="name")


def _mappings(connection: str) -> list[dict]:
	return frappe.get_all(
		"Channel Room Mapping", filters={"connection": connection},
		fields=["room_type", "external_room_id", "external_rate_id", "rate_plan"])


def _sellable_by_night(property: str, room_type: str, check_in,
                       check_out) -> list[int]:
	"""What a channel may sell of a type on each night of [check_in, check_out):
	rooms in service (not out of order or blocked) minus every reservation of
	that type that holds inventory - ASSIGNED OR NOT, unpaid holds included -
	minus unpicked group holds, and nothing on the nights the villa <-> room
	lockout applies. Channels get no overbooking allowance.

	Counting unassigned reservations is the point: an OTA booking arrives
	without a room number, and it must still lower what we offer the OTAs, or
	the same room sells twice. The booking page and the desk calendar count the
	same stays, through kamra.siu.availability.unsold_by_night, which is asked
	here once for the whole range."""
	from kamra.kamra.doctype.reservation.reservation import villa_locked_nights
	from kamra.siu.availability import unsold_by_night
	nights = [str(add_days(check_in, i))
	          for i in range(max(date_diff(check_out, check_in), 1))]
	left = unsold_by_night(property, room_type, nights, allowance=False)
	if left is None:  # no rooms of this type to sell
		return [0] * len(nights)
	locked = villa_locked_nights(property, room_type, check_in, check_out)
	return [0 if night in locked else n for night, n in zip(nights, left)]


def ari_snapshot(property: str, connection: str, days: int = 90, start=None,
                 with_rates: bool = True) -> list[dict]:
	"""Availability + rate per mapped room type per day, in the seam's
	normalized shape. Availability comes from the same engine the
	double-booking guard uses; the rate is the pricing engine's one-night
	sell rate (base occupancy, demand premiums and hurdle floors applied).

	`start` (default today) is the first day. with_rates=False leaves the
	rate out (None) and gives one row per room type and provider room id,
	however many rate plans are mapped to it: the outbox prices each mapped
	plan on its own (kamra.channel_ari)."""
	from kamra.api import _available_rooms_raw, _block_hold
	from kamra.kamra.doctype.reservation.reservation import villa_locked_nights
	from kamra.siu.availability import capacity_by_night, has_active_sius

	mappings = _mappings(connection)
	if not with_rates:
		seen = set()
		mappings = [m for m in mappings
		            if (m.room_type, m.external_room_id) not in seen
		            and not seen.add((m.room_type, m.external_room_id))]
	# room_category + physical room count per mapped room type - needed by the
	# villa lockout to know which rows are the whole-property bundle and when a
	# room type is fully free.
	meta = {m.room_type: {
		"category": frappe.db.get_value("Room Type", m.room_type,
		                                "room_category"),
		"total": frappe.db.count("Room", {"room_type": m.room_type}),
	} for m in mappings}

	out = []
	start = str(start or nowdate())
	end = add_days(start, days)

	def rate(room_type, d, d2):
		return _one_night_rate(property, room_type, d, d2) if with_rates else None

	for m in mappings:
		row = {"room_type": m.room_type,
		       "external_room_id": m.external_room_id,
		       "external_rate_id": m.external_rate_id, "days": []}
		use_siu = has_active_sius(property, m.room_type)
		siu_caps = (
			capacity_by_night(property, m.room_type, start, end)
			if use_siu else []
		)
		# nights the villa <-> room lockout takes this type off sale: a
		# booked villa zeroes its member rooms, a booked room the villa
		locked = villa_locked_nights(property, m.room_type, start, end)
		# stays with no room number take no physical room but are sold; asked
		# once for the whole window, not once a night
		sellable = _sellable_by_night(property, m.room_type, start, end) \
			if meta[m.room_type]["total"] else None
		for i in range(days):
			d = add_days(start, i)
			d2 = add_days(d, 1)
			if str(d) in locked:
				row["days"].append({"date": str(d), "available": 0,
				                    "rate": rate(m.room_type, d, d2)})
				continue
			hold = _block_hold(property, m.room_type, d, d2)
			if use_siu:
				base = siu_caps[i] if i < len(siu_caps) else 0
				avail = max(0, base - (hold or 0))
			else:
				free = _available_rooms_raw(property, m.room_type, d, d2)
				avail = max(0, len(free) - (hold or 0))
			# Both paths must account for stays without a room number, and
			# never offer a blocked room to cover one.
			if sellable:
				avail = min(avail, sellable[i])
			row["days"].append({"date": str(d), "available": avail,
			                    "rate": rate(m.room_type, d, d2)})
		out.append(row)
	_apply_villa_lockout(out, meta)
	return out


def _one_night_rate(property: str, room_type: str, d, d2) -> float:
	"""The pricing engine's one-night sell rate (2 adults), 0 when the
	night cannot be quoted - availability still goes out for that day."""
	from kamra.pricing import quote, rates_include_levy
	try:
		q = quote(property, room_type, str(d), str(d2), 2, 0, check_restrictions=False,
		          smaller_room_rule=False)
		night = q["nightly"][0]
		rate = float(night["rate"])
		if rates_include_levy(property):
			# The channel adds its own tax to whatever price it is given and
			# knows no levy, so a levy inside the displayed price is pushed
			# inside that price. An untaxed levy is sent with the tax taken
			# out, or the channel taxes it. The displayed price does not have
			# to include tax already: the channel adds tax either way. Room
			# 100, levy 10%, tax 10% bills 120 here; pushing 110 would show 121,
			# and the booking that comes back would lock a different room rate.
			levy = float(q.get("room_levy") or 0)
			if not _levy_is_taxed(property):
				levy /= 1 + float(night.get("gst_rate") or 0) / 100
			rate += levy
		return round(rate, 2)
	except Exception:
		return 0.0


def _levy_is_taxed(property: str) -> bool:
	taxable = frappe.get_cached_doc("Property", property).get("room_levy_taxable")
	return bool(1 if taxable is None else taxable)


def _apply_villa_lockout(rows: list[dict], meta: dict) -> None:
	"""Push-side Villa<->Room lockout (mutates `rows` in place).

	An Entire-Property (Villa-category) unit and its member rooms cannot both
	sell the same night, so per day:
	  - a member room is booked  -> the villa pushes 0 available
	  - the villa is booked       -> every member room pushes 0 available

	This complements - it does NOT replace - the write-time guard in
	Reservation.validate_villa_lockout; that one stops Kamra accepting a
	conflicting booking, this one stops OTAs ever showing it. A property with
	no Villa-category room type mapped is a no-op (unchanged behavior)."""
	villa_rts = [rt for rt, mm in meta.items() if mm["category"] == "Villa"]
	member_rts = [rt for rt, mm in meta.items() if mm["category"] != "Villa"]
	if not villa_rts or not member_rts:
		return
	by_rt = {r["room_type"]: r for r in rows}
	ndays = len(rows[0]["days"]) if rows else 0
	for i in range(ndays):
		villa_sold = any(
			by_rt[rt]["days"][i]["available"] < (meta[rt]["total"] or 0)
			for rt in villa_rts if rt in by_rt)
		members_all_free = all(
			by_rt[rt]["days"][i]["available"] >= (meta[rt]["total"] or 0)
			for rt in member_rts if rt in by_rt)
		if not members_all_free:
			for rt in villa_rts:
				if rt in by_rt:
					by_rt[rt]["days"][i]["available"] = 0
		if villa_sold:
			for rt in member_rts:
				if rt in by_rt:
					by_rt[rt]["days"][i]["available"] = 0


@frappe.whitelist()
@require_perm("Channel Manager Connection", "sync_channels")
def push_ari(connection: str, days: int | None = None):
	"""Push availability + rates for one connection, now. A connection whose
	adapter takes changes (Channex) queues a full sync on its outbox instead:
	one call per kind, through the same cap and retries (kamra.channel_ari)."""
	conn = frappe.get_doc("Channel Manager Connection", connection)
	if not conn.active:
		frappe.throw(_("This connection is not active."))
	from kamra import channel_ari
	if channel_ari.uses_outbox(connection):
		channel_ari.queue_full_sync(conn)
		return {"ok": True, "queued": True, "detail": "full sync queued"}
	snapshot = ari_snapshot(conn.property, connection,
	                        int(days or conn.sync_days or 90))
	if not snapshot:
		frappe.throw(_("No room mappings yet - map your room types to the "
		             "provider's room/rate ids first."))
	ok, detail = provider_for(conn.provider).push_ari(conn, snapshot)
	frappe.db.set_value("Channel Manager Connection", connection, {
		"last_push": frappe.utils.now_datetime(),
		"last_push_status": ("OK: " if ok else "FAILED: ") + detail[:130],
	}, update_modified=False)
	from kamra.savings import log_action
	log_action("channel.ari_push", "Channel Manager Connection", connection,
	           conn.property,
	           rationale=f"{conn.provider}: {'pushed' if ok else 'failed'} "
	                     f"- {detail[:160]}",
	           channel="API")
	if not ok:
		frappe.throw(_("{0} rejected the push: {1}").format(conn.provider, detail))
	return {"ok": True, "detail": detail}


def push_all_ari(property: str | None = None):
	"""Hourly cron (and the post-change trigger): keep active connections
	fresh. Best-effort per connection - one provider being down never blocks
	the others. Pass `property` to scope the push to one property.

	Connections whose adapter takes changes are skipped: their outbox sends
	what changed, and a full sync only on demand (kamra.channel_ari)."""
	from kamra.channel_ari import uses_outbox
	for name in _connections(property):
		if uses_outbox(name):
			continue
		try:
			push_ari(name)
		except Exception:
			frappe.log_error(title=f"ARI push failed: {name}",
			                 message=frappe.get_traceback(with_context=False))


def enqueue_property_push(property: str | None, outbox: bool = True) -> None:
	"""Pipeline 1 trigger: after any availability or rate change, fan the new
	numbers out to this property's OTAs. After-commit so it runs on the
	saved state, and fully swallowed so a channel hiccup can never block or
	fail the booking / rate write that triggered it.

	Connections with an outbox get an availability change over the whole
	horizon (only what moved goes out); `outbox=False` leaves them to a
	caller that queued its own window."""
	from kamra import channel_ari
	try:
		if not property:
			return
		if outbox:
			channel_ari.enqueue_ari_change(property, kinds="availability",
			                               reason="enqueue_property_push")
		if not [n for n in _connections(property) if not channel_ari.uses_outbox(n)]:
			return
		frappe.enqueue("kamra.channel_manager.push_all_ari", queue="long",
		               enqueue_after_commit=True, property=property)
	except LOST:
		raise  # the whole transaction is gone, the change that moved it included
	except Exception:
		frappe.log_error(title="enqueue_property_push failed",
		                 message=frappe.get_traceback(with_context=False))


def on_reservation_change(doc, method=None):
	"""doc_event on Reservation: any insert/update/cancel moves availability,
	so refresh the channel side. The lockout + push run through the same
	ari_snapshot as everything else, so a direct front-desk villa/room
	booking tightens OTA inventory exactly like an OTA one does.

	A connection with an outbox gets the booking's own nights, before and
	after the change, for availability and price (occupancy moves price)."""
	from kamra import channel_ari
	window = channel_ari.reservation_window(doc, method)
	if window and getattr(doc, "property", None):
		channel_ari.enqueue_ari_change(doc.property, window[0], window[1], kinds="both",
		                               reason=f"Reservation {doc.name}")
	enqueue_property_push(getattr(doc, "property", None), outbox=False)


# ---------------------------------------------------------------------------
# Inbound bookings
# ---------------------------------------------------------------------------


@frappe.whitelist(allow_guest=True, methods=["POST"])
def webhook(connection: str | None = None, **kwargs):
	"""One URL per connection:
	/api/method/kamra.channel_manager.webhook?connection=CMC-00001
	Authenticated by the connection's webhook secret (X-Webhook-Secret
	header or `secret` in the payload)."""
	# A JSON body makes Frappe build the arguments from the body alone
	# (app.make_form_dict), so the ?connection= of that URL comes from here.
	connection = connection or (frappe.request.args.get("connection")
	                            if frappe.request else None)
	if not connection:
		frappe.throw("Missing connection.", frappe.ValidationError)
	conn = frappe.get_doc("Channel Manager Connection", connection)
	if not conn.active:
		return {"ok": False, "reason": "connection_inactive"}
	signing = conn.get_password("webhook_signing_secret", raise_exception=False) \
		if conn.provider == "Channex" else None
	if signing:
		# Channex's HMAC over the raw body; with a signing key set, the
		# shared secret alone is not enough
		from kamra.channels import channex
		if not (frappe.request and channex.verify_signature(
				signing, frappe.get_request_header("x-hmac-timestamp"),
				frappe.get_request_header("x-hmac-signature-256"),
				frappe.request.get_data())):
			frappe.throw("Webhook signature mismatch.", frappe.PermissionError)
	else:
		secret = conn.get_password("webhook_secret", raise_exception=False)
		sent = (frappe.get_request_header("X-Webhook-Secret")
		        if frappe.request else None) or kwargs.get("secret") or ""
		# no secret configured = nothing to authenticate against: refuse
		if not secret or not hmac.compare_digest(str(sent), secret):
			frappe.throw("Webhook secret mismatch.", frappe.PermissionError)

	try:
		payload = json.loads(frappe.request.data or b"{}") \
			if frappe.request else dict(kwargs)
	except Exception:
		payload = dict(kwargs)

	if conn.provider == "Channex":
		return _channex_signal(conn, payload)
	events = provider_for(conn.provider).parse_webhook(conn, payload)
	results = [_apply_event(conn, e) for e in events]
	return {"ok": True, "results": results}


_CHANNEX_BOOKING_EVENTS = ("booking", "booking_new", "booking_modification",
                           "booking_cancellation", "non_acked_booking")
_CHANNEX_UNMAPPED_EVENTS = ("booking_unmapped_room", "booking_unmapped_rate")
# a guest wrote, or a thread joined its booking: re-read the message index
_CHANNEX_MESSAGE_EVENTS = ("message", "message_thread_booking_assigned")


def _channex_signal(conn, payload: dict) -> dict:
	"""Channex's webhook only says the feed has something: queue the pull and
	answer at once (Channex retries a 5xx, never a slow 200)."""
	payload = payload if isinstance(payload, dict) else {}
	event = str(payload.get("event") or "")
	body = payload.get("payload") if isinstance(payload.get("payload"), dict) else {}
	property_id = payload.get("property_id") or body.get("property_id")
	if property_id and property_id != conn.external_property_id:
		return {"ok": True, "ignored": "other_property"}
	# An unmapped room or rate only queues the pull, with no Error Log: a hotel
	# room nobody mapped is reported by its failed revision (_fail_revision and
	# the "revisiones" health check), and an Airbnb listing of the host's own
	# account is acked unseen by the feed (_foreign_listing).
	if event in _CHANNEX_BOOKING_EVENTS or event in _CHANNEX_UNMAPPED_EVENTS:
		enqueue_feed_pull(conn.name)
		return {"ok": True, "queued": True}
	if event in _CHANNEX_MESSAGE_EVENTS:
		# ids only, and the message text never logged: the index is re-read
		from kamra.channel_messages import enqueue_messages_pull
		enqueue_messages_pull(conn.name)
		return {"ok": True, "queued": True}
	return {"ok": True, "ignored": event}


def _room_type_for(connection: str, external_id: str) -> str | None:
	return frappe.db.get_value(
		"Channel Room Mapping",
		{"connection": connection, "external_room_id": external_id},
		"room_type")


def _rate_plan_for(connection: str, external_rate_id: str | None) -> str | None:
	"""The Rate Plan the connection's mapping of this provider rate id names;
	None when the id is blank, unmapped or mapped to the base price."""
	if not external_rate_id:
		return None
	return frappe.db.get_value(
		"Channel Room Mapping",
		{"connection": connection, "external_rate_id": external_rate_id},
		"rate_plan") or None


def _storable_phone(phone: str | None) -> bool:
	"""Whether the Guest's Data/Phone field takes it: the check Frappe runs on
	insert (document.py, validate_phone_number(data, throw=True))."""
	return not phone or frappe.utils.validate_phone_number(phone)


def _storable_email(email: str | None) -> bool:
	"""Whether the Guest's Data/Email field takes it: every address Frappe
	splits out of it must be valid, as it checks on insert."""
	text = (email or "").strip()
	return not text or all(frappe.utils.validate_email_address(a)
	                       for a in frappe.utils.split_emails(text))


def _unstorable_contact(phone: str | None, email: str | None,
                        property: str | None) -> list[str]:
	"""The OTA contact the guest profile can't hold, exactly as it came (#468
	follow-up): a phone or an email Frappe would refuse on the Guest insert.
	It goes to the reservation's notes, so the booking is never lost over it."""
	from kamra import phone as phone_mod
	items = []
	typed = (phone or "").strip()
	if typed and not _storable_phone(phone_mod.for_property(typed, property)[0]):
		items.append(typed)
	mail = (email or "").strip()
	if not _storable_email(mail):
		items.append(mail)
	return items


def _name_words(name: str | None) -> set[str]:
	"""A name's words, whatever its case, accents or order."""
	text = unicodedata.normalize("NFKD", str(name or "")).casefold()
	return set(re.findall(r"\w+", "".join(c for c in text if not unicodedata.combining(c))))


def _same_person(a: str | None, b: str | None) -> bool:
	"""Whether one name is the other, or a shorter way to write it."""
	a, b = _name_words(a), _name_words(b)
	return a <= b or b <= a


NO_NAME = "OTA Guest"


def _find_or_create_guest(name: str, phone: str, email: str,
                          property: str | None = None) -> str:
	"""The OTA guest's profile: the one with this phone (or email) AND this
	name, as at the desk - a family or an agency shares one number. The phone
	is read with the property's country (#468); one that can't be read is kept
	as typed and flagged, never a reason to drop an already-acknowledged
	booking."""
	from kamra import phone as phone_mod
	typed = (phone or "").strip()
	phone, problem = phone_mod.for_property(typed, property)
	# #468 follow-up: what Frappe would refuse on the Guest insert stays off
	# the profile (blank) and on the reservation instead - see
	# _unstorable_contact. The phone is still flagged, without the number.
	if not _storable_phone(phone):
		phone, problem = "", phone_mod.INVALID
	if not _storable_email(email):
		email = ""
	words = _name_words(name) if name and name != NO_NAME else None
	for filt in ({"phone": phone_mod.matching(typed, property)} if phone else None,
	             {"email": email} if email else None):
		for g in frappe.get_all("Guest", filters=filt, fields=["name", "full_name"],
		                        order_by="creation asc") if filt else ():
			if words is None or _name_words(g.full_name) == words:
				return g.name
	parts = (name or NO_NAME).split(" ", 1)
	guest = frappe.get_doc({
		"doctype": "Guest", "first_name": parts[0],
		"last_name": parts[1] if len(parts) > 1 else "",
		"phone": phone or "", "email": email or "",
	}).insert(ignore_permissions=True).name
	phone_mod.flag(problem, "Guest", guest, property, "an OTA booking")
	return guest


def _fill_contact(guest: str, e: dict, property: str) -> None:
	"""The phone and email a profile the desk keyed did not have."""
	from kamra import phone as phone_mod
	phone = phone_mod.for_property(e.get("phone"), property)[0]
	had = frappe.db.get_value("Guest", guest, ["phone", "email"], as_dict=True)
	new = {"phone": phone if phone and not had.phone and _storable_phone(phone) else None,
	       "email": e.get("email") if not had.email and _storable_email(e.get("email")) else None}
	new = {k: v for k, v in new.items() if v}
	if new:
		doc = frappe.get_doc("Guest", guest)
		doc.update(new)
		doc.save(ignore_permissions=True)


def _blacklisted(guest: str, phone: str | None, property: str) -> bool:
	"""Whether the guest, or somebody with that number, is on the blacklist."""
	from kamra.api import _blacklisted_by_phone
	return bool(frappe.db.get_value("Guest", guest, "blacklisted") or _blacklisted_by_phone(phone, property))


def _reservations_for_booking(property: str, booking_id: str) -> list[dict]:
	"""Every Kamra reservation for one OTA booking: the single-room case
	(ota_ref == bookingId) and each line of a multi-room booking
	(ota_ref == "bookingId-<n>"). A cancel payload carries only the base
	bookingId, so it must reach all of them."""
	if not booking_id:
		return []
	# the id is OTA text: a literal, never a LIKE pattern ('%' would match all)
	esc = booking_id.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")
	return frappe.db.sql(
		"""SELECT name, status, ota_ref, ota_collect, ota_free_cancel_until,
		          room_type, ota_room_type, ota_sent, amount_after_tax, cancellation_fee
		   FROM `tabReservation`
		   WHERE property = %(p)s
		     AND (ota_ref = %(b)s OR ota_ref LIKE %(bl)s)""",
		{"p": property, "b": booking_id, "bl": esc + "-%"},
		as_dict=True)


def _platform_fees(property: str, e: dict, rows: list[dict]) -> tuple[dict, bool]:
	"""({reservation: what the platform charges for its cancellation}, whether
	what it says is unclear). Only for a booking the hotel collects: its one
	fee, less what the hotel already charged for the rooms it cancelled before,
	shared by what each room it cancels now costs. When the hotel had charged more
	than that fee, each of those rooms has its share of it. In another currency, or
	with a guest already in one of the rooms, it cannot be shared: unclear."""
	from kamra.channel_payments import HOTEL_COLLECTS
	if e.get("cancellation_fee") is None:
		return {}, bool(e.get("fee_unclear"))
	collected = [r for r in rows if r.get("ota_collect") in HOTEL_COLLECTS]
	fee = flt(e["cancellation_fee"])
	if not fee:
		return {r.name: 0.0 for r in collected}, False
	home = frappe.db.get_value("Property", property, "currency")
	if (e.get("currency") and home and e["currency"] != home) or any(
			r.status in ("Checked In", "Checked Out") for r in collected):
		return {}, True
	to_cancel = {r.name: flt(r.amount_after_tax) for r in collected if r.status == "Confirmed"}
	charged = _fees_on_folios([r for r in collected if r.status == "Cancelled"])
	before = round(sum(charged.values()), 2)
	if before > fee + 0.005:
		return {**_shared(fee, charged), **dict.fromkeys(to_cancel, 0.0)}, False
	if to_cancel and sum(to_cancel.values()) <= 0:
		return {}, True
	return _shared(round(fee - before, 2), to_cancel), False


def _shared(amount: float, weights: dict) -> dict:
	"""`amount` in cents by weight; the last one takes the rounding."""
	whole, out, left = sum(weights.values()), {}, amount
	for i, (name, weight) in enumerate(weights.items(), 1):
		out[name] = round(left if i == len(weights) else amount * weight / whole, 2)
		left = round(left - out[name], 2)
	return out


def _fees_on_folios(rows: list[dict]) -> dict:
	"""{cancelled room: the cancellation fee still on its folio}: what the desk took
	off since does not count."""
	names = [r.name for r in rows if flt(r.cancellation_fee)]
	on_folio = dict(frappe.db.sql(
		"""SELECT reservation, SUM(grand_total) FROM `tabFolio`
		   WHERE reservation IN %s AND folio_type = 'Guest' GROUP BY reservation""", (names,))) if names else {}
	out = {r.name: round(min(flt(r.cancellation_fee), flt(on_folio.get(r.name))), 2) for r in rows}
	return {name: fee for name, fee in out.items() if fee > 0}


_CONTACT_LINE_EN = ("Contact from {0} could not be saved on the guest profile "
                    "and is kept here: {1}")


def _contact_line(channel: str | None, items: list[str]) -> str:
	"""The notes line that keeps an OTA contact the guest profile can't
	hold (#468 follow-up)."""
	return _("Contact from {0} could not be saved on the guest profile and is kept here: {1}"
	         , lang=kept_lang()).format(channel, ", ".join(items))


def _kept_contact_line(notes: str | None) -> str | None:
	"""The contact line a reservation's notes already carry (#468 follow-up),
	in English or translated, so a modify without contact keeps it."""
	shapes = set()
	for template in (_CONTACT_LINE_EN.format("\0", "\1"), _contact_line("\0", ["\1"])):
		prefix, _sep, rest = template.partition("\0")
		shapes.add((prefix, rest.partition("\1")[0]))
	for line in (notes or "").splitlines():
		if any(line.startswith(prefix) and middle in line for prefix, middle in shapes):
			return line
	return None


def _sibling_reservation(property: str, e: dict, room_type: str | None = None):
	"""A modify that turns a one-room booking into several (X -> X-0, X-1),
	or several into one (X-0, X-1 -> X), renames its lines: the reservation
	under the other name is the same stay, with its folio and payments.

	Of several, the one that stays is the one sold as `room_type`, whichever
	room the guest dropped; then the one in house; then the first."""
	ref = e.get("ota_ref") or ""
	booking_id = e.get("booking_id") or ""
	if not booking_id or ref not in (booking_id, f"{booking_id}-0"):
		return None
	rows = [r for r in _reservations_for_booking(property, booking_id)
	        if r.status in ("Confirmed", "Requested", "Checked In")]
	if ref == booking_id:
		rows = [r for r in rows if r.ota_ref[len(booking_id) + 1:].isdigit()]
		rows.sort(key=lambda r: ((r.ota_room_type or r.room_type) != room_type,
		                         r.status != "Checked In", int(r.ota_ref[len(booking_id) + 1:])))
	else:
		rows = [r for r in rows if r.ota_ref == booking_id]
	return rows[0] if rows else None


def _locked_live_ota(property: str, ota_ref: str | None):
	"""The stay for this OTA reference, after the property inventory lock.

	A non-cancelled stay wins when a cancelled one shares the reference.
	The locking read sees a delivery that committed while this one waited.
	"""
	if not ota_ref:
		return None
	from kamra.kamra.doctype.reservation.reservation import lock_property_for_inventory
	lock_property_for_inventory(property)
	rows = frappe.db.sql(
		"""SELECT name, status FROM `tabReservation`
		   WHERE property = %s AND ota_ref = %s
		   ORDER BY CASE WHEN status = 'Cancelled' THEN 1 ELSE 0 END, creation
		   FOR UPDATE""",
		(property, ota_ref), as_dict=True)
	return rows[0] if rows else None


# ---------------------------------------------------------------------------
# What the platform changed
# ---------------------------------------------------------------------------
# A platform sends the whole booking on any change, a note included. Put over
# the record it undoes what the hotel changed since, so each booking keeps what
# its platform last sent (Reservation.ota_sent) and only the difference with it
# is applied. What both changed is the platform's, as with a total set by hand,
# and the desk is told.

def _print_of(text) -> str:
	"""A fingerprint to tell whether a name or a line is the one of last time,
	without keeping the guest's words twice."""
	return hashlib.sha256(str(text).strip().encode()).hexdigest()[:16]


def _name_print(name: str | None) -> str:
	return _print_of(" ".join(sorted(_name_words(name))))


def _lines(text: str | None) -> list[str]:
	return [line.strip() for line in re.split(r"<br\s*/?>|\n", text or "") if line.strip()]


# what _sent keeps besides for a platform that sends the hotel's part of the price
# (_at_sale_price): that part, the commission % its price came from, who collects, and
# whether the guest who pays at the hotel had paid it the commission when booking
_NET_KEYS = ("net", "fee_pct", "who", "taken_first")


def _at_sale_price(conn, e: dict, existing) -> dict:
	"""The event of a platform that sends what the hotel is paid (NET_CARD), at the
	price it sold: that amount and its commission, which is the one it sends or, with
	none, the agent's %. When the guest pays at the hotel and the agent does not take its
	commission first (commission_taken_first), that amount is the price already and the
	commission, a part of it the hotel pays later. A booking already here keeps the % it
	was sold with while the same one collects it, and which of the two ways it was. As it
	came: without a %, and for a booking that ended or left before its price was read so.
	In another currency its price is left as it was, and so is what is kept of it."""
	from kamra.channel_payments import HOTEL, NET_CARD, collector_of
	if e["channel"] not in NET_CARD:
		return e
	kept = sent_by_platform(frappe._dict(
		ota_sent=frappe.db.get_value("Reservation", existing.name, "ota_sent"))) if existing else {}
	kept = {k: kept[k] for k in _NET_KEYS if k in kept}
	if existing and not kept and existing.status in ("Checked Out", "Cancelled", "No Show"):
		return e
	home = frappe.db.get_value("Property", conn.property, "currency")
	if e.get("currency") and home and e["currency"] != home:
		return dict(e, **kept)
	net, commission = round(flt(e.get("total")), 2), round(flt(e.get("commission")), 2)
	who = collector_of(e.get("payment_collect"), e.get("payment_type"), e["channel"])
	if net <= 0:
		return e
	first = kept.get("taken_first")
	if first is None and who == HOTEL:
		first = bool(_ota_agent(e["channel"]).get("commission_taken_first"))
	how = {"who": who} if first is None else {"who": who, "taken_first": first}
	if who == HOTEL and not first:
		pct = commission * 100 / net or flt(kept.get("who") == who and kept.get("fee_pct")) or _commission_pct(
			e["channel"], who)
		return dict(e, commission=commission or round(net * pct / 100, 2), fee_pct=pct, **how)
	if commission > 0:
		total = round(net + commission, 2)
		pct = commission * 100 / total
	else:
		pct = flt(kept.get("who") == who and kept.get("fee_pct")) or _commission_pct(e["channel"], who)
		if not 0 < pct < 100:
			return e
		total = round(net * 100 / (100 - pct), 2)
	return dict(e, total=total, commission=round(total - net, 2), net=net, fee_pct=pct, **how)


# how far the price worked out of what a platform sent may be from the hotel's own
PRICE_BAND = 0.02


def _our_price(conn, e: dict, room_type: str) -> float | None:
	"""What the hotel was selling the nights of a platform's booking at there: the
	full room's price or, if nearer to what was sold, the one for its guests. None
	when a night has no price."""
	from kamra.channel_ari import _plan_night_rate
	plan = e["sent"]["rate_plan"] or None
	nights = range(max(1, (getdate(e["check_out"]) - getdate(e["check_in"])).days))
	prices = []
	for adults in (None, cint(e.get("adults")) or 2):
		rates = [_plan_night_rate(conn.property, room_type, plan, add_days(getdate(e["check_in"]), i), adults=adults)
		         for i in nights]
		if None not in rates:
			prices.append(float(sum(rates)))
	return min(prices, key=lambda price: abs(price - e["total"]), default=None)


def _another_price(reservation: str, e: dict) -> bool:
	"""Whether a platform's change brings another amount, or other nights, than
	what it last sent for the booking."""
	changed = _only_changes(frappe.get_doc("Reservation", reservation), e)["changed"]
	return bool(changed & {"check_in", "check_out", "total", "currency"})


def _tell_other_price(doc, e: dict, ours: float | None) -> None:
	"""A booking, new or changed, whose price, as read in what the platform sent
	(_at_sale_price), is not the hotel's: what it sent may not be what the hotel is paid, or who
	collects may be wrong. Nothing is corrected by itself."""
	if ours is None or abs(e["total"] - ours) <= ours * PRICE_BAND:
		return
	from kamra.localization import money_text
	if not e.get("net"):
		_tell_desk(doc, lambda: _(
			"{0} sent a price of {1}, but Kamra was selling those nights at {2}. "
			"Check on the platform how much the guest pays and how much the hotel gets.").format(
			e["channel"], *(money_text(doc.property, x) for x in (e["total"], ours))))
		return
	_tell_desk(doc, lambda: _(
		"{0} sent {1}: with its commission that would be a price of {2}, but Kamra was selling those nights at {3}. "
		"Check on the platform how much the guest pays and how much the hotel gets.").format(
		e["channel"], *(money_text(doc.property, x) for x in (e["net"], e["total"], ours))))


def _sent(conn, e: dict) -> dict:
	"""The state a platform's event carries, as Reservation.ota_sent keeps it."""
	return {
		**{k: e[k] for k in _NET_KEYS if k in e},
		"check_in": str(getdate(e["check_in"])),
		"check_out": str(getdate(e["check_out"])),
		"adults": cint(e.get("adults")) or 2,
		"children": cint(e.get("children")),
		"total": round(flt(e.get("total")), 2),
		"currency": e.get("currency") or "",
		"rate_plan": _rate_plan_for(conn.name, e.get("external_rate_id")) or "",
		"guest": _name_print(e.get("guest_name")),
		"notes": [_print_of(line) for line in _lines(e.get("notes"))],
	}


def sent_by_platform(doc) -> dict:
	"""What the platform last sent for this booking; {} when it is not kept."""
	try:
		return json.loads(doc.get("ota_sent") or "{}")
	except ValueError:
		return {}


def _amount_shown(value) -> float:
	"""An amount as the history shows it ("US$ 1,050.00", "$ 1.050,00"), as a
	number. 0 when it does not read as one: the same price is then put on the
	same nights again."""
	if not isinstance(value, str):
		return flt(value)
	text = re.sub(r"[^\d.,-]", "", value).strip(".,")
	whole, cents = re.fullmatch(r"(.*?)(?:[.,](\d{1,2}))?", text).groups()
	return flt((re.sub(r"[.,]", "", whole) or "0") + "." + (cents or "0"))


_HISTORY = ("check_in_date", "check_out_date", "adults", "children", "amount_after_tax", "rate_plan",
            "guest_name", "special_requests")


def _sent_before(doc) -> dict:
	"""What the platform last sent, for this booking's next change. One from
	before it was kept, or keyed by hand, is read from its history: as it stood
	when its platform's last change got in or, with none, when it was entered.
	What the history does not say is as the booking has it now."""
	kept = sent_by_platform(doc)
	if kept:
		return kept
	was = {f: doc.get(f) for f in _HISTORY}
	for data in _history(doc):
		for field, old, _new in json.loads(data or "{}").get("changed") or []:
			if field in was:
				was[field] = old

	def day(field):
		# the history keeps a date as the site shows it
		from frappe.utils.dateutils import user_to_str
		try:
			return str(getdate(user_to_str(was[field]) if isinstance(was[field], str) else was[field]))
		except Exception:
			return str(getdate(doc.get(field)))

	return {
		"check_in": day("check_in_date"), "check_out": day("check_out_date"),
		"adults": cint(was["adults"]) or 2, "children": cint(was["children"]),
		"total": round(flt(doc.get("ota_replaced_total")) or _amount_shown(was["amount_after_tax"]), 2),
		"currency": "", "rate_plan": was["rate_plan"] or "",
		"guest": _name_print(was["guest_name"]), "guest_name": was["guest_name"] or "",
		"notes": [_print_of(line) for line in _lines(was["special_requests"])],
	}


def _history(doc) -> list:
	"""What _sent_before reads of a booking's history: the data of each of its
	Versions, newest first, since its platform's last change got in or, with
	none, since it was entered. Of a stay of a list (channel_payments.one_load),
	read once for it and at once for every other stay of the list that may ask
	(reservation.holds_on_top, with nothing kept of what the platform sent),
	not again for each stay and each helper (HR-541)."""
	from kamra.channel_payments import ONE_LOAD
	load = frappe.flags.get(ONE_LOAD)
	if not load or doc.name not in load.rows:
		return _histories([doc])[doc.name]
	if doc.name not in load.histories:
		from kamra.kamra.doctype.reservation.reservation import holds_on_top
		load.histories.update(_histories([doc, *(
			r for n, r in load.rows.items()
			if n != doc.name and n not in load.histories and not sent_by_platform(r) and holds_on_top(r))]))
	return load.histories[doc.name]


def _histories(docs) -> dict:
	"""{booking: its history (_history)} of each of `docs` (documents or rows),
	in two queries for all of them. The revision that brought a booking is the
	newest applied one that names it (as `LIKE '%"<booking>"%'` does, whatever
	the case) and booked or modified something; one regular expression finds
	those of every booking at once, in one pass over the revisions."""
	since = {d.name: d.get("creation") for d in docs}
	names = sorted(since)
	found = set()
	for i in range(0, len(names), 500):
		part = names[i:i + 500]
		for row in frappe.db.sql(
				"""SELECT `applied_at`, `results` FROM `tabChannel Booking Revision`
				   WHERE `status` IN ('Applied', 'Acked') AND `results` REGEXP %s ORDER BY `applied_at` DESC""",
				('(?i)"' + _any_of(part) + '"',), as_dict=True):
			if not row.applied_at or not any(f'"{r}"' in row.results for r in ("booked", "modified")):
				continue
			text = row.results.lower()
			for name in part:
				if name not in found and f'"{name.lower()}"' in text:
					since[name] = row.applied_at
					found.add(name)
	out = {n: [] for n in names}
	of = {n.lower(): n for n in names}
	for i in range(0, len(names), 500):
		for v in frappe.db.sql(
				"""SELECT `docname`, `data`, `creation` FROM `tabVersion`
				   WHERE `ref_doctype` = 'Reservation' AND `docname` IN %s ORDER BY `creation` DESC""",
				(tuple(names[i:i + 500]),), as_dict=True):
			name = of.get((v.docname or "").lower())
			if name and (not since[name] or get_datetime(v.creation) > get_datetime(since[name])):
				out[name].append(v.data)
	return out


def _any_of(words) -> str:
	"""A regular expression that matches any of `words`, what they start with
	alike written once (a trie): tried on a text, it costs about what one of
	them does, not as many as there are."""
	tree: dict = {}
	for w in words:
		node = tree
		for ch in w:
			node = node.setdefault(ch, {})
		node[""] = {}

	def walk(node) -> str:
		alts = [re.escape(ch) + walk(sub) for ch, sub in sorted(node.items()) if ch]
		if not alts:
			return ""
		if len(alts) == 1 and "" not in node:
			return alts[0]
		return "(?:" + "|".join(alts) + ")" + ("?" if "" in node else "")
	return walk(tree)


def _only_changes(doc, e: dict) -> dict:
	"""The event with only what the platform changed on it: `check_in`,
	`check_out`, `adults` and `children` are the ones the booking is to have;
	`sold_in` and `sold_out`, the platform's own dates, which its price is for;
	`changed`, the keys of _sent that are not those of last time. `over` and
	`left` are for the desk: [(label, value now, the other value)] of what the
	platform put over the hotel's, and of what was left in a stay in house."""
	was, now = _sent_before(doc), e["sent"]
	in_house = doc.status == "Checked In"
	changed = {k for k, v in now.items() if v != was.get(k)}
	from_history = "guest_name" in was
	if from_history and (e.get("foreign") or not now["total"]):
		changed.discard("total")  # the history cannot say whether that price is another one
	if not was["currency"]:
		changed.discard("currency")
	have = {"check_in": str(getdate(doc.check_in_date)), "check_out": str(getdate(doc.check_out_date)),
	        "adults": cint(doc.adults), "children": cint(doc.children)}
	stay = {k: now[k] if k in changed else have[k] for k in have}
	left = []
	if in_house and stay["check_in"] != have["check_in"]:
		# the guest came in that day, whatever the platform says now
		left.append(("check_in", have["check_in"], stay["check_in"]))
		stay["check_in"] = have["check_in"]
	if stay["check_out"] <= stay["check_in"] and not doc.get("is_day_use"):
		# each one's half does not make a stay: the platform's dates, or in house the hotel's
		if in_house:
			left.append(("check_out", have["check_out"], stay["check_out"]))
			stay["check_out"] = have["check_out"]
		else:
			stay["check_in"], stay["check_out"] = now["check_in"], now["check_out"]
	over = [(k, stay[k], have[k]) for k in have if stay[k] != have[k] and (
		have[k] != was[k] or (in_house and k == "check_out" and stay[k] < have[k]))]
	return dict(e, **stay, sold_in=now["check_in"], sold_out=now["check_out"], changed=changed,
	            over=over, left=left, was_guest=was.get("guest_name"), was_notes=was["notes"])


def _tell_changes(doc, channel: str, over: list, left: list, *, hand_total: float | None = None,
                  papers: bool = False) -> None:
	"""The desk's bell for a platform's change, once the booking is saved: one,
	with all it changed. When it went over what the hotel had (`over`, or
	`hand_total`, the total the hotel had set by hand) it says so; else it is the
	plain one (kamra.notifications). `papers`: the document or the signature of
	the guest before went with them. What was left as it was (`left`) is told
	apart."""
	from kamra.localization import money_text
	from kamra.notifications import channel_change
	before = doc.get_doc_before_save()
	total, was_total = flt(doc.amount_after_tax, 2), flt(before.amount_after_tax, 2)

	def label(key):
		return {"check_in": _("Check-in"), "check_out": _("Check-out"), "adults": _("Adults"),
		        "children": _("Children"), "guest": _("Guest"), "room_type": _("Room type"), "total": _("Total")}[key]

	def show(key, value):
		if key.startswith("check_"):
			return formatdate(value, "dd/MM/yyyy")
		if key == "total":
			return money_text(doc.property, value)
		return _type_name(value) if key == "room_type" else str(value)

	def items() -> str:
		"""What is not as it was. The guest goes first: the bell cuts a long text."""
		out = []
		for key, field in (("guest", "guest_name"), ("check_in", "check_in_date"), ("check_out", "check_out_date"),
		                   ("room_type", "room_type"), ("adults", "adults"), ("children", "children")):
			now, was = doc.get(field), before.get(field)
			if key.startswith("check_"):
				now, was = getdate(now), getdate(was)
			elif key in ("adults", "children"):
				now, was = cint(now), cint(was)
			if now != was:
				out.append(_("{0}: {1} (it was {2})").format(label(key), show(key, now), show(key, was)))
			if key == "guest" and papers:
				out.append(_("the document, signature and online check-in of the guest before were removed"))
		if hand_total is None and abs(total - was_total) > 0.01:
			out.append(_("{0}: {1} (it was {2})").format(label("total"), show("total", total), show("total", was_total)))
		return "; ".join(out)

	if hand_total is not None:
		def say():
			rest = items()
			return _("{0} changed this booking: the total set by hand ({1}) is no longer valid; it is now {2}.").format(
				channel, show("total", hand_total), show("total", total)) + (f" {rest}." if rest else "")
		_tell_desk(doc, say)
	elif over and items():
		_tell_desk(doc, lambda: _("{0} changed what the hotel had on this booking. {1}. Check it with the "
		                          "guest.").format(channel, items()))
	elif before.status == doc.status:
		channel_change(doc, before)
	if left:
		_tell_desk(doc, lambda: _("{0} changed this booking with the guest in house and this was left as it "
		                          "was. {1}. Check it with the guest.").format(channel, "; ".join(
			_("{0}: {1} ({2} says {3})").format(label(k), show(k, a), channel, show(k, b)) for k, a, b in left)))


def _merged_notes(doc, e: dict, contact: str | None) -> str | None:
	"""The booking's notes with the platform's new ones in place of its old
	ones. What the hotel wrote stays."""
	old, new = set(e["was_notes"]), _lines(e.get("notes"))
	kept = [line for line in _lines(doc.special_requests)
	        if _print_of(line) not in old and line not in new and line != contact
	        and not (contact and _kept_contact_line(line))]
	return "\n".join([*new, *kept, *([contact] if contact else [])]) or None


def _by_hand(property: str, e: dict, room_type: str | None):
	"""A booking the desk keyed with the platform's reference before its sale
	came in, for that sale to complete it. With several rooms the desk has them
	all under the reference, or under "<reference>-<n>": each sale takes one of
	its room type, else the one of its number, else the first."""
	rows = [r for r in _reservations_for_booking(property, e.get("booking_id") or e.get("ota_ref"))
	        if not r.ota_sent and r.status in ("Confirmed", "Requested", "Held", "Pending Payment", "Checked In")]
	rows.sort(key=lambda r: (r.room_type != room_type, r.ota_ref != e.get("ota_ref"), r.ota_ref, r.name))
	return rows[0] if rows else None


def _apply_event(conn, e: dict, requested_reason: str | None = None) -> dict:
	"""One normalized OTA event -> the same paths a human would take."""
	e["channel"] = canonical_channel(e.get("channel")) or "OTA"
	existing = _locked_live_ota(conn.property, e.get("ota_ref"))
	if e["event"] == "modify" and not existing and e.get("ota_ref"):
		# one room to two (X -> X-0, X-1) or back: the line under its sibling
		# name is the same stay - keep it, with its folio and payments
		existing = _sibling_reservation(conn.property, e,
		                                _room_type_for(conn.name, e.get("room_type_external_id")))

	if e["event"] == "cancel":
		# A cancel frees the room(s) through the exact front-desk path. Who
		# collected decides the fee (HR-380, kamra.channel_payments): none
		# when the platform did; when the hotel did, the fee the platform says
		# (0: the hotel waived it there) or, when it says none, the channel's
		# free cancellation (free through ota_free_cancel_until, then the hotel's
		# policy fee; the hotel's own window when the channel sent none).
		# A channel booking gets its money back from the folio, never a
		# 6-month credit note; one with no ota_collect keeps the old way.
		from kamra.api import _do_cancel
		from kamra.channel_payments import HOTEL_COLLECTS, PLATFORM, _local_today
		from kamra.localization import money_text
		today = _local_today(conn.property)
		rows = _reservations_for_booking(
			conn.property, e.get("booking_id") or e.get("ota_ref"))
		if not rows:
			return {"ota_ref": e.get("ota_ref"), "result": "cancel_unmatched"}
		pct = next((flt(sent["fee_pct"]) for r in rows if flt((sent := sent_by_platform(r)).get("net"))), 0.0)
		if pct and flt(e.get("cancellation_fee")):  # the hotel's part of it, as its price (_at_sale_price)
			e = dict(e, cancellation_fee=round(flt(e["cancellation_fee"]) * 100 / (100 - pct), 2))
		cancelled, vouchers = [], []
		fees, unclear = _platform_fees(conn.property, e, rows)
		for r in rows:
			if r.status == "Checked In":
				# the guest is in the room: the stay goes on, and the desk is told
				_tell_desk(frappe.get_doc("Reservation", r.name), lambda: _(
					"{0} cancelled this booking and the guest is in house: the stay goes on. Talk to the "
					"guest and settle it with the platform.").format(e.get("channel") or "OTA"))
				continue
			if r.status == "Cancelled" and r.name in fees and \
					fees[r.name] < flt(r.cancellation_fee) - 0.005:
				# cancelled here before, for more than the platform now charges
				_tell_desk(frappe.get_doc("Reservation", r.name), lambda: _(
					"{0} now charges {1} for this cancellation, less than what is on the folio: take the "
					"difference off and refund it.").format(
					e.get("channel") or "OTA", money_text(conn.property, fees[r.name])))
				continue
			if r.status not in ("Confirmed", "Requested"):
				continue  # idempotent: already cancelled / checked out
			res = frappe.get_doc("Reservation", r.name)
			note = (f"Cancelled by {e.get('channel') or 'OTA'} "
			        f"({e.get('booking_id') or e.get('ota_ref')})")
			if r.status == "Requested":
				# a retained OTA sale holds no room and took no money
				_release(res, "Booked elsewhere", note)
				cancelled.append(r.name)
				continue
			until = r.get("ota_free_cancel_until")
			inside = (today > getdate(until)) if until and r.get("ota_collect") \
				and r.get("ota_collect") != PLATFORM else None
			out = _do_cancel(res, reason="Booked elsewhere", note=note,
			                 no_fee=r.get("ota_collect") == PLATFORM,
			                 inside_window=inside, channel_fee=fees.get(r.name), refuse_paid=False,
			                 issue_credit_note=0 if r.get("ota_collect") else 1)
			cancelled.append(r.name)
			if unclear and out["fee"] and r.get("ota_collect") in HOTEL_COLLECTS:
				_tell_desk(res, lambda: _(
					"It is not clear what {0} charges for this cancellation: the hotel's policy was applied ({1}). "
					"If it was waived on the platform, take the charge off and refund it.").format(
					e.get("channel") or "OTA", money_text(conn.property, out["fee"])))
			if out.get("credit_note_voucher"):
				vouchers.append(out["credit_note_voucher"])
		return {"ota_ref": e.get("ota_ref"),
		        "result": "cancelled" if cancelled else "already_cancelled",
		        "reservations": cancelled, "credit_notes": vouchers}

	room_type = _room_type_for(conn.name, e.get("room_type_external_id"))
	if not room_type:
		return {"ota_ref": e.get("ota_ref"), "result": "unmapped_room",
		        "external_room_id": e.get("room_type_external_id")}
	e = _at_sale_price(conn, e, existing)
	e = dict(e, sent=_sent(conn, e))
	property_currency = frappe.db.get_value("Property", conn.property, "currency")
	if e.get("currency") and property_currency and e["currency"] != property_currency:
		requested_reason = (f"{FOREIGN}: {e.get('total') or 0} "
		                    f"{e['currency']}; property currency {property_currency}")
		# Keep foreign money in the note, never in the property's ledger currency.
		e = dict(e, total=0, foreign=True)

	if e["event"] == "modify" and existing:
		ours = None
		if e.get("who") and not e.get("foreign") and _another_price(existing.name, e):
			ours = _our_price(conn, e, room_type)
		out = _apply_change(conn, existing, e, room_type, requested_reason)
		if out["result"] == "modified":
			_tell_other_price(frappe.get_doc("Reservation", existing.name), e, ours)
		return out

	keyed = None if e["event"] == "modify" else _by_hand(conn.property, e, room_type)
	ours = _our_price(conn, e, room_type) if e.get("who") and not existing else None
	if keyed:
		_apply_change(conn, keyed, e, room_type, requested_reason if e.get("foreign") else None)
		_fill_contact(frappe.db.get_value("Reservation", keyed.name, "guest"), e, conn.property)
		_tell_other_price(frappe.get_doc("Reservation", keyed.name), e, ours)
		existing = keyed
	if existing:
		return {"ota_ref": e["ota_ref"], "result": "duplicate_ignored",
		        "reservation": existing.name}

	guest = _find_or_create_guest(e.get("guest_name"), e.get("phone"),
	                              e.get("email"), conn.property)
	listed = not requested_reason and _blacklisted(guest, e.get("phone"), conn.property)
	if listed:
		requested_reason = BLACKLISTED
	notes = "\n".join(s for s in (e.get("notes"), requested_reason) if s)
	unstorable = _unstorable_contact(e.get("phone"), e.get("email"), conn.property)
	if unstorable:
		# #468 follow-up: what the profile refused stays on the reservation.
		notes = "\n".join(s for s in (notes, _contact_line(e.get("channel"), unstorable)) if s)
	doc = frappe.get_doc({
		"doctype": "Reservation",
		"property": conn.property,
		"guest": guest,
		"room_type": room_type,
		"ota_room_type": room_type,
		"check_in_date": e["check_in"],
		"check_out_date": e["check_out"],
		"adults": e.get("adults") or 2,
		"children": e.get("children") or 0,
		"source": "OTA",
		"status": "Requested" if requested_reason else "Confirmed",
		"channel": e.get("channel"),
		"ota_ref": e.get("ota_ref"),
		"special_requests": notes or None,
		"ota_sent": json.dumps(e["sent"], sort_keys=True),
		**_booker(e, conn.property),
		# the OTA already sold at its price - keep their number, don't reprice
		"auto_price": 0 if requested_reason or e.get("total") else 1,
		# the plan it was sold on (HR-86): priced on it when no amount came;
		# with an amount, the locked nights bill and the plan is not applied
		"rate_plan": _rate_plan_for(conn.name, e.get("external_rate_id")),
	})
	if e.get("total"):
		doc.amount_after_tax = e["total"]
		lock_channel_rates(doc, e["total"], e.get("nightly"))
	# who collects the room money and from when (HR-380)
	from kamra.channel_payments import apply_to as apply_collection
	apply_collection(doc, e)
	problems = _let_in(doc)
	try:
		doc.insert(ignore_permissions=True)
	except frappe.DuplicateEntryError:
		# The other delivery committed while this one waited on the property
		# lock. Hand back that stay instead of booking the guest twice.
		winner = _locked_live_ota(conn.property, e.get("ota_ref"))
		if winner:
			return {"ota_ref": e.get("ota_ref"), "result": "duplicate_ignored",
			        "reservation": winner.name}
		raise
	_set_commission(doc, e)
	_tell_let_in(doc, problems)
	_tell_other_price(doc, e, ours)
	if listed:
		_tell_desk(doc, lambda: _("{0} sold this booking to a guest on the blacklist: it is in Booking requests. "
		                          "Accept it, or cancel it on the platform too.").format(e["channel"]))
	from kamra.savings import log_action
	log_action("channel.booking", "Reservation", doc.name, conn.property,
	           minutes_saved=4,
	           rationale=f"{e.get('channel') or 'OTA'} booking "
	                     f"{e.get('ota_ref')} via {conn.provider}",
	           channel="API")
	# the availability push back to the channel is triggered by the
	# on_reservation_change doc_event this insert fires - no ad-hoc enqueue.
	return {"ota_ref": e.get("ota_ref"), "result": "booked",
	        "reservation": doc.name}


OVERBOOKED = "OTA overbooking — resolve"
BLACKLISTED = "Blacklisted guest — resolve"
FOREIGN = "OTA currency mismatch — resolve"


def _is_reason(line: str) -> bool:
	"""A notes line that says why a sale waits as a request."""
	return line.startswith((OVERBOOKED, BLACKLISTED, FOREIGN))


def _booker(e: dict, property: str) -> dict:
	"""Who made the booking, when somebody else stays."""
	name = e.get("booked_by")
	if not name:
		return {}
	from kamra import phone as phone_mod
	phone = phone_mod.for_property(e.get("phone"), property)[0]
	return {"booked_by_name": name, "booked_by_phone": phone if phone and _storable_phone(phone) else None}


def _set_commission(doc, e: dict) -> None:
	"""The channel's own commission when it sends one, else the site's default."""
	if e.get("commission"):
		doc.db_set("commission_amount", float(e["commission"]))
	else:
		set_ota_commission(doc, channel_commission_pcts().get(e.get("channel")))


def _let_in(doc, party: bool = True, arrival: bool = True) -> list[str]:
	"""The platform sold this booking already: more guests than the room type
	takes, or an arrival that has passed (it came in late), do not keep it out.
	Out, its room would be sold again and the guest would come anyway. Returns
	what the hotel's rules say about it, for _tell_let_in."""
	problems = []
	doc.flags.kamra_platform_sold = False
	for wanted, check in ((party, doc.validate_occupancy), (arrival, doc.validate_past_check_in)):
		if not wanted:
			continue
		try:
			_in_desk_language(doc.property, check)
		except frappe.ValidationError as exc:
			frappe.clear_last_message()
			problems.append(frappe.utils.strip_html(str(exc)))
	doc.flags.kamra_platform_sold = True
	return problems


def _tell_let_in(doc, problems: list[str]) -> None:
	if problems:
		_tell_desk(doc, lambda: _("{0} had already sold this booking and it was entered, but: {1} Settle it with "
		                          "the guest or the platform.").format(doc.get("channel") or "OTA", " ".join(problems)))


def _in_desk_language(property: str, say) -> str:
	"""What `say` returns, translated for the front desk: a worker has no user
	and would write in English."""
	from kamra.localization import desk_language
	with speaking(desk_language(property)):
		return say()


def _tell_desk(doc, say, to_author: bool = False) -> None:
	"""A comment on the booking and the front desk's bell, with what `say`
	returns. `to_author`: notifications.record's."""
	from kamra.notifications import record
	text = _in_desk_language(doc.property, say)
	doc.add_comment("Comment", text)
	record(doc.property, "front-desk", f"{doc.name}: {text}", doctype="Reservation",
	       name=doc.name, route=f"/reservations?open={doc.name}", to_author=to_author)


def _type_name(room_type: str | None) -> str:
	return frappe.db.get_value("Room Type", room_type, "room_type_name") or room_type or ""


def _sold_as(doc, room_type: str) -> bool:
	"""Whether the platform already had this booking as `room_type`: what it
	sends then is not a change of category, whatever room type the hotel has
	put the guest in since. A booking from before the field was kept is read
	from its history: any type it ever had."""
	if doc.get("ota_room_type"):
		return doc.ota_room_type == room_type
	if doc.room_type == room_type:
		return True
	for data in frappe.get_all("Version", filters={
			"ref_doctype": "Reservation", "docname": doc.name}, pluck="data"):
		for change in json.loads(data or "{}").get("changed") or []:
			if change[0] == "room_type" and change[1] == room_type:
				return True
	return False


def _apply_change(conn, existing, e: dict, room_type: str, requested_reason: str | None) -> dict:
	"""A platform's change to a booking Kamra has. It was already agreed with
	the guest, so what does not fit as it stands is fitted, in this order:

	- a guest in house stays in house, in the same room: another booking that
	  had that room for the new nights moves to a free one of its type, or is
	  left without a number; with no room left, the type is oversold and the
	  desk is told
	- a booking still to arrive drops its room number, then goes back to the
	  category the platform sold, and only then waits as a request"""
	from kamra.kamra.doctype.reservation.reservation import InventoryRefused
	from kamra.notifications import room_no
	doc = frappe.get_doc("Reservation", existing.name)
	e = _only_changes(doc, e)
	channel = e.get("channel") or "OTA"
	if doc.status == "Checked Out":
		# the bill is closed: nothing of it changes by itself
		if e["changed"] - {"notes", "guest", "rate_plan"}:
			_tell_desk(doc, lambda: _("{0} changed this booking after the guest left: nothing was changed here. "
			                          "Check it on the platform.").format(channel))
		doc.db_set("ota_sent", json.dumps(e["sent"], sort_keys=True), update_modified=False)
		return {"ota_ref": e["ota_ref"], "result": "left_already", "reservation": doc.name}

	def attempt(**fit):
		frappe.db.savepoint("ota_change")
		try:
			return _change_stay(conn, existing.name, e, room_type, requested_reason, **fit)
		except InventoryRefused:
			frappe.db.rollback(save_point="ota_change")
			return None

	out = attempt()
	if out:
		return out
	if existing.status == "Checked In":
		blocked = _blocked_in_house(doc, e)
		out = attempt(over_block=True) if blocked else None
		if blocked:
			_tell_desk(doc, lambda: _(
				"{0} changed this stay and room {1}, where the guest is, is blocked from {2} to {3}. Move the guest, "
				"or the block.").format(channel, room_no(doc.room), formatdate(blocked.from_date, "dd/MM/yyyy"),
				                        formatdate(blocked.to_date, "dd/MM/yyyy")))
		if out:
			return out
		others = _give_way(existing.name, e)
		out = attempt(over_block=bool(blocked))
		oversold = not out
		out = out or _change_stay(conn, existing.name, e, room_type, requested_reason, oversell=True, over_block=True)
		_tell_guest_kept_room(frappe.get_doc("Reservation", existing.name), channel, others, oversold)
		return out

	room = room_no(doc.room)
	for fit in ({"no_room": True}, {"no_room": True, "sold_type": True}):
		out = attempt(**fit)
		if out:
			doc = frappe.get_doc("Reservation", existing.name)
			if room:
				_tell_desk(doc, lambda: _(
					"{0} changed this booking and room {1} is taken on the new dates: it stays confirmed as "
					"{2}, without a room number. Assign it one.").format(channel, room, _type_name(doc.room_type)))
			return out
	out = _change_stay(conn, existing.name, e, room_type, OVERBOOKED, no_room=True)
	_tell_desk(frappe.get_doc("Reservation", existing.name), lambda: _(
		"{0} changed this booking and there is no room left for it: it is now in Booking requests. Find it "
		"a room, or settle it with the platform.").format(channel))
	return out


def _blocked_in_house(doc, e: dict):
	"""The Room Block on an in-house guest's own room for the stay's new nights."""
	after = frappe.get_doc("Reservation", doc.name)
	after.check_in_date, after.check_out_date = e["check_in"], e["check_out"]
	after._doc_before_save = doc
	return after.blocked_by()


def _give_way(name: str, e: dict) -> list[tuple[str, str | None]]:
	"""The bookings still to arrive that hold an in-house guest's room on the
	stay's new nights: each to a free room of its type, else without a number.
	Returns [(booking, its new room or None)]."""
	from kamra.api import _available_rooms_raw
	stay = frappe.db.get_value("Reservation", name, ["property", "room"], as_dict=True)
	if not stay.room:
		return []
	out = []
	for other in frappe.db.sql_list(
			"""SELECT name FROM `tabReservation`
			   WHERE room = %(room)s AND name != %(name)s
			     AND status IN ('Confirmed', 'Held', 'Pending Payment')
			     AND check_in_date < %(co)s
			     AND GREATEST(check_out_date, DATE_ADD(check_in_date, INTERVAL 1 DAY)) > %(ci)s
			   ORDER BY check_in_date, name FOR UPDATE""",
			{"room": stay.room, "name": name, "ci": e["check_in"], "co": e["check_out"]}):
		doc = frappe.get_doc("Reservation", other)
		free = [r.name for r in _available_rooms_raw(
			stay.property, doc.room_type, str(doc.check_in_date), str(doc.check_out_date))]
		for room in [*free, None]:
			frappe.db.savepoint("ota_give_way")
			try:
				doc = frappe.get_doc("Reservation", other)
				doc.room = room
				doc.save(ignore_permissions=True)
			except frappe.ValidationError:
				frappe.db.rollback(save_point="ota_give_way")
				continue
			out.append((other, room))
			break
	return out


def _tell_guest_kept_room(doc, channel: str, others: list, oversold: bool) -> None:
	"""What the platform's change of an in-house stay did to other bookings."""
	from kamra.notifications import room_no

	def say():
		lines = []
		if oversold:
			lines.append(_("OVERBOOKED ({0}).").format(_type_name(doc.room_type)))
		lines.append(_("{0} changed the stay of {1}, in house in room {2}: it now ends on {3}.").format(
			channel, doc.guest_name, room_no(doc.room), formatdate(doc.check_out_date, "dd/MM/yyyy")))
		for other, room in others:
			if room:
				lines.append(_("Booking {0} had that room and now has room {1}.").format(other, room_no(room)))
			else:
				lines.append(_("Booking {0} had that room and is left without one: find it another.").format(other))
		if oversold and all(room for _other, room in others):
			lines.append(_("Find a room of another type for one of the arrivals."))
		return " ".join(lines)

	_tell_desk(doc, say)
	for other, _room in others:
		frappe.get_doc("Reservation", other).add_comment("Comment", _in_desk_language(doc.property, say))


@bell_if_over("name", "Reservation")
def _change_stay(conn, name: str, e: dict, room_type: str, requested_reason: str | None = None, *,
                 no_room: bool = False, sold_type: bool = False, oversell: bool = False,
                 over_block: bool = False) -> dict:
	"""Put a platform's change (_only_changes) on its booking and save it. The
	room and the room type the hotel chose stand unless the platform changed the
	category it sold (or `no_room` / `sold_type` give them up)."""
	doc = frappe.get_doc("Reservation", name)
	from kamra.channel_payments import HOTEL, _own_total, collector_of
	from kamra.folio import party_difference
	arrived = doc.status == "Checked In"
	# what the hotel charges apart for more guests than were sold (party_change), looked at again once this is saved
	apart = party_difference(name) and (_own_total(doc),)
	had_room, had_type, recategorised = doc.room, doc.room_type, not _sold_as(doc, room_type)
	# The price the booking has stands - with the nights the hotel added or took
	# off, or the total it set by hand (api.set_stay_total) - until the platform
	# sends another one, or other dates, or collects a hand-set total itself
	replaced, hand_total = float(doc.get("ota_replaced_total") or 0), float(doc.amount_after_tax or 0)
	repriced = recategorised or bool(e["changed"] & {"check_in", "check_out", "total", "currency"}) or bool(
		replaced and collector_of(e.get("payment_collect"), e.get("payment_type"),
		                          e.get("channel") or doc.get("channel")) != HOTEL)
	if e.get("foreign") and not repriced:
		requested_reason = None  # the desk settled that price already
	# a price in another currency says nothing to a bill already open: it stays
	keeps_money = not repriced or bool(arrived and requested_reason)
	if sold_type or (recategorised and not arrived):
		doc.room_type = room_type
	doc.ota_room_type = room_type
	if not arrived and doc.room and (
			no_room or frappe.db.get_value("Room", doc.room, "room_type") != doc.room_type):
		doc.room = None
	party = (cint(doc.adults), cint(doc.children), doc.room_type) != (e["adults"], e["children"], had_type)
	arrival = getdate(doc.check_in_date) != getdate(e["check_in"])
	doc.check_in_date = getdate(e["check_in"])
	doc.check_out_date = getdate(e["check_out"])
	doc.adults = e["adults"]
	doc.children = e["children"]
	doc.ota_ref = e["ota_ref"]
	# the plan it was sold on (HR-86); an unmapped rate leaves the one it had
	if "rate_plan" in e["changed"]:
		doc.rate_plan = e["sent"]["rate_plan"] or doc.rate_plan
	over, left = list(e["over"]), list(e["left"])
	had_guest = doc.guest
	if _another_guest(doc, e):
		if arrived:
			left.append(("guest", doc.guest_name, e["guest_name"]))
		else:
			over.append(("guest", e["guest_name"], doc.guest_name))
			doc.guest = _find_or_create_guest(e["guest_name"], e.get("phone"), e.get("email"), conn.property)
			doc.guest_name = frappe.db.get_value("Guest", doc.guest, "full_name")
			doc.update(_booker(e, conn.property))
	papers = False  # whether the guest before had handed in a document or signed
	if doc.guest != had_guest:
		from kamra.api import clear_old_guest_checkin, drop_old_guest_scan
		papers = clear_old_guest_checkin(doc)[0]
	# #468 follow-up: a modify carries the contact line too - the new one
	# when the channel sends a contact the profile can't hold, else the one
	# the reservation already had.
	unstorable = _unstorable_contact(e.get("phone"), e.get("email"), conn.property)
	contact = (_contact_line(e.get("channel"), unstorable) if unstorable
	           else _kept_contact_line(doc.special_requests))
	if "notes" in e["changed"] or unstorable:
		doc.special_requests = _merged_notes(doc, e, contact)
	if requested_reason or doc.status != "Requested":
		lines = _lines(doc.special_requests)
		if requested_reason or any(_is_reason(line) for line in lines):
			doc.special_requests = "\n".join([*(line for line in lines if not _is_reason(line)),
			                                  *([requested_reason] if requested_reason else [])]) or None
	if not keeps_money:
		doc.ota_replaced_total = 0
		doc.auto_price = 0 if requested_reason or e.get("total") else 1
		if not doc.auto_price:
			doc.amount_after_tax = e.get("total") or 0
			# the new price has no breakdown yet: the one of the old price would
			# add its tax again when the save taxes the new nights
			doc.amount_before_tax = doc.tax_amount = 0
			had_nights = list(doc.night_rates)
			# its price is for its own dates; the nights the hotel has besides keep theirs
			doc.check_in_date, doc.check_out_date = getdate(e["sold_in"]), getdate(e["sold_out"])
			lock_channel_rates(doc, e.get("total"), e.get("nightly"))
			doc.check_in_date, doc.check_out_date = getdate(e["check_in"]), getdate(e["check_out"])
			if e.get("total"):
				doc.keep_own_nights(e["sold_in"], e["sold_out"], had_nights)
	# who collects and from when (HR-380): recomputed, money kept
	from kamra.channel_payments import PAID_TO_PLATFORM, PLATFORM, VIRTUAL_CARD, nights_charged, over_paid_here
	from kamra.channel_payments import apply_to as apply_collection
	was_collector = doc.get("ota_collect")
	apply_collection(doc, e)
	# it collects now what the hotel did: the money itself, or with its virtual card
	platform_now = doc.ota_collect in PAID_TO_PLATFORM and was_collector not in PAID_TO_PLATFORM
	card_no_more = doc.ota_collect == PLATFORM and was_collector == VIRTUAL_CARD
	doc.flags.kamra_oversell, doc.flags.kamra_over_block = oversell, over_block
	doc.flags.kamra_party_charge_looked_at = True
	problems = _let_in(doc, party, arrival)
	old_transition = frappe.flags.kamra_status_transition
	try:
		if requested_reason and not arrived:
			doc.status = "Requested"
			frappe.flags.kamra_status_transition = True
		doc.save(ignore_permissions=True)
	finally:
		frappe.flags.kamra_status_transition = old_transition
	doc.db_set("ota_sent", json.dumps({**e["sent"], **nights_charged(doc, e["sent"])}, sort_keys=True),
	           update_modified=False)
	if doc.guest != had_guest:
		papers = drop_old_guest_scan(doc)[0] or papers
		for folio in frappe.get_all("Folio", filters={
				"reservation": doc.name, "folio_type": "Guest", "status": "Open"}, pluck="name"):
			frappe.db.set_value("Folio", folio, {"guest": doc.guest, "guest_name": doc.guest_name})
	if e.get("commission") or not keeps_money:
		_set_commission(doc, e)
	taken_off = 0.0
	if apart and (recategorised or e["changed"] & {"check_in", "check_out", "adults", "children", "total", "currency"}):
		from kamra.party_change import platform_changed
		taken_off = platform_changed(doc, *apart)
	channel = e.get("channel") or "OTA"
	# the hotel may have lowered it on the platform too: then no total is lost
	lost = replaced and not keeps_money and abs(flt(doc.amount_after_tax) - hand_total) > 0.01
	_tell_changes(doc, channel, over, left, hand_total=hand_total if lost else None, papers=papers)
	_tell_let_in(doc, problems)
	if arrived and requested_reason:
		_tell_desk(doc, lambda: _("{0} changed this stay in another currency: its price was left as it was. "
		                  "Check it.").format(channel))
	if doc.status == "Checked In" and recategorised and doc.room_type != room_type:
		from kamra.notifications import room_no
		_tell_desk(doc, lambda: _("{0} changed this booking to {1} and the guest is in house in room {2}: the guest "
		                  "stays there. Move them if it was agreed.").format(
			channel, _type_name(room_type), room_no(doc.room)))
	elif had_room and not doc.room and not no_room and doc.status == "Confirmed":
		_tell_desk(doc, lambda: _("{0} changed this booking to {1}: it has no room number now. Assign it one.").format(
			channel, _type_name(room_type)))
	if doc.status == "Checked In" and doc.ota_collect in PAID_TO_PLATFORM and was_collector not in PAID_TO_PLATFORM:
		from kamra.folio import back_from_company
		back_from_company(doc)
	# (before the arrival, what the card had paid is told by bell_if_over)
	if (platform_now or (card_no_more and arrived)) and (taken := over_paid_here(doc)) > 0.01:
		# only a person knows whether it is the guest's money or a wrong entry (HR-496)
		from kamra.localization import money_text
		_tell_desk(doc, lambda: " ".join((
			_("{0} now collects this booking and the hotel had already taken {1}.").format(
				channel, money_text(doc.property, taken)),
			*([] if arrived else [_("If it is the guest's money, give it back from the bill before check-in.")]))),
			to_author=True)
	if doc.status == "Checked In":
		# the platform's payment on the bill follows the new total (HR-380)
		from kamra.channel_payments import adjust_platform_payment
		adjust_platform_payment(doc, e.get("revision_id"))
	if taken_off:
		from kamra.party_change import tell_to_give_back
		tell_to_give_back(doc, taken_off)
	# a link already sent for the amount before this change (hand_total is the
	# total it had, whoever set it); last, once the platform's payment on the bill
	# follows the new total, or a right link for extras would look out of date
	from kamra.payments import annul_outdated_links
	annul_outdated_links(doc, hand_total, platform_collects=platform_now or card_no_more, charges_changed=bool(taken_off))
	return {"ota_ref": e["ota_ref"], "result": "modified", "reservation": name}


# «Payment Collect: Hotel collect» and «OTA Commission: 220.50», as the platforms send them in the notes, on a line of their
# own or among other things
_DEAL = re.compile(
	r"\bpayment collect(?:ion)?\s*:\s*(?:(?:[\w.]+\s+)?collect(?:s|ed)?\b|virtual\s+card\b|[\w.]+)[\s,;|.]*"
	r"|\b(?:ota|channel|platform)\s+commission(?:\s+amount)?\s*:\s*(?:[A-Z]{0,3}\$|€|(?:USD|EUR|UYU|BRL|ARS)\b)?\s*-?\d[\d.,]*"
	r"(?:\s*(?:%|(?:USD|EUR|UYU|BRL|ARS|GBP|CLP|PYG|INR)\b))?[\s,;|.]*", re.I)


def _without_deal(line: str) -> str:
	"""A line of the notes without what is between the hotel and the platform."""
	left = _DEAL.sub(" ", line)
	return line if left == line else re.sub(r"\s{2,}", " ", left).strip(" ,;|")


def printable_requests(res) -> str | None:
	"""A booking's notes without the lines that are the hotel's business: why a
	sale waits as a request, the stay rules it broke, a contact kept there, the
	money lines Airbnb sends in them, and what any platform says of who collects
	and of the commission the hotel pays it. For the card the guest signs."""
	rules_en = "Booked by {0} outside the stay rules: {1}"
	rules = [re.escape(text).replace(r"\{0\}", ".*").replace(r"\{1\}", ".*") for text in (
		rules_en, _("Booked by {0} outside the stay rules: {1}", lang=kept_lang()),
		_in_desk_language(res.property, lambda: _("Booked by {0} outside the stay rules: {1}")))]
	money = canonical_channel(res.get("channel")) == "Airbnb"
	return "\n".join(
		line for line in map(_without_deal, _lines(res.get("special_requests")))
		if line and not _is_reason(line) and not _kept_contact_line(line)
		and not any(re.fullmatch(rule, line) for rule in rules)
		and not (money and re.fullmatch(r"[A-Z][A-Za-z ]+: -?[\d.,]+( [A-Z]{3})?", line))) or None


def _another_guest(doc, e: dict) -> bool:
	"""Whether the platform put the booking in another person's name. The same
	one written longer (from the document) or shorter is not another."""
	name = e.get("guest_name")
	if "guest" not in e["changed"] or not name or name == NO_NAME or _same_person(name, doc.guest_name):
		return False
	return not (e.get("was_guest") and _same_person(name, e["was_guest"]))


def split_held_night(property: str, room_type_doc, gross, exempt) -> tuple:
	"""(pre-tax room rate, tax %) for one night of a price that is held whole,
	such as an OTA's total. `gross` is what the guest pays for the night: the
	tax is inside it, and so is the levy when the property's rates hold it -
	unless the stay is exempt, which is billed no levy to take out."""
	from kamra.pricing import rates_include_levy, room_gst_rate, room_net_rate

	if rates_include_levy(property) and not exempt:
		return room_net_rate(property, room_type_doc, gross, tax_included=True)
	gst = Decimal(str(room_gst_rate(property, room_type_doc, Decimal(str(gross)))))
	pre = Decimal(str(gross)) / (1 + gst / 100)
	gst2 = Decimal(str(room_gst_rate(property, room_type_doc, pre)))
	if gst2 != gst:  # the slab follows the pre-tax rate
		gst = gst2
		pre = Decimal(str(gross)) / (1 + gst / 100)
	return pre, gst


def lock_channel_rates(doc, total_after_tax, nightly=None) -> None:
	"""Lock an OTA booking's nightly rates from the channel's own prices.

	The OTA sold the stay at its price (`total_after_tax`, tax included), so
	the folio must bill that - not today's rack rate. The channel's per-night
	prices say how the total splits across the nights (an even split when it
	sends none); each night's share has the room tax backed out at the slab
	its own pre-tax rate falls in. A zero total (currency mismatch, retained
	for staff) locks nothing."""
	total = float(total_after_tax or 0)
	if total <= 0 or not doc.room_type:
		return
	from frappe.utils import date_diff, getdate

	from kamra.pricing import room_rate_digits

	nights = max(date_diff(doc.check_out_date, doc.check_in_date), 1)
	dates = [str(add_days(doc.check_in_date, i)) for i in range(nights)]
	given = {str(getdate(n["date"])): float(n.get("amount") or 0)
	         for n in (nightly or []) if n.get("date")}
	weights = [given.get(d, 0.0) for d in dates]
	if not sum(weights):
		weights = [1.0] * nights
	rt = frappe.get_doc("Room Type", doc.room_type)
	rows, running = [], 0.0
	scale = total / sum(weights)
	# the room rate keeps the decimals the property's own bookings keep
	digits = room_rate_digits(doc.property)
	for i, (d, w) in enumerate(zip(dates, weights, strict=True)):
		gross = round(total - running, 2) if i == nights - 1 else round(w * scale, 2)
		running += gross
		# the OTA's total is the guest's price
		pre, gst = split_held_night(doc.property, rt, gross, doc.get("levy_exempt"))
		rows.append({"stay_date": d, "rate": round(float(pre), digits),
		             "gst_rate": float(gst), "meal_amount": 0,
		             "demand_premium_pct": 0})
	doc.set("night_rates", rows)
	doc.rate_lock_key = None


def _reconcile_booking_rooms(conn, booking_id: str, keep: set) -> None:
	"""After a modify, a room line the payload no longer carries is a room the
	guest dropped. Release it (no credit note - a modify is not a cancel). One
	the desk keyed under the booking's reference (api._next_room_ref) was never
	in the payload: it stays."""
	for r in _reservations_for_booking(conn.property, booking_id):
		if r.ota_ref in keep or r.status not in ("Confirmed", "Requested") or not _came_from_platform(r):
			continue
		_release(frappe.get_doc("Reservation", r.name), "Other",
		         f"Room removed on modify by {conn.provider}")


def _came_from_platform(r) -> bool:
	"""Whether the platform ever sent this room. One from before ota_sent was
	kept is named in the revision that brought it."""
	return bool(r.ota_sent or frappe.db.exists("Channel Booking Revision", {
		"status": ("in", ("Applied", "Acked")), "results": ("like", f'%"{r.name}"%')}))


def _release(doc, reason: str, note: str) -> None:
	"""Cancel without a fee or credit note."""
	frappe.flags.kamra_cancelling = True
	try:
		doc.status = "Cancelled"
		doc.cancellation_reason = reason
		doc.cancellation_note = note
		doc.save(ignore_permissions=True)
	finally:
		frappe.flags.kamra_cancelling = False


def process_webhook_events(connection: str, payload: dict) -> None:
	"""Enqueued worker for an inbound OTA webhook (one delivery = one booking).

	Kept off the request path so the endpoint can answer Aiosell instantly.
	The whole booking is applied in one transaction (_apply_booking_events)."""
	conn = frappe.get_doc("Channel Manager Connection", connection)
	if not conn.active:
		return
	events = provider_for(conn.provider).parse_webhook(conn, payload)
	if not events:
		return
	booking_id = events[0].get("booking_id") or events[0].get("ota_ref")
	try:
		_apply_booking_events(conn, events)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- background webhook worker persists the completed booking before returning; reviewed as intentional
	except Exception:
		frappe.db.rollback()
		# an explicit message: without one Frappe stores the traceback with
		# its local variables (the payload) on a developer-mode site, and the
		# error itself may quote the guest
		frappe.log_error(
			title=f"OTA webhook apply failed: {conn.name} / {booking_id}",
			message=_scrub_guest(frappe.get_traceback(with_context=False), events))


def _apply_booking_events(conn, events: list[dict]) -> list[dict]:
	"""One booking's events in one transaction. A new booking is all or
	nothing: on a capacity refusal every line is rolled back and retained as
	Requested for staff to resolve. In a change only the line that has no room
	waits; the others keep theirs, and the lines it dropped are released.
	Returns _apply_event's results; commits nothing - the caller does. Any
	other error propagates."""
	if not events:
		return []
	from kamra.kamra.doctype.reservation.reservation import InventoryRefused
	if events[0].get("event") == "modify":
		results = []
		for e in events:
			frappe.db.savepoint("ota_line")
			try:
				results.append(_apply_event(conn, e))
			except InventoryRefused:  # a room the change adds
				frappe.db.rollback(save_point="ota_line")
				results.append(_apply_event(conn, e, requested_reason=OVERBOOKED))
		_reconcile_booking_rooms(
			conn, events[0].get("booking_id") or events[0].get("ota_ref"),
			keep={e.get("ota_ref") for e in events})
		return results
	try:
		return [_apply_event(conn, e) for e in events]
	except InventoryRefused:
		if events[0].get("event") != "book":
			raise
		frappe.db.rollback()
		return [_apply_event(conn, e, requested_reason=OVERBOOKED) for e in events]


# ---------------------------------------------------------------------------
# Channex: the booking revisions feed
# ---------------------------------------------------------------------------
# Channex's webhook is a signal; the bookings are the unacked revisions of
# its feed. One worker per connection reads them oldest first and, one
# transaction per revision, applies it, commits and only then acks it:
# Channex wipes the guest's contact data from an acked revision, and an
# unacked one comes back in the feed, so a failure is retried from there.
# A revision is the booking's whole state: one that fails does not hold back
# the next ones of its booking, and the next one applied replaces it.

FEED_JOB = "channex-feed::{connection}"
_FEED_PAUSE = "channex_pause::{connection}"
_FEED_ERROR = "channex_feed_error::{connection}"
_REVISION_ERROR = "channex_revision_error::{connection}::{revision}"


def enqueue_feed_pull(connection: str) -> None:
	"""One pull per connection at a time: the webhook and the cron share it."""
	frappe.enqueue("kamra.channel_manager.pull_feed", queue="short",
	               connection=connection, job_id=FEED_JOB.format(connection=connection),
	               deduplicate=True)


def enqueue_channex_pulls() -> None:
	"""Every minute: a pull for each active Channex connection. The webhook
	makes it instant; this catches whatever a webhook missed."""
	for name in frappe.get_all("Channel Manager Connection",
	                           filters={"provider": "Channex", "active": 1}, pluck="name"):
		enqueue_feed_pull(name)


def _scrub(text: str, revision: dict) -> str:
	"""An error text with the revision's guest and card data taken out."""
	customer = revision.get("customer") or {}
	secrets = [str(v) for v in customer.values() if isinstance(v, str | int) and len(str(v)) > 2]
	secrets += [str(v) for v in (revision.get("guarantee") or {}).values()
	            if isinstance(v, str | int) and len(str(v)) > 2]
	for room in revision.get("rooms") or []:
		for g in (room.get("guests") or []) if isinstance(room, dict) else []:
			secrets += [str(v) for v in g.values() if isinstance(v, str) and len(v) > 2] if isinstance(g, dict) else []
	for key in ("notes", "raw_message"):
		if isinstance(revision.get(key), str) and len(revision[key]) > 2:
			secrets.append(revision[key])
	for secret in sorted(set(secrets), key=len, reverse=True):
		text = text.replace(secret, "[redacted]")
	return text


def _revision_row(conn, rev: dict):
	"""The revision's row, created on first sight; attempts += 1, committed."""
	rid = rev["id"]
	if frappe.db.exists("Channel Booking Revision", rid):
		row = frappe.get_doc("Channel Booking Revision", rid)
	else:
		row = frappe.get_doc({"doctype": "Channel Booking Revision", "revision_id": rid,
			"connection": conn.name})
	row.booking_id = rev.get("booking_id") or rev.get("ota_reservation_code") or ""
	row.ota_name = rev.get("ota_name") or ""
	row.revision_status = rev.get("status") if rev.get("status") in (
		"new", "modified", "cancelled") else None
	row.inserted_at = rev.get("inserted_at") or ""
	row.attempts = (row.attempts or 0) + 1
	if row.is_new():
		row.insert(ignore_permissions=True)
	else:
		row.save(ignore_permissions=True)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- feed worker: the attempt is recorded before the revision is applied
	return row


class _UnappliedRevision(Exception):
	"""A revision the PMS cannot take as it stands (a room nobody mapped)."""


def _apply_revision(conn, row, rev: dict) -> None:
	"""Apply one revision and mark its row Applied in the same transaction."""
	from kamra.channels import channex
	results = _apply_booking_events(conn, channex.revision_events(rev))
	unmapped = [r.get("external_room_id") for r in results if r.get("result") == "unmapped_room"]
	if unmapped:
		raise _UnappliedRevision(
			f"Unmapped Channex room type(s): {', '.join(str(u) for u in unmapped)}")
	row.status = "Applied"
	row.applied_at = frappe.utils.now_datetime()
	row.last_error = None
	row.results = json.dumps([{"result": r.get("result"),
		"reservation": r.get("reservation") or r.get("reservations")} for r in results])[:2000]
	row.save(ignore_permissions=True)
	_replace_older(row)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- feed worker: the booking and its row commit together, before the ack


def _replace_older(row) -> None:
	"""The booking's earlier revisions that never got in are out of date now:
	none is put over this one. They count as acked - the next pass acks those the
	feed still has, and Channex only gives one for 30 minutes, so an older one
	would never be. In the same transaction as the revision that replaces them."""
	if not row.booking_id:
		return
	for old in frappe.get_all("Channel Booking Revision", filters={
			"connection": row.connection, "booking_id": row.booking_id,
			"status": ("in", ("Received", "Failed")), "name": ("!=", row.name)},
			fields=["name", "inserted_at", "creation"]):
		if (old.inserted_at or "", get_datetime(old.creation)) < (
				row.inserted_at or "", get_datetime(row.creation)):
			frappe.db.set_value("Channel Booking Revision", old.name, {
				"status": "Acked", "applied_at": row.applied_at,
				"results": json.dumps([{"result": "replaced", "by": row.name}])})


def _tell_unapplied(conn, row, rev: dict, exc: Exception) -> None:
	"""The front desk's bell, once per revision, for one Kamra cannot take: what
	to do by hand, and why. A refusal says so at once; any other error may pass
	on its own and waits for the third try."""
	refused = isinstance(exc, frappe.ValidationError | _UnappliedRevision)
	if not refused and (row.attempts or 0) < 3:
		return
	if frappe.db.exists("Kamra Notification", {"reference_doctype": row.doctype, "reference_name": row.name}):
		return
	from kamra.notifications import record
	code = str(rev.get("ota_reservation_code") or rev.get("unique_id") or rev.get("booking_id") or "")
	stays = _reservations_for_booking(conn.property, code)

	def say():
		text = {
			"new": _("{0} sold booking {1} and it could not be entered: enter it by hand with that booking "
			         "reference."),
			"cancelled": _("{0} cancelled booking {1} and it could not be cancelled here: cancel it by hand."),
		}.get(rev.get("status"), _("{0} changed booking {1} and the change could not be entered: check the "
		                           "booking against the platform and correct it by hand."))
		text = text.format(canonical_channel(rev.get("ota_name")) or "OTA", code)
		if refused:
			text += " " + _("Reason: {0}").format(_scrub(frappe.utils.strip_html(str(exc)), rev))
		return text

	text = _in_desk_language(conn.property, say)
	record(conn.property, "front-desk", text, doctype=row.doctype, name=row.name,
	       route=f"/reservations?open={stays[0].name}" if stays else "/reservations")


def _fail_revision(conn, row, rev: dict, exc: Exception) -> None:
	"""The row keeps the last error and its attempts; the Error Log gets one
	entry an hour per revision (the cron retries it every minute)."""
	frappe.db.rollback()
	row.reload()
	row.status = "Failed"
	row.last_error = _scrub(f"{type(exc).__name__}: {exc}", rev)[:500]
	row.save(ignore_permissions=True)
	_tell_unapplied(conn, row, rev, exc)
	key = _REVISION_ERROR.format(connection=conn.name, revision=rev["id"])
	if frappe.cache.get_value(key):
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- feed worker: the failure is recorded; the revision stays unacked in the feed
		return
	frappe.cache.set_value(key, 1, expires_in_sec=3600)
	frappe.log_error(title=f"Channex revision {rev['id']} failed: {conn.name}",
	                 message=_scrub(frappe.get_traceback(with_context=False), rev),
	                 reference_doctype="Channel Booking Revision", reference_name=row.name)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- feed worker: the failure is recorded; the revision stays unacked in the feed


def _feed_error(conn, exc: Exception) -> None:
	"""A feed that cannot be read (401, 5xx, timeout): one Error Log an hour."""
	key = _FEED_ERROR.format(connection=conn.name)
	if frappe.cache.get_value(key):
		return
	frappe.cache.set_value(key, 1, expires_in_sec=3600)
	frappe.log_error(title=f"Channex feed {conn.name}", message=f"{type(exc).__name__}: {exc}"[:1000])
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- feed worker: keep the error log of a failed pass


def _feed_answered(conn, answered: bool) -> None:
	"""Since when Channex has not given the feed (feed_down_since; empty while
	it does), for whoever watches the connection. Written only when it changes,
	on a fresh snapshot: the row may have moved while Channex was answering."""
	if answered != bool(conn.get("feed_down_since")):
		return
	try:
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- feed worker: nothing pending, a fresh snapshot
		frappe.db.set_value("Channel Manager Connection", conn.name, "feed_down_since",
		                    None if answered else frappe.utils.now_datetime(), update_modified=False)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- feed worker: kept whatever the pass does next
	except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
		frappe.db.rollback()  # the next pass writes it


def _foreign_listing(conn, rev: dict) -> bool:
	"""An Airbnb revision Channex mapped to no room: a listing of the host's own
	account the hotel does not sell. True only when every room has no
	room_type_id and no stay of the property carries its code (a hotel booking
	moved to such a listing still fails, for staff)."""
	if canonical_channel(rev.get("ota_name")) != "Airbnb":
		return False
	rooms = rev.get("rooms") or []
	if not rooms or not all(isinstance(r, dict) and not r.get("room_type_id") for r in rooms):
		return False
	code = str(rev.get("ota_reservation_code") or rev.get("unique_id")
	           or rev.get("booking_id") or "")
	refs = [code] + [f"{code}-{i}" for i in range(len(rooms))]
	return not frappe.db.exists("Reservation", {"property": conn.property, "ota_ref": ("in", refs)})


def _pause(conn, seconds: int) -> dict:
	until = time.time() + seconds
	frappe.cache.set_value(_FEED_PAUSE.format(connection=conn.name), until, expires_in_sec=seconds)
	return {"paused": seconds}


def pull_feed(connection: str) -> dict:
	"""Worker (short queue): apply and ack the connection's unacked Channex
	revisions, oldest first, at most one page a pass. Returns {"acked",
	"failed", "skipped"}, or {"paused": seconds} while Channex rate-limits."""
	from kamra.channels import channex
	conn = frappe.get_doc("Channel Manager Connection", connection)
	counts = {"acked": 0, "failed": 0, "skipped": 0}
	if not conn.active or conn.provider != "Channex":
		return counts
	until = frappe.cache.get_value(_FEED_PAUSE.format(connection=conn.name))
	if until and float(until) > time.time():
		return {"paused": max(1, math.ceil(float(until) - time.time()))}
	if not conn.external_property_id:
		# without filter[property_id] the feed is the whole account's, and an
		# ack wipes another property's guest in Channex
		_feed_error(conn, ValueError("No external_property_id: the Channex property id of this "
		                             "connection is missing, so its feed is not read."))
		return counts

	try:
		revisions = channex.fetch_feed(conn)
	except channex.ChannexRateLimited as exc:
		_feed_answered(conn, False)
		return _pause(conn, exc.retry_after)
	except Exception as exc:
		_feed_answered(conn, False)
		_feed_error(conn, exc)
		return counts
	_feed_answered(conn, True)

	for rev in revisions:
		if str(rev.get("property_id") or "") != str(conn.external_property_id):
			# another property's revision (or nobody's): neither stored, applied nor acked
			counts["skipped"] += 1
			_feed_error(conn, ValueError(f"Revision {rev.get('id')} is for Channex property "
			                             f"{rev.get('property_id')!r}, not {conn.external_property_id!r}: "
			                             "skipped, not acked."))
			continue
		if _foreign_listing(conn, rev):
			# the host's own Airbnb listing: acked (Channex then wipes its guest),
			# never applied, stored nor reported - only its short id in the log
			try:
				channex.ack_revision(conn, rev["id"])
			except channex.ChannexRateLimited as exc:
				return _pause(conn, exc.retry_after)
			except Exception as exc:
				_feed_error(conn, exc)
				continue
			counts["ignored"] = counts.get("ignored", 0) + 1
			frappe.logger("kamra.channex").info(
				f"Airbnb revision {str(rev['id'])[:8]} of an unmapped listing acked, not applied")
			continue
		row = _revision_row(conn, rev)
		if row.status not in ("Applied", "Acked"):
			try:
				_apply_revision(conn, row, rev)
			except Exception as exc:
				_fail_revision(conn, row, rev, exc)
				counts["failed"] += 1
				continue
		try:
			channex.ack_revision(conn, rev["id"])
		except channex.ChannexRateLimited as exc:
			return _pause(conn, exc.retry_after)
		except Exception as exc:
			# applied and committed: the next pass only acks it
			_feed_error(conn, exc)
			continue
		row.status = "Acked"
		row.acked_at = frappe.utils.now_datetime()
		row.save(ignore_permissions=True)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- feed worker: record the ack
		counts["acked"] += 1
	return counts


def _norm(s: str) -> str:
	return (s or "").strip().lower().replace(" ", "").replace("_", "").replace("-", "")


@frappe.whitelist()
@require_perm("Channel Manager Connection", "sync_channels")
def import_room_mappings(connection: str, dry_run: int = 0):
	"""Property mapping, done once: pull the provider's room + rate-plan codes
	(via the adapter's fetch_property_details) and map them onto this
	property's room types.

	Auto-matches a provider room to a Kamra Room Type by code or name, then
	creates/updates a Channel Room Mapping (external_room_id = provider room id,
	external_rate_id = the room's first rate plan). Anything it can't place is
	returned under `unmatched` so you can map it by hand. Pass dry_run=1 to
	preview without writing.

	A provider that prices each rate plan (details["per_rate_plan"], Channex)
	gets one mapping per provider rate plan instead, matched to a Kamra Rate
	Plan by code or name; the one plan of a room left unmatched sells the
	room type's base price. `warnings` lists what to check by hand: currency,
	time zone, room counts, per-person plans and fixed-amount plans.

	Without the provider's property id it says so and calls nobody: for
	Channex, GET properties/ would read the account, not the hotel (HR-140)."""
	conn = frappe.get_doc("Channel Manager Connection", connection)
	provider = provider_for(conn.provider)
	if not hasattr(provider, "fetch_property_details"):
		frappe.throw(_("{0} does not support mapping import.").format(conn.provider))
	if missing_property_id(conn):
		frappe.throw(no_property_id_message())
	details = provider.fetch_property_details(conn)

	rts = frappe.get_all("Room Type",
	                     filters={"property": conn.property, "disabled": 0},
	                     fields=["name", "room_type_code", "room_type_name"])
	index = {}
	for rt in rts:
		for key in (rt.room_type_code, rt.room_type_name,
		            rt.name.split("-")[-1]):
			index.setdefault(_norm(key), rt.name)

	if details.get("per_rate_plan"):
		return _import_rate_plan_mappings(conn, details, index, int(dry_run or 0))

	created, updated, unmatched = [], [], []
	for r in details.get("rooms") or []:
		room_id = str(r.get("room_id") or "")
		rateplans = r.get("rateplans") or []
		rate_id = str(rateplans[0].get("rateplan_id")) if rateplans else None
		match = index.get(_norm(r.get("room_id"))) \
			or index.get(_norm(r.get("room_name")))
		if not match:
			unmatched.append({
				"room_id": room_id, "room_name": r.get("room_name"),
				"rateplans": [rp.get("rateplan_id") for rp in rateplans]})
			continue
		existing = frappe.db.get_value(
			"Channel Room Mapping",
			{"connection": connection, "room_type": match}, "name")
		row = {"room_type": match, "external_room_id": room_id,
		       "external_rate_id": rate_id}
		if int(dry_run or 0):
			(updated if existing else created).append(row)
			continue
		if existing:
			frappe.db.set_value("Channel Room Mapping", existing, {
				"external_room_id": room_id, "external_rate_id": rate_id})
			updated.append({**row, "name": existing})
		else:
			doc = frappe.get_doc({
				"doctype": "Channel Room Mapping", "connection": connection,
				**row}).insert(ignore_permissions=True)
			created.append({**row, "name": doc.name})
	return {"hotel_id": details.get("hotel_id"),
	        "hotel_name": details.get("hotel_name"),
	        "created": created, "updated": updated, "unmatched": unmatched,
	        "warnings": []}


def _import_rate_plan_mappings(conn, details: dict, index: dict, dry_run: int) -> dict:
	"""import_room_mappings for a provider that prices each rate plan: one
	Channel Room Mapping per provider rate plan, found again by
	(connection, external_rate_id)."""
	from frappe.utils import get_system_timezone
	plans = {}
	# the non-refundable rate is the website's only (kamra.non_refundable): never matched to a provider plan
	for p in frappe.get_all("Rate Plan", filters={"property": conn.property, "disabled": 0, "non_refundable": 0},
	                        fields=["name", "code", "rate_plan_name", "modifier_type"]):
		for key in (p.code, p.rate_plan_name):
			if key:
				plans.setdefault(_norm(key), p)
	prop = frappe.db.get_value("Property", conn.property, ["currency", "timezone"], as_dict=True) or {}
	warnings, warned = [], set()

	def warn(code: str, key, message: str) -> None:
		if (code, key) not in warned:
			warned.add((code, key))
			warnings.append({"code": code, "message": message})

	if details.get("currency") and prop.get("currency") and details["currency"] != prop["currency"]:
		warn("currency", None, _("The channel manager sells in {0}; this property is in {1}.").format(
			details["currency"], prop["currency"]))
	timezone = prop.get("timezone") or get_system_timezone()
	if details.get("timezone") and details["timezone"] != timezone:
		warn("timezone", None, _("The channel manager's property time zone is {0}; this property's is {1}.").format(
			details["timezone"], timezone))

	created, updated, unmatched = [], [], []
	for r in details.get("rooms") or []:
		room_id = str(r.get("room_id") or "")
		rateplans = r.get("rateplans") or []
		match = index.get(_norm(r.get("room_id"))) or index.get(_norm(r.get("room_name")))
		if not match:
			unmatched.append({"room_id": room_id, "room_name": r.get("room_name"),
			                  "rateplans": [rp.get("rateplan_id") for rp in rateplans],
			                  "reason": _("No room type matches it.")})
			continue
		rooms = frappe.db.count("Room", {"room_type": match})
		if r.get("count_of_rooms") is not None and int(r["count_of_rooms"]) != rooms:
			warn("count_of_rooms", room_id, _("The channel manager has {0} rooms of {1}; Kamra has {2}.").format(
				r["count_of_rooms"], r.get("room_name") or room_id, rooms))
		paired, loose = [], []
		for rp in rateplans:
			plan = plans.get(_norm(rp.get("rateplan_name"))) or plans.get(_norm(rp.get("rateplan_id")))
			(paired if plan else loose).append((rp, plan))
		if len(loose) == 1:  # the room's own price: no Kamra plan, the base price
			paired.append((loose[0][0], None))
			loose = []
		for rp, _plan in loose:
			unmatched.append({"room_id": room_id, "room_name": r.get("room_name"),
			                  "rateplan_id": str(rp.get("rateplan_id") or ""), "rateplan_name": rp.get("rateplan_name"),
			                  "reason": _("Several rate plans of this room match no Kamra rate plan: map them by hand.")})
		for rp, plan in paired:
			rate_id = str(rp.get("rateplan_id") or "")
			# a plan priced per person needs no warning: the outbox sends it a rate per occupancy
			if plan and plan.modifier_type in ("Amount", "Absolute"):
				warn("fixed_amount", plan.name, _("Rate plan {0} adds a fixed amount: on the channels it applies every "
				                                  "night, on direct bookings once per stay.").format(plan.rate_plan_name))
			row = {"room_type": match, "external_room_id": room_id, "external_rate_id": rate_id,
			       "rate_plan": plan.name if plan else None}
			existing = frappe.db.get_value("Channel Room Mapping",
			                               {"connection": conn.name, "external_rate_id": rate_id}, "name")
			if dry_run:
				(updated if existing else created).append(row)
				continue
			if existing:
				doc = frappe.get_doc("Channel Room Mapping", existing)
				doc.update(row)
				doc.save(ignore_permissions=True)
				updated.append({**row, "name": existing})
			else:
				doc = frappe.get_doc({"doctype": "Channel Room Mapping", "connection": conn.name,
				                      **row}).insert(ignore_permissions=True)
				created.append({**row, "name": doc.name})
	return {"hotel_id": details.get("hotel_id"), "hotel_name": details.get("hotel_name"),
	        "created": created, "updated": updated, "unmatched": unmatched, "warnings": warnings}


@frappe.whitelist()
@require_perm("Channel Manager Connection", "view_channels")
def connection_status(property: str):
	"""The sync-health card: connections, mappings, last push."""
	out = []
	for name in _connections(property, only_active=False):
		c = frappe.get_doc("Channel Manager Connection", name)
		out.append({
			"name": c.name, "provider": c.provider, "active": c.active,
			"external_property_id": c.external_property_id,
			"mappings": len(_mappings(name)),
			"last_push": str(c.last_push or ""),
			"last_push_status": c.last_push_status,
			"webhook_url": f"/api/method/kamra.channel_manager.webhook"
			               f"?connection={c.name}",
		})
	return out
