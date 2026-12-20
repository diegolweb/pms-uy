# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

"""Reservation status machine (ADR-006) and inventory-live statuses.

Hotel desk bookings stay on Confirmed+. STR / Instant public bookings may use
Held and Pending Payment. Request-to-Book is stubbed via Property.booking_mode.
"""

from __future__ import annotations

# Statuses that consume sellable inventory (must stay in sync with
# kamra.siu.availability.LIVE_STATUSES).
LIVE_STATUSES = ("Confirmed", "Checked In", "Held", "Pending Payment")

# Not yet secured by a payment or by the desk: cancelling one is free, as it
# is when its hold lapses (expire_holds).
UNSECURED_STATUSES = ("Pending Payment", "Held")
# The stays still to arrive: the desk expects them and their room is taken,
# whether or not the payment is in.
EXPECTED_STATUSES = ("Confirmed", *UNSECURED_STATUSES)

# How long an identical agent booking (no idempotency_key) counts as a retry
# of the first one. Lives here, not in api.py, so the frappe-free MCP
# registry can quote it in the tool docs.
AGENT_DUPLICATE_WINDOW_MINUTES = 10

NON_INVENTORY = (
	"Waitlist",
	"Inquiry",
	"Quoted",
	"Requested",
	"Cancelled",
	"No Show",
	"Checked Out",
)

# Allowed transitions. Missing edge = forbidden (except no-op same status).
# Cancelled / No Show are terminal from live states via dedicated APIs.
TRANSITIONS: dict[str, frozenset[str]] = {
	"Inquiry": frozenset({"Quoted", "Cancelled"}),
	"Quoted": frozenset({"Requested", "Held", "Pending Payment", "Confirmed", "Cancelled"}),
	"Requested": frozenset({"Held", "Pending Payment", "Confirmed", "Cancelled"}),
	"Held": frozenset({"Pending Payment", "Confirmed", "Cancelled"}),
	"Pending Payment": frozenset({"Confirmed", "Cancelled"}),
	"Waitlist": frozenset({"Confirmed", "Held", "Pending Payment", "Cancelled"}),
	"Confirmed": frozenset({"Checked In", "Cancelled", "No Show"}),
	"Checked In": frozenset({"Checked Out", "Cancelled"}),
	# reinstate_checkout only (same business day); it owns the transition
	"Checked Out": frozenset(),
	"Cancelled": frozenset(),
	"No Show": frozenset(),
}

DEFAULT_HOLD_MINUTES = 120


def holds_inventory(status: str | None) -> bool:
	return (status or "") in LIVE_STATUSES


def assert_transition(old_status: str | None, new_status: str | None):
	"""Raise if moving between statuses is not allowed.

	Bypassed when ``frappe.flags.kamra_status_transition`` is set (APIs that
	own the transition) or during cancel via ``kamra_cancelling``.
	"""
	import frappe
	from frappe import _

	if frappe.flags.kamra_status_transition or frappe.flags.kamra_cancelling:
		return
	old = old_status or ""
	new = new_status or ""
	if not old or old == new:
		return
	allowed = TRANSITIONS.get(old)
	if allowed is None:
		return
	if new not in allowed:
		frappe.throw(
			_("Cannot move reservation from {0} to {1}.").format(
				_(old, context="reservation status").lower(),
				_(new, context="reservation status").lower()),
			title=_("Invalid status change"),
		)


def hold_expiry(minutes: int | None = None):
	from frappe.utils import add_to_date, now_datetime

	mins = int(minutes or DEFAULT_HOLD_MINUTES)
	if mins < 5:
		mins = 5
	return add_to_date(now_datetime(), minutes=mins)


def resolve_instant_status(
	*,
	advance_due: float,
	hold_minutes: int | None = None,
) -> tuple[str, object | None]:
	"""Instant-book initial status from payment terms.

	Pay-at-property (nothing due now) → Confirmed.
	Advance required → Pending Payment with hold expiry.
	"""
	if float(advance_due or 0) <= 0:
		return "Confirmed", None
	return "Pending Payment", hold_expiry(hold_minutes)


def lock_sius_for_booking(property: str, room_type: str) -> list[str]:
	"""Row-lock Sellable Units for this room type's competition group (ADR-007).

	Lock order: whole_property SIUs first, then individual/composite, by name,
	to avoid deadlocks across concurrent hybrid bookings.
	"""
	import frappe

	if not frappe.db.exists("DocType", "Sellable Unit"):
		return []
	units = frappe.get_all(
		"Sellable Unit",
		filters={"property": property, "room_type": room_type, "is_active": 1},
		fields=["name", "unit_kind", "competition_group"],
	)
	if not units:
		return []
	groups = list({u.competition_group for u in units if u.competition_group})
	siblings = frappe.get_all(
		"Sellable Unit",
		filters={"competition_group": ("in", groups), "is_active": 1}
		if groups
		else {"name": ("in", [u.name for u in units])},
		fields=["name", "unit_kind"],
	)
	# whole_property before individual/composite; then name for stability
	kind_rank = {"whole_property": 0, "composite": 1, "individual": 2}
	ordered = sorted(
		siblings,
		key=lambda r: (kind_rank.get(r.unit_kind, 9), r.name),
	)
	locked = []
	for row in ordered:
		frappe.db.get_value("Sellable Unit", row.name, "name", for_update=True)
		locked.append(row.name)
	return locked


def find_by_idempotency(property: str, key: str) -> str | None:
	import frappe

	if not key or not frappe.db.has_column("Reservation", "idempotency_key"):
		return None
	return frappe.db.get_value(
		"Reservation",
		{"property": property, "idempotency_key": key},
		"name",
	)


# What expire_holds records on a lapsed hold: an allowed cancellation_reason
# option plus the specific cause in the note.
HOLD_EXPIRY_REASON = "Other"
HOLD_EXPIRY_NOTE = "Hold / payment window expired"


# A payment the gateway already collected keeps the hold until its event comes,
# this much at a time.
PAID_STEP_MINUTES = 30
# A gateway that does not answer: the hold waits, at most this long past its end.
SILENT_GATEWAY_MINUTES = 60
# Money the gateway says it collected and whose event has not come: the desk is
# told once, this long after it was first seen.
PAID_WITHOUT_EVENT_MINUTES = 60
# The gateway is asked before the hold ends (the job runs every 15 minutes), so
# a guest who paid never reads that the booking expired.
HOLD_LOOKAHEAD_MINUTES = 20
# A hold with money on its bill is never released: the desk is told, and told
# again this much later while it is still waiting.
PAID_HOLD_HOURS = 24


def expire_holds() -> dict:
	"""Release Held / Pending Payment reservations past hold_expires_on.

	One with money on its bill, or on its group's, or taken outside its bills
	(paid_outside_bills), is never released: the desk is told (_keep_paid_hold). A group whose bill covers its rooms is confirmed first.
	The gateway is asked first (kamra.payments.unsettled_payment): a booking
	the guest already paid waits for its money and one whose gateway does not
	answer waits for the next run (SILENT_GATEWAY_MINUTES at most). A payment in
	review does not lengthen the hold. A booking that is released has its open
	links annulled, and the gateway cancels what was still pending on them. One
	with no hold_expires_on is never released: nobody has sent its guest a link
	to pay yet (kamra.link_watch tells the desk).

	The rooms of a web booking of several rooms (public_api.book_rooms) go with
	their main room, whose payment is for all of them: while it waits, so do
	they, and they are released with it."""
	import frappe
	from frappe.utils import add_to_date, get_datetime, now_datetime

	if not frappe.db.has_column("Reservation", "hold_expires_on"):
		return {"expired": 0}
	from kamra.group_deposit import confirm_all_covered
	confirm_all_covered()
	now = now_datetime()
	rows = frappe.get_all(
		"Reservation",
		filters=[
			["status", "in", ["Held", "Pending Payment"]],
			["hold_expires_on", "is", "set"],
			["hold_expires_on", "<", add_to_date(now, minutes=HOLD_LOOKAHEAD_MINUTES)],
		],
		fields=["name", "property", "hold_expires_on", "payment_review_since"],
		order_by="hold_expires_on asc",
		limit=200,
	)
	expired = 0
	for row in rows:
		name = row.name
		# one savepoint per hold: a hold that fails to save is rolled back on
		# its own and logged, and the job carries on releasing the others
		savepoint = "kamra_expire_hold"
		try:
			frappe.db.savepoint(savepoint)
			# released with its main room earlier in this run, or one that its main room decides for
			if frappe.db.get_value("Reservation", name, "status") not in WAITING or waits_on_main(name):
				continue
			if _hold_waits(row, now) or get_datetime(row.hold_expires_on) >= now:
				continue
			doc = _release(frappe.get_doc("Reservation", name), now)
			rooms = [row] + [frappe._dict(name=n, property=row.property, hold_expires_on=row.hold_expires_on)
			                 for n in waiting_with(name)]
			for other in rooms[1:]:
				_release(frappe.get_doc("Reservation", other.name), now)
			# last: the gateway cannot be rolled back
			if all(_annul_links_of_lapsed(r, now) for r in rooms):
				expired += len(rooms)
				_close_emptied_group(name)
				if doc.get("payment_review_since"):
					_tell_released_in_review(doc)
			else:
				frappe.db.rollback(save_point=savepoint)
		except Exception:
			try:
				frappe.db.rollback(save_point=savepoint)
			except Exception:
				pass  # the savepoint itself failed; nothing of this hold to undo
			from kamra.privacy import guest_traceback
			frappe.log_error(title=f"Hold expiry failed for {name}",
			                 message=guest_traceback(("Reservation", name)),
			                 reference_doctype="Reservation",
			                 reference_name=name)
	# Scheduler commits at end of the job; do not frappe.db.commit() here.
	return {"expired": expired}


def _release(doc, now):
	"""Cancel a hold that was never paid: it was not a sale."""
	import frappe

	frappe.flags.kamra_status_transition = True
	frappe.flags.kamra_cancelling = True
	try:
		doc.status = "Cancelled"
		# cancellation_reason is a fixed list (reports group by it); the
		# specific cause goes in the free-text note
		doc.cancellation_reason = HOLD_EXPIRY_REASON
		doc.cancellation_note = HOLD_EXPIRY_NOTE
		doc.cancelled_on = now
		doc.hold_expires_on = None
		doc.save(ignore_permissions=True)
	finally:
		frappe.flags.kamra_status_transition = False
		frappe.flags.kamra_cancelling = False
	return doc


def may_replace_hold(res) -> bool:
	"""Whether the guest's unpaid hold can give way to the booking they are
	making instead. Not with money on its bills or taken outside them
	(paid_outside_bills), nor while the gateway has, is reviewing or cannot
	tell about a payment. Its open links are annulled first, so no payment can land
	on a booking about to be released; if the new one then fails, the hold
	stays and its page asks for a new link. The gateway cannot be rolled back:
	the caller commits."""
	from frappe.utils import now_datetime

	from kamra.payments import unsettled_payment
	return (_paid_on_bills(res.name) <= 0 and _paid_by_group(res.name) <= 0 and not paid_outside_bills(res.name)
	        and unsettled_payment(res.name)["state"] == "none" and _annul_links_of_lapsed(res, now_datetime()))


def replace_hold(name: str) -> None:
	"""Release the hold a new booking takes the place of, in the transaction
	that saves it. One that stopped being an unpaid hold is left alone."""
	import frappe
	from frappe.utils import flt, now_datetime

	doc = frappe.get_doc("Reservation", name, for_update=True)
	if doc.status not in ("Held", "Pending Payment") or flt(doc.advance_paid):
		return
	from kamra.panel_language import kept_lang
	# the main room of a web booking of several rooms takes its other rooms with it
	for room in [doc] + [frappe.get_doc("Reservation", n, for_update=True) for n in waiting_with(name)]:
		if flt(room.advance_paid):
			continue
		_release(room, now_datetime())
		room.add_comment("Comment", frappe._(
			"Released: the guest went back and made another booking instead of paying this one.", lang=kept_lang()))
	_close_emptied_group(name)


WAITING = ("Held", "Pending Payment")


def waiting_with(main: str) -> list[str]:
	"""The other rooms, still waiting for its payment, of the web booking of
	several rooms whose main room is `main` (public_api.book_rooms), by name;
	[] for any other booking."""
	import frappe

	group = frappe.db.get_value("Group Booking", {"master_reservation": main}, "name")
	if not group or frappe.db.get_value("Reservation", main, "source") != "Website":
		return []
	return frappe.get_all("Reservation", filters={
		"group_booking": group, "name": ("!=", main), "source": "Website",
		"status": ("in", list(WAITING))}, pluck="name", order_by="name asc")


def _close_emptied_group(main: str) -> None:
	"""The Group Booking of a web booking of several rooms whose rooms were all
	released, cancelled with them."""
	import frappe

	group = frappe.db.get_value("Group Booking", {"master_reservation": main}, "name")
	if (group and frappe.db.get_value("Reservation", main, "source") == "Website"
			and not frappe.db.exists("Reservation", {"group_booking": group, "status": ("!=", "Cancelled")})):
		frappe.db.set_value("Group Booking", group, "status", "Cancelled")


def waits_on_main(name: str) -> str | None:
	"""The main room a room of a web booking of several rooms waits on: while
	the main room waits for the payment that is for all of them, its other rooms
	are neither released nor kept on their own. None for any other booking, and
	once the main room stopped waiting (paid, cancelled at the desk)."""
	import frappe

	row = frappe.db.get_value("Reservation", name, ["group_booking", "source"], as_dict=True)
	if not row or not row.group_booking or row.source != "Website":
		return None
	main = frappe.db.get_value("Group Booking", row.group_booking, "master_reservation")
	if not main or main == name:
		return None
	state = frappe.db.get_value("Reservation", main, ["status", "source"], as_dict=True)
	return main if state and state.source == "Website" and state.status in WAITING else None


def _hold_waits(row, now) -> bool:
	"""Whether a hold at its end is kept for now, because the gateway has its
	money (hold_expires_on moves on: the guest's page reads it) or cannot tell.
	A payment still in review is noted, so its guest and the desk are told when
	the hold is released, and waits for nothing."""
	import frappe
	from frappe.utils import add_to_date, get_datetime

	if _keep_paid_hold(row, now):
		return True
	from kamra.payments import unsettled_payment
	payment = unsettled_payment(row.name)
	if payment["state"] == "none":
		return False
	if payment["state"] == "silent":
		return now < add_to_date(get_datetime(row.hold_expires_on), minutes=SILENT_GATEWAY_MINUTES)
	values = {"payment_review_since": row.payment_review_since or payment["since"] or now}
	if payment["state"] == "paid":
		# what the gateway already collected is never released: its event is coming
		values["hold_expires_on"] = row.hold_expires_on = max(
			add_to_date(now, minutes=PAID_STEP_MINUTES), get_datetime(row.hold_expires_on))
	elif get_datetime(row.hold_expires_on) >= now:
		return False
	frappe.db.set_value("Reservation", row.name, values, update_modified=False)
	if payment["state"] != "paid":
		return False
	_tell_paid_without_event(row, now)
	return True


def _tell_paid_without_event(row, now) -> None:
	"""A booking kept because the gateway has its money, whose event never came:
	a comment and the desk's bell, once, PAID_WITHOUT_EVENT_MINUTES after it was
	first seen."""
	import frappe
	from frappe.utils import add_to_date, get_datetime

	key = f"kamra_paid_without_event:{row.name}"
	seen = frappe.cache.get_value(key, use_local_cache=False)
	if not seen:
		seen = {"since": str(now), "told": 0}
	elif seen["told"] or now < add_to_date(get_datetime(seen["since"]), minutes=PAID_WITHOUT_EVENT_MINUTES):
		return
	else:
		from kamra.notifications import record

		def say():
			return frappe._("The guest already paid online, but the payment has not reached the booking. The room "
			                "is kept: do not charge the guest again and tell the manager.")

		frappe.get_doc("Reservation", row.name).add_comment("Comment", say())
		record(row.property, "front-desk", lambda: f"{row.name}: {say()}", doctype="Reservation", name=row.name,
		       route=f"/reservations?open={row.name}")
		seen["told"] = 1
	frappe.cache.set_value(key, seen, expires_in_sec=30 * 24 * 3600)


def _paid_on_bills(reservation: str) -> float:
	"""The money on a booking's own bills: what came in less what was given back.
	The group's bill hangs from its main room and is not that room's."""
	import frappe
	from frappe.utils import flt

	return flt(sum(flt(p) for p in frappe.get_all(
		"Folio", filters={"reservation": reservation, "folio_type": ("!=", "Group")}, pluck="payments_total")), 2)


def _paid_by_group(reservation: str) -> float:
	"""The money on the bill of the booking's group, if it has one."""
	import frappe

	from kamra.group_deposit import money_on_bill
	return money_on_bill(frappe.db.get_value("Reservation", reservation, "group_booking"))


def paid_outside_bills_of(names, ask: bool = False) -> dict:
	"""{reservation: what an app records the desk took for it outside Kamra's bills}, of these
	reservations at once (hook kamra_paid_outside_bills_of, hooks.py): the first app to tell of one wins. Once a
	stay for a list (channel_payments.one_load: «Hoy» asks it of some before and again as it works them out).
	`ask`: its `amount` even if the app has to ask for what it needs (an exchange rate), as the check-out does: for a
	link and the booking's «Pago», which then do not ask the guest again for what it paid (HR-553n)."""
	import frappe

	from kamra.channel_payments import ONE_LOAD

	names = list(dict.fromkeys(n for n in names or () if n))
	load = frappe.flags.get(ONE_LOAD)
	todo = [n for n in names if ask or n not in load.outside] if load else names
	out: dict = {}
	for method in (frappe.get_hooks("kamra_paid_outside_bills_of") or []) if todo else []:
		for name, got in (frappe.get_attr(method)(todo, **({"ask": True} if ask else {})) or {}).items():
			out.setdefault(name, got)
	if not load:
		return out
	load.outside.update({n: out.get(n) for n in todo})
	return {n: load.outside[n] for n in names if load.outside[n] is not None}


def paid_outside_to_give_back(property: str) -> set:
	"""The stays of a property whose guest paid outside Kamra's bills money of their own that may still go back to
	them, as an app records it (hook kamra_paid_outside_to_give_back, hooks.py): «Hoy» works them out besides its
	candidates, as their bills may be at zero (channel_payments._outside_back, HR-553b)."""
	import frappe

	out: set = set()
	for method in frappe.get_hooks("kamra_paid_outside_to_give_back") or []:
		out |= set(frappe.get_attr(method)(property) or ())
	return out


def paid_outside_bills(reservation: str) -> str:
	"""Money the desk took for this booking outside Kamra's bills, as an app
	records it (hook kamra_paid_outside_bills): its text ("US$300.00"), or ""."""
	import frappe

	for method in frappe.get_hooks("kamra_paid_outside_bills") or []:
		text = frappe.get_attr(method)(reservation)
		if text:
			return text
	return ""


def _keep_paid_hold(row, now) -> bool:
	"""A hold with money on its bills or its group's, or taken outside its bills
	(paid_outside_bills), waits for the desk, which gets a bell: collect the rest,
	confirm it, or cancel it and refund."""
	import frappe
	from frappe.utils import add_to_date, get_datetime

	paid, by_group = _paid_on_bills(row.name), _paid_by_group(row.name)
	outside = "" if paid > 0 or by_group > 0 else paid_outside_bills(row.name)
	if paid <= 0 and by_group <= 0 and not outside:
		return False
	frappe.db.set_value("Reservation", row.name, "hold_expires_on", add_to_date(
		max(now, get_datetime(row.hold_expires_on)), hours=PAID_HOLD_HOURS), update_modified=False)
	from kamra.localization import money_text
	from kamra.notifications import record

	def say():  # in the desk's language, its amounts too: a job has no reader of its own
		if paid > 0:
			text = frappe._("Its time to pay is over, but {0} is already paid on its bill, so it was not cancelled. "
			                "Collect the rest or confirm it.").format(money_text(row.property, paid))
		elif by_group > 0:
			text = frappe._("Its time to pay is over, but {0} is already paid on the group's bill, so it was not "
			                "cancelled. Collect the rest or confirm it.").format(money_text(row.property, by_group))
		else:
			text = frappe._("Its time to pay is over, but {0} is already recorded as paid outside the booking's bill, "
			                "so it was not cancelled. Collect the rest or confirm it.").format(outside)
		return f"{row.name}: {text}"

	record(row.property, "front-desk", say, doctype="Reservation", name=row.name,
	       route=f"/reservations?open={row.name}")
	return True


def _annul_links_of_lapsed(row, now) -> bool:
	"""Annul the open links of a hold being released. False when the release has
	to wait: the link was paid meanwhile, or the gateway does not answer and the
	hold is not SILENT_GATEWAY_MINUTES past its end yet."""
	import frappe
	from frappe.utils import add_to_date, get_datetime

	from kamra.lost_race import LOST
	from kamra.payments import RECORD, LinkAlreadyPaid, annul_link
	folios = frappe.get_all("Folio", filters={"reservation": row.name, "folio_type": "Guest"}, pluck="name")
	links = frappe.get_all(RECORD, filters={"folio": ("in", folios), "state": "Open"},
	                       pluck="link_id") if folios else []
	for link_id in links:
		try:
			annul_link(link_id, state="Annulled", keep_hold=True)
		except LinkAlreadyPaid:
			frappe.clear_last_message()
			return False
		except LOST:
			raise  # the whole transaction is gone: the link is annulled there and still open here
		except Exception:
			frappe.clear_last_message()
			if _gateway_annuls(row.property) and now < add_to_date(
					get_datetime(row.hold_expires_on), minutes=SILENT_GATEWAY_MINUTES):
				return False
	return True


def _gateway_annuls(property: str) -> bool:
	"""Whether the property's gateway can annul a link at all: one that cannot
	keeps it until it expires, and the hold is released as ever."""
	import frappe

	from kamra import localization as loc
	from kamra.payments import _settings
	try:
		return loc.gateway_cancels_links(loc.pack_for(property), _settings(property).gateway)
	except Exception:
		frappe.clear_last_message()
		return False


def _tell_released_in_review(doc) -> None:
	"""A booking released after its guest had paid and the payment did not go
	through in time: the desk's bell, a comment, and the country app's own mail
	to the guest (hook kamra_hold_released_in_review)."""
	import frappe

	from kamra.notifications import record
	def say():
		return frappe._("Released: the guest's payment was not approved in time. Its payment link was annulled.")

	doc.add_comment("Comment", say())
	record(doc.property, "front-desk", lambda: f"{doc.name}: {say()}", doctype="Reservation", name=doc.name,
	       route=f"/reservations?open={doc.name}")
	for method in frappe.get_hooks("kamra_hold_released_in_review"):
		frappe.get_attr(method)(doc)
